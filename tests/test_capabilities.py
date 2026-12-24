import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from conch import model_catalog, modelcheck
from conch.capabilities import cloud_source, probe_request, probe_result
from conch.model_picker import ModelPicker
from conch.model_tuning import effort_levels
from conch.runtime import chat_turn


class CloudDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.config = {'provider': 'openai', 'model_discovery': 'cloud'}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only', 'XDG_STATE_HOME': tmp.name,
                                     'XDG_CONFIG_HOME': tmp.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_no_discovery_in_offline_or_evaluation_picker(self):
        for config, metadata in ((dict(self.config, local_only='true'), False),
                                 (self.config, True), ({'provider': 'openai'}, False)):
            sources = model_catalog.live_sources(config, metadata_only=metadata)
            self.assertNotIn(cloud_source, [getattr(s, 'func', s) for s in sources])
        with patch('conch.capabilities._records') as read:
            cloud_source('openai', dict(self.config, local_only='true'))
            read.assert_not_called()

    def test_advertised_is_not_verified_or_selectable_until_added(self):
        records = [
            {'id': 'gpt-sample', 'context_length': 8192, 'supported_parameters': ['tools']},
            {'id': 'gpt-sample'}, {'id': 'gpt-notools', 'supported_parameters': ['text']},
            {'id': 'gpt-inject\n/model invalid'}, {'id': 'gpt-image-2'},
        ]
        picker = ModelPicker(self.config, 'openai', 'gpt-4o-mini')
        source = next(s for s in model_catalog.live_sources(self.config)
                      if getattr(s, 'func', None) is cloud_source)
        with patch('conch.capabilities._records', return_value=records):
            picker.apply_source(*source(self.config))
        candidates = [entry for entry in picker.entries if entry.source == 'discovered']
        self.assertEqual([(e.label, e.context) for e in candidates], [('openai/gpt-sample', 8192)])
        self.assertTrue(any(e.model == 'gpt-4o-mini' for e in picker.entries))
        picker.selected_key = candidates[0].key
        picker.choose()
        self.assertIsNone(picker.result)
        self.assertIn('Unverified', picker.notice)
        picker.start_add()
        self.assertEqual(picker.add_input.text, 'openai/gpt-sample')
        picker.finish_add(True)
        self.assertEqual(self.config['extra_models'], 'openai/gpt-sample')
        self.assertEqual([e.source for e in picker.entries if e.model == 'gpt-sample'], ['added'])

    def test_metadata_does_not_use_current_provider_key_or_proxy(self):
        config = dict(self.config, api_key_env='UNRELATED', base_url='https://example.invalid')
        with patch.dict(os.environ, {'UNRELATED': 'wrong', 'CONCH_OPENAI_API_BASE': 'https://example.invalid'}), \
                patch('urllib.request.build_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"data":[{"id":"gpt-sample"}]}'
            cloud_source('openai', config)
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, 'https://api.openai.com/v1/models')
            self.assertEqual(request.get_header('Authorization'), 'Bearer test-only')
            self.assertEqual(request.get_method(), 'GET')

    def test_native_probe_rejects_text_and_rejected_parameters_and_caches_only_matching_call(self):
        model = 'gpt-6.3-astra'
        cfg = dict(self.config, extra_models='openai/' + model)
        good = {'status': 'completed', 'output': [{'type': 'function_call', 'call_id': 'a',
                'name': 'conch_probe', 'arguments': '{"token": "conch-ok"}'}]}
        with patch('conch.modelcheck._request', side_effect=[
                (200, {'status': 'completed', 'output': [{'type': 'message', 'text': 'conch-ok'}]}),
                (400, {'error': {'message': 'unsupported parameter'}}), (200, good)]) as send:
            for _ in range(2):
                self.assertEqual(modelcheck.probe_model('openai', model, cfg).status, modelcheck.CONFORMANCE_FAILED)
            self.assertTrue(modelcheck.probe_model('openai', model, cfg).ok)
            self.assertTrue(modelcheck.probe_model('openai', model, cfg).ok)
            self.assertEqual(send.call_count, 3)
            self.assertTrue(send.call_args.args[0].endswith('/v1/responses'))
            self.assertIsNone(modelcheck.cached_check('openai', model, dict(cfg, openai_api='chat')))
            with patch.dict(os.environ, {'OPENAI_API_KEY': 'rotated'}):
                self.assertIsNone(modelcheck.cached_check('openai', model, cfg))
        self.assertIn('max', effort_levels('openai', model))

    def test_other_cloud_probes_require_exact_native_arguments(self):
        for provider in ('bedrock', 'cerebras', 'openrouter', 'openai', 'anthropic'):
            path, body = probe_request(provider, 'new-model')
            self.assertEqual(body['model'], 'new-model')
            for valid in (True, False):
                args = {'token': 'conch-ok' if valid else 'wrong'}
                if provider == 'anthropic':
                    response = {'content': [{'type': 'tool_use', 'name': 'conch_probe', 'input': args}]}
                else:
                    call = {'type': 'function', 'function': {'name': 'conch_probe', 'arguments': json.dumps(args)}}
                    response = {'choices': [{'message': {'tool_calls': [call]}}]}
                self.assertEqual(probe_result(path, response)[0], valid)

    def test_incomplete_and_malformed_tool_results_are_not_verified(self):
        call = {'name': 'conch_probe', 'arguments': '{"token":"conch-ok"}', 'type': 'function_call',
                'status': 'incomplete', 'call_id': 'a'}
        for path, payload in (('/responses', {'status': 'completed', 'output': [call]}),
                              ('/messages', {'stop_reason': 'max_tokens', 'content': [
                                  {'type': 'tool_use', 'name': 'conch_probe', 'input': {'token': 'conch-ok'}}]}),
                              ('/chat/completions', {'choices': [None]}),
                              ('/chat/completions', {'choices': [{'message': {'tool_calls': 2}}]})):
            self.assertFalse(probe_result(path, payload)[0])

    def test_replay_is_scoped_to_turn_and_not_saved(self):
        items = [{'type': 'reasoning', 'encrypted_content': 'private-state'},
                 {'type': 'function_call', 'name': 'peek', 'call_id': 'a', 'arguments': '{}'}]
        from conch.openai_responses import input_items, parse
        history = [{'role': 'user', 'content': 'inspect'}]
        seen = []

        def send(config, messages, tools):
            seen.append(input_items(messages))
            if len(seen) == 1:
                return parse({'output': items})
            return {'content': 'done'}

        tools = [{'type': 'function', 'function': {'name': 'peek'}}]
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            for _ in range(2):
                chat_turn({'model': 'gpt-6.3-astra'}, 'openai', send, history, tools, {}, {}, max_tool_rounds=3)
        self.assertEqual(seen[1][-3:-1], items)
        self.assertEqual(seen[1][-1]['call_id'], 'a')
        self.assertNotIn('private-state', json.dumps(history))
        self.assertNotIn('private-state', json.dumps(seen[2]))
