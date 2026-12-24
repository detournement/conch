"""Shared plan lifecycle, user steering and real prompt-toolkit interactions."""

import asyncio
import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from conch.plan_panel import PlanPanel, describe_text, run_plan_panel
from conch.tooling import TodoListClient


class PlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        env = patch.dict(os.environ, XDG_STATE_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.todo = TodoListClient()
        self.jobs = Mock()
        self.jobs.jobs.return_value = [dict(id="j1", name="Mica", status="running", task="trace")]
        self.todo.bind_jobs(self.jobs)

    def call(self, action, **kwargs):
        return self.todo.call_tool("todo_list", dict(action=action, **kwargs))["content"][0]["text"]

    def panel(self, keys):
        with create_pipe_input() as pipe:
            pipe.send_text(keys)
            asyncio.run(asyncio.wait_for(run_plan_panel({}, self.todo, self.jobs,
                                                        input=pipe, output=DummyOutput()), 3))

    def test_pipe_add_edit_reorder_assign_and_update(self):
        self.todo.bind_conversation("first")
        self.panel("astudy\raimplement\rK\r fix\rw\rrbcq")
        self.assertEqual(self.todo.snapshot(), [
            dict(id=2, text="implement fix", owner="j1", status="completed"),
            dict(id=1, text="study", owner="", status="pending"),
        ])
        lines = "\n".join(describe_text(self.todo, self.jobs))
        self.assertIn("1/2 completed", lines)
        self.assertIn("@j1 (Mica running)", lines)
        self.jobs.control.assert_not_called()
        messages = "\n".join(self.todo.take_guidance())
        for hint in ("study", "implement fix", "position 1", "@j1", "running", "blocked", "completed"):
            self.assertIn(hint, messages)
        self.assertEqual(self.todo.take_guidance(), [])
        self.panel("dpkjdq")
        self.assertEqual(self.todo.snapshot(), [dict(id=2, text="implement fix", owner="j1",
                                                   status="pending")])

    def test_feedback_and_last_edit_follow_step_across_reorder_and_restart(self):
        self.todo.bind_conversation("plan")
        with patch("conch.tooling.time.strftime", return_value="2026-02-03T10:15:00"):
            self.call("add", items=["study", "ship"])
        with patch("conch.tooling.time.strftime", return_value="2026-02-03T11:30:00"):
            self.call("move", id=2, position=1)
            self.call("status", id=2, status="blocked")
        fresh = TodoListClient()
        fresh.bind_conversation("plan")
        panel = PlanPanel({}, fresh)
        details = "\n".join("".join(text for _, text in line) for line in panel._details(80, 4))
        for text in ("blocked", "unassigned", "11:30", "partial effects", "cost: unknown",
                     "/feedback wrong @step:2"):
            self.assertIn(text, details)
        lines = "\n".join(describe_text(fresh))
        self.assertRegex(lines, r"study .*10:15")
        self.assertIn("/feedback wrong @step:1", lines)
        self.assertEqual(fresh.view()[1], fresh.snapshot())
        self.assertNotIn("11:30", fresh.render())

    def test_plan_does_not_attach_live_worker_progress_to_a_resumed_link(self):
        self.todo.bind_conversation("first")
        self.call("add", item="review", owner="j1")
        self.jobs.jobs.return_value[0].update(status="queued", activity="waiting for j2")
        live = "\n".join(describe_text(self.todo))
        self.assertIn("waiting for j2", live)
        self.assertIn("/agents j1", live)
        self.todo.bind_conversation("first")
        resumed = "\n".join(describe_text(self.todo))
        self.assertIn("previous session", resumed)
        self.assertNotIn("waiting for j2", resumed)
        self.assertNotIn("/agents j1", resumed)

    def test_cancel_does_not_modify_the_plan(self):
        self.call("add", item="read")
        self.panel("\r changes\x1bq")
        self.assertEqual(self.todo.snapshot()[0]["text"], "read")
        self.assertEqual(self.todo.take_guidance(), [])

    def test_worker_state_is_evidence_not_automatic_progress(self):
        self.todo.bind_conversation("first")
        self.call("add", item="review", owner="j1")
        for state in ("running", "failed", "finished", "verified"):
            self.jobs.jobs.return_value[0]["status"] = state
            self.assertIn(f"Mica {state}", self.todo.render())
            self.assertEqual(self.todo.snapshot()[0]["status"], "pending")
        self.jobs.jobs.return_value = []
        self.assertIn("unavailable", self.todo.render())
        self.assertIn("Error", self.call("assign", id=1, owner="j2"))
        self.todo.bind_conversation("second")
        self.assertEqual(self.todo.snapshot(), [])
        self.jobs.jobs.return_value = [dict(id="j1", name="Different", status="verified")]
        self.todo.bind_conversation("first")
        self.assertIn("@j1 (previous session)", self.todo.render())
        self.assertNotIn("Different", self.todo.render())
        self.assertNotEqual(self.todo.workspace_snapshot()[0]["owner"], "j1")
        revision = re.search(r"revision=(\w+)", self.call("list"))[1]
        self.call("assign", id=1, owner="j1", revision=revision)
        self.assertIn("Different verified", self.todo.render())
        self.call("assign", id=1, owner="", revision=revision)
        self.assertNotIn("@j1", self.todo.render())

    def test_purge_and_switch_protect_overlapping_ids_in_resumed_plans(self):
        self.todo.bind_conversation("first")
        self.call("add", item="old")
        other = TodoListClient()
        other.bind_conversation("second")
        other.call_tool("todo_list", dict(action="add", item="unrelated"))
        self.todo.bind_conversation("second")
        self.assertIn("Error", self.call("complete", id=1))
        self.assertEqual(self.todo.snapshot()[0]["status"], "pending")
        TodoListClient.delete_saved("first")
        self.todo.bind_conversation("first")
        self.assertEqual(self.todo.snapshot(), [])
        self.todo.bind_conversation("second")
        self.assertEqual(self.todo.snapshot()[0]["text"], "unrelated")

    def test_ids_and_private_redacted_state_survive_restart_and_clear(self):
        self.todo.bind_conversation("../../unsafe/name")
        self.call("add", item="fix\n\x1b]2;title\x07 token=veryprivate123")
        self.call("status", id=1, status="blocked")
        path, = self.state.rglob("*.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        for output in (path.read_text(), self.todo.render(), *describe_text(self.todo)):
            self.assertNotIn("veryprivate123", output)
            self.assertNotIn("\x1b", output)
            self.assertNotIn("\x07", output)
        copy = TodoListClient()
        copy.bind_conversation("../../unsafe/name")
        self.assertEqual(copy.snapshot(), self.todo.snapshot())
        copy.clear()
        self.todo.bind_conversation("../../unsafe/name")
        self.call("add", item="new task")
        self.assertIn("Error", self.call("complete", id=1))
        self.assertEqual(self.todo.snapshot()[0]["status"], "pending")

    def test_reset_purges_steering_and_content_but_does_not_recycle_ids(self):
        self.todo.bind_conversation("first")
        generation, _ = self.todo.view()
        self.todo.user_change(generation, None, "add", item="sensitive")
        self.todo.clear()
        self.assertEqual(self.todo.take_guidance(), [])
        self.assertNotIn("sensitive", next(self.state.rglob("*.json")).read_text())
        self.call("add", item="next")
        self.assertIn("Error", self.call("remove", id=1))

    def test_stale_tool_call_cannot_discard_user_edits_even_after_steering(self):
        self.call("add", item="old")
        generation, rows = self.todo.view()
        self.todo.user_change(generation, rows[0], "edit", item="human edit")
        self.assertIn("human edit", self.todo.take_guidance()[0])
        for action in ("complete", "remove", "clear", "edit"):
            self.assertIn("Error", self.call(action, id=1, item="stale"))
        self.assertEqual(self.todo.snapshot()[0]["text"], "human edit")
        revision = re.search(r"revision=(\w+)", self.call("list"))[1]
        self.call("status", id=1, status="running", revision=revision)
        self.assertEqual(self.todo.snapshot()[0]["status"], "running")
        self.assertEqual(self.todo.take_guidance(), [])

    def test_concurrent_edits_check_row_and_conversation_not_display_index(self):
        self.call("add", items=["one", "two"])
        generation, rows = self.todo.view()
        self.call("move", id=1, position=2)
        self.todo.user_change(generation, rows[0], "edit", item="new one")
        self.assertEqual([row["text"] for row in self.todo.snapshot()], ["two", "new one"])
        with self.assertRaises(ValueError):
            self.todo.user_change(generation, rows[0], "remove")
        self.todo.bind_conversation("another")
        self.assertEqual(self.todo.take_guidance(), [])
        with self.assertRaises(ValueError):
            self.todo.user_change(generation, None, "add", item="wrong conversation")
        self.assertEqual(self.todo.snapshot(), [])

    def test_threaded_adds_persist_without_losing_edits(self):
        self.todo.bind_conversation("shared")
        generation, _ = self.todo.view()

        def add(i):
            if i % 2:
                self.todo.user_change(generation, None, "add", item=f"task {i}")
            else:
                self.call("add", item=f"task {i}")

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(add, range(16)))
        fresh = TodoListClient()
        fresh.bind_conversation("shared")
        rows = fresh.snapshot()
        self.assertEqual({row["text"] for row in rows}, {f"task {i}" for i in range(16)})
        self.assertEqual(len({row["id"] for row in rows}), 16)
        rows[0]["text"] = "outside mutation"
        self.assertEqual(self.todo.snapshot(), fresh.snapshot())

    def test_failed_writes_and_conflicting_sessions_do_not_lose_edits(self):
        self.todo.bind_conversation("shared")
        self.call("add", item="original")
        with patch("conch.conversations._atomic_write_text", side_effect=OSError):
            self.assertIn("Error", self.call("edit", id=1, item="unsaved"))
        self.assertEqual(self.todo.snapshot()[0]["text"], "original")
        other = TodoListClient()
        other.bind_conversation("shared")
        other.call_tool("todo_list", dict(action="edit", id=1, item="other session"))
        self.assertIn("Error", self.call("clear"))
        self.todo.bind_conversation("shared")
        self.assertEqual(self.todo.snapshot()[0]["text"], "other session")

    def test_invalid_changes_and_corrupt_plan_are_not_half_applied(self):
        self.todo.bind_conversation("shared")
        self.call("add", item="original")
        self.assertIn("Error", self.call("add", items=["another", "   "]))
        self.assertIn("Error", self.call("complete", id=True))
        self.call("status", id=1, status="running")
        self.assertIn("Error", self.call("remove", id=1))
        self.assertIn("Error", self.call("clear"))
        self.assertEqual(self.todo.snapshot(), [dict(id=1, text="original", status="running", owner="")])
        path, = self.state.rglob("*.json")
        path.write_text("{bad")
        self.todo.bind_conversation("shared")
        self.assertIn("Error", self.call("add", item="replacement"))
        self.assertEqual(path.read_text(), "{bad")
