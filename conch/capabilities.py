"""Read-only cloud catalogs and explicit, bounded tool-call conformance checks."""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import urllib.request

from .providers import (DEFAULT_API_KEY_ENVS, _bedrock_body, _openrouter_body,
                        anthropic_forced_tool_choice_supported, build_openai_chat_request_body,
                        build_openai_responses_request_body, get_bedrock_base_url, uses_responses)

_TOOL = {
    'name': 'conch_probe', 'description': 'Verify native tool-call support.',
    'parameters': {'type': 'object', 'properties': {'token': {'type': 'string', 'enum': ['conch-ok']}},
                   'required': ['token'], 'additionalProperties': False},
}


def probe_request(provider, model, config=None):
    """Return a path and payload, never a key. The caller owns endpoint selection."""
    messages = [{'role': 'user', 'content': 'Call conch_probe with token conch-ok. Do not answer in text.'}]
    tools = [{'type': 'function', 'function': _TOOL}]
    if provider == 'anthropic':
        forced = anthropic_forced_tool_choice_supported(model)
        return '/messages', {
            'model': model, 'max_tokens': 64 if forced else 512, 'messages': messages,
            'tools': [{'name': _TOOL['name'], 'description': _TOOL['description'],
                       'input_schema': _TOOL['parameters']}],
            'tool_choice': {'type': 'tool', 'name': _TOOL['name']} if forced else {'type': 'auto'},
        }
    if provider == 'openai':
        if uses_responses(model, config):
            return '/responses', build_openai_responses_request_body(
                model, messages, max_output_tokens=2048, tools=tools, tool_choice=_TOOL['name'])
        body = build_openai_chat_request_body(model, messages, temperature=0,
                                              max_completion_tokens=2048, tools=tools)
    elif provider in ('openrouter', 'bedrock'):
        builder = _openrouter_body if provider == 'openrouter' else _bedrock_body
        body = builder({'chat_model': model}, messages, tools)
        body['max_tokens'] = min(1024, body['max_tokens'])
    elif provider == 'cerebras':
        body = {'model': model, 'messages': messages, 'tools': tools, 'temperature': 0, 'max_tokens': 4096}
    else:
        raise ValueError('unknown cloud provider')
    body['tool_choice'] = ('auto' if provider == 'openrouter'
                           and not anthropic_forced_tool_choice_supported(model) else 'required')
    return '/chat/completions', body


def probe_result(path, payload):
    """Only a complete native call with exactly the challenge arguments counts."""
    field = {'/messages': 'content', '/responses': 'output'}.get(path, 'choices')
    items = payload.get(field) if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items or not all(isinstance(item, dict) for item in items):
        return False, 'invalid response'
    if path == '/messages':
        if payload.get('stop_reason') not in (None, 'tool_use'):
            return False, 'incomplete response'
        calls = [item for item in items if item.get('type') == 'tool_use']
    elif path == '/responses':
        calls = [item for item in items if item.get('type') == 'function_call']
        if payload.get('status') != 'completed' or any(
                not call.get('call_id') or call.get('status', 'completed') != 'completed' for call in calls):
            return False, 'incomplete response'
    else:
        choice = items[0]
        if choice.get('finish_reason') not in (None, 'tool_calls', 'stop'):
            return False, 'incomplete response'
        message = choice.get('message')
        raw = message.get('tool_calls') if isinstance(message, dict) else None
        if not isinstance(raw, list) or len(raw) != 1:
            return False, 'no matching native tool call returned'
        calls = [item.get('function') for item in raw
                 if isinstance(item, dict) and item.get('type') == 'function']
    if len(calls) != 1 or not isinstance(calls[0], dict) or calls[0].get('name') != _TOOL['name']:
        return False, 'no matching native tool call returned'
    args = calls[0].get('input' if path == '/messages' else 'arguments')
    if isinstance(args, str) and path != '/messages':
        try:
            args = json.loads(args)
        except (ValueError, RecursionError):
            return False, 'invalid tool arguments'
    return (True, '') if args == {'token': 'conch-ok'} else (False, 'tool called (arguments differ)')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _records(provider, timeout, config):
    # Unlike a selected account's probe, background discovery never follows a
    # base_url override or borrows the current model's api_key_env.
    key = os.environ.get(DEFAULT_API_KEY_ENVS[provider], '').strip()
    if not key:
        return []
    urls = {
        'openai': 'https://api.openai.com/v1/models',
        'anthropic': 'https://api.anthropic.com/v1/models?limit=1000',
        'openrouter': 'https://openrouter.ai/api/v1/models',
        'cerebras': 'https://api.cerebras.ai/v1/models',
    }
    if provider == 'bedrock':
        region = get_bedrock_base_url(config).split('.')[1]
        if not re.fullmatch(r'[a-z]+(?:-[a-z]+)+-\d+', region):
            return []
        urls[provider] = f'https://bedrock-mantle.{region}.api.aws/v1/models'
    headers = ({'x-api-key': key, 'anthropic-version': '2023-06-01'} if provider == 'anthropic'
               else {'Authorization': 'Bearer ' + key})
    request = urllib.request.Request(urls[provider], headers=headers)
    with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
        data = json.loads(response.read(8 << 20))
    records = data.get('data') if isinstance(data, dict) else None
    return records[:2000] if isinstance(records, list) else []


