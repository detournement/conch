"""Consumer-level fan_out actions, with a real private Git checkout and checks."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from conch.fanout import ModelChoice, run_envelope
from conch.filetools import FileToolsClient
from conch.fleet.client import build_task_envelope
from conch.fleet.taskexec import TaskExecutor
from conch.swarm.protocol import new_id
from conch.worker_jobs import mailbox_reader
from conch.worker_routing import Outcomes
from tests.test_coding import git
from tests.test_fanout import _Parent


class WorkerJobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, XDG_STATE_HOME=tmp.name, XDG_CONFIG_HOME=tmp.name,
                         HOME=tmp.name, XDG_DATA_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def call(self, action, **args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = self.parent.client.call_tool('fan_out', dict(args, action=action))
        return result['content'][0]['text']

    def wait(self, job):
        return json.loads(self.call('wait', id=job, timeout=5))

    def test_spawn_mailbox_dependencies_and_usage_are_not_replayed(self):
        started, release = threading.Event(), threading.Event()
        contexts = []

        def worker(envelope, timeout):
            if envelope['task'] == 'source' and not contexts:
                started.set()
                self.assertTrue(release.wait(5))
                take = mailbox_reader(envelope['mailbox'])
                self.assertEqual(take(), ['focus on api'])
                self.assertEqual(take(), [])
            contexts.append(envelope['context'])
            return dict(ok=True, summary='read contracts', input_tokens=3, output_tokens=2)

        self.parent = _Parent(self, worker=worker, fanout_concurrency='1')
        self.addCleanup(release.set)
        self.assertIn('j1:', self.call('spawn', tasks=[dict(task='source', name='API audit')]))
        self.assertEqual(self.parent.client.jobs()[0]['name'], 'API audit')
        self.assertTrue(started.wait(3))
        self.assertIn('j2:', self.call('spawn', tasks=[dict(task='use', depends_on=['j1'])]))
        self.assertEqual(json.loads(self.call('status', id='j2'))['status'], 'queued')
        self.assertIn('Queued', self.call('send', id='j1', message='focus on api'))
        self.assertEqual(json.loads(self.call('wait', id='j1', timeout=0))['status'], 'running')
        release.set()
        self.assertEqual(self.wait('j2')['status'], 'finished')
        self.assertIn('read contracts', contexts[1])
        self.wait('j1')
        self.wait('j2')
        self.assertEqual(self.parent.usage['input_tokens'], 6)
        self.assertEqual(self.parent.usage['turns'], 2)
        self.assertIn('Error:', self.call('send', id='j1', message='late'))
        self.assertIn('j3:', self.call('resume', id='j1', message='and tests'))
        self.wait('j3')
        self.assertIn('and tests', contexts[-1])
        self.assertIn('focus on api', contexts[-1])
        self.parent.client.reset()
        self.assertEqual(self.parent.client.jobs(), [])

    def test_single_cancel_blocks_dependents_and_retry_has_fresh_identity(self):
        release = threading.Event()

        def worker(env, timeout):
            release.wait(5)
            return dict(ok=True, summary='done')

        self.parent = _Parent(self, worker=worker, fanout_concurrency='1')
        self.addCleanup(release.set)
        self.call('spawn', tasks=[dict(task='running'), dict(task='cancel me')])
        self.call('spawn', tasks=[dict(task='dependent', depends_on=['j2'])])
        self.call('cancel', id='j2')
        self.assertEqual(self.wait('j2')['status'], 'cancelled')
        self.assertEqual(self.wait('j3')['status'], 'blocked')
        self.assertIn('j4:', self.call('retry', id='j2'))
        self.assertIn('Error:', self.call('spawn', tasks=[dict(task='dangling', depends_on=['j5'])]))
        release.set()
        self.assertEqual(self.wait('j4')['status'], 'finished')
        self.assertEqual([e['task'] for e in self.parent.envelopes], ['running', 'cancel me'])

    def coding(self, worker, check):
        self.parent = _Parent(self, worker=worker, mode='accept_edits', fanout_check=check)
        session = self.parent.session
        self.repo = Path(session.cwd).resolve()
        git(self.repo, 'init', '-q')
        (self.repo / 'a').write_text('old\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'base')
        files = FileToolsClient(session.permissions)
        files.set_cwd(session.cwd)
        for name in ('read_file', 'edit_file', 'write_file'):
            session.builtin_clients[name] = files
            session.chat_state.tools.append({'function': {'name': name}})
        self.task = dict(task='fix', mode='coding', files=['a'])

    def test_isolation_verification_and_explicit_unstaged_integration(self):
        def worker(env, timeout):
            self.assertNotIn('local_shell', env['tools'])
            Path(env['cwd'], 'a').write_text('fixed\n')
            return dict(ok=True, summary='worker claim')

        self.coding(worker, 'grep -qx fixed a')
        self.assertIn('overlapping', self.call('spawn', tasks=[self.task, self.task]).lower())
        self.assertIn('verified', self.call('run', tasks=[self.task]))
        self.assertEqual((self.repo / 'a').read_text(), 'old\n')
        self.assertIn('+fixed', self.call('diff', id='j1'))
        self.assertEqual(self.wait('j1')['checks'][0]['exit_code'], 0)
        self.parent.config['fanout_check'] = 'exit 9'
        self.assertIn('refused', self.call('integrate', ids=['j1']))
        self.assertEqual((self.repo / 'a').read_text(), 'old\n')
        self.parent.config['fanout_check'] = 'grep -qx fixed a'
        self.assertEqual(json.loads(self.call('integrate', id='j1'))['files'], ['a'])
        self.assertEqual((self.repo / 'a').read_text(), 'fixed\n')
        self.assertEqual(git(self.repo, 'diff', '--cached'), b'')
        self.assertIn('Error:', self.call('integrate', id='j1'))

    def test_review_cannot_apply_an_old_job_after_reset_reuses_its_id(self):
        def worker(env, timeout):
            Path(env['cwd'], 'a').write_text('fixed\n')
            return dict(ok=True, summary='complete')

        self.coding(worker, 'true')
        client = self.parent.client
        self.call('run', tasks=[self.task])
        jobs = client.review_jobs()
        self.assertEqual([job.id for job in jobs], ['j1'])
        client.reset()
        self.call('run', tasks=[self.task])
        with self.assertRaisesRegex(ValueError, 'changed while reviewing'):
            client.integrate_review(jobs, {}, None)
        self.assertEqual((self.repo / 'a').read_text(), 'old\n')

    def test_checks_not_a_summary_decide_coding_success(self):
        def worker(env, timeout):
            if env['task'] != 'nothing':
                Path(env['cwd'], 'a').write_text('broken\n')
            return dict(ok=True, summary='all tests passed')

        self.coding(worker, 'exit 7')
        for index, (command, desc, status) in enumerate([
                ('exit 7', 'fix', 'failed'), ('', 'fix', 'blocked'),
                ('true', 'nothing', 'blocked')], 1):
            self.parent.config['fanout_check'] = command
            self.call('spawn', tasks=[dict(self.task, task=desc)])
            job = 'j' + str(index)
            self.assertEqual(self.wait(job)['status'], status)
            self.assertIn('Error:', self.call('integrate', id=job))
        self.assertEqual((self.repo / 'a').read_text(), 'old\n')
        self.parent.shell._exec_backend = object()
        self.assertIn('sandbox', self.call('spawn', tasks=[self.task]))

    def test_worker_rejects_escape_before_writing_and_receives_pending_guidance(self):
        mailbox = self.root / 'mail'
        mailbox.mkdir()
        (mailbox / '0').write_text('use the new spec')
        target = self.root / 'escape'
        script = iter([{'tool_calls': [{'id': '1', 'type': 'function', 'function': {
            'name': 'write_file', 'arguments': json.dumps({'path': str(target), 'content': 'bad'})}}]},
            {'content': 'finished'}])
        seen = []

        def raw(config, messages, tools):
            seen.extend(m.get('content', '') for m in messages)
            return next(script)

        with patch.dict('conch.providers.RAW_FNS', {'openai': raw}):
            result = run_envelope(dict(config=dict(provider='openai', model='m'),
                cwd=str(self.root), tools=['write_file'], mode='coding', permission_mode='yolo',
                files=['only'], mailbox=str(mailbox), task='change only'))
        self.assertTrue(result['ok'], result)
        self.assertIn('use the new spec', seen)
        self.assertIn('Refused:', str(seen))
        self.assertFalse(target.exists())

    def test_outcomes_only_rank_eligible_same_tier_peers(self):
        store = Outcomes(self.root)
        a, b, c = [ModelChoice('custom', name, tier, 'local')
                   for name, tier in [('a', 'standard'), ('b', 'standard'), ('c', 'heavy')]]
        def choose():
            return store.choose([a, b, c], a, {}, 'coding', 'standard')
        for _ in range(2):
            store.record(b, {}, 'coding', 'standard', 'verified', 1, 0)
        self.assertEqual(choose().label, a.label)
        for _ in range(5):
            store.record(c, {}, 'coding', 'standard', 'verified', .1, 0)
            store.record(a, {}, 'coding', 'standard', 'finished', 2, 0)
            store.record(b, {}, 'coding', 'standard', 'verified', 1, 0)
        self.assertEqual(choose().label, b.label)
        self.assertEqual(store.choose([a, b], a, {}, 'explore', 'standard').label, a.label)
        self.assertEqual(store.choose([a, c], a, {}, 'coding', 'standard').label, a.label)

    def test_coding_role_cannot_expand_caller_authority(self):
        from conch.fleet.authority import AuthorityError
        with self.assertRaises(AuthorityError):
            build_task_envelope(task='code', mission_id=new_id('msn'), role='coding',
                                caller={'actions': ['read'], 'tools': ['local_shell']})

    def test_fleet_coding_requires_host_evidence_and_a_deliverable(self):
        for command, artifact, expected in [('', True, 'blocked'), ('false', True, 'failed'),
                                             ('true', False, 'blocked'), ('test -s out/a', True, 'verified')]:
            envelope = build_task_envelope(task='code', mission_id=new_id('msn'), role='coding')
            workspace = self.root / 'workspaces' / envelope.task_id
            workspace.mkdir(parents=True)
            (workspace / 'task.json').write_text(json.dumps(dict(envelope=envelope.to_dict(), attempt=1, fence=1)))
            (self.root / 'config.json').write_text(json.dumps(dict(fleet_coding_check=command)))
            if artifact:
                (workspace / 'out').mkdir()
                (workspace / 'out/a').write_text('delivery')
            script = self.root / 'script'
            script.write_text(json.dumps([{'content': 'I verified it'}]))
            with patch.dict(os.environ, CONCH_FLEET_TASK_SCRIPT=str(script)):
                TaskExecutor(self.root, envelope.task_id, 1).run()
            receipt = json.loads((workspace / 'result-1.json').read_text())
            self.assertEqual(receipt['payload']['verification']['status'], expected, receipt)
            self.assertEqual(receipt['outcome'] == 'success', expected == 'verified')
