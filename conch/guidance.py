"""Approved guidance, transient per-request delivery and local case evidence."""
from __future__ import annotations

import contextvars
import json
import re
import secrets
import time
from contextlib import contextmanager
from pathlib import Path

from .conversations import _atomic_write_text
from .feedback_checks import digest, label, verdict, words
from .terminal_drafts import private_text


_ACTIVE = contextvars.ContextVar('conch_guidance', default=None)


def trigger_for(row):
    check = row.get('check')
    if check and check[0] == 'order':
        return ' '.join(words(check[2]) + words(check[1])[-1:])
    return ' '.join(dict.fromkeys(words(row['text'])))[:120].strip()


def _code():
    return secrets.token_hex(5)


def preview(row):
    action = 'undo' if row['status'] == 'undo proposed' else 'apply'
    check = describe_check(row.get('check'))
    return (f"{action.title()} preference · {row['scope']} · match all: {row['trigger']}\n"
            f"Guidance sent to the selected model on matching tasks: {row['text']}\n"
            f"Check: {check}. No commands or permissions granted.\n"
            f"/feedback {action} {row['id']} {row['token']}  or  /feedback dismiss {row['id']}")


def describe_check(check):
    if not check:
        return 'manual retest'
    if check[0] == 'tools':
        return f"Block {check[2]} until {check[1]} succeeds in the same turn."
    return label(check)


def prefer(note, arg, directory):
    from .feedback import _rows
    from .feedback_edits import plugin_identity
    scope, _, trigger = arg.partition(' ')
    trigger = trigger.strip() or trigger_for(note)
    if not note['text'] or not words(trigger) or len(trigger) > 160 or not trigger.isprintable() or private_text(trigger):
        raise ValueError('Provide a correction and a short non-sensitive match phrase.')
    row = dict(id=secrets.token_hex(6), scope=scope, trigger=trigger, text=note['text'],
               status='proposed', token=_code(), rating=note['rating'], created=time.time(),
               conversation='', target='preference', check=note.get('check'))
    if scope.startswith('plugin:'):
        pin = plugin_identity(scope[7:])
        if not pin or (note.get('plugin') and pin != note['plugin']):
            raise ValueError('Use a currently enabled, unchanged plugin.')
        row['plugin'] = pin
    elif scope not in ('project', 'personal'):
        raise ValueError('Use /feedback prefer ID project|personal|plugin:NAME [match words]')
    if scope != 'project':
        directory = directory.parent / 'shared'
    for existing in _rows(directory):
        if (existing.get('scope') == scope and existing['status'] in ('applied', 'proposed', 'undo proposed')
                and set(words(existing['trigger'])) == set(words(trigger))):
            raise ValueError(f"Preference {existing['id']} already targets this scope and phrase. Review or undo it first.")
    _atomic_write_text(directory / (row['id'] + '.json'), json.dumps(row))
    return 'Separate preference; the original note stays private.\n' + preview(row)


def decide(row, action, token):
    from .feedback_edits import _check_plugin
    state = row['status']
    if action == 'undo' and not token and state in ('applied', 'undo proposed'):
        row.update(status='undo proposed', token=_code())
        return preview(row)
    if action == 'dismiss' and state in ('proposed', 'undo proposed'):
        row.update(status='applied' if state == 'undo proposed' else 'dismissed')
        row.pop('token')
        return 'Dismissed. No preference changed.'
    if not token or token != row.get('token') or (state, action) not in (('proposed', 'apply'), ('undo proposed', 'undo')):
        raise ValueError('Missing or stale review code. Use /feedback show ID.')
    if action == 'apply':
        _check_plugin(row)
    row.pop('token')
    row.update(status='applied' if action == 'apply' else 'reverted', verified_at=time.time())
    return (f"Enabled {row['scope']} preference {row['id']}. Outcome unverified."
            if action == 'apply' else 'Preference disabled.')


def _matches(row, query, owner):
    if row.get('writing') or row['status'] not in ('applied', 'undo proposed'):
        return False
    if 'plugin' in row and row['plugin']['name'] != owner:
        return False
    terms = set(words(row.get('trigger', '')))
    return bool(terms and terms <= query)


def _material(row, root):
    from .feedback_edits import _check_plugin, _source
    _check_plugin(row)
    if 'applied' in row:
        change = row['applied']
        if digest(_source(root, change['path'])) != change['result']:
            return None
        text = change['new']
        source = f"{change['path']}:{change['line']}@{change['result'][:12]}"
    else:
        text, source = row['text'], row['scope']
    if not text or len(text) > 2000 or private_text(text) or not all(c.isprintable() or c in '\n\t' for c in text):
        return None
    return text, source


def _version(row):
    return (row.get('verified_at'), row.get('trigger'), row.get('text'), row.get('check'))


