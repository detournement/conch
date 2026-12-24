"""Real Git round trips for isolated coding and unstaged batch integration."""

import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

from conch.coding import CodingWorkspace, base_commit, integrate, normalize_files, overlaps


def git(root, *args):
    return subprocess.check_output([
        'git', '-c', 'user.name=test', '-c', 'user.email=test@example.org',
        '-c', 'commit.gpgsign=false', '-c', 'core.hooksPath=/dev/null', *args,
    ], cwd=root)


class CodingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        git(self.root, 'init', '-q')
        (self.root / 'dir').mkdir()
        (self.root / 'dir/a').write_text('base\n')
        (self.root / 'b').write_text('other\n')
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-qm', 'base')
        self.base = base_commit(str(self.root))
        self.cancel = threading.Event()

    def worker(self, *paths):
        return CodingWorkspace(str(self.root / 'dir'), list(paths), self.base)

    def patch(self, path):
        with self.worker(path) as worker:
            Path(worker.cwd, path).write_text('changed\n')
            receipt = worker.finish([], self.cancel, 1)
            self.assertEqual(receipt['status'], 'finished', receipt['error'])
            return receipt['patch']

    def test_verified_commit_and_untracked_file(self):
        (self.root / 'b').write_text('local\n')
        git(self.root, 'add', 'b')
        with self.worker('dir/') as worker:
            root = Path(worker.cwd)
            self.assertEqual((root / 'b').read_text(), 'other\n')
            (root / 'dir/a').unlink()
            git(root, 'commit', '-qam', 'delete')
            (root / 'dir/new file').write_text('new\n')
            receipt = worker.finish(["cat 'dir/new file'"], self.cancel, 2)
            self.assertEqual(receipt['status'], 'verified', receipt['error'])
            self.assertEqual(receipt['checks'][0]['output'], 'new\n')
            self.assertEqual(receipt['files'], ['dir/a', 'dir/new file'])
        self.assertFalse(root.exists())
        self.assertTrue((self.root / 'dir/a').exists())
        self.assertEqual(integrate(self.root, [receipt['patch']]), receipt['files'])
        self.assertFalse((self.root / 'dir/a').exists())
        self.assertEqual((self.root / 'dir/new file').read_text(), 'new\n')
        self.assertEqual(git(self.root, 'diff', '--cached', '--name-only'), b'b\n')
        self.assertEqual((self.root / 'b').read_text(), 'local\n')

    def test_batch_all_or_nothing(self):
        a, b = self.patch('dir/a'), self.patch('b')
        with self.assertRaises(ValueError):
            integrate(self.root, [a, a])
        (self.root / 'b').write_text('local\n')
        with self.assertRaises(ValueError):
            integrate(self.root, [a, b])
        self.assertEqual((self.root / 'dir/a').read_text(), 'base\n')
        self.assertEqual((self.root / 'b').read_text(), 'local\n')
        (self.root / 'b').write_text('other\n')
        self.assertEqual(integrate(self.root, [a, b]), ['dir/a', 'b'])
        self.assertEqual(git(self.root, 'diff', '--cached'), b'')
        self.assertEqual((self.root / 'b').read_text(), 'changed\n')

    def test_combined_verification_and_nested_integration(self):
        patches = [self.patch('dir/a'), self.patch('new')]
        with self.worker('dir', 'new') as worker:
            integrate(worker.cwd, patches)
            result = worker.finish(['cmp dir/a new'], self.cancel, 2)
            self.assertEqual(result['status'], 'verified', result['error'])
        self.assertEqual(integrate(self.root / 'dir', patches), ['dir/a', 'new'])
        self.assertEqual((self.root / 'new').read_text(), 'changed\n')

    def test_hidden_local_edits_are_not_overwritten(self):
        patch = self.patch('b')
        git(self.root, 'update-index', '--assume-unchanged', 'b')
        (self.root / 'b').write_text('other\nlocal\n')
        with self.assertRaisesRegex(ValueError, 'local changes'):
            integrate(self.root, [patch])

    def test_new_file_never_overwrites_untracked(self):
        patch = self.patch('new')
        (self.root / 'new').write_text('mine')
        with self.assertRaises(ValueError):
            integrate(self.root, [patch])
        self.assertEqual((self.root / 'new').read_text(), 'mine')

    def test_reject_escape_protected_and_overlapping_paths(self):
        (self.root / 'link').symlink_to(self.root / 'dir')
        for path in ('../a', '/a', 'a/../b', '.git/config', '.conchrc', 'dir/.env',
                     'bad\nname', 'link/a', '.', 'a//b'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                normalize_files(self.root, [path])
        self.assertTrue(overlaps(['DIR'], ['dir/a']))
        self.assertFalse(overlaps(['dir'], ['dir2/a']))
        with self.assertRaises(ValueError):
            self.worker('dir/', 'DIR/a')
        with self.assertRaises(ValueError):
            CodingWorkspace(self.root, ['b'], 'HEAD')

    def test_out_of_scope_and_symlink_blocked(self):
        with self.worker('dir') as worker:
            Path(worker.cwd, 'other').touch()
            receipt = worker.finish(['touch ran'], self.cancel, 2)
            self.assertEqual(receipt['status'], 'blocked')
            self.assertFalse(Path(worker.cwd, 'ran').exists())
            Path(worker.cwd, 'other').unlink()
            Path(worker.cwd, 'dir/link').symlink_to(self.root)
            self.assertEqual(worker.finish([], self.cancel, 1)['status'], 'blocked')

    def test_failed_mutating_timed_out_and_cancelled_checks(self):
        with self.worker('b') as worker:
            Path(worker.cwd, 'b').write_text('new\n')
            failed = worker.finish(['echo error >&2; exit 7'], self.cancel, 2)
            self.assertEqual(failed['status'], 'failed')
            self.assertEqual(failed['checks'][0]['exit_code'], 7)
            self.assertIn('error', failed['checks'][0]['output'])
            mutated = worker.finish(['echo surprise > b'], self.cancel, 2)
            self.assertEqual(mutated['status'], 'blocked')
            self.assertFalse(mutated['patch'])
            timeout = worker.finish(['sleep 10'], self.cancel, 0.05)
            self.assertIn('timed out', timeout['error'])
            self.cancel.set()
            self.assertEqual(worker.finish(['touch ran'], self.cancel, 2)['status'], 'blocked')
            self.assertFalse(os.path.exists(os.path.join(worker.cwd, 'ran')))

    def test_oversized_and_binary_rejected(self):
        with self.worker('b') as worker:
            for data in (b'\0binary', b'x' * (1024 * 1024)):
                Path(worker.cwd, 'b').write_bytes(data)
                self.assertEqual(worker.finish([], self.cancel, 2)['status'], 'blocked')
