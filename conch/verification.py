"""Opt-in, turn-scoped affected tests. Never run a project command on the host."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import os
import re
import selectors
import shlex
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from .filetools import (WALK_SKIP_DIRS, _kill_group, _redact, _sensitive_context,
                        _visible, cap_check_output, sensitive_path_reason)
from .policy import evaluate_required_policy

_SOURCE = {'.py', '.pyi', '.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'}
_MANIFESTS = {'pyproject.toml', 'pytest.ini', 'setup.cfg', 'package.json', 'tsconfig.json'}
_MAX_TESTS = 32
_MAX_BYTES = 32 << 20
_MAX_FILES = 4000


def _allowed(config, tool, **arguments):
    from .tooling import run_hook

    payload = {'tool': tool, 'arguments': arguments}
    if not evaluate_required_policy('pre_tool_use', payload).allowed:
        return False
    allowed, rewrite = run_hook('pre_tool_use', payload, config)
    return allowed and not rewrite


def _snapshot(root, dest, checkpoint, config=None):
    """Only regular project sources, never .git, symlinks, hardlinks or env files."""
    context = _sensitive_context()
    copied = set()
    total = 0
    deadline = time.monotonic() + 10
    for base, dirs, names, directory in os.fwalk(root, follow_symlinks=False):
        checkpoint()
        if time.monotonic() >= deadline:
            raise TimeoutError('source snapshot deadline exceeded')
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in WALK_SKIP_DIRS
                   and d not in ('dist', 'build', 'target', 'vendor')]
        for name in names:
            path = Path(base) / name
            if name.startswith('.') or (path.suffix not in _SOURCE and name not in _MANIFESTS):
                continue
            if sensitive_path_reason(str(path), context):
                continue
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                continue
            if len(copied) >= _MAX_FILES or total + info.st_size > _MAX_BYTES:
                raise ValueError('source snapshot exceeds limits')
            if time.monotonic() >= deadline:
                raise TimeoutError('source snapshot deadline exceeded')
            if not _allowed(config, 'read_file', path=str(path)):
                raise ValueError('source snapshot denied by policy or hook')
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, 'rb') as source:
                if not os.path.samestat(info, os.fstat(fd)):
                    raise ValueError('source changed during snapshot')
                data = source.read(info.st_size + 1)
                if len(data) != info.st_size:
                    raise ValueError('source changed during snapshot')
            total += len(data)
            rel = path.relative_to(root)
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o444)
            copied.add(rel)
    return copied


def _commands(snapshot, tests, config):
    python = [t for t in tests if t.endswith('.py')]
    js = [t for t in tests if t.endswith(('.js', '.cjs', '.mjs', '.ts'))]
    if len(python) + len(js) != len(tests):
        raise ValueError('unsupported test extension')
    if python:
        runner = str(config.get('verify_python') or 'auto').strip()
        if runner == 'auto':
            project = snapshot / 'pyproject.toml'
            pytest = (snapshot / 'pytest.ini').exists() or (
                project.exists() and '[tool.pytest' in project.read_text(errors='replace'))
            runner = 'pytest' if pytest else 'unittest'
        if runner not in ('unittest', 'pytest'):
            raise ValueError('verify_python must be auto, unittest or pytest')
        flags = ['-q', '-p', 'no:cacheprovider'] if runner == 'pytest' else []
        yield ['python', '-B', '-m', runner, *flags, *python]
    if js:
        yield ['node', '--test', *js]


def _docker(snapshot, image, command, timeout, checkpoint):
    """Bound output even when the child never stops writing. Always reap on cancel."""
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._/@:-]{0,255}', image) or ',' in str(snapshot):
        raise ValueError('invalid image or snapshot path')
    if os.environ.get('DOCKER_HOST') and not os.environ['DOCKER_HOST'].startswith('unix://'):
        raise ValueError('a local Docker socket is required')
    name = 'conch-verify-' + uuid.uuid4().hex
    argv = ['docker', 'run', '--pull=never', '--rm', '--name', name, '--network=none',
            '--read-only', '--cap-drop=ALL', '--security-opt=no-new-privileges',
            '--pids-limit=128', '--memory=512m', '--cpus=1', '--log-driver=none',
            '--user=65534:65534', '--tmpfs=/tmp:rw,nosuid,nodev,size=64m',
            '--mount', f'type=bind,src={snapshot},dst=/workspace,readonly',
            '-w', '/workspace', '-e', 'HOME=/tmp', '-e', 'PYTHONPATH=/workspace/src',
            '--entrypoint', command[0], image, *command[1:]]
    checkpoint()
    # Docker CLI proxy settings can otherwise inject host credentials into containers.
    env = {'PATH': os.defpath + ':/usr/local/bin:/opt/homebrew/bin', 'HOME': str(snapshot.parent)}
    if os.environ.get('DOCKER_HOST'):
        env['DOCKER_HOST'] = os.environ['DOCKER_HOST']
    proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + timeout
    tail = bytearray()
    try:
        with proc.stdout, selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            while True:
                checkpoint()
                if time.monotonic() >= deadline:
                    raise TimeoutError('sandbox deadline exceeded')
                if sel.select(0.1):
                    block = os.read(proc.stdout.fileno(), 8192)
                    if not block:
                        break
                    tail.extend(block)
                    del tail[:-16384]
        code = proc.wait(timeout=max(0.01, deadline - time.monotonic()))
    except BaseException:
        _kill_group(proc)
        proc.wait()
        try:
            subprocess.run(['docker', 'rm', '-f', name], env=env, timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
        raise
    text = _redact(tail.decode('utf-8', errors='replace'))[0]
    return code, '\n'.join(_visible(line) for line in text.splitlines())


def _ran_tests(command, text):
    if command[0] == 'node':
        return bool(re.search(r'(?m)^(?:#|ℹ) pass [1-9]\d*\s*$', text))
    if command[3] == 'pytest':
        return bool(re.search(r'\b[1-9]\d* passed\b', text))
    count = re.search(r'(?m)^Ran (\d+) tests? in ', text)
    skipped = re.search(r'(?m)^OK \(skipped=(\d+)', text)
    return bool(count and int(count[1]) > (int(skipped[1]) if skipped else 0))


def _run_checks(commands, snapshot, image, checkpoint):
    # Jobs have disjoint containers and a single immutable input, with all
    # policy checks on the foreground thread before either child starts.
    if len(commands) == 1:
        return [_docker(snapshot, image, commands[0], 30, checkpoint)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(copy_context().run, _docker, snapshot, image, cmd, 30, checkpoint)
                for cmd in commands]
        return [job.result() for job in jobs]


class Verification:
    """Keep earlier failures in scope when the model repairs a different file."""

    def __init__(self, config):
        self.config = config
        self.paths = set()
        self.tests = set()
        self.root = None
        self.failures = 0
        self.status = ''
        self.summary = ''
        try:
            self.repairs = max(0, min(3, int(config.get('verify_repairs', 1))))
        except (TypeError, ValueError):
            self.repairs = 1

    @property
    def exhausted(self):
        return self.status == 'failed' and self.failures > self.repairs

    def check(self, paths, clients, allowed, checkpoint):
        if not paths:
            return ''
        self.status = 'unverified'
        self.summary = '[verification: unverified]'
        try:
            details = self._check(paths, clients, allowed, checkpoint)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            details = str(exc) if isinstance(exc, (ValueError, TimeoutError)) else type(exc).__name__
            details = _visible(_redact(details)[0], 240)
        if self.status == 'failed':
            self.failures += 1
            if not self.exhausted:
                details += ('\nRepair the failure with the offered edit tools, then recheck. '
                            'Do not weaken tests. If blocked, explain why.')
        self.summary = f'[verification: {self.status}] {details}'
        return self.summary

    def _check(self, paths, clients, allowed, checkpoint):
        from .code_intel import CodeIntelClient
        from .tooling import LocalShellClient

        intel, shell = clients.get('code_intel'), clients.get('local_shell')
        if (not {'local_shell', 'code_intel', 'read_file'} <= allowed
                or type(intel) is not CodeIntelClient or type(shell) is not LocalShellClient
                or clients.get('read_file') is not intel.files
                or not shell._interactive_owner() or not intel.files.policy.interactive):
            return 'requires interactive local shell, code intelligence and file read access'
        backend = shell.exec_backend()
        if backend and (backend.kind != 'docker' or backend.mount == 'none'):
            return 'session sandbox does not allow a local workspace mount'
        if not backend and self.config.get('exec_backend', 'local') not in ('', 'local'):
            return 'configured sandbox unavailable'
        root = Path(intel.cwd).resolve()
        if Path(shell._cwd or os.getcwd()).resolve() != root or (self.root and self.root != root):
            return 'workspace changed during this turn'
        self.root = root
        self.paths.update((root / p).resolve() for p in paths)
        if len(self.paths) > 40:
            return 'too many changed files'
        partial = False
        for path in sorted(self.paths):
            checkpoint()
            if path.suffix not in _SOURCE or not path.is_relative_to(root):
                partial = True
                continue
            if not _allowed(self.config, 'code_intel', action='affected_tests', path=str(path)):
                return 'test selection denied by policy or hook'
            hits, incomplete = intel.affected_tests(str(path))
            partial |= incomplete or not hits
            self.tests.update(hits)
        if not self.tests:
            return 'no affected tests found'
        if len(self.tests) > _MAX_TESTS:
            return 'too many affected tests; narrow the change'
        tests = sorted(self.tests)
        if any(not re.fullmatch(r'[\w][\w./-]*', t) or '..' in Path(t).parts for t in tests):
            return 'unsupported test path'
        image = self.config.get('verify_image') or (backend.image if backend else 'python:3.12-slim')
        with tempfile.TemporaryDirectory(prefix='conch-check-') as tmp:
            snapshot = Path(tmp).resolve() / 'src'
            snapshot.mkdir()
            copied = _snapshot(root, snapshot, checkpoint, self.config)
            if (any(Path(t) not in copied for t in tests) or
                    any(p.relative_to(root) not in copied for p in self.paths if p.suffix in _SOURCE)):
                return 'test or changed source missing from snapshot'
            for base, _, _ in os.walk(snapshot):
                os.chmod(base, 0o755)
            commands = list(_commands(snapshot, tests, self.config))
            for cmd in commands:
                if not _allowed(self.config, 'local_shell', command=shlex.join(cmd)):
                    return 'verification command denied by policy or hook'
            logs = []
            results = _run_checks(commands, snapshot, image, checkpoint)
            for cmd, (code, text) in zip(commands, results):
                logs.append(f'Docker: {shlex.join(cmd)} (exit {code})\n{cap_check_output(text[-4000:])}')
                if (code in (125, 126, 127) or 'No module named pytest' in text
                        or 'ModuleNotFoundError:' in text or 'ERR_MODULE_NOT_FOUND' in text):
                    partial = True
                elif code:
                    self.status = 'failed'
                elif not _ran_tests(cmd, text):
                    logs.append('No successful tests confirmed.')
                    partial = True
            if partial:
                logs.append('Partial test coverage or incomplete index.')
            elif self.status != 'failed':
                self.status = 'passed'
            return '\n'.join(logs)
