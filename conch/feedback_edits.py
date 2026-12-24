"""One reviewed instruction change. Never replay a write after interruption."""
from __future__ import annotations

import os
from pathlib import Path
import re
import secrets
import time

from .context_sources import _read
from .filetools import _sensitive_context, system_path_reason
from .feedback_checks import digest as _digest, replay, suggest
from .plugin_store import state_path
from .terminal_drafts import private_text


def _source(root, name):
    path = root / name
    store = state_path().parent.resolve()
    if (path.suffix.casefold() not in {'.md', '.mdc', '.txt', '.rst'} or ':' in name
            or path.is_relative_to(store) or system_path_reason(str(path))):
        raise ValueError('Choose a workspace Markdown, text or RST document, not an installed snapshot.')
    text = _read(root, name, _sensitive_context(), encoding='utf-8')
    if text.startswith('\ufeff'):
        raise ValueError('Use a UTF-8 document without a byte order mark.')
    if not os.access(path, os.W_OK) or not path.stat().st_mode & 0o222:
        raise ValueError('Read-only source. Use a writable copy or send a report to the maintainer.')
    if private_text(text):
        raise ValueError('Sensitive document; no excerpt or change saved.')
    return text


def plugin_identity(name):
    """Recompute the job's transitive pins without importing plugin code."""
    from .plugin_store import _graph, active_plugins
    from .plugin_api import _identity

    records = {item['name']: item for item in active_plugins()}
    if name not in records:
        return None
    graph = _graph(records, strict=True)
    pins = {}
    pending = list(graph[name])
    while pending:
        dependency = pending.pop()
        if dependency not in pins:
            pins[dependency] = records[dependency]['digest']
            pending.extend(graph[dependency])
    result = _identity(records[name])
    if pins:
        result['dependency_digests'] = pins
    return result


def _check_plugin(row):
    if 'plugin' in row and plugin_identity(row['plugin']['name']) != row['plugin']:
        raise ValueError('The plugin is inactive or changed. No instructions changed.')


def _line(text, number):
    lines = text.splitlines(keepends=True)
    if not 1 <= number <= len(lines):
        raise ValueError('Line outside document.')
    old = lines[number - 1].rstrip('\r\n')
    if not old.strip() or len(old) > 2000 or not old.replace('\t', ' ').isprintable():
        raise ValueError('Choose a nonempty, printable instruction line of at most 2000 characters.')
    return lines, old


def _replace(text, number, old, new):
    lines, _ = _line(text, number)
    for i, (before, after) in enumerate(zip(old.split('\n'), new.split('\n')), number - 1):
        if i >= len(lines) or lines[i].rstrip('\r\n') != before:
            raise ValueError('The selected step changed. Review it again.')
        lines[i] = after + lines[i][len(before):]
    return ''.join(lines)


def _preview(row):
    edit = row['edit']
    action = edit['action']
    before = edit['old'].replace('\n', '\n- ')
    after = edit['new'].replace('\n', '\n+ ')
    reuse = ''
    if action == 'apply' and row.get('trigger'):
        reuse = f"On future matching tasks ({row['trigger']}), send the revised step to the model.\n"
    if action == 'apply' and row.get('check') and row['check'][0] == 'tools':
        from .guidance import describe_check
        reuse += describe_check(row['check']) + '\n'
    return (f"{action.title()} · {edit['path']}:{edit['line']} · base {edit['base'][:12]}\n"
            f"Source: @{row['target']} · owner: {row.get('plugin', {}).get('name', 'workspace')}\n"
            f"- {before}\n+ {after}\n{reuse}"
            f"Check: exact file readback. {edit.get('walkthrough', 'No commands run.')}\n"
            f"/feedback {action} {row['id']} {edit['token']}  or  /feedback dismiss {row['id']}")


