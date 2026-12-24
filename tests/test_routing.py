"""Offline foreground policy, real turn dispatch, and operator controls."""
import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from conch import app, decisions, modelcheck, providers, runtime
from conch.config import _filter_project_rc
from conch.conversations import ConversationManager
from conch.routing import Router, RoutingError
from conch.session import AgentSession


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        enter = self.stack.enter_context
        root = enter(tempfile.TemporaryDirectory())
        enter(patch.dict(os.environ, {
            'HOME': root, 'XDG_STATE_HOME': root, 'XDG_CONFIG_HOME': root,
            'OPENAI_API_KEY': 'test-openai', 'TYPESAFE_API_KEY': 'test-jev',
            'ANTHROPIC_API_KEY': 'test-anthropic', 'CONCH_PROVIDER': 'openai',
        }, clear=True))
        enter(patch('conch.config.find_project_rc', return_value=None))
        enter(patch('urllib.request.urlopen', side_effect=AssertionError('unexpected request')))
        enter(patch('urllib.request.build_opener', side_effect=AssertionError('unexpected discovery')))
        self.classify = enter(patch.object(decisions, 'classify', return_value=decisions.Decision(
            'review', 'heavy', 0.9, 500, 10, 0.00005)))
        self.cfg = app.load_config()
        self.cfg.update(model='gpt-6-sol', chat_model='gpt-6-sol', routing_models='openai/gpt-6-luna,openai/gpt-5.5',
                        github_context='false', git_checkpoints='false', session_summary_min_turns='off',
                        repo_map='false', model_check='off')
        self.usage = {}
        self.router = Router(self.cfg, self.usage)
        self.messages = [{'role': 'system', 'content': 'private context'}, {'role': 'user', 'content': 'question'}]

    def plan(self, text='find the example'):
        return self.router.plan(text, self.messages, None)

    def test_manual_default_and_project_settings_cannot_authorize_routing(self):
        applied, ignored = _filter_project_rc(dict(routing_mode='balanced', routing_engine='jev',
                                                  routing_models='openai/gpt-5.5', routing_roles='coding=x/y'))
        self.assertEqual(applied, {})
        self.assertIn('routing_engine', ignored)
        self.assertIsNone(self.plan())
        self.router.command('balanced jev')
        self.router.command('off')
        self.assertIsNone(self.plan())
        self.classify.assert_not_called()

    def test_links_do_not_override_the_requested_role(self):
        self.router.command('balanced local')
        self.assertEqual(self.plan('Implement parsing using https://example.org/docs/review').role, 'coding')
        self.assertEqual(self.plan('Document https://example.org/review/code').role, 'documentation')
        self.classify.assert_not_called()

    def test_modes_preserve_primary_and_require_explicit_higher_rates(self):
        for mode, task, expected in [
            ('balanced', 'find the file', 'gpt-6-luna'), ('balanced', 'write code', 'gpt-6-sol'),
            ('balanced', 'debug this', 'gpt-5.5'), ('economy', 'write code', 'gpt-6-luna'),
            ('performance', 'find the file', 'gpt-5.5'), ('custom', 'debug this', 'gpt-6-sol'),
        ]:
            with self.subTest(mode=mode, task=task):
                self.router.command(mode)
                self.assertEqual(self.plan(task).config['chat_model'], expected)
                self.assertEqual(self.cfg['chat_model'], 'gpt-6-sol')
        self.cfg.pop('routing_models')
        self.router.command('performance')
        self.assertEqual(self.plan().choice.model, 'gpt-6-sol')
        self.classify.assert_not_called()

    def test_confidence_usage_and_failure_cooldown(self):
        self.router.command('balanced openai')
        route = self.plan()
        self.assertEqual((route.role, route.effort, route.choice.model), ('review', 'heavy', 'gpt-5.5'))
        self.assertIn('90%', route.note)
        self.assertNotIn('private context', route.note)
        self.classify.return_value = decisions.Decision('coding', 'heavy', 0.3, 10, 1, 0.000001)
        route = self.plan()
        self.assertEqual(route.choice.model, 'gpt-6-luna')
        self.assertIn('low confidence', route.note)
        self.classify.return_value = decisions.Decision(input_tokens=4, cost_usd=0.0000004, error='invalid classifier response')
        self.assertIn('invalid classifier response', self.plan().note)
        self.assertIn('cooling down', self.plan().note)
        self.assertEqual(self.classify.call_count, 3)
        self.assertEqual(self.usage['input_tokens'], 514)
        self.assertAlmostEqual(self.usage['cost'], .0000514)
        self.assertNotIn('turns', self.usage)

    def test_picker_cancellation_private_mode_and_missing_key(self):
        ui = Mock()
        ui.choose.side_effect = ['balanced', None]
        self.router.command('', ui)
        self.assertEqual(self.router.mode, 'off')
        with self.assertRaises(RoutingError):
            self.router.command('private')
        del os.environ['TYPESAFE_API_KEY']
        with self.assertRaisesRegex(RoutingError, 'TYPESAFE_API_KEY'):
            self.router.command('balanced jev')
        self.cfg.update(provider='ollama', chat_model='local', local_only='false',
                        ollama_base_url='http://localhost:11434', routing_engine='openai')
        self.router.command('private')
        self.assertEqual(self.plan().choice.provider, 'ollama')
        self.assertEqual(self.plan().config['local_only'], 'true')
        self.cfg.update(ollama_base_url='https://outside.example')
        with self.assertRaises(RoutingError):
            self.plan()
        self.classify.assert_not_called()

    def test_budget_replay_images_and_too_small_model(self):
        self.router.command('balanced jev')
        self.cfg['turn_token_budget'] = '1000'
        self.assertIn('token budget', self.plan().note)
        self.cfg.pop('turn_token_budget')
        self.assertEqual(self.plan('').choice.model, 'gpt-6-sol')
        self.cfg['routing_models'] = 'openai/gpt-4o-mini'
        with patch('conch.runtime.estimate_tokens', return_value=120000):
            self.assertEqual(self.plan().choice.model, 'gpt-6-sol')
        self.messages[-1]['content'] = [{'type': 'image', 'source': {'type': 'base64', 'data': 'AAAA'}}]
        self.assertEqual(self.plan().choice.model, 'gpt-6-sol')
        self.classify.assert_not_called()

    def test_custom_roles_require_admission_and_compaction_stays_scoped(self):
        self.cfg.update(routing_roles='review=anthropic/claude-haiku-4-5,compaction=openai/gpt-6-luna',
                        weak_provider='anthropic', weak_model='claude-sonnet-5')
        self.router.command('custom')
        self.assertIn('assigned model unavailable', self.plan('review the diff').note)
        self.cfg['routing_models'] += ',anthropic/claude-haiku-4-5'
        route = self.plan('review the diff')
        self.assertEqual(route.config['api_key_env'], 'ANTHROPIC_API_KEY')
        self.assertEqual(self.cfg['api_key_env'], 'OPENAI_API_KEY')
        history = [{'role': 'system', 'content': 'sys'}] + [
            {'role': role, 'content': 'old'} for _ in range(12) for role in ('user', 'assistant')]
        summary = Mock(return_value={'content': 'summary', '_usage': {'input_tokens': 100, 'output_tokens': 10}})
        with patch.dict(providers.RAW_FNS, {'openai': summary}):
            self.assertTrue(runtime.auto_compact(history, None, 'anthropic', route.config, None,
                                                 force=True, route=route))
        cfg = summary.call_args.args[0]
        self.assertEqual((cfg['chat_model'], cfg['api_key_env']), ('gpt-6-luna', 'OPENAI_API_KEY'))
        self.assertEqual(self.usage['input_tokens'], 100)
        self.assertNotIn('turns', self.usage)
        self.classify.assert_not_called()

    def test_failed_provider_does_not_escape_inventory_or_retry_tools_on_another_model(self):
        self.router.command('balanced')
        route = self.plan()
        session = AgentSession(self.cfg, interactive=True)
        self.addCleanup(session.close)
        session.attach_clients({})
        raw = Mock(return_value=providers.error_response('model not found (404)'))
        with patch.dict(providers.RAW_FNS, {'openai': raw}), patch('conch.runtime.time.sleep'), \
                patch.object(providers, 'get_fallback_chain', side_effect=AssertionError('escaped allowlist')), \
                contextlib.redirect_stderr(io.StringIO()):
            _, usage = session.run_turn(self.messages, route=route)
        self.assertIn('404', usage['error'])
        self.router.finish(route, usage, 1.0)
        self.assertEqual(self.plan().choice.model, 'gpt-6-sol')
        self.assertTrue(all(call.args[0]['chat_model'] == 'gpt-6-luna' for call in raw.call_args_list))
        self.assertEqual(session.model, 'gpt-6-sol')
        with self.assertRaises(ValueError):
            session.run_turn(self.messages, route=route, evaluation=object())

    def test_learning_requires_observed_verification_not_generated_claims(self):
        self.cfg.update(routing_models='openai/gpt-6-luna,openai/gpt-4o-mini')
        self.router.command('balanced')
        route = self.plan('find the test')
        for _ in range(4):
            self.router.finish(route, {'verification': 'unverified'}, 1.0)
        self.assertFalse(self.router.outcomes.path.exists())
        for _ in range(3):
            self.router.finish(route, {'verification': 'failed'}, 1.0)
        self.assertEqual(self.plan('find the test').choice.model, 'gpt-4o-mini')
        self.assertEqual(self.plan('find the docs').choice.model, 'gpt-6-luna')

    def _chat(self, inputs, raw, interactive=True):
        enter = self.stack.enter_context
        manager = ConversationManager()
        self.addCleanup(manager.close)
        conv = manager.create(model='gpt-6-sol', provider='openai')
        conv.messages = list(self.messages) + [{'role': 'assistant', 'content': 'previous'}]
        manager.save(conv)
        enter(patch.object(app, 'load_config', return_value=self.cfg))
        enter(patch.object(app, 'readline'))
        enter(patch('conch.mcp.create_clients', return_value={}))
        enter(patch('conch.github_context.start', return_value=None))
        enter(patch('conch.multiline.read_user_message', side_effect=inputs))
        enter(patch('conch.modelcheck.probe_model', return_value=modelcheck.ProbeResult('openai', 'gpt-4o-mini', modelcheck.OK)))
        enter(patch.dict(providers.RAW_FNS, {'openai': raw}))
        enter(patch('sys.stdin', io.StringIO()))
        with contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            app.chat_loop(interactive=interactive, resume_id=conv.id,
                          startup_check=modelcheck.ModelCheckOutcome('openai', 'gpt-6-sol', None, checked=False))
        return manager.load(conv.id), output.getvalue()

    def test_chat_dispatch_keeps_one_route_through_tools_then_manual_switch_pins(self):
        calls = []

        def raw(cfg, messages, tools):
            calls.append((cfg['chat_model'], messages[0]['content'], messages[-1]['content']))
            if len(calls) == 1:
                return {'content': '', 'tool_calls': [{'type': 'function', 'id': 'c', 'function': {
                    'name': 'conch_config', 'arguments': '{"action":"get"}'}}]}
            return {'content': 'done', 'tool_calls': [], '_usage': {'input_tokens': 50, 'output_tokens': 5}}

        saved, output = self._chat(['/routing balanced jev', 'please review', '/routing status',
                                    '/model gpt-4o-mini', 'find a file', '/q'], raw)
        self.assertEqual([c[0] for c in calls], ['gpt-5.5', 'gpt-5.5', 'gpt-4o-mini'])
        self.assertIn('gpt-5.5', calls[0][1])
        self.assertIn('model: gpt-5.5', calls[1][2])
        self.classify.assert_called_once()
        self.assertEqual(self.classify.call_args.args[:2], ('jev', 'please review'))
        self.assertIn('review/heavy', output)
        self.assertIn('restored manual', output)
        self.assertEqual(saved.usage['decision_calls'], 1)
        self.assertEqual(saved.usage['turns'], 2)
        self.assertAlmostEqual(saved.usage['cost'], .00005 + providers.estimate_cost('gpt-5.5', 50, 5)
                               + providers.estimate_cost('gpt-4o-mini', 50, 5))
        self.assertEqual(saved.model, 'gpt-4o-mini')

    def test_interrupted_turn_preserves_primary_and_classifier_accounting(self):
        raw = Mock(side_effect=KeyboardInterrupt)
        saved, output = self._chat(['/routing balanced jev', 'review this', '/q'], raw)
        self.assertIn('Interrupted', output)
        self.assertEqual(saved.model, 'gpt-6-sol')
        self.assertNotIn('gpt-5.5', saved.messages[0]['content'])
        self.assertEqual(saved.usage['decision_calls'], 1)
        self.assertAlmostEqual(saved.usage['cost'], .00005)

    def test_headless_cannot_opt_in(self):
        self.cfg.update(routing_mode='balanced', routing_engine='jev')
        raw = Mock(return_value={'content': 'ok', 'tool_calls': []})
        _, output = self._chat(['/routing performance openai', 'find a file', '/q'], raw, interactive=False)
        self.assertIn('requires an interactive terminal', output)
        self.assertEqual(raw.call_args.args[0]['chat_model'], 'gpt-6-sol')
        self.classify.assert_not_called()
