"""Single-writer, versioned storage for local memories and their reviews."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from .conversations import _atomic_write_text


SCOPES = ('session', 'project', 'personal', 'operational')
_FIELDS = ('id', 'content', 'created_at', 'source')
_DIGEST = re.compile('[0-9a-f]{64}')
_INVALID = 'Invalid memory store. Check memory.json before making changes.'


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _check(info, directory=False):
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or (not directory and info.st_nlink != 1)):
        raise PermissionError('Unsafe memory location.')


def _migrate(rows):
    """The old flat list had no trustworthy project/session identity.

    Preserve ids (including for deletion of withheld secrets); never guess a
    workspace from the process cwd or promote model writes to personal facts.
    """
    for row in rows:
        if not isinstance(row, dict) or set(row) != set(_FIELDS):
            raise ValueError(_INVALID)
        source = row['source']
        if not isinstance(source, str):
            raise ValueError(_INVALID)
        row['scope'] = ('personal' if source == 'user' else
                        'operational' if source.startswith('mission:') else 'legacy')
    return {'version': 2, 'entries': rows, 'generations': {}, 'next_id': 1}


def _validate(data):
    if (not isinstance(data, dict) or data.get('version') != 2
            or not isinstance(data.get('entries'), list)
            or not isinstance(data.get('generations'), dict)
            or not all(_DIGEST.fullmatch(key) and type(epoch) is int and epoch >= -1
                       for key, epoch in data['generations'].items())
            or type(data.get('next_id')) is not int or data['next_id'] < 1):
        raise ValueError(_INVALID)
    seen = set()
    for row in data['entries']:
        if (not isinstance(row, dict) or type(row.get('id')) is not int
                or row['id'] <= 0 or row['id'] in seen
                or not all(isinstance(row.get(key), str) for key in _FIELDS[1:])
                or row.get('scope') not in (*SCOPES, 'legacy')
                or type(row.get('expires_at', 0)) is not int
                or not 0 <= row.get('expires_at', 0) < 253402300800
                or not isinstance(row.get('updated_at', ''), str)
                or type(row.get('draft', False)) is not bool):
            raise ValueError(_INVALID)
        seen.add(row['id'])
        scope = row['scope']
        mission = row['source'].startswith('mission:')
        if (mission and scope != 'operational') or (row['source'] in ('auto', 'summary')
                                                  and scope not in ('session', 'legacy')):
            raise ValueError(_INVALID)
        for key in ('project', 'session'):
            if key in row and (not isinstance(row[key], str) or not _DIGEST.fullmatch(row[key])):
                raise ValueError(_INVALID)
        if (('session' in row) != (scope == 'session')
                or (scope == 'project' or (scope == 'operational' and not mission)) and 'project' not in row
                or (scope in ('personal', 'legacy') or mission) and 'project' in row):
            raise ValueError(_INVALID)
    data['next_id'] = max(data['next_id'], max(seen, default=0) + 1)
    return data


def read(path: Path) -> dict:
    try:
        _check(path.parent.lstat(), directory=True)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return _migrate([])
    with os.fdopen(fd, encoding='utf-8') as stream:
        _check(os.fstat(fd))
        try:
            data = json.load(stream)
        except (ValueError, RecursionError) as exc:
            raise ValueError(_INVALID) from exc
    return _validate(_migrate(data) if isinstance(data, list) else data)


@contextmanager
def transaction(path: Path):
    """Reload under a stable lock, replace once, verify before reporting.

    Lock the directory, not the file inode replaced on each successful edit.
    A revision and its undo data always land together, even after a crash.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check(os.fstat(fd), directory=True)
        fcntl.flock(fd, fcntl.LOCK_EX)
        data = read(path)
        yield data
        _validate(data)
        _atomic_write_text(path, json.dumps(data, indent=2))
        if read(path) != data:
            raise OSError('Memory verification failed.')
    finally:
        os.close(fd)