def propose(row, root, arg, workspace=None):
    if row.get('scope') or row['status'] not in ('open', 'proposed'):
        raise ValueError('Only open feedback or an unapplied proposal can be revised.')
    _check_plugin(row)
    swap = wording = revision = None
    if not arg:
        name, number, swap, revision = suggest(row, root, workspace)
    else:
        match = re.fullmatch(r'([^:]+):(\d+)(?:\s+(.+))?', arg)
        if not match:
            raise ValueError('Use /feedback propose ID [path/to/runbook.md:LINE [replacement]]')
        name, number, wording = match.groups()
        number = int(number)
    text = _source(root, name)
    base = _digest(text)
    if revision and revision != base:
        raise ValueError('Instruction changed during selection. Preview it again.')
    name = Path(name).as_posix()
    _, old = _line(text, number)
    # Retain indentation, numbered steps and task markers when supplying just the wording.
    prefix = re.match(r'^[ \t]*(?:(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?)?', old)[0]
    wording = wording or row['text']
    if not wording or not wording.isprintable() or len(wording) > 2000 or private_text(wording):
        raise ValueError('Use a short, non-sensitive replacement line.')
    new = wording if wording.startswith(prefix) else prefix + wording
    if swap:
        old += '\n' + _line(text, number + 1)[1]
        new = '\n'.join(swap)
    if old == new or len(new) > 2000:
        raise ValueError('Supply a different instruction of at most 2000 characters.')
    updated = _replace(text, number, old, new)
    if private_text(updated):
        raise ValueError('Sensitive change refused.')
    from .guidance import trigger_for
    row['trigger'] = trigger_for(row)
    row['edit'] = dict(action='apply', path=name, line=number, old=old, new=new,
                       walkthrough=replay(row, old, new),
                       base=base, result=_digest(updated), token=secrets.token_hex(5))
    row['status'] = 'proposed'
    return _preview(row)


def reverse(row, root):
    if row['status'] not in ('applied', 'undo proposed'):
        raise ValueError('There is no verified change to undo.')
    saved = row['applied']
    text = _source(root, saved['path'])
    line = saved['line']
    if _digest(text) != saved['result']:
        # Never restore a whole file over later edits or guess between duplicates.
        lines = text.splitlines()
        match = saved['new'].split('\n')
        hits = [i + 1 for i, value in enumerate(lines)
                if value == match[0] and lines[i:i + len(match)] == match]
        if len(hits) != 1:
            raise ValueError('The changed instruction is missing or ambiguous; review the document manually.')
        line = hits[0]
    updated = _replace(text, line, saved['new'], saved['old'])
    row['edit'] = dict(action='undo', path=saved['path'], line=line, old=saved['new'], new=saved['old'],
                       base=_digest(text), result=_digest(updated), token=secrets.token_hex(5))
    row['status'] = 'undo proposed'
    return _preview(row)


def _finish(row):
    edit = row.pop('edit')
    row.pop('writing', None)
    edit.pop('token')
    row['verified_at'] = time.time()
    if edit['action'] == 'apply':
        row['applied'] = edit
        row['status'] = 'applied'
        from .context_sources import _canonical
        hint = (f"{edit.get('walkthrough', '')} See {_canonical(edit['path'])}. "
                f"Undo: /feedback undo {row['id']}")
    else:
        row['status'] = 'reverted'
        hint = 'Original instruction restored.'
    return f"Verified {edit['path']}:{edit['line']} · SHA-256 {edit['result'][:12]}. {hint}"


def recover(row, root):
    """Resolve a write interrupted between the two atomic file replacements."""
    edit = row['edit']
    revision = _digest(_source(root, edit['path']))
    if revision == edit['result']:
        return _finish(row)
    if revision != edit['base']:
        raise ValueError('Write interrupted and file changed. Check the document; no automatic retry.')
    row.pop('writing')
    edit['token'] = secrets.token_hex(5)
    return 'No change on disk. Review again.\n' + _preview(row)


def commit(row, root: Path, action, token, files, save):
    edit = row.get('edit')
    if not edit or edit['action'] != action or not token or token != edit['token']:
        raise ValueError('Missing or stale review code. Use /feedback show ID.')
    if action == 'apply':
        _check_plugin(row)
    if not files or not files.policy.interactive or Path(files.cwd).resolve() != root:
        raise ValueError('Apply from an interactive local shell with file editing available.')
    name = edit['path']
    text = _source(root, name)
    if _digest(text) != edit['base']:
        raise ValueError('File changed since review. Preview a fresh change before writing.')
    updated = _replace(text, edit['line'], edit['old'], edit['new'])
    if _digest(updated) != edit['result'] or private_text(updated):
        raise ValueError('Proposal changed or sensitive. Review again.')
    path = root / name
    row['writing'] = True
    save(row)
    # The preview reader pins each path component, rejects links and applies
    # read policy. Bind those exact bytes to the usual file-tool transaction.
    files._remember(str(path), text.encode())
    result = files.apply_edits([(path, text, updated)])
    if result.get('isError'):
        reason = result['content'][0]['text']
        row.pop('writing')
        edit['token'] = secrets.token_hex(5)
        save(row)
        raise ValueError('Edit not approved or failed: ' + reason)
    if _source(root, name) != updated:
        raise ValueError('Readback differs. Check the document; no automatic retry.')
    return _finish(row)
