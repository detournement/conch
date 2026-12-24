"""Session-local, redacted tool activity and transcript navigation."""

from __future__ import annotations

import re
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path

from .timeline_actions import (
    OMITTED, REDACTED, answers, clean, clip, code_blocks, copy_text, open_editor,
    references, resolve, transcript_commands, valid_links,
)

_RESULT_CHARS = 8192
_COMMAND_CHARS = 4096
_TRUNCATED = "\n… [activity truncated]"
_DECLINED = ("User declined", "User did not approve")
_SHELL_FAILURE = re.compile(
    r"(?:^|\n)(?:\((?:no output, )?exit code -?[1-9]\d*\)|Command timed out after \d+s"
    r"|Command cancelled|Command interrupted by user\.)\s*$"
)


@dataclass(frozen=True)
class Event:
    number: int
    turn: int
    name: str
    detail: str
    result: str
    failed: bool
    declined: bool
    command: str
    location: str
    recorded_at: str = "unknown"

    @property
    def status(self):
        return "declined" if self.declined else "failed" if self.failed else "done"

    @property
    def label(self):
        return f"{self.name} · {self.status}" + (f" · {clip(self.detail)}" if self.detail else "")

    @property
    def next_action(self):
        if self.declined:
            action = "Review the request; no approval given."
        elif self.failed:
            action = "Check for partial effects before repeating."
        else:
            action = "Verify the result."
        return f"{action} · /feedback wrong @tool:{self.number}"

    def links(self):
        if self.location:
            yield self.location
        yield from references(self.result)

    def matches(self, query):
        return (not query or query in self.name.casefold() or query in self.detail.casefold()
                or query in self.result.casefold())


def groups(events, query="", errors=False):
    """Newest first. Filtering must never merge work across an intervening failure."""
    query = query.casefold()
    rows = []
    last = None
    for item in reversed(events):
        key = None if item.failed or item.declined else (item.turn, item.name)
        merge = key is not None and key == last
        last = key
        if (errors and not item.failed) or not item.matches(query):
            last = None
            continue
        if merge:
            rows[-1].append(item)
        else:
            rows.append([item])
    return rows


def group_label(row):
    item = row[0]
    if len(row) > 1:
        return f"{item.name} ×{len(row)}" + (" · " + clip(item.detail, 56) if item.detail else "")
    return item.label


def _command(raw):
    from .mcp import secret_like_name

    if len(raw) > _COMMAND_CHARS:
        return OMITTED
    return REDACTED if secret_like_name(raw) or clean(raw) != raw else raw


def _details(name, args):
    """Keep just navigation fields. Never serialize bodies, env, headers or arbitrary JSON."""
    if name == "local_shell" and "interpreter" in args:
        return f"{clean(str(args['interpreter']))} cell", "", ""
    if name == "local_shell" and isinstance(args.get("command"), str):
        command = _command(args["command"])
        return command, command, ""
    location = ""
    fields = []
    for key in ("path", "glob", "pattern", "query", "name", "task", "url"):
        value = args.get(key)
        if not isinstance(value, str) or not value:
            continue
        safe = clean(value)
        if key == "path" and name in ("read_file", "write_file", "edit_file"):
            if safe == value and len(value) <= 512 and value.isprintable() and ":" not in value:
                offset = args.get("offset")
                line = offset if type(offset) is int and 0 < offset < 10**9 else 1
                location = safe = f"{value}:{line}"
        fields.append(clip(safe, 512))
    return " · ".join(fields)[:1024], "", location


def _index(value):
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,8}", value) else 0


