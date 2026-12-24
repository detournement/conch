"""Bounded tool results are paged as text, never re-read from their source."""

import re
import unittest

from conch.result_store import CAPTURE_CHARS, ResultStore
from conch.runtime import truncate_middle


def _ref(text):
    return re.search(r"read_result id=([a-f0-9]+)", text).group(1)


def _page(store, ref, **kwargs):
    result = store.call_tool("read_result", {"id": ref, **kwargs})
    if result.get("isError"):
        raise AssertionError(result)
    body = result["content"][0]["text"].strip()
    header, rest = body.split("\n", 1)
    return header, rest.rsplit("\n", 1)[0]


class TestResultStore(unittest.TestCase):
    def setUp(self):
        self.store = ResultStore(max_items=2)
        self.addCleanup(self.store.close)

    def test_oversized_output_round_trips_whitespace_and_unicode(self):
        original = "  \tfirst\n" + "æ\n \t" * 600 + "last  \n"
        preview = self.store.bound("local_shell", original, 256)
        self.assertLessEqual(len(preview), 256)
        self.assertIn("first", preview)
        self.assertIn("last", preview)
        ref = _ref(preview)
        self.store.set_result_budget(256)
        offset, chunks = 0, []
        while offset < len(original):
            header, chunk = _page(self.store, ref, offset=offset, limit=500)
            self.assertTrue(chunk)
            self.assertLess(len(chunk), 256)
            chunks.append(chunk)
            offset += len(chunk)
            if offset < len(original):
                self.assertIn(f"next={offset}", header)
        self.assertEqual("".join(chunks), original)

    def test_only_identical_live_read_results_are_replaced(self):
        original = "1\tline\n" * 80
        self.assertEqual(self.store.bound("read_file", original, 800), original)
        repeated = self.store.bound("read_file", original, 800)
        self.assertLess(len(repeated), len(original))
        ref = _ref(repeated)
        self.assertEqual(_page(self.store, ref)[1], original)
        self.assertEqual(self.store.bound("local_shell", original, 800), original)
        changed = original.replace("line", "edit")
        self.assertEqual(self.store.bound("read_file", changed, 800), changed)
        self.store.bound("read_file", "unused" * 80, 800)
        self.assertTrue(self.store.call_tool("read_result", {"id": ref})["isError"])
        self.assertEqual(self.store.bound("read_file", original, 800), original)

    def test_policy_failure_is_not_a_successful_duplicate_read(self):
        denial = "Denied by required policy: " + "reason " * 30
        for _ in range(2):
            self.assertEqual(self.store.bound("read_file", denial, 512), denial)

    def test_refs_are_session_local_and_released_on_close(self):
        text = "output" * 300
        preview = self.store.bound("grep", text, 160)
        ref = _ref(preview)
        for other in (self.store.fork(), self.store.remote_variant()):
            self.addCleanup(other.close)
            self.assertNotEqual(_ref(other.bound("grep", text, 160)), ref)
            self.assertTrue(other.call_tool("read_result", {"id": ref})["isError"])
        self.store.close()
        self.assertTrue(self.store.call_tool("read_result", {"id": ref})["isError"])
        self.assertEqual(self.store.bound("grep", text, 160), truncate_middle(text, 160))

    def test_redaction_precedes_preview_and_paging(self):
        value = "synthetic-value-42"
        token = "kD8fmQ2xLp0vRahZ7TgWc4Ns1Ey6Jb3USynthFix"
        original = f"password: {value}\n" + "x" * 10000 + f"\ndeploy token for staging: {token}"
        preview = self.store.bound("local_shell", original, 300)
        _, stored = _page(self.store, _ref(preview), limit=16384)
        for text in (preview, stored):
            self.assertIn("[credential redacted]", text)
            self.assertNotIn(value, text)
            self.assertNotIn(token, text)
        pem = "-----BEGIN PRIVATE KEY-----\n" + "private body\n" * 100
        self.assertNotIn("private body", self.store.bound("grep", pem, 160))
        already_scrubbed = "[credential redacted]\n" + "private body\n" * 100
        already_scrubbed += "[conch redacted credential-shaped values: private_key_block]"
        self.assertNotIn("private body", self.store.bound("read_file", already_scrubbed, 160))

    def test_fallback_never_advertises_an_unavailable_snapshot(self):
        text = "content" * 100
        tiny = ResultStore(max_bytes=100)
        self.addCleanup(tiny.close)
        self.assertEqual(tiny.bound("grep", text, 100), truncate_middle(text, 100))
        huge = "x" * (CAPTURE_CHARS + 1)
        self.assertEqual(self.store.bound("grep", huge, 100), truncate_middle(huge, 100))
        self.assertEqual(self.store.bound("grep", text, 3), "con")
        self.assertEqual(self.store.bound("read_result", text, 150), truncate_middle(text, 150))

    def test_paging_rejects_invalid_arguments(self):
        ref = _ref(self.store.bound("grep", "a" * 300, 120))
        for args in ({"id": "../invalid"}, {"id": []}, {"limit": 0}, {"limit": True},
                     {"offset": -1}, {"offset": 300}, {"offset": "0"}):
            result = self.store.call_tool("read_result", {"id": ref, **args})
            self.assertTrue(result["isError"])
