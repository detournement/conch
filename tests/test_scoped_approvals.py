"""Interactive grants are narrower than session modes and cannot authorize workers."""

import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from conch.filetools import FileToolsClient
from conch.policy import PolicyDecision
from conch.tooling import LocalShellClient, LocalShellPolicy, PermissionState, SSHRemoteClient


class ScopedApprovals(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.top = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.top / 'repo'
        (self.repo / '.git').mkdir(parents=True)
        (self.repo / 'src').mkdir()
        self.permissions = PermissionState()
        self.shell = LocalShellClient(self.permissions)
        self.files = FileToolsClient(self.permissions)
        self.answers = []
        self.prompts = []
        for client in (self.shell, self.files):
            client.set_cwd(self.repo)
            client.set_policy(LocalShellPolicy(input_fn=self.ask))

    def ask(self, prompt):
        self.prompts.append(prompt)
        if not self.answers:
            self.fail('Unexpected approval: ' + prompt)
        return self.answers.pop(0)

    def command(self, command, **kwargs):
        result = self.shell.call_tool('local_shell', dict(command=command, **kwargs))
        return result['content'][0]['text']

    def write(self, path, content='first', client=None):
        result = (client or self.files).call_tool('write_file', dict(path=path, content=content))
        return result['content'][0]['text']

    def test_exact_command_expires_and_does_not_cover_other_working_directories(self):
        self.answers = ['t']
        calls = []
        self.shell.set_before_run(calls.append)
        self.assertEqual(self.command('echo here'), 'here')
        self.assertEqual(self.command('echo here'), 'here')
        self.assertEqual(calls, ['echo here', 'echo here'])
        self.answers = ['n', 'wrong argument', 'n', '', 'n', '']
        self.assertIn('wrong argument', self.command('echo elsewhere'))
        self.shell.set_cwd(self.repo / 'src')
        self.assertIn('declined', self.command('echo here'))
        self.shell.set_cwd(self.repo)
        self.permissions.begin_task()
        self.assertIn('declined', self.command('echo here'))
        self.assertEqual(calls, ['echo here', 'echo here'])

    def test_interactive_answer_is_not_transferred_to_ssh_or_background(self):
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        with create_pipe_input() as pipe:
            session = PromptSession(input=pipe, output=DummyOutput())
            self.shell.set_policy(LocalShellPolicy(input_fn=session.prompt))
            pipe.send_text('t\r')
            self.assertEqual(self.command('echo approved'), 'approved')
        self.shell.set_policy(LocalShellPolicy(input_fn=self.ask))
        self.assertEqual(self.command('echo approved'), 'approved')
        self.answers = ['n', '']
        self.assertIn('declined', self.command('echo approved', background=True))
        ssh = SSHRemoteClient(manager=mock.Mock(), runner=mock.Mock())
        ssh.bind_permissions(self.permissions)
        self.assertFalse(ssh._permission_allows('echo approved')[0])

    def test_test_runner_approval_is_exact_never_a_family(self):
        self.answers = ['t', 'n', '']
        with mock.patch.object(self.shell, '_run_process', return_value=self.shell._text('ok')) as run:
            self.assertEqual(self.command('python -m unittest tests.example'), 'ok')
            self.assertEqual(self.command('python -m unittest tests.example'), 'ok')
            self.assertIn('declined', self.command('python -m unittest tests.other'))
            self.assertEqual(run.call_count, 2)
        self.assertNotIn('/r', self.prompts[0])

    def test_repository_family_survives_turn_not_checkout_or_execution_boundary(self):
        self.answers = ['r']
        self.assertEqual(self.command('echo here'), 'here')
        self.permissions.begin_task()
        self.shell.set_cwd(self.repo / 'src')
        self.assertEqual(self.command('echo there'), 'there')
        self.assertFalse(self.shell._allowed_prefixes, 'must not reach fan-out envelope')
        self.answers = ['n', ''] * 3
        self.shell.set_cwd(self.top)
        self.assertIn('declined', self.command('echo outside'))
        self.shell.set_cwd(self.repo)
        self.assertIn('declined', self.command('echo background', background=True))
        self.shell.set_exec_backend(mock.Mock(kind='test'))
        self.assertIn('declined', self.command('echo in-sandbox'))
        self.shell.set_exec_backend(None)
        self.shell.set_policy(LocalShellPolicy(interactive=False))
        self.assertIn('cannot prompt', self.command('echo unattended'))

    def test_family_never_reuses_a_shell_prefix_for_syntax_or_expansion(self):
        self.answers = ['a']
        self.assertEqual(self.command('echo yes'), 'yes')
        for cmd in ('echo ok; touch marker', 'echo ok\ntouch marker', 'echo ok && touch marker',
                    'echo ok > marker', 'echo $(touch marker)', 'echo `touch marker`',
                    'echo ${HOME}', 'echo ok | sh', 'echo ok &', 'echo *', 'echo\\ ok',
                    'echo ok\rhidden', 'echo ok\x1b[2Jhidden', 'echo ok # hidden'):
            with self.subTest(command=cmd):
                self.answers = ['n', '']
                self.assertIn('declined', self.command(cmd))
        self.assertFalse((self.repo / 'marker').exists())
        self.assertNotIn('\x1b[2J', self.output.getvalue())
        self.assertIn(r'\x1b[2Jhidden', self.output.getvalue())

    def test_config_and_interactive_families_require_bounded_arguments(self):
        self.shell.allow_prefixes(['git status', 'git log', 'git diff', 'python', 'find',
                                   'ssh', 'rm', 'bash', 'pytest', 'rg', 'echo'])
        self.assertTrue(self.shell._prefix_allowed('git status -sb'))
        self.assertTrue(self.shell._prefix_allowed('git log --oneline -5'))
        self.assertTrue(self.shell._prefix_allowed('git diff --stat'))
        for command in ('git status && echo hidden', 'git status --short\ngit push',
                        'git log --output=leak', 'git diff --ext-diff', 'git diff --textconv',
                        'git diff --stat --output leak', 'git log --format=%x00',
                        'git -c core.pager=sh status', 'find . -exec touch marker ;',
                        'ssh server', 'rm x', 'python -c pass', 'pytest tests', 'bash script',
                        'rg --pre=sh foo', 'echo $HOME', 'echo ok > file'):
            with self.subTest(command=command):
                self.assertFalse(self.shell._prefix_allowed(command))

    def test_file_read_family_rechecks_aliases_each_time(self):
        first = self.repo / 'first'
        first.write_text('ok')
        (self.repo / 'second').write_text('next')
        (self.repo / '.env').write_text('PRIVATE=hidden')
        self.answers = ['r']
        self.assertEqual(self.command('cat first'), 'ok')
        self.assertEqual(self.command('cat second'), 'next')
        first.unlink()
        first.symlink_to('.env')
        os.link(self.repo / '.env', self.repo / 'hardlink')
        for cmd in ('cat first', 'cat hardlink', 'cat .env', 'cat ../outside',
                    'cat /etc/hosts', 'cat .git/config'):
            self.answers = ['n', '']
            self.assertIn('declined', self.command(cmd))

    def test_auto_modes_do_not_skip_credential_confirmation(self):
        (self.repo / '.env').write_text('NEVER_PRINT_THIS')
        (self.repo / 'alias').symlink_to('.env')
        for mode in ('safe_auto', 'accept_edits', 'yolo'):
            self.permissions.set_permission_mode(mode)
            self.answers = ['n', '', 'n', '']
            self.assertIn('declined', self.command('cat .env'))
            self.assertIn('declined', self.command('cat alias'))
        self.shell.set_policy(LocalShellPolicy(interactive=False))
        self.assertIn('Refused', self.command('cat .env'))
        self.assertNotIn('NEVER_PRINT_THIS', self.output.getvalue())

    def test_user_hook_can_block_edited_command_without_running_original(self):
        owner = mock.Mock(config={'hook_pre_tool_use': 'exit 1'})
        self.shell.bind_owner_session(owner)
        self.answers = ['e', 'touch edited']
        self.assertIn('Blocked', self.command('touch original'))
        self.assertFalse((self.repo / 'original').exists())
        self.assertFalse((self.repo / 'edited').exists())

    def test_operator_rewrite_rechecks_policy_and_destructive_confirmation(self):
        self.answers = ['e', 'echo rewritten']
        with mock.patch('conch.policy.evaluate_required_policy',
                        return_value=PolicyDecision(False, 'blocked')) as required:
            self.assertIn('Denied', self.command('echo original'))
            self.assertEqual(required.call_args.args[1]['arguments']['command'], 'echo rewritten')
        self.answers = ['e', 'rm keep', 'n']
        (self.repo / 'keep').write_text('important')
        self.assertIn('declined', self.command('echo original'))
        self.assertTrue((self.repo / 'keep').exists())

    def test_task_file_shared_with_delegate_but_read_record_is_not(self):
        delegate = self.files.fork()
        self.answers = ['t']
        self.assertIn('Created', self.write('src/app.py'))
        self.assertIn('not been read', self.write('src/app.py', 'second', delegate))
        delegate.call_tool('read_file', {'path': 'src/app.py'})
        self.assertIn('Overwrote', self.write('src/app.py', 'second', delegate))
        self.assertIn('changed on disk', self.write('src/app.py', 'stale'))
        self.answers = ['n', '', 'n', '']
        self.assertIn('declined', self.write('src/other.py'))
        self.permissions.begin_task()
        self.assertIn('declined', self.write('src/app.py', 'third', delegate))
        self.assertEqual((self.repo / 'src/app.py').read_text(), 'second')

    def test_directory_scope_is_recursive_and_excludes_siblings_and_guards(self):
        self.answers = ['d']
        self.write('src/app.py')
        self.permissions.begin_task()
        self.assertIn('Created', self.write('src/sub/mod.py', client=self.files.fork()))
        (self.repo / 'src/link').symlink_to(self.top, target_is_directory=True)
        (self.repo / 'src/other/.git').mkdir(parents=True)
        for name in ('src2/app.py', 'src/../elsewhere', 'src/link/outside', 'src/other/app.py',
                     'src/.env', 'src/.git/hooks/pre-commit', 'src/keys.pem', 'src/.conchrc'):
            with self.subTest(path=name):
                self.answers = ['n', '']
                self.assertIn('declined', self.write(name))
                self.assertFalse((self.repo / name).exists())
        self.assertIn('cannot prompt', self.write('src/noninteractive', client=self.files.remote_variant()))
        self.files.set_policy(LocalShellPolicy(interactive=False))
        self.assertIn('cannot prompt', self.write('src/unattended'))

    def test_batch_review_does_not_borrow_first_file_grant(self):
        self.answers = ['d', 'n', 'do not integrate']
        self.write('src/app.py')
        reason = self.files._approve_change('Integrate', 'worker', str(self.repo / 'src/app.py'),
                                            ['+first', '+other'])
        self.assertIn('do not integrate', reason)

    def test_changing_parent_to_symlink_while_prompted_does_not_redirect_write(self):
        def swap(_):
            (self.repo / 'src').rmdir()
            (self.repo / 'src').symlink_to(self.top, target_is_directory=True)
            return 'd'
        self.files.set_policy(LocalShellPolicy(input_fn=swap))
        self.assertIn('target changed', self.write('src/redirected'))
        self.assertFalse((self.top / 'redirected').exists())

    def test_full_preview_escapes_controls_and_preserves_end_of_file_changes(self):
        self.answers = ['p', 'n', 'why']
        secret = 'ghp_' + 'ABcd1234' * 4
        text = ('x' * 420 + 'tail-of-long-line\n' + 'another\n' * 100
                + 'api_key=' + secret + '\n\x1b[2Jdone\r\nlast')
        self.assertIn('why', self.write('preview', text))
        output = self.output.getvalue()
        self.assertIn('tail-of-long-line', output)
        self.assertIn(r'\x1b[2Jdone\r', output)
        self.assertIn('No newline at end of file', output)
        self.assertNotIn(secret, output)
        self.assertNotIn('\x1b[2J', output)
        self.assertFalse((self.repo / 'preview').exists())

    def test_private_defaults_and_sensitive_data_never_auto_apply_or_print(self):
        self.answers = ['a', 'n', '', 'n', '']
        self.write('regular')
        with mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(self.repo)}):
            self.assertIn('declined', self.write('conch/continuity/repo.json', 'private data'))
        self.assertIn('declined', self.write('.env', 'VALUE=private data'))
        self.assertNotIn('private data', self.output.getvalue())
