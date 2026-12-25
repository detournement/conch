import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from conch.kernel import workspace as ws
from conch.kernel.model import KernelError


class MissionWorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'project'
        self.root.mkdir()
        self.path = self.root / 'answer.txt'
        self.path.write_text('first line\nsecond line\n')
        self.autonomy = {'workspace': str(self.root), 'checks': []}
        self.spec = {'autonomy': self.autonomy, 'dry_run': False}
        self.mission = {'spec': self.spec}

    def tools(self):
        return {tool['function']['name']: client for tool, client in ws.workspace_tools(self.mission, {})}

    def verify(self, *checks, timeout=3):
        self.autonomy['checks'] = list(checks)
        return ws.verify_workspace(self.mission, {}, timeout)

    def test_optional_and_invalid_specs(self):
        self.assertEqual(ws.normalize_workspace({'plan': 'other'}), {'workspace': None, 'checks': []})
        self.assertEqual(ws.workspace_tools({'spec': {}}, {}), [])
        self.assertEqual(self.verify(), [])
        link = self.base / 'alias'
        link.symlink_to(self.root)
        for path in ('/', str(Path.home()), str(self.path), str(link), 'relative',
                     str(self.root / '..'), str(self.base / 'missing')):
            with self.subTest(path=path), self.assertRaises(KernelError):
                ws.normalize_workspace({'workspace': path})
        with self.assertRaises(KernelError):
            ws.normalize_workspace({'checks': [{'argv': ['true']}]})
        for check in ({'argv': 'ls'}, {'argv': []}, {'argv': ['-v']}, {'argv': ['echo', 1]},
                      {'path': 'answer.txt', 'contains': ''}, {'path': 'x', 'argv': ['echo']},
                      {'path': 'x', 'extra': True}, {'path': '/etc/passwd'}, {'path': '.git/config'}):
            with self.subTest(check=check), self.assertRaises(KernelError):
                ws.normalize_workspace({**self.autonomy, 'checks': [check]})

    def test_unsafe_paths_and_contents(self):
        outside = self.base / 'outside'
        outside.write_text('do not disclose')
        (self.root / 'link').symlink_to(outside)
        (self.root / 'dir').symlink_to(self.base)
        os.link(outside, self.root / 'hard')
        os.mkfifo(self.root / 'pipe')
        (self.root / 'notes').write_text('password: not-for-model')
        (self.root / 'binary').write_bytes(b'\0data')
        client = self.tools()['read_file']
        for name in ('../outside', str(outside), 'a/../answer.txt', './answer.txt', 'a//b',
                     '.git/config', '.env', 'id_rsa', 'token.pem', 'credentials.json', '.conch/state',
                     'link', 'dir/outside', 'hard', 'pipe', 'notes', 'binary', 'a\\b', 'bad\x00'):
            with self.subTest(name=name):
                result = client.call_tool('read_file', {'path': name})
                self.assertTrue(result['isError'])
                self.assertNotIn('not-for-model', str(result))
                self.assertTrue(client.call_tool('write_file', {'path': name, 'content': 'bad'})['isError'])
                self.assertFalse(self.verify({'path': name})[0]['passed'])
        self.assertEqual(outside.read_text(), 'do not disclose')
        result = client.call_tool('write_file', {'path': 'safe', 'content': 'secret: bad-password'})
        self.assertTrue(result['isError'])
        self.assertFalse((self.root / 'safe').exists())

    def test_read_before_edit_and_stale_read(self):
        tools = self.tools()
        read = tools['read_file'].call_tool
        edit = tools['edit_file'].call_tool
        write = tools['write_file'].call_tool
        path = {'path': 'answer.txt'}
        args = {**path, 'old_string': 'first', 'new_string': 'last'}
        self.assertTrue(edit('edit_file', args)['isError'])
        self.assertTrue(write('write_file', {**path, 'content': 'replacement'})['isError'])
        self.assertEqual(read('read_file', path)['content'][0]['text'], self.path.read_text())
        self.assertTrue(edit('edit_file', {**args, 'old_string': 'line'})['isError'])
        self.assertNotIn('isError', edit('edit_file', args))
        self.assertEqual(self.path.read_text(), 'last line\nsecond line\n')
        read('read_file', path)
        self.path.write_text('operator edit')
        self.assertTrue(write('write_file', {**path, 'content': 'lost'})['isError'])
        self.assertEqual(self.path.read_text(), 'operator edit')
        self.assertNotIn('isError', write('write_file', {'path': 'created', 'content': 'done'}))
        results = self.verify({'path': 'created', 'contains': 'done'}, {'path': 'missing'},
                              {'path': 'answer.txt', 'contains': 'absent'})
        self.assertEqual([r['passed'] for r in results], [True, False, False])

    def test_root_swapped_after_attaching_tools(self):
        client = self.tools()['write_file']
        self.root.rename(self.base / 'old')
        self.root.mkdir()
        result = client.call_tool('write_file', {'path': 'new', 'content': 'bad'})
        self.assertTrue(result['isError'])
        self.assertFalse((self.root / 'new').exists())

    def test_substitution_between_stat_and_open(self):
        client = self.tools()['read_file']
        outside = self.base / 'private'
        outside.write_text('outside data')
        original = os.open

        def swap(path, flags, *args, **kwargs):
            if path == self.path.name:
                self.path.unlink()
                self.path.symlink_to(outside)
            return original(path, flags, *args, **kwargs)

        with patch.object(os, 'open', swap):
            result = client.call_tool('read_file', {'path': 'answer.txt'})
        self.assertTrue(result['isError'])
        self.assertNotIn('outside data', str(result))

    def test_parent_replaced_during_staged_write(self):
        client = self.tools()['write_file']
        sub = self.root / 'sub'
        sub.mkdir()
        original = os.open

        def swap(path, flags, *args, **kwargs):
            fd = original(path, flags, *args, **kwargs)
            if flags & os.O_CREAT:
                sub.rename(self.root / 'moved')
                sub.symlink_to(self.base)
            return fd

        with patch.object(os, 'open', swap):
            result = client.call_tool('write_file', {'path': 'sub/result', 'content': 'bad'})
        self.assertTrue(result['isError'])
        self.assertFalse((self.base / 'result').exists())
        self.assertEqual(list((self.root / 'moved').iterdir()), [])

    def test_dry_run_even_when_omitted(self):
        del self.spec['dry_run']
        tools = self.tools()
        self.assertEqual(set(tools), {'read_file'})
        self.assertTrue(tools['read_file'].call_tool('write_file', {'path': 'new', 'content': 'bad'})['isError'])
        self.assertFalse((self.root / 'new').exists())
        with patch.object(tempfile, 'TemporaryDirectory', side_effect=AssertionError), \
                patch('subprocess.Popen', side_effect=AssertionError):
            results = self.verify({'argv': ['echo', 'ok']}, {'path': 'answer.txt'})
        self.assertEqual([r['passed'] for r in results], [False, True])

    def test_docker_snapshot_is_filtered_and_evidence_is_bounded(self):
        (self.root / '.env').write_text('private')
        (self.root / 'linked').symlink_to(self.base)
        (self.root / 'src').mkdir()
        (self.root / 'src/main.py').write_text('print(42)')
        argv = ['python', 'src/main.py']

        def docker(snapshot, image, command, timeout, checkpoint):
            self.assertNotEqual(snapshot, self.root)
            self.assertEqual(command, argv)
            self.assertLessEqual(timeout, 3)
            self.assertEqual({p.name for p in snapshot.iterdir()}, {'answer.txt', 'src'})
            self.assertEqual((snapshot / 'src/main.py').read_text(), 'print(42)')
            return 1, 'private output' * 10000

        with patch('conch.verification._docker', docker):
            result = self.verify({'argv': argv})[0]
        self.assertFalse(result['passed'])
        self.assertNotIn('private', str(result))
        self.assertLess(len(result['detail']), 128)

    def test_denied_file_not_delivered_or_staged(self):
        from conch.policy import PolicyDecision

        client = self.tools()['read_file']
        with patch('conch.policy.evaluate_required_policy', return_value=PolicyDecision.deny('private')), \
                patch('conch.verification._docker', side_effect=AssertionError):
            self.assertTrue(client.call_tool('read_file', {'path': 'answer.txt'})['isError'])
            results = self.verify({'path': 'answer.txt'}, {'argv': ['true']})
        self.assertEqual([r['passed'] for r in results], [False, False])

    def test_snapshot_reused_across_operator_commands(self):
        def docker(snapshot, image, command, timeout, checkpoint):
            self.assertTrue((snapshot / 'answer.txt').exists())
            return 0, 'output not evidence'

        with patch('conch.verification._docker', side_effect=docker) as run:
            results = self.verify({'argv': ['true']}, {'argv': ['echo', 'done']})
        self.assertEqual([r['passed'] for r in results], [True, True])
        first, second = run.call_args_list
        self.assertEqual(first.args[0], second.args[0])
        self.assertFalse(first.args[0].exists())
        self.assertNotIn('output not evidence', str(results))

    def test_no_docker_no_fallback(self):
        with patch('subprocess.Popen', side_effect=FileNotFoundError) as launch:
            result = self.verify({'argv': ['touch', 'bad']})[0]
        self.assertFalse(result['passed'])
        launch.assert_called_once()
        argv = launch.call_args.args[0]
        self.assertEqual(argv[:2], ['docker', 'run'])
        self.assertIn('--network=none', argv)
        self.assertIn('--read-only', argv)
        self.assertIn('--pull=never', argv)
        self.assertIn('dst=/workspace,readonly', argv[argv.index('--mount') + 1])
        self.assertNotIn(str(self.root), str(argv))
        self.assertLessEqual(set(launch.call_args.kwargs['env']), {'PATH', 'HOME', 'DOCKER_HOST'})

    def test_one_deadline_for_all_checks(self):
        now = [0.0]

        def docker(*args):
            now[0] += 1
            return 0, ''

        with patch('conch.verification._docker', side_effect=docker) as run, \
                patch.object(ws.time, 'monotonic', side_effect=lambda: now[0]):
            results = self.verify(*[{'argv': ['true']}] * 3, timeout=1.5)
        self.assertEqual([r['passed'] for r in results], [True, False, False])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[3], 0.5)
