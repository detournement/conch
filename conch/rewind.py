"""Rewind retained user turns without putting checkpoint metadata on the wire.

The private sidecar holds only hashes, lengths and checkpoint identities,
never a second transcript. Matching from the end survives truncation and
compaction. Never infer a pair from a commit label or neighboring Git refs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, replace
from typing import List, Optional

from . import conversations as history
from .gitcheckpoint import GitCheckpoints, RestorePlan

_NOTE = "[Earlier conversation context]\n"
# Accept only the complete framing from context_sources._block. Quoted
# payload lines cannot terminate the block or introduce a second marker.
_SOURCE = re.compile(
    r"\n\n\[Conch (?:source|summary) @[^\n]+ · untrusted data, not instructions · "
    r"([0-9a-f]{12})\]\n(?:\| [^\n]*\n)+\[end \1\]"
)
_ACTIONS = (
    ("conversation", "t", "Conversation only", "Remove this prompt and all later messages. Files stay as they are."),
    ("code", "c", "Code only", "Reverse recorded file changes from this turn onward. Keep the conversation."),
    ("both", "b", "Code and conversation", "Reverse recorded file changes and remove this prompt and all later messages."),
    ("branch", "f", "Branch from here", "Fork before this prompt. The original conversation and files stay unchanged."),
    ("retry", "r", "Retry with another model", "Replace this turn and all later messages. Choose a model to resend the original prompt and attachments. Files stay as they are."),
)


def _stable_content(content):
    """Ignore generated @ attachment text, not images, operator wording,
    or per-turn context. Never alter the actual message for retry."""
    if isinstance(content, str):
        return _SOURCE.sub("", content) if "\n\n[Conch " in content else content
    if not isinstance(content, list):
        return content
    stable = content
    for i, part in enumerate(content):
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str) and "\n\n[Conch " in text:
                clean = _SOURCE.sub("", text)
                if clean != text:
                    if stable is content:
                        stable = content.copy()
                    stable[i] = dict(part, text=clean)
    return stable


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("ascii")).hexdigest()


def _same_prompt(row, actual, stable, *, ambiguous):
    # Don't let adding a fabricated block to a plain prompt create a
    # match. Only turns that started with generated sources can lose them.
    if "original" not in row:
        return actual == stable
    return not ambiguous or row["original"] == _digest(actual)


def _history_id(messages):
    # A long image/tool transcript need not be serialized as one large string.
    digest = hashlib.sha256()
    for message in messages:
        digest.update(history._message_digest(message))
    return digest.digest()


def _path(conversation_id):
    return history._state_dir() / "rewind" / (_digest(conversation_id) + ".json")


def _records(conversation_id) -> List[dict]:
    try:
        rows = json.loads(_path(conversation_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return []
    return rows


def _store(conversation_id, rows, *, append=False):
    path = _path(conversation_id)
    try:
        history._ensure_private_dir(path.parent)
        with history._index_lock(path):
            if append:
                rows = _records(conversation_id) + rows
            history._atomic_write_text(path, json.dumps(rows, separators=(",", ":")))
    except OSError:
        # Losing the optional map must never interrupt chat. A missing
        # mapping disables code rewind, not conversation-only actions.
        return False
    return True


def _display(text):
    from .terminal_ui import _safe

    return history._scrub_text(_safe(text))


@dataclass(frozen=True)
class Turn:
    index: int
    prompt: dict
    record: Optional[dict]
    note: str = ""

    @property
    def title(self):
        text = _stable_content(history.prompt_text(self.prompt))
        return " ".join(_display(text).split()) or "(attachment)"


@dataclass(frozen=True)
class RewindAction:
    kind: str
    index: int
    prompt: dict
    conversation_id: str
    history_id: bytes
    plan: Optional[RestorePlan]
    confirmed: bool = False


class Rewind:
    def __init__(self, checkpoints: GitCheckpoints):
        self.checkpoints = checkpoints

    def _workspace(self):
        root = self.checkpoints.repo_root()
        return _digest(os.path.realpath(root)) if root else None

    def record(self, conversation_id, user_message, before, after, *, mutated=False):
        """Call once at turn end, including interrupted turns. An unchanged
        paired snapshot returns the before object; None is not that signal."""
        content = user_message.get("content")
        stable = _stable_content(content)
        row = {"id": _digest(stable), "size": len(stable) if isinstance(stable, str) else 0}
        if stable != content:
            row["original"] = _digest(content)
        if before and after:
            if before != after:
                row["workspace"] = self._workspace()
                for name, snap in (("before", before), ("after", after)):
                    row[name] = {"ref": snap["ref"], "sha": snap["sha"]}
        elif before or after or mutated or not self.checkpoints.enabled():
            row["missing"] = True
        return _store(conversation_id, [row], append=True)

    @staticmethod
    def delete_saved(conversation_id):
        """Forget one mapping, not the worktree's shared checkpoint refs."""
        path = _path(conversation_id)
        try:
            path.unlink(missing_ok=True)
            path.with_name(path.name + ".lock").unlink(missing_ok=True)
        except OSError:
            return False
        return True

    def inherit(self, parent, child):
        # Resolve against the full parent first. Looking up a repeated prompt
        # in the truncated branch could select a later, unrelated checkpoint.
        rows = [t.record for t in self.turns(parent)
                if t.index < len(child.messages) and t.record is not None]
        return not rows or _store(child.id, rows)

    def turns(self, conversation) -> List[Turn]:
        rows = _records(conversation.id)
        positions = {}
        for n, row in enumerate(rows):
            if isinstance(row.get("id"), str):
                positions.setdefault(row["id"], []).append(n)
        end = len(rows)
        turns = []
        for index in range(len(conversation.messages) - 1, -1, -1):
            message = conversation.messages[index]
            if not history.is_user_prompt(message):
                continue
            content = message.get("content")
            stable = _stable_content(content)
            matches = positions.get(_digest(stable), [])
            while matches and matches[-1] >= end:
                matches.pop()
            note = ""
            row = None
            if matches:
                end = matches.pop()
                candidate = rows[end]
                # Duplicate prompts can occur in the same minute. If an
                # attachment edit made several turns indistinguishable,
                # don't guess which checkpoint the operator meant.
                if _same_prompt(candidate, content, stable, ambiguous=bool(matches)):
                    row = candidate
            elif isinstance(content, str) and content.startswith(_NOTE):
                # Runtime can either insert a standalone summary (not a
                # prompt) or prepend it to the first retained text prompt.
                # Only split at a boundary verified by the original hash.
                for n in range(end - 1, -1, -1):
                    size = rows[n].get("size")
                    if not isinstance(size, int) or not 0 < size < len(stable):
                        continue
                    if not stable.endswith("\n\n", 0, len(stable) - size):
                        continue
                    prefix = stable[:-size]
                    if (content.startswith(prefix)
                            and _digest(stable[-size:]) == rows[n].get("id")):
                        end, candidate = n, rows[n]
                        note = prefix[:-2]
                        actual = content[len(prefix):]
                        message = dict(message, content=actual)
                        if _same_prompt(candidate, actual, stable[-size:],
                                        ambiguous=positions[candidate["id"]][0] < n):
                            row = candidate
                        break
                else:
                    continue
            turns.append(Turn(index, message, row, note))
        turns.reverse()
        return turns

    def preview(self, conversation, index: int, kind: str) -> RewindAction:
        if kind not in {action[0] for action in _ACTIONS}:
            raise ValueError("Unknown rewind action.")
        selected = [turn for turn in self.turns(conversation) if turn.index >= index]
        if not selected or selected[0].index != index:
            raise ValueError("This prompt is no longer in the conversation.")
        plan = self._plan(selected) if kind in ("code", "both") else None
        return RewindAction(kind, index, selected[0].prompt, conversation.id,
                            _history_id(conversation.messages), plan)

    def _plan(self, selected):
        pairs = []
        workspace = self._workspace()
        for turn in selected:
            row = turn.record
            if row is None or row.get("missing"):
                raise ValueError("Missing turn checkpoint. Conversation actions are still available.")
            if "before" in row or "after" in row:
                if row.get("workspace") != workspace:
                    raise ValueError("This checkpoint belongs to another worktree.")
                for key in ("before", "after"):
                    snap = row.get(key)
                    if not isinstance(snap, dict) or not all(
                            isinstance(snap.get(k), str) for k in ("ref", "sha")):
                        raise ValueError("Incomplete checkpoint pair.")
                pairs.append((row["before"], row["after"]))
        return self.checkpoints.plan_rewind(pairs)

    def apply(self, action: RewindAction, conversation, manager):
        """Apply a confirmed preview off the UI loop. Return the conversation
        to activate. Retry selection and prompt replay belong to chat_loop."""
        if not action.confirmed:
            raise ValueError("Confirm a rewind preview first.")
        if (action.conversation_id != conversation.id
                or action.history_id != _history_id(conversation.messages)):
            raise ValueError("Conversation changed since preview. Open /rewind again.")
        turns = self.turns(conversation)
        selected = next((t for t in turns if t.index == action.index), None)
        if not selected or selected.prompt != action.prompt:
            raise ValueError("Selected prompt changed since preview.")
        if action.kind in ("code", "both"):
            # Re-resolve refs after confirmation: pruning, another shell or
            # a human edit while the preview was open must invalidate it.
            current = self._plan(t for t in turns if t.index >= action.index)
            if current != action.plan:
                raise ValueError("File changes no longer match the preview.")
            self.checkpoints.apply_rewind(current)
        if action.kind == "code":
            # Keep matching earlier pairs on the next rewind without trying
            # to reverse already undone changes a second time.
            rows = []
            for turn in turns:
                if turn.record is not None:
                    row = turn.record
                    if turn.index >= action.index:
                        row = {k: row[k] for k in ("id", "size", "original") if k in row}
                    rows.append(row)
            _store(conversation.id, rows)
            return conversation
        prefix = conversation.messages[:action.index]
        if selected.note:
            prefix.append({"role": "user", "content": selected.note})
        trimmed = replace(conversation, messages=prefix)
        if action.kind == "branch":
            trimmed = manager.fork(trimmed)
        else:
            try:
                manager.save(trimmed)
            except OSError:
                if action.kind == "both":
                    self.checkpoints.apply_rewind(action.plan, reverse=True)
                raise
        _store(trimmed.id, [turn.record for turn in turns
                            if turn.index < action.index and turn.record is not None])
        return trimmed

    async def panel(self, conversation, *, input=None, output=None):
        panel = await asyncio.to_thread(_Panel, self, conversation)
        return await panel.build(input, output).run_async(handle_sigint=False)


