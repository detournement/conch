"""Descriptor-relative mission file tools and operator-only completion checks."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import math
import os
from pathlib import Path
import secrets
import stat
import subprocess
import tempfile
import threading
import time

from .model import KernelError

_MAX_FILE = 256 << 10
_MAX_CHECKS = 16
_DIR = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)


class _Restricted(ValueError):
    pass


def _require(condition):
    if not condition:
        raise _Restricted('Unsafe or invalid mission workspace')


def _parts(path, privacy):
    from ..filetools import SENSITIVE_FILE_NAMES, SENSITIVE_SUFFIXES, WALK_SKIP_DIRS

    _require(isinstance(path, str) and 0 < len(path) <= 1024 and path.isprintable()
             and '\\' not in path and ':' not in path and not privacy.sensitive(path))
    parts = path.split('/')
    _require(len(parts) <= 64)
    for part in parts:
        name = part.casefold()
        _require(name and not name.startswith(('.', '~')) and name == name.strip()
                 and name not in WALK_SKIP_DIRS and name not in SENSITIVE_FILE_NAMES
                 and not name.endswith(SENSITIVE_SUFFIXES)
                 and not name.startswith(('credentials.', 'secrets.', 'id_rsa.', 'id_ed25519.'))
                 and name not in ('secrets', 'ssh', 'keychains'))
    return parts


@contextmanager
def _directory(parts, *, root=None, device=None):
    """Never resolve an attacker-controlled component with a path-based open."""
    fd = os.open('/', _DIR) if root is None else os.dup(root)
    try:
        for part in parts:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
            if device is not None:
                _require(os.fstat(fd).st_dev == device)
        yield fd
    finally:
        os.close(fd)


def _identity(info):
    return info.st_dev, info.st_ino


def _version(info):
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= _MAX_FILE)
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode


def _stat(parent, name):
    try:
        return _version(os.stat(name, dir_fd=parent, follow_symlinks=False))
    except FileNotFoundError:
        return None


class _Root:
    def __init__(self, path, config):
        from ..editor_workspace import Privacy
        from ..filetools import _sensitive_context, sensitive_path_reason, system_path_reason

        _require(hasattr(os, 'O_NOFOLLOW') and hasattr(os, 'O_DIRECTORY')
                 and isinstance(path, str) and path.startswith('/') and path != '/')
        self.privacy = Privacy(config)
        self.parts = _parts(path[1:], self.privacy)
        self.path = Path(path)
        home = Path.home().resolve()
        self.context = _sensitive_context()
        _require(len(self.parts) > 1 and self.path != home and self.path not in home.parents
                 and path not in ('/private/tmp', '/private/var', '/var/tmp', '/var/run')
                 and not system_path_reason(path) and not sensitive_path_reason(path, self.context))
        with _directory(self.parts) as fd:
            info = os.fstat(fd)
            _require(info.st_uid == os.geteuid() and not info.st_mode & stat.S_IWOTH)
            self.identity = _identity(info)

    def relative(self, path):
        from ..filetools import sensitive_path_reason

        parts = _parts(path, self.privacy)
        _require(not sensitive_path_reason(str(self.path / path), self.context))
        return parts

    @contextmanager
    def directory(self, parts):
        with _directory(self.parts) as root:
            _require(_identity(os.fstat(root)) == self.identity)
            with _directory(parts, root=root, device=self.identity[0]) as directory:
                yield directory

    def parent(self, parts):
        return self.directory(parts[:-1])

    def authorize(self, name, path):
        from ..policy import evaluate_required_policy

        payload = {'tool': name, 'arguments': {'path': str(self.path / path)}}
        _require(evaluate_required_policy('pre_tool_use', payload).allowed)

    def read(self, parent, name, version):
        _require(version is not None and version[0][0] == self.identity[0])
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(name, flags, dir_fd=parent), 'rb') as source:
            _require(_version(os.fstat(source.fileno())) == version)
            data = source.read(version[1] + 1)
            _require(len(data) == version[1] and _version(os.fstat(source.fileno())) == version)
        text = data.decode('utf-8')
        _require('\x00' not in text and not self.privacy.sensitive(text))
        _require(_stat(parent, name) == version)
        return text

    def write(self, parent, parts, version, text):
        _require(len(text) <= _MAX_FILE and '\x00' not in text and not self.privacy.sensitive(text))
        data = text.encode('utf-8')
        _require(len(data) <= _MAX_FILE)
        name = parts[-1]
        temp = '.conch-' + secrets.token_hex(16)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temp, flags, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, 'wb') as target:
                target.write(data)
                target.flush()
                if version:
                    os.fchmod(fd, version[-1] & 0o777)
                staged = _version(os.fstat(fd))
            # Check both ancestry and the leaf again after preparing the new bytes.
            # Neither publication operation follows a substituted destination link.
            with self.parent(parts) as current:
                _require(os.path.samestat(os.fstat(current), os.fstat(parent))
                         and _stat(parent, temp) == staged and _stat(parent, name) == version)
                if version is None:
                    os.link(temp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                else:
                    os.replace(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
                    temp = None
        finally:
            if temp:
                os.unlink(temp, dir_fd=parent)


def _normalize(spec, config):
    _require(isinstance(spec, dict))
    checks = spec.get('checks', [])
    _require(isinstance(checks, list) and len(checks) <= _MAX_CHECKS)
    if spec.get('workspace') is None:
        _require(not checks)
        return None, []
    root = _Root(spec['workspace'], config)
    result = []
    for check in checks:
        _require(isinstance(check, dict))
        if set(check) == {'argv'}:
            argv = check['argv']
            _require(isinstance(argv, list) and 1 <= len(argv) <= 64
                     and all(isinstance(arg, str) and len(arg) <= 2048 and arg.isprintable()
                             for arg in argv) and argv[0].strip() and not argv[0].startswith('-')
                     and not root.privacy.sensitive(' '.join(argv)))
            result.append({'argv': list(argv)})
        else:
            _require(set(check) in ({'path'}, {'path', 'contains'}))
            parts = root.relative(check['path'])
            try:
                with root.parent(parts) as parent:
                    _stat(parent, parts[-1])  # The deliverable may not exist yet.
            except FileNotFoundError:
                pass
            if 'contains' in check:
                value = check['contains']
                _require(isinstance(value, str) and 0 < len(value) <= 4096
                         and '\x00' not in value and not root.privacy.sensitive(value))
            result.append(dict(check))
    return root, result


def normalize_workspace(spec):
    try:
        root, checks = _normalize(spec, {})
    except (ValueError, OSError, NotImplementedError):
        raise KernelError('Invalid or unsafe autonomy workspace or checks') from None
    return {'workspace': str(root.path) if root else None, 'checks': checks}


_TOOLS = {
    'read_file': ('Read a workspace-relative UTF-8 file (up to 256 KiB).', ['path']),
    'write_file': ('Create a file in an existing directory or replace a previously read file.',
                   ['path', 'content']),
    'edit_file': ('Replace one unique literal occurrence in a previously read file.',
                  ['path', 'old_string', 'new_string']),
}


def _definition(name):
    description, fields = _TOOLS[name]
    return {'type': 'function', 'function': {
        'name': name, 'description': description,
        'parameters': {'type': 'object', 'required': list(fields), 'additionalProperties': False,
                       'properties': {field: {'type': 'string'} for field in fields}},
    }}


class _Files:
    def __init__(self, root, live):
        self.root = root
        self.live = live
        self.reads = {}
        self.lock = threading.Lock()

    def call_tool(self, name, arguments):
        from ..filetools import FileToolsClient

        try:
            with self.lock:
                result = self._call(name, arguments)
        except (ValueError, OSError, NotImplementedError):
            return FileToolsClient._text('Refused: restricted workspace operation, invalid edit, '
                                         'or file unread or changed. Read the file before editing.', True)
        return FileToolsClient._text(result)

    def _call(self, name, args):
        _require(isinstance(name, str) and name in _TOOLS and (self.live or name == 'read_file')
                 and isinstance(args, dict) and set(args) == set(_TOOLS[name][1])
                 and all(isinstance(v, str) and len(v) <= _MAX_FILE for v in args.values()))
        path = args['path']
        parts = self.root.relative(path)
        self.root.authorize(name, path)
        with self.root.parent(parts) as parent:
            version = _stat(parent, parts[-1])
            if version is not None:
                text = self.root.read(parent, parts[-1], version)
                stamp = version, hashlib.sha256(text.encode()).digest()
                if name == 'read_file':
                    self.reads[path] = stamp
                    return text
                _require(self.reads.get(path) == stamp)
            else:
                _require(name == 'write_file')
            if name == 'edit_file':
                old = args['old_string']
                _require(old and text.count(old) == 1)
                replacement = text.replace(old, args['new_string'], 1)
            else:
                replacement = args['content']
            self.root.write(parent, parts, version, replacement)
            self.reads.pop(path, None)
            return 'File saved.'


def workspace_tools(mission, config):
    spec = mission['spec']
    try:
        root, _ = _normalize(spec.get('autonomy', {}), config)
    except (ValueError, OSError, NotImplementedError):
        raise KernelError('Mission workspace unavailable') from None
    if not root:
        return []
    files = _Files(root, spec.get('dry_run') is False)
    return [(_definition(name), files) for name in _TOOLS if files.live or name == 'read_file']


def _snapshot(root, dest, checkpoint):
    """Do not give Docker a host path it can re-resolve or access to hidden state."""
    _require(root.path not in dest.resolve().parents)
    total = count = 0

    def copy(parts):
        nonlocal count, total
        with root.directory(parts) as parent, os.scandir(parent) as entries:
            for entry in entries:
                checkpoint()
                count += 1
                _require(count <= 4000)
                path = '/'.join([*parts, entry.name])
                try:
                    child = root.relative(path)
                except _Restricted:
                    continue
                target = dest / path
                if entry.is_dir(follow_symlinks=False):
                    target.mkdir(mode=0o755)
                    target.chmod(0o755)
                    copy(child)
                elif entry.is_file(follow_symlinks=False):
                    root.authorize('read_file', path)
                    version = _stat(parent, entry.name)
                    text = root.read(parent, entry.name, version)
                    total += version[1]
                    _require(total <= 32 << 20)
                    target.write_bytes(text.encode())
                    target.chmod(0o555 if version[-1] & 0o111 else 0o444)

    dest.mkdir()
    dest.chmod(0o755)
    copy([])


def verify_workspace(mission, config, timeout):
    spec = mission['spec']
    autonomy = spec.get('autonomy', {})
    if isinstance(autonomy, dict) and autonomy.get('checks', []) == []:
        return []
    deadline = time.monotonic() + (timeout if math.isfinite(timeout) and timeout > 0 else 0)

    def checkpoint():
        if time.monotonic() >= deadline:
            raise TimeoutError

    try:
        root, checks = _normalize(autonomy, config)
    except (ValueError, OSError, NotImplementedError):
        return [{'check': 'workspace', 'passed': False, 'detail': 'Invalid or unsafe workspace'}]
    snapshot = None

    def run(check, stack):
        nonlocal snapshot
        if 'path' in check:
            parts = root.relative(check['path'])
            root.authorize('read_file', check['path'])
            with root.parent(parts) as parent:
                version = _stat(parent, parts[-1])
                text = root.read(parent, parts[-1], version)
            passed = check.get('contains', '') in text
            return passed, ('File matched: sha256=' + hashlib.sha256(text.encode()).hexdigest()
                            if passed else 'Required text not found')
        if spec.get('dry_run') is not False:
            return False, 'Command disabled in dry run'
        from ..verification import _docker

        image = config.get('verify_image') or 'python:3.12-slim'
        _require(isinstance(image, str))
        if snapshot is None:
            dest = Path(stack.enter_context(tempfile.TemporaryDirectory())) / 'workspace'
            _snapshot(root, dest, checkpoint)
            snapshot = dest
        checkpoint()
        code, _ = _docker(snapshot, image, check['argv'], deadline - time.monotonic(), checkpoint)
        return code == 0, f'Container exited with status {code}'

    results = []
    with ExitStack() as stack:
        for index, check in enumerate(checks, 1):
            try:
                checkpoint()
                passed, detail = run(check, stack)
                checkpoint()
            except (TimeoutError, subprocess.TimeoutExpired):
                passed, detail = False, 'Verification deadline exceeded'
            except (ValueError, OSError, NotImplementedError, subprocess.SubprocessError):
                passed, detail = False, 'Check unavailable or unsafe'
            label = 'command' if 'argv' in check else 'file'
            results.append({'check': f'{label} {index}', 'passed': passed, 'detail': detail})
    return results
