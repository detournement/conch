"""Exercise real fork servers, disposable workers, pipes and process groups."""

import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from unittest.mock import patch

from conch import warm_workers


# Replace inference only, inside the clean interpreter. The production worker
# still parses stdin, builds/closes a session and writes the JSON response.
_PROBE = r'''
import json, os, time
from pathlib import Path
from conch.session import AgentSession
loaded = time.monotonic_ns()

def probe(self, messages, **kwargs):
    task = messages[-1]['content']
    marker = self.config.get('marker')
    if marker:
        Path(marker).write_text(str(os.getpid()))
    if task == 'crash':
        os._exit(7)
    if task == 'stray':
        import fcntl, subprocess, sys
        with open(marker) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            command = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'],
                                       pass_fds=(lock.fileno(),))
    if task == 'wait':
        while not Path(marker + '.go').exists():
            time.sleep(.01)
    result = dict(task=task, pid=os.getpid(), server=os.getppid(),
                  pgid=os.getpgrp(), sid=os.getsid(0), loaded=loaded,
                  cwd=os.getcwd(), value=os.getenv('CONCH_WARM_TEST_VALUE'),
                  worker=os.getenv('CONCH_FANOUT_CHILD'))
    os.environ['CONCH_WARM_TEST_VALUE'] = 'dirty'
    os.chdir('/')
    print('tool diagnostics', flush=True)
    return json.dumps(result), {}
AgentSession.run_turn = probe
'''


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@unittest.skipUnless(warm_workers.supported(), "requires Unix fork and descriptor passing")
class WarmWorkerTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name).resolve()
        self.work = self.root / 'work'
        self.work.mkdir()
        env = patch.dict(os.environ, HOME=str(self.root), CONCH_WARM_TEST_VALUE='clean',
                         XDG_CONFIG_HOME=str(self.root / 'config'),
                         XDG_DATA_HOME=str(self.root / 'data'), XDG_STATE_HOME=str(self.root / 'state'))
        env.start()
        self.addCleanup(env.stop)
        entry = patch.object(warm_workers, '_ENTRY', _PROBE + warm_workers._ENTRY)
        entry.start()
        self.addCleanup(entry.stop)
        self.pool = warm_workers.WarmPool(2)
        self.addCleanup(self.pool.close)

    def job(self, task, marker=None, *, timeout=10, cancel=lambda: False, clock=time.monotonic):
        config = {'provider': 'openai', 'model': 'stub'}
        if marker:
            config['marker'] = str(marker)
        return self.pool.run({'cwd': str(self.work), 'config': config, 'task': task},
                             timeout, cancel=cancel, clock=clock)

    def summary(self, task):
        result = self.job(task)
        self.assertTrue(result['ok'], result.get('error'))
        return json.loads(result['summary'])

    def wait_pid(self, marker):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if marker.exists() and marker.stat().st_size:
                return int(marker.read_text())
            time.sleep(.01)
        self.fail('job did not start')

    def test_reuses_imports_not_session_group_environment_or_working_directory(self):
        first = self.summary('first')
        task = 'many\nlines λ' * 50000  # exceeds the buffers in both directions
        second = self.summary(task)
        self.assertEqual(second['task'], task)
        self.assertEqual(first['server'], second['server'])
        self.assertEqual(first['loaded'], second['loaded'])
        self.assertNotEqual(first['pid'], second['pid'])
        for job in (first, second):
            self.assertEqual(job['pid'], job['pgid'])
            self.assertEqual(job['pid'], job['sid'])
            self.assertTrue(gone(job['pid']))
            self.assertEqual(job['cwd'], str(self.work))
            self.assertEqual(job['value'], 'clean')
            self.assertEqual(job['worker'], '1')
        os.environ['CONCH_WARM_TEST_VALUE'] = 'changed'
        third = self.summary('after environment change')
        self.assertNotEqual(third['server'], first['server'])
        self.assertTrue(gone(first['server']))
        self.assertEqual(third['value'], 'changed')
        self.work = self.root
        self.assertEqual(self.summary('after cwd change')['cwd'], str(self.root))
        self.pool.close()
        self.assertTrue(gone(third['server']))

    def test_group_cleanup_kills_a_command_left_behind_by_a_successful_job(self):
        import fcntl

        marker = self.root / 'stray'
        self.assertTrue(self.job('stray', marker)['ok'])
        # The grandchild alone still owns this lock until its group is killed.
        with marker.open() as lock:
            end = time.monotonic() + 1
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        self.fail('stray command outlived the job')
                    time.sleep(.01)

    def test_active_clock_can_stay_frozen_then_expire_a_running_job(self):
        self.summary('prime')
        marker = self.root / 'running'
        expired = threading.Event()
        with ThreadPoolExecutor(1) as jobs:
            pending = jobs.submit(self.job, 'wait', marker, timeout=.05,
                                  clock=lambda: 1 if expired.is_set() else 0)
            try:
                pid = self.wait_pid(marker)
                with self.assertRaises(TimeoutError):
                    pending.result(timeout=.1)
            finally:
                expired.set()
            self.assertEqual(pending.result(timeout=3)['error'], 'timed out after 0.05s')
            self.assertTrue(gone(pid))

    def test_late_stop_wins_and_no_result_is_delivered_to_the_next_job(self):
        marker = self.root / 'late'

        def cancelled():
            return marker.exists() and marker.stat().st_size and gone(int(marker.read_text()))

        self.assertEqual(self.job('late', marker, cancel=cancelled)['error'], 'cancelled')
        self.assertEqual(self.summary('next')['task'], 'next')
        self.assertFalse(self.job('crash')['ok'])
        self.assertEqual(self.summary('after crash')['task'], 'after crash')

    def test_concurrent_jobs_cancel_independently_and_close_stops_the_queue(self):
        a, b, c, d = [self.root / name for name in 'abcd']
        stop = threading.Event()
        with ThreadPoolExecutor(3) as jobs:
            try:
                first = jobs.submit(self.job, 'wait', a, cancel=stop.is_set)
                other = jobs.submit(self.job, 'wait', b)
                a_pid, b_pid = self.wait_pid(a), self.wait_pid(b)
                stop.set()
                self.assertEqual(first.result(timeout=3)['error'], 'cancelled')
                self.assertTrue(gone(a_pid))
                self.assertFalse(other.done())
                third = jobs.submit(self.job, 'wait', c)
                c_pid = self.wait_pid(c)
                queued = jobs.submit(self.job, 'queued', d)
            finally:
                self.pool.close()
            for job in (other, third, queued):
                self.assertEqual(job.result(timeout=3)['error'], 'cancelled')
            self.assertFalse(d.exists())
            self.assertTrue(gone(b_pid))
            self.assertTrue(gone(c_pid))
            self.assertEqual(self.job('closed')['error'], 'cancelled')
