"""Thread-safe /agents activity. Interactive shells opt into a short local
history; embedded clients keep their runs in memory. Live tokens and job
controls are process-local, never restored from disk.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Deque, List, Optional

from .conversations import (
    REDACTION_MARKER, _atomic_write_text, _ensure_private_dir, _index_lock, _scrub_text,
)

KINDS = ("fan-out", "delegate")
STATUSES = ("verified", "blocked", "finished", "failed", "cancelled", "done")
KEEP_FINISHED = 30
LABEL_MAX = 100
_HISTORY_LIMIT = 256 * 1024
# Also catch short bearer headers, quoted assignments and env-var names
# which the general credential guard treats as possible placeholders.
_AUTH = re.compile(
    r"""(?ix)\b(?:bearer\s+\S+|authorization:\s*basic\s+\S+|[a-z]+://[^/\s@]+:[^/\s@]+@"""
    r"""|(?:\w+_)?(?:(?:api|access)[_ -]?key|password|token|secret|passwd)"""
    r"""['"]?\s*[:=]\s*(?:"[^"]*"?|'[^']*'?|\S+))"""
)


@dataclass
class Run:
    token: int
    kind: str  # fan-out | delegate
    label: str  # first line of the task
    model: str  # provider/model (or the preference, for delegate)
    started: float  # time.time()
    ended: Optional[float] = None
    status: str = "running"
    summary: str = ""

    @property
    def running(self) -> bool:
        return self.ended is None

    def seconds(self, now: Optional[float] = None) -> float:
        """Elapsed so far while running, else the duration."""
        end = self.ended if self.ended is not None else (time.time() if now is None else now)
        return max(0.0, end - self.started)


_lock = threading.Lock()
_history_lock = threading.Lock()
_history_path: Optional[Path] = None
_tokens = itertools.count(1)
_running: "OrderedDict[int, Run]" = OrderedDict()
_finished: Deque[Run] = deque(maxlen=KEEP_FINISHED)


def first_line(text: str, limit: int = LABEL_MAX) -> str:
    """The first non-blank line of *text*, cut to *limit* characters."""
    for line in str(text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[:limit - 1] + "…"
    return ""


def _preview(text: str, limit: int = LABEL_MAX) -> str:
    # Scrub before clipping, so the start of a key crossing the right edge
    # cannot slip through. Never scan an entire worker transcript.
    line = first_line(str(text or "").lstrip()[:limit + 256], limit + 256)
    return first_line(_scrub_text(_AUTH.sub(REDACTION_MARKER, line)), limit)


def _read_history(path: Path) -> List[Run]:
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return []
        with path.open("rb") as handle:
            data = handle.read(_HISTORY_LIMIT + 1)
        rows = json.loads(data) if len(data) <= _HISTORY_LIMIT else []
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(rows, list):
        return []
    runs = []
    for row in rows[-KEEP_FINISHED:]:
        if not isinstance(row, dict) or row.get("kind") not in KINDS or row.get("status") not in STATUSES:
            continue
        if not all(isinstance(row.get(k), str) for k in ("label", "model", "summary")):
            continue
        if not all(type(row.get(k)) in (float, int) and 0 <= row[k] < 1e12
                   for k in ("started", "ended")):
            continue
        runs.append(Run(0, row["kind"], _preview(row["label"]), _preview(row["model"]),
                        row["started"], row["ended"], row["status"], _preview(row["summary"], 200)))
    return runs


def enable_history() -> None:
    """Load once at interactive startup. Paints only see in-memory copies."""
    global _history_path
    root = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    path = root / "conch" / "agents" / "activity.json"
    with _history_lock:
        if path == _history_path:
            return
        runs = _read_history(path)
        with _lock:
            _history_path = path
            _finished.clear()
            for run in runs:
                run.token = next(_tokens)
                _finished.append(run)


def _save_run(path: Path, run: Run) -> None:
    try:
        if path.parent.is_symlink():
            return
        _ensure_private_dir(path.parent)
        with _index_lock(path):
            # Another shell may have finished work since this one started.
            runs = _read_history(path)
            runs.append(run)
            rows = [{key: value for key, value in vars(item).items() if key != "token"}
                    for item in runs[-KEEP_FINISHED:]]
            _atomic_write_text(path, json.dumps(rows))
    except OSError:
        # Recording activity must not turn a successful job into a failure.
        pass


def start(kind: str, label: str, model: str = "") -> int:
    """Record a run that has just started; the token :func:`finish` takes."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    label, model = _preview(label), _preview(model)
    with _lock:
        token = next(_tokens)
        _running[token] = Run(token, kind, label, model, time.time())
    return token


def finish(token: int, status: str, summary: str = "") -> None:
    """Record the outcome once. Unknown or already-finished tokens are ignored."""
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    ended = time.time()
    summary = _preview(summary, 200)
    with _history_lock:
        with _lock:
            run = _running.pop(token, None)
            if run is None:
                return
            run.ended = ended
            run.status = status
            run.summary = summary
            _finished.append(run)
        if _history_path is not None:
            _save_run(_history_path, run)


def snapshot() -> List[Run]:
    """Copies of every run: running ones first (oldest first), then the
    finished ones (most recent first)."""
    with _lock:
        running = [replace(run) for run in _running.values()]
        finished = [replace(run) for run in reversed(_finished)]
    return running + finished


def clear() -> None:
    """Reset the in-memory registry and detach history without deleting it."""
    global _history_path
    with _history_lock, _lock:
        _history_path = None
        _running.clear()
        _finished.clear()
