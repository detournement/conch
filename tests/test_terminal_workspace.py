"""Interactive workspace: real prompt-toolkit input, redraws and background writes."""
import os
import stat
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from conch.shortcuts import keybindings, shortcut_text
from conch.terminal_drafts import DraftStore, delete_drafts
from conch.terminal_ui import TerminalUI
from conch.terminal_workspace import mention_at


class DraftTests(unittest.TestCase):
    def test_draft_recovery_is_private_and_deletion_is_by_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            history = os.path.join(directory, 'history')
            first, second = (DraftStore(history, name) for name in ('one', 'two'))
            first.save('../unsafe', 'own text', 4)
            self.assertEqual(second.load('../unsafe'), ('', 0))
            second.save('../unsafe', 'other repo', 0)
            first.save('another', 'another chat', 0)
            root = Path(directory) / '.drafts'
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertTrue(all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in root.iterdir()))
            self.assertEqual(first.load('../unsafe'), ('own text', 4))
            delete_drafts(history, '../unsafe')
            self.assertEqual(first.load('../unsafe'), ('', 0))
            self.assertEqual(second.load('../unsafe'), ('', 0))
            self.assertEqual(first.load('another'), ('another chat', 0))

    def test_sensitive_replacement_removes_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DraftStore(os.path.join(directory, 'history'), directory)
            for text in ('!echo secret', 'password="hidden"', 'sk-' + 'a' * 22,
                         '/feedback wrong private detail',
                         'Shell command: pwd\nOutput:\nprivate', 'API_KEY=abcdef'):
                store.save('id', 'earlier', 2)
                store.save('id', text, 0)
                self.assertEqual(list((Path(directory) / '.drafts').iterdir()), [])

    def test_symlinked_draft_directory_is_not_followed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / '.drafts').symlink_to(root, target_is_directory=True)
            with self.assertRaises(PermissionError):
                DraftStore(root / 'history', directory).save('id', 'private', 0)
            self.assertEqual(list(root.iterdir()), [root / '.drafts'])

    def test_key_conflicts_and_reserved_sequences_do_not_disable_cancel(self):
        for config in ('palette:Ctrl+C', 'agents:ctrl+p', 'update:Ctrl+I', 'diff:Esc',
                       'unknown:Alt+9', 'pending:F1,pending:F2'):
            mapping, warning = keybindings({'keybindings': config})
            self.assertIn('Invalid keybindings', warning)
            self.assertEqual(mapping, keybindings({})[0])
        config = {'keybindings': 'palette:F2,agents:Ctrl+P'}
        self.assertIn('F2', shortcut_text('Browse commands', config))
        self.assertIn('Ctrl+P', shortcut_text('workers', config))

    def test_mentions_exclude_mail_and_code(self):
        for text in ('me@domain', 'example ` @foo', '!echo @path', '/model @test'):
            self.assertIsNone(mention_at(text, len(text)))
        self.assertEqual(mention_at('use @lib/a.py:name() now', 8), (4, 20, 'lib'))


class Output(DummyOutput):
    size = Size(rows=20, columns=100)

    def get_size(self):
        return self.size


class TerminalWorkspaceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.history = os.path.join(directory, 'history')
        self.stack = stack
        self.output = Output()
        stack.enter_context(patch('conch.terminal_ui.create_output', return_value=self.output))
        self.board = SimpleNamespace(cwd=directory, conversation_id='alpha', layout='auto', quiet=False,
                                     config={'keybindings': 'palette:F2,agents:Ctrl+P'},
                                     plan=lambda: [], jobs=lambda: [], changes=lambda: '', activity=lambda: [])
        self.catalog = [('/agents', 'Inspect background workers'), ('/diff', 'Review changed files'),
                        ('/model <name>', 'Pick a model')]

    def start(self, **kwargs):
        self.pipe = self.stack.enter_context(create_pipe_input())
        with patch('conch.terminal_ui.create_input', return_value=self.pipe):
            self.ui = TerminalUI(lambda: self.catalog, self.history, workspace=self.board, **kwargs).start()
        self.addCleanup(self.ui.close)
        return self.ui

    def until(self, condition):
        event = threading.Event()

        def check(app):
            if condition():
                event.set()

        self.ui._change(self.ui._app.after_render.add_handler, check)
        try:
            self.assertTrue(event.wait(3), 'composer state not reached')
        finally:
            self.ui._change(self.ui._app.after_render.remove_handler, check)

    def screen(self):
        screen = self.ui._app.renderer._last_screen
        return '\n'.join(''.join(cell.char for _, cell in sorted(screen.data_buffer[y].items()))
                         for y in range(screen.height))

    def test_recovery_across_restart_switch_clear_and_send(self):
        ui = self.start()
        self.pipe.send_text('write this')
        self.until(lambda: ui._editor.text == 'write this' and ui._checkpoint is None)
        ui._writer.submit(lambda: None).result()
        self.assertEqual(DraftStore(self.history, self.board.cwd).load('alpha'), ('write this', 10))
        self.pipe.send_text('\x1bOQreview')  # F2: query must not touch the checkpoint.
        self.until(lambda: ui._palette_active and ui._palette.text == 'review')
        ui.close()
        ui = self.start()
        self.assertEqual(ui._editor.text, 'write this')
        ui.switch_draft('beta')
        self.assertEqual(ui._editor.text, '')
        self.pipe.send_text('other')
        self.until(lambda: ui._editor.text == 'other')
        ui.switch_draft('alpha')
        self.assertEqual(ui._editor.text, 'write this')
        self.pipe.send_text('\r')
        self.until(lambda: not ui._editor.text and ui._messages)
        self.assertEqual(ui.read_message().payload, 'write this')
        ui.switch_draft('beta')
        self.assertEqual(ui._editor.text, 'other')
        ui.discard_draft()
        ui.switch_draft('alpha')
        self.assertEqual(ui._editor.text, '')
        ui.switch_draft('beta')
        self.assertEqual(ui._editor.text, '')

    def test_shortcuts_and_fuzzy_actions_cannot_consume_a_draft_or_approval(self):
        ui = self.start()
        self.pipe.send_text('draft\x10\x1bOQrvw chngd\r')
        self.until(lambda: len(ui._messages) == 2)
        self.assertEqual([ui.read_message().text, ui.read_message().text], ['/agents', '/diff'])
        self.assertEqual(ui._editor.text, 'draft')
        self.pipe.send_text('\x1bOQmod\tengine\r')
        self.until(lambda: ui._messages)
        self.assertEqual(ui.read_message().text, '/model engine')
        result = ui._change(ui._open_modal, 'ask', 'Approve?')
        self.pipe.send_text('\x10answer\r')
        self.assertEqual(result.result(3), 'answer')
        self.assertFalse(ui._messages)
        self.assertEqual(ui._editor.text, 'draft')
        ui.set_busy(True)
        ui.set_queue_enabled(False)
        self.pipe.send_text('\x1bd')
        self.until(lambda: 'Queue off' in ui._notice)
        self.assertFalse(ui._messages)
        self.assertEqual(ui._editor.text, 'draft')

    def test_busy_live_panel_preserves_draft_and_reserves_turn_boundary(self):
        release = threading.Event()
        entered = threading.Event()

        def panel():
            entered.set()
            release.wait(3)

        ui = self.start(live_command=lambda cmd: panel if cmd == '/agents' else None)
        self.addCleanup(release.set)
        ui.set_busy(True)
        ui.set_queue_enabled(False)
        self.pipe.send_text('still here\x10')
        self.assertTrue(entered.wait(3))
        self.assertEqual(ui._open_pickers, 1)
        self.assertEqual(ui._editor.text, 'still here')
        self.assertFalse(ui._messages)
        release.set()
        self.until(lambda: not ui._open_pickers)

    def test_canonical_mentions_and_previews_are_off_thread_and_stale_safe(self):
        started = threading.Event()
        release = threading.Event()
        threads = set()

        def complete(query):
            threads.add(threading.get_ident())
            if query == 'stale':
                started.set()
                release.wait(3)
                return [('@stale.py', 'obsolete')]
            return [('@"new file.py"', 'match')]

        def preview(text):
            threads.add(threading.get_ident())
            return '42 tokens' if text.endswith('.py" ') else ''

        self.board.sources = SimpleNamespace(complete=complete, preview=preview, version=0)
        ui = self.start()
        self.addCleanup(release.set)
        self.pipe.send_text('show @stale')
        self.assertTrue(started.wait(3))
        self.pipe.send_text('\x7f' * 5 + 'new\t')
        self.until(lambda: ui._editor.text == 'show @new')
        release.set()
        self.until(lambda: '42 tokens' in self.screen())
        self.assertEqual(ui._editor.text, 'show @"new file.py" ')
        self.assertNotIn(ui._thread.ident, threads)
        self.assertFalse(ui._messages)

    def test_inspection_can_cancel_one_running_shell_command(self):
        running = threading.Event()
        cancelled = threading.Event()

        def run(command, cancel):
            if command == 'wait':
                running.set()
                if cancel.wait(3):
                    cancelled.set()
                return 'must not reappear'
            return 'keep result'

        ui = self.start(shell=SimpleNamespace(run_operator_command=run))
        self.pipe.send_text('!wait\r!keep\r')
        self.assertTrue(running.wait(3))
        self.until(lambda: len(ui._shell_runs) == 2 and any(ui._shell_runs.values()))
        self.pipe.send_text('\x1bo\x7f')
        self.assertTrue(cancelled.wait(3))
        self.until(lambda: 'keep result' in ui._attachment_view.text)
        self.assertEqual(len(ui._shell_runs), 1)
        self.assertFalse(ui._messages)

    def test_steering_does_not_hold_the_ui_during_expansion(self):
        caller = threading.get_ident()

        def expand(items):
            self.assertEqual(threading.get_ident(), caller)
            return ['plan guidance'] + [message.payload for message in items]

        self.board.steering = expand
        ui = self.start()
        ui.set_busy(True)
        self.assertEqual(ui.take_steering(), ['plan guidance'])
        self.pipe.send_text('review\r')
        self.until(lambda: ui._messages)
        self.assertEqual(ui.take_steering(), ['plan guidance', 'review'])

    def test_inspection_deletes_only_selected_shell_run_and_never_sends(self):
        ui = self.start()
        self.pipe.send_text('!printf one\r!printf two\rcompare')
        self.until(lambda: len(ui._shell_runs) == 2 and all(ui._shell_runs.values()))
        self.pipe.send_text('\x1bo\x1b[B')
        self.until(lambda: ui._modal == 'attachments' and 'two' in ui._attachment_view.text)
        self.pipe.send_text('\x7f')
        self.until(lambda: len(ui._shell_runs) == 1 and 'one' in ui._attachment_view.text)
        self.pipe.send_text('\r')
        self.until(lambda: ui._modal is None)
        self.assertFalse(ui._messages)
        self.assertEqual(ui._editor.text, 'compare')
        self.pipe.send_text('\r')
        self.until(lambda: ui._messages)
        message = ui.read_message()
        self.assertEqual(message.text, 'compare')
        self.assertIn('one', message.shell_context)
        self.assertNotIn('two', message.shell_context)

    def test_stop_and_retry_restore_each_result_separately_from_typed_mentions(self):
        ui = self.start()
        ui.set_busy(True)
        self.pipe.send_text("!printf '@private.py'\r!printf 'second'\r")
        self.until(lambda: len(ui._shell_runs) == 2 and all(ui._shell_runs.values()))
        self.pipe.send_text('review @last\r')
        self.until(lambda: ui._messages)
        self.assertEqual(ui.restore_pending(), 1)
        self.assertEqual(ui._editor.text, 'review @last')
        self.assertEqual(len(ui._shell_runs), 2)
        ui.set_busy(False)
        self.pipe.send_text('\r')
        self.until(lambda: ui._messages)
        submission = ui.read_message()
        ui.prefill(submission)
        self.assertEqual(ui._editor.text, 'review @last')
        self.assertEqual(len(ui._shell_runs), 2)
        self.assertNotIn('@private.py', repr(ui._history.get_strings()))
        self.pipe.send_text('\x03')
        self.until(lambda: not ui._shell_runs)
        self.assertEqual(ui._editor.text, 'review @last')

    def test_verified_patch_outlasts_worker_and_quiet_focus(self):
        self.board.jobs = lambda: [dict(id='j1', name='Ada', status='verified'),
                                   dict(id='j2', name='Ben', status='queued', depends_on=['j1']),
                                   dict(id='j3', name='Cam', status='verified', integrated=True)]
        self.start()
        self.until(lambda: 'Ben j2 ready' in self.screen())
        self.assertIn('Ada j1 verified · /diff', self.screen())
        self.assertNotIn('Cam j3', self.screen())
        self.board.layout = 'focus'
        self.board.quiet = True
        self.until(lambda: 'Focus · Quiet' in self.screen())
        self.assertIn('Ada j1 verified · /diff', self.screen())
        self.assertNotIn('Ben j2', self.screen())

    def test_layout_and_quiet_keep_blockers_and_decisions_visible(self):
        self.board.jobs = lambda: [dict(id='j1', name='Ada', status='running'),
                                   dict(id='j2', name='Ben', status='queued', depends_on=['j1'])]
        self.board.plan = lambda: [dict(status='blocked', owner='j1', text='Need input', id=1)]
        self.board.changes = lambda: '3 files'
        ui = self.start()
        self.until(lambda: 'Ben j2 waiting ← Ada' in self.screen())
        self.assertIn('Swarm (auto)', self.screen())
        self.assertIn('Blocked · Ada: Need input', self.screen())
        self.board.layout = 'code'
        self.until(lambda: 'Code' in self.screen() and '3 files' in self.screen())
        self.assertNotIn('Ben j2 waiting', self.screen())
        self.board.quiet = True
        ui.set_busy(True)
        self.until(lambda: 'Quiet' in self.screen())
        self.assertIn('Blocked', self.screen())
        self.assertNotIn('3 files', self.screen())
        with patch.object(ui, '_enqueue_output') as publish:
            ui.tool_finished(ui.tool_started('read'), 'ordinary')
            publish.assert_not_called()
            ui.tool_finished(ui.tool_started('read'), 'failed', error=True)
            ui.tool_finished(ui.tool_started('shell'), 'User declined to execute')
            self.assertIn('failed', publish.call_args_list[0].args[0])
            self.assertIn('declined', publish.call_args_list[1].args[0])
