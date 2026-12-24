"""Private recovery of unsent composer text, never prompt answers or tool output."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path

from .multiline import private_command
from .secretguard import credential_findings


# Reject even incomplete assignments. Drafts may be checkpointed before enough
# of a key has been typed to match the normal credential-length thresholds.
_SENSITIVE = re.compile(
    r"(?i)(?:password|passwd|passphrase|secret|token|api[_ -]?key|access[_ -]?key|"
    r"authorization|credentials?)['\"]?\s*[:=]|\bbearer\s+|\b(?:sk-|gh[pousr]_|github_pat_|"
    r"glpat-|xox[baprso]-|AKIA|ASIA[A-Z0-9]|AIza|ATATT|cap_a2a_)|://[^/\s]+:[^/\s]+@"
)


def private_text(text: str) -> bool:
    # Restored queue entries or a failed provider preflight can contain a
    # previously assembled shell payload, even if the user didn't type '!'.
    return (bool(private_command(text)) or text.lstrip().startswith('!') or 'Shell command:' in text
            or bool(_SENSITIVE.search(text)) or bool(credential_findings(text)))


def _directory(history_file):
    root = Path(history_file).absolute().parent / '.drafts'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise PermissionError('Draft directory must be private')
    return root


def _prefix(conversation):
    return hashlib.sha256(conversation.encode()).hexdigest() + '.'


def delete_drafts(history_file: str, conversation_id: str):
    """Forget this conversation across working directories, without consulting cwd."""
    prefix = _prefix(conversation_id)
    for path in _directory(history_file).iterdir():
        if path.name.startswith(prefix) and re.fullmatch('[a-f0-9]{64}', path.name[len(prefix):]):
            path.unlink(missing_ok=True)


class DraftStore:
    """Blocking operations; callers serialize writes outside the UI thread."""

    def __init__(self, history_file: str, cwd: str):
        self.history_file = history_file
        self.repo = hashlib.sha256(os.fsencode(os.path.realpath(cwd))).hexdigest()

    def _path(self, conversation: str) -> Path:
        return _directory(self.history_file) / (_prefix(conversation) + self.repo)

    def load(self, conversation: str) -> tuple[str, int]:
        if not conversation:
            return '', 0
        path = self._path(conversation)
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                raise PermissionError('Draft file must be private')
            data = json.loads(path.read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            return '', 0
        if not isinstance(data, dict) or not isinstance(data.get('text'), str):
            return '', 0
        text = data['text']
        if private_text(text):
            return '', 0
        position = data.get('cursor')
        if not isinstance(position, int) or not 0 <= position <= len(text):
            position = len(text)
        return text, position

    def save(self, conversation: str, text: str, cursor: int):
        if not conversation:
            return
        path = self._path(conversation)
        if not text.strip() or private_text(text):
            path.unlink(missing_ok=True)
            return
        # Never truncate the current draft in place. mkstemp creates mode 0600.
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump({'text': text, 'cursor': cursor}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)
