"""Exercise immutable worker evidence on real, disposable local Git repositories."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from conch.coding import base_commit
from conch.coding_jobs import apply_jobs, run_coding, run_review
from conch.ebrake import PauseController
from conch.filetools import FileToolsClient
from conch.tooling import PermissionState
from conch.worker_jobs import Job
from tests.test_coding import git
from tests.test_fanout import _Parent


class ProposalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        git(self.root, 'init', '-q')
        (self.root / 'lib').write_text('before\n')
        (self.root / 'obsolete').write_text('remove\n')
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-qm', 'initial')
        self.jobs = {}
        self.controller = PauseController()
        self.addCleanup(self.controller.close)
        self.cancel = threading.Event()
        permission = PermissionState(permission_mode='accept_edits')
        self.files = FileToolsClient(permission)
        self.files.set_cwd(str(self.root))
        clients = {k: self.files for k in ('read_file', 'edit_file', 'write_file', 'grep', 'glob')}
        self.session = SimpleNamespace(
            cwd=str(self.root), config={'fanout_check': 'true'}, permissions=permission,
            _closed_event=threading.Event(), builtin_clients=clients,
            chat_state=SimpleNamespace(tools=[{'function': {'name': name}} for name in clients]))

    def job(self, files, worker, **extra):
        review = 'review_id' in extra
        mode = 'explore' if review else 'coding'
        task = dict(mode=mode, files=files, base=base_commit(self.session.cwd), timeout=3, **extra)
        env = dict(cwd=self.session.cwd, config=dict(self.session.config), mode=mode,
                   tools=list(self.session.builtin_clients) + ['local_shell', 'web_fetch'])
        job = Job(task, env)
        job.id = f'j{len(self.jobs) + 1}'
        self.jobs[job.id] = job

        def execute(envelope, timeout, serial):
            self.assertNotEqual(envelope['cwd'], self.session.cwd)
            summary = worker(Path(envelope['cwd']), envelope)
            return dict(ok=True, summary=summary or 'author claims no defects')

        run = run_review if review else run_coding
        job.result = run(job, env, execute, False, self.controller,
                         session=self.session, get_job=self.jobs.__getitem__)
        job.status = job.result.get('status', 'finished' if job.result['ok'] else 'failed')
        job.done.set()
        return job

    def propose(self, text='after\n'):
        def worker(root, env):
            (root / 'lib').write_text(text)
        job = self.job(['lib'], worker)
        self.assertEqual(job.status, 'verified', job.result)
        return job

    def apply(self, *jobs, **kwargs):
        with redirect_stdout(io.StringIO()):
            return apply_jobs(self.session, jobs, self.cancel, get_job=self.jobs.__getitem__, **kwargs)

    def reject(self, job):
        selection = {job.id: (job.result['patch'], {}, {'lib': {0}})}
        self.assertIn('Rejected', self.apply(job, selections=selection))

    def test_add_delete_and_edit_snapshot_is_read_only_and_not_in_child_patch(self):
        def author(root, env):
            (root / 'obsolete').unlink()
            (root / 'new').write_text('new\n')
            (root / 'lib').write_text('after\n')

        def child(root, env):
            self.assertFalse((root / 'obsolete').exists())
            self.assertEqual((root / 'new').read_text(), 'new\n')
            (root / 'test').write_text((root / 'lib').read_text())

        source = self.job(['lib', 'new', 'obsolete'], author)
        self.session.config['fanout_check'] = 'cmp lib test && test -s new && test ! -e obsolete'
        dependent = self.job(['test'], child, patch_from=[source.id])
        self.assertEqual(dependent.status, 'verified', dependent.result)
        self.assertEqual(dependent.result['inputs'], {source.id: source.result['snapshot']})
        self.assertEqual(dependent.result['files'], ['test'])
        self.assertNotIn('a/lib', dependent.result['patch'])
        with self.assertRaisesRegex(ValueError, 'include required snapshots'):
            self.apply(dependent)
        self.assertFalse((self.root / 'test').exists())
        self.assertTrue((self.root / 'obsolete').exists())
        self.assertEqual((self.root / 'lib').read_text(), 'before\n')
        self.assertEqual(json.loads(self.apply(dependent, source))['status'], 'integrated')
        self.assertEqual((self.root / 'test').read_text(), 'after\n')
        self.assertFalse((self.root / 'obsolete').exists())
        self.assertEqual(git(self.root, 'diff', '--cached'), b'')
        with self.assertRaises(ValueError):
            self.apply(dependent, source)

    def test_pinned_snapshot_cannot_be_mutated_by_worker_or_verifier(self):
        source = self.propose()

        def denied(root, env):
            self.fail('Overlapping worker must not run')
        collision = self.job(['LIB'], denied, patch_from=[source.id])
        self.assertIn('Overlapping', collision.result['error'])

        def attempt(root, env):
            (root / 'test').write_text('ok')
            (root / 'lib').write_text('unowned\n')
        bad = self.job(['test'], attempt, patch_from=[source.id])
        self.assertEqual(bad.status, 'blocked', bad.result)
        self.assertFalse(bad.result['checks'])
        self.session.config['fanout_check'] = 'echo surprise > lib'
        bad = self.job(['test'], lambda root, env: (root / 'test').touch(), patch_from=[source.id])
        self.assertEqual(bad.status, 'blocked', bad.result)
        self.assertFalse(bad.result['patch'])
        self.assertEqual((self.root / 'lib').read_text(), 'before\n')

    def test_rejecting_or_replacing_source_invalidates_existing_dependents(self):
        source = self.propose()
        dependent = self.job(['test'], lambda root, env: (root / 'test').touch(), patch_from=[source.id])
        self.assertEqual(dependent.status, 'verified', dependent.result)
        with patch.dict(source.result, patch=source.result['patch'].replace('+after', '+other')):
            with self.assertRaisesRegex(ValueError, 'receipt'):
                self.apply(source, dependent)
        self.reject(source)
        with self.assertRaisesRegex(ValueError, 'rejected hunks'):
            self.apply(source, dependent)
        for spec in ({'resume_id': source.id}, {'resolve_ids': [source.id]}, {'patch_from': [source.id]}):
            job = self.job(['lib'], lambda *a: self.fail('rejected seed ran'), **spec)
            self.assertIn('rejected hunks', job.result['error'])
        self.assertEqual((self.root / 'lib').read_text(), 'before\n')

    def test_reviewer_is_read_only_sees_source_not_author_and_has_typed_findings(self):
        source = self.propose()
        row = dict(severity='high', path='lib', line=1, message='Breaks the original interface')

        def review(root, env):
            self.assertEqual(env['mode'], 'explore')
            self.assertEqual(env['permission_mode'], 'prompt_all')
            self.assertEqual(set(env['tools']), {'read_file', 'grep', 'glob'})
            self.assertNotIn('author claims', env['context'])
            self.assertIn('+after', env['context'])
            self.assertEqual((root / 'lib').read_text(), 'after\n')
            return json.dumps(dict(summary='Change needed', findings=[row]))

        reviewer = self.job([], review, review_id=source.id)
        self.assertEqual(reviewer.result['review_of'], {source.id: source.result['snapshot']})
        self.assertEqual(reviewer.result['findings'], [row])
        self.assertNotIn('patch', reviewer.result)
        row['line'] = True
        malformed = self.job([], review, review_id=source.id)
        self.assertIn('Invalid review finding', malformed.result['error'])

        def mutate(root, env):
            (root / 'lib').write_text('bypass\n')
            return json.dumps(dict(summary='Good', findings=[]))
        mutated = self.job([], mutate, review_id=source.id)
        self.assertIn('changed the proposal', mutated.result['error'])
        self.assertFalse(source.integrated)
        self.assertEqual((self.root / 'lib').read_text(), 'before\n')

    def test_stale_conflicting_proposals_need_verified_resolution_and_explicit_approval(self):
        a, b = self.propose('one\n'), self.propose('two\n')
        with self.assertRaisesRegex(ValueError, 'Overlapping'):
            self.apply(a, b)
        (self.root / 'lib').write_text('current\n')
        git(self.root, 'commit', '-qam', 'intervening')
        with self.assertRaisesRegex(ValueError, 'stale base'):
            self.apply(a)
        blocked = self.job(['test'], lambda *a: self.fail('stale dependency ran'), patch_from=[a.id])
        self.assertIn('stale base', blocked.result['error'])

        def reconcile(root, env):
            self.assertIn('+one', env['context'])
            self.assertIn('+two', env['context'])
            self.assertEqual((root / 'lib').read_text(), 'current\n')
            (root / 'lib').write_text('current one two\n')

        spec = {'resolve_ids': [a.id, b.id]}
        self.session.config['fanout_check'] = 'exit 9'
        failed = self.job(['lib'], reconcile, **spec)
        self.assertEqual(failed.status, 'failed', failed.result)
        with self.assertRaises(ValueError):
            self.apply(failed)
        self.session.config['fanout_check'] = 'grep -qx "current one two" lib'
        resolution = self.job(['lib'], reconcile, **spec)
        self.assertEqual(resolution.status, 'verified', resolution.result)
        self.assertEqual(set(resolution.result['resolves']), {a.id, b.id})
        self.assertEqual((self.root / 'lib').read_text(), 'current\n')
        with patch.object(self.files, '_approve_change', return_value='declined'):
            self.assertEqual(self.apply(resolution), 'declined')
        self.assertFalse(resolution.integrated)
        self.assertNotIn('superseded_by', a.result)
        self.session.config['fanout_check'] = 'exit 7'
        self.assertIn('refused', self.apply(resolution))
        self.assertEqual((self.root / 'lib').read_text(), 'current\n')
        self.session.config['fanout_check'] = 'grep -qx "current one two" lib'
        self.apply(resolution)
        self.assertEqual((self.root / 'lib').read_text(), 'current one two\n')
        self.assertEqual(a.result['superseded_by'], resolution.id)
        self.assertEqual(b.result['superseded_by'], resolution.id)
        with self.assertRaises(ValueError):
            self.apply(a)

    def test_dirty_target_and_permission_revocation_block_resolution(self):
        source = self.propose()
        (self.root / 'lib').write_text('private\n')
        dirty = self.job(['lib'], lambda *a: self.fail('dirty target used'), resolve_ids=[source.id])
        self.assertIn('local changes', dirty.result['error'])
        self.assertEqual((self.root / 'lib').read_text(), 'private\n')
        (self.root / 'lib').write_text('before\n')

        def revoke(root, env):
            (root / 'lib').write_text('resolution\n')
            self.session.permissions.set_permission_mode('prompt_all')

        revoked = self.job(['lib'], revoke, resolve_ids=[source.id])
        self.assertIn('accept_edits', revoked.result['error'])
        self.assertNotIn('checks', revoked.result)
        self.assertFalse(source.integrated)

    def test_review_vote_during_write_gate_invalidates_a_resolution(self):
        source = self.propose()

        def reconcile(root, env):
            (root / 'lib').write_text('resolved\n')

        proposal = self.job(['lib'], reconcile, resolve_ids=[source.id])
        with self.assertRaisesRegex(ValueError, 'review decisions changed'):
            self.apply(proposal, before_write=lambda label: self.reject(source))
        self.assertEqual((self.root / 'lib').read_text(), 'before\n')
        self.assertFalse(proposal.integrated)

    def test_cancelled_after_approval_does_not_write_outside_turn_scope(self):
        source = self.propose()
        with self.assertRaisesRegex(ValueError, 'cancelled'):
            self.apply(source, before_write=lambda _: self.cancel.set())
        self.assertEqual((self.root / 'lib').read_text(), 'before\n')
        self.assertFalse(source.integrated)


class RecoveredPatchTests(unittest.TestCase):
    def test_review_and_resume_keep_the_same_snapshot_after_recovery(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = patch.dict(os.environ, HOME=state.name, XDG_CONFIG_HOME=state.name,
                         XDG_DATA_HOME=state.name, XDG_STATE_HOME=state.name)
        env.start()
        self.addCleanup(env.stop)

        def worker(envelope, timeout):
            private = Path(envelope['cwd'])
            if envelope['task'] == 'Library':
                (private / 'lib').write_text('updated\n')
            else:
                self.assertEqual((private / 'lib').read_text(), 'updated\n')
                target = private / 'test'
                if envelope['mode'] == 'explore':
                    self.assertEqual(target.read_text(), 'first\n')
                    return dict(ok=True, summary=json.dumps(dict(summary='Checked', findings=[])))
                target.write_text((target.read_text() + 'second\n') if target.exists() else 'first\n')
            return dict(ok=True, summary='patch ready')

        parent = _Parent(self, mode='accept_edits', worker=worker, fanout_check='true')
        client, session = parent.client, parent.session
        files = FileToolsClient(session.permissions)
        files.set_cwd(session.cwd)
        for name in ('read_file', 'edit_file', 'write_file'):
            session.builtin_clients[name] = files
            session.chat_state.tools.append({'function': {'name': name}})
        repo = Path(session.cwd).resolve()
        git(repo, 'init', '-q')
        (repo / 'lib').write_text('old\n')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'base')

        def wait(key):
            reply = client.call_tool('fan_out', dict(action='wait', id=key, timeout=5))
            job = json.loads(reply['content'][0]['text'])
            self.assertTrue(job.get('ok'), job)
            return job

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertFalse(client.bind_conversation('team'))
            parent.fan_out(dict(mode='coding', task='Library', files=['lib']))
            parent.fan_out(dict(mode='coding', task='Tests', files=['test'], patch_from=['j1']))
            self.assertIn('j3:', client.agents_command('review j2'))
            review = wait('j3')
            self.assertEqual(review['review_of'], {'j2': wait('j2')['snapshot']})
            client.reset()
            self.assertFalse(client.bind_conversation('team'))
            self.assertEqual(wait('j3')['findings'], [])
            self.assertIn('j4:', client.agents_command('resume j2 Add more coverage'))
            resume = wait('j4')
            self.assertEqual(resume['resolves'], review['review_of'])
            self.assertEqual(resume['inputs'], {'j1': wait('j1')['snapshot']})
            self.assertIn('Error', client.agents_command('integrate j1,j2,j4'))
            self.assertFalse((repo / 'test').exists())
            self.assertIn('integrated', client.agents_command('integrate j1,j4'))
            client.reset()
            self.assertFalse(client.bind_conversation('team'))
            self.assertEqual(wait('j2')['superseded_by'], 'j4')
            self.assertIn('Error', client.agents_command('resume j2'))
        self.assertEqual((repo / 'test').read_text(), 'first\nsecond\n')
        self.assertEqual(len(parent.envelopes), 4)
