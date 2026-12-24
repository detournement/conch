"""Atomic environment exchange. Copied beside the journal: never import Conch here."""
from __future__ import annotations

import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path


class RecoveryError(RuntimeError):
    pass


def _exchange(a: Path, b: Path):
    # POSIX rename cannot replace a non-empty directory. Never implement
    # swap as two renames: interruption would remove the user's launcher.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
        result = libc.renamex_np(os.fsencode(a), os.fsencode(b), 2)  # RENAME_SWAP
    elif sys.platform.startswith('linux') and hasattr(libc, 'renameat2'):
        result = libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2)  # AT_FDCWD, RENAME_EXCHANGE
    else:
        raise RecoveryError('No atomic directory exchange on this platform; installation unchanged.')
    if result:
        raise OSError(ctypes.get_errno(), 'Cannot atomically swap environments on this filesystem')


def _id(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RecoveryError(f'Not a user-owned directory: {path}')
    return [info.st_dev, info.st_ino]


def _write(path, data, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextlib.contextmanager
def locked(directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RecoveryError(f'Recovery directory must be private and user-owned: {directory}')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RecoveryError('Another Conch installation or rollback is in progress.') from None
        yield
    finally:
        os.close(fd)


def _read(directory):
    try:
        data = json.loads((directory / 'transaction.json').read_bytes())
    except FileNotFoundError:
        return None
    if (not isinstance(data, dict) or data.get('format') != 1
            or data.get('state') not in ('prepared', 'active', 'restored')
            or not all(k in data for k in ('target', 'backup', 'original', 'candidate', 'checkout'))
            or not isinstance(data['backup'], str) or not data['backup'].startswith('env-')
            or '/' in data['backup'] or not Path(data['target']).is_absolute()):
        raise RecoveryError('Invalid recovery journal; no files changed.')
    return data


def _save(directory, record, state):
    record['state'] = state
    _write(directory / 'transaction.json', json.dumps(record).encode())


def command(directory):
    return 'python3 -I ' + shlex.quote(str(directory / 'rollback.py'))


def _checkout_helper(directory, value):
    path = Path(value)
    base = directory.parent / 'conch-checkout'
    if (path.parent.parent != base or not path.parent.name.startswith('update-')
            or path.name != 'rollback.py' or not _id(base) or not _id(path.parent)
            or any(p.lstat().st_mode & 0o077 for p in (base, path.parent))
            or not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_uid != os.getuid()):
        raise RecoveryError('Unsafe checkout recovery command. No files changed.')
    return path


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _undo_startup(changes):
    # Leave subsequent user edits alone. Backups live beside the original,
    # not in the transaction journal (profiles can contain credentials).
    for change in reversed(changes):
        path = Path(change['path'])
        if Path.home().resolve() not in path.parent.resolve().parents and path.parent.resolve() != Path.home().resolve():
            raise RecoveryError('Refusing to restore startup files outside your home.')
        if 'link' in change:
            if path.is_symlink() and os.readlink(path) == change['link']:
                path.unlink()
            continue
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 524288 or _digest(path) != change['new']:
            continue
        if not change['backup']:
            path.unlink()
            continue
        backup = Path(change['backup'])
        if (backup.parent != path.parent or not backup.name.startswith(path.name + '.conch-backup-')
                or backup.is_symlink() or not backup.is_file() or _digest(backup) != change['old']):
            raise RecoveryError(f'Cannot safely restore {path}; check its private backup.')
        _write(path, backup.read_bytes(), change['mode'] & 0o777)


def startup_recorder(directory, changes):
    def remember(path, source, backup, mode):
        change = dict(path=str(path))
        if mode is None:
            change['link'] = str(source)
        else:
            change.update(new=_digest(source), mode=mode, backup=str(backup) if backup else None,
                          old=_digest(backup) if backup else None)
        changes.append(change)
        record = _read(directory)
        if record and record['state'] == 'prepared':
            record['startup'] = changes
            _save(directory, record, 'prepared')
    return remember


def restore(directory, expected=None):
    """Idempotent even if killed between exchange and journal update. Caller owns lock."""
    record = _read(directory)
    if not record:
        raise RecoveryError('No environment rollback is recorded for this installation.')
    target = Path(record['target'])
    if expected is not None and expected != target:
        raise RecoveryError('Recovery journal belongs to a different installation.')
    if record['state'] == 'restored':
        print('Previous environment already restored.')
        return
    backup = directory / record['backup']
    before, after = record['original'], record['candidate']
    if not before:
        raise RecoveryError('This was the first install; no previous environment exists.')
    pair = _id(target), _id(backup)
    if pair not in ((before, after), (after, before)):
        raise RecoveryError('Environment replaced since update. Refusing to overwrite a different installation.')
    if record['checkout']:
        # The checkout helper independently refuses a changed worktree or HEAD.
        helper = _checkout_helper(directory, record['checkout'])
        git = subprocess.run([sys.executable, '-I', helper])
        if git.returncode:
            raise RecoveryError('Checkout rollback stopped; resolve the reported conflict before retrying.')
    if pair == (after, before):
        _exchange(target, backup)
    _undo_startup(record.get('startup', []))
    _save(directory, record, 'restored')
    print(f'Restored {target}. Restart Conch and any running Conch services.')


@contextlib.contextmanager
def candidate(directory, target):
    """Keep the last successful pair while the next version is being built."""
    prior = _read(directory)
    if prior and prior['state'] == 'prepared':
        raise RecoveryError('Interrupted upgrade. Recover before retrying: ' + command(directory))
    if prior and Path(prior['target']) != target:
        raise RecoveryError('The recovery directory belongs to another installation.')
    path = Path(tempfile.mkdtemp(prefix='env-', dir=directory))
    try:
        yield path
    finally:
        # Only discard our unpublished candidate. A published path may now
        # contain the previous live environment, including unrelated files.
        current = _read(directory)
        if not current or current['backup'] != path.name:
            shutil.rmtree(path, ignore_errors=True)
        elif prior and current['state'] == 'active':
            older = directory / prior['backup']
            expected = prior['original'] if prior['state'] == 'active' else prior['candidate']
            if expected and _id(older) == expected:
                shutil.rmtree(older, ignore_errors=True)


def activate(directory, target, staged, *, checkout=None, verify, startup=None, helper_code=None):
    """Publish a verified environment. Recheck relocated entry points before commit."""
    original = _id(target)
    startup = [] if startup is None else startup
    if original is None:
        os.rename(staged, target)
        try:
            verify()
        except BaseException:
            os.rename(target, staged)
            _undo_startup(startup)
            raise
        return
    prior = _read(directory)
    record = dict(format=1, target=str(target), backup=staged.name, original=original, startup=startup,
                  candidate=_id(staged), checkout=str(_checkout_helper(directory, checkout)) if checkout else None)
    _write(directory / 'rollback.py', helper_code or Path(__file__).read_bytes())
    _save(directory, record, 'prepared')
    print('Standalone rollback: ' + command(directory), flush=True)
    try:
        _exchange(target, staged)
        verify()
        _save(directory, record, 'active')
    except BaseException:
        # The surrounding checkout transaction handles the Git side on
        # exceptions. Never remove either directory if recovery itself fails.
        if _id(target) == record['candidate'] and _id(staged) == original:
            _exchange(target, staged)
        if (_id(target), _id(staged)) != (original, record['candidate']):
            raise RecoveryError('Installation changed during activation. Inspect ' + command(directory)) from None
        _undo_startup(startup)
        if prior:
            _save(directory, prior, prior['state'])
        else:
            _save(directory, record, 'restored')
        raise


if __name__ == '__main__':
    location = Path(__file__).resolve().parent
    try:
        with locked(location):
            restore(location)
    except (OSError, ValueError, RecoveryError, KeyboardInterrupt) as exc:
        sys.exit(f'Rollback stopped: {exc or "interrupted"}')
