"""Offline report consent, privacy and deletion, including after a restart."""
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conch import __version__
from conch.feedback_report import export, preview, remove


class FeedbackReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.directory = self.root / 'private'
        self.directory.mkdir(mode=0o700)
        self.record = {'id': 'a0123456789b', 'target': 'job:confidential',
                       'rating': 'blocked', 'text': 'do not export this correction'}
        self.path = self.directory / 'reports' / 'a0123456789b.json'

    def preview(self, example=''):
        output = preview(self.record, example, self.directory)
        command = output.splitlines()[-1]
        self.assertEqual(command.split()[:3], ['/feedback', 'export', self.record['id']])
        return command.split()[-1]

    def test_offline_plugin_preview_is_exact_owner_only_export(self):
        seed = 'sk-' + 'synthetic' * 4
        plugin = {'name': 'inventory', 'version': '1.2.3', 'digest': 'a' * 64}
        self.record.update(target='plugin:inventory', text='private correction ' + seed,
                           plugin=dict(plugin, source='/private/source', description='internal'),
                           environment={'HOME': '/private'}, prompt='raw prompt', output='raw output')
        example = (f'Check inventory before drafting. {seed} /Users/pat/orders '
                   'pat@example.org XDG_DATA_HOME="personal folder" token="private phrase" '
                   'https://person:pass@private.example.org')
        with patch('socket.socket.connect') as connect, patch('socket.getaddrinfo') as resolve:
            output = preview(self.record, example, self.directory)
            self.assertEqual(list(self.directory.iterdir()), [])
            self.assertIn(str(self.path), output)
            for value in (seed, 'private correction', '/private/source', 'internal', 'raw prompt',
                          'raw output', '/Users/pat', 'pat@example.org', 'personal folder',
                          'private phrase', 'private.example.org'):
                self.assertNotIn(value, output)
                self.assertNotIn(value, json.dumps(self.record['report']))
            self.record = json.loads(json.dumps(self.record))
            token = output.split()[-1]
            self.assertIn(str(self.path), export(self.record, token, self.directory))
            self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
            payload = self.path.read_text()
            self.assertIn(payload, output)
            data = json.loads(payload)
            self.assertIn('Check inventory before drafting.', data.pop('reproduction'))
            self.assertEqual(data, {'plugin': plugin, 'conch_version': __version__,
                                    'stage': 'plugin', 'rating': 'blocked'})
            self.record = json.loads(json.dumps(self.record))
            with self.assertRaises(ValueError):
                export(self.record, token, self.directory)
            remove(self.record, self.directory)
            self.assertFalse(self.path.exists())
            connect.assert_not_called()
            resolve.assert_not_called()

    def test_plain_feedback_omits_private_text_and_target_id(self):
        export(self.record, self.preview(), self.directory)
        self.assertEqual(json.loads(self.path.read_text()), {
            'conch_version': __version__, 'rating': 'blocked', 'stage': 'job'})
        self.path.unlink()
        remove(self.record, self.directory)
        self.assertNotIn('report', self.record)

    def test_workspace_without_conversation_uses_only_the_stage(self):
        self.record.update(target='workspace', workspace='/private/customer-name')
        export(self.record, self.preview('Start Conch offline'), self.directory)
        self.assertEqual(json.loads(self.path.read_text()), {
            'conch_version': __version__, 'rating': 'blocked', 'stage': 'workspace',
            'reproduction': 'Start Conch offline'})

    def test_edit_invalidates_old_confirmation_even_for_identical_preview(self):
        old = self.preview('first draft')
        edited = self.preview('final draft')
        token = self.preview('final draft')
        for invalid in ('', 'bad', old, edited):
            with self.assertRaises(ValueError):
                export(self.record, invalid, self.directory)
        self.assertFalse(self.path.parent.exists())
        export(self.record, token, self.directory)
        self.assertEqual(json.loads(self.path.read_text())['reproduction'], 'final draft')
        with self.assertRaises(ValueError):
            self.preview('another draft')
        remove(self.record, self.directory)
        self.assertFalse(self.path.exists())

    def test_pin_binds_context_example_destination_and_directory_identity(self):
        token = self.preview('run the inventory step')
        other = self.root / 'other'
        other.mkdir(mode=0o700)
        for record, directory in (
            (dict(self.record, target='job:other'), self.directory),
            (dict(self.record, rating='wrong'), self.directory),
            (dict(self.record, id='123456789abc'), self.directory),
            (dict(self.record, report=dict(self.record['report'], reproduction='changed')), self.directory),
            (self.record, other),
        ):
            with self.assertRaises(ValueError):
                export(record, token, directory)
        self.directory.rename(self.root / 'moved')
        self.directory.mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            export(self.record, token, self.directory)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.assertEqual(list(other.iterdir()), [])

    def test_no_follow_or_overwrite_and_pending_forget_owns_nothing(self):
        self.path.parent.mkdir(mode=0o700)
        token = self.preview()
        victim = self.root / 'other'
        victim.write_text('unrelated data')
        self.path.symlink_to(victim)
        with self.assertRaises(ValueError):
            export(self.record, token, self.directory)
        self.assertTrue(self.path.is_symlink())
        self.path.unlink()
        self.path.write_text('existing report')
        with self.assertRaises(ValueError):
            export(self.record, token, self.directory)
        remove(self.record, self.directory)
        self.assertEqual(self.path.read_text(), 'existing report')
        self.assertEqual(victim.read_text(), 'unrelated data')
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_failed_write_leaves_no_partial_report(self):
        self.path.parent.mkdir(mode=0o700)
        token = self.preview('ready for review')
        with patch('os.fsync', side_effect=OSError('disk full')), self.assertRaises(OSError):
            export(self.record, token, self.directory)
        self.assertEqual(list(self.path.parent.iterdir()), [])
        export(self.record, token, self.directory)
        self.assertIn('ready for review', self.path.read_text())

    def test_modified_and_replaced_exports_survive_forget(self):
        export(self.record, self.preview(), self.directory)
        original = self.path.read_bytes()
        self.path.write_bytes(b'!' * len(original))
        with self.assertRaises(ValueError):
            remove(self.record, self.directory)
        self.assertEqual(self.path.read_bytes(), b'!' * len(original))
        replacement = self.root / 'replacement'
        replacement.write_bytes(original)
        os.replace(replacement, self.path)
        with self.assertRaises(ValueError):
            remove(self.record, self.directory)
        self.assertEqual(self.path.read_bytes(), original)

    def test_unsafe_directories_and_id_fail_closed(self):
        token = self.preview()
        self.path.parent.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            export(self.record, token, self.directory)
        self.assertFalse((self.root / self.path.name).exists())
        self.path.parent.unlink()
        self.path.parent.mkdir()
        self.path.parent.chmod(0o755)
        with self.assertRaises(PermissionError):
            self.preview()
        with self.assertRaises(ValueError):
            preview(dict(self.record, id='../unrelated'), '', self.directory)

    def test_no_control_sequences_or_unsafe_plugin_fields_in_preview(self):
        self.record.update(target='plugin:example', plugin={
            'name': 'example', 'version': '/home/customer', 'digest': 'not a digest'})
        output = preview(self.record, '\x1b[2JRetry \u202e\n-----BEGIN PRIVATE KEY-----\nfixture', self.directory)
        for value in ('/home/customer', 'not a digest', 'fixture', '\x1b', '\u202e'):
            self.assertNotIn(value, output)