class Timeline:
    def __init__(self, cwd, config, *, max_events=200):
        self.cwd = Path(cwd).resolve()
        self.config = config
        self._lock = threading.Lock()
        self._events = deque(maxlen=max_events)
        self._turn = self._serial = 0
        self._labels = []

    def clear(self):
        with self._lock:
            self._events.clear()
            self._labels = []
            self._turn += 1  # Never reuse a pending panel action's event number.

    def begin_turn(self):
        with self._lock:
            self._turn += 1
            self._labels = []

    def record(self, name: str, arguments: dict, result: str, failed: bool) -> bool:
        """Return the same failure status the panel uses, even in quiet mode."""
        with self._lock:
            turn = self._turn
        name = clip(clean(name), 80)
        arguments = arguments or {}
        detail, command, location = _details(name, arguments)
        declined = result.startswith(_DECLINED)
        if name == "local_shell":
            failed = (failed or bool(_SHELL_FAILURE.search(result))
                      or result.startswith(("Sandbox unavailable:", "Sandbox error:", "Command failed:")))
        failed = bool(failed and not declined)
        if name == "read_file" and isinstance(arguments.get("path"), str):
            from .filetools import sensitive_path_reason

            if "\0" in arguments["path"] or sensitive_path_reason(str(self.cwd / arguments["path"])):
                result = REDACTED
                location = ""
        result = clean(result)
        if len(result) > _RESULT_CHARS:
            result = result[:_RESULT_CHARS // 2] + _TRUNCATED + "\n" + result[-_RESULT_CHARS // 2:]
        with self._lock:
            if turn != self._turn:
                return failed
            self._serial += 1
            self._events.append(Event(self._serial, turn, name, detail, result, failed,
                                      declined, command, location,
                                      datetime.now().isoformat(" ", timespec="seconds")))
            self._labels = [group_label(row) for row in self._current()[:3]][::-1]
        return failed

    def _current(self):
        return groups([item for item in self._events if item.turn == self._turn])

    def snapshot(self):
        with self._lock:
            return tuple(self._events)

    def turn_events(self):
        """Current turn only. Do not borrow evidence from an earlier task."""
        with self._lock:
            return tuple(item for item in self._events if item.turn == self._turn)

    def latest(self, errors=False) -> str:
        with self._lock:
            return next((item.result for item in reversed(self._events)
                         if not errors or item.failed), "")

    def activity(self) -> list[str]:
        with self._lock:
            return self._labels.copy()

    def summary(self) -> str:
        with self._lock:
            rows = self._current()
        if not rows:
            return ""
        failed = sum(row[0].failed for row in rows)
        labels = []
        if len(rows) > 4:
            labels.append(f"+{len(rows) - 4} earlier groups")
        for row in reversed(rows[:4]):
            item = row[0]
            status = " declined" if item.declined else " failed" if item.failed else ""
            labels.append(item.name + (f" ×{len(row)}" if len(row) > 1 else status))
        if failed and len(rows) > 4:
            labels.append(f"{failed} failure{'s' if failed != 1 else ''}")
        return " · ".join(labels + ["/activity"])

    def describe(self, query="") -> str:
        rows = groups(self.snapshot(), query)
        if not rows:
            return "No matching tool activity." if query else "No tool activity yet."
        lines = ["Tool activity · newest first · owner: named tool · cost: unknown"]
        for row in rows:
            item = row[0]
            lines.append(f"#{item.number} {group_label(row)} · {item.recorded_at}")
            if item.failed:
                lines.append("  " + clip(item.result, 320))
            if row is rows[0] or item.failed or item.declined:
                lines.append("  " + item.next_action)
        return "\n".join(lines)

    async def panel(self, query="", *, input=None, output=None):
        from .timeline_panel import ActivityPanel

        app = ActivityPanel(self, query).build(input=input, output=output)
        return await app.run_async(handle_sigint=False)

    def _targets(self, messages):
        for answer in answers(messages):
            yield from references(answer)
        for event in reversed(self.snapshot()):
            yield from event.links()

    def links(self, messages) -> str:
        """Trusted command hints, not OSC escapes. Only advertise this reply's actions."""
        answer = next(answers(messages), "")
        items = []
        targets = valid_links(self.cwd, references(answer), limit=2)
        if targets:
            items.append("/open 1 · " + clip(targets[0], 52))
            if len(targets) > 1:
                items.append("/open list")
        if next(code_blocks(answer), None):
            items.append("/copy code")
        with self._lock:
            command = next((item.command for item in reversed(self._events)
                            if item.turn == self._turn and item.command), "")
            if command and command not in (OMITTED, REDACTED):
                items.append("/copy command")
        return "  ·  ".join(items)

    def open(self, arg, messages, tool_map) -> str:
        from .notes import _editor_terminal

        terminal = _editor_terminal(tool_map)
        if terminal is None:
            return "/open requires an interactive local terminal."
        value = arg.strip()
        if value == "list" or not value or value.isdigit():
            links = valid_links(self.cwd, self._targets(messages))
            if not links:
                return "No workspace references. Use /open path[:line]."
            if value == "list":
                return "\n".join(f"/open {i}  {link}" for i, link in enumerate(links, 1))
            index = _index(value or "1")
            if not 1 <= index <= len(links):
                return "Unknown file reference. Use /open list."
            value = links[index - 1]
        elif len(value) > 1 and value[0] == value[-1] and value[0] in "`'\"":
            value = value[1:-1]
        try:
            path, line = resolve(self.cwd, value)
        except ValueError as exc:
            return str(exc)
        return open_editor(self.config, terminal, path, line)

    def _snippets(self, kind, messages):
        if kind == "code":
            for answer in answers(messages):
                yield from reversed(list(code_blocks(answer)))
        else:
            commands = [item.command for item in reversed(self.snapshot()) if item.command]
            yield from commands
            # Resumed chats have no in-memory activity before this session.
            for raw in transcript_commands(messages):
                command = _command(raw)
                if command not in commands:
                    yield command

    def copy(self, arg, messages, tool_map) -> str:
        from .notes import _editor_terminal

        if _editor_terminal(tool_map) is None:
            return "/copy requires an interactive local terminal."
        parts = arg.strip().split()
        if parts == ["list"]:
            lines = []
            for kind in ("code", "command"):
                for i, text in enumerate(islice(self._snippets(kind, messages), 10), 1):
                    lines.append(f"/copy {kind} {i}  {clip(clean(text), 72)}")
            return "\n".join(lines) or "No code or commands to copy yet."
        kind = parts.pop(0) if parts and parts[0] in ("command", "code", "tool") else "code"
        index = _index(parts[0]) if parts else 1
        if not index or len(parts) > 1 or (kind == "tool" and not parts):
            return "Use /copy [code|command] [N], /copy tool N or /copy list."
        if kind == "tool":
            event = next((item for item in self.snapshot() if item.number == index), None)
            if event is None:
                return "Activity expired. Reopen /activity."
            text = event.command or event.result
            if _TRUNCATED in text:
                return "Not copied: activity was truncated."
            return copy_text(text, "command" if event.command else "tool result")
        text = next(islice(self._snippets(kind, messages), index - 1, index), None)
        if text is None:
            return f"No such {kind}. Use /copy list."
        return copy_text(text, f"{kind} {index}")
