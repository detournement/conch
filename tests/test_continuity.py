import asyncio
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from conch import continuity as ct


class RepositoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.create_repo('example')
        self.home = self.root / 'state'
        env = patch.dict(os.environ, XDG_STATE_HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)
        self.state = self.home / 'conch' / 'continuity' / 'repositories.json'
        self.config = {'provider': 'openrouter', 'chat_model': 'moonshotai/kimi-k3',
                       'api_key_env': 'NOT_TO_BE_COPIED', 'permission_mode': 'prompt_all'}

    def create_repo(self, name):
        repo = self.root / name
        (repo / '.git').mkdir(parents=True)
        return repo

    async def panel(self, fn, keys, *args):
        with create_pipe_input() as pipe:
            pipe.send_text(keys)
            return await asyncio.wait_for(fn(*args, input=pipe, output=DummyOutput()), timeout=3)

    async def edit(self, keys, *, model='moonshotai/kimi-k3', mode='prompt_all'):
        return await self.panel(ct.edit_preset, keys, self.config, 'openrouter', model, mode, self.repo)

    async def test_save_cancel_clear_and_reopen_from_a_subdirectory(self):
        original = self.config.copy()
        await self.edit('ps\r')  # confirm defaults to cancel
        self.assertFalse(self.state.exists())
        await self.edit('psy')
        self.assertEqual(self.config, original)
        self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.state.parent.stat().st_mode), 0o700)
        self.assertNotIn('NOT_TO_BE_COPIED', self.state.read_text())
        subdir = self.repo / 'src'
        subdir.mkdir()
        launch = {'provider': 'anthropic', 'api_key_env': 'OTHER', 'sandbox': 'docker'}
        ct.prepare_repository(launch, subdir, input_fn=lambda _: 'safe_auto')
        self.assertEqual(launch['permission_mode'], 'safe_auto')
        self.assertEqual(launch['provider'], 'openrouter')
        self.assertEqual(launch['chat_model'], 'moonshotai/kimi-k3')
        self.assertEqual(launch['api_key_env'], 'OPENROUTER_API_KEY')
        self.assertEqual(launch['sandbox'], 'docker')
        await self.edit('dy')
        untouched = {'provider': 'anthropic'}
        ct.prepare_repository(untouched, self.repo)
        self.assertEqual(untouched, {'provider': 'anthropic'})

    async def test_picker_chooses_another_model_without_editing_global_config(self):
        original = self.config.copy()
        with patch('conch.model_picker.live_sources', return_value=[]), \
                patch.dict(os.environ, OPENROUTER_API_KEY='test'):
            await self.edit('mdeepseek-v4-flash\rsy')
        self.assertEqual(original, self.config)
        ct.prepare_repository(self.config, self.repo)
        self.assertEqual(self.config['model'], 'deepseek/deepseek-v4-flash')

    async def test_every_widening_requires_fresh_explicit_consent_in_this_checkout(self):
        for mode in ('safe_auto', 'accept_edits', 'yolo'):
            with self.subTest(mode=mode):
                await self.edit('dy')
                await self.edit('sy', mode=mode)
                for reply in (mode, '', 'yes', 'n'):
                    launch = self.config.copy()
                    ct.prepare_repository(launch, self.repo, input_fn=lambda _: reply)
                    self.assertEqual(launch['permission_mode'], mode if reply == mode else 'prompt_all')
        launch = dict(self.config, agent_mode='true', permission_mode='yolo')
        ct.prepare_repository(launch, self.repo, input_fn=lambda _: '')
        self.assertEqual((launch['agent_mode'], launch['permission_mode']), ('false', 'prompt_all'))
        launch = self.config.copy()
        ct.prepare_repository(launch, self.create_repo('other'), input_fn=lambda _: self.fail('wrong repo'))
        self.assertEqual(self.config, launch)

    async def test_permission_only_can_narrow_agent_mode_without_overriding_model(self):
        await self.edit('\x7fsy', mode='safe_auto')
        launch = {'provider': 'anthropic', 'chat_model': 'other', 'agent_mode': 'true'}
        ct.prepare_repository(launch, self.repo, input_fn=lambda _: self.fail('narrowing'))
        self.assertEqual(launch, {'provider': 'anthropic', 'chat_model': 'other',
                                  'agent_mode': 'false', 'permission_mode': 'safe_auto'})

    async def test_invalid_route_and_local_only_policy_cannot_elevate(self):
        await self.edit('sy', mode='accept_edits')
        launch = {'provider': 'ollama', 'local_only': 'true', 'agent_mode': 'false'}
        ct.prepare_repository(launch, self.repo, input_fn=lambda _: self.fail('policy bypass'))
        self.assertEqual(launch['provider'], 'ollama')
        self.assertEqual(launch['permission_mode'], 'prompt_all')
        state = json.loads(self.state.read_text())
        state[0]['preset'].update(route='openrouter/unknown', api_key_env='BAD', sandbox='none')
        self.state.write_text(json.dumps(state))
        launch = dict(self.config, sandbox='docker')
        ct.prepare_repository(launch, self.repo, input_fn=lambda _: self.fail('unverified'))
        self.assertEqual(launch['chat_model'], self.config['chat_model'])
        self.assertEqual(launch['sandbox'], 'docker')
        self.assertEqual(launch['api_key_env'], self.config['api_key_env'])
        self.assertEqual(launch['permission_mode'], 'prompt_all')

    async def test_filtered_recent_selection_and_new_path_revalidate_before_entering(self):
        other = self.create_repo('second')
        ct.prepare_repository(self.config, self.repo)
        self.assertIsNone(await self.panel(ct.pick_repo, '\x03', self.config, other))
        chosen = await self.panel(ct.pick_repo, 'exam\r', self.config, other)
        self.assertEqual(chosen.path, str(self.repo))
        new = self.create_repo('exam')  # exact typed path beats the 'example' search hit
        typed = await self.panel(ct.pick_repo, str(new) + '\r', self.config, other)
        self.assertEqual(typed.path, str(new))
        self.repo.rename(self.root / 'old')
        self.create_repo('example')
        before = os.getcwd()
        with self.assertRaises(ValueError):
            chosen.enter()
        self.assertEqual(os.getcwd(), before)

    async def test_replaced_checkout_during_consent_cannot_receive_permissions(self):
        await self.edit('sy', mode='yolo')
        launch = {'provider': 'anthropic'}

        def swap(prompt):
            self.assertIn(str(self.repo), prompt)
            (self.repo / '.git').rename(self.repo / 'old')
            (self.repo / '.git').mkdir()
            return 'yolo'

        ct.prepare_repository(launch, self.repo, input_fn=swap)
        ct.prepare_repository(launch, self.repo, input_fn=lambda _: self.fail('stale consent'))
        self.assertEqual(launch, {'provider': 'anthropic'})

    async def test_untrusted_state_is_neither_loaded_nor_repaired(self):
        await self.edit('sy', mode='yolo')
        target = self.repo / 'repositories.json'
        self.state.rename(target)
        before = target.read_bytes()
        self.state.symlink_to(target)
        launch = {'provider': 'anthropic'}
        ct.prepare_repository(launch, self.repo, input_fn=lambda _: self.fail('linked file'))
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(self.state.is_symlink())
        self.state.unlink()
        target.rename(self.state)
        self.state.chmod(0o644)
        ct.prepare_repository(launch, self.repo, input_fn=lambda _: self.fail('unsafe mode'))
        with patch.dict(os.environ, XDG_STATE_HOME=str(self.repo / '.state')):
            ct.prepare_repository(launch, self.repo)
            self.assertFalse((self.repo / '.state').exists())
        self.assertEqual(launch, {'provider': 'anthropic'})


