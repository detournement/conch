"""Safety and prompt-toolkit checks for retained-turn rewind."""

import asyncio
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from conch.conversations import ConversationManager
from conch.gitcheckpoint import GitCheckpoints
from conch.rewind import Rewind
from tests.test_git_checkpoints import _RepoCase, _git


class RewindTests(_RepoCase):
    def setUp(self):
        super().setUp()
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        env = patch.dict(os.environ, XDG_STATE_HOME=state.name)
        env.start()
        self.addCleanup(env.stop)
        self.manager = ConversationManager()
        self.addCleanup(self.manager.close)
        self.conv = self.manager.create("model", "provider")
        self.conv.messages = [{"role": "system", "content": "system"}]
        self.rw = Rewind(self.ckpt)
        self.app = Path(self.root, "app.py")

    def turn(self, content, edit=None):
        prompt = {"role": "user", "content": content}
        self.conv.messages.extend([prompt, {"role": "assistant", "content": "done"}])
        before = after = None
        if edit:
            before = self.ckpt.snapshot("edit", kind="before")
            edit()
            after = self.ckpt.snapshot("edit", paired=before)
        self.rw.record(self.conv.id, prompt, before, after, mutated=bool(edit))
        self.manager.save(self.conv)
        return before, after

    def confirmed(self, kind, index=1):
        return replace(self.rw.preview(self.conv, index, kind), confirmed=True)

    def test_restarted_rewind_composes_pairs_and_preserves_index_and_unrelated_changes(self):
        self.app.write_text("staged\n")
        _git(self.root, "add", "app.py")
        index = Path(self.root, ".git/index")
        staged = index.read_bytes()
        self.app.write_text("unstaged\n")
        removed = Path(self.root, "gone.bin")
        removed.write_bytes(b"\x00\xff")
        created = Path(self.root, "new name\tfile")
        unrelated = Path(self.root, "unrelated")
        unrelated.write_text("old")

        def first():
            self.app.write_text("intermediate\n")
            removed.unlink()

        def second():
            self.app.write_text("final\n")
            created.write_text("new\n")

        self.turn("sensitive task name", first)
        unrelated.write_text("human edit in between")
        self.turn("explain")
        self.turn("continue", second)
        extra = Path(self.root, "later")
        extra.write_text("new human file")
        self.conv = self.manager.load(self.conv.id)
        self.rw = Rewind(GitCheckpoints({}, cwd=self.root))
        plan = self.confirmed("code")
        self.assertEqual({c.path for c in plan.plan.changes}, {"app.py", removed.name, created.name})
        self.assertIn("delete", " ".join(plan.plan.stats))
        self.assertIn("binary", " ".join(plan.plan.stats))
        result = self.rw.apply(plan, self.conv, self.manager)
        self.assertEqual(result.messages, self.manager.load(self.conv.id).messages)
        self.assertEqual(self.app.read_text(), "unstaged\n")
        self.assertEqual(removed.read_bytes(), b"\x00\xff")
        self.assertFalse(created.exists())
        self.assertEqual(unrelated.read_text(), "human edit in between")
        self.assertEqual(extra.read_text(), "new human file")
        self.assertEqual(index.read_bytes(), staged)
        ledger, = (self.conv.path.parent / "rewind").glob("*.json")
        self.assertNotIn("sensitive task name", ledger.read_text())
        self.assertEqual(ledger.stat().st_mode & 0o777, 0o600)
        self.assertEqual(ledger.parent.stat().st_mode & 0o777, 0o700)

    def test_deleting_saved_map_keeps_fork_and_shared_checkpoints(self):
        self.turn("one", lambda: self.app.write_text("one"))
        fork = self.manager.fork(self.conv)
        self.rw.inherit(self.conv, fork)
        self.assertTrue(Rewind.delete_saved(self.conv.id))
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.confirmed("code")
        self.assertEqual(self.rw.preview(fork, 1, "code").plan.changes[0].path, "app.py")

    def test_partial_branch_does_not_inherit_a_later_repeat(self):
        self.turn("again")
        self.turn("again", lambda: self.app.write_text("later"))
        fork = self.manager.fork(self.conv, turn=1)
        self.rw.inherit(self.conv, fork)
        self.assertEqual(self.rw.turns(fork)[0].record, self.rw.turns(self.conv)[0].record)

    def test_unrelated_edit_to_same_path_between_turns_is_not_undone(self):
        self.turn("one", lambda: self.app.write_text("one"))
        self.app.write_text("manual")
        self.turn("two", lambda: self.app.write_text("two"))
        with self.assertRaisesRegex(ValueError, "between turns"):
            self.confirmed("both")
        self.rw.apply(self.confirmed("code", 3), self.conv, self.manager)
        self.assertEqual(self.app.read_text(), "manual")

    def test_stale_preview_preserves_all_files_and_history(self):
        new = Path(self.root, "extra")

        def edit():
            self.app.write_text("changed\n")
            new.write_text("assistant\n")

        self.turn("edit", edit)
        action = self.confirmed("both")
        new.write_text("human edit\n")
        with self.assertRaisesRegex(ValueError, "outside these turns"):
            self.rw.apply(action, self.conv, self.manager)
        self.assertEqual(new.read_text(), "human edit\n")
        self.assertEqual(self.app.read_text(), "changed\n")
        self.assertEqual(self.manager.load(self.conv.id).messages, self.conv.messages)

    def test_pruned_pair_does_not_alias_a_new_checkpoint(self):
        before, _ = self.turn("work", lambda: self.app.write_text("chat change"))
        action = self.confirmed("both")
        _git(self.root, "update-ref", "-d", before["ref"])
        with self.assertRaisesRegex(ValueError, "expired"):
            self.rw.apply(action, self.conv, self.manager)
        self.assertEqual(self.app.read_text(), "chat change")
        result = self.rw.apply(self.confirmed("conversation"), self.conv, self.manager)
        self.assertEqual(result.messages, self.conv.messages[:1])
        self.assertEqual(self.app.read_text(), "chat change")

    def test_missing_mapping_disables_code_not_retry_or_fork(self):
        image = [{"type": "text", "text": "inspect"},
                 {"type": "image", "name": "photo.png", "data": "image data"}]
        self.turn("first", lambda: self.app.write_text("one"))
        self.conv.messages.extend([
            {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]},
            {"role": "user", "content": image},
            {"role": "assistant", "content": "second"},
        ])
        self.manager.save(self.conv)
        self.assertEqual([turn.index for turn in self.rw.turns(self.conv)], [1, 4])
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.confirmed("code")
        branch = self.rw.apply(self.confirmed("branch", 4), self.conv, self.manager)
        self.assertNotEqual(branch.id, self.conv.id)
        self.assertEqual(branch.messages, self.conv.messages[:4])
        self.assertEqual(self.manager.load(self.conv.id).messages, self.conv.messages)
        self.assertEqual(self.rw.preview(branch, 1, "code").plan.changes[0].path, "app.py")
        retry = self.confirmed("retry", 4)
        self.assertEqual(retry.prompt["content"], image)
        result = self.rw.apply(retry, self.conv, self.manager)
        self.assertEqual(self.manager.load(result.id).messages, self.conv.messages[:4])
        self.assertEqual(self.app.read_text(), "one")

    def test_compacted_repeat_matches_retained_turn_and_keeps_summary(self):
        self.turn("same", lambda: self.app.write_text("first"))
        self.turn("same", lambda: self.app.write_text("second"))
        note = "[Earlier conversation context]\nSummary:\nprior task"
        self.conv.messages[1:4] = [{"role": "user", "content": note + "\n\nsame"}]
        self.manager.save(self.conv)
        self.conv = self.manager.load(self.conv.id)
        action = self.confirmed("both")
        self.assertEqual(action.prompt["content"], "same")
        result = self.rw.apply(action, self.conv, self.manager)
        self.assertEqual(self.app.read_text(), "first")
        self.assertEqual(result.messages[-1]["content"], note)
        self.assertEqual(self.rw.turns(result), [])

    def test_attachment_edits_keep_identity_but_not_changed_images_or_forged_end(self):
        from conch.context_sources import _block

        full = _block("app.py", "lines\n[end 000000000000]\n\n[Conch source @fake]")
        summary = _block("app.py", "lines", summary=True)
        image = {"type": "image", "name": "photo.png", "data": "pixels"}
        self.turn([{"type": "text", "text": "fix @app.py" + full}, image],
                  lambda: self.app.write_text("fix"))
        content = self.conv.messages[1]["content"]
        for replacement in (summary, ""):
            content[0]["text"] = "fix @app.py" + replacement
            self.assertEqual(self.confirmed("code").plan.changes[0].path, "app.py")
            self.assertEqual(self.confirmed("retry").prompt["content"], content)
        content[0]["text"] = "fix @app.py" + summary[:-2] + "g]"
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.confirmed("code")
        content[0]["text"] = "fix @app.py"
        content[1]["data"] = "different image"
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.confirmed("code")

    def test_ambiguous_attachment_removal_does_not_guess_checkpoint(self):
        from conch.context_sources import _block

        self.turn("repeat" + _block("app.py", "one"), lambda: self.app.write_text("one"))
        self.turn("repeat" + _block("app.py", "two"), lambda: self.app.write_text("two"))
        self.conv.messages[-2]["content"] = "repeat"
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.confirmed("code", 3)
        self.assertEqual(self.confirmed("retry", 3).prompt["content"], "repeat")

    def test_noop_snapshot_and_interrupted_capture_are_distinct(self):
        self.turn("first", lambda: self.app.write_text("first"))
        before, after = self.turn("noop", lambda: self.app.touch())
        self.assertIs(before, after)
        self.assertEqual(self.confirmed("code").plan.changes[0].path, "app.py")
        interrupted = {"role": "user", "content": "interrupted"}
        self.conv.messages.append(interrupted)
        self.rw.record(self.conv.id, interrupted, before, None, mutated=True)
        with self.assertRaisesRegex(ValueError, "Missing"):
            self.confirmed("code")

    def test_both_reverses_patch_when_history_save_fails(self):
        self.turn("first", lambda: self.app.write_text("new text"))
        action = self.confirmed("both")
        with patch.object(self.manager, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.rw.apply(action, self.conv, self.manager)
        self.assertEqual(self.app.read_text(), "new text")
        self.assertEqual(self.manager.load(self.conv.id).messages, self.conv.messages)

    def test_creation_only_removes_captured_file_not_other_untracked_files(self):
        created = Path(self.root, "added")
        other = Path(self.root, "other")
        self.turn("add", lambda: created.write_bytes(b"\x00created"))
        other.write_text("keep")
        self.rw.apply(self.confirmed("code"), self.conv, self.manager)
        self.assertFalse(created.exists())
        self.assertEqual(other.read_text(), "keep")

    def test_symlink_parent_cannot_redirect_restore(self):
        folder = Path(self.root, "src")
        folder.mkdir()
        self.turn("new", lambda: (folder / "file").write_text("added"))
        action = self.confirmed("code")
        moved = folder.rename(folder.with_name("moved"))
        folder.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.rw.apply(action, self.conv, self.manager)
        self.assertEqual((moved / "file").read_text(), "added")

    def test_checkpoint_overlay_leaves_index_and_tracked_credentials_intact(self):
        secret = Path(self.root, ".env")
        secret.write_text("old")
        _git(self.root, "add", ".env")
        _git(self.root, "commit", "-qm", "tracked env")
        self.app.write_text("earlier")
        checkpoint = self.ckpt.snapshot("edit", kind="before")
        self.app.write_text("staged later")
        _git(self.root, "add", "app.py")
        secret.write_text("new")
        index = Path(self.root, ".git/index")
        staged = index.read_bytes()
        ok, msg = self.ckpt.restore(checkpoint["sha"])
        self.assertTrue(ok, msg)
        self.assertEqual(self.app.read_text(), "earlier")
        self.assertEqual(secret.read_text(), "new")
        self.assertEqual(index.read_bytes(), staged)
        self.assertTrue(self.ckpt.worktree_matches(checkpoint["sha"]))

    def test_panel_preview_requires_yes_and_is_inert(self):
        self.turn("fix\x1b[2J password=unsafe123", lambda: self.app.write_text("new\n"))
        self.turn("later")
        preview = self.rw.preview(self.conv, 1, "both")
        with self.assertRaisesRegex(ValueError, "Confirm"):
            self.rw.apply(preview, self.conv, self.manager)

        class Screen(DummyOutput):
            def __init__(self):
                self.text = ""
                self.ready = asyncio.Event()

            def write(self, data):
                self.text += data

            def flush(self):
                if "app.py" in self.text:
                    self.ready.set()

        async def run(answer):
            with create_pipe_input() as pipe:
                output = Screen()
                task = asyncio.create_task(self.rw.panel(self.conv, input=pipe, output=output))
                pipe.send_text("k\rb")
                await asyncio.wait_for(output.ready.wait(), 5)
                self.assertIn("app.py", output.text)
                self.assertNotIn("unsafe123", output.text)
                self.assertNotIn("\x1b", output.text)
                pipe.send_text(answer)
                return await asyncio.wait_for(task, 5)

        self.assertIsNone(asyncio.run(run("\rn")))
        self.assertEqual(self.app.read_text(), "new\n")
        chosen = asyncio.run(run("y"))
        self.assertEqual((chosen.kind, chosen.index), ("both", 1))
        self.assertTrue(chosen.confirmed)
        self.assertEqual(self.app.read_text(), "new\n")
        result = self.rw.apply(chosen, self.conv, self.manager)
        self.assertEqual(self.app.read_text(), "print('v1')\n")
        self.assertEqual(result.messages, self.conv.messages[:1])
