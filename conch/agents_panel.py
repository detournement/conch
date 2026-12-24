"""The subagent panel (/agents, /subagents): how subagents are set up and
what they are doing, on one full-screen page.

Settings: the fan-out and delegate_task settings from the settings
registry. Enter edits the selected one (numbers inline; models through the
model picker), ``a`` sets the fan-out model to auto, Delete resets to the
default. Every change is validated, saved, and applied by
:mod:`conch.settings_registry`.

Skill subagents: the skills delegate_task can run (``skill=<name>``), with
their model preference, tools, and round budget.

Jobs: inspect and steer the current fan-out. Activity: read-only live and
recent runs, including previous fan-outs and delegate_task. Tab switches
pages; ``x`` stops running fan-out workers.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Callable, List, Optional

from prompt_toolkit import Application
from prompt_toolkit.filters import Condition
from prompt_toolkit.input import create_input
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
from prompt_toolkit.output import ColorDepth, create_output
from prompt_toolkit.widgets import TextArea

from . import settings_registry, subagent_activity
from .convo_browser import Line, _fit, _fit_hints, _fit_right, _Pane, _para
from .terminal_ui import _safe
from .themes import colors_disabled, current_scheme, style_for

GROUP = "subagents"


_BLANK_VALUE = {
    "fanout_model": "session model",
    "subagent_model": "session model",
    "side_task_model": "chat model",
}

_MARKS = {"running": "●", "done": "✓", "verified": "✓", "finished": "·",
          "failed": "✗", "blocked": "!", "cancelled": "–"}
_STYLES = {"verified": "done", "finished": "done", "blocked": "failed"}

PICK_MODEL = "pick_model"


def group_settings() -> List[settings_registry.Setting]:
    return [setting for setting in settings_registry.SETTINGS if setting.group == GROUP]


def shown_value(config: dict, setting: settings_registry.Setting) -> str:
    return settings_registry.current_value(config, setting.key) or _BLANK_VALUE.get(
        setting.key, "unset")


def shown_default(setting: settings_registry.Setting) -> str:
    return settings_registry.default_of(setting) or _BLANK_VALUE.get(setting.key, "unset")


def _rules(setting: settings_registry.Setting) -> str:
    if setting.kind == "int":
        low = "" if setting.minimum is None else f"{setting.minimum:g}"
        high = "" if setting.maximum is None else f"{setting.maximum:g}"
        return f"a whole number {low}–{high}" if low and high else "a whole number"
    if setting.kind == "model":
        extra = ", or auto" if setting.key == "fanout_model" else ""
        return f"a model from the picker{extra}"
    return setting.kind


def load_skill_rows() -> List[dict]:
    from .skills import load_skills

    try:
        return sorted(load_skills().values(), key=lambda skill: skill["name"])
    except Exception:  # an unreadable skills dir must not close the panel
        return []


def skill_model(skill: dict) -> str:
    provider, model = skill.get("provider") or "", skill.get("model") or ""
    if provider and model:
        return f"{provider}/{model}"
    return model or (f"{provider} (its default)" if provider else "subagent model")


def skill_tools(skill: dict) -> str:
    tools = skill.get("tools")
    return "all tools" if tools is None else (", ".join(tools) or "no tools")


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds // 60 % 60:02d}m"


def _dependencies(job: dict) -> str:
    return ", ".join(job.get("depends_on") or []) or "none"


def describe_text(config: dict, *, jobs=None) -> List[str]:
    """The panel as plain lines, for a terminal that cannot show it."""
    from .skills import skill_one_liner

    lines = ["Subagent settings:"] + ["  " + line for line in
                                      settings_registry.describe(config, GROUP)]
    lines.append("Skill subagents (delegate_task with skill=<name>):")
    skills = load_skill_rows()
    if not skills:
        lines.append("  (none)")
    for skill in skills:
        rounds = skill.get("rounds") or "default"
        lines.append(f"  - {skill['name']} — {skill_model(skill)} · {skill_tools(skill)}"
                     f" · rounds {rounds} — {skill_one_liner(skill)}")
    if jobs is not None:
        lines.append("Jobs:")
        for job in jobs.jobs():
            lines.append(_safe(f"  {job['id']} {job['status']} {_duration(job['seconds'])}"
                               f"  {job['model']}  {subagent_activity.first_line(job['task'])}"
                               f" · depends on: {_dependencies(job)} · {job['activity']}"))
    runs = subagent_activity.snapshot()
    lines.append("Activity:")
    if not runs:
        lines.append("  (no recent activity)")
    for run in runs:
        lines.append(_safe(f"  {_MARKS.get(run.status, ' ')} {run.status:<9} {run.kind:<8}"
                           f" {_duration(run.seconds()):>7}  {run.model}  {run.label}"))
    return lines


def run_agents_panel(config: dict, *, stop_fanout: Optional[Callable[[], None]] = None,
                     select: Optional[str] = None, notice: str = "",
                     jobs=None, input=None, output=None) -> Optional[tuple]:
    """Run the panel on the terminal. ``(PICK_MODEL, key)`` when a model
    setting is to be chosen in the model picker, else None."""
    panel = AgentsPanel(config, stop_fanout=stop_fanout, select=select, notice=notice,
                        jobs=jobs)
    if input is None:
        input = create_input(sys.stdin)
    if output is None:
        output = create_output(stdout=sys.__stdout__ or sys.stdout)
    panel.build(input=input, output=output).run()
    return panel.result


async def run_agents_panel_during_turn(config: dict, *,
                                       stop_fanout: Optional[Callable[[], None]] = None,
                                       select: Optional[str] = None,
                                       notice: str = "", jobs=None) -> Optional[tuple]:
    """The panel on the live shell's own event loop while a turn runs."""
    panel = AgentsPanel(config, stop_fanout=stop_fanout, busy=True, select=select,
                        notice=notice, jobs=jobs)
    await panel.build().run_async(handle_sigint=False)
    return panel.result


