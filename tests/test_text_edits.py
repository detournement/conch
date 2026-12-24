"""End-to-end edit selectors, native patch formats and transaction boundaries."""

import contextlib
import io
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from conch.filetools import FileToolsClient, patch_requires_write
from conch.policy import PolicyRegistry
from conch.repomap import syntax_tree
from conch.tooling import LocalShellPolicy, PermissionState


class TestTextEdits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "work"
        self.root.mkdir()
        self.files = FileToolsClient(permissions=PermissionState(permission_mode="yolo"))
        self.files.set_cwd(self.root)
        self.files.set_policy(LocalShellPolicy(interactive=False))
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def seed(self, name, data=b"old\n", *, read=True):
        path = self.root / name
        path.write_bytes(data)
        if read:
            self.read(name)
        return path

    def read(self, name, **kwargs):
        result = self.files.call_tool("read_file", {"path": name, **kwargs})
        self.assertFalse(result.get("isError"), result)
        return result["content"][0]["text"]

    def edit(self, error=False, **kwargs):
        result = self.files.call_tool("edit_file", kwargs)
        self.assertEqual(bool(result.get("isError")), error, result)
        if error:
            self.assertNotIn("changed_paths", result)
        return result

    def test_hashline_range_and_later_edit_use_original_line_numbers(self):
        path = self.seed("a", b"\xef\xbb\xbf1\r\n2\r\n3\r\n4", read=False)
        rows = self.read("a", hashline=True).splitlines()
        first, second, _, fourth = [row.split("\t")[0] for row in rows]
        result = self.edit(edits=[
            {"path": "a", "anchor": first, "end_anchor": second, "new_string": "one"},
            {"path": "a", "anchor": fourth, "new_string": "four\nfive"},
        ])
        self.assertEqual(path.read_bytes(), b"\xef\xbb\xbfone\r\n3\r\nfour\r\nfive")
        self.assertEqual(result["changed_path"], str(path))
        self.assertEqual(result["changed_paths"], [str(path)])
        self.edit(path="a", anchor=first, new_string="old", error=True)
        self.assertTrue(path.read_bytes().startswith(b"\xef\xbb\xbfone"))

    def test_stale_anchor_after_reread_and_overlapping_edits(self):
        path = self.seed("a", b"first\nold\n", read=False)
        old = self.read("a", hashline=True, offset=2).split("\t")[0]
        path.write_bytes(b"first\nnew\n")
        current = self.read("a", hashline=True, offset=2).split("\t")[0]
        self.edit(path="a", anchor=old, new_string="stale", error=True)
        self.edit(edits=[{"path": "a", "anchor": current, "new_string": "other"},
                         {"path": "a", "old_string": "new", "new_string": "again"}], error=True)
        self.assertEqual(path.read_bytes(), b"first\nnew\n")

    def test_python_declaration_ambiguity_utf8_and_syntax_validation(self):
        source = "class A:\r\n    def f(self): return 'é'  # keep\r\nclass B:\r\n    def f(self): pass\r\n"
        path = self.seed("a.py", source.encode())
        self.edit(path="a.py", symbol="f", new_string="def f(self): pass", error=True)
        self.edit(path="a.py", symbol="f", line=2, new_string="def f(:", error=True)
        self.assertEqual(path.read_bytes(), source.encode())
        self.edit(path="a.py", symbol="f", line=2, new_string="def f(self):\n        return 1")
        self.assertEqual(path.read_bytes(), source.replace(" return 'é'", "\r\n        return 1").encode())

    def test_typescript_declaration_keeps_export_and_rejects_parse_error(self):
        if syntax_tree(".ts", b"") is None:
            self.skipTest("optional TypeScript grammar not installed")
        path = self.seed("a.ts", b"export function f() { return 0; }\n")
        self.edit(path="a.ts", symbol="f", new_string="function f( {", error=True)
        self.edit(path="a.ts", symbol="f", new_string="function f() { return 1; }")
        self.assertEqual(path.read_bytes(), b"export function f() { return 1; }\n")

    def test_unified_diff_strict_coordinates_crlf_and_eof(self):
        path = self.seed("a", b"one\r\ntwo\r\nthree")
        patch = ("diff --git a/a b/a\nindex abc..def 100644\n--- a/a\n+++ b/a\n"
                 "@@ -1 +1,2 @@\n-one\n+first\n+extra\n@@ -3 +4 @@\n-three\n"
                 "\\ No newline at end of file\n+last\n\\ No newline at end of file\n")
        self.assertFalse(patch_requires_write(patch))
        for invalid in (patch.replace("+4 @@", "+3 @@"), patch.replace("-three", "-stale"),
                        patch.replace("+1,2", "+1,3"), patch + "invalid\n"):
            self.edit(patch=invalid, error=True)
            self.assertEqual(path.read_bytes(), b"one\r\ntwo\r\nthree")
        self.edit(patch=patch)
        self.assertEqual(path.read_bytes(), b"first\r\nextra\r\ntwo\r\nlast")

    def test_apply_patch_context_and_new_files(self):
        path = self.seed("a", b"old\nsection\nold\n")
        patch = ("*** Begin Patch\n*** Update File: a\n@@\n-old\n+new\n"
                 "*** Add File: sub/b\n+created\n*** End Patch")
        self.assertTrue(patch_requires_write(patch))
        self.edit(patch=patch, error=True)
        self.assertFalse((self.root / "sub").exists())
        self.edit(patch=patch.replace("@@", "@@ section"))
        self.assertEqual(path.read_bytes(), b"old\nsection\nnew\n")
        self.assertEqual((self.root / "sub/b").read_bytes(), b"created\n")
        self.edit(path="sub/b", old_string="created", new_string="remembered")
        addition = "--- /dev/null\n+++ b/c\n@@ -0,0 +1 @@\n+content\n"
        self.assertTrue(patch_requires_write(addition))
        self.edit(patch=addition)
        self.edit(patch=addition.replace("content", "clobber"), error=True)
        self.assertEqual((self.root / "c").read_bytes(), b"content\n")

    def test_nested_paths_cannot_escape_or_hide_behind_a_decoy(self):
        path = self.seed("actual")
        (self.root / "link").symlink_to(path)
        for name in ("../actual", "link", ".git/config", str(path), "sub/../actual"):
            self.edit(edits=[{"path": name, "old_string": "old", "new_string": "bad"}], error=True)
            self.edit(patch=f"*** Begin Patch\n*** Add File: {name}\n+bad\n*** End Patch", error=True)
        self.edit(path="decoy", patch="--- actual\n+++ actual\n@@ -1 +1 @@\n-old\n+bad", error=True)
        self.edit(path="decoy", edits=[{"path": "actual", "old_string": "old", "new_string": "bad"}], error=True)
        self.edit(patch="*** Begin Patch\n*** Delete File: actual\n*** End Patch", error=True)
        self.assertFalse((self.root / ".git").exists())
        self.assertEqual(path.read_bytes(), b"old\n")

    def test_all_files_need_read_and_policy_before_any_prompt(self):
        first, second = self.seed("a"), self.seed("b", read=False)
        changes = [(path, "old\n", "new\n") for path in (first, second)]
        self.files.bind_permissions(PermissionState())
        self.files.set_policy(LocalShellPolicy(interactive=True, input_fn=lambda _: self.fail("prompted")))
        self.assertTrue(self.files.apply_edits(changes).get("isError"))
        self.read("b")
        registry = PolicyRegistry()
        registry.register("no b or creates", lambda _, p: p["arguments"]["path"] != str(second)
                          and p["tool"] != "write_file")
        with mock.patch("conch.policy.REQUIRED_POLICY", registry):
            self.assertTrue(self.files.apply_edits(changes).get("isError"))
            self.edit(patch="*** Begin Patch\n*** Add File: c\n+created\n*** End Patch", error=True)
        self.assertEqual(first.read_bytes(), b"old\n")
        self.assertFalse((self.root / "c").exists())

    def test_effective_path_hook_cannot_be_bypassed_by_batch(self):
        first, second = self.seed("a"), self.seed("b")
        self.files.configure({"hook_pre_tool_use": "gate"})
        for response in ((False, "denied"), (True, '{"path":"other"}')):
            with mock.patch("conch.tooling.run_hook", side_effect=[(True, ""), response]) as gate:
                self.edit(error=True, edits=[{"path": name, "old_string": "old", "new_string": "new"}
                                             for name in ("a", "b")])
                self.assertEqual(gate.call_args.args[1]["arguments"]["path"], str(second))
            self.assertEqual(first.read_bytes(), b"old\n")
            self.assertEqual(second.read_bytes(), b"old\n")

    def test_last_decline_or_retarget_leaves_all_untouched(self):
        first, second = self.seed("a"), self.seed("b")
        changes = [(path, "old\n", "new\n") for path in (first, second)]
        self.files.bind_permissions(PermissionState())
        answers = iter(("y", "n", ""))
        self.files.set_policy(LocalShellPolicy(interactive=True, input_fn=lambda _: next(answers)))
        self.assertTrue(self.files.apply_edits(changes).get("isError"))
        self.assertEqual(first.read_bytes(), b"old\n")
        self.assertEqual(second.read_bytes(), b"old\n")

        def retarget(_):
            second.unlink()
            second.symlink_to(first)

        self.files.set_before_run(retarget)
        self.files.bind_permissions(PermissionState(permission_mode="yolo"))
        with mock.patch("conch.filetools._atomic_write") as write:
            self.assertTrue(self.files.apply_edits(changes).get("isError"))
            write.assert_not_called()
        self.assertEqual(first.read_bytes(), b"old\n")

    def test_rollback_never_overwrites_an_intervening_change(self):
        first, second = self.seed("a"), self.seed("b")
        replace = os.replace

        def concurrent_edit(src, dst):
            if str(dst) == str(second):
                first.write_bytes(b"other writer\n")
                raise OSError("disk full")
            replace(src, dst)

        with mock.patch("conch.filetools.os.replace", side_effect=concurrent_edit):
            result = self.files.apply_edits([(path, "old\n", "new\n") for path in (first, second)])
        self.assertTrue(result["isError"])
        self.assertIn("Incomplete rollback", result["content"][0]["text"])
        self.assertEqual(first.read_bytes(), b"other writer\n")
        self.assertEqual(second.read_bytes(), b"old\n")

    def test_transaction_rolls_back_contents_modes_and_created_parents(self):
        first, second = self.seed("a"), self.seed("b")
        first.chmod(0o750)
        patch = ("*** Begin Patch\n*** Add File: sub/created\n+created\n"
                 "*** Update File: a\n@@\n-old\n+new\n*** Update File: b\n@@\n-old\n+new\n*** End Patch")
        replace = os.replace

        def fail_last(src, dst):
            if str(dst) == str(second):
                raise OSError("disk full")
            replace(src, dst)

        with mock.patch("conch.filetools.os.replace", side_effect=fail_last):
            result = self.edit(patch=patch, error=True)
        self.assertIn("rolled back", result["content"][0]["text"])
        self.assertEqual(set(self.root.iterdir()), {first, second})
        self.assertEqual(first.read_bytes(), b"old\n")
        self.assertEqual(second.read_bytes(), b"old\n")
        self.assertEqual(stat.S_IMODE(first.stat().st_mode), 0o750)
        snapshots = []
        self.files.set_before_run(snapshots.append)
        result = self.files.apply_edits([(path, "old\n", "new\n") for path in (first, second)])
        self.assertEqual(result["changed_paths"], [str(first), str(second)])
        self.assertNotIn("changed_path", result)
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(first.read_bytes(), b"new\n")
        self.assertEqual(second.read_bytes(), b"new\n")
