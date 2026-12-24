"""Specialist contracts and the human-facing /agents command grammar."""
from __future__ import annotations

import json
import math
import re

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool}
_FIELD = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,47}")
SCHEMA = {
    "type": "object",
    "description": "Exact required result fields mapped to JSON types, e.g. {findings:'string[]',count:'integer'}",
    "additionalProperties": {"type": "string", "enum": [*_TYPES, *(name + '[]' for name in _TYPES)]},
}


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON field")
    return value


def parse_json(text):
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("expected valid JSON") from exc


def schema(value):
    if not isinstance(value, dict) or not 1 <= len(value) <= 32 or not all(
            isinstance(k, str) and _FIELD.fullmatch(k) and v in SCHEMA['additionalProperties']['enum']
            for k, v in value.items()):
        raise ValueError("result_schema needs 1–32 named fields: string, integer, number, boolean or type[]")
    return dict(value)


def typed_result(text, contract):
    """Validate the actual final reply, not a model's claim about its shape."""
    if not isinstance(text, str) or len(text) > 64000:
        raise ValueError("expected a JSON reply up to 64000 characters")
    result = parse_json(text)
    if not isinstance(result, dict) or result.keys() != contract.keys():
        raise ValueError("reply must contain exactly the result_schema fields")
    for field, kind in contract.items():
        array = kind.endswith('[]')
        values = result[field] if array else [result[field]]
        expected = _TYPES[kind.removesuffix('[]')]
        if not isinstance(values, list) or any(
                not isinstance(value, expected) or (type(value) is bool and expected is not bool)
                or (type(value) is float and not math.isfinite(value)) for value in values):
            raise ValueError(f"{field} must be {kind}")
    return result


def profile(name, data):
    from .fanout import EFFORTS
    if not isinstance(name, str) or not _FIELD.fullmatch(name):
        raise ValueError("specialist names start with a letter, then letters, digits, _ or - (max 48)")
    if not isinstance(data, dict) or data.keys() - {'instructions', 'mode', 'effort', 'result_schema'}:
        raise ValueError("profile accepts only instructions, mode, effort and result_schema")
    text = data.get('instructions')
    if not isinstance(text, str) or not text.strip() or len(text) > 8000:
        raise ValueError("supply 1–8000 characters of specialist instructions")
    if data.get('mode', 'explore') not in ('explore', 'coding'):
        raise ValueError("specialist mode must be explore or coding")
    if 'effort' in data and data['effort'] not in EFFORTS:
        raise ValueError("specialist effort must be light, standard or heavy")
    if 'result_schema' in data:
        schema(data['result_schema'])
    return dict(data, instructions=text.strip(), mode=data.get('mode', 'explore'))


def apply_profile(task, name, specialist):
    if task.get('mode') and task['mode'] != specialist['mode']:
        raise ValueError("specialist mode differs from task; submit a matching task")
    required = specialist.get('result_schema')
    if required and task.get('result_schema', required) != required:
        raise ValueError("specialist result_schema differs from task")
    return {**specialist, **task, 'specialist': name, 'instructions': specialist['instructions'],
            'mode': specialist['mode']}


HELP = '''/agents [job-id] · interactive job board
/agents profiles | profile NAME {"instructions":"...","mode":"explore","effort":"heavy","result_schema":{"issues":"string[]"}} | forget NAME
/agents spawn {"task":"...","specialist":"NAME"} (or JSON array; coding needs files; depends_on consumes summaries, patch_from pins coding snapshots)
/agents list | status ID | inspect ID | diff ID | send ID TEXT | pause ID | resume ID [TEXT] | cancel ID | retry ID [TEXT]
/agents reassign ID NAME [TEXT] (restarts private work, discarding unverified edits)
/agents review ID [TEXT] | resolve ID,ID [TEXT] | integrate ID[,ID...]
Paused workers resume in place. Finished or interrupted workers restart with a new ID and current permissions.'''


def command(client, arg, busy):
    action, _, rest = arg.strip().partition(' ')
    rest = rest.strip()
    if not action or re.fullmatch(r'j[1-9][0-9]*', action):
        return None
    if action in ('help', '?'):
        return HELP
    name, _, body = rest.partition(' ')
    if action in ('profile', 'forget'):
        value = profile(name, parse_json(body)) if action == 'profile' else None
        return client._board.set_profile(name, value)
    if action == 'spawn':
        if busy:
            raise ValueError('use spawn between turns')
        value = parse_json(rest)
        return client._submit({'tasks': value if isinstance(value, list) else [value]}, True)
    if action not in ('list', 'profiles', 'status', 'inspect', 'diff', 'send', 'cancel', 'pause',
                      'resume', 'retry', 'reassign', 'review', 'resolve', 'integrate'):
        return HELP
    if busy and action in ('review', 'resolve', 'integrate'):
        raise ValueError(f'use {action} between turns')
    args = {'id': name}
    if action in ('resolve', 'integrate'):
        args = {'ids': name.split(',')}
    if action == 'reassign':
        args['specialist'], _, body = body.strip().partition(' ')
    if body and action not in ('send', 'resume', 'retry', 'reassign', 'resolve', 'review'):
        raise ValueError('unexpected argument; see /agents help')
    return client._control(action, dict(args, message=body.strip()), busy=busy)
