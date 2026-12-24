"""Local operator feedback. Never infer approval or forward a note to a model."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

from .conversations import _atomic_write_text, _state_dir
from .terminal_drafts import private_text

_HELP = '''Notes stay local. Only approved guidance goes to the model on matching tasks.
  /feedback [wrong|helpful|blocked] [@target] WHAT SHOULD HAPPEN
  /feedback targets | list | show ID | dismiss ID | forget ID
  /feedback sources [FILE]               find attached docs or see numbered steps
  /feedback plan ID [#N]                 correct a pending step, never run it
  /feedback propose ID [FILE:LINE [TEXT]]  locate and preview an improvement
  /feedback prefer ID project|personal|plugin:NAME [match words]
  /feedback check ID order A before B | tools A before B | contains TEXT | excludes TEXT
  /feedback verify ID                     test the latest reply or tool sequence
  /feedback apply ID CODE                apply the reviewed change and verify
  /feedback undo ID [CODE]               preview, then confirm reversal
  /feedback report ID [REPRODUCTION]     preview an offline report
  /feedback export ID CODE               save exactly the preview locally
  /feedback outcome ID fixed|regressed   record a manual retest result
  /feedback stats                        local outcomes; no telemetry
Targets: @reply:N (last reply by default), @tool:N, @step:N, @worker:ID,
         @plugin:NAME, @job:ID. No target or reply yet? Leave a workspace note.'''
_ID = re.compile('[0-9a-f]{12}')
_RATINGS = ('wrong', 'helpful', 'blocked')


def _directory(root):
    return _state_dir().parent / 'feedback' / hashlib.sha256(os.fsencode(root)).hexdigest()


@contextmanager
def _locked(directory):
    for folder in (directory.parent, directory, directory.parent / 'shared'):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('The feedback directory must be private and not a link.')
    fd = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Feedback is being reviewed in another shell.') from None
        yield
    finally:
        os.close(fd)


def _load(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise ValueError('No such feedback in this workspace.') from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Unsafe feedback file.')
    row = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(row, dict) or row.get('id') != path.stem:
        raise ValueError('Feedback identity changed.')
    return row


def _rows(directory):
    for path in directory.glob('*.json'):
        if _ID.fullmatch(path.stem):
            yield _load(path)


def _split(text):
    pieces = text.split(None, 1)
    return (pieces[0], pieces[1] if len(pieces) > 1 else '') if pieces else ('', '')


def _pin(plugin):
    from .plugin_api import _identity
    return _identity(plugin)


def _targets(messages, clients, workspace):
    replies = sum(m.get('role') == 'assistant' and bool(m.get('content')) for m in messages)
    targets = {f'reply:{i}': {} for i in range(1, replies + 1)}
    if workspace:
        for event in workspace.history.snapshot():
            targets[f'tool:{event.number}'] = {'stage': event.name}
    if clients.get('todo_list'):
        for step in clients['todo_list'].snapshot():
            targets[f"step:{step['id']}"] = {'step_hash': _step_hash(step), 'stage': step['status']}
    if clients.get('fan_out'):
        for job in clients['fan_out'].jobs():
            targets[f"worker:{job['id']}"] = {'stage': job['status']}
    return targets, f'reply:{replies}' if replies else 'workspace'


def _step_hash(step):
    identity = [step[k] for k in ('id', 'text', 'status', 'owner')]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _target(key, messages, clients, workspace):
    if key.startswith('plugin:'):
        from .plugin_store import list_plugins
        from .feedback_edits import plugin_identity
        for plugin in list_plugins():
            if key == 'plugin:' + plugin['name']:
                return key, {'plugin': plugin_identity(plugin['name']) or _pin(plugin)}
    elif key.startswith('job:'):
        from . import plugin_api
        path = plugin_api._path(key[4:])
        job = plugin_api._load(path)
        if plugin_api._integrity_error(path, job):
            raise ValueError('The job changed; check /plugin jobs.')
        return key, {'plugin': _pin(job['proposal']['plugin']), 'stage': job['status']}
    else:
        targets, default = _targets(messages, clients, workspace)
        key = key or default
        if key == 'workspace' or key in targets:
            details = targets.get(key, {})
            if workspace and (key == default or key.startswith('tool:')):
                events = workspace.history.turn_events()
                if key == default or any(key == f'tool:{e.number}' for e in events):
                    details['actions'] = [(e.name, not e.failed and not e.declined) for e in events
                                          if re.fullmatch(r'[\w.:-]{1,128}', e.name) and not private_text(e.name)]
            if workspace and key == default:
                skill = getattr(workspace, 'last_skill', '')
                if skill and not private_text(skill):
                    details['skill'] = skill
                owner = getattr(workspace, 'last_plugin', '')
                if owner:
                    from .feedback_edits import plugin_identity
                    pin = plugin_identity(owner)
                    if pin:
                        details['plugin'] = pin
            return key, details
    raise ValueError('Unknown target. Try /feedback targets, /plugin list or /plugin jobs.')


def _summary(row):
    when = time.strftime('%Y-%m-%d %H:%M', time.localtime(row['created']))
    return (f"{row['id']}  {when}  {row['rating']} @{row.get('scope', row['target'])}  {row['status']}"
            + (f" · {row['outcome']}" if row.get('outcome') else ''))


def _record(directory, arg, conversation, messages, clients, workspace):
    rating, text = _split(arg)
    if rating not in _RATINGS:
        rating, text = 'wrong', arg
    target = ''
    if text.startswith('@'):
        target, text = _split(text)
        target = target[1:]
    if len(text) > 2000 or (text and not text.isprintable()) or private_text(text):
        raise ValueError('Use up to 2000 printable characters without credentials. Nothing saved.')
    target, details = _target(target, messages, clients, workspace)
    from .feedback_checks import digest, infer
    fingerprint = digest(' '.join(text.lower().split())) if text else ''
    history = [r for r in _rows(directory) if r.get('plugin') == details.get('plugin')]
    same = [r for r in history if r['conversation'] == conversation and r['target'] == target
            and r['status'] in ('open', 'proposed')]
    for row in same:
        if row['rating'] == rating and row['text'] == text and row.get('step_hash') == details.get('step_hash'):
            row['repeats'] = row.get('repeats', 0) + 1
            _atomic_write_text(directory / (row['id'] + '.json'), json.dumps(row))
            return 'Already recorded: ' + _summary(row)
    key = secrets.token_hex(6)
    record = dict(id=key, created=time.time(), conversation=conversation, target=target,
                  text=text, rating=rating, status='open', **details)
    record.update(fingerprint=fingerprint, check=infer(text))
    if fingerprint and rating in ('wrong', 'blocked'):
        previous = next((r for r in history if r.get('fingerprint') == fingerprint
                         and r['rating'] == rating), None)
        if previous:
            record['repeat_of'] = previous['id']
    if target.startswith('reply:'):
        replies = (m['content'] for m in messages if m.get('role') == 'assistant' and m.get('content'))
        reply = next(value for i, value in enumerate(replies, 1) if i == int(target[6:]))
        if isinstance(reply, str):
            record['example'] = digest(reply)
    _atomic_write_text(directory / (key + '.json'), json.dumps(record))
    lines = ['Saved locally: ' + _summary(record)]
    if same:
        lines.append('Other feedback on this target; compare before applying: ' + ', '.join(r['id'] for r in same))
    if text and target.startswith('step:') and details['stage'] == 'pending':
        lines.append(f'Correct this pending step: /feedback plan {key}')
    if record.get('repeat_of'):
        lines.append('Repeat correction: ' + record['repeat_of'])
    lines.append(f'Find and preview a fix: /feedback propose {key}  ·  /feedback show {key}')
    return '\n'.join(lines)


def _correct(row, arg, conversation, todo):
    if not row['text']:
        raise ValueError('A rating alone cannot replace a step. Give a correction first.')
    if not todo or not conversation or row['conversation'] != conversation:
        raise ValueError('Resume the original conversation to correct its plan.')
    if row['status'] not in ('open', 'proposed') or row.get('corrected'):
        raise ValueError('This feedback is closed or already used to correct the plan.')
    target = 'step:' + arg.lstrip('#') if arg else row['target']
    generation, steps = todo.view()
    step = next((s for s in steps if f"step:{s['id']}" == target), None)
    if not step or step['status'] != 'pending':
        raise ValueError('Choose a pending step with /feedback plan ID #N. No work was run.')
    if target == row['target'] and row.get('step_hash') != _step_hash(step):
        raise ValueError('Step changed since feedback. Review /plan first.')
    todo.user_change(generation, step, 'edit', item=row['text'])
    row['corrected'] = target
    return f"Corrected #{step['id']} in /plan. No work was run."


def _stats(rows):
    repeated = sum(r.get('repeats', 0) + int('repeat_of' in r) for r in rows if r['rating'] != 'helpful')
    passed, regressed, unknown, blocked = (sum(r.get('runs', {}).get(k, 0) for r in rows)
                                           for k in ('passed', 'regressed', 'unverified', 'prevented'))
    elapsed = [r['verified_at'] - r['created'] for r in rows if r['status'] == 'applied']
    duration = f'{sum(elapsed) / len(elapsed):.0f}s' if elapsed else 'unknown'
    counts = ' · '.join(f"{status}: {sum(r['status'] == status for r in rows)}" for status in
                        ('open', 'proposed', 'applied', 'undo proposed', 'reverted', 'dismissed'))
    return (f'{counts}\nRepeat corrections: {repeated} · Mean time to applied change: {duration}\n'
            f'Reuse checks: {passed} passed · {regressed} regressed · {unknown} unverified · {blocked} prevented\n'
            f"Manual retests: {sum(r.get('outcome') == 'fixed' for r in rows)} fixed · "
            f"{sum(r.get('outcome') == 'regressed' for r in rows)} regressed. An edit is not a retest.")


def _dispatch(directory, root, action, rest, arg, conversation, messages, clients, workspace):
    if action == 'sources':
        if rest:
            from .feedback_edits import _source
            lines = _source(root, rest).splitlines()
            return '\n'.join(f'{n:4}  {line}' for n, line in enumerate(lines, 1)) or 'Empty document.'
        from .config import loaded_project_instruction_files
        paths = workspace.sources.attached_documents() if workspace else []
        return '\n'.join(['Attached documents: ' + (', '.join(paths) or 'none'),
                          'Project instructions: ' + (', '.join(loaded_project_instruction_files()) or 'none'),
                          'Inspect current lines: /feedback sources FILE'])
    if action in ('list', 'stats'):
        rows = sorted((*_rows(directory), *_rows(directory.parent / 'shared')),
                      key=lambda row: row['created'], reverse=True)
        if action == 'stats':
            return _stats(rows)
        return '\n'.join(map(_summary, rows)) or 'No local feedback for this workspace.'
    if action not in ('show', 'plan', 'propose', 'apply', 'undo', 'dismiss', 'forget', 'report',
                      'export', 'outcome', 'check', 'verify', 'prefer'):
        return _record(directory, arg, conversation, messages, clients, workspace)
    key, detail = _split(rest)
    if not _ID.fullmatch(key) or (action in ('show', 'forget', 'dismiss') and detail):
        raise ValueError('Use the full ID from /feedback list. See /feedback help.')
    from . import guidance
    path = directory / (key + '.json')
    if not path.exists():
        path = directory.parent / 'shared' / path.name
    row = _load(path)

    def save(data):
        _atomic_write_text(path, json.dumps(data))

    from . import feedback_edits as edits
    if action == 'forget':
        if 'report' in row:
            from .feedback_report import remove
            remove(row, directory)
        path.unlink()
        return 'Forgot feedback and local report. Applied edits were not reverted.'
    if row.get('writing'):
        reply = edits.recover(row, root)
    elif action == 'prefer' and not row.get('scope'):
        return guidance.prefer(row, detail, directory)
    elif row.get('scope') and action in ('apply', 'undo', 'dismiss'):
        reply = guidance.decide(row, action, detail)
    elif action in ('check', 'verify'):
        reply = _test_case(row, action, detail, messages, workspace)
    elif action == 'show':
        lines = [_summary(row), row['text']]
        if row.get('scope') and row.get('token'):
            lines.append(guidance.preview(row))
        if row.get('trigger'):
            lines.append('Match all: ' + row['trigger'])
        if row.get('check'):
            from .feedback_checks import label
            lines.append('Check: ' + label(row['check']))
        if row.get('runs'):
            lines.append('Reuse checks: ' + json.dumps(row['runs']))
        if row.get('last_test'):
            lines.append('Last test: ' + row['last_test'])
        if row.get('corrected'):
            lines.append('Plan updated: ' + row['corrected'])
        if row.get('edit'):
            lines.append(edits._preview(row))
        if row.get('applied'):
            change = row['applied']
            lines.append(f"{change['path']}:{change['line']} · verified edit {change['result'][:12]}")
            if row['status'] == 'applied':
                lines.append('/feedback undo ' + key)
        return '\n'.join(lines)
    elif action == 'plan':
        reply = _correct(row, detail, conversation, clients.get('todo_list'))
    elif action == 'propose':
        reply = edits.propose(row, root, detail, workspace)
    elif action == 'undo' and not detail:
        reply = edits.reverse(row, root)
    elif action in ('apply', 'undo'):
        reply = edits.commit(row, root, action, detail, clients.get('edit_file'), save)
    elif action == 'dismiss':
        if row['status'] not in ('open', 'proposed', 'undo proposed'):
            raise ValueError('No pending suggestion. Use undo for a verified change.')
        row.pop('edit', None)
        row['status'] = 'applied' if 'applied' in row else 'dismissed'
        reply = 'Dismissed. No file changed.'
    elif row.get('scope') and action != 'outcome':
        raise ValueError('Use show, apply, dismiss, undo or forget for preferences.')
    elif action == 'outcome':
        if detail not in ('fixed', 'regressed'):
            raise ValueError('Use /feedback outcome ID fixed|regressed after a manual retest.')
        row.update(outcome=detail, retested_at=time.time())
        reply = 'Recorded manual retest: ' + detail
    else:
        from . import feedback_report
        handler = feedback_report.export if action == 'export' else feedback_report.preview
        reply = handler(row, detail, directory)
    save(row)
    return reply


def _test_case(row, action, detail, messages, workspace):
    from .feedback_checks import digest, label, parse_check, verdict
    if action == 'check':
        if row['status'] not in ('open', 'proposed') or row.get('scope'):
            raise ValueError('Set the check on the original note before applying.')
        row['check'] = parse_check(detail)
        row.pop('edit', None)
        row['status'] = 'open'
        return 'Check set; preview again: ' + label(row['check'])
    check = row.get('check')
    if not check:
        raise ValueError('No automatic assertion. Set /feedback check ID before applying, or record a manual outcome.')
    replies = [m.get('content') for m in messages if m.get('role') == 'assistant'
               and isinstance(m.get('content'), str) and m['content']]
    events = workspace.history.turn_events() if workspace else ()
    actions = [(e.name, not e.failed and not e.declined) for e in events]
    current = verdict(check, replies[-1] if replies else '', actions)
    original = next((r for r in replies if digest(r) == row.get('example')), '')
    baseline = verdict(check, original, row.get('actions', ()))
    result = {None: 'unverified', False: 'failed', True: 'passed'}
    evidence = 'tools' if check[0] == 'tools' else 'reply'
    row['last_test'] = (f'{label(check)} · original: {result[baseline]} · '
                        f'latest {evidence}: {result[current]}')
    return row['last_test']


def reviewed_sources(root, documents):
    """Local provenance only; never put a note, target or record into chat."""
    directory = _directory(root)
    if not directory.is_dir():
        return []
    try:
        with _locked(directory):
            return [f"{edit['path']}:{edit['line']} · reviewed revision {edit['result'][:12]}"
                    for record in _rows(directory)
                    if record.get('applied') and record.get('status') in ('applied', 'undo proposed')
                    and not record.get('writing')
                    for edit in (record['applied'],)
                    if documents.get(edit['path']) == edit['result']]
    except (ValueError, OSError, KeyError):
        # Optional provenance must not block an otherwise valid attachment.
        return []


def command(arg, *, conversation='', messages=(), clients=None, workspace=None):
    """Handle a local command without adding a message to chat or starting work."""
    clients = clients or {}
    action, rest = _split(arg)
    if action in ('', 'help', '-h', '--help'):
        print(_HELP)
        return 0
    if action == 'targets':
        choices, default = _targets(messages, clients, workspace)
        print(f'Default: @{default}. Use /plugin list or /plugin jobs for plugin targets.')
        for name, details in choices.items():
            print(f"  @{name} {details.get('stage', '')}")
        return 0
    files = clients.get('edit_file')
    root = Path(files.cwd if files else os.getcwd()).resolve()
    directory = _directory(root)
    try:
        with _locked(directory):
            result = _dispatch(directory, root, action, rest, arg, conversation, messages, clients, workspace)
            print(''.join(c for c in result if c.isprintable() or c in '\n\t'))
        return 0
    except (OSError, UnicodeError, json.JSONDecodeError):
        print('Feedback: cannot safely read or save. Check permissions and the current file before retrying.')
    except ValueError as exc:
        print('Feedback: ' + ''.join(c for c in str(exc) if c.isprintable()))
    return 1


def main(argv):
    # No provider startup, plugin import or configured hooks for ordinary notes.
    clients = {}
    if argv and argv[0] in ('apply', 'undo') and len(argv) == 3:
        import sys
        if not sys.stdin.isatty():
            print('Apply from an interactive terminal.')
            return 1
        from .config import load_config
        from .filetools import FileToolsClient
        clients['edit_file'] = FileToolsClient(config=load_config())
    return command(' '.join(argv), clients=clients)