def _attributes(record, entry):
    context = record.get('context_length') or record.get('max_input_tokens')
    if type(context) is int and 0 < context <= 100_000_000:
        entry.context = context
    if entry.provider == 'openrouter' and isinstance(record.get('pricing'), dict):
        try:
            price = tuple(float(record['pricing'][k]) * 1e6 for k in ('prompt', 'completion'))
            if all(math.isfinite(n) and n >= 0 for n in price):
                entry.price = price
        except (KeyError, ValueError, TypeError, OverflowError):
            pass
    caps = record.get('supported_parameters')
    if isinstance(caps, list):
        if 'tools' not in caps:
            return False
        if entry.source == 'discovered':
            entry.note = 'tools advertised' + (' + reasoning' if 'reasoning' in caps else '')
    return True


def cloud_source(provider, config):
    """Merge live metadata without dropping aliases or changing trusted routes."""
    from .config import local_only_enabled
    from .model_catalog import ProviderStatus, _MODEL_ID, added_for, make_entry
    from .modelcheck import model_check_timeout
    from .providers import KNOWN_MODELS, MODEL_CONTEXT_WINDOWS

    if local_only_enabled(config, config.get('provider', '')) or config.get('model_discovery') != 'cloud':
        return (), [], {}
    try:
        records = _records(provider, model_check_timeout(config, provider=provider), config)
    except (OSError, ValueError, IndexError, RecursionError, http.client.HTTPException):
        records = []
    if not records:
        return (), [], {provider: ProviderStatus(True, 'live catalog unavailable; using local list')}
    entries = {m: make_entry(provider, m, config, 'catalog') for m in KNOWN_MODELS[provider]}
    for model in added_for(config, provider):
        if model not in entries:
            entries[model] = make_entry(provider, model, config, 'added')
    count = 0
    for record in records:
        if not isinstance(record, dict):
            continue
        model = record.get('id')
        if not isinstance(model, str) or len(model) > 200 or not model.isascii() or not _MODEL_ID.fullmatch(model):
            continue
        if provider == 'openai' and (not model.startswith(('gpt-', 'o1', 'o3', 'o4')) or
                                    any(s in model for s in ('audio', 'image', 'realtime', 'transcribe', 'tts'))):
            continue
        candidate = model not in entries
        entry = entries.get(model) or make_entry(provider, model, config, 'discovered')
        if candidate and model not in MODEL_CONTEXT_WINDOWS:
            entry.context = None
        if not _attributes(record, entry) or not candidate:
            continue
        entry.note = 'unverified' + (': ' + entry.note if entry.note else '')
        entries[model] = entry
        count += 1
    return (provider,), list(entries.values()), {provider: ProviderStatus(True, f'live metadata · {count} unverified candidates')}
