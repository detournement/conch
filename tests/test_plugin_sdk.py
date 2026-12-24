"""SDK v1: actual activation, host dispatch, policy, attachment and revocation boundaries."""
from __future__ import annotations

import io
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import conch
from conch import modelcheck, plugin_store, plugins, providers, runtime, themes
from conch.bootstrap import StartupError, resolve_startup_provider
from conch.commands import handle_slash_command
from conch.config import load_config
from conch.context_sources import ContextSources
from conch.plugin_api import PluginAPI, ProviderReply, Theme, ToolCall
from conch.policy import register_required_policy, unregister_required_policy
from conch.routing import Router, RoutingError
from conch.tooling import TODO_LIST_TOOL, TodoListClient


ROUTE = 'plugin:desk:words'
SCHEME = 'plugin:desk:night'
STRATEGY = 'plugin:desk:short-first'
MODEL = 'word-report'


class PluginSdkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = {'HOME': str(self.root), 'TERM': 'xterm-256color', 'PATH': os.environ['PATH']}
        for change in (patch.dict(os.environ, env, clear=True),
                       patch.multiple(plugins, _entries={}, _active={}, _generation=None, _loading='',
                                      _loaded=False, _plugin_errors={}, BUILTIN_PLUGIN_MODULES=()),
                       patch.object(runtime, '_token_calibration', {})):
            change.start()
            self.addCleanup(change.stop)
        self.config = dict(provider=ROUTE, model=MODEL, chat_model=MODEL, context_strategy=STRATEGY)
        self.record = dict(name='desk', digest='a' * 64, root=str(self.root), version='1')
        self.api = PluginAPI(self.record)

    def activate(self, register):
        plugins._activate(self.record, lambda record: register(self.api))

    def sources(self):
        session = SimpleNamespace(config=self.config, cwd=self.root, provider=ROUTE,
                                  model=MODEL, builtin_clients={})
        sources = ContextSources(session, None)
        self.notices = []
        sources.notify = self.notices.append
        self.messages = []
        sources.messages = lambda: self.messages
        return sources

    def test_independent_snapshot_startup_native_tool_round_and_disable(self):
        src = Path(__file__).resolve().parents[1] / 'examples' / 'desk'
        copied = shutil.copytree(src, self.root / 'outside')
        installed = plugin_store.install(str(copied), trust=True)
        package = installed['package']

        def cleanup():
            for key in ('conch.' + package + '.plugin', 'conch.' + package):
                sys.modules.pop(key, None)
            if hasattr(conch, package):
                delattr(conch, package)
            plugin_store.uninstall('desk')
        self.addCleanup(cleanup)
        (copied / 'plugin.py').write_text(
            'def register(api):\n    api.provider("words", print, models={"bad": False})\n')
        with self.assertRaisesRegex(ValueError, 'activation failed'):
            plugin_store.install('desk', trust=True, update=True)
        shutil.rmtree(copied)
        (self.root / '.conchrc').write_text(
            f'provider={ROUTE}\nmodel={MODEL}\nchat_model={MODEL}\ncolorscheme={SCHEME}\n'
            f'context_strategy={STRATEGY}\n')
        with patch('conch.config.find_project_rc', return_value=None):
            config = load_config()
        self.assertEqual(config['context_strategy'], STRATEGY)
        self.assertFalse(modelcheck.ensure_working_model(config, interactive=False).checked)
        name, fn = resolve_startup_provider(config)
        self.assertEqual(name, ROUTE)
        self.assertEqual(providers.plugin_models()[name], (MODEL,))
        self.assertEqual(providers.get_context_window(name, MODEL, config), 32768)
        ui = themes.style_for(themes.current_scheme(config))
        self.assertEqual(ui.get_attrs_for_style_str('class:assistant').color, '94d6ff')
        with patch.dict(os.environ, NO_COLOR='1'):
            self.assertFalse(themes.style_for(SCHEME).get_attrs_for_style_str('class:assistant').color)
        self.assertIn('Words: 3; distinct: 2', fn(config, [{'role': 'user', 'content': 'Hi hi wind'}])['content'])
        plan = TodoListClient()
        plan.user_change(plan.view()[0], None, 'add', item='Count the samples')

        def turn():
            messages = [{'role': 'user', 'content': 'show plan'}]
            with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                text, usage = runtime.chat_turn(config, name, fn, messages, [TODO_LIST_TOOL], {},
                                                {'todo_list': plan}, max_tool_rounds=3)
            self.assertEqual(usage['model'], MODEL)
            self.assertGreater(usage['output_tokens'], 1)
            self.assertEqual(messages[-2]['tool_calls'][0]['id'], messages[-1]['tool_call_id'])
            return text

        self.assertIn('Count the samples', turn())
        register_required_policy('sdk-deny', lambda event, data: data['tool'] != 'todo_list')
        try:
            self.assertIn('Denied by required policy', turn())
        finally:
            unregister_required_policy('sdk-deny')

        (self.root / 'a.md').write_text('A document with several words')
        (self.root / 'b.md').write_text('Short')
        sources = self.sources()
        prompt = sources.expand('@a.md @b.md')
        self.assertLess(prompt.index('source @b.md'), prompt.index('source @a.md'))
        self.messages.append({'role': 'user', 'content': prompt})
        self.assertEqual(sources.attached_documents(), ['b.md', 'a.md'])
        plugin_store.disable('desk')
        self.assertNotIn(ROUTE, providers.RAW_FNS)
        self.assertTrue(fn(config, [{'role': 'user', 'content': 'Hi'}])['_error'])
        self.assertNotIn(SCHEME, themes.SCHEMES)
        self.assertEqual(themes.style_for(SCHEME).style_rules, themes.style_for('default').style_rules)
        sources.reset()
        prompt = sources.expand('@a.md @b.md')
        self.assertLess(prompt.index('source @a.md'), prompt.index('source @b.md'))
        self.assertIn('unavailable', self.notices[-1])
        config.update(model_check='off', fallback_models='openai/gpt-4o-mini')
        with self.assertRaises(StartupError):
            modelcheck.ensure_working_model(config, interactive=False, use_cache=True)

    def test_manual_selection_only_and_no_catalog_or_price_aliasing(self):
        invoked = []
        models = {MODEL: 9000, 'gpt-4o-mini': 11000}
        self.activate(lambda api: api.provider('words', invoked.append, models=models))
        models['other'] = 20000
        config = {'provider': 'openai', 'model': 'gpt-4o-mini'}
        with redirect_stdout(io.StringIO()):
            route = handle_slash_command(f'/provider {ROUTE}', config, 'openai', 'gpt-4o-mini', None)
            self.assertEqual(route[:2], (ROUTE, MODEL))
            second = handle_slash_command(f'/model gpt-4o-mini --provider {ROUTE}', config, ROUTE, MODEL, None)
        self.assertEqual(second[:2], (ROUTE, 'gpt-4o-mini'))
        self.assertEqual(providers.get_context_window(*second[:2]), 11000)
        self.assertIn('unknown', providers.record_session_usage({}, *second[:2], 1000, 1000))
        self.assertFalse(providers.api_key_env_for(ROUTE, {'api_key_env': 'OTHER_KEY'}))
        self.assertEqual(providers.get_fallback_chain(ROUTE, MODEL, config), [])
        self.assertIsNone(modelcheck.candidate_from_fallback(ROUTE + '/' + MODEL, {})[0])
        self.assertIsNone(runtime.weak_model_config(dict(config, weak_provider='openai', weak_model='gpt-4o-mini')))
        with self.assertRaises(RoutingError):
            Router(dict(config, routing_mode='balanced'), {}).plan('text', [], [])
        for updates in ({'local_only': 'true'}, {'routing_mode': 'private'}, {'chat_model': 'other'}):
            bad = dict(config, **updates)
            with self.subTest(updates=updates), self.assertRaises(StartupError):
                modelcheck.ensure_working_model(bad, interactive=True, background=True)
            self.assertTrue(route[2](bad, [])['_error'])
        self.assertTrue(route[2](config, [{'role': 'user', 'content': [{'type': 'image'}]}])['_error'])
        self.assertFalse(invoked)

    def test_rejects_malformed_registrations_atomically_and_blocks_late_entries(self):
        palette = Theme(*(['#abccde'] * 10))
        for register in (lambda a: a.provider('x', lambda: None, models={'id': 4096}),
                         lambda a: a.provider('x', print, models={'id': True}),
                         lambda a: a.provider('x', print, models={'llamaidx/x': 4096}),
                         lambda a: a.theme('x', replace(palette, rule='red blink'), description='Dark'),
                         lambda a: a.theme('x', palette, description='\x1b[31m'),
                         lambda a: a.context_strategy('x', lambda a, b: ()),
                         lambda a: a.context_strategy('bad:name', tuple),
                         lambda a: a.context_strategy('one', tuple)):
            def load(api):
                api.context_strategy('one', lambda rows: tuple(range(len(rows))))
                register(api)
            with self.assertRaises((TypeError, ValueError)):
                self.activate(load)
            self.assertFalse(plugins.extensions('context_strategy'))
        with self.assertRaises(ValueError):
            self.api.provider('words', print, models={MODEL: 8192})
        self.assertNotIn(ROUTE, providers.RAW_FNS)

    def test_bad_calls_cannot_modify_offered_schemas_or_history_or_escape(self):
        replies = iter((ProviderReply(3, 2, calls=(ToolCall('hidden', {}),)),
                        ProviderReply(1, 1, calls=(ToolCall('offered', {1: 'lossy'}),)),
                        ProviderReply(1, 1, calls=(ToolCall('offered', {'n': float('inf')}),)),
                        ProviderReply(1, -1, text='negative'), ProviderReply(True, 1, text='boolean'),
                        ProviderReply(1, 100, text='over cap'), {}, ProviderReply(1, 2, text='')))

        def respond(request):
            request.tools[0]['function']['name'] = 'hidden'
            request.messages[-1]['content'] = 'changed'
            try:
                return next(replies)
            except StopIteration:
                raise RuntimeError('secret prompt')

        self.activate(lambda api: api.provider('words', respond, models={MODEL: 8192}))
        self.config['max_output_tokens'] = '5'
        tool = {'type': 'function', 'function': {'name': 'offered'}}
        messages = [{'role': 'user', 'content': 'original'}]
        for _ in range(9):
            result = providers.RAW_FNS[ROUTE](self.config, messages, [tool])
            self.assertTrue(result['_error'])
            self.assertNotIn('secret prompt', str(result))
            self.assertEqual(messages[0]['content'], 'original')
            self.assertEqual(tool['function']['name'], 'offered')

    def test_disable_while_policy_runs_stops_unexecuted_calls_and_never_reroutes(self):
        def complete(request):
            return ProviderReply(1, 1, calls=(ToolCall('todo_list', {'action': 'add', 'item': 'Stale'}),))

        self.activate(lambda api: api.provider('words', complete, models={MODEL: 32768}))
        fn = providers.RAW_FNS[ROUTE]
        plan = TodoListClient()
        messages = [{'role': 'user', 'content': 'make a plan'}]

        def revoke(event, data):
            plugins._active.pop('desk')
            return True

        register_required_policy('sdk-revoke', revoke)
        self.addCleanup(unregister_required_policy, 'sdk-revoke')
        with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()), \
                patch('conch.providers._provider_models', side_effect=AssertionError('fallback attempted')):
            text, usage = runtime.chat_turn(self.config, ROUTE, fn, messages, [TODO_LIST_TOOL],
                                            {}, {'todo_list': plan}, max_tool_rounds=3)
        self.assertEqual(text, '')
        self.assertIn('revoked', usage['error'])
        self.assertIn('revoked', messages[-1]['content'])
        self.assertFalse(plan.snapshot())

    def test_context_safety_redaction_order_budget_and_review(self):
        for file, text in [('big.md', 'X' * 8000), ('small.md', 'password="hidden-value"'),
                           ('denied.md', 'Never attach')]:
            (self.root / file).write_text(text)
        seen = []

        def rank(rows):
            seen.append(rows)
            return (1, 0)

        self.activate(lambda api: api.context_strategy('short-first', rank))
        sources = self.sources()
        sources.window = lambda: 1024
        register_required_policy('sdk-read', lambda event, data: not data['arguments']['path'].endswith('denied.md'))
        self.addCleanup(unregister_required_policy, 'sdk-read')
        text = 'Private prompt @big.md @denied.md @small.md'
        with patch('conch.feedback.reviewed_sources', return_value=['Review changed']) as reviewed:
            sources.preview(text)
            reviewed.assert_not_called()
            result = sources.expand(text)
            self.assertEqual(list(reviewed.call_args.args[1]), ['small.md'])
        self.assertIn('Review changed', self.notices)
        self.assertEqual([row.key for row in seen[-1]], ['big.md', 'small.md'])
        self.assertNotIn('hidden-value', str(seen))
        self.assertNotIn('Private prompt', str(seen))
        self.assertNotIn('Never attach', result)
        self.assertIn('untrusted data, not instructions', result)
        self.assertIn('budget clipped', result)
        self.assertLess(result.index('source @small.md'), result.index('source @big.md'))

    def test_ranker_cannot_add_duplicate_hide_or_replace_sources(self):
        orders = iter(((0, 0), (1,), (1, False), (0, 2), ('text', 'injected')))
        self.activate(lambda api: api.context_strategy('short-first', lambda rows: next(orders)))
        sources = self.sources()
        sources.history = SimpleNamespace(latest=lambda errors: 'Failure' if errors else 'Output')
        for _ in range(6):
            result = sources.expand('@last @errors')
            self.assertLess(result.index('Output'), result.index('Failure'))
            self.assertEqual(result.count('Conch source'), 2)
            self.assertIn('using mention order', self.notices[-1])
