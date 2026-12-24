"""Local-only feedback reports. The caller locks and saves the private record."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import __version__
from .continuity import _clean
from .secretguard import credential_findings


# Only the user's explicit minimal example gets here, never a transcript or the
# correction itself. In addition to the handoff scrubber, mask assignments,
# environment references, addresses and paths, including quoted paths.
_PRIVATE = re.compile(
    r'''(?ix)
    (?:\b[\w.-]+\s*=|\b(?:customer|client|account|email|user|host|token|secret|password|api[_-]?key)\b\s*:?\s+(?:is\s+)?)\s*
        (?:"[^"\n]*"|'[^'\n]*'|\S+)
    | "[^"\n]*[/\\@][^"\n]*" | '[^'\n]*[/\\@][^'\n]*'
    | (?<!\S)\S*[/\\@$]\S* | \b(?:\d{1,3}\.){3}\d{1,3}\b
    '''
)
_STALE = 'Report preview missing or changed. Preview again before exporting.'
_EXISTS = 'Report destination already exists. Move it aside before previewing again.'
_CHANGED = 'Local report changed. Move it aside before forgetting this feedback.'


def _example(text: str) -> str:
    if len(text) > 2000:
        raise ValueError('Use a minimal reproduction of at most 2000 characters.')
    # Remove entire URLs before the handoff scrubber masks just the userinfo.
    text = _PRIVATE.sub('[redacted]', text)
    text = _clean(text).replace('[credential redacted]', '[redacted]').strip()
    if credential_findings(text):
        raise ValueError('Remove credentials from the reproduction before previewing.')
    return text


def _payload(record, example):
    stage = record['target'].partition(':')[0]
    if (stage not in ('workspace', 'reply', 'step', 'job', 'worker', 'tool', 'plugin') or
            record['rating'] not in ('helpful', 'wrong', 'blocked')):
        raise ValueError('Invalid feedback context.')
    data = {'conch_version': __version__, 'stage': stage, 'rating': record['rating']}
    plugin = record.get('plugin') or {}
    metadata = {}
    for key, pattern in (('name', r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}'),
                         ('version', r'unversioned|v?[0-9][A-Za-z0-9+_.-]{0,63}'),
                         ('digest', r'[a-f0-9]{64}')):
        value = plugin.get(key)
        if isinstance(value, str) and re.fullmatch(pattern, value) and not credential_findings(value):
            metadata[key] = value
    if 'name' in metadata:
        data['plugin'] = metadata
    if example:
        data['reproduction'] = example
    return json.dumps(data, indent=2, sort_keys=True) + '\n'


def _destination(record, directory):
    if not re.fullmatch(r'[0-9a-f]{12}', record['id']):
        raise ValueError('Invalid feedback ID.')
    path = directory.absolute() / 'reports' / (record['id'] + '.json')
    if not str(path).isprintable() or _clean(str(path)) != str(path):
        raise ValueError('Cannot safely display report destination.')
    return path


@contextmanager
def _directories(directory):
    """Hold the checked directory descriptors through the operation."""
    with ExitStack() as stack:
        def opened(name, parent=None):
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise PermissionError('Report directories must be private and owned by you.')
            return fd

        root = opened(directory)
        try:
            reports = opened('reports', root)
        except FileNotFoundError:
            reports = None
        yield root, reports, opened


def _identity(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino]


def _token(report, record, path, payload, root, reports):
    # Rotate even on an identical edit. Bind consent to the displayed bytes,
    # destination, original target (not exported) and existing directory pins.
    pin = [report['nonce'], record['target'], str(path), payload, _identity(root),
           _identity(reports) if reports is not None else None]
    return hashlib.sha256(json.dumps(pin).encode()).hexdigest()[:16]


def preview(record: dict, reproduction: str, directory: Path) -> str:
    path = _destination(record, directory)
    example = _example(reproduction)
    payload = _payload(record, example)
    report = {'reproduction': example, 'nonce': secrets.token_hex(16)}
    with _directories(directory) as (root, reports, _):
        if reports is not None:
            try:
                os.stat(path.name, dir_fd=reports, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError(_EXISTS)
        token = report['token'] = _token(report, record, path, payload, root, reports)
    record['report'] = report
    return (f'Local destination: {path} (nothing sent)\n{payload}'
            f'Check for private data. Edit: /feedback report {record["id"]} [reproduction]\n'
            f'/feedback export {record["id"]} {token}')


def export(record: dict, token: str, directory: Path) -> str:
    report = record.get('report')
    if not report or not token or token != report.get('token'):
        raise ValueError(_STALE)
    path = _destination(record, directory)
    payload = _payload(record, report['reproduction'])
    with _directories(directory) as (root, reports, opened):
        if token != _token(report, record, path, payload, root, reports):
            raise ValueError(_STALE)
        if reports is None:
            os.mkdir('reports', 0o700, dir_fd=root)
            reports = opened('reports', root)
        # Link a complete private file into place without replacing any entry,
        # even if something appeared between preview and confirmation.
        tmp = secrets.token_hex(16)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=reports)
        try:
            with os.fdopen(fd, 'wb') as out:
                data = payload.encode('ascii')
                out.write(data)
                out.flush()
                os.fsync(fd)
                identity = _identity(fd)
            try:
                os.link(tmp, path.name, src_dir_fd=reports, dst_dir_fd=reports)
            except FileExistsError:
                raise ValueError(_EXISTS) from None
        finally:
            os.unlink(tmp, dir_fd=reports)
        record['report'] = {'exported': True, 'file': identity, 'directory': _identity(reports),
                            'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    return f'Exported local report: {path} (nothing sent)'


def _remove_export(report, name, reports):
    try:
        info = os.stat(name, dir_fd=reports, follow_symlinks=False)
    except FileNotFoundError:
        return  # The user already removed the export.
    if (_identity(reports) != report['directory'] or not stat.S_ISREG(info.st_mode)
            or [info.st_dev, info.st_ino] != report['file'] or info.st_nlink != 1
            or info.st_size != report['size']):
        raise ValueError(_CHANGED)
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=reports)
    with os.fdopen(fd, 'rb') as src:
        if (_identity(fd) != report['file'] or
                hashlib.sha256(src.read(info.st_size + 1)).hexdigest() != report['sha256']):
            raise ValueError(_CHANGED)
        os.unlink(name, dir_fd=reports)


def remove(record: dict, directory: Path) -> None:
    """Forget only our own unmodified export; a pending preview owns no file."""
    report = record.get('report') or {}
    if report.get('exported'):
        path = _destination(record, directory)
        with _directories(directory) as (_, reports, _):
            if reports is not None:
                _remove_export(report, path.name, reports)
    record.pop('report', None)
