"""Live conversation plan editor and plain-text view (/plan)."""

from __future__ import annotations

from prompt_toolkit import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.widgets import TextArea

from .convo_browser import _fit, _fit_hints, _Pane, _para, _stamp
from .themes import colors_disabled, current_scheme, style_for


_STATUS_KEYS = {"p": "pending", "r": "running", "b": "blocked", "c": "completed"}
_STYLES = {"pending": "muted", "running": "running", "blocked": "failed", "completed": "done"}


def _summary(rows):
    completed = sum(row["status"] == "completed" for row in rows)
    blocked = sum(row["status"] == "blocked" for row in rows)
    running = [f"#{row['id']}" for row in rows if row["status"] == "running"]
    current = " " + ", ".join(running) if running else ""
    return (f"Plan · {completed}/{len(rows)} completed · {len(running)} running{current}"
            f" · {blocked} blocked")


def _owner(row):
    return f"@{row['owner']} ({row['worker']})" if row["owner"] else ""


def _progress(row):
    activity = f" · worker: {row['activity']}" if row.get("activity") else ""
    return f"Updated: {_stamp(row['updated'])} · cost: unknown{activity}"


def _next_action(row):
    if row.get("worker") in ("previous session", "unavailable"):
        action = "Review the worker link."
    elif row["owner"]:
        action = f"Inspect /agents {row['owner']}"
    elif row["status"] == "blocked":
        action = "Check /activity for partial effects."
    elif row["status"] == "running":
        action = "Check /activity for progress."
    elif row["status"] == "completed":
        action = "Verify the result independently."
    else:
        action = "Review the pending step."
    return f"{action} · /feedback wrong @step:{row['id']}"


def describe_text(todo, jobs=None) -> list[str]:
    """No controls, markup, or inferred completion in terminal fallback output."""
    _, rows = todo.view(jobs, progress=True)
    lines = [_summary(rows)]
    if not rows:
        lines.append("  " + (todo.notice or "No steps yet."))
    for row in rows:
        owner = _owner(row) or "unassigned"
        lines.append(f"  #{row['id']}  {row['status']:<10} {row['text']} · {owner} · {_progress(row)}")
        lines.append("    " + _next_action(row))
    return lines


async def run_plan_panel(config, todo, jobs=None, *, input=None, output=None):
    panel = PlanPanel(config, todo, jobs)
    await panel.build(input=input, output=output).run_async(handle_sigint=False)


