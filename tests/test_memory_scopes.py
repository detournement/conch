"""Memory privacy, cross-shell review and local semantic retrieval."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from conch.memory import MemoryStore, _memory_path, append_fact, command, facts_path, load_facts
from conch.secretguard import CredentialRejected
from conch.semantic import semantic_rank


class TestSemanticRanking(unittest.TestCase):
    def test_learns_private_vocabulary_from_shared_context_only(self):
        documents = ['Orion lunar orbital landing crew', 'Artemis lunar orbital landing',
                     'lifting gear landing hydraulic', 'maple orchard harvest']
        hits = semantic_rank('orion', documents)
        self.assertEqual([index for index, _ in hits], [0, 1])
        self.assertGreater(hits[0][1], hits[1][1])
        # No retained training data: removing the bridge must remove the hit.
        self.assertEqual(semantic_rank('orion', documents[1:]), [])

    def test_cold_start_and_irrelevant_query(self):
        docs = ['prefers concise replies', 'the weather is nice', 'please show me the logs']
        self.assertEqual([i for i, _ in semantic_rank('brief answers', docs)], [0])
        self.assertEqual(semantic_rank('what is the name of my dentist?', docs), [])
        self.assertEqual(semantic_rank('what is it?', docs), [])
        self.assertEqual(semantic_rank('weather', docs, 0), [])


class ScopedMemoryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, XDG_STATE_HOME=str(self.root / 'state'),
                         XDG_CONFIG_HOME=str(self.root / 'config'))
        env.start()
        self.addCleanup(env.stop)
        self.store = MemoryStore()
        self.store.bind('one', self.root / 'A')

    def run_command(self, arg, status=0):
        out = StringIO()
        with redirect_stdout(out):
            code = command(arg, memory=self.store)
        self.assertEqual(code, status, out.getvalue())
        return out.getvalue().strip()

    def approval(self, arg):
        output = self.run_command(arg)
        match = re.search(r'/memory ((?:apply|undo) \d+ [0-9a-f]{10})', output)
        self.assertIsNotNone(match, output)
        return match[1]

    def test_switch_filters_before_retrieval_and_model_writes(self):
        self.store.add('port personal')
        self.store.add('port project', scope='project')
        self.store.add('port model', source='auto')
        self.store.add('port incident', scope='operational')
        self.store.add('port mission', source='mission:one')
        self.assertEqual({r['scope'] for r in self.store.rank_entries('port')},
                         {'project', 'personal', 'session'})
        self.assertIn('port incident', self.run_command('search port'))
        self.assertEqual([r['content'] for r in self.store.rank_entries('port', scope='operational')],
                         ['port incident'])
        self.assertEqual([r['source'] for r in self.store.rank_entries('port', source_prefix='mission:')],
                         ['mission:one'])
        old = self.store.snapshot()
        self.store.bind('two', self.root / 'A')
        old.add('port session', source='summary')
        self.assertEqual([r['scope'] for r in self.store.get_all()], ['personal', 'project'])
        self.assertNotIn('session', self.run_command('export'))
        self.assertFalse(self.store.forget(3))
        self.run_command('correct 3 steal', 1)
        self.store.bind('one', self.root / 'B')
        self.assertEqual([r['scope'] for r in self.store.get_all()], ['personal'])
        self.assertNotIn('incident', self.run_command('list'))
        self.assertNotIn('model', self.run_command('search port'))
        self.assertFalse(self.store.forget(2))
        self.assertIn('port session', old.build_context('port'))

    def test_invisible_notes_cannot_train_semantic_matches(self):
        self.store.add('Orion lunar orbital landing crew', scope='project')
        self.store.add('Artemis lunar orbital landing')
        self.assertIn('Artemis', self.store.build_context('Orion'))
        self.store.bind('two', self.root / 'B')
        self.assertEqual(self.store.build_context('Orion'), '')

    def test_delete_revokes_late_summaries_and_purges_all_versions(self):
        self.store.add('keep global')
        self.store.add('old private note', source='auto')
        self.run_command(self.approval('correct 2 newer private note'))
        self.run_command('correct 2 pending private note')
        self.run_command('add session draft private note')
        old = self.store.snapshot()
        self.store.bind('two', self.root / 'A')
        self.store.add('second session', source='auto')
        self.assertEqual(self.store.forget_session('one'), 2)
        self.assertEqual(self.store.forget_session('one'), 0)
        with self.assertRaises(ValueError):
            old.add('delayed private note', source='summary')
        self.assertNotIn('private note', _memory_path().read_text())
        self.assertEqual([row['content'] for row in self.store.get_all()], ['keep global', 'second session'])

    def test_clear_rejects_old_snapshot_but_accepts_new_writes(self):
        self.store.add('cleared text', source='auto')
        old = self.store.snapshot()
        self.store.forget_session('one', revoke=False)
        with self.assertRaises(ValueError):
            old.add('cleared text resurrected', source='summary')
        self.store.add('new text', source='auto')
        self.store.snapshot().add('fresh summary', source='summary')
        self.assertNotIn('cleared text', _memory_path().read_text())
        self.assertEqual([r['content'] for r in self.store.get_all()], ['new text', 'fresh summary'])

    def test_conflicts_withheld_then_expire_and_undo(self):
        self.store.add('The staging port is 4444')
        self.store.add('staging port: 5555', scope='project')
        self.assertEqual(self.store.build_context('port'), '')
        self.assertIn('conflicts with #1', self.run_command('list project'))
        with patch('time.time', return_value=100):
            self.run_command(self.approval('expire 2 5m'))
            self.assertEqual(self.store.rank_entries('port'), [])
        with patch('time.time', return_value=400):
            self.assertIn('4444', self.store.build_context('port'))
            self.assertNotIn('5555', self.run_command('search port'))
            self.assertIn('expired', self.run_command('list'))
            self.run_command(self.approval('undo 2'))
            self.assertEqual(self.store.rank_entries('port'), [])
        self.run_command('delete 2')
        self.assertIn('4444', self.store.build_context('port'))

    def test_review_restart_revocation_and_reversal(self):
        apply = self.approval('add project homepage: example.org')
        self.assertNotIn('example.org', self.store.build_context('homepage'))
        self.assertEqual(json.loads(self.run_command('export')), [])
        self.store = MemoryStore()
        self.store.bind('other', self.root / 'A')
        self.assertIn(apply, self.run_command('review 1'))
        self.run_command(apply)
        self.run_command(apply, 1)
        self.assertIn('example.org', self.store.build_context('homepage'))
        undo = self.approval('undo 1')
        self.assertIn('example.org', self.store.build_context('homepage'))
        self.run_command('dismiss 1')
        self.run_command(undo, 1)
        self.run_command(self.approval('undo 1'))
        self.assertNotIn('example.org', _memory_path().read_text())

    def test_conflicting_revision_invalidates_code_not_unrelated_edits(self):
        self.store.add('editor: vim')
        stale = self.approval('correct 1 editor: nano')
        changed = self.approval('correct 1 editor: emacs')
        self.run_command(stale, 1)
        other = MemoryStore()
        other.add('independent update')
        self.run_command(changed)
        exported = self.run_command('export personal')
        self.assertIn('emacs', exported)
        self.assertNotIn('vim', exported)
        self.assertNotIn('nano', exported)
        self.assertNotIn('undo', exported)
        self.assertIn('independent update', exported)
        self.run_command(self.approval('undo 1'))
        self.assertIn('vim', self.store.build_context('editor'))
        self.assertIn('independent update', self.run_command('list'))
        stale = self.approval('correct 1 editor: helix')
        data = json.loads(_memory_path().read_text())
        data['entries'][0]['content'] = 'editor: kate'
        _memory_path().write_text(json.dumps(data))
        self.run_command(stale, 1)
        self.assertIn('kate', self.store.build_context('editor'))

    def test_legacy_scope_migration_and_guarded_export(self):
        path = _memory_path()
        path.parent.mkdir(parents=True)
        rows = [dict(id=i, created_at='2026-01-01', source=source, content=content)
                for i, (source, content) in enumerate([
                    ('user', 'alpha global'), ('auto', 'alpha generated'),
                    ('summary', 'alpha summary'), ('mission:one', 'alpha incident'),
                    ('user', 'alpha password: synth3tic-canary-value')], 1)]
        path.write_text(json.dumps(rows))
        with self.assertLogs('conch.memory', level='WARNING') as logs:
            context = self.store.build_context('alpha')
            self.assertIn('global', context)
            for word in ('generated', 'summary', 'incident', 'synth3tic-canary-value'):
                self.assertNotIn(word, context)
            self.assertIn('generated', self.run_command('list legacy'))
            self.assertIn('unsafe text withheld', self.run_command('list'))
            self.assertNotIn('synth3tic-canary-value', self.run_command('export'))
        self.assertNotIn('synth3tic-canary-value', str(logs.output))
        self.assertTrue(self.store.forget(5))
        self.assertEqual(self.store.add('another note')['id'], 6)
        self.assertNotIn('synth3tic-canary-value', path.read_text())
        self.assertEqual(self.store.rank_entries('incident', source_prefix='mission:')[0]['id'], 4)

    def test_corrections_cannot_bypass_mission_personal_data_filter(self):
        self.store.add('generic deploy lesson', source='mission:one')
        self.run_command('correct 1 deploy by contacting private@example.org', 1)
        self.assertNotIn('private@example.org', _memory_path().read_text())
        self.assertEqual(self.store.rank_entries('deploy', source_prefix='mission:')[0]['content'],
                         'generic deploy lesson')

    def test_credentials_rejected_everywhere_including_review(self):
        secret = 'password: synth3tic-canary-value'
        self.store.add('existing')
        for arg in ('add personal ', 'correct 1 '):
            self.assertNotIn('synth3tic-canary-value', self.run_command(arg + secret, 1))
        with self.assertRaises(CredentialRejected):
            self.store.add('safe', source=secret)
        self.assertNotIn('synth3tic-canary-value', _memory_path().read_text())
        self.assertFalse(append_fact(secret))
        facts_path().parent.mkdir(parents=True, exist_ok=True)
        facts_path().write_text(secret)
        with self.assertLogs('conch.memory', level='WARNING'):
            self.assertEqual(load_facts(), '')

    def test_scope_absence_and_unsafe_or_corrupt_state_fail_closed(self):
        self.store.bind()
        self.run_command('add project never global', 1)
        self.run_command('add session never global', 1)
        self.store.add('model never global', source='auto')
        self.assertEqual(self.store.rank_entries('global'), [])
        self.assertEqual(self.store.get_all(), [])
        path = _memory_path()
        path.write_text('not json')
        self.run_command('add personal overwrite', 1)
        self.assertEqual(path.read_text(), 'not json')
        path.unlink()
        outside = self.root / 'external'
        outside.write_text('[]')
        path.symlink_to(outside)
        self.run_command('add personal overwrite', 1)
        self.assertEqual(outside.read_text(), '[]')