def admin_loop(config: dict, provider: str, model: str,
               run_panel: Callable[[Optional[str], str], Optional[tuple]],
               pick_model: Callable[..., object]) -> None:
    """Panel, then the model picker when the panel asks for it, then the
    panel again, until the panel is closed.

    *run_panel(select, notice)* shows the panel with *select* highlighted
    and *notice* on its status line; *pick_model(config, provider, model,
    purpose=key)* returns a model entry (``.label`` is provider/model) or None."""
    select, notice = None, ""
    while True:
        outcome = run_panel(select, notice)
        if not outcome or outcome[0] != PICK_MODEL:
            return
        key = outcome[1]
        select, notice = key, ""
        entry = pick_model(config, provider, model, purpose=key)
        if entry is None:
            notice = f"{key} unchanged."
            continue
        try:
            notice = settings_registry.set_setting(config, key, entry.label)
        except ValueError as exc:
            notice = f"{key}: {exc} — unchanged."


def _job_details(data: dict) -> str:
    """The fields an operator needs; leave wire-format details behind J."""
    lines = [data["task"],
             f"{data.get('mode', 'worker')} · {data['model']} · {data['status']}"
             f" · {_duration(data['seconds'])}",
             f"Depends on: {_dependencies(data)} · Messages sent: {data.get('sent', 0)}"]
    if data.get("activity") and data["activity"] != data["status"]:
        lines.append(data["activity"])
    if data.get("ownership"):
        lines.append("Owns: " + ", ".join(data["ownership"]))
    if data.get("files"):
        lines.append("Changed: " + ", ".join(data["files"]))
    if data.get("error"):
        lines.extend(("", "Problem", str(data["error"])))
    if data.get("checks"):
        lines.extend(("", "Verification"))
        for check in data["checks"]:
            code = check.get("exit_code")
            lines.append(f"  {'passed' if code == 0 else f'exit {code}'}  {check.get('command', '')}")
            if code and check.get("output"):
                lines.append(str(check["output"]))
    if data.get("partial_integration"):
        lines.append("Selection integrated (unstaged): " + ", ".join(data["integrated_files"]))
    elif data.get("integrated"):
        lines.append("Integrated into working tree (unstaged)")
    elif data["status"] == "verified":
        lines.append("Ready for review · /diff")
    for field in ("summary", "fallback"):
        if data.get(field):
            lines.extend(("", str(data[field])))
    if data.get("input_tokens") or data.get("output_tokens"):
        lines.append(f"\nTokens: {data.get('input_tokens', 0)} in · {data.get('output_tokens', 0)} out"
                     f" · ${data.get('cost', 0):.4f}")
    return _safe("\n".join(lines))