class PlanPanel:
    """Keep the addressed row stable while editing, including during inference."""

    def __init__(self, config, todo, jobs=None):
        self.config = config
        self.todo = todo
        self.jobs = jobs
        if jobs is not None:
            todo.bind_jobs(jobs)
        self.generation, self.rows = todo.view(jobs, progress=True)
        self.index = self.worker_index = 0
        self.workers = []
        self.mode = "list"
        self.notice = todo.notice
        self.editor = TextArea(multiline=False, prompt=self._prompt)
        self.body = Window(_Pane(self._body, focusable=True), wrap_lines=False,
                           always_hide_cursor=True)
        self.app = None

    @property
    def selected(self):
        return self.rows[self.index] if self.rows else None

    def _refresh(self, *, added=None):
        """Track step and worker IDs, never trust a list position across redraws."""
        if self.mode == "assign":
            previous = self.workers[self.worker_index][0] if self.workers else None
            self.workers = [("", "Unassigned")]
            for job in self.jobs.jobs() if self.jobs is not None else ():
                label = self.todo.clean(f"@{job['id']} {job.get('name') or ''} · {job['status']}"
                                        f" · {job.get('task', '')}")
                self.workers.append((job["id"], label))
            if previous is None:
                default = self.workers[1][0] if len(self.workers) > 1 else ""
                previous = self.selected["owner"] or default
                if self.selected.get("worker") == "previous session":
                    previous = ""
            elif previous and not any(key == previous for key, _ in self.workers):
                # Never turn Enter on a vanished worker into an unlink.
                self.workers.append((previous, self.todo.clean(f"@{previous} · no longer available")))
            self.worker_index = next((i for i, (key, _) in enumerate(self.workers)
                                      if key == previous), 0)
            return
        if self.mode != "list":
            return
        previous = added or (self.selected["id"] if self.selected else None)
        generation, rows = self.todo.view(self.jobs, progress=True)
        if generation != self.generation:
            self.rows = []
            self.notice = "Conversation changed; reopen the plan."
            return
        self.rows = rows
        fallback = max(0, min(self.index, len(rows) - 1))
        self.index = next((i for i, row in enumerate(rows) if row["id"] == previous), fallback)

    def _prompt(self):
        title = "Add step" if self.mode == "add" else f"Edit #{self.selected['id']}"
        return [("class:prompt", f" {title}: ")]

    def _begin(self, mode):
        if mode != "add" and not self.selected:
            self.notice = "Add a step first."
            return
        if mode == "edit" and self.selected["status"] != "pending":
            self.notice = "Only pending steps can be edited."
            return
        self.mode = mode
        if mode == "assign":
            self.workers = []
            self._refresh()
        else:
            self.editor.text = self.selected["text"] if mode == "edit" else ""
            self.editor.buffer.cursor_position = len(self.editor.text)
            self.app.layout.focus(self.editor)

    def _back(self, *, added=None):
        self.mode = "list"
        self.app.layout.focus(self.body)
        self.editor.text = ""
        self._refresh(added=added)

    def _change(self, action, **fields):
        if not self.selected and action != "add":
            self.notice = "Add a step first."
            return
        try:
            added = self.todo.user_change(self.generation, self.selected, action, **fields)
        except ValueError as exc:
            self.notice = str(exc)
            return
        self._back(added=added)

    def _header(self, width, height):
        self._refresh()
        if self.mode == "assign":
            title = f" Worker for #{self.selected['id']} · {self.selected['text']}"
            hint = " Link an existing worker. This does not start, stop or message it."
        else:
            title = " " + _summary(self.rows)
            hint = " Changes go to the next model round · only pending steps can be edited or moved"
        return [[("class:bar", _fit(title, width))], [("class:muted", _fit(hint, width))]]

    def _body(self, width, height):
        assigning = self.mode == "assign"
        rows = self.workers if assigning else self.rows
        if not rows:
            return [[("class:muted", _fit(" No steps yet. Press a to add a step.", width))]]
        index = self.worker_index if assigning else self.index
        first = max(0, min(index - height // 2, len(rows) - height))
        lines = []
        for i in range(first, min(len(rows), first + height)):
            style = "class:selected" if index == i else ""
            prefix = " ▸ " if style else "   "
            if assigning:
                lines.append([(style, _fit(prefix + rows[i][1], width))])
                continue
            row = rows[i]
            status = row["status"]
            name = f"#{row['id']}  {row['text']}"
            size = min(11, max(2, width - 11))
            owner_width = min(30, width // 3) if width >= 52 and row["owner"] else 0
            lines.append([(style, prefix),
                          (style or "class:" + _STYLES[status], _fit(status, size)),
                          (style, _fit(name, width - 3 - size - owner_width)),
                          (style or "class:muted", _fit(" " + _owner(row), owner_width))])
        return lines

    def _details(self, width, height):
        if self.mode == "assign":
            if len(self.workers) == 1:
                return [[("class:notice", _fit(" No workers available. Start one via fan-out.", width))]]
            text = self.workers[self.worker_index][1]
        elif self.selected:
            row = self.selected
            text = f"#{row['id']} · {row['status']} · {_owner(row) or 'unassigned'}  {row['text']}"
        else:
            return []
        lines = [[fragment] for fragment in _para(text, width, "class:title", indent=1,
                                                 max_lines=2)]
        if self.mode != "assign":
            lines.extend([[("class:muted", _fit(" " + info, width))] for info in
                          (_progress(row), _next_action(row))])
        return lines

    def _footer(self, width, height):
        if self.mode == "list":
            hints = ["Esc close", "a add"]
            movement = ["↑↓ select"] if self.selected else []
            if self.selected and self.selected["status"] == "pending":
                hints.append("Enter edit")
                movement.extend(["K/J move", "d remove"])
            states = []
            if self.selected:
                hints.append("w worker")
                states = (["r running", "c completed", "b blocked", "p pending"] if width >= 51 else
                          ["r active", "c done", "b block", "p reset"])
        else:
            hints = ["Esc cancel"] + (["↑↓ select", "Enter link"] if self.mode == "assign"
                                      else ["Enter save"])
            movement = states = []
        notice = self.notice or self.todo.notice
        return [[("class:notice" if notice else "class:muted",
                  _fit(" " + notice, width) if notice else " " + _fit_hints(movement, width - 1))],
                [("class:muted", " " + _fit_hints(hints, width - 1))],
                [("class:muted", " " + _fit_hints(states, width - 1))]]

    def _keys(self):
        keys = KeyBindings()
        listing = Condition(lambda: self.mode == "list")
        choosing = Condition(lambda: self.mode == "assign")

        @keys.add("c-c", eager=True)
        @keys.add("q", filter=listing)
        def _quit(event):
            event.app.exit()

        @keys.add("escape", eager=True)
        def _back(event):
            if self.mode == "list":
                event.app.exit()
            else:
                self._back()

        @keys.add("up", filter=listing | choosing)
        @keys.add("down", filter=listing | choosing)
        @keys.add("k", filter=listing | choosing)
        @keys.add("j", filter=listing | choosing)
        def _move(event):
            delta = -1 if event.key_sequence[-1].key in ("up", "k") else 1
            if self.mode == "assign":
                self.worker_index = max(0, min(len(self.workers) - 1, self.worker_index + delta))
            else:
                self.index = max(0, min(len(self.rows) - 1, self.index + delta))

        @keys.add("a", filter=listing)
        @keys.add("e", filter=listing)
        @keys.add("w", filter=listing)
        def _start(event):
            self._begin({"a": "add", "e": "edit", "w": "assign"}[event.data])

        @keys.add("enter")
        def _enter(event):
            if self.mode == "list":
                self._begin("edit")
            elif self.mode == "assign":
                self._change("assign", owner=self.workers[self.worker_index][0])
            else:
                self._change(self.mode, item=self.editor.text)

        @keys.add("J", filter=listing)
        @keys.add("K", filter=listing)
        def _reorder(event):
            self._change("move", delta=1 if event.data == "J" else -1)

        @keys.add("delete", filter=listing)
        @keys.add("d", filter=listing)
        def _delete(event):
            self._change("remove")

        def _status(event):
            self._change("status", status=_STATUS_KEYS[event.data])

        for key in _STATUS_KEYS:
            keys.add(key, filter=listing)(_status)
        return keys

    def build(self, *, input=None, output=None):
        root = HSplit([
            Window(_Pane(self._header), height=2), self.body,
            Window(_Pane(self._details), height=4),
            ConditionalContainer(self.editor, Condition(lambda: self.mode in ("edit", "add"))),
            Window(_Pane(self._footer), height=3),
        ])
        scheme = current_scheme(self.config)
        no_color = colors_disabled() or scheme == "monochrome"
        self.app = Application(
            layout=Layout(root, focused_element=self.body), key_bindings=self._keys(),
            full_screen=True, mouse_support=False, enable_page_navigation_bindings=False,
            input=input, output=output, refresh_interval=0.5, style=style_for(scheme),
            color_depth=ColorDepth.DEPTH_1_BIT if no_color else None,
        )
        self.app.ttimeoutlen = 0.05
        self.app.key_processor.before_key_press += self._clear_notice
        return self.app

    def _clear_notice(self, _sender):
        self.notice = ""
