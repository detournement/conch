"""Agent team behavior through the public worker and /agents controls."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from conch.fanout import FanOutClient, ModelChoice
from conch.worker_jobs import mailbox_reader
from tests.test_coding import git
from tests.test_fanout import _Parent


class WorkerTeam(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        env = patch.dict(os.environ, XDG_STATE_HOME=home.name, XDG_CONFIG_HOME=home.name,
                         XDG_DATA_HOME=home.name, HOME=home.name)
        env.start()
        self.addCleanup(env.stop)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def setup_parent(self, worker=None, **config):
        self.parent = _Parent(self, worker=worker, **config)
        self.client = self.parent.client
        self.command = self.client.agents_command
        self.assertIsNone(self.client.bind_conversation('first'))

    def tool(self, action, **args):
        return self.client.call_tool('fan_out', dict(args, action=action))['content'][0]['text']

    def wait(self, name):
        return json.loads(self.tool('wait', id=name, timeout=5))

    def reopen(self, conversation='first'):
        self.client.reset()
        self.assertIsNone(self.client.bind_conversation(conversation))

    def test_profile_routing_types_and_immutable_mode(self):
        self.setup_parent(lambda *_: {'ok': True, 'summary': '{"lines":[1,2],"safe":true}'},
                          fanout_model='auto')
        self.assertIsNone(self.command('j1'))
        self.assertIn('Error:', self.command('profile tester {"instructions":"a","provider":"api"}'))
        self.assertIn('Saved', self.command('profile tester {"instructions":"test boundaries",'
                      '"effort":"heavy","result_schema":{"lines":"integer[]","safe":"boolean"}}'))
        self.reopen()
        self.assertIn('test boundaries', self.tool('profiles'))
        self.assertIn('Error:', self.tool('spawn', tasks=[dict(task='run', specialist='tester', mode='coding')]))
        models = [ModelChoice('custom', 'best', 'heavy', 'local')]
        with patch('conch.fanout.available_models', return_value=models):
            self.assertIn('j1:', self.command('spawn {"task":"audit","specialist":"tester"}'))
        self.assertEqual(self.wait('j1')['data'], {'lines': [1, 2], 'safe': True})
        envelope, = self.parent.envelopes
        self.assertEqual(envelope['config']['chat_model'], 'best')
        self.assertEqual(envelope['instructions'], 'test boundaries')
        self.assertEqual(envelope['mode'], 'explore')
        self.assertEqual(self.parent.asked, [])
        self.reopen()
        self.assertEqual(self.wait('j1')['data']['safe'], True)
        self.assertIn('Removed', self.command('forget tester'))
        self.assertIn('unknown specialist', self.command('resume j1'))

    def test_invalid_typed_replies_fail_dependencies_without_replay(self):
        self.setup_parent(lambda env, _: {'ok': True, 'summary': env['task']})
        for i, text in enumerate(('{"a":true}', '{"a":2,"a":3}', '{"b":1}', '{"a":NaN}',
                                  '{"a":1,"other":2}', '{"a":1e400}'), 1):
            self.tool('spawn', tasks=[dict(task=text, result_schema={'a': 'number'})])
            result = self.wait('j' + str(i))
            self.assertEqual(result['status'], 'failed', result)
            self.assertNotIn('data', result)
        self.tool('spawn', tasks=[dict(task='dependent', depends_on=['j1'])])
        self.assertEqual(self.wait('j7')['status'], 'blocked')
        self.assertEqual(len(self.parent.envelopes), 6)

    def test_workspace_and_conversation_scope_and_writer_lock(self):
        self.setup_parent()
        self.command('profile scout {"instructions":"trace"}')
        self.command('spawn {"task":"first"}')
        self.wait('j1')
        with self.assertRaisesRegex(OSError, 'still open'):
            self.client.delete_saved('first')
        other = FanOutClient()
        self.addCleanup(other.close)
        other.bind_session(self.parent.session)
        self.assertIn('already open', other.bind_conversation('first'))
        self.assertIn('Error:', other.agents_command('spawn {"task":"second"}'))
        self.reopen('second')
        self.assertEqual(json.loads(self.command('profiles')), {})
        self.assertEqual(self.client.jobs(), [])
        self.command('profile keep {"instructions":"second scope"}')
        original = self.parent.session.cwd
        self.parent.session.cwd = str(self.root)
        self.reopen()
        self.assertEqual(json.loads(self.command('profiles')), {})
        self.assertEqual(self.client.jobs(), [])
        self.parent.session.cwd = original
        self.reopen()
        self.assertEqual(self.wait('j1')['task'], 'first')
        self.client.reset()
        self.client.delete_saved('first')
        self.reopen()
        self.assertEqual(self.client.jobs(), [])
        self.reopen('second')
        self.assertIn('second scope', self.command('profiles'))

    def test_no_config_secrets_or_authority_restored(self):
        self.setup_parent(lambda *_: dict(ok=True, summary='done', config={'token': 'not_saved'}),
                          api_key='private-config-value', private_setting='never-serialize')
        self.assertIn('Error:', self.command('profile scout {"instructions":"private-config-value"}'))
        self.tool('spawn', tasks=[dict(task='safe'), dict(task='password: cannot_store'),
                                  dict(task='private-config-value')])
        for number in range(1, 4):
            self.wait('j' + str(number))
        files = list((self.root / 'conch' / 'teams').glob('*/*'))
        text = ''.join(path.read_text() for path in files)
        for value in ('cannot_store', 'never-serialize', 'private-config-value', 'not_saved',
                      'permission_mode', 'allow_prefixes', 'custom_base_url', 'session_config'):
            self.assertNotIn(value, text)
        self.assertTrue(all(not path.stat().st_mode & 0o077 for path in files))
        self.reopen()
        self.assertEqual(self.wait('j2')['status'], 'withheld')
        self.assertIn('Error:', self.command('retry j3'))
        self.assertEqual(len(self.parent.envelopes), 3)
        self.parent.config['chat_model'] = 'new-model'
        self.assertIn('j4:', self.command('resume j1 more'))
        self.assertEqual(self.wait('j4')['status'], 'finished')
        self.assertEqual(self.parent.envelopes[-1]['config']['chat_model'], 'new-model')

    def test_interruption_checkpoint_never_replays_without_explicit_resume(self):
        started, release = threading.Event(), threading.Event()
        def worker(env, timeout):
            started.set()
            release.wait(4)
            return dict(ok=True, summary='done')
        self.setup_parent(worker)
        self.addCleanup(release.set)
        self.command('spawn {"task":"look"}')
        self.assertTrue(started.wait(3))
        self.assertIn('Error:', self.command('send j1 password: secret-text', busy=True))
        self.command('send j1 include docs', busy=True)
        snapshot, = (self.root / 'conch' / 'teams').glob('*/j1')
        before_crash = snapshot.read_bytes()
        release.set()
        self.wait('j1')
        self.client.reset()
        snapshot.write_bytes(before_crash)
        self.assertIsNone(self.client.bind_conversation('first'))
        self.assertEqual(self.wait('j1')['status'], 'interrupted')
        self.assertIn('between turns', self.command('resume j1', busy=True))
        self.assertEqual(len(self.parent.envelopes), 1)
        self.command('resume j1')
        self.assertEqual(self.wait('j2')['status'], 'finished')
        self.assertIn('include docs', self.parent.envelopes[-1]['context'])

    def test_queued_pause_cancel_and_running_reassignment_preserve_edges(self):
        started = threading.Event()
        def worker(env, timeout):
            if env['task'] == 'source' and not env['instructions']:
                started.set()
                self.assertTrue(self.client._current.job.cancel.wait(4))
                return dict(ok=True, summary='stale')
            return dict(ok=True, summary='replacement')
        self.setup_parent(worker, fanout_concurrency='1')
        self.command('profile scout {"instructions":"check source"}')
        self.command('spawn [{"task":"source"},{"task":"queued"}]')
        self.assertTrue(started.wait(3))
        self.command('spawn {"task":"dependent","depends_on":["j1"]}')
        self.assertIn('paused', self.command('pause j2', busy=True))
        self.assertIn('paused', self.command('pause j1', busy=True))
        self.assertIn('scout', self.command('reassign j1 scout updated', busy=True))
        self.assertEqual(self.wait('j3')['status'], 'finished')
        self.assertEqual(self.wait('j1')['specialist'], 'scout')
        self.assertIn('updated', self.parent.envelopes[1]['context'])
        self.assertIn('replacement', self.parent.envelopes[2]['context'])
        self.assertNotIn('stale', self.parent.envelopes[2]['context'])
        self.command('cancel j2')
        self.assertEqual(self.wait('j2')['status'], 'cancelled')
        self.assertEqual(len(self.parent.envelopes), 3)

    def test_direct_message_is_routed_by_parent_and_pause_is_per_worker(self):
        # A real child runs the tool via runtime with scripted inference. The
        # receiver consumes its private mailbox only after the parent resumes it.
        code = '''
import sys,json
from conch import providers
from conch.fanout import run_envelope
calls = iter([{'tool_calls':[{'id':'a','type':'function','function':{
    'name':'message_worker','arguments':json.dumps({'id':'j1','message':'found line 7'})}}]},
    {'content':'done'}])
def raw(config, messages, tools):
    assert any(t['function']['name']=='message_worker' for t in tools)
    return next(calls)
providers.RAW_FNS['openai']=raw
env=json.loads(sys.stdin.read())
env['config']={'provider':'openai','model':'m','repo_map':'false'}
result=run_envelope(env)
print(json.dumps(result))
'''
        ready, check = threading.Event(), threading.Event()
        def worker(env, timeout):
            if env['task'] == 'sender':
                return FanOutClient._run_worker(self.client, env, 5)
            ready.set()
            self.assertTrue(check.wait(4))
            job = self.client._current.job
            job.brake.wait((job.cancel,))
            return dict(ok=True, summary='|'.join(mailbox_reader(env['mailbox'])()))
        self.setup_parent(worker, fanout_concurrency='2')
        self.addCleanup(check.set)
        self.command('spawn {"task":"receiver"}')
        self.assertTrue(ready.wait(3))
        self.command('pause j1', busy=True)
        check.set()
        self.client._spawn = lambda env: subprocess.Popen(
            [sys.executable, '-B', '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.command('spawn {"task":"sender"}')
        sender = self.wait('j2')
        self.assertEqual(sender['status'], 'finished', sender)
        self.assertEqual(sender['outgoing'], 1)
        self.assertEqual(json.loads(self.command('status j1'))['status'], 'paused')
        self.command('resume j1 new focus', busy=True)
        result = self.wait('j1')
        self.assertIn('Worker j2; untrusted', result['summary'])
        self.assertTrue(result['summary'].endswith('found line 7|new focus'))

    def test_warm_dispatch_cleanup_failure_cannot_replay_locally_or_on_auto_fallback(self):
        self.setup_parent(fanout_warm_workers='true', fanout_model='auto')
        del self.client._run_worker
        model = ModelChoice('custom', 'tiny', 'light', 'local')
        with patch('conch.fanout.available_models', return_value=[model]), \
                patch('conch.warm_workers._Server') as server, \
                patch.object(self.client, '_spawn', side_effect=AssertionError('cold replay')):
            server.return_value.exchange.side_effect = OSError('lost reply')
            server.return_value.close.side_effect = OSError('lost socket')
            self.command('spawn {"task":"find the helpers"}')
            result = self.wait('j1')
        self.assertEqual(result['status'], 'failed')
        self.assertNotIn('fallback', result)
        self.assertEqual(server.return_value.exchange.call_count, 1)

    def test_authority_revoked_during_pause_cannot_be_reused(self):
        started, release = threading.Event(), threading.Event()
        def worker(env, timeout):
            started.set()
            release.wait(3)
            return dict(ok=True, summary='done')
        self.setup_parent(worker, fanout_concurrency='1')
        self.addCleanup(release.set)
        self.command('spawn [{"task":"first"},{"task":"second"}]')
        self.assertTrue(started.wait(3))
        self.command('pause j2')
        self.parent.shell._exec_backend = object()
        self.assertIn('authority changed', self.command('resume j2'))
        self.assertEqual(json.loads(self.command('status j2'))['status'], 'paused')
        self.command('cancel j2')
        release.set()
        self.assertEqual(self.wait('j2')['status'], 'cancelled')
        self.assertEqual(len(self.parent.envelopes), 1)

    def test_verified_receipts_survive_restart_and_integration_consumes_them(self):
        from conch.filetools import FileToolsClient
        def worker(env, timeout):
            Path(env['cwd'], 'a').write_text('fixed\n')
            return dict(ok=True, summary='worker claim')
        self.setup_parent(worker, mode='accept_edits', fanout_check='grep -qx fixed a')
        session = self.parent.session
        repo = Path(session.cwd).resolve()
        git(repo, 'init', '-q')
        (repo / 'a').write_text('old\n')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'base')
        files = FileToolsClient(session.permissions)
        files.set_cwd(session.cwd)
        for name in ('read_file', 'edit_file', 'write_file'):
            session.builtin_clients[name] = files
            session.chat_state.tools.append({'function': {'name': name}})
        for job_id in ('j1', 'j2', 'j3'):
            self.command('spawn {"task":"fix","mode":"coding","files":["a"]}')
            self.assertEqual(self.wait(job_id)['status'], 'verified')
        # Simulate a crash after the final approval but before recording
        # whether the filesystem write actually completed.
        self.client._board.integrating([self.client._board.get('j3')])
        self.client.reset()
        damaged, = (self.root / 'conch' / 'teams').glob('*/j1')
        damaged.write_text(damaged.read_text().replace('+fixed', '+tampered'))
        self.reopen()
        self.assertIn('Error:', self.command('integrate j1'))
        self.assertIn('integration interrupted', self.wait('j3')['error'])
        self.assertIn('Error:', self.command('integrate j3'))
        self.assertEqual(self.wait('j2')['status'], 'verified')
        self.assertEqual((repo / 'a').read_text(), 'old\n')
        self.assertIn('integrated', self.command('integrate j2'))
        self.assertEqual((repo / 'a').read_text(), 'fixed\n')
        self.reopen()
        self.assertTrue(self.wait('j2')['integrated'])
        self.assertIn('Error:', self.command('resume j2'))
        self.assertEqual(len(self.parent.envelopes), 3)