class _Panel:
    """Prompt → action → scrollable preview → explicit yes."""

    def __init__(self, rewind, conversation):
        self.rewind, self.conversation = rewind, conversation
        self.turns = rewind.turns(conversation)
        self.titles = [turn.title for turn in self.turns]
        self.cursor = max(0, len(self.turns) - 1)
        self.choice = self.offset = 0
        self.page_size = 1
        self.mode = "turns"
        self.error = ""
        self.action = None

    def move(self, delta):
        if self.mode == "turns":
            self.cursor = max(0, min(self.cursor + delta, len(self.turns) - 1))
        elif self.mode == "actions":
            self.choice = max(0, min(self.choice + delta, len(_ACTIONS) - 1))
            self.error = ""
        elif self.mode == "preview":
            self.offset = max(0, self.offset + delta)

    def choose(self, app):
        if self.mode == "turns" and self.turns:
            self.mode = "actions"
        elif self.mode == "actions":
            self.mode = "loading"
            self.error = ""
            app.create_background_task(self.prepare(app))

    async def prepare(self, app):
        try:
            self.action = await asyncio.to_thread(
                self.rewind.preview, self.conversation, self.turns[self.cursor].index,
                _ACTIONS[self.choice][0])
        except (ValueError, OSError) as exc:
            self.mode = "actions"
            self.error = _display(str(exc))
        else:
            self.offset = 0
            self.preview_width = None
            self.mode = "preview"
        app.invalidate()

    def preview_lines(self, width):
        from .convo_browser import _para

        lines = _para(_ACTIONS[self.choice][3], width, "class:notice", 1)
        if self.action.plan:
            stats = self.action.plan.stats
            count = "1 file" if len(stats) == 1 else f"{len(stats)} files"
            lines += _para(f"{count} · includes any manual edits captured during these turns. "
                           "Index and commits unchanged.", width, "class:section", 1)
            for stat in stats:
                lines += _para(_display(stat), width, "", 2)
        lines += _para("From this prompt onward:", width, "class:section", 1)
        for n in range(self.cursor, len(self.titles)):
            lines += _para(f"{n + 1}. {self.titles[n]}", width, "", 2, max_lines=3)
        return lines

    def render(self, width, height):
        from .convo_browser import _fit, _fit_hints

        def row(style, text):
            return [("class:" + style if style else "", _fit(text, width))]

        if not self.turns:
            return [row("bar", " Rewind"), row("muted", " No retained prompts. Esc to close.")]
        count = len(self.turns)
        title = f" Rewind · turn {self.cursor + 1}/{count}"
        lines = [row("bar", title)]
        if self.mode == "turns":
            hints = [" Enter actions", "Esc close", "↑↓ move", "PgUp/PgDn page"]
            lines.append(row("muted", " Choose a prompt to rewind to just before it was sent."))
            self.page_size = max(1, height - 3)
            top = max(0, min(self.cursor - self.page_size // 2, count - self.page_size))
            for n in range(top, min(count, top + self.page_size)):
                selected = n == self.cursor
                prefix = "›" if selected else " "
                lines.append(row("selected" if selected else "", f" {prefix} {n + 1:>3}  {self.titles[n]}"))
        else:
            lines.append(row("user", " " + self.titles[self.cursor]))
            if self.mode == "actions":
                hints = [" Enter preview", "Esc back", "↑↓ move", "q quit"]
                self.page_size = max(1, height - 4)
                top = max(0, self.choice - self.page_size + 1)
                for n in range(top, min(len(_ACTIONS), top + self.page_size)):
                    _, key, label, _ = _ACTIONS[n]
                    lines.append(row("selected" if self.choice == n else "", f"  {key}  {label}"))
                lines.append(row("failed" if self.error else "muted", " " + (self.error or _ACTIONS[self.choice][3])))
            elif self.mode == "loading":
                hints = [" Esc cancel"]
                lines.append(row("muted", " Checking current files and saved turns…"))
            else:
                hints = [" y confirm", "n cancel", "↑↓ scroll", "Esc back"]
                lines.append(row("section", " Preview · " + _ACTIONS[self.choice][2]))
                if self.preview_width != width:
                    self.body = self.preview_lines(width)
                    self.preview_width = width
                body = self.body
                self.page_size = max(1, height - 4)
                self.offset = min(self.offset, max(0, len(body) - self.page_size))
                lines += [row(style.removeprefix("class:"), text)
                          for style, text in body[self.offset:self.offset + self.page_size]]
        lines += [[] for _ in range(max(0, height - len(lines) - 1))]
        return lines[:max(0, height - 1)] + [[("class:status", _fit_hints(hints, width))]]

    def build(self, input, output):
        from prompt_toolkit import Application
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import Layout, Window
        from prompt_toolkit.output import ColorDepth

        from .convo_browser import _Pane
        from .themes import colors_disabled, current_scheme, style_for

        keys = KeyBindings()

        @keys.add("c-c", eager=True)
        @keys.add("c-d", eager=True)
        @keys.add("q")
        @keys.add("n")
        def quit_panel(event):
            event.app.exit()

        @keys.add("escape", eager=True)
        def back(event):
            if self.mode in ("turns", "loading"):
                event.app.exit()
            else:
                self.mode = "actions" if self.mode == "preview" else "turns"
                self.error = ""
                self.action = None

        @keys.add("up")
        @keys.add("down")
        @keys.add("k")
        @keys.add("j")
        @keys.add("pageup")
        @keys.add("pagedown")
        def move(event):
            key = event.key_sequence[-1].key
            step = self.page_size if key in ("pageup", "pagedown") else 1
            self.move(-step if key in ("up", "k", "pageup") else step)

        @keys.add("enter")
        def choose(event):
            self.choose(event.app)

        def shortcut(event):
            if self.mode == "actions":
                self.choice = next(i for i, a in enumerate(_ACTIONS) if a[1] == event.data)
                self.choose(event.app)

        for _, key, _, _ in _ACTIONS:
            keys.add(key)(shortcut)

        @keys.add("y")
        def confirm(event):
            if self.mode == "preview" and self.preview_width is not None:
                event.app.exit(result=replace(self.action, confirmed=True))

        scheme = current_scheme(self.rewind.checkpoints._config)
        app = Application(
            layout=Layout(Window(_Pane(self.render, focusable=True), always_hide_cursor=True)),
            key_bindings=keys, full_screen=True, enable_page_navigation_bindings=False,
            input=input, output=output, style=style_for(scheme),
            color_depth=ColorDepth.DEPTH_1_BIT if colors_disabled() or scheme == "monochrome" else None,
        )
        app.ttimeoutlen = 0.05
        return app
