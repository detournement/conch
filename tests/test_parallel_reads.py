import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from conch.ebrake import AgentsCancelled, PauseController, agent_scope, current_controller
from conch.eval_policy import EvaluationPolicy
from conch.filetools import FILE_TOOL_DEFS, FILE_TOOL_NAMES, FileToolsClient
from conch.policy import PolicyRegistry
from conch.runtime import chat_turn
from conch.tooling import LocalShellPolicy


class TestParallelReads(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / 'a.txt').write_text('before\n')
        (self.root / 'b.txt').write_text('other\n')
        self.files = FileToolsClient()
        self.files.set_cwd(self.root)
        self.files.set_policy(LocalShellPolicy(interactive=False, allow_auto_execute=True))
        self.clients = dict.fromkeys(FILE_TOOL_NAMES, self.files)
        self.tools = list(FILE_TOOL_DEFS)
        self.caller = threading.get_ident()
        self.first = ('read_file', {'path': 'a.txt'})
        self.second = ('read_file', {'path': 'b.txt'})
        self.edit = ('edit_file', {'path': 'a.txt', 'old_string': 'before', 'new_string': 'after'})

    def turn(self, *calls, steering=None, evaluation=None, **config):
        proposals = [
            {'id': f'call-{i}', 'type': 'function',
             'function': {'name': name, 'arguments': json.dumps(args)}}
            for i, (name, args) in enumerate(calls)
        ]
        responses = iter([{'content': '', 'tool_calls': proposals}, {'content': 'done'}])
        messages = [{'role': 'user', 'content': 'inspect files'}]
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            chat_turn({'model': 'test', **config}, 'openai', lambda *_: next(responses),
                      messages, self.tools, {}, self.clients, max_tool_rounds=3,
                      steering_fn=steering, evaluation=evaluation)
        results = [m for m in messages if m['role'] == 'tool']
        self.assertEqual([m['tool_call_id'] for m in results], [c['id'] for c in proposals])
        return [m['content'] for m in results]

    def test_round_budget_exposes_retrievable_middle_only_when_store_is_offered(self):
        from conch.result_store import RESULT_TOOL, ResultStore
        import re

        store = self.clients['read_result'] = ResultStore()
        self.addCleanup(store.close)
        rows = ('prefix ' * 14 + '\n') * 35
        (self.root / 'a.txt').write_text(rows + 'missing middle\n' + rows)
        with patch('conch.runtime.get_context_limit', return_value=4096):
            self.assertNotIn('read_result id=', self.turn(self.first)[0])
            self.tools.append(RESULT_TOOL)
            preview, = self.turn(self.first)
            self.assertNotIn('missing middle', preview)
            ref = re.search(r'read_result id=([0-9a-f]+)', preview).group(1)
            page, = self.turn(('read_result', {'id': ref, 'offset': 3400}))
            self.assertIn('missing middle', page)
            self.assertIn('[/read_result]', page)
            repeated, = self.turn(self.first)
            self.assertIn('Identical read_file', repeated)
            store.reset()
            expired, = self.turn(('read_result', {'id': ref}))
            self.assertIn('expired', expired)

    def test_overlapping_reads_settle_in_order_and_edits_separate_windows(self):
        before = threading.Barrier(3, timeout=3)
        after = threading.Barrier(2, timeout=3)
        edited = threading.Event()
        last_finished = threading.Event()
        call_tool = self.files.call_tool
        completed = []

        def run(name, args):
            if name == 'edit_file':
                completed.append(('edit', threading.get_ident()))
                result = call_tool(name, args)
                edited.set()
                return result
            if edited.is_set():
                after.wait()
                return call_tool(name, args)
            before.wait()
            if name == 'read_file' and not last_finished.wait(3):
                raise RuntimeError('glob never finished')
            result = call_tool(name, args)
            completed.append(name)
            if name == 'glob':
                last_finished.set()
            return result

        self.files.call_tool = run
        results = self.turn(self.first, ('grep', {'pattern': 'before'}),
                            ('glob', {'pattern': 'b*.txt'}), self.edit, self.first, self.second)
        self.assertEqual(results[:3], ['1\tbefore', 'a.txt', 'b.txt'])
        self.assertIn('Edited a.txt', results[3])
        self.assertEqual(results[4:], ['1\tafter', '1\tother'])
        self.assertLess(completed.index('glob'), completed.index('read_file'))
        self.assertEqual(completed[-1], ('edit', self.caller))

    def test_sensitive_symlink_prompts_on_caller_between_windows(self):
        (self.root / '.env').write_text('private\n')
        (self.root / 'notes').symlink_to('.env')
        events = []
        call_tool = self.files.call_tool

        def decline(_):
            events.append(('prompt', threading.get_ident()))
            return 'n'

        def run(name, args):
            result = call_tool(name, args)
            events.append(args['path'])
            return result

        self.files.set_policy(LocalShellPolicy(input_fn=decline))
        self.files.call_tool = run
        results = self.turn(self.first, self.second, ('read_file', {'path': 'notes'}),
                            self.second, self.first)
        self.assertEqual(events[2:4], [('prompt', self.caller), 'notes'])
        self.assertIn('User declined', results[2])
        self.assertNotIn('private', results[2])

    def test_late_sensitive_target_cannot_prompt_or_leak_on_worker(self):
        (self.root / '.env').write_text('private\n')
        prompts = []
        self.files.set_policy(LocalShellPolicy(input_fn=lambda p: prompts.append(p) or 'y'))
        call_tool = self.files.call_tool

        def retarget(name, args):
            if args['path'] == 'a.txt':
                link = self.root / 'a.txt'
                link.unlink()
                link.symlink_to('.env')
            return call_tool(name, args)

        self.files.call_tool = retarget
        results = self.turn(self.first, self.second)
        self.assertIn('Refused:', results[0])
        self.assertNotIn('private', results[0])
        self.assertEqual(prompts, [])

    def test_guidance_during_window_supersedes_unstarted_edit(self):
        pending = threading.Event()
        call_tool = self.files.call_tool

        def guide(name, args):
            pending.set()
            return call_tool(name, args)

        def steer():
            if pending.is_set():
                pending.clear()
                return ['do not edit']
            return []

        self.files.call_tool = guide
        results = self.turn(self.first, self.second, self.edit, steering=steer)
        self.assertEqual(results[:2], ['1\tbefore', '1\tother'])
        self.assertIn('Not executed:', results[2])
        self.assertEqual((self.root / 'a.txt').read_text(), 'before\n')

    def test_cancellation_and_context_stop_the_next_window(self):
        controller = PauseController()
        stop = threading.Event()
        barrier = threading.Barrier(4, timeout=3)
        controllers = []
        call_tool = self.files.call_tool

        def cancel(name, args):
            controllers.append(current_controller())
            barrier.wait()
            stop.set()
            return call_tool(name, args)

        self.files.call_tool = cancel
        with agent_scope(controller, stop), self.assertRaises(AgentsCancelled):
            self.turn(self.first, self.second, self.first, self.second, self.first)
        self.assertEqual(controllers, [controller] * 4)

    def test_unoffered_or_denied_diagnostics_do_not_read_edits(self):
        class Intel:
            def after_edit(self, path):
                return 'automatic finding'

        self.clients['code_intel'] = Intel()
        self.assertNotIn('automatic finding', self.turn(self.first, self.edit)[1])
        self.tools.append({'type': 'function', 'function': {'name': 'code_intel'}})
        registry = PolicyRegistry()
        registry.register('deny-intel', lambda _, p: p['tool'] != 'code_intel')
        with patch('conch.policy.REQUIRED_POLICY', registry):
            result, = self.turn(('write_file', {'path': 'new.py', 'content': 'x'}))
        self.assertIn('Created new.py', result)
        self.assertNotIn('automatic finding', result)

    def test_partial_rename_checks_only_changed_files_before_one_post_hook(self):
        class Intel:
            cwd = str(self.root)

            def call_tool(self, name, args):
                return {'content': 'rename stopped', 'isError': True,
                        'changed_paths': [str(Path(self.cwd) / p) for p in ('a.py', 'b.py')]}

            def after_edit(self, path):
                return 'finding ' + Path(path).name

        self.clients['code_intel'] = Intel()
        self.tools.append({'type': 'function', 'function': {'name': 'code_intel'}})
        results = []

        def hook(event, payload, config):
            if event == 'post_tool_use':
                results.append(payload['result'])
            return True, ''

        with patch('conch.tooling.run_hook', hook):
            result, = self.turn(('code_intel', {'action': 'rename'}),
                                post_edit_check='echo checked {path}')
        self.assertEqual(results, [result])
        for path in ('a.py', 'b.py'):
            self.assertEqual(result.count('\nchecked ' + path), 1)
            self.assertEqual(result.count('finding ' + path), 1)

    def test_worker_error_keeps_other_results_and_untrusted_reads_serialize(self):
        threads = []

        class Foreign:
            def call_tool(self, name, args):
                threads.append(threading.get_ident())
                return {'content': 'foreign'}

        call_tool = self.files.call_tool

        def fail_first(name, args):
            if args['path'] == 'a.txt':
                raise RuntimeError('read failed')
            return call_tool(name, args)

        self.files.call_tool = fail_first
        self.clients['grep'] = Foreign()
        foreign = ('grep', {'pattern': 'term'})
        results = self.turn(self.first, self.second, foreign, foreign)
        self.assertIn('read failed', results[0])
        self.assertEqual(results[1:], ['1\tother', 'foreign', 'foreign'])
        self.assertEqual(threads, [self.caller, self.caller])

    def test_hooks_policy_and_evaluation_keep_serial_semantics(self):
        threads = []
        call_tool = self.files.call_tool

        def record(name, args):
            threads.append(threading.get_ident())
            return call_tool(name, args)

        self.files.call_tool = record
        self.assertEqual(self.turn(self.first, self.second, hook_pre_tool_use='echo \'{"path":"b.txt"}\''),
                         ['1\tother', '1\tother'])
        self.turn(self.first, self.second, hook_post_tool_use='true')
        registry = PolicyRegistry()
        registry.register('only-a', lambda _, payload: payload['arguments']['path'] == 'a.txt')
        with patch('conch.policy.REQUIRED_POLICY', registry):
            results = self.turn(self.first, self.second)
        self.assertEqual(results[0], '1\tbefore')
        self.assertIn('Denied by required policy', results[1])
        policy = EvaluationPolicy('openai', 'test')
        self.turn(self.first, self.second, evaluation=policy)
        self.assertEqual(policy.tool_calls, 2)
        self.assertEqual(threads, [self.caller] * 7)
