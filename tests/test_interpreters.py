"""Persistent local_shell cells: authority boundaries and real worker behavior."""

import contextlib
import fcntl
import io
import os
from pathlib import Path
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest

from conch.remote import RemoteShellClient
from conch.session import AgentSession
from conch.tooling import (
    ExploreShellClient, LocalShellClient, LocalShellPolicy, PermissionState,
    _DelegatedShell,
)


class InterpreterTests(unittest.TestCase):
    def setUp(self):
        stdout = contextlib.redirect_stdout(io.StringIO())
        self.display = stdout.__enter__()
        self.addCleanup(stdout.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.shell = self.client(self.root)

    def client(self, cwd):
        shell = LocalShellClient(permissions=PermissionState(agent_mode=True))
        shell.set_policy(LocalShellPolicy(
            interactive=True, input_fn=lambda _: 'yes', tty_check=lambda: True,
            allow_auto_execute=True,
        ))
        shell.set_cwd(cwd)
        self.addCleanup(shell.stop_interpreters)
        return shell

    @staticmethod
    def cell(code, language='python', client=None, **extra):
        return client.call_tool('local_shell', {'interpreter': language, 'command': code, **extra})

    def run_cell(self, code, language='python', client=None, **extra):
        return self.cell(code, language, client or self.shell, **extra)['content'][0]['text']

    def test_every_cell_needs_explicit_consent_including_reset(self):
        self.shell.allow_prefixes(['pwd'])
        self.run_cell('pwd = 42')
        checkpoints = []
        self.shell.set_before_run(checkpoints.append)
        answers = iter(['', 'a', 'A', 'r', 't', 'n', 'yes'])
        self.shell.policy.input_fn = lambda _: next(answers)
        for _ in range(6):
            self.assertIn('declined', self.run_cell('pwd', reset=True))
        self.assertEqual(checkpoints, [])
        self.assertEqual(self.run_cell('pwd'), '42')
        self.assertEqual(len(checkpoints), 1)

    def test_eof_and_control_characters_do_not_approve(self):
        def closed(_):
            raise EOFError

        self.shell.policy.input_fn = closed
        result = self.run_cell("print(42) # \x1b[2J")
        self.assertIn('did not approve', result)
        self.assertNotIn('\x1b[2J', self.display.getvalue())
        self.assertIn(r'\x1b[2J', self.display.getvalue())

    def test_no_automatic_fallback_to_shell(self):
        self.shell.policy.input_fn = lambda _: self.fail('unexpected prompt')
        checkpoints = []
        self.shell.set_before_run(checkpoints.append)
        for extra in ({'background': True}, {'timeout': 0}, {'timeout': True},
                      {'timeout': 301}, {'reset': 'false'}, {'language': 'shell'}):
            self.assertTrue(self.run_cell('pwd', **extra).startswith(('Error:', 'Refused:')))
        self.assertIn('Error:', self.shell.call_tool('local_shell', {'command': 'pwd', 'reset': True})
                      ['content'][0]['text'])
        for client in (ExploreShellClient(self.shell), _DelegatedShell(self.shell),
                       RemoteShellClient(None, None, 'test', 'test')):
            self.assertIn('Refused:', self.run_cell('pwd', client=client))
        self.shell.policy.interactive = False
        self.assertIn('Refused:', self.run_cell('pwd'))
        self.shell.policy.interactive = True
        self.shell.policy.tty_check = lambda: False
        self.assertIn('Refused:', self.run_cell('pwd'))
        self.shell.policy.tty_check = lambda: True
        self.shell.worker_process_group = True
        self.assertIn('Refused:', self.run_cell('pwd'))
        self.shell.worker_process_group = False
        self.shell.set_interpreter_sandbox(True)
        self.assertIn('sandbox', self.run_cell('pwd'))
        self.shell.set_exec_backend(object())
        self.assertIn('sandbox', self.run_cell('pwd'))
        self.assertEqual(checkpoints, [])

    def test_noninteractive_owner_cannot_use_foreground_policy(self):
        owner = AgentSession({}, interactive=False, cwd=self.root)
        owner.attach_clients({'local_shell': self.shell})
        self.assertIn('Refused:', self.run_cell('42'))
        owner.close()

    def test_directory_replaced_during_approval(self):
        work = self.root / 'work'
        work.mkdir()
        self.shell.set_cwd(work)

        def replace(_):
            work.rename(self.root / 'old')
            work.mkdir()
            return 'yes'

        self.shell.policy.input_fn = replace
        self.assertIn('Refused:', self.run_cell("open('changed', 'w')"))
        self.assertFalse((work / 'changed').exists())

    def test_session_rebind_owner_and_teardown(self):
        a = AgentSession({}, interactive=True, cwd=self.root)
        b = AgentSession({}, interactive=True, cwd=self.root, permissions=a.permissions)
        a.attach_clients({'local_shell': self.shell})
        self.run_cell('x = 72')
        b.attach_clients({'local_shell': self.shell})
        self.assertEqual(self.run_cell("'x' in globals()"), 'False')
        pid = int(self.run_cell('import os; os.getpid()'))
        self.shell.stop_interpreters()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        b.close()
        self.assertIn('Refused:', self.run_cell('pwd'))
        a.close()

    def test_python_repl_error_recovery_and_reset(self):
        self.assertEqual(self.run_cell('x = 6\ndef f(n): return x * n\nf(7)'), '42')
        error = self.cell('1/0', client=self.shell)
        self.assertTrue(error['isError'])
        self.assertIn('ZeroDivisionError', error['content'][0]['text'])
        self.assertEqual(self.run_cell('f(8)'), '48')
        self.assertIn('reset', self.run_cell('', reset=True))
        self.assertIn('NameError', self.run_cell('f(8)'))

    @unittest.skipUnless(shutil.which('node'), 'Node.js not installed')
    def test_node_lexical_bindings_promises_and_reset(self):
        js = 'javascript'
        self.assertEqual(self.run_cell('const x = 6; x * 7', js), '42')
        self.assertEqual(self.run_cell('Promise.resolve(x * 8)', js), '48')
        self.assertIn('ReferenceError', self.run_cell('unknownVariable', js))
        self.assertEqual(self.run_cell("console.log(x); require('node:path').sep", js), "6\n'/'")
        self.assertEqual(self.run_cell('typeof x', js, reset=True), "'undefined'")

    def test_cwd_is_restored_and_rebinding_discards_state(self):
        (self.root / 'child').mkdir()
        self.run_cell("import os; os.chdir('child'); x = 3")
        self.assertEqual(self.run_cell('print(os.getcwd())'), str(self.root))
        self.shell.set_cwd(self.root / 'child')
        self.assertEqual(self.run_cell("'x' in globals()"), 'False')

    def test_output_cap_and_framing_include_native_subprocesses(self):
        self.shell.set_result_budget(256)
        oversized = self.run_cell("import os; os.write(2, b'\\x1b[31m' + b'z'*200000)")
        self.assertLessEqual(len(oversized), 256)
        self.assertIn('truncated', oversized)
        self.assertNotIn('\x1b', oversized)
        self.assertEqual(self.run_cell("import subprocess; subprocess.run(['echo', 'hello']); 10"), 'hello\n10')
        self.assertIn('reset', self.run_cell('os._exit(9)'))
        self.assertEqual(self.run_cell("'os' in globals()"), 'False')

    def test_timeout_reaps_worker_and_stops_descendants(self):
        pid = int(self.run_cell('import os; os.getpid()'))
        child = '''
import fcntl, time
lock = open('held', 'w')
fcntl.flock(lock, fcntl.LOCK_EX)
print('ready', flush=True)
time.sleep(30)
'''
        result = self.run_cell(f'''
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', {child!r}], stdout=subprocess.PIPE)
child.stdout.readline()
time.sleep(30)
''', timeout=1)
        self.assertIn('timed out', result)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        with open(self.root / 'held') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.run_cell("'child' in globals()"), 'False')

    def test_independent_workspaces_can_rendezvous(self):
        for work in ('first', 'second'):
            (self.root / work / '.git').mkdir(parents=True)
        self.shell.set_cwd(self.root / 'first')
        other = self.client(self.root / 'second')
        cell = '''
from pathlib import Path
import time
Path('ready').touch()
while not Path({peer!r}).exists(): time.sleep(.01)
'finished'
'''
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.run_cell, cell.format(peer='../second/ready'), timeout=3)
            second = self.run_cell(cell.format(peer='../first/ready'), client=other, timeout=3)
            self.assertEqual(first.result(), "'finished'")
            self.assertEqual(second, "'finished'")