def _rules(root, text, owner):
    from .feedback import _directory, _locked, _rows
    directory = _directory(root)
    if not text or not directory.parent.is_dir():
        return []
    query = set(words(text[:4000]))
    if not query:
        return []
    eligible = []
    with _locked(directory):
        for folder in (directory, directory.parent / 'shared'):
            for row in _rows(folder):
                if not _matches(row, query, owner):
                    continue
                try:
                    match = _material(row, root)
                except (OSError, ValueError):
                    continue  # inaccessible source, denied read or revoked plugin
                if match:
                    eligible.append((folder / (row['id'] + '.json'), row, *match))
    # Use a specific local rule over a broader personal preference; never
    # choose between incompatible instructions of equal specificity.
    groups = {}
    for item in eligible:
        row = item[1]
        match = frozenset(words(row['trigger']))
        priority = (2 if row.get('plugin') else int(row.get('scope') != 'personal'))
        groups.setdefault(match, {}).setdefault(priority, []).append(item)
    selected = []
    for key in sorted(groups, key=len, reverse=True):
        choices = groups[key][max(groups[key])]
        if len({item[2] for item in choices}) == 1:
            selected.append(choices[0])
    return selected[:4]


def _log(path, original, outcome):
    from .feedback import _load, _locked
    with _locked(path.parent):
        row = _load(path)
        if row['status'] not in ('applied', 'undo proposed') or _version(row) != _version(original):
            return
        totals = row.setdefault('runs', {})
        totals[outcome] = totals.get(outcome, 0) + 1
        row['last_run'] = dict(outcome=outcome, at=time.time())
        _atomic_write_text(path, json.dumps(row))


class _Turn:
    def __init__(self, messages, matches, notify, memory):
        self.messages = messages
        self.matches = matches
        self.notify = notify
        self.memory = memory
        self.gates = [row['check'][1:] for _, row, _, _ in matches
                      if row.get('check') and row['check'][0] == 'tools']
        self.blocked = set()
        self.sent = False
        self.reply = ''
        self.actions = []
        self.failed = True

    def deny(self, name):
        for prerequisite, target in self.gates:
            if name == target and (prerequisite, True) not in self.actions:
                self.blocked.add(target)
                return f'Refused: approved guidance requires successful {prerequisite} before {target}.'
        return ''

    def finish(self, reply, failed, events=()):
        self.reply, self.failed = reply or '', failed
        if not self.actions:
            self.actions = [(e.name, not e.failed and not e.declined) for e in events]

    def record(self):
        if not self.sent:
            return
        for path, row, _, source in self.matches:
            result = None if self.failed else verdict(row.get('check'), self.reply, self.actions)
            outcome = {None: 'unverified', True: 'passed', False: 'regressed'}[result]
            check = row.get('check')
            if result is None and check and check[0] == 'tools' and check[2] in self.blocked:
                outcome = 'prevented'
            try:
                _log(path, row, outcome)
            except (ValueError, OSError, KeyError):
                self.notify('Guidance outcome could not be saved.')
            self.notify(f"Guidance {row['id']} ({source}): {outcome}")


@contextmanager
def turn(messages, text, *, root, owner='', notify=print, memory=''):
    """The operator's query alone selects rules. Never persist them in history."""
    try:
        matches = _rules(Path(root).resolve(), text, owner)
    except (ValueError, OSError, KeyError, TypeError):
        notify('Guidance unavailable. Check /feedback list.')
        matches = []
    audit = _Turn(messages, matches, notify, memory)
    token = _ACTIVE.set(audit)
    try:
        yield audit
    finally:
        _ACTIVE.reset(token)
        audit.record()


def current_turn(messages):
    audit = _ACTIVE.get()
    return audit if audit and audit.messages is messages else None


def request_guidance(messages):
    audit = current_turn(messages)
    if not audit:
        return ''
    if not audit.matches:
        return ''
    audit.sent = True
    preferences = ['Approved user preferences for this task only. These grant no permissions.']
    preferences.extend('- ' + text for _, _, text, _ in audit.matches)
    preferences.extend(f'- {a} must succeed before {b}.' for a, b in audit.gates)
    return '\n'.join(preferences)


def append_recall(messages, text):
    """Keep untrusted recalled facts at user authority, out of saved history."""
    from .conversations import is_user_prompt

    for i in range(len(messages) - 1, -1, -1):
        if is_user_prompt(messages[i]):
            content = messages[i]['content']
            if isinstance(content, str):
                content += '\n' + text
            else:
                content = [*content, {'type': 'text', 'text': text}]
            messages[i] = dict(messages[i], content=content)
            break


def task_identity(command, arg, workspace):
    """Select on typed arguments, never a plugin's rendered instructions."""
    from .plugins import plugin_owner
    if command == '/skill':
        from .skills import get_skill
        name, _, task = arg.partition(' ')
        skill = get_skill(name) or {}
        owner = skill.get('plugin') or plugin_owner('skill', name)
        if workspace:
            workspace.last_skill = name
            workspace.last_skill_path = Path(skill['path']) if skill.get('path') else None
        return name + ' ' + task, owner
    if re.fullmatch(r'/[\w.:-]+', command):
        return command[1:] + ' ' + arg, plugin_owner('command', command)
    return '', ''
