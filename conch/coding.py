"""Disposable local Git clones and explicit, unstaged integration of their text patches.

Isolation here is of Git state and working files, not a sandbox for shell commands.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata

from .filetools import SENSITIVE_FILE_NAMES, SENSITIVE_SUFFIXES

_MAX_PATCH = 1024 * 1024
_MAX_BATCH = 8 * _MAX_PATCH
_MAX_FILES = 256
_MAX_OUTPUT = 8192
_INTEGRATION_LOCK = threading.Lock()


def _environment():
    # Never inherit another checkout's index, object store or work tree.
    return {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}


def _git(root, *args, index=None, data=None, limit=_MAX_BATCH):
    env = _environment()
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', GIT_LITERAL_PATHSPECS='1',
               GIT_NO_REPLACE_OBJECTS='1')
    if index:
        env['GIT_INDEX_FILE'] = index
    cmd = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
           '-c', 'core.quotePath=true', '-c', 'apply.whitespace=nowarn', *args]
    try:
        with tempfile.TemporaryFile() as out:
            result = subprocess.run(cmd, cwd=root, env=env, input=data, stdout=out,
                                    stderr=subprocess.PIPE, timeout=60)
            if result.returncode:
                detail = result.stderr[:1024].decode(errors='replace').strip()
                raise ValueError(f'git {args[0]} failed: {detail}')
            if out.tell() > limit:
                raise ValueError(f'git {args[0]} output exceeds {limit} bytes')
            out.seek(0)
            return out.read()
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'Cannot run git {args[0]}: {exc}') from exc


def _root(cwd):
    return os.fsdecode(_git(cwd, 'rev-parse', '--show-toplevel').removesuffix(b'\n'))


def base_commit(cwd: str) -> str:
    return _git(_root(cwd), 'rev-parse', '--verify', 'HEAD^{commit}').decode().strip()


def _path(root, name):
    if (not isinstance(name, str) or not name or not name.isprintable()
            or '\\' in name or ':' in name or len(name.encode()) > 4096):
        raise ValueError(f'Unsafe repository path: {name!r}')
    path = Path(root)
    for part in name.split('/'):
        key = part.casefold()
        if (not part or part in ('.', '..') or part.endswith((' ', '.'))
                or key in {'.git', '.gitmodules', '.gitattributes', '.conch', '.github', '.ssh'}
                or key in SENSITIVE_FILE_NAMES or key.startswith(('.env', 'id_rsa', 'id_ed25519', 'id_ecdsa'))
                or key.endswith(SENSITIVE_SUFFIXES)):
            raise ValueError(f'Unsafe or protected repository path: {name!r}')
        path /= part
        if path.is_symlink():
            raise ValueError(f'Symlink in repository path: {name!r}')
        if path.is_dir() and os.path.lexists(path / '.git'):
            raise ValueError(f'Nested repository in path: {name!r}')
    return path


def _key(name):
    return unicodedata.normalize('NFC', name).casefold()


def _conflict(key, other):
    return key == other or key.startswith(other + '/') or other.startswith(key + '/')


def overlaps(left: list[str], right: list[str]) -> bool:
    """Compare validated ownership lists, conservatively including macOS aliases."""
    keys = [_key(name) for name in right]
    return any(_conflict(key, other) for key in map(_key, left) for other in keys)


def _exclusive(names):
    seen = set()
    for name in names:
        key = _key(name)
        if any(_conflict(key, old) for old in seen):
            raise ValueError(f'Overlapping file ownership: {name}')
        seen.add(key)


def normalize_files(cwd: str, files: list[str]) -> list[str]:
    """Validate exclusive paths relative to the repo root, even for a nested cwd."""
    if not isinstance(files, list) or not 0 < len(files) <= _MAX_FILES:
        raise ValueError(f'Declare 1–{_MAX_FILES} exclusive repo-relative files or directories')
    root = _root(cwd)
    names = [f.removesuffix('/') if isinstance(f, str) else f for f in files]
    for name in names:
        _path(root, name)
    _exclusive(names)
    return names


_DIFF_ARGS = ('--no-renames', '--no-ext-diff', '--no-textconv', '--ignore-submodules=none',
              '--no-color', '--full-index', '--src-prefix=a/', '--dst-prefix=b/',
              '--diff-algorithm=myers')


def _diff(root, base, index):
    args = ['diff', '--cached', *_DIFF_ARGS]
    raw = _git(root, *args, '--raw', '-z', base, '--', index=index).split(b'\0')
    names = []
    for header, name in zip(raw[::2], raw[1::2]):
        before, after = header[1:].split()[:2]
        if not {before, after} <= {b'000000', b'100644', b'100755'}:
            raise ValueError('Only regular files may be changed (no links or submodules)')
        names.append(name.decode())
    if len(names) > _MAX_FILES:
        raise ValueError(f'Patch exceeds {_MAX_FILES} files')
    patch = _git(root, *args, '-U3', base, '--', index=index, limit=_MAX_PATCH)
    if b'\nBinary files ' in patch or b'\x00' in patch:
        raise ValueError('Binary patches are not supported')
    return names, patch


@dataclass(frozen=True)
class PatchFile:
    """A Git file diff. A chmod alongside text is a separate review unit."""
    name: str
    header: str
    hunks: tuple[str, ...]

    @property
    def units(self):
        return range(len(self.hunks))

    def subset(self, selected):
        """Rebase new-side coordinates when omitting previous hunks.

        Never send this directly to the checkout. Reconstruct in a private
        index and ask Git to emit a new canonical diff, including blob IDs.
        """
        if not set(selected) <= set(self.units):
            raise ValueError('Stale hunk selection')
        if not selected:
            return ''
        mode = self.hunks[0].startswith('old mode ')
        if len(selected) == len(self.hunks):
            return self.header + ''.join(self.hunks[int(mode):])
        # Additions, deletions and empty files always have a single unit.
        prefix, _, _ = self.header.partition('\n')
        parts = [prefix + '\n']
        if mode and 0 in selected:
            parts.append(self.hunks[0])
        shift = 0
        needs_names = True
        for i, hunk in enumerate(self.hunks):
            if i not in selected or not hunk.startswith('@@ '):
                continue
            match = re.match(r'@@ -(\d+)(,\d+)? \+\d+(,\d+)? @@', hunk)
            if not match:
                raise ValueError('Invalid hunk header')
            start, old, new = match.groups()
            if needs_names:
                parts.append('--- ' + self.header.split('\n--- ', 1)[1])
                needs_names = False
            old_count = int(old[1:]) if old else 1
            new_count = int(new[1:]) if new else 1
            post = int(start) + shift + (old_count == 0) - (new_count == 0)
            parts.append(f'@@ -{start}{old or ""} +{post}{new or ""} @@' + hunk[match.end():])
            shift += new_count - old_count
        return ''.join(parts)


def patch_files(names, patch):
    """Use Git's NUL-delimited names, never parse quoted filename headers."""
    chunks = re.split(r'(?m)^(?=diff --git )', patch)
    if chunks[0] or len(chunks) != len(names) + 1:
        raise ValueError('Patch no longer matches file list')
    files = []
    for name, chunk in zip(names, chunks[1:]):
        header, *hunks = re.split(r'(?m)^(?=@@ -)', chunk)
        mode = re.search(r'(?m)^old mode \d+\nnew mode \d+\n', header)
        if mode and hunks:
            hunks.insert(0, mode.group())
        files.append(PatchFile(name, header, tuple(hunks) or ('',)))
    return files


