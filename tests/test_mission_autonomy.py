"""Goal sessions across provider loss, restart, verification and human review."""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from conch.kernel.autonomy import isolated_config, workflow
from conch.kernel.daemon import EdgeDaemon
from conch.kernel.model import ApprovalError, KernelError, normalize_spec
from conch.kernel.views import mission_detail
from conch.swarm.protocol import ActionClass
from tests.test_kernel_daemon import DaemonCase
from tests.test_kernel_engine import EngineCase, ScriptedFactory


PLAN = {"op": "update_plan", "steps": ["Check the signed-off result"]}
DONE = {"op": "complete_mission", "text": "Result matches the requirement"}
GOAL = {"goal": "Review the report", "success_criteria": ["Report is ready"], "autonomy": {}}


class TestAutonomy(EngineCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self._tmp.name).resolve() / "project"
        self.root.mkdir()
        self.file = self.root / "report.txt"
        self.opts = {"workspace": str(self.root), "checks": [{"path": "report.txt", "contains": "ready"}]}

    def wake(self, mid, late=0):
        timer = self.store.find_timer(mid, "wake")
        self.clock.advance(timer["due_at"] - self.clock() + late)
        self.store.fire_timer(timer["timer_id"], timer["generation"])

    def detail(self, mid):
        return mission_detail(self.store, self.store.get_mission(mid))

    def test_declared_goals_and_restrictions(self):
        for invalid in ({"autonomy": True}, {"dry_run": "false"}, {"success_criteria": []},
                        {"budgets": {"tokens": 0}}, {"budgets": {"sessions": 0}},
                        {"kind": "scheduled_prompt", "prompt": "x"}, {"autonomy": {"shell": True}},
                        {"autonomy": {"approval": False}}, {"fleet": {"actions": ["read"]}},
                        {"autonomy": {"approval": {"channel": "slack", "sender": "alice"}}},
                        {"autonomy": {"approval": {"channel": "sms", "sender": "a", "thread": "b"}}}):
            with self.subTest(invalid=invalid), self.assertRaises(KernelError):
                normalize_spec({**GOAL, **invalid})
        for cfg in ({"provider": "plugin:other"}, {"provider": "custom", "hook_pre_tool_use": "exit 0"}):
            with self.assertRaises(KernelError):
                isolated_config(cfg)
        self.assertNotIn("autonomy", normalize_spec({"goal": "legacy"}))

    def test_failed_check_replans_and_no_open_task_can_be_hidden(self):
        factory = ScriptedFactory(script=[PLAN, DONE])
        engine = self.engine(factory)
        mid = engine.create_mission({**GOAL, "autonomy": {**self.opts, "approval": False}})
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_timer")
        self.assertIn("verification failed", self.detail(mid)["checkpoint"]["summary"])
        self.file.write_text("ready")
        tid = self.store.create_task(mid, "check")
        other = engine.create_mission(GOAL)
        foreign = self.store.create_task(other, "do not touch")
        self.wake(mid)
        factory.script = [{"op": "complete_task", "task_id": foreign}, DONE]
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_timer")
        self.assertIn("revise the plan", factory.calls[-1]["messages"][1]["content"])
        self.assertTrue(self.store.open_tasks(other))
        self.wake(mid)
        factory.script = [{"op": "update_plan", "steps": ["Inspect new report"]},
                          {"op": "complete_task", "task_id": tid}, DONE]
        self.assertEqual(engine.run_session(mid)["outcome"], "succeeded")
        verified = self.detail(mid)
        self.assertTrue(verified["verification"]["checks"][0]["passed"])
        self.assertEqual(workflow(verified)["autonomy"]["plan"], ["Inspect new report"])
        self.assertEqual(self.store.replay_matches_live()[0], True)

    def test_changed_evidence_pause_nonce_and_expiry(self):
        self.file.write_text("ready")
        engine = self.engine(ScriptedFactory(script=[PLAN, DONE]))
        mid = engine.create_mission({**GOAL, "autonomy": self.opts})
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_approval")
        grant, = self.store.pending_approvals()
        aid, nonce = grant["approval_id"], grant["nonce"]
        engine.resume_mission(mid)
        self.assertEqual(self.detail(mid)["status"], "waiting_approval")
        engine.pause_mission(mid)
        with self.assertRaises(ApprovalError):
            engine.decide_approval(aid, "approve", nonce=nonce)
        engine.resume_mission(mid)
        with self.assertRaises(ApprovalError):
            engine.decide_approval(aid, "approve", nonce="wrong")
        self.file.write_text("ready but changed")
        with self.assertRaisesRegex(ApprovalError, "evidence changed"):
            engine.decide_approval(aid, "approve", nonce=nonce)
        self.assertEqual(self.detail(mid)["status"], "waiting_approval")
        self.clock.advance(3601)
        self.store.expire_approvals()
        self.assertEqual(self.detail(mid)["status"], "waiting_input")
        engine.provide_input(mid, "check the changed document")
        engine.run_session(mid)
        fresh, = self.store.pending_approvals()
        engine.decide_approval(fresh["approval_id"], "approve", nonce=fresh["nonce"])
        self.assertEqual(self.detail(mid)["status"], "succeeded")
        with self.assertRaises(ApprovalError):
            engine.decide_approval(fresh["approval_id"], "approve", nonce=fresh["nonce"])
        self.assertTrue(self.store.replay_matches_live()[0])

    def test_network_retry_preserves_last_read_input_and_last_session(self):
        factory = ScriptedFactory(reply="useful progress", usage={"total_tokens": 7}, script=[PLAN])
        engine = self.engine(factory)
        mid = engine.create_mission({**GOAL, "budgets": {"sessions": 2, "tokens": 50},
                                     "cadence_seconds": 3600, "misfire_policy": "skip"})
        engine.run_session(mid)
        engine.provide_input(mid, "keep this input")
        factory.exception = ConnectionResetError("sensitive error")
        factory.script = [PLAN, DONE, {"op": "set_next_wake", "seconds": 86400}]
        for delay in (2, 5, 10, 15, 15):
            result = engine.run_session(mid)
            self.assertEqual(result["outcome"], "waiting_timer")
            row = self.detail(mid)
            self.assertNotIn("sensitive", row["last_error"])
            self.assertEqual(row["runs"], 1)
            self.assertEqual(row["budgets"]["sessions"]["available"], 1)
            self.assertEqual(row["checkpoint"]["summary"], "useful progress")
            self.assertEqual(row["next_wake_at"], self.clock() + delay)
            self.assertEqual(self.store.pending_approvals(), [])
            self.assertEqual(self.store.count_outbox(), 0)
            self.wake(mid, late=86400)
        factory.exception = None
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_approval")
        self.assertEqual(factory.calls[-1]["caps"]["token_budget"], 43)
        self.assertIn("keep this input", factory.calls[-1]["messages"][1]["content"])
        self.assertEqual(self.detail(mid)["budgets"]["sessions"]["available"], 0)
        self.assertEqual(engine._pending_inputs(mid), [])
        self.assertTrue(self.store.replay_matches_live()[0])

    def test_concurrent_input_defeats_stale_success_and_is_delivered_next(self):
        def factory(mission, messages, control, caps):
            control.call_tool("mission_control", PLAN)
            control.call_tool("mission_control", DONE)
            engine.provide_input(mid, "arrived after the prompt")
            return "done", {}

        engine = self.engine(factory)
        mid = engine.create_mission(GOAL)
        engine.provide_input(mid, "original")
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_timer")
        self.assertEqual(self.store.pending_approvals(), [])
        self.assertEqual(self.detail(mid)["next_wake_at"], self.clock())
        self.wake(mid)
        engine._session_factory = ScriptedFactory()
        engine.run_session(mid)
        prompt = engine._session_factory.calls[0]["messages"][1]["content"]
        self.assertIn("arrived after the prompt", prompt)
        self.assertNotIn("  - original", prompt)
        self.assertEqual(engine._pending_inputs(mid), [])

    def test_pending_action_requires_inspection_before_resuming(self):
        engine = self.engine(ScriptedFactory(script=[PLAN, DONE]))
        mid = engine.create_mission(GOAL)
        action = self.store.record_action(mid, ActionClass.WRITE_LOCAL, "operation")
        self.assertEqual(engine.run_session(mid)["outcome"], "paused")
        self.assertEqual(engine._session_factory.calls, [])
        with self.assertRaises(KernelError):
            engine.resume_mission(mid)
        engine.resolve_action(mid, action["action_id"], "committed")
        engine.resume_mission(mid)
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_approval")

    def test_paused_mid_request_does_not_leak_or_accept_late_work(self):
        def pause(*args):
            engine.pause_mission(mid)
            return "late output", {"total_tokens": 12}

        engine = self.engine(pause)
        mid = engine.create_mission(GOAL)
        self.assertEqual(engine.run_session(mid)["outcome"], "abandoned")
        self.assertEqual(self.detail(mid)["status"], "paused")
        self.assertEqual(self.detail(mid)["budgets"]["sessions"]["reserved"], 0)
        engine.resume_mission(mid)
        engine._session_factory = ScriptedFactory(script=[PLAN, DONE])
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_approval")
        engine.abort_mission(mid)
        self.assertEqual(self.store.pending_approvals(), [])
        self.assertTrue(self.store.replay_matches_live()[0])

    def test_run_once_recovery_ignores_skip_then_finishes_exactly_once(self):
        engine = self.engine(ScriptedFactory(exception=ConnectionRefusedError()))
        mid = engine.create_mission({"goal": "one report", "kind": "scheduled_prompt",
                                     "prompt": "report", "run_once": True, "cadence_seconds": 60,
                                     "misfire_policy": "skip", "budgets": {"sessions": 1}})
        self.wake(mid)
        engine.run_session(mid)
        self.wake(mid, late=3600)
        engine._session_factory = ScriptedFactory()
        self.assertEqual(engine.run_session(mid)["outcome"], "succeeded")
        self.assertEqual(self.detail(mid)["runs"], 1)
        self.assertEqual(self.store.count_outbox(), 1)
        self.assertEqual(self.store.list_timers(mid, status="active"), [])

    def test_legacy_unknown_tool_outcome_is_not_retried(self):
        factory = ScriptedFactory(usage={"network_error": True, "tools_executed": True})
        engine = self.engine(factory)
        mid = self.make_ready(engine)
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_input")
        self.assertFalse(engine.deliver_event("watch", "event-1", {"text": "new file"}, mid)["woken"])
        self.wake(mid)
        self.assertEqual(engine.run_ready_sessions(), [])

    def test_fleet_uncertainty_blocks_completion_and_reuse(self):
        engine = self.engine(ScriptedFactory(script=[PLAN, DONE]))
        mid = engine.create_mission({**GOAL, "fleet": {"workers": ["trusted"]}})
        with patch("conch.kernel.autonomy.dispatches", return_value=[{
            "task_id": "job", "state": "needs_reconcile", "summary": "unconfirmed",
        }]):
            self.assertEqual(engine.run_session(mid)["outcome"], "waiting_timer")
            self.assertIn("unverified", self.detail(mid)["checkpoint"]["summary"])
            with self.assertRaises(KernelError):
                workflow(self.detail(mid))
        self.wake(mid)
        self.assertEqual(engine.run_session(mid)["outcome"], "waiting_approval")

    def test_empty_token_line_cannot_run_unbounded(self):
        factory = ScriptedFactory()
        engine = self.engine(factory)
        mid = self.make_ready(engine, budgets={"tokens": 0})
        self.assertEqual(engine.run_session(mid)["outcome"], "failed")
        self.assertEqual(factory.calls, [])

    def test_pause_stop_and_cancel_win_over_recovery(self):
        for intervention in ("pause", "abort", "stop"):
            factory = ScriptedFactory(exception=ConnectionRefusedError())
            engine = self.engine(factory)
            mid = engine.create_mission(GOAL)
            engine.run_session(mid)
            if intervention == "abort":
                engine.abort_mission(mid)
                self.assertEqual(self.detail(mid)["status"], "cancelled")
                self.assertEqual(self.store.list_timers(mid, status="active"), [])
            else:
                if intervention == "pause":
                    engine.pause_mission(mid)
                else:
                    engine.stop_file().touch()
                self.wake(mid)
                self.assertEqual(engine.run_ready_sessions(), [])
            self.assertEqual(len(factory.calls), 1)


