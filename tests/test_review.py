"""Drive /diff through prompt-toolkit and real Git, including approvals."""

import asyncio
import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from conch.filetools import FileToolsClient
from conch.gitcheckpoint import GitCheckpoints
from conch.review import Review
from tests.test_coding import git
from tests.test_fanout import _Parent


class ReviewTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = patch.dict(os.environ, HOME=state.name, XDG_CONFIG_HOME=state.name,
                         XDG_STATE_HOME=state.name, XDG_DATA_HOME=state.name)
        env.start()
        self.addCleanup(env.stop)
        self.parent = _Parent(self, mode='accept_edits', worker=self.worker, fanout_check='true')
        self.session = self.parent.session
        self.root = Path(self.session.cwd).resolve()
        self.path = self.root / 'code file'
        self.base = ''.join(f'line {i}\n' for i in range(30))
        self.first = self.base.replace('line 1\n', 'first\nextra\n')
        self.last = self.base.replace('line 29\n', 'last')
        self.both = self.first.replace('line 29\n', 'last')
        git(self.root, 'init', '-q')
        self.path.write_text(self.base)
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-qm', 'base')
        self.client = FileToolsClient(self.session.permissions)
        self.client.set_cwd(self.session.cwd)
        for name in ('read_file', 'edit_file', 'write_file'):
            self.session.builtin_clients[name] = self.client
            self.session.chat_state.tools.append({'function': {'name': name}})
        self.ckpt = GitCheckpoints(self.session.config, self.session.cwd)
        self.review = Review(self.session, self.ckpt)

    def worker(self, env, timeout):
        Path(env['cwd'], self.path.name).write_text(self.both)
        Path(env['cwd'], 'new').write_text('extra\n')
        return dict(ok=True, summary='changes')

    def proposal(self):
        return self.parent.fan_out(dict(task='fix', mode='coding', files=[self.path.name, 'new']))

    def panel(self, keys, **kwargs):
        with create_pipe_input() as pipe:
            pipe.send_text(keys)
            return asyncio.run(asyncio.wait_for(self.review.panel(
                input=pipe, output=DummyOutput(), **kwargs), timeout=5))

    def apply(self, action):
        self.assertIsNotNone(action)
        with contextlib.redirect_stdout(io.StringIO()):
            return self.review.execute(action)

    def turn(self, target):
        before = self.ckpt.snapshot('edit', kind='before')
        self.path.write_text(target)
        self.review.record(before, self.ckpt.snapshot('edit'))

    def test_turn_reject_selected_hunk_preserves_staged_and_unstaged_baseline(self):
        self.path.write_text('staged\n' + self.base)
        git(self.root, 'add', self.path.name)
        staged = git(self.root, 'diff', '--cached')
        self.path.write_text('unstaged\n' + self.base)
        self.turn('unstaged\n' + self.both)
        self.assertIn('Before turn', self.review.describe())
        self.assertIn('+3', self.review.summary())
        self.assertIsNone(self.panel('r\rynq', read_only=True))
        self.assertIsNone(self.panel('r\rnq'))
        self.assertIsNone(self.panel('jr\ryq'))  # baseline is read-only
        result = self.apply(self.panel(']r\ry'))
        self.assertEqual(self.path.read_text(), 'unstaged\n' + self.last, result)
        self.assertIn('/checkpoint', result)
        self.assertEqual(git(self.root, 'diff', '--cached'), staged)
        result = self.apply(self.panel('r\ry'))
        self.assertEqual(self.path.read_text(), 'unstaged\n' + self.base, result)
        self.assertEqual(git(self.root, 'diff', '--cached'), staged)

    def test_stale_hidden_edit_outside_hunk_and_symlink_are_not_clobbered(self):
        self.turn(self.first)
        action = self.panel('r\ry')
        git(self.root, 'update-index', '--assume-unchanged', self.path.name)
        self.path.write_text(self.both)
        self.assertIn('Stale', self.apply(action))
        self.assertEqual(self.path.read_text(), self.both)
        self.path.rename(self.root / 'elsewhere')
        self.path.symlink_to(self.root / 'elsewhere')
        self.assertIn('refused', self.apply(action))
        self.assertEqual(self.path.read_text(), self.both)

    def test_dirty_tracked_secrets_never_appear_in_worktree_preview(self):
        protected = ['.env.local', 'id_rsa.bak', 'credentials.json', 'client.key']
        for name in protected:
            (self.root / name).write_text('not public before\n')
        git(self.root, 'add', *protected)
        git(self.root, 'commit', '-qm', 'tracked credentials')
        for name in protected:
            (self.root / name).write_text('not public after\n')
        self.path.write_text(self.first)
        shown = self.review.describe()
        self.assertIn('Worktree', shown)
        self.assertIn('+first', shown)
        self.assertIn('protected path', shown)
        self.assertNotIn('not public', shown)

    def test_added_and_deleted_files_and_redacted_preview(self):
        before = self.ckpt.snapshot('files', kind='before')
        self.path.unlink()
        new = self.root / 'new'
        new.write_text('token=notForDisplay12345\x1b]8;;example\x07\n')
        self.review.record(before, self.ckpt.snapshot('files'))
        shown = self.review.describe()
        self.assertIn('A new', shown)
        self.assertIn('D code file', shown)
        self.assertNotIn('notForDisplay', shown)
        self.assertNotIn('\x1b', shown)
        result = self.apply(self.panel('rjr\ry'))
        self.assertFalse(new.exists(), result)
        self.assertEqual(self.path.read_text(), self.base)
        self.assertFalse(git(self.root, 'diff', '--cached'))

    def test_accept_one_hunk_and_reject_mode_and_other_hunk(self):
        before = self.ckpt.snapshot('chmod', kind='before')
        self.path.write_text(self.both)
        self.path.chmod(0o755)
        self.review.record(before, self.ckpt.snapshot('chmod'))
        result = self.apply(self.panel(']r]a]r\ry'))
        self.assertFalse(self.path.stat().st_mode & 0o100, result)
        self.assertEqual(self.path.read_text(), self.first, result)
        self.assertFalse(git(self.root, 'diff', '--cached'))

    def test_worker_rejection_survives_failed_subset_check(self):
        self.proposal()
        self.parent.config['fanout_check'] = 'exit 9'
        result = self.apply(self.panel(']r]a\ry'))
        self.assertIn('refused', result)
        self.parent.config['fanout_check'] = 'true'
        self.assertIn('rejected hunks', self.parent.client.control('integrate', 'j1'))
        self.assertEqual(self.path.read_text(), self.base)

    def test_worker_subset_rechecked_then_checkpointed_and_consumed(self):
        self.assertIn('verified', self.proposal())
        action = self.panel(']]a\ry')
        self.parent.config['fanout_check'] = "grep -q first 'code file'"
        self.assertIn('refused', self.apply(action))
        self.assertEqual(self.path.read_text(), self.base)
        self.assertFalse(self.ckpt.list())
        self.parent.config['fanout_check'] = "test ! -f new && grep -q last 'code file'"
        result = self.apply(action)
        self.assertEqual(self.path.read_text(), self.last, result)
        self.assertIn('partially integrated', result)
        self.assertFalse((self.root / 'new').exists())
        self.assertFalse(git(self.root, 'diff', '--cached'))
        self.assertEqual([e['kind'] for e in self.ckpt.list()], ['before', 'after'])
        self.assertIn('Error', self.parent.client.control('integrate', 'j1'))

    def test_worker_rejected_hunks_cannot_be_integrated_via_tool(self):
        self.proposal()
        self.apply(self.panel(']r\ry'))
        self.assertIn('rejected hunks', self.parent.client.control('integrate', 'j1'))
        result = self.apply(self.panel('iy'))
        self.assertEqual(self.path.read_text(), self.last, result)
        self.assertTrue((self.root / 'new').exists())

    def test_failed_worker_can_receive_feedback_but_not_integrate(self):
        self.parent.config['fanout_check'] = 'exit 8'
        self.assertIn('failed', self.proposal())
        self.assertIsNone(self.panel('ia\ryq'))
        result = self.apply(self.panel(']mplease fix checks\ry'))
        self.assertIn('j2', result)
        self.parent.client.control('wait', 'j2')
        self.assertIn('please fix checks', self.parent.envelopes[-1]['context'])
        self.assertIn('code file', self.parent.envelopes[-1]['context'])
        self.assertEqual(self.path.read_text(), self.base)

    def test_worker_refuses_policy_change_and_missing_checkpoint(self):
        self.proposal()
        action = self.panel('iy')
        self.parent.shell._exec_backend = object()
        self.assertIn('sandbox', self.apply(action))
        self.parent.shell._exec_backend = None
        self.session.config['git_checkpoints'] = 'false'
        self.assertIn('Cannot checkpoint', self.apply(action))
        self.assertEqual(self.path.read_text(), self.base)