def select_patch(root, base, patch, names, selected):
    """Validate the original receipt *before* deriving an integration subset."""
    root = _root(root)
    with tempfile.TemporaryDirectory() as tmp:
        index = os.path.join(tmp, 'index')
        if _canonical_files(root, base, index, patch.encode()) != names:
            raise ValueError('Patch is stale or not a canonical workspace diff')
        if not selected or not selected.keys() <= set(names):
            raise ValueError('Invalid file selection')
        files = patch_files(names, patch)
        data = ''.join(f.subset(selected.get(f.name, ())) for f in files).encode()
        _git(root, 'read-tree', base, index=index)
        _git(root, 'apply', '--cached', '-', index=index, data=data)
        paths, canonical = _diff(root, base, index)
        if set(paths) != set(selected):
            raise ValueError('Patch no longer matches selected files')
        return paths, canonical.decode()


def run_check(root, command, cancel, timeout, *, supervised=False):
    """Run only operator-configured commands. Fleet owns the task process group."""
    from .secretguard import redact_credentials
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(command, shell=True, cwd=root, env=_environment(),
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=not supervised)
        error = ''
        try:
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                remaining = deadline - time.monotonic()
                if cancel.is_set() or remaining <= 0:
                    error = 'Cancelled' if cancel.is_set() else 'Verification timed out'
                    break
                try:
                    proc.wait(timeout=min(remaining, 0.1))
                except subprocess.TimeoutExpired:
                    pass
        finally:
            # Also reap ordinary background descendants before comparing the patch.
            try:
                if supervised:
                    proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        size = out.tell()
        out.seek(max(0, size - _MAX_OUTPUT))
        output = out.read(_MAX_OUTPUT).decode(errors='replace')
        if size > _MAX_OUTPUT:
            output = '[truncated]\n' + output
        output, _ = redact_credentials(output, '[credential redacted]')
        display, _ = redact_credentials(command, '[credential redacted]')
        return dict(command=display, exit_code=proc.returncode, output=output), error


