"""Storage exhaustion must not end a live chat or discard its unsaved turns."""

import contextlib
import copy
import errno
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from conch import app
from conch.conversations import ConversationManager
from conch.gitcheckpoint import GitCheckpoints
from conch.modelcheck import ModelCheckOutcome
from conch.session import AgentSession


class ChatStorageFailureTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "HOME": str(self.root), "XDG_STATE_HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root), "OPENAI_API_KEY": "test-key",
            "CONCH_PROVIDER": "openai",
        }, clear=True))
        self.stack.enter_context(mock.patch("conch.config.find_project_rc", return_value=None))
        self.config = app.load_config()
        self.config.update(provider="openai", chat_model="gpt-4o-mini",
                           github_context="false", repo_map="false",
                           git_checkpoints="true", session_summary_min_turns="off")
        self.manager = ConversationManager()
        self.stack.callback(self.manager.close)
        self.other = self.manager.create(model="gpt-4o-mini", provider="openai")
        self.other.messages = [{"role": "user", "content": "another conversation"}]
        self.manager.save(self.other)
        self.conv = self.manager.create(model="gpt-4o-mini", provider="openai")
        self.conv.messages = [
            {"role": "system", "content": "You are Conch."},
            {"role": "user", "content": "saved question"},
            {"role": "assistant", "content": "saved answer"},
        ]
        self.manager.save(self.conv)
        self.saved_bytes = self.conv.path.read_bytes()
        self.other_bytes = self.other.path.read_bytes()

        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True,
                       capture_output=True)
        self.checkpoints = GitCheckpoints(self.config, cwd=str(self.repo))
        self.full = False
        self.requests = []
        self.sessions = []
        self.provider_error = None
        self.stdout, self.stderr = io.StringIO(), io.StringIO()

        real_open = os.open
        real_tempdir = tempfile.TemporaryDirectory

        def open_file(path, flags, *args, **kwargs):
            path_obj = Path(path)
            if (self.full and path_obj.parent == self.conv.path.parent
                    and ".tmp-" in path_obj.name):
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))
            return real_open(path, flags, *args, **kwargs)

        def tempdir(*args, **kwargs):
            if self.full and kwargs.get("prefix") == "conch-ckpt-":
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            return real_tempdir(*args, **kwargs)

        def make_session(*args, **kwargs):
            session = AgentSession(*args, **kwargs)
            self.sessions.append(session)
            return session

        self.stack.enter_context(mock.patch.object(app, "load_config", return_value=self.config))
        self.stack.enter_context(mock.patch.object(app, "ConversationManager", return_value=self.manager))
        self.stack.enter_context(mock.patch.object(app, "AgentSession", side_effect=make_session))
        self.stack.enter_context(mock.patch.object(app, "readline"))
        self.stack.enter_context(mock.patch("conch.mcp.create_clients", return_value={}))
        self.stack.enter_context(mock.patch("conch.github_context.start", return_value=None))
        self.stack.enter_context(mock.patch("conch.gitcheckpoint.GitCheckpoints", return_value=self.checkpoints))
        self.stack.enter_context(mock.patch("conch.gitcheckpoint.tempfile.TemporaryDirectory", side_effect=tempdir))
        self.stack.enter_context(mock.patch("conch.conversations.os.open", side_effect=open_file))
        self.stack.enter_context(mock.patch.dict(app.RAW_FNS, {"openai": self._reply}))
        self.stack.enter_context(mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")))

    def _reply(self, config, messages, tools=None):
        if self.provider_error is not None:
            raise self.provider_error
        self.requests.append(copy.deepcopy(messages))
        turn = len(self.requests)
        (self.repo / f"edit{turn}.py").write_text(f"value = {turn}\n")
        return {"content": f"completed edit {turn}", "tool_calls": []}

    def _chat(self, inputs):
        with mock.patch("conch.multiline.read_user_message", side_effect=inputs), \
                contextlib.redirect_stdout(self.stdout), \
                contextlib.redirect_stderr(self.stderr):
            app.chat_loop(interactive=False, resume_id=self.conv.id,
                          startup_check=ModelCheckOutcome(
                              "openai", "gpt-4o-mini", None, checked=False))

    def test_disk_full_preserves_history_until_saving_recovers(self):
        def inputs():
            self.full = True
            yield "first edit"
            self.assertEqual(self.conv.path.read_bytes(), self.saved_bytes)
            self.assertEqual(self.checkpoints.list(), [])
            for command in ("/new", "/fork", f"/switch {self.other.id}", "/update"):
                yield command
                self.assertEqual(self.conv.path.read_bytes(), self.saved_bytes)
                self.assertEqual(self.other.path.read_bytes(), self.other_bytes)
            self.full = False
            yield f"/switch {self.conv.id}"
            yield "second edit"
            yield "/q"

        self._chat(inputs())
        self.assertEqual(len(self.requests), 2)
        second_request = self.requests[1]
        self.assertEqual(
            [m["content"].splitlines()[0] for m in second_request if m["role"] == "user"],
            ["saved question", "first edit", "second edit"],
        )
        self.assertIn({"role": "assistant", "content": "completed edit 1"}, second_request)
        saved = self.manager.load(self.conv.id)
        self.assertEqual(
            [m["content"] for m in saved.messages if m["role"] == "assistant"],
            ["saved answer", "completed edit 1", "completed edit 2"],
        )
        self.assertEqual({row["id"] for row in self.manager.list_all()},
                         {self.conv.id, self.other.id})
        snapshot = self.checkpoints.latest()
        captured = subprocess.run(
            ["git", "show", f"{snapshot['sha']}:edit1.py"], cwd=str(self.repo),
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(captured.stdout, "value = 1\n")
        self.assertIn(os.strerror(errno.ENOSPC), self.stderr.getvalue())

    def test_disk_full_on_exit_leaves_previous_save_and_closes_session(self):
        self.full = True
        self._chat(iter(["unsaved edit", "/q"]))
        self.assertEqual(self.conv.path.read_bytes(), self.saved_bytes)
        self.assertTrue(self.sessions[0]._closed_event.is_set())
        self.assertIn(os.strerror(errno.ENOSPC), self.stderr.getvalue())

    def test_failed_shutdown_save_does_not_mask_turn_error(self):
        self.full = True
        self.provider_error = RuntimeError("turn failed")
        with self.assertRaisesRegex(RuntimeError, "turn failed"):
            self._chat(iter(["trigger failure"]))
        self.assertEqual(self.conv.path.read_bytes(), self.saved_bytes)
        self.assertTrue(self.sessions[0]._closed_event.is_set())


if __name__ == "__main__":
    unittest.main()
