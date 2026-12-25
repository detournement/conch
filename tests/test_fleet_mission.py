"""Autonomous dispatches: independent journals, durable placement and isolation."""

import json
import os
from types import SimpleNamespace
from unittest.mock import patch

from conch.fleet.client import DirectFleetClient, SocketFleetClient, build_task_envelope
from conch.fleet.controller import ControllerDaemon
from conch.fleet.delegate import mission_dispatch_status
from conch.fleet.mission import MISSION_KEY, coding_verified
from conch.fleet.plugin import FleetMissionToolProvider
from conch.fleet.taskexec import TaskExecutor
from conch.kernel.model import MissionState
from conch.kernel.store import MissionStore
from conch.swarm.protocol import new_id
from tests.test_fleet_delegate import DelegateCase


class MissionFleet(DelegateCase):
    def setUp(self):
        super().setUp()
        self.store = MissionStore(self.root / 'edge.db')
        self.addCleanup(lambda: self.store.close())
        self.mid = self.store.create_mission({
            'goal': 'compare results', 'success_criteria': ['all workers succeeded'],
            'autonomy': {}, 'dry_run': False, 'session_wall_seconds': 40,
            'session_max_tool_rounds': 4, 'session_token_budget': 500,
            'budgets': {'fleet_tokens': 650},
            'fleet': {'workers': ['trusted'], 'token_budget': 600},
        })
        self.store.transition_mission(self.mid, MissionState.READY)
        self.store.start_session(self.mid, 'session', 'test', {})
        self.provider = FleetMissionToolProvider()
        self.config = {'fleet_controller': 'true'}
        self.args = {'task': 'compare', 'step_id': 'compare-1', 'token_budget': 1000,
                     'wall_clock_seconds': 300, 'tools': []}

    def delegate(self, **changes):
        mission = self.store.get_mission(self.mid)
        control = SimpleNamespace(_store=self.store, deadline=self.store.clock() + 18)
        _, client = self.provider.build_mission_tool(mission, self.config, control)
        with patch('conch.fleet.client.attach_fleet', self._attach):
            return client.call_tool('fleet_delegate', dict(self.args, **changes))['content'][0]['text']

    def setup_worker(self):
        fleet = self._attach({})
        try:
            # The scheduler otherwise prefers the unauthorized worker's higher trust.
            other = fleet.registry.enroll('other', 'other', trust_level=9, autonomy_capable=True)
            fleet.registry.activate(other)
            trusted = self.start_worker(fleet.registry, 'trusted', 'answer\n\x1b[31m')
            fleet.store.update_worker(trusted, {'autonomy_capable': True})
            return trusted
        finally:
            fleet.close()

    def charge(self):
        scope = self.store.get_mission(self.mid)['root_scope_id']
        return self.store.budget_status(scope)['fleet_tokens']['committed']

    def lose_response(self):
        submit = DirectFleetClient.submit

        def drop(client, *args, **kwargs):
            submit(client, *args, **kwargs)
            raise ConnectionError('disconnected after enqueue')

        with patch.object(DirectFleetClient, 'submit', drop):
            text = self.delegate()
        jobs = mission_dispatch_status(self.store, self.mid)
        self.assertEqual(len(jobs), 1, text)
        self.assertIn(jobs[0]['task_id'], text)
        self.assertEqual(jobs[0]['state'], 'queued')
        return jobs[0]['task_id']

    def test_lost_submit_reopen_and_reattach_original_on_allowed_worker(self):
        trusted = self.setup_worker()
        task_id = self.lose_response()
        path = self.store.path
        self.store.close()
        self.store = MissionStore(path)
        with patch.object(DirectFleetClient, 'submit', side_effect=AssertionError('reissued task')):
            self.assertIn('different payload', self.delegate(context='new data'))
            text = self.delegate()
            self.assertIn('succeeded', text)
            self.assertIn(task_id, text)
            self.assertEqual(self.delegate(), text)
        self.assertEqual(self.charge(), 500)
        fleet = self._attach({})
        self.addCleanup(fleet.close)
        job, = fleet.list_tasks()
        self.assertEqual(job['worker_id'], trusted)
        self.assertEqual(job['attempt'], 1)
        env = job['envelope']
        self.assertEqual(env['mission_id'], self.mid)
        self.assertEqual(env['max_tool_rounds'], 4)
        self.assertEqual(env['token_budget'], 500)
        self.assertLessEqual(env['wall_clock_seconds'], 18)
        with patch('conch.fleet.client.attach_fleet', side_effect=AssertionError('network')):
            status, = self.provider.mission_dispatch_status(self.store, self.mid)
        self.assertEqual(status['state'], 'succeeded')
        self.assertIn('answer', status['summary'])
        self.assertNotIn('\n', status['summary'])
        self.assertNotIn('\x1b', status['summary'])
        self.assertIn('succeeded', self.delegate(step_id='compare-2'))
        self.assertEqual(self.charge(), 650)
        self.assertIn('exhausted', self.delegate(step_id='compare-3'))
        self.assertEqual(len(mission_dispatch_status(self.store, self.mid)), 2)

    def test_lost_worker_start_and_heartbeat_miss_never_reoffer(self):
        trusted = self.setup_worker()
        task_id = self.lose_response()
        fleet = self._attach({})
        transport = self._factory({'worker_id': trusted})
        call = transport.call

        def drop(op, args):
            reply = call(op, args)
            if op == 'task.start':
                raise ConnectionError('lost start ack')
            return reply

        with patch.object(fleet.plane, 'transport', return_value=transport), patch.object(transport, 'call', drop):
            fleet.plane.schedule_once()
            fleet.plane._mark_unreachable(fleet.registry.require(trusted))
        self.assertEqual(fleet.get_task(task_id)['state'], 'running')
        fleet.close()
        self.assertIn('succeeded', self.delegate())
        self.assertEqual(self.charge(), 500)

    def test_unconfirmed_submission_blocks_completion_and_is_not_replayed(self):
        self.setup_worker()
        with patch.object(DirectFleetClient, 'submit', side_effect=ConnectionError):
            self.assertIn('needs_reconcile', self.delegate())
        with patch.object(DirectFleetClient, 'submit', side_effect=AssertionError('reissued task')):
            self.assertIn('needs_reconcile', self.delegate())
        self.assertEqual(self.charge(), 500)
        self.assertEqual(mission_dispatch_status(self.store, self.mid)[0]['state'], 'needs_reconcile')

    def test_no_authority_no_step_or_no_budget_no_dispatch(self):
        mission = self.store.get_mission(self.mid)
        mission['spec']['dry_run'] = True
        self.assertIsNone(self.provider.build_mission_tool(mission, self.config, None))
        self.assertIn('step_id', self.delegate(step_id=''))
        self.assertIn('allowed fleet workers', self.delegate(worker='other'))
        self.assertIn('positive', self.delegate(token_budget=0))
        self.assertIn('cannot delegate', self.delegate(tools=['delegate_task']))
        self.assertIn('no active trusted', self.delegate())
        self.store.set_stop(self.mid, True)
        self.assertIn('stopped', self.delegate())
        self.assertEqual(self.charge(), 0)
        self.assertFalse(mission_dispatch_status(self.store, self.mid))

    def test_scoped_socket_enqueue_retains_legacy_auto_allowlist_on_restart(self):
        trusted = self.setup_worker()
        sock = self.root / 'run' / 'fleet.sock'
        daemon = ControllerDaemon({}, kernel_dir=self.kernel_dir, socket_path=sock,
                                  transport_factory=self._factory)
        daemon.start()
        try:
            client = SocketFleetClient(sock)
            env = build_task_envelope(task='read', mission_id=client.adhoc_mission_id())
            tid = client.submit(env, worker='auto', allowed_workers=['trusted'])
        finally:
            daemon.shutdown()
        fleet = self._attach({})
        self.addCleanup(fleet.close)
        fleet.plane.schedule_once()
        self.assertEqual(fleet.get_task(tid)['worker_id'], trusted)

    def test_revoked_eligibility_before_placement_does_not_redirect(self):
        trusted = self.setup_worker()
        task_id = self.lose_response()
        fleet = self._attach({})
        self.addCleanup(fleet.close)
        fleet.store.update_worker(trusted, {'autonomy_capable': False})
        self.assertEqual(fleet.plane.schedule_once(), [])
        self.assertEqual(fleet.get_task(task_id)['state'], 'queued')


