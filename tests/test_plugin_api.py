"""Local native proposals, authorization, conversation edits and recovery."""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conch import plugin_store, plugins
from conch.plugin_api import PluginAPI, busy, command
from conch.tooling import TodoListClient


class PluginJobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=tmp.name, XDG_CONFIG_HOME=tmp.name,
                         XDG_STATE_HOME=tmp.name, XDG_DATA_HOME=tmp.name)
        registry = patch.multiple(plugins, _entries={}, _active={}, _generation=None, _loaded=True)
        for change in (env, registry):
            change.start()
            self.addCleanup(change.stop)
        self.record = dict(name="sample", version="1.0", digest="a" * 64,
                           enabled=True, root=str(self.root))
        self.api = PluginAPI(self.record)
        self.todo = TodoListClient()
        self.todo.bind_conversation("current")
        self.state = SimpleNamespace(todo=self.todo, conversation_id="current")
        self.calls = []

    def propose(self, handler=None):
        def count(step):
            self.calls.append((step.index, step.payload["count"], step.previous))
            step.payload["count"] += 1
            step.progress(f"Processing {step.index + 1}")
            return (step.previous or 0) + step.payload["count"]

        plugins._activate(self.record, lambda record: self.api.job("count", handler or count))
        return self.api.propose("count", ["Start", "Finish"], {"count": 3})

    def invoke(self, *args, ok=True):
        out = io.StringIO()
        with redirect_stdout(out):
            code = command(list(args), {}, self.state)
        self.assertEqual(code, 0 if ok else 1, out.getvalue())
        return out.getvalue()

    def test_review_approval_and_resume_preserve_other_plan_items(self):
        self.todo.user_change(self.todo.view()[0], None, "add", item="Existing")
        key = self.propose()
        review = self.invoke("pending")
        for text in (key, "Start", "Finish", '"count":3', "sample@1.0", "[proposed]",
                     "owner: sample", "cost: unknown", f"/feedback wrong @job:{key}"):
            self.assertIn(text, review)
        self.invoke("resume", key, ok=False)
        self.assertFalse(busy(self.record))
        self.assertFalse(self.calls)
        self.assertEqual([row["text"] for row in self.todo.snapshot()], ["Existing"])
        self.invoke("approve", key)
        paused = self.invoke("jobs", key)
        self.assertRegex(paused, r"updated: \d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
        for text in ("Processing 1", "Start  [executed]", "Finish  [approved · next]",
                     f"/plugin resume {key}"):
            self.assertIn(text, paused)
        self.assertNotIn("verified", paused)
        self.assertTrue(busy(self.record))
        self.assertEqual([row["status"] for row in self.todo.snapshot()],
                         ["pending", "completed", "pending"])
        self.invoke("approve", key, ok=False)
        self.state = None  # resume from the CLI, outside the original chat
        self.invoke("resume", key)
        self.invoke("resume", key, ok=False)
        finished = self.invoke("jobs", key)
        self.assertIn("result: 8", finished)
        self.assertIn("Verify the result", finished)
        self.assertNotIn("/plugin resume", finished)
        self.assertFalse(busy(self.record))
        self.assertEqual(self.calls, [(0, 3, None), (1, 3, 4)])
        self.todo.bind_conversation("current")
        self.assertEqual([row["status"] for row in self.todo.snapshot()],
                         ["pending", "completed", "completed"])

    def test_feedback_after_completion_does_not_replay_the_job_or_copy_payload(self):
        from conch import feedback
        key = self.propose()
        self.invoke("approve", key)
        self.invoke("resume", key)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(feedback.command(f"wrong @job:{key} Check inventory first"), 0)
        path, = (self.root / "conch" / "feedback").glob("*/*.json")
        row = json.loads(path.read_text())
        self.assertEqual((row["stage"], row["target"]), ("completed", "job:" + key))
        self.assertEqual(row["plugin"]["digest"], self.record["digest"])
        self.assertNotIn("payload", path.read_text())
        self.assertEqual(self.calls, [(0, 3, None), (1, 3, 4)])

    def test_reject_revocation_stale_version_and_same_version_replacement(self):
        key = self.propose()
        with patch.dict(plugins._active, {}, clear=True):
            self.assertNotIn("/plugin approve", self.invoke("jobs", key))
            self.invoke("approve", key, ok=False)
        for change in (dict(version="1.1"), dict(digest="b" * 64)):
            with patch.dict(self.record, change):
                self.invoke("approve", key, ok=False)
        self.invoke("deny", key)
        self.invoke("approve", key, ok=False)
        self.assertFalse(self.calls)
        self.assertFalse(self.todo.snapshot())

    def test_changed_proposal_cannot_be_approved_by_old_id(self):
        key = self.propose()
        path = self.root / "conch" / "plugin-jobs" / f"{key}.json"
        data = json.loads(path.read_text())
        data["proposal"]["payload"]["count"] = 999
        path.write_text(json.dumps(data))
        self.assertIn("changed", self.invoke("approve", key, ok=False))
        self.assertFalse(self.calls)
        self.assertFalse(self.todo.snapshot())

    def test_resume_rejects_modified_checkpoint(self):
        key = self.propose()
        self.invoke("approve", key)
        path = self.root / "conch" / "plugin-jobs" / f"{key}.json"
        data = json.loads(path.read_text())
        data["previous"] = 100
        path.write_text(json.dumps(data))
        damaged = self.invoke("jobs", key)
        self.assertNotIn("/plugin resume", damaged)
        self.assertIn(f"/plugin deny {key}", damaged)
        self.assertIn("changed", self.invoke("resume", key, ok=False))
        self.assertEqual(self.calls, [(0, 3, None)])
        self.assertTrue(busy(self.record))
        self.invoke("deny", key)
        self.assertFalse(busy(self.record))

    def test_interrupted_step_cannot_be_replayed_and_can_be_retired(self):
        def interrupt(step):
            self.calls.append(step.index)
            raise KeyboardInterrupt

        key = self.propose(interrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.invoke("approve", key)
        interrupted = self.invoke("jobs", key)
        self.assertIn("outcome unknown", interrupted)
        self.assertIn(f"/plugin deny {key}", interrupted)
        self.assertNotIn("/plugin resume", interrupted)
        self.assertTrue(busy(self.record))
        self.invoke("approve", key, ok=False)
        self.invoke("resume", key, ok=False)
        self.invoke("deny", key)
        self.assertEqual(self.calls, [0])
        self.assertFalse(busy(self.record))
        self.assertEqual([row["status"] for row in self.todo.snapshot()], ["blocked"])

    def test_resume_respects_plan_edits_and_can_be_cancelled(self):
        key = self.propose()
        self.invoke("approve", key)
        generation, rows = self.todo.view()
        self.todo.user_change(generation, rows[-1], "edit", item="Changed by user")
        self.assertNotIn("/plugin resume", self.invoke("jobs", key))
        self.invoke("resume", key, ok=False)
        self.invoke("deny", key)
        self.invoke("resume", key, ok=False)
        self.assertEqual(self.calls, [(0, 3, None)])
        self.assertFalse(busy(self.record))
        self.assertEqual(self.todo.snapshot()[-1]["text"], "Changed by user")

    def test_running_job_is_exclusive_and_failure_is_not_retried(self):
        def broken(step):
            self.calls.append(step.id)
            self.assertTrue(busy(self.record))
            running = self.invoke("jobs", step.id)
            self.assertIn("Waiting for the runner", running)
            self.assertNotIn("/plugin deny", running)
            self.invoke("deny", step.id, ok=False)
            self.invoke("approve", step.id, ok=False)
            raise RuntimeError("private exception detail")

        key = self.propose(broken)
        message = self.invoke("approve", key, ok=False)
        self.assertNotIn("private exception detail", message)
        self.assertIn("RuntimeError", message)
        self.invoke("resume", key, ok=False)
        self.invoke("approve", key, ok=False)
        self.assertEqual(self.calls, [key])
        self.assertEqual(self.todo.snapshot()[0]["status"], "blocked")
        self.assertFalse(busy(self.record))

    def test_second_step_failure_keeps_checkpoint_and_explains_safe_recovery(self):
        def partial(step):
            self.calls.append(step.index)
            if step.index:
                raise RuntimeError("private detail")
            return {"created": 1}

        key = self.propose(partial)
        self.invoke("approve", key)
        failure = self.invoke("resume", key, ok=False)
        self.assertIn("partial effects", failure)
        self.assertIn(f"/feedback wrong @job:{key}", failure)
        detail = self.invoke("jobs", key)
        for text in ("Start  [executed]", "Finish  [failed]", 'checkpoint: {"created":1}',
                     "failed step not checkpointed", "only unfinished work"):
            self.assertIn(text, detail)
        for text in ("private detail", "/plugin resume", "/plugin approve", "verified"):
            self.assertNotIn(text, detail)
        self.assertEqual(self.calls, [0, 1])

    def test_example_copied_outside_checkout_survives_process_restart(self):
        source = Path(__file__).resolve().parents[1] / "examples" / "word-report"
        root = shutil.copytree(source, self.root / "independent-plugin")
        plugin_store.install(str(root), trust=True)
        shutil.rmtree(root)
        script = """
import sys
from conch import plugins, plugin_cli
if len(sys.argv) == 1:
    plugins.load_builtin_plugins()
    plugins.slash_handler('/word-report')('One two ONE', {})
else:
    sys.exit(plugin_cli.main(sys.argv[1:], config={}))
"""

        def launch(*args):
            return subprocess.check_output([sys.executable, "-B", "-c", script, *args],
                                           cwd=source.parents[1], text=True)

        key = re.search(r"[0-9a-f]{24}", launch()).group()
        self.assertIn("paused", launch("approve", key))
        with self.assertRaisesRegex(ValueError, "active jobs"):
            plugin_store.uninstall("word-report")
        self.assertIn("completed", launch("resume", key))
        plugin_store.uninstall("word-report")
        summary = launch("jobs", key)
        result = json.loads(summary.split("result: ")[1])
        self.assertEqual(result, {"total": 3, "unique": 2,
                                  "top": [{"word": "one", "count": 2},
                                          {"word": "two", "count": 1}]})