class CodingWorkspace:
    def __init__(self, cwd: str, files: list[str], base: str):
        if not isinstance(base, str) or not re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', base):
            raise ValueError('Supply a full Git commit SHA')
        self.root = _root(cwd)
        self.base = self._baseline = base
        self.files = normalize_files(cwd, files)
        self._pinned = []

    def __enter__(self):
        # A shared object store saves the history copy without exposing the parent's
        # refs/index to ordinary worker commits (as a linked worktree would).
        self._temp = tempfile.TemporaryDirectory(prefix='conch-code-')
        self.cwd = os.path.realpath(os.path.join(self._temp.name, 'repo'))
        try:
            _git(self.root, 'clone', '--quiet', '--shared', '--no-checkout', '--', self.root, self.cwd)
            _git(self.cwd, 'remote', 'remove', 'origin')
            _git(self.cwd, 'checkout', '--quiet', '--detach', self.base)
            for name in self.files:
                _path(self.cwd, name)
            return self
        except BaseException:
            self._temp.cleanup()
            raise

    def __exit__(self, *_):
        self._temp.cleanup()

    def _stage(self, names, index=None):
        _git(self.cwd, 'add', '-Af', '--pathspec-from-file=-', '--pathspec-file-nul',
             index=index, data=b'\0'.join(n.encode() for n in names))

    def seed(self, patches, names):
        """Install verified, read-only prerequisites in this disposable clone.

        Pin the resulting tree, not the mutable index. Added and deleted files
        must also be represented in the index for Git's untracked-file scan.
        """
        if self._pinned or overlaps(self.files, names):
            raise ValueError('Overlapping snapshot and worker ownership')
        if integrate(self.cwd, patches, expected_base=self.base) != names:
            raise ValueError('Snapshot does not match its file list')
        self._stage(names)
        self._baseline = _git(self.cwd, 'write-tree').decode().strip()
        self._pinned = names
        require_exact_files(self.cwd, self._baseline, names)

    def _snapshot(self):
        # Compare the final filesystem to the pinned tree, not to the worker's
        # mutable HEAD. Include ignored files if explicitly added or committed.
        if self._pinned:
            require_exact_files(self.cwd, self._baseline, self._pinned)
        changed = _git(self.cwd, 'diff', '--no-ext-diff', '--no-renames', '--name-only',
                       '--ignore-submodules=none', '-z', self._baseline, '--')
        others = _git(self.cwd, 'ls-files', '--others', '--exclude-standard', '-z')
        names = sorted(set((changed + others).decode().split('\0')) - {''})
        if len(names) > _MAX_FILES:
            raise ValueError(f'Patch exceeds {_MAX_FILES} files')
        total = 0
        for name in names:
            path = _path(self.cwd, name)
            if not any(name == f or name.startswith(f + '/') for f in self.files):
                raise ValueError(f'Change outside declared files: {name}')
            if path.exists():
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError(f'Not an independent regular file: {name}')
                total += info.st_size
                if total > _MAX_BATCH:
                    raise ValueError('Changed files exceed 8 MiB')
        if not names:
            return [], ''
        with tempfile.TemporaryDirectory() as tmp:
            index = os.path.join(tmp, 'index')
            _git(self.cwd, 'read-tree', self._baseline, index=index)
            self._stage(names, index)
            files, patch = _diff(self.cwd, self._baseline, index)
            _exclusive(files)
            return files, patch.decode()

    def finish(self, checks: list[str], cancel: threading.Event, timeout: float) -> dict:
        if (not isinstance(checks, list) or any(not isinstance(c, str) or not c.strip()
                                                or '\0' in c for c in checks)
                or not isinstance(timeout, (float, int)) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError('Supply non-empty check commands and a positive timeout in seconds')
        receipt = dict(status='blocked', files=[], patch='', checks=[], error='')
        try:
            if cancel.is_set():
                raise ValueError('Cancelled')
            files, patch = self._snapshot()
            receipt.update(files=files, patch=patch)
            for command in checks:
                if cancel.is_set():
                    raise ValueError('Cancelled')
                result, error = run_check(self.cwd, command, cancel, timeout)
                receipt['checks'].append(result)
                if cancel.is_set():
                    raise ValueError('Cancelled')
                if self._snapshot() != (files, patch):
                    raise ValueError('Verification modified the patch')
                if error or result['exit_code']:
                    receipt.update(status='failed', error=error or f"Check failed: {result['command']}")
                    return receipt
            if cancel.is_set():
                raise ValueError('Cancelled')
            receipt['status'] = 'verified' if checks else 'finished'
        except (OSError, ValueError) as exc:
            receipt.update(error=str(exc), patch='')
        return receipt


def require_exact_files(root, tree, names):
    """Fail closed even on clean-filter, CRLF or assume-unchanged aliases."""
    from .gitcheckpoint import matches_file
    expected = {}
    for row in _git(root, 'ls-tree', '-z', tree, '--', *names).split(b'\0'):
        if row:
            metadata, name = row.split(b'\t', 1)
            mode, _, oid = metadata.decode().split()
            expected[name.decode()] = mode, oid
    for name in names:
        path = _path(root, name)
        if ((path.exists() and path.lstat().st_nlink != 1)
                or not matches_file(root, name, expected.get(name, ('000000', '')))):
            raise ValueError(f'Stale target or local changes: {name}')


def require_clean_targets(root, base, names):
    """Do not propose resolutions or apply changes on top of uncommitted work."""
    if _git(root, 'diff', '--cached', '--name-only', base, '--', *names):
        raise ValueError('Commit or move local changes to patch targets before integration')
    require_exact_files(root, base, names)


def _canonical_files(root, base, index, data):
    # Byte equality rejects stale context, renames, alternate headers and hidden hunks.
    _git(root, 'read-tree', base, index=index)
    _git(root, 'apply', '--cached', '-', index=index, data=data)
    names, canonical = _diff(root, base, index)
    if not names or canonical != data:
        raise ValueError('Patch is stale or not a canonical workspace diff')
    return names


def validate_patch(root, base, names, patch):
    """Check a resolution input in its original tree, not against today's HEAD."""
    with tempfile.TemporaryDirectory() as tmp:
        if _canonical_files(root, base, os.path.join(tmp, 'index'), patch.encode()) != names:
            raise ValueError('Patch no longer matches file list')


def integrate(cwd, patches: list[str], *, expected_base=None) -> list[str]:
    """Apply a batch of canonical receipts, never staging or merging local edits."""
    if not isinstance(patches, list) or not patches:
        raise ValueError('Supply a non-empty list of patches')
    root = _root(cwd)
    with _INTEGRATION_LOCK, tempfile.TemporaryDirectory() as tmp:
        index = os.path.join(tmp, 'index')
        base = base_commit(root)
        if expected_base is not None and base != expected_base:
            raise ValueError('HEAD changed after verification')
        paths = []
        batch = bytearray()
        for patch in patches:
            if not isinstance(patch, str) or not patch.startswith('diff --git ') or len(patch) > _MAX_PATCH:
                raise ValueError('Expected a non-empty Git patch of at most 1 MiB')
            data = patch.encode()
            if len(data) > _MAX_PATCH or len(batch) + len(data) > _MAX_BATCH:
                raise ValueError('Patch exceeds 1 MiB or batch exceeds 8 MiB')
            paths.extend(_canonical_files(root, base, index, data))
            if len(paths) > _MAX_FILES:
                raise ValueError(f'Batch exceeds {_MAX_FILES} files')
            batch.extend(data)
        _exclusive(paths)
        for name in paths:
            path = _path(root, name)
            if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
                raise ValueError(f'Unsafe destination: {name}')
        # A fresh index cannot hide edits behind assume-unchanged or skip-worktree.
        _git(root, 'read-tree', base, index=index)
        if _git(root, 'diff', '--name-only', '--', *paths, index=index):
            raise ValueError('Commit or move local changes to patch targets before integration')
        data = bytes(batch)
        _git(root, 'apply', '--check', '-', data=data)
        require_clean_targets(root, base, paths)
        if expected_base is not None and base_commit(root) != expected_base:
            raise ValueError('HEAD changed after verification')
        _git(root, 'apply', '-', data=data)
        return paths
