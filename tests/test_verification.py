import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conch.code_intel import CODE_INTEL_TOOL, CodeIntelClient
from conch.filetools import FILE_TOOL_DEFS, FILE_TOOL_NAMES, FileToolsClient
from conch.runtime import chat_turn
from conch.tooling import LOCAL_SHELL_TOOL, LocalShellClient, LocalShellPolicy, PermissionState
from conch.verification import Verification, _commands, _ran_tests, _snapshot


class VerificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / 'calc.py'
        self.source.write_text('answer = 0\n')
        (self.root / 'test_answer.py').write_text(
            'import unittest\nfrom calc import answer\nclass TestAnswer(unittest.TestCase):\n'
            '    def test_answer(self):\n        self.assertEqual(answer, 42)\n')
        self.config = {'auto_verify': 'docker', 'verify_image': 'python:3.12-alpine', 'model': 'test'}
        files = FileToolsClient(permissions=PermissionState(agent_mode=True))
        files.set_policy(LocalShellPolicy(interactive=True, allow_auto_execute=True))
        files.set_cwd(self.root)
        files.call_tool('read_file', {'path': 'calc.py'})
        self.intel = CodeIntelClient(files)
        self.addCleanup(self.intel.close)
        self.clients = dict.fromkeys(FILE_TOOL_NAMES, files)
        self.clients.update(local_shell=LocalShellClient(), code_intel=self.intel)
        self.clients['local_shell'].set_cwd(self.root)
        self.tools = [*FILE_TOOL_DEFS, CODE_INTEL_TOOL, LOCAL_SHELL_TOOL]

    def check_paths(self, *paths):
        return Verification(self.config).check(paths, self.clients, set(self.clients), lambda: None)

    def test_read_only_snapshot_excludes_links_secrets_metadata_and_build_products(self):
        (self.root / '.env').write_text('private')
        (self.root / 'link.py').symlink_to(self.source)
        (self.root / 'build').mkdir()
        (self.root / 'build/other.py').write_text('')
        (self.root / 'ignore.py').write_text('secret')
        os.link(self.root / 'ignore.py', self.root / 'secret.py')
        with tempfile.TemporaryDirectory() as tmp:
            copied = _snapshot(self.root, Path(tmp), lambda: None)
            self.assertEqual(copied, {Path('calc.py'), Path('test_answer.py')})
            self.assertEqual((Path(tmp) / 'calc.py').read_bytes(), self.source.read_bytes())

    def test_unoffered_or_denied_checks_never_launch(self):
        with patch('conch.verification._docker') as launch:
            self.clients['local_shell'].policy.interactive = False
            self.assertIn('unverified', self.check_paths(self.source))
            self.clients['local_shell'].policy.interactive = True
            with patch('conch.tooling.run_hook', return_value=(False, 'refused')):
                self.assertIn('denied', self.check_paths(self.source))
            self.clients.pop('code_intel')
            self.assertIn('unverified', self.check_paths(self.source))
            launch.assert_not_called()

    def test_background_mismatched_workspace_and_snapshot_veto_do_not_run(self):
        shell = self.clients['local_shell']
        with patch('conch.verification._docker') as launch:
            shell.worker_process_group = True
            self.assertIn('unverified', self.check_paths(self.source))
            shell.worker_process_group = False
            shell.set_cwd(self.root.parent)
            self.assertIn('workspace changed', self.check_paths(self.source))
            shell.set_cwd(self.root)
            with patch('conch.tooling.run_hook', side_effect=lambda _, payload, cfg:
                       (payload['tool'] != 'read_file', '')):
                self.assertIn('snapshot denied', self.check_paths(self.source))
            launch.assert_not_called()

    def test_no_tests_and_no_success_do_not_pass(self):
        (self.root / 'unrelated.py').write_text('x = 5')
        with patch('conch.verification._docker', return_value=(0, 'Ran 0 tests in 0s\nOK')) as launch:
            self.assertIn('no affected tests', self.check_paths(self.root / 'unrelated.py'))
            launch.assert_not_called()
            self.assertIn('[verification: unverified]', self.check_paths(self.source))
            self.assertEqual(launch.call_args.args[2], ['python', '-B', '-m', 'unittest', 'test_answer.py'])
            launch.side_effect = FileNotFoundError()
            self.assertIn('[verification: unverified]', self.check_paths(self.source))
            launch.side_effect = TimeoutError('sandbox deadline exceeded')
            self.assertIn('deadline exceeded', self.check_paths(self.source))

    def test_selection_uses_project_runner_and_disjoint_languages(self):
        (self.root / 'pyproject.toml').write_text('[tool.pytest.ini_options]\n')
        py, js = _commands(self.root, ['test_calc.py', 'x.test.js'], self.config)
        self.assertIn('pytest', py)
        self.assertEqual(js, ['node', '--test', 'x.test.js'])
        self.assertTrue(_ran_tests(py, '2 passed in 0.2s'))
        self.assertFalse(_ran_tests(py, '2 skipped'))
        self.assertTrue(_ran_tests(js, '# tests 2\n# pass 2\n'))
        self.assertFalse(_ran_tests(js, '# pass 0\n# fail 0'))

    def turn(self, changes):
        history = [{'role': 'user', 'content': 'fix the answer'}]
        attempts = iter(changes)

        def send(config, messages, tools):
            edit = next(attempts, None)
            if not edit:
                return {'content': 'done'}
            old, new = edit
            args = {'path': 'calc.py', 'old_string': f'answer = {old}', 'new_string': f'answer = {new}'}
            return {'content': '', 'tool_calls': [{'id': f'call-{new}', 'type': 'function',
                    'function': {'name': 'edit_file', 'arguments': json.dumps(args)}}]}

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            reply, usage = chat_turn(self.config, 'openai', send, history, self.tools, {},
                                     self.clients, max_tool_rounds=4)
        return reply, usage, [m['content'] for m in history if m['role'] == 'tool']

    def test_repairs_recheck_affected_tests_and_stop_at_limit(self):
        with patch('conch.verification._docker', return_value=(1, 'AssertionError: 41 != 42')) as launch:
            reply, usage, results = self.turn([(0, 41), (41, 40), (40, 42)])
        self.assertEqual(launch.call_count, 2)
        self.assertIn('Repair the failure', results[0])
        self.assertIn('repair limit', reply)
        self.assertEqual(usage['verification'], 'failed')
        self.assertEqual(self.source.read_text(), 'answer = 40\n')

    def test_patch_cannot_create_without_write_permission(self):
        self.tools = [t for t in self.tools if t['function']['name'] != 'write_file']
        history = [{'role': 'user', 'content': 'create a file'}]
        args = {'patch': '*** Begin Patch\n*** Add File: new.py\n+pass\n*** End Patch'}
        turns = iter([{'tool_calls': [{'id': 'create', 'type': 'function',
                       'function': {'name': 'edit_file', 'arguments': json.dumps(args)}}]}, {'content': 'done'}])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            chat_turn(self.config, 'openai', lambda *_: next(turns), history, self.tools, {}, self.clients)
        self.assertIn('requires write_file', history[-1]['content'])
        self.assertFalse((self.root / 'new.py').exists())

    @unittest.skipUnless(os.environ.get('CONCH_TEST_DOCKER'), 'requires a local Python Docker image')
    def test_docker_turn_repairs_with_real_unittest(self):
        self.config['verify_image'] = os.environ['CONCH_TEST_DOCKER']
        reply, usage, results = self.turn([(0, 41), (41, 42)])
        self.assertIn('[verification: failed]', results[0])
        self.assertIn('41 != 42', results[0])
        self.assertIn('[verification: passed]', results[1])
        self.assertEqual(usage['verification'], 'passed')
        self.assertEqual(reply, 'done')
