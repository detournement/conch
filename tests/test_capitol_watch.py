"""What /capitol watch and /capitol card print."""

import contextlib
import io
import tempfile
import unittest
from unittest.mock import patch

from conch.capitol import commands


class TestWatch(unittest.TestCase):
    def watch(self, events):
        class Runtime:
            def watch_run(self, _run, since_sequence=0):
                return iter(events)

            def run_status(self, _run):
                return {"error_message": "ran out of room"}

        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
                "os.environ", {"XDG_STATE_HOME": tmp}
        ), contextlib.redirect_stdout(out):
            commands._cmd_watch(Runtime(), ["r"], {})
        return out.getvalue()

    def final(self, state):
        return {"event_type": "_final_status", "data": {"state": state}}

    def test_failure_is_red_and_explained(self):
        for state in ("TASK_STATE_FAILED", "failed", "TASK_STATE_REJECTED"):
            out = self.watch([self.final(state)])
            self.assertIn("ran out of room", out)
            self.assertIn("\033[1;31mrun r ended", out)

    def test_other_endings(self):
        self.assertIn("\033[1;32mrun",
                      self.watch([self.final("TASK_STATE_COMPLETED")]))
        self.assertIn("\033[1;33mrun",
                      self.watch([self.final("TASK_STATE_CANCELED")]))

    def test_thinking_is_one_line_and_unknown_events_are_named(self):
        out = self.watch(
            [{"event_type": "node.thinking", "sequence": i}
             for i in range(2000)]
            + [{"event_type": "unknown", "legacy_type": "run_dequeued",
                "sequence": 2001,
                "data": {"extra": {"message": "Dequeued workflow"}}}])
        self.assertEqual(out.count("thinking"), 1)
        self.assertIn("2,000", out)
        self.assertIn("run_dequeued", out)
        self.assertIn("Dequeued workflow", out)
        self.assertNotIn("unknown  ", out)


class TestCard(unittest.TestCase):
    def test_long_flag_names_keep_a_space(self):
        class Runtime:
            def discover(self, refresh=False):
                return {"name": "Agent"}

            def skill_ids(self):
                return frozenset()

            def capability_flags(self):
                return {"push_notifications": False, "streaming": True}

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            commands._cmd_card(Runtime(), [])
        self.assertIn("push_notifications: False", out.getvalue())


if __name__ == "__main__":
    unittest.main()