class AgentsPanel:
    """State, rendering, and keys for one run of the panel."""

    def __init__(self, config: dict, *, stop_fanout: Optional[Callable[[], None]] = None,
                 busy: bool = False, select: Optional[str] = None, notice: str = "",
                 jobs=None):
        self.config = config
        self.stop_fanout = stop_fanout
        self.busy = busy
        self.settings = group_settings()
        keys = [setting.key for setting in self.settings]
        self.index = keys.index(select) if select in keys else 0
        self.skills = load_skill_rows()
        self.jobs = jobs
        self.pages = ["Settings", "Jobs", "Activity"] if jobs is not None else ["Settings", "Activity"]
        self.rows = jobs.jobs() if jobs is not None and select not in keys else []
        self.page = "Jobs" if self.rows else "Settings"
        self.row_index = next((i for i, row in enumerate(self.rows) if row["id"] == select), 0)
        self.offset = 0
        self.inspection = None
        self.show_json = False
        self.page_size = 1
        self.mode = "list"  # list | edit | message | view
        self.view_title = self.view_text = ""
        self.view_width = 0
        self.view_lines: List[Line] = []
        self.notice = notice
        self.result: Optional[tuple] = None
        self.app: Optional[Application] = None
        self._body: Optional[Window] = None
        self.edit_input = TextArea(multiline=False, prompt=self._prompt)
        if select and select not in keys:
            if self.rows and self.rows[self.row_index]["id"] == select:
                self.action("inspect")
            else:
                self.notice = f"No job {select}."

    # --- selection and actions -------------------------------------------------

    @property
    def selected(self) -> settings_registry.Setting:
        return self.settings[self.index]

    def _prompt(self):
        if self.mode == "message":
            return [("class:prompt", f" Message to {_safe(self.rows[self.row_index]['id'])}: ")]
        return [("class:prompt", f" {self.selected.key} ({_rules(self.selected)};"
                                 " blank = default): ")]

    def _refresh_rows(self):
        """Follow a job by identity when a worker finishes or the list reorders."""
        previous = self.rows[self.row_index]["id"] if self.rows else None
        if self.page == "Jobs":
            self.rows = self.jobs.jobs()
        else:
            self.rows = [
                dict(id=run.token, task=run.label, model=run.model, status=run.status,
                     seconds=run.seconds(), kind=run.kind, started=run.started, activity=run.summary)
                for run in subagent_activity.snapshot()
            ]
        self.row_index = next((i for i, row in enumerate(self.rows) if row["id"] == previous), 0)

    def switch(self, delta: int):
        self.page = self.pages[(self.pages.index(self.page) + delta) % len(self.pages)]
        self.rows = []
        self.row_index = 0
        if self.page != "Settings":
            self._refresh_rows()

    def move(self, delta: int):
        if self.mode == "view":
            self.offset = max(0, min(len(self.view_lines) - self.page_size, self.offset + delta))
        elif self.page == "Settings":
            self.index = max(0, min(len(self.settings) - 1, self.index + delta))
        else:
            self.row_index = max(0, min(len(self.rows) - 1, self.row_index + delta))

    def _input(self, mode: str, text: str):
        self.mode = mode
        self.edit_input.text = text
        self.edit_input.buffer.cursor_position = len(text)
        if self.app is not None:
            self.app.layout.focus(self.edit_input)

    def action(self, action: str):
        if not self.rows:
            self.notice = "No selection."
            return
        row = self.rows[self.row_index]
        if self.page == "Activity":
            title = row["kind"]
            text = row["activity"]
        elif action == "send":
            self._input("message", "")
            return
        else:
            title = row["id"]
            text = self.jobs.control(action, row["id"])
        if action not in ("inspect", "diff"):
            self.notice = text
            return
        self.view_title = f"{title} · {action}"
        if action == "inspect":
            if self.page == "Jobs":
                try:
                    data = json.loads(text)
                except ValueError:
                    data = None
                if isinstance(data, dict) and data.get("id") == title:
                    self.inspection = data
                    self.show_json = False
                    self.offset = self.view_width = 0
                    self.mode = "view"
                    self._inspect_text()
                    return
            details = f"{row['model']} · {row['status']} · {_duration(row['seconds'])}"
            if self.page == "Jobs":
                details += f" · Depends on: {_dependencies(row)}"
            text = f"{row['task']}\n{details}\n\n{text}"
        self.view_text = text
        self.view_width = self.offset = 0
        self.view_lines = []
        self.mode = "view"

    def _inspect_text(self):
        data = self.inspection
        self.view_text = (json.dumps(data, ensure_ascii=False, indent=2)
                          if self.show_json else _job_details(data))
        self.view_width = 0

    def _refresh_inspection(self):
        data = self.inspection
        if data is None:
            return
        row = next((row for row in self.jobs.jobs() if row["id"] == data["id"]), None)
        if not row:
            self.inspection = None
            self.notice = "No longer on the job board · last snapshot"
            return
        if (int(row["seconds"]) == int(data["seconds"])
                and all(row.get(k) == data.get(k) for k in ("status", "activity", "integrated"))):
            return
        try:
            self.inspection = json.loads(self.jobs.control("inspect", data["id"]))
        except ValueError:
            self.inspection = None
            return
        self._inspect_text()

    def _exit(self):
        if self.app is not None and self.app.is_running:
            self.app.exit()

    def edit(self):
        """Enter: a model setting goes to the model picker (the panel
        closes and says which); a number opens the inline input."""
        setting = self.selected
        if setting.kind == "model":
            self.result = (PICK_MODEL, setting.key)
            self._exit()
            return
        self._input("edit", str(self.config.get(setting.key) or ""))

    def finish_edit(self, save: bool):
        """Enter saves through the registry (a bad value keeps the old one
        and says why, with the input still open); Esc cancels."""
        if save and self.mode == "message":
            message = self.edit_input.text.strip()
            if not message:
                self.notice = "Enter a message or press Esc to cancel."
                return
            self.notice = self.jobs.control("send", self.rows[self.row_index]["id"], message)
        elif save:
            setting = self.selected
            try:
                self.notice = settings_registry.set_setting(
                    self.config, setting.key, self.edit_input.text)
            except ValueError as exc:
                self.notice = f"{setting.key}: {exc} — unchanged."
                return
        self.edit_input.text = ""
        self.mode = "list"
        if self.app is not None and self._body is not None:
            self.app.layout.focus(self._body)

    def set_auto(self):
        if self.selected.key != "fanout_model":
            self.notice = "a (auto) is only for fanout_model."
            return
        self.notice = settings_registry.set_setting(self.config, "fanout_model", "auto")

    def reset(self):
        self.notice = settings_registry.reset_setting(self.config, self.selected.key)

    def stop(self):
        running = [run for run in subagent_activity.snapshot()
                   if run.running and run.kind == "fan-out"]
        if self.stop_fanout is None:
            self.notice = "Nothing can be stopped here: no turn is running."
        elif not running:
            self.notice = "No fan-out worker is running."
        else:
            self.stop_fanout()
            self.notice = (f"Stopping {len(running)} fan-out worker"
                           f"{'s' if len(running) != 1 else ''}…")

    # --- rendering ---------------------------------------------------------------

    def _render_header(self, width: int, height: int) -> List[List[Line]]:
        tabs = "   ".join(f"[{page}]" if page == self.page else page for page in self.pages)
        first = f" Subagents · {tabs}   Tab to switch"
        if self.mode == "view":
            second = ["Live job · J details" if self.show_json else "Live job · J raw JSON"] if (
                self.inspection is not None) else ["Snapshot · Esc back"]
        elif self.mode == "message":
            second = ["Message the selected job"]
        elif self.page == "Jobs":
            second = ["↑↓ select", "PgUp/PgDn page", "x stop all", "Esc quit"]
        else:
            runs = subagent_activity.snapshot()
            running = sum(1 for run in runs if run.running)
            second = [f"{running} running", f"{len(runs) - running} finished",
                      f"{len(self.skills)} skill{'s' if len(self.skills) != 1 else ''}"]
            if self.busy and self.page == "Settings":
                second.append("changes apply to the next subagent call")
        return [[("class:bar", _fit(first, width))],
                [("class:muted", _fit(" " + " · ".join(second), width))]]

    def _setting_lines(self, width: int) -> List[List[Line]]:
        key_w = max(len(setting.key) for setting in self.settings) + 2
        value_w = max(14, min(32, max(len(shown_value(self.config, s)) for s in self.settings)))
        default_w = max(14, min(20, max(len(shown_default(s)) for s in self.settings)))
        desc_w = max(0, width - 3 - key_w - value_w - 2 - default_w - 2)
        lines: List[List[Line]] = [[("class:section", _fit(" Settings", width))]]
        lines.append([("class:column", _fit(
            "   " + _fit("setting", key_w) + _fit("value", value_w) + "  "
            + _fit("default", default_w) + "  " + "what it does", width))])
        for index, setting in enumerate(self.settings):
            selected = index == self.index
            plain = "class:selected" if selected else ""
            muted = plain or "class:muted"
            lines.append([
                (plain, " ▸ " if selected else "   "),
                (plain, _fit(setting.key, key_w)),
                (plain or "class:value", _fit(shown_value(self.config, setting), value_w)),
                (plain, "  "), (muted, _fit(shown_default(setting), default_w)),
                (plain, "  "), (muted, _fit(setting.description, desc_w)),
            ])
        return lines

    def _skill_lines(self, width: int, room: int) -> List[List[Line]]:
        from .skills import skill_one_liner, skills_dir

        lines: List[List[Line]] = [[("class:section", _fit(
            " Skill subagents · delegate_task with skill=<name>", width))]]
        if not self.skills:
            lines.append([("class:muted", _fit(
                f"   None yet: save one with skill_manage or add a .md file to {skills_dir()}",
                width))])
            return lines
        name_w = max(10, min(20, max(len(skill["name"]) for skill in self.skills) + 2))
        model_w, tools_w, rounds_w = 24, 22, 10
        desc_w = max(0, width - 3 - name_w - model_w - 2 - tools_w - 2 - rounds_w - 2)
        shown = self.skills
        if len(shown) > max(1, room - 1):
            shown = shown[:max(1, room - 2)]
        for skill in shown:
            rounds = f"{skill['rounds']} rounds" if skill.get("rounds") else "default"
            lines.append([
                ("", "   "), ("class:title", _fit(skill["name"], name_w)),
                ("", _fit(skill_model(skill), model_w)), ("", "  "),
                ("class:muted", _fit(skill_tools(skill), tools_w)), ("", "  "),
                ("class:muted", _fit(rounds, rounds_w)), ("", "  "),
                ("class:muted", _fit(skill_one_liner(skill), desc_w)),
            ])
        if len(shown) < len(self.skills):
            lines.append([("class:muted", _fit(
                f"   … {len(self.skills) - len(shown)} more (/skills lists them all)", width))])
        return lines

    def _activity_lines(self, width: int, room: int, runs) -> List[List[Line]]:
        lines: List[List[Line]] = [[("class:section", _fit(" Activity", width))]]
        if not runs:
            lines.append([("class:muted", _fit(
                "   No recent activity.", width))])
            return lines
        now = time.time()
        status_w, kind_w, time_w, model_w = 10, 9, 8, 28
        label_w = max(0, width - 5 - status_w - kind_w - time_w - 2 - model_w - 2)
        for run in runs[:max(1, room - 1)]:
            style = "class:" + _STYLES.get(run.status, run.status)
            text = run.label + (f" — {run.summary}" if run.summary and not run.running
                                and run.status != "done" else "")
            lines.append([
                ("", "   "), (style, _MARKS.get(run.status, " ") + " "),
                (style, _fit(run.status, status_w)), ("", _fit(run.kind, kind_w)),
                ("class:muted", _fit_right(_duration(run.seconds(now)), time_w)), ("", "  "),
                ("class:muted", _fit(run.model, model_w)), ("", "  "),
                ("", _fit(text, label_w)),
            ])
        return lines

    def _render_rows(self, width: int, height: int) -> List[List[Line]]:
        # Freeze the addressed job while typing, even when the queue changes.
        if self.mode == "list":
            self._refresh_rows()
        if not self.rows:
            empty = "No jobs in this session." if self.page == "Jobs" else "No recent activity."
            return [[("class:muted", _fit(" " + empty, width))]]
        self.page_size = max(1, (height - 1) // 2)
        top = max(0, min(self.row_index - self.page_size // 2, len(self.rows) - self.page_size))
        jobs = self.page == "Jobs"
        heading = "Job" if jobs else "Kind"
        name_w = max(8, min(14, width // 6))
        lines = [[("class:column", _fit(f"   {heading:<{name_w}} {'State':<11} Elapsed  Task", width))]]
        for i in range(top, min(len(self.rows), top + self.page_size)):
            row = self.rows[i]
            selected = i == self.row_index
            style = "class:selected" if selected else ""
            name = f"{row['id']} {row.get('name', '')}" if jobs else row["kind"]
            elapsed = _fit_right(_duration(row["seconds"]), 7)
            lines.append([
                (style, " ▸ " if selected else "   "),
                (style, _fit(name, name_w) + " "),
                (style or "class:" + _STYLES.get(row["status"], row["status"]),
                 _fit(row["status"], 11)),
                (style, f" {elapsed}  "),
                (style, _fit(row["task"], width - name_w - 25)),
            ])
            lines.append([("class:muted", _fit(f"     {row['activity']}", width))])
        return lines[:height]

    def _render_body(self, width: int, height: int) -> List[List[Line]]:
        if self.mode == "view":
            self._refresh_inspection()
            if self.view_width != width:
                self.view_lines = _para(self.view_text, width, indent=1)
                self.view_width = width
            self.page_size = max(1, height)
            self.move(0)
            return [[line] for line in self.view_lines[self.offset:self.offset + height]]
        if self.page != "Settings":
            return self._render_rows(width, height)
        settings = self._setting_lines(width)
        runs = subagent_activity.snapshot()
        # Activity keeps at least its header plus a few rows; skills get the rest.
        activity_room = max(2, min(len(runs) + 1, height - len(settings) - 6))
        skills_room = max(2, height - len(settings) - activity_room - 2)
        lines = settings + [[]] + self._skill_lines(width, skills_room) + [[]]
        lines += self._activity_lines(width, max(2, height - len(lines)), runs)
        return lines[:height]

    def _render_details(self, width: int, height: int) -> List[List[Line]]:
        if self.mode == "view":
            end = min(self.offset + self.page_size, len(self.view_lines))
            return [[("class:title", _fit(f" {self.view_title}", width))],
                    [("class:muted", _fit(f" Lines {self.offset + 1}–{end} of {len(self.view_lines)}", width))]]
        if self.page != "Settings":
            if not self.rows:
                return []
            row = self.rows[self.row_index]
            if self.page == "Jobs":
                first = f" {row['id']} {row.get('name', '')} · {row['model']}"
                if row.get("integrated"):
                    first += " · integrated"
                elif row["status"] == "verified":
                    first += " · /diff to review"
                second = f" Depends on: {_dependencies(row)}"
            else:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["started"]))
                first = f" {when} · {row['model']}"
                second = " Read-only activity · Enter for summary"
            return [[("class:title", _fit(first, width))], [("class:muted", _fit(second, width))]]
        setting = self.selected
        first = f" {setting.key} = {shown_value(self.config, setting)}"
        second = (f" {setting.description}. Takes {_rules(setting)};"
                  f" default {shown_default(setting)}.")
        return [[("class:title", _fit(first, width))], [("class:muted", _fit(second, width))]]

    def _render_footer(self, width: int, height: int) -> List[List[Line]]:
        if self.notice:
            return [[("class:notice", _fit(" " + self.notice, width))]]
        if self.mode == "edit":
            hints = ["Enter saves", "Esc cancels", "blank = default"]
        elif self.mode == "message":
            hints = ["Enter sends", "Esc cancels"]
        elif self.mode == "view":
            hints = ["↑↓ scroll", "PgUp/PgDn page", "Esc back"]
        elif self.page == "Jobs":
            hints = ["Enter inspect", "d diff", "m message", "c cancel", "r retry", "u resume"]
        elif self.page == "Activity":
            hints = ["↑↓ select", "Enter summary", "PgUp/PgDn page", "x stop fan-out", "Esc quit"]
        else:
            hints = ["↑↓ select", "Enter edit" if self.selected.kind != "model" else
                     "Enter pick model", "Del reset", "a fan-out auto",
                     "x stop fan-out", "Esc quit"]
        return [[("class:muted", " " + _fit_hints(hints, width - 1))]]

    # --- application ---------------------------------------------------------------

    def build(self, input=None, output=None) -> Application:
        self._body = Window(_Pane(self._render_body, focusable=True), wrap_lines=False,
                            always_hide_cursor=True)
        root = HSplit([
            Window(_Pane(self._render_header), height=2),
            self._body,
            Window(_Pane(self._render_details), height=2),
            ConditionalContainer(self.edit_input, Condition(lambda: self.mode in ("edit", "message"))),
            Window(_Pane(self._render_footer), height=1),
        ])
        scheme = current_scheme(self.config)
        no_color = colors_disabled() or scheme == "monochrome"
        self.app = Application(
            layout=Layout(root, focused_element=self._body),
            key_bindings=self._key_bindings(), full_screen=True, mouse_support=False,
            enable_page_navigation_bindings=False, input=input, output=output,
            color_depth=ColorDepth.DEPTH_1_BIT if no_color else None,
            style=style_for(scheme), refresh_interval=0.5,
        )
        self.app.ttimeoutlen = 0.05
        self.app.key_processor.before_key_press += self._clear_notice
        return self.app

    def _clear_notice(self, _sender=None):
        self.notice = ""

    def _key_bindings(self) -> KeyBindings:
        keys = KeyBindings()
        listing = Condition(lambda: self.mode == "list")
        settings = listing & Condition(lambda: self.page == "Settings")
        jobs = listing & Condition(lambda: self.page == "Jobs")
        editing = Condition(lambda: self.mode in ("edit", "message"))
        viewing = Condition(lambda: self.mode == "view")
        moving = listing | viewing

        @keys.add("c-c", eager=True)
        def _quit(event):
            event.app.exit()

        @keys.add("escape", filter=listing, eager=True)
        @keys.add("q", filter=listing)
        def _close(event):
            event.app.exit()

        @keys.add("tab", filter=listing)
        @keys.add("s-tab", filter=listing)
        def _switch(event):
            self.switch(-1 if event.key_sequence[-1].key == "s-tab" else 1)

        @keys.add("escape", filter=viewing, eager=True)
        @keys.add("q", filter=viewing)
        def _back(event):
            self.mode = "list"
            self.view_text = ""
            self.view_lines = []
            self.inspection = None

        @keys.add("J", filter=viewing)
        def _raw(event):
            if self.inspection is not None:
                self.show_json = not self.show_json
                self.offset = 0
                self._inspect_text()

        @keys.add("pageup", filter=moving)
        @keys.add("pagedown", filter=moving)
        def _page(event):
            self.move(-self.page_size if event.key_sequence[-1].key == "pageup" else self.page_size)

        @keys.add("up", filter=moving)
        @keys.add("c-p", filter=moving)
        @keys.add("k", filter=moving)
        def _up(event):
            self.move(-1)

        @keys.add("down", filter=moving)
        @keys.add("c-n", filter=moving)
        @keys.add("j", filter=moving)
        def _down(event):
            self.move(1)

        @keys.add("enter", filter=listing)
        def _edit(event):
            if self.page == "Settings":
                self.edit()
            else:
                self.action("inspect")

        @keys.add("d", filter=jobs)
        @keys.add("m", filter=jobs)
        @keys.add("c", filter=jobs)
        @keys.add("r", filter=jobs)
        @keys.add("u", filter=jobs)
        def _action(event):
            self.action({"d": "diff", "m": "send", "c": "cancel", "r": "retry", "u": "resume"}[event.data])

        @keys.add("a", filter=settings)
        def _auto(event):
            self.set_auto()

        @keys.add("delete", filter=settings)
        @keys.add("backspace", filter=settings)
        def _reset(event):
            self.reset()

        @keys.add("x", filter=listing)
        def _stop(event):
            self.stop()

        @keys.add("enter", filter=editing)
        def _save(event):
            self.finish_edit(save=True)

        @keys.add("escape", filter=editing, eager=True)
        def _cancel(event):
            self.finish_edit(save=False)

        return keys