class HandoffTests(unittest.TestCase):
    def test_handoff_tracks_transaction_and_test_status_not_cell_output(self):
        text = ct.handoff([
            {'role': 'assistant', 'tool_calls': [
                {'id': 'a', 'function': {'name': 'edit_file', 'arguments': {'patch': '...'}}},
                {'id': 'b', 'function': {'name': 'local_shell', 'arguments':
                                         {'interpreter': 'python', 'command': 'print(\"pytest\")'}}}]},
            {'role': 'tool', 'tool_call_id': 'a', 'content':
             '[verification: failed]\nEdited a.py (+1 −1 lines)\nCreated b.py (+1 −0 lines)\n\nDocker: failure'},
            {'role': 'tool', 'tool_call_id': 'b', 'content': '12 passed'}])
        self.assertIn('a.py', text)
        self.assertIn('b.py', text)
        self.assertIn('automatic tests: failed', text)
        self.assertNotIn('12 passed', text)

    def test_summary_uses_results_not_proposals_and_drops_context_and_secrets(self):
        calls = [{'id': str(i), 'function': {'name': name, 'arguments': json.dumps(args)}}
                 for i, (name, args) in enumerate([
                     ('write_file', {'path': 'saved.py', 'content': 'private code'}),
                     ('edit_file', {'path': 'rejected.py'}),
                     ('local_shell', {'command': 'pytest -q --token unsafevalue'})])]
        messages = [
            {'role': 'system', 'content': 'private prompt'},
            {'role': 'user', 'content': 'Fix cache\n\n[Conch source @a]\n| private file\n\n[context] Current date/time: private'},
            {'role': 'assistant', 'tool_calls': calls},
            {'role': 'tool', 'tool_call_id': '0', 'content': 'Created saved.py (1 lines)\n\n[post_edit_check `ruff check` passed (exit 0)]'},
            {'role': 'tool', 'tool_call_id': '1', 'content': 'Denied'},
            {'role': 'tool', 'tool_call_id': '2', 'content': 'private stdout\n5 passed'},
            {'role': 'user', 'content': 'Retry\n\nShell command: secret\nOutput:\nprivate'},
            {'role': 'assistant', 'content': 'Chose LRU.\x1b]0;private\x07\nNext: deploy\nBlocked: password="unsafevalue"'}]
        text = ct.handoff(messages, jobs=[{'id': 'j2', 'name': 'cache', 'task': 'bench', 'status': 'running'}],
                          plan=[{'status': 'pending', 'text': 'docs', 'owner': 'Ada'}],
                          activity=['lint done', 'Bearer unsafevalue'])
        for fragment in ('Fix cache', 'Retry', 'Chose LRU', 'deploy', 'saved.py', '5 passed', 'ruff check',
                         'j2', 'bench', 'docs', 'Ada', 'lint done', 'redacted'):
            self.assertIn(fragment, text)
        for fragment in ('private', 'unsafevalue', 'rejected.py', 'Shell command', '\x1b'):
            self.assertNotIn(fragment, text)

    def test_anthropic_blocks_and_bounded_credential_safe_display(self):
        messages = [{'role': 'user', 'content': [{'type': 'text', 'text': 'Inspect crash'},
                                                {'type': 'image', 'data': 'hidden bytes'}]},
                    {'role': 'assistant', 'content': [
                        {'type': 'tool_use', 'name': 'edit_file', 'id': 'a', 'input': {'path': 'a.py'}}]},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'a',
                                                'content': [{'type': 'text', 'text': 'Edited a.py'}]}]},
                    {'role': 'assistant', 'content': [{'type': 'thinking', 'thinking': 'hidden thoughts'},
                                                      {'type': 'text', 'text': 'Done\n' + 'x' * 20000}]}]
        text = ct.handoff(messages, jobs=[{'status': 'blocked', 'activity': 'missing input', 'id': 'j8'}],
                          plan=[{'status': 'running', 'text': str(i) + 'x' * 1000} for i in range(60)])
        self.assertIn('a.py', text)
        self.assertIn('Inspect crash', text)
        self.assertIn('missing input', text)
        self.assertNotIn('hidden', text)
        self.assertLess(len(text), 3600)
