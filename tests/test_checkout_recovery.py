"""Checkout publication and standalone recovery against disposable repositories."""
import contextlib
import io
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from conch.checkout_recovery import checkout, helper_path, rollback
from conch.update import UpdateError
from tests import test_update


@unittest.skipUnless(test_update.GIT, "Git is required")
class CheckoutRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.repo = repo = test_update.UpdateCheckoutTests()
        self.addCleanup(repo.doCleanups)
        repo.setUp()
        self.root = repo.consumer
        self.output = io.StringIO()
        capture = contextlib.redirect_stdout(self.output)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)

    def dirty(self):
        self.repo.existing_stash()
        self.repo.dirty_work()
        self.repo.write(".hidden", "untracked secret canary")
        (self.root / "link").symlink_to(".hidden")
        return self.repo.state()

    def standalone(self):
        path = helper_path(self.root)
        self.assertTrue(path.is_absolute())
        self.assertFalse(path.stat().st_mode & 0o077)
        result = subprocess.run([sys.executable, "-I", str(path)], cwd=self.repo.root,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_check_reports_plan_without_journaling_or_touching_work(self):
        self.repo.publish()
        before = self.dirty()
        with checkout(self.root, check=True) as changed:
            self.assertFalse(changed)
        self.assertIn("plan: fast-forward", self.output.getvalue())
        self.assertEqual(before, self.repo.state())
        self.assertFalse((self.root / ".git/conch-checkout").exists())

    def test_no_incoming_commits_preserves_work_and_does_not_offer_rollback(self):
        before = self.dirty()
        with checkout(self.root) as changed:
            self.assertFalse(changed)
        self.assertEqual(before, self.repo.state())
        self.assertNotIn("rollback:", self.output.getvalue())

    def test_body_failure_restores_merge_and_dirty_work(self):
        _, local, upstream = self.repo.divergence()
        before = self.dirty()
        with self.assertRaisesRegex(ValueError, "verification"):
            with checkout(self.root) as changed:
                self.assertTrue(changed)
                self.repo.assert_integrated_files()
                self.assertEqual(self.repo.out("rev-parse", "HEAD^1"), local)
                self.assertEqual(self.repo.out("rev-parse", "HEAD^2"), upstream)
                self.assertEqual(self.repo.stashes(), before["stashes"])
                raise ValueError("verification failed")
        self.assertEqual(before, self.repo.state())
        self.assertTrue((self.root / "link").is_symlink())
        self.repo.assert_no_operation()

    def test_ctrl_c_reverses_rebase_and_restores_local_commit_ids(self):
        _, _, upstream = self.repo.divergence()
        before = self.dirty()
        with self.assertRaises(KeyboardInterrupt):
            with checkout(self.root, "rebase"):
                self.assertEqual(self.repo.out("rev-parse", "HEAD~2"), upstream)
                self.repo.assert_integrated_files()
                raise KeyboardInterrupt
        self.assertEqual(before, self.repo.state())
        rollback(self.root)
        self.assertEqual(before, self.repo.state())

    def test_staged_binary_rename_and_untracked_replacement_survive_update(self):
        self.repo.publish()
        self.repo.git("mv", "scratch.txt", "moved")
        self.repo.write("scratch.txt", "untracked replacement\n")
        moved = self.root / "moved"
        moved.write_bytes(b"staged\x00data")
        self.repo.git("add", "moved")
        moved.write_bytes(b"local\x00data")
        before = self.repo.state()
        with checkout(self.root):
            self.assertEqual(self.repo.out("diff", "--cached", "--binary"), before["staged"])
            self.assertEqual(self.repo.out("diff", "--binary"), before["unstaged"])
            self.assertEqual((self.root / "scratch.txt").read_text(), "untracked replacement\n")
        rollback(self.root)
        self.assertEqual(self.repo.state(), before)

    def test_rebase_conflict_only_touches_disposable_checkout(self):
        self.repo.commit("shared.txt", "local\n", "local")
        self.repo.publish("shared.txt", "upstream\n")
        before = self.dirty()
        with self.assertRaises(UpdateError):
            with checkout(self.root, "rebase"):
                self.fail("must not activate")
        self.assertEqual(self.repo.state(), before)
        self.repo.assert_no_operation()

    def test_update_cannot_overlap_another_update_or_rollback(self):
        upstream = self.repo.publish()
        with checkout(self.root):
            with self.assertRaisesRegex(UpdateError, "Another checkout"):
                with checkout(self.root):
                    self.fail("nested update")
            with self.assertRaisesRegex(UpdateError, "Another checkout"):
                rollback(self.root)
        self.assertEqual(self.repo.out("rev-parse", "HEAD"), upstream)

    def test_success_then_standalone_rollback_twice(self):
        target = self.repo.publish("new source/added", "upstream\n")
        before = self.dirty()
        with checkout(self.root) as changed:
            self.assertTrue(changed)
        self.assertEqual(self.repo.out("rev-parse", "HEAD"), target)
        self.assertEqual(self.repo.stashes(), before["stashes"])
        self.assertEqual(self.repo.out("diff", "--binary"), before["unstaged"])
        self.assertEqual(self.repo.out("diff", "--cached", "--binary"), before["staged"])
        self.assertIn(str(helper_path(self.root)), self.output.getvalue())
        self.standalone()
        self.standalone()
        self.assertEqual(self.repo.state(), before)

    def test_kill_requires_recovery_then_allows_retry(self):
        upstream = self.repo.publish()
        before = self.dirty()
        program = ("import os, sys\nfrom pathlib import Path\n"
                   "from conch.checkout_recovery import checkout\n"
                   "with checkout(Path(sys.argv[1])):\n    os._exit(27)\n")
        result = subprocess.run([sys.executable, "-c", program, str(self.root)], timeout=20,
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertEqual(result.returncode, 27, result.stderr)
        self.assertEqual(self.repo.out("rev-parse", "HEAD"), upstream)
        self.assertIn(str(helper_path(self.root)), result.stdout)
        with self.assertRaisesRegex(UpdateError, "Interrupted checkout"):
            with checkout(self.root):
                self.fail("must not activate over an interrupted update")
        self.standalone()
        self.assertEqual(self.repo.state(), before)
        with checkout(self.root) as changed:
            self.assertTrue(changed)
        self.assertEqual(self.repo.out("rev-parse", "HEAD"), upstream)

    def test_untracked_collision_never_replaces_work(self):
        self.repo.publish(".hidden", "upstream replacement\n")
        before = self.dirty()
        with self.assertRaisesRegex(UpdateError, "collision"):
            with checkout(self.root):
                self.fail("must not activate")
        self.assertEqual(before, self.repo.state())

    def test_untracked_parent_file_collision_is_refused(self):
        self.repo.publish("notes/new.txt", "upstream")
        self.repo.write("notes", "private")
        before = self.repo.state()
        with self.assertRaisesRegex(UpdateError, "collides"):
            with checkout(self.root):
                self.fail("must not activate")
        self.assertEqual(self.repo.state(), before)

    def test_conflicting_unstaged_work_does_not_leave_conflict_markers(self):
        self.repo.publish("shared.txt", "upstream change\n")
        self.dirty()
        self.repo.write("shared.txt", "local edit\n")
        before = self.repo.state()
        with self.assertRaises(UpdateError):
            with checkout(self.root):
                self.fail("must not activate")
        self.assertEqual(before, self.repo.state())
        self.repo.assert_no_operation()

    def test_hidden_index_work_stays_intact(self):
        self.repo.publish()
        self.repo.git("update-index", "--assume-unchanged", "remote.txt")
        self.repo.write("remote.txt", "hidden work\n")
        before = self.repo.state()
        with self.assertRaisesRegex(UpdateError, "assume-unchanged"):
            with checkout(self.root):
                self.fail("must not activate")
        self.assertEqual(before, self.repo.state())

    def test_interruption_between_backup_and_replacement_is_reversible(self):
        self.repo.publish()
        before = self.dirty()
        with patch("conch.checkout_recovery.os.link", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                with checkout(self.root):
                    self.fail("must not activate")
        self.assertEqual(self.repo.state(), before)
        self.assertEqual(self.repo.out("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_untracked_writer_winning_the_publication_race_is_not_removed(self):
        self.repo.publish("draft.txt", "upstream\n")

        def race(source, destination, **kwargs):
            destination.write_bytes(source.read_bytes())
            raise FileExistsError

        with patch("conch.checkout_recovery.os.link", side_effect=race):
            with self.assertRaises(FileExistsError):
                with checkout(self.root):
                    self.fail("must not activate")
        self.assertEqual(self.repo.out("rev-parse", "HEAD"), self.repo.base)
        self.assertEqual(self.repo.out("status", "--porcelain"), "?? draft.txt")

    def test_dirty_file_merges_disjoint_upstream_edit_and_rolls_back_exactly(self):
        lines = [f"line {i}\n" for i in range(12)]
        self.repo.publish("shared.txt", "".join(lines))
        with checkout(self.root):
            pass
        self.repo.write("shared.txt", "mine\n" + "".join(lines[1:]))
        self.repo.publish("shared.txt", "".join(lines[:-1]) + "theirs\n")
        before = self.repo.state()
        with checkout(self.root):
            self.assertEqual((self.root / "shared.txt").read_text(),
                             "mine\n" + "".join(lines[1:-1]) + "theirs\n")
        self.standalone()
        self.assertEqual(self.repo.state(), before)

    def test_symlink_ancestor_cannot_redirect_update_outside_checkout(self):
        self.repo.publish("redirect/new.txt", "upstream\n")
        other = self.repo.root / "other"
        other.mkdir()
        (self.root / "redirect").symlink_to(other)
        with self.assertRaisesRegex(UpdateError, "symlink"):
            with checkout(self.root):
                self.fail("must not activate")
        self.assertEqual(self.repo.out("rev-parse", "HEAD"), self.repo.base)
        self.assertFalse((other / "new.txt").exists())

    def test_rollback_refuses_to_clobber_later_work(self):
        self.repo.publish()
        with checkout(self.root):
            pass
        self.repo.write("remote.txt", "post-update edits\n")
        later = self.repo.state()
        with self.assertRaisesRegex(UpdateError, "later edits"):
            rollback(self.root)
        self.assertEqual(self.repo.state(), later)
