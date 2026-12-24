"""Conversation isolation across live tools, restored plans, drafts and mentions."""
import contextlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from conch.conversations import ConversationManager, delete_workspace_state
from conch.fanout import FanOutClient
from conch.gitcheckpoint import GitCheckpoints
from conch.session import AgentSession
from conch.terminal_drafts import DraftStore
from conch.terminal_ui import _PendingMessage, shell_result
from conch.tooling import TodoListClient
from conch.workspace import Workspace


class WorkspaceLifecycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, XDG_STATE_HOME=tmp.name, HOME=tmp.name,
                         XDG_DATA_HOME=tmp.name, XDG_CONFIG_HOME=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        session = self.session = AgentSession({}, cwd=self.root, interactive=True)
        session.attach_clients({'todo_list': TodoListClient(), 'fan_out': FanOutClient()})
        self.addCleanup(session.close)
        self.manager = ConversationManager()
        self.addCleanup(self.manager.close)
        self.conv = self.manager.create(provider='openai', model='m')
        self.manager.save(self.conv)
        self.work = Workspace(session, GitCheckpoints(session.config, cwd=str(self.root)),
                              self.conv.id, lambda: self.conv.messages, contextlib.nullcontext)

    def test_steering_does_not_expand_mentions_from_shell_or_captured_tool_output(self):
        (self.root / 'private.py').write_text('unique contents not requested')
        self.work.history.record('grep', {'pattern': 'foo'}, 'found @private.py', False)
        output = shell_result('echo @private.py', '@private.py')
        item = _PendingMessage('what failed? @last', 'steering', shell_context=output)
        text, = self.work.steering([item])
        self.assertIn('found @private.py', text)
        self.assertTrue(text.endswith(output))
        self.assertNotIn('unique contents not requested', text)
        self.assertEqual(self.work.steering([]), [])
        explicit, = self.work.steering([_PendingMessage('read @private.py', 'steering')])
        self.assertIn('unique contents not requested', explicit)

    def test_clear_then_add_reopens_with_only_the_new_steps(self):
        todo = self.work.todo
        todo.call_tool('todo_list', {'action': 'add', 'item': 'earlier'})
        self.work.reset(None, self.conv.id)
        delete_workspace_state(self.conv.id, keep_empty_plan=True)
        todo.call_tool('todo_list', {'action': 'add', 'item': 'after clear'})
        restored = TodoListClient()
        restored.bind_conversation(self.conv.id)
        self.assertEqual([row['text'] for row in restored.snapshot()], ['after clear'])

    def test_delete_clears_only_this_conversations_companion_files(self):
        history = str(self.root / 'conch' / 'chat_history')
        here = DraftStore(history, str(self.root))
        elsewhere = DraftStore(history, str(self.root / 'other'))
        here.save(self.conv.id, 'work in progress', 4)
        elsewhere.save(self.conv.id, 'another draft', 3)
        here.save('keep', 'other conversation', 5)
        self.work.todo.call_tool('todo_list', {'action': 'add', 'item': 'write tests'})
        self.assertEqual(self.work.plan()[0]['text'], 'write tests')
        self.assertTrue(self.manager.delete(self.conv.id))
        self.assertEqual(here.load(self.conv.id)[0], '')
        self.assertEqual(elsewhere.load(self.conv.id)[0], '')
        self.assertEqual(here.load('keep')[0], 'other conversation')
        plan = TodoListClient()
        plan.bind_conversation(self.conv.id)
        self.assertEqual(plan.snapshot(), [])