class WorkerIsolation(DelegateCase):
    def executor(self, **changes):
        args = dict(task='deliver', mission_id=new_id('msn'), role='coding',
                    token_budget=10, idempotency_key=MISSION_KEY + 'test')
        env = build_task_envelope(**dict(args, **changes))
        root = self.root / 'workspaces' / env.task_id
        root.mkdir(parents=True)
        (root / 'task.json').write_text(json.dumps({'envelope': env.to_dict()}))
        return TaskExecutor(self.root, env.task_id, 1)

    def test_coding_verifier_never_falls_back_to_host(self):
        executor = self.executor(tools=['local_shell'])
        config = {'fleet_coding_check': 'test -s out/a'}
        clients, _ = executor._build_tools(config)
        shell = clients['local_shell']
        with patch('conch.coding.run_check', side_effect=AssertionError('host execution')), \
                patch('os.geteuid', return_value=501), \
                patch('conch.fleet.sandbox.subprocess.run') as run:
            run.return_value.returncode = 0
            proof = executor._verify(config, clients)
            self.assertEqual(proof['status'], 'verified')
            argv = run.call_args.args[0]
            self.assertIn('--network=none', argv)
            self.assertIn(f'type=bind,src={executor.workdir},dst=/workspace,readonly', argv)
            self.assertNotIn('CONCH_FLEET_TASK_HOME', run.call_args.kwargs['env'])
            run.side_effect = FileNotFoundError
            self.assertEqual(executor._verify(config, clients)['status'], 'blocked')
            shell.set_exec_backend(None)
            self.assertEqual(executor._verify(config, clients)['status'], 'blocked')

    def test_old_host_check_cannot_certify_an_isolated_task(self):
        check = {'command': 'test -s out/a', 'exit_code': 0}
        payload = {'verification': {'status': 'verified', 'checks': [check]},
                   'artifacts': [{'digest': 'a' * 64}]}
        self.assertFalse(coding_verified(payload, isolated=True))
        check['isolation'] = 'docker'
        self.assertTrue(coding_verified(payload, isolated=True))
        check['exit_code'] = False
        self.assertFalse(coding_verified(payload, isolated=True))

    def test_over_budget_model_cannot_execute_returned_commands(self):
        executor = self.executor(tools=['local_shell'], token_budget=1)
        script = self.root / 'model.json'
        script.write_text(json.dumps([{'content': '', 'tool_calls': [{
            'id': 't', 'type': 'function', 'function': {'name': 'local_shell',
            'arguments': json.dumps({'command': 'echo not run'})}}]}]))
        with patch.dict(os.environ, CONCH_FLEET_TASK_SCRIPT=str(script)), \
                patch('conch.fleet.sandbox.TaskSandbox.run', side_effect=AssertionError('command ran')):
            self.assertNotEqual(executor.run(), 0)
        result = json.loads(executor._result_path().read_text())
        self.assertIn('token budget', result['error'])
