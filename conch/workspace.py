"""Interactive-only workspace; UI render callbacks never run commands or Git."""
from __future__ import annotations

from .config import get_bool, set_config_values
from .context_sources import ContextSources
from .review import Review
from .rewind import Rewind
from .terminal_ui import _safe
from .timeline import Timeline


_LAYOUTS = {
    'auto': 'Adapt to the work in progress',
    'focus': 'Conversation and important decisions only',
    'code': 'Show the plan, changes and checks',
    'swarm': 'Show workers, dependencies and pending decisions',
}


class Workspace:
    LIVE = ('/activity', '/context', '/diff', '/layout', '/plan', '/quiet')

    def __init__(self, session, checkpoints, conversation_id, messages, suspend_ui):
        self.suspend_ui = suspend_ui
        self.session = session
        self.config = session.config
        self.cwd = session.cwd
        self.conversation_id = conversation_id
        self.last_skill = self.last_plugin = ""
        self.last_skill_path = None
        self.messages = messages
        self.layout = self.config.get('layout', 'auto')
        if self.layout not in _LAYOUTS:
            self.layout = 'auto'
        self.quiet = get_bool(self.config, 'quiet', False)
        self.checkpoints = checkpoints
        self.review = Review(session, checkpoints)
        self.rewind = Rewind(checkpoints)
        self.history = Timeline(self.cwd, self.config)
        self.sources = ContextSources(session, self.history)
        self.sources.messages = messages
        self.sources.notify = self.notice
        self.workers = session.builtin_clients['fan_out']
        self.todo = session.builtin_clients['todo_list']
        self.todo.bind_jobs(self.workers)
        self.todo.bind_conversation(conversation_id)

    @staticmethod
    def notice(text):
        if text:
            print(_safe(text))

    def reset(self, ui, conversation_id):
        self.history.clear()
        self.sources.reset()
        self.clear_review()
        self.last_skill = self.last_plugin = ""
        self.last_skill_path = None
        if self.conversation_id != conversation_id:
            ui.switch_draft(conversation_id)
            self.conversation_id = conversation_id
            self.todo.bind_conversation(conversation_id)
        else:
            try:
                self.todo.clear()
            except ValueError as exc:
                self.todo.bind_conversation(None)
                self.notice(f'Plan now in memory only: {exc}')

    def clear_review(self):
        self.review = Review(self.session, self.checkpoints)

    def jobs(self):
        return self.workers.jobs()

    def plan(self):
        return self.todo.workspace_snapshot()

    def activity(self):
        return self.history.activity()

    def changes(self):
        return self.review.summary()

    def steering(self, items):
        """Expand typed guidance only. Shell output can never request attachments."""
        result = self.todo.take_guidance()
        for item in items:
            text = self.sources.expand(item.text) if item.text.strip() else ''
            result.append('\n\n'.join(part for part in (text, item.shell_context) if part))
        self.sources.apply_changes()
        return result

    def finish_turn(self):
        self.sources.apply_changes()
        if not self.quiet and self.layout != 'focus':
            self.notice(self.history.summary())
            self.notice(self.history.links(self.messages()))

    def display(self, ui, command, argument):
        value = argument.lower()
        if command == '/layout':
            if not value:
                value = ui.choose('Workspace · Enter saves, Escape cancels', [
                    (mode, mode + (' (current)' if self.layout == mode else ''), description)
                    for mode, description in _LAYOUTS.items()])
                if not value:
                    return
            if value not in _LAYOUTS:
                raise ValueError('Use /layout auto, focus, code or swarm.')
            set_config_values({'layout': value})
            self.layout = value
        else:
            if not value:
                value = 'off' if self.quiet else 'on'
            if value not in ('on', 'off'):
                raise ValueError('Use /quiet on or off.')
            set_config_values({'quiet': value})
            self.quiet = value == 'on'
        self.notice(f'{command[1:].capitalize()}: {value}')

    def run(self, ui, command, argument, *, busy=False):
        """Called off the UI event loop. Mutating review runs only between turns."""
        from . import continuity, plan_panel

        if command in ('/layout', '/quiet'):
            self.display(ui, command, argument)
        elif command == '/plan':
            ui.run_panel(lambda: plan_panel.run_plan_panel(self.config, self.todo, self.workers))
        elif command == '/diff':
            action = ui.run_panel(lambda: self.review.panel(read_only=busy))
            if action is not None and not busy:
                self.notice(self.review.execute(action))
        elif command == '/activity':
            chosen = ui.run_panel(lambda: self.history.panel(argument))
            if chosen:
                if '\n' in chosen or '\r' in chosen or not chosen.startswith(('/copy ', '/open ')):
                    raise ValueError('Invalid activity selection.')
                if busy:
                    ui.queue_command(chosen)
                else:
                    self.run(ui, *chosen.split(' ', 1))
        elif command == '/context':
            ui.run_panel(self.sources.panel)
        elif command in ('/open', '/copy'):
            action = self.history.open if command == '/open' else self.history.copy
            tools = self.session.chat_state.tool_map
            terminal = tools.get('interactive_terminal')
            if command == '/open' and terminal and terminal.handoff_available():
                from dataclasses import replace
                from .tooling import InteractiveTerminalClient

                # Editor handoff, unlike a credentials prompt, keeps the draft.
                editor = InteractiveTerminalClient()
                editor.set_policy(replace(terminal.policy, handoff_context=self.suspend_ui))
                editor.set_before_run(lambda label: self.checkpoints.snapshot(label, kind='before')
                                      if self.checkpoints.enabled() else None)
                tools = {'interactive_terminal': editor}
            self.notice(action(argument, self.messages(), tools))
        elif command == '/handoff':
            self.notice(continuity.handoff(self.messages(), jobs=self.jobs(), plan=self.plan(),
                                           activity=self.activity(), cwd=self.cwd,
                                           conversation_id=self.conversation_id))
        elif command == '/preset':
            self.notice(ui.run_panel(lambda: continuity.edit_preset(
                self.config, self.session.provider, self.session.model,
                self.session.permissions.get_permission_mode(), self.cwd)))
        else:
            raise ValueError(f'Unknown workspace action: {command}')