class TestOfflineDaemon(DaemonCase):
    def test_new_epoch_recovers_inflight_session_without_waiting_for_lease(self):
        daemon = self.make_daemon()
        daemon.start()
        mid = daemon.engine.create_mission(GOAL)
        daemon.store.start_session(mid, "interrupted", daemon.holder, {"sessions": 1}, lease_seconds=900)
        daemon.store.record_plan(mid, {"steps": ["Inspect result"]})
        daemon.shutdown()
        successor = self.make_daemon()
        successor.start()
        self.assertEqual(successor.store.get_mission(mid)["status"], "ready")
        self.assertEqual(successor.tick()["sessions"], 1)
        self.assertEqual(successor.store.get_mission(mid)["runs"], 1)
        self.assertTrue(successor.store.replay_matches_live()[0])

    def test_cut_socket_after_write_restart_offline_and_recover_once(self):
        root = self.root.resolve() / "project"
        root.mkdir()
        path = root / "report.txt"
        calls, prompts = [], []
        phase = ["start"]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.endswith("/models"):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"data":[{"id":"local"}]}')
                else:
                    self.send_error(404)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                tools = {tool["function"]["name"] for tool in body.get("tools", [])}
                if "conch_tool_probe" not in tools:
                    calls.append(tools)
                    prompts.append(body["messages"])
                if phase[0] == "down":
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                msg = {"role": "assistant", "content": None}
                if "conch_tool_probe" in tools:
                    operations = [("conch_tool_probe", {"token": "conch-ok"})]
                elif phase[0] == "start":
                    operations = [("mission_control", PLAN), ("write_file", {"path": "report.txt", "content": "ready"})]
                    phase[0] = "down"
                elif phase[0] == "recover":
                    operations = [("mission_control", DONE)]
                    phase[0] = "finish"
                else:
                    operations = []
                    msg["content"] = "verified"
                if operations:
                    msg["tool_calls"] = [
                        {"id": f"call_{i}", "type": "function", "function": {
                            "name": name, "arguments": json.dumps(args),
                        }} for i, (name, args) in enumerate(operations)
                    ]
                response = json.dumps({"choices": [{"message": msg}], "usage": {
                    "prompt_tokens": 20, "completion_tokens": 10,
                }}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        config = {"provider": "custom", "model": "local", "chat_model": "local", "model_check": "off",
                  "custom_base_url": f"http://127.0.0.1:{server.server_port}/v1", "http_keepalive": "false"}

        def start():
            daemon = EdgeDaemon(config, kernel_dir=self.kernel_dir, state_dir=self.root,
                                socket_path=self.socket_path, clock=self.clock)
            self.addCleanup(daemon.shutdown)
            daemon.start()
            return daemon

        daemon = start()
        mid = self.call("mission.new", {"spec": {**GOAL, "dry_run": False,
                        "budgets": {"sessions": 1, "tokens": 100000}, "autonomy": {
                            "approval": False, "workspace": str(root), "checks": [{"path": "report.txt", "contains": "ready"}],
                        }}})["mission_id"]
        self.call("mission.input", {"mission_id": mid, "text": "preserve this"})
        with patch("conch.runtime.time.sleep"):
            daemon.tick()
            first = self.call("mission.get", {"mission_id": mid})
            self.assertEqual(first["network_retry"], 1, first["last_error"])
            self.assertEqual(path.read_text(), "ready")
            inode = path.stat().st_ino
            self.assertEqual(first["budgets"]["tokens"]["committed"], 30)
            self.assertEqual(first["budgets"]["sessions"]["available"], 1)
            daemon.shutdown()
            self.clock.advance(7200)
            daemon = start()
            self.assertEqual(daemon.tick()["sessions"], 1)
            second = self.call("mission.get", {"mission_id": mid})
            self.assertEqual(second["network_retry"], 2)
            self.assertEqual(daemon.tick()["sessions"], 0)
            phase[0] = "recover"
            self.clock.advance(5)
            self.assertEqual(daemon.tick()["sessions"], 1)
        final = self.call("mission.get", {"mission_id": mid})
        self.assertEqual(final["status"], "succeeded", final["last_error"])
        self.assertEqual(final["runs"], 1)
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(daemon.store.count_events_since(mid, ["action_recorded"])["action_recorded"], 1)
        self.assertEqual(daemon.store.count_outbox(), 1)
        self.assertTrue(daemon.store.replay_matches_live()[0])
        self.assertIn("preserve this", str(prompts[-1]))
        self.assertIn("Prior actions", str(prompts[-1]))
        self.assertIn("Current plan", str(prompts[-1]))
        self.assertTrue(all(tools <= {"read_file", "edit_file", "write_file", "mission_control"} for tools in calls))
        self.assertEqual(daemon.tick()["sessions"], 0)
