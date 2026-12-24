"""Offline /memory review: preview, pinned confirmation, verify, undo."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import secrets
import time

from . import memory_state as state
from .memory import _checked, _conflicts, _expired, _now, _public, _withheld
from .semantic import semantic_rank

_HELP = '''Local memory · session | project | personal | operational
  /memory list [SCOPE] | search WORDS | export [SCOPE] (JSON to this terminal)
  /memory add SCOPE TEXT      preview a new fact
  /memory correct ID TEXT     preview a replacement
  /memory expire ID 7d        duration in m/h/d/w, now or never
  /memory review [ID]         inspect pending changes
  /memory apply ID CODE       confirm the exact preview
  /memory undo ID [CODE]      preview, then reverse the last change
  /memory dismiss ID          discard a pending change
  /memory delete ID           permanently remove text, review and undo data
Use “key: value” for conflict detection. Conflicting facts are withheld from recall.
Use list legacy for pre-scope model notes; these are never recalled automatically.'''
_STALE = 'Missing or stale approval. Review or propose the change again.'


def _split(text):
    parts = text.split(None, 1)
    return (parts[0], parts[1] if len(parts) > 1 else '') if parts else ('', '')


def _id(key):
    if not re.fullmatch(r'#?[1-9][0-9]{0,18}', key):
        raise ValueError('Choose an ID from /memory list.')
    return int(key.lstrip('#'))


def _expiry(text):
    if text == 'never':
        return None
    if text == 'now':
        return int(time.time())
    match = re.fullmatch(r'([1-9][0-9]{0,7})([mhdw])', text)
    if match:
        duration = int(match[1]) * {'m': 60, 'h': 3600, 'd': 86400, 'w': 604800}[match[2]]
        if duration <= 3650 * 86400:
            return int(time.time()) + duration
    raise ValueError('Use now, never or a duration up to ten years (e.g. 30m, 6h, 7d, 2w).')


def _describe(row):
    text = json.dumps(row['content'], ensure_ascii=False)
    if 'expires_at' in row:
        when = datetime.fromtimestamp(row['expires_at'], timezone.utc).isoformat()
        text += ' · expires ' + when
    return text


def _label(row):
    return f"#{row['id']} {row['scope']} via {row['source']} · {row['created_at']}"


def _inventory(memory, action, arg):
    if action != 'search' and arg and arg not in (*state.SCOPES, 'legacy'):
        raise ValueError('Choose session, project, personal, operational or legacy.')
    if action == 'search' and not arg:
        raise ValueError('Use /memory search WORDS.')
    rows = []
    lines = []
    for row in state.read(memory._path)['entries']:
        if (not memory._visible(row) or row.get('draft')
                or row['scope'] == 'legacy' and arg != 'legacy' and action != 'list'):
            continue
        if _withheld(row):
            if action == 'list' and (not arg or row['scope'] == arg):
                lines.append(f"#{row['id']} {row['scope']} · unsafe text withheld; /forget {row['id']}")
            continue
        rows.append(row)
    conflicts = _conflicts(rows)
    if action == 'search':
        rows = [row for row in rows if not _expired(row) and row['scope'] != 'legacy']
        hits = semantic_rank(arg, [row['content'] for row in rows], 20)
        rows = [rows[i] for i, _ in hits]
    elif arg:
        rows = [row for row in rows if row['scope'] == arg]
    if action == 'export':
        return json.dumps([_public(row) for row in rows], indent=2)
    for row in rows:
        label = _label(row)
        if 'updated_at' in row:
            label += ' · reviewed ' + row['updated_at']
        if _expired(row):
            label += ' · expired'
        if row['id'] in conflicts:
            label += ' · conflicts with ' + ', '.join(f'#{i}' for i in conflicts[row['id']])
        if 'edit' in row:
            label += ' · pending review'
        lines.append(label + ' · ' + _describe(row))
    return '\n'.join(lines) or 'No matching memories.'


def _values(row):
    return {k: row[k] for k in ('content', 'expires_at', 'updated_at') if k in row}


def _result(row, values):
    """Edits may never reassign the owner, source, id or creation time."""
    if values is None:
        return None
    if (not isinstance(values, dict) or not isinstance(values.get('content'), str)
            or set(values) - {'content', 'expires_at', 'updated_at'}
            or type(values.get('expires_at', 0)) is not int
            or not 0 <= values.get('expires_at', 0) < 253402300800
            or not isinstance(values.get('updated_at', ''), str)):
        raise ValueError(_STALE)
    target = _public(row)
    target.pop('expires_at', None)
    target.pop('updated_at', None)
    target.update(values)
    _checked(target['content'])
    if _withheld(target):
        raise ValueError('Sensitive memory withheld.')
    return target


def _review(row, rows, *, proposal=None):
    """Bind one-use codes to both versions and the conflicts seen in preview."""
    edit = proposal if proposal is not None else row.get('edit')
    if not isinstance(edit, dict) or edit.get('action') not in ('apply', 'undo') or 'values' not in edit:
        raise ValueError(_STALE)
    action = edit['action']
    target = _result(row, edit['values'])
    if target is None and action != 'undo':
        raise ValueError(_STALE)
    conflicts = []
    if target:
        peers = [item for item in rows if item['id'] != row['id'] and item['scope'] != 'legacy'
                 and not _withheld(item)]
        conflicts = _conflicts([*peers, target]).get(row['id'], [])
    revision = state.digest([_public(row), row.get('draft'), row.get('undo'), action, target, conflicts])
    if proposal is not None:
        edit.update(revision=revision, code=secrets.token_hex(5))
        row['edit'] = edit
    if edit.get('revision') != revision or not re.fullmatch('[0-9a-f]{10}', str(edit.get('code'))):
        raise ValueError(_STALE)
    key = row['id']
    lines = [_label(row), '- ' + ('(absent)' if row.get('draft') else _describe(row)),
             '+ ' + (_describe(target) if target else '(delete)')]
    if conflicts:
        lines.append('Conflict; recall withheld until resolved: ' + ', '.join(f'#{i}' for i in conflicts))
    lines.append(f"/memory {action} {key} {edit['code']}  or  /memory dismiss {key}")
    return '\n'.join(lines), target


def _change(row, rows, action, detail):
    if _withheld(row):
        raise ValueError('Sensitive memory withheld. Use /forget to remove it.')
    if action == 'undo' and not detail:
        history = row.get('undo')
        if (not isinstance(history, dict) or 'values' not in history
                or history.get('revision') != state.digest(_public(row))):
            raise ValueError('No verified change to undo, or this memory changed.')
        values = history['values']
    elif action in ('correct', 'add', 'expire'):
        values = _values(row)
        if action == 'correct':
            values['content'] = _checked(detail)
        if action == 'expire':
            expires = _expiry(detail)
            if expires is None:
                values.pop('expires_at', None)
            else:
                values['expires_at'] = expires
        if action != 'add' and values == _values(row):
            raise ValueError('No change to review.')
        action = 'apply'
    else:
        raise ValueError('See /memory help.')
    preview, _ = _review(row, rows, proposal={'action': action, 'values': values})
    return preview


def _commit(row, rows, data, action, code):
    if _withheld(row):
        raise ValueError('Sensitive memory withheld. Use /forget to remove it.')
    _, target = _review(row, rows)
    edit = row['edit']
    if action != edit['action'] or code != edit['code']:
        raise ValueError(_STALE)
    key = row['id']
    if target is None:
        data['entries'].remove(row)
    else:
        if action == 'apply':
            target['updated_at'] = _now()
            target['undo'] = {'values': None if row.get('draft') else _values(row),
                              'revision': state.digest(target)}
        row.clear()
        row.update(target)
    if action == 'undo':
        return f'Verified reversal of memory #{key}.'
    return f'Verified memory #{key}. Preview reversal: /memory undo {key}'


def dispatch(memory, arg):
    action, rest = _split(arg.strip())
    if action in ('', 'help', '--help', '-h'):
        return _HELP
    if action in ('list', 'search', 'export'):
        return _inventory(memory, action, rest)
    if action == 'review':
        key = _id(rest) if rest else None
        rows = [r for r in state.read(memory._path)['entries'] if memory._visible(r)]
        lines = []
        for row in rows:
            if 'edit' not in row or (key and row['id'] != key):
                continue
            try:
                if _withheld(row):
                    raise ValueError(_STALE)
                lines.append(_review(row, rows)[0])
            except ValueError:
                lines.append(f"Stale or unsafe change. Use /memory dismiss {row['id']}.")
        return '\n'.join(lines) or 'No pending changes.'
    first, detail = _split(rest)
    if action not in ('add', 'correct', 'expire', 'apply', 'undo', 'delete', 'dismiss'):
        raise ValueError('See /memory help.')
    if action in ('delete', 'dismiss') and detail:
        raise ValueError('Choose one ID.')
    with state.transaction(memory._path) as data:
        rows = [r for r in data['entries'] if memory._visible(r)]
        if action == 'add':
            row = memory._new(data, detail, 'user', first)
            row['draft'] = True
        else:
            key = _id(first)
            row = next((r for r in rows if r['id'] == key), None)
            if row is None:
                raise ValueError('No such memory in this context.')
        if action == 'delete':
            data['entries'].remove(row)
            return f'Deleted memory #{key} and its review history.'
        if action == 'dismiss':
            if 'edit' not in row:
                raise ValueError('No pending change.')
            del row['edit']
            if row.get('draft'):
                data['entries'].remove(row)
            return 'Dismissed. No fact changed.'
        if action == 'apply' or (action == 'undo' and detail):
            return _commit(row, rows, data, action, detail)
        return _change(row, rows, action, detail)
