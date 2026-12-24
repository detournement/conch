"""Full-screen /activity browser. Return actions to the foreground command loop."""

from __future__ import annotations

import re

from prompt_toolkit import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.widgets import TextArea

from .convo_browser import _Pane, _fit, _fit_hints, _highlight, _para
from .themes import colors_disabled, current_scheme, style_for
from .timeline import group_label, groups
from .timeline_actions import clean, clip, valid_links


class ActivityPanel:
    def __init__(self, history, query=""):
        self.history = history
        self.events = history.snapshot()
        self.expanded = set()
        self.failures = self.editing = self.view = False
        self.query = clean(query)
        self.search = TextArea(multiline=False, prompt=" Search: ")
        self.notice = ""
        self.page_size = 1
        self.index = 0
        self._filter(self.query)
        self.search.buffer.on_text_changed += lambda buffer: self._filter(buffer.text)

    def _filter(self, query):
        self.pattern = re.compile(re.escape(query), re.I) if query else None
        self.matches = groups(self.events, query, self.failures)
        self._rows(0)

    def _rows(self, index):
        self.rows = []
        self.children = set()
        for row in self.matches:
            self.rows.append(row)
            if len(row) > 1 and row[0].number in self.expanded:
                self.children.update(range(len(self.rows), len(self.rows) + len(row)))
                self.rows.extend([event] for event in row)
        self._select(index)

    def _select(self, index):
        self.index = max(0, min(index, len(self.rows) - 1))
        self.link_index = 0
        self.links = None
        self.offset = self.view_width = 0
        self.lines = []

    @property
    def selected(self):
        return self.rows[self.index][0] if self.rows else None

    def _links(self):
        if self.links is None:
            self.links = valid_links(self.history.cwd, self.selected.links()) if self.selected else []
        return self.links

    def _enter(self):
        if self.view:
            self.view = False
        elif self.rows:
            row = self.rows[self.index]
            if len(row) == 1:
                self.view = True
            else:
                self.expanded.symmetric_difference_update([row[0].number])
                self._rows(self.index)

    def _move(self, delta):
        if self.view:
            self.offset = max(0, min(self.offset + delta, len(self.lines) - self.page_size))
        else:
            self._select(self.index + delta)

    def _header(self, width, height):
        title = " Tool activity · " + ("failures" if self.failures else "all")
        if self.view:
            title += f" · #{self.selected.number} {self.selected.name}"
        else:
            title += f" · {sum(map(len, self.matches))}/{len(self.events)} · newest first · r refresh"
        if self.query and not self.editing:
            title += f" · /{self.query}"
        return [[("class:bar", _fit(title, width))]]

    def _details(self, width, height):
        event = self.selected
        if not event:
            return []
        links = [] if self.editing else self._links()
        action = "c command" if event.command else "c output"
        if links:
            action += f" · o open {links[self.link_index]}"
            if len(links) > 1:
                action += f" · Tab {self.link_index + 1}/{len(links)}"
        if self.view:
            info = f"Lines {self.offset + 1}–{min(len(self.lines), self.offset + self.page_size)}/{len(self.lines)}"
        else:
            info = clip(event.result, max(1, width - 2)) or "(no output)"
        progress = f"{event.recorded_at} · {event.status} · cost: unknown · owner: {event.name}"
        return [_highlight(_fit(" " + info, width), "class:failed" if event.failed else "class:muted", self.pattern),
                [("class:muted", _fit(" " + progress, width))],
                [("class:muted", _fit(" " + event.next_action, width))],
                [("class:current", _fit(" " + action, width))]]

    def _body(self, width, height):
        self.page_size = max(1, height)
        if not self.rows:
            message = "No matching activity." if self.events else "No tool activity yet."
            return [[("class:muted", _fit(" " + message, width))]]
        if self.view:
            if self.view_width != width:
                event = self.selected
                self.lines = _para(event.detail, width, "class:title", 1) if event.detail else []
                self.lines += _para(event.result or "(no output)", width,
                                    "class:failed" if event.failed else "", 1)
                if self.pattern and not self.view_width:
                    hit = next((i for i, (_, text) in enumerate(self.lines) if self.pattern.search(text)), 0)
                    self.offset = max(0, hit - 1)
                self.view_width = width
                self._move(0)
            return [_highlight(text, style, self.pattern)
                    for style, text in self.lines[self.offset:self.offset + height]]

        # Failure output is visible without a keystroke. Keep the selected
        # heading on screen even in a tiny terminal or a failure-only search.
        rendered = []
        before = []
        for index in range(self.index, -1, -1):
            before[:0] = self._row(index, width)
            if len(before) >= max(1, height // 2):
                break
        rendered.extend(before)
        for index in range(self.index + 1, len(self.rows)):
            if len(rendered) >= height:
                break
            rendered.extend(self._row(index, width))
        return rendered[:height]

    def _row(self, index, width):
        row = self.rows[index]
        event = row[0]
        if len(row) > 1:
            marker = "▾" if event.number in self.expanded else "▸"
        elif index in self.children:
            marker = "  └" if index + 1 not in self.children else "  ├"
        else:
            marker = "!" if event.failed else "–" if event.declined else "·"
        style = "class:failed" if event.failed else "class:muted" if event.declined else ""
        if index == self.index:
            style += " class:selected"
        label = f" {marker} #{event.number}  {group_label(row)}"
        lines = [_highlight(_fit(label, width), style, self.pattern)]
        if event.failed and event.result:
            lines += [_highlight(text, style, self.pattern)
                      for _, text in _para(event.result, width, indent=5, max_lines=2)]
        return lines

    def _footer(self, width, height):
        if self.notice:
            return [[("class:notice", _fit(" " + self.notice, width))]]
        if self.editing:
            hints = ["Enter filter", "Esc cancel"]
        elif self.view:
            hints = ["↑↓ scroll", "PgUp/PgDn page", "Esc back"]
        else:
            hints = ["↑↓ select", "/ search", "Enter expand", "f failures", "Esc back", "q quit"]
        return [[("class:muted", _fit_hints(hints, width))]]

    def build(self, *, input=None, output=None):
        keys = KeyBindings()
        editing = Condition(lambda: self.editing)
        listing = ~editing & Condition(lambda: not self.view)
        body = Window(_Pane(self._body, focusable=True), always_hide_cursor=True)
        root = HSplit([
            Window(_Pane(self._header), height=1),
            ConditionalContainer(self.search, editing),
            body,
            Window(_Pane(self._details), height=4),
            Window(_Pane(self._footer), height=1),
        ])

        @keys.add("c-c", eager=True)
        def _quit(event):
            event.app.exit()

        @keys.add("q", filter=~editing)
        @keys.add("escape", filter=~editing, eager=True)
        def _back(event):
            if self.view:
                self.view = False
            elif event.data != "q" and (self.query or self.failures):
                self.failures = False
                self.query = ""
                self._filter("")
            else:
                event.app.exit()

        @keys.add("/", filter=listing)
        def _search(event):
            self.editing = True
            self.search.text = self.query
            self.search.buffer.cursor_position = len(self.query)
            event.app.layout.focus(self.search)

        @keys.add("escape", filter=editing, eager=True)
        @keys.add("enter", filter=editing)
        def _finish(event):
            if event.data != "\x1b":
                self.query = clean(self.search.text)
            self._filter(self.query)
            self.editing = False
            event.app.layout.focus(body)

        @keys.add("r", filter=listing)
        @keys.add("f", filter=listing)
        def _filter(event):
            if event.data == "f":
                self.failures = not self.failures
            else:
                self.events = self.history.snapshot()
            self._filter(self.query)

        @keys.add("up", filter=~editing)
        @keys.add("k", filter=~editing)
        @keys.add("down", filter=~editing)
        @keys.add("j", filter=~editing)
        @keys.add("pageup", filter=~editing)
        @keys.add("pagedown", filter=~editing)
        def _move(event):
            key = event.key_sequence[-1].key
            self._move({"pageup": -self.page_size, "pagedown": self.page_size,
                        "up": -1, "down": 1, "k": -1, "j": 1}[key])

        @keys.add("enter", filter=~editing)
        def _enter(event):
            self._enter()

        @keys.add("tab", filter=~editing)
        @keys.add("o", filter=~editing)
        @keys.add("c", filter=~editing)
        def _action(event):
            if not self.selected:
                self.notice = "No selection."
            elif event.data == "c":
                event.app.exit(result=f"/copy tool {self.selected.number}")
            elif not self._links():
                self.notice = "No workspace file reference here."
            elif event.data == "o":
                event.app.exit(result="/open " + self.links[self.link_index])
            else:
                self.link_index = (self.link_index + 1) % len(self.links)

        scheme = current_scheme(self.history.config)
        no_color = colors_disabled() or scheme == "monochrome"
        app = Application(layout=Layout(root, focused_element=body), key_bindings=keys,
                          full_screen=True, input=input, output=output, style=style_for(scheme),
                          enable_page_navigation_bindings=False,
                          color_depth=ColorDepth.DEPTH_1_BIT if no_color else None)
        app.ttimeoutlen = 0.05
        app.key_processor.before_key_press += lambda _: setattr(self, "notice", "")
        return app
