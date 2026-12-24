"""Review a turn against its own baseline, and private worker proposals.

The panel only returns decisions. Approval, verification and Git writes run
on the foreground command thread, never inside the prompt-toolkit loop.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
import tempfile

from .coding import (_DIFF_ARGS, _INTEGRATION_LOCK, _git, _path, _root, base_commit,
                     normalize_files, patch_files, PatchFile, require_exact_files)
from .secretguard import redact_credentials


def _safe(text):
    from .terminal_ui import _safe as terminal_safe
    text = ''.join(c for c in terminal_safe(text) if c in '\n\t' or c.isprintable())
    return redact_credentials(text, '[credential redacted]')[0]


@dataclass
class _Turn:
    before: str
    after: str
    summary: str
    decisions: dict = field(default_factory=dict)


@dataclass
class _File:
    patch: PatchFile
    source: str
    job: object = None
    locked: str = ''
    decisions: dict = field(default_factory=dict)

    def __post_init__(self):
        header = self.patch.header
        self.status = ('A' if '\nnew file mode ' in header else
                       'D' if '\ndeleted file mode ' in header else 'M')
        self.name = _safe(self.patch.name)
        self.added = sum(h.count('\n+') for h in self.patch.hunks)
        self.removed = sum(h.count('\n-') for h in self.patch.hunks)

    def label(self):
        if self.locked in ('protected path', 'untracked', 'binary or non-UTF-8 file'):
            return f'{self.status} {self.name}'
        return f'{self.status} {self.name}  +{self.added} −{self.removed}'

    def preview(self, unit=None):
        if self.locked == 'protected path':
            return self.locked
        if unit is None or not self.patch.hunks[unit]:
            return _safe(self.patch.subset(self.patch.units))
        return _safe(self.patch.hunks[unit])


@dataclass
class _Action:
    turn: _Turn | None
    files: list[_File]
    choices: dict
    original: str = ''
    message: str = ''


def _parent(root, commit):
    parents = _git(root, 'rev-list', '--parents', '-1', commit).decode().split()[1:]
    return parents[0] if parents else ''


def _local_files(root, revisions, source, locked='', decisions=None, index=None):
    from .filetools import _sensitive_context, sensitive_path_reason

    # Get the names and hunks together so a concurrent rename or new secret
    # file cannot cause a preview to be paired with the wrong path.
    raw, _, data = _git(root, 'diff', *_DIFF_ARGS, '--raw', '-z', '-U3', *revisions,
                        '--', index=index).partition(b'\0\0')
    if not raw:
        return []
    fields = raw.split(b'\0')
    names = [name.decode() for name in fields[1::2]]
    context = _sensitive_context()
    rows = []
    for header, patch in zip(fields[::2], patch_files(names, data.decode(errors='replace'))):
        reason = locked
        if not set(header[1:].split()[:2]) <= {b'000000', b'100644', b'100755'}:
            reason = 'not a regular file'
        if '\nBinary files ' in patch.header or '\ufffd' in patch.header or any(
                '\ufffd' in h for h in patch.hunks):
            reason = 'binary or non-UTF-8 file'
        try:
            path = _path(root, patch.name)
            if sensitive_path_reason(str(path), context):
                reason = 'protected path'
        except ValueError:
            reason = 'protected path'
        rows.append(_File(patch, source, locked=reason,
                          decisions=dict((decisions or {}).get(patch.name, {}))))
    return rows


def _worktree_files(root, turn):
    """Read even unstaged/untracked changes after the last recorded turn."""
    with tempfile.TemporaryDirectory() as tmp:
        index = os.path.join(tmp, 'index')
        source = 'Since turn' if turn else 'Worktree'
        if turn or _git(root, 'rev-parse', '--revs-only', 'HEAD').strip():
            _git(root, 'read-tree', turn.after if turn else 'HEAD', index=index)
        else:
            _git(root, 'read-tree', '--empty', index=index)
        rows = _local_files(root, (), source, 'no turn attribution', index=index)
        for name in _git(root, 'ls-files', '-z', '--others', '--exclude-standard', index=index).split(b'\0'):
            if name:
                patch = PatchFile(name.decode(), 'Untracked file (not in a checkpoint)', ('',))
                row = _File(patch, source, locked='untracked')
                row.status = 'A'
                rows.append(row)
        return rows


def _remaining_tree(root, index, before, files, rejected):
    """Replay the non-rejected units from the immutable pre-turn tree."""
    _git(root, 'read-tree', before, index=index)
    data = ''.join(f.patch.subset(set(f.patch.units) - rejected.get(f.patch.name, set()))
                   for f in files)
    if data:
        _git(root, 'apply', '--cached', '-', data=data.encode(), index=index)
    return _git(root, 'write-tree', index=index).decode().strip()


def _revert(root, action, client, before_write):
    """Compute the *reverse* diff including earlier decisions, never HEAD→file."""
    files = [f for f in action.files if 'reject' in action.choices[f.patch.name].values()]
    names = normalize_files(root, [f.patch.name for f in files])
    turn = action.turn
    prior = {f.patch.name: {i for i, v in f.decisions.items() if v == 'reject'} for f in files}
    rejected = {name: prior[name] | {i for i, v in action.choices[name].items() if v == 'reject'}
                for name in names}
    with tempfile.TemporaryDirectory() as tmp:
        index = os.path.join(tmp, 'index')
        current = (_remaining_tree(root, index, turn.before, files, prior)
                   if any(prior.values()) else turn.after)
        target = _remaining_tree(root, index, turn.before, files, rejected)
        patch = _git(root, 'diff', *_DIFF_ARGS, '-U3', current, target, '--', *names)
    require_exact_files(root, current, names)
    reason = client._approve_change('Reject turn changes', _safe(', '.join(names)),
                                    os.path.join(root, names[0]), _safe(patch.decode()).splitlines())
    if reason:
        raise ValueError(reason)
    with _INTEGRATION_LOCK:
        _git(root, 'apply', '--check', '-', data=patch)
        before_write('reject turn changes')
        if _parent(root, turn.after) != base_commit(root):
            raise ValueError('HEAD changed since this turn')
        require_exact_files(root, current, names)
        _git(root, 'apply', '-', data=patch)


class Review:
    def __init__(self, session, checkpoints):
        self.session = session
        self.checkpoints = checkpoints
        self._turn = None

    def record(self, before, after):
        """Publish a complete checkpoint pair atomically; ignore no-op turns."""
        if not before or not after:
            return
        left, right = before['sha'], after['sha']
        try:
            rows = _git(self.checkpoints.repo_root(), 'diff', *_DIFF_ARGS, '--numstat',
                        '-z', left, right, '--').split(b'\0')[:-1]
            if not rows:
                return
            totals = [0, 0]
            for row in rows:
                for i, n in enumerate(row.split(b'\t', 2)[:2]):
                    if n.isdigit():
                        totals[i] += int(n)
            summary = f'{len(rows)} file{"s" if len(rows) != 1 else ""} +{totals[0]} −{totals[1]}'
        except (ValueError, OSError):
            summary = 'changes'
        self._turn = _Turn(left, right, summary)

    def summary(self):
        turn = self._turn
        return turn.summary if turn else ''

    def _fanout(self):
        return self.session.builtin_clients.get('fan_out')

    def _load(self):
        from .filetools import _sensitive_context, sensitive_path_reason
        turn = self._turn
        rows, notes = [], []
        root = self.checkpoints.repo_root()
        if root:
            try:
                if turn:
                    parent = _parent(root, turn.before)
                    locked = '' if parent and parent == _parent(root, turn.after) else 'HEAD changed or unborn'
                    rows += _local_files(root, (turn.before, turn.after), 'Turn', locked, turn.decisions)
                    base = parent or _git(root, 'hash-object', '-t', 'tree', os.devnull).decode().strip()
                    rows += _local_files(root, (base, turn.before), 'Before turn', 'pre-existing')
                rows += _worktree_files(root, turn)
            except (ValueError, OSError) as exc:
                notes.append(_safe(exc))
        fanout = self._fanout()
        if fanout:
            context = _sensitive_context()
            for job in fanout.review_jobs():
                result = job.result
                if job.integrated or result.get('superseded_by') or not result.get('patch'):
                    continue
                name = job.spec.get('name')
                source = _safe(f'{job.id} · {name} · {job.status}' if name else f'{job.id} · {job.status}')
                if result.get('inputs'):
                    source += _safe(' · requires ' + ', '.join(result['inputs']))
                if result.get('resolves'):
                    source += _safe(' · replaces ' + ', '.join(result['resolves']))
                try:
                    for patch in patch_files(result['files'], result['patch']):
                        prior = result.get('review_rejected', {}).get(patch.name, [])
                        locked = '' if job.status == 'verified' else 'not verified'
                        if root and sensitive_path_reason(os.path.join(root, patch.name), context):
                            locked = 'protected path'
                        rows.append(_File(patch, source, job, locked,
                                          {i: 'reject' for i in prior}))
                except ValueError as exc:
                    notes.append(_safe(f'{job.id}: {exc}'))
        return turn, rows, notes

    def describe(self):
        turn, rows, notes = self._load()
        lines = ['Review changes · read-only']
        if turn:
            lines.append(_TURN_NOTE)
        for row in rows:
            state = ' · ' + row.locked if row.locked else ''
            if row.decisions:
                values = list(row.decisions.values())
                state += f' · {values.count("accept")} accepted · {values.count("reject")} rejected'
            lines.append(f'{row.source} · {row.label()}{state}')
            lines.append(row.preview().rstrip('\n'))
        return '\n'.join(lines + notes + ([] if rows else ['No changes to review.']))

    async def panel(self, *, read_only=False, input=None, output=None):
        turn, files, notes = await asyncio.to_thread(self._load)
        panel = _Panel(turn, files, notes, read_only)
        app = panel.build(self.session.config, input, output)
        return await app.run_async(handle_sigint=False)

    def _ready(self):
        if self.session._closed_event.is_set() or self.session.agents_paused:
            raise ValueError('Session closed or paused')

    def execute(self, action):
        """Apply an explicitly confirmed action, after leaving the UI loop."""
        try:
            return _safe(self._execute(action))
        except (ValueError, OSError) as exc:
            return _safe(f'Review refused: {exc}')

    def _execute(self, action):
        self._ready()
        session = self.session
        first = action.files[0]
        job = first.job
        fanout = self._fanout()
        if job:
            if (not fanout or job not in fanout.review_jobs() or job.integrated
                    or job.result['patch'] != action.original):
                raise ValueError('Worker result changed; reopen /diff')
            if action.message:
                return fanout.control('resume', job.id, action.message)
        elif not action.turn or action.turn is not self._turn:
            raise ValueError('Turn changed; reopen /diff')
        accepted, rejected = {}, {}
        for f in action.files:
            if f.locked or f.job is not job:
                raise ValueError('Read-only selection')
            for i, choice in action.choices[f.patch.name].items():
                group = accepted if choice == 'accept' else rejected
                group.setdefault(f.patch.name, set()).add(i)
        root = self.checkpoints.repo_root()
        label = ''

        def before_write(description):
            nonlocal label
            self._ready()
            label = '/diff ' + description
            if not root or _root(session.cwd) != root or not self.checkpoints.snapshot(label, kind='before'):
                raise ValueError('Cannot checkpoint this checkout; no files changed')
            self._ready()

        if job:
            selections = {job.id: (action.original, accepted, rejected)}
            result = fanout.integrate_review([job], selections, before_write)
            if not job.integrated:
                return result
        else:
            if rejected:
                from .policy import REQUIRED_POLICY
                client = session.builtin_clients.get('edit_file')
                if (not client or not any(t['function']['name'] == 'edit_file' for t in session.chat_state.tools)
                        or getattr(session.builtin_clients.get('local_shell'), '_exec_backend', None) is not None
                        or REQUIRED_POLICY.names()):
                    raise ValueError('File edits are not available under the current policy')
                _revert(root, action, client, before_write)
            for name, choices in action.choices.items():
                action.turn.decisions.setdefault(name, {}).update(choices)
            result = f'Kept {sum(map(len, accepted.values()))} · reverted {sum(map(len, rejected.values()))} hunks.'
        if label:
            if job and job.result.get('partial_integration'):
                result += f'\n{job.id}: partially integrated; unselected hunks were not applied.'
            after = self.checkpoints.snapshot(label)
            result += '\nUnstaged. Recovery: /checkpoint list.'
            if not after:
                result += ' Post-write checkpoint unavailable.'
        return result


_TURN_NOTE = 'Turn = checkpoint delta, including any concurrent edits. Before turn = pre-existing work.'


class _Panel:
    """Select files or individual hunks from a single source per transaction."""

    def __init__(self, turn, files, notes, read_only):
        self.turn, self.files, self.notes = turn, files, notes
        self.read_only = read_only
        self.index = self.offset = self.column = 0
        self.unit = None
        self.page = 1
        self.mode = 'browse'
        self.pending = None
        self.choices = {}
        self.notice = notes[0] if notes else ''
        self._preview_key = None
        self._preview = []
        self.totals = (f'{len(files)} file{"s" if len(files) != 1 else ""} · +{sum(f.added for f in files)} '
                       f'−{sum(f.removed for f in files)}')

    @property
    def file(self):
        return self.files[self.index]

    def _move(self, step):
        self.index = min(len(self.files) - 1, max(0, self.index + step))
        self.unit = None
        self.offset = self.column = 0

    def _hunk(self, step):
        count = len(self.file.patch.hunks)
        start = (-1 if step > 0 else 0) if self.unit is None else self.unit
        self.unit = (start + step) % count
        self.offset = self.column = 0

    def _mark(self, choice):
        f = self.file
        if f.locked:
            self.notice = f'Read-only: {f.locked}'
            return
        if self.choices and self.files[next(iter(self.choices))].job is not f.job:
            self.notice = 'One source per review. Enter confirms · c clears selections.'
            return
        units = f.patch.units if self.unit is None else (self.unit,)
        marks = self.choices.setdefault(self.index, {})
        for i in units:
            if i in f.decisions:
                continue
            if choice:
                marks[i] = choice
            else:
                marks.pop(i, None)
        if not marks:
            del self.choices[self.index]
        if all(i in f.decisions for i in units):
            self.notice = 'Selection already reviewed.'

    def _confirm(self, integrate=False):
        if integrate and self.choices and self.file.job is not self.files[next(iter(self.choices))].job:
            self.notice = 'Selection is from another source. Enter reviews it · c clears.'
            return
        if integrate and not self.choices:
            if not self.file.job or self.file.locked:
                self.notice = 'Select a verified worker first.'
                return
            if self.unit is not None:
                self._mark('accept')
            else:
                for i, f in enumerate(self.files):
                    if f.job is self.file.job and not f.locked:
                        marks = {k: 'accept' for k in f.patch.units if k not in f.decisions}
                        if marks:
                            self.choices[i] = marks
        if not self.choices:
            self.notice = 'Mark a file or hunk with a or r first.'
            return
        files = [self.files[i] for i in self.choices]
        job = files[0].job
        choices = {self.files[i].patch.name: marks.copy() for i, marks in self.choices.items()}
        self.pending = _Action(self.turn, files, choices, job.result['patch'] if job else '')
        self.offset = self.column = 0
        self.mode = 'confirm'

    def _message(self, app):
        if not self.file.job or self.file.locked == 'protected path':
            self.notice = 'Select a worker patch to request changes.'
        elif self.choices:
            self.notice = 'Finish selections first · Enter confirms · c clears.'
        else:
            self.mode = 'message'
            self.editor.text = ''
            app.layout.focus(self.editor)

    def _finish_message(self, app):
        text = self.editor.text.strip()
        if not text or len(text) > 15000:
            self.notice = 'Enter 1–15000 characters.'
            return
        f = self.file
        context = f.name
        if self.unit is not None:
            context += f' · hunk {self.unit + 1}: {f.preview(self.unit).splitlines()[0][:120]}'
        self.pending = _Action(self.turn, [f], {}, f.job.result['patch'],
                               _safe(f'Review feedback on {context}: {text}'))
        self.offset = self.column = 0
        self.mode = 'confirm'
        app.layout.focus(self.body)

    def _question(self):
        if self.pending.message:
            return f'Resume {self.file.job.id} in a new worker with this feedback?'
        counts = [v for marks in self.choices.values() for v in marks.values()]
        job = self.pending.files[0].job
        files = len(self.choices)
        text = f'{files} file{"s" if files != 1 else ""} · {counts.count("accept")} accept · {counts.count("reject")} reject'
        if job:
            if 'accept' in counts:
                return f'{job.id}: recheck + integrate accepted only, close proposal? {text}'
            return f'{job.id}: reject selection without writing? {text}'
        return f'Keep accepted, reverse rejected in checkout? {text}'

    def _confirmation(self, width, height):
        from .convo_browser import _fit, _para
        if self.pending.message:
            lines = _para(self.pending.message, width, '', indent=1)
        else:
            job = self.pending.files[0].job
            lines = [('class:column', '  Confirm selections · PgUp/Dn scroll · ←→ pan')]
            if not job:
                lines.append(('class:notice', '  Reject reverses the turn delta, including concurrent edits.'))
            elif any('accept' in m.values() for m in self.choices.values()):
                lines.append(('class:notice', '  Recheck accepted hunks only. Integration closes this proposal.'))
            for i, marks in self.choices.items():
                f = self.files[i]
                for choice in ('accept', 'reject'):
                    ids = [str(k + 1) for k in sorted(marks) if marks[k] == choice]
                    if ids:
                        scope = 'whole file' if len(ids) == len(f.patch.hunks) else 'hunk ' + ', '.join(ids)
                        lines.append(('class:done' if choice == 'accept' else 'class:failed',
                                      f'  {choice} · {scope} · {f.name}'))
        self.page = max(1, height)
        self.offset = max(0, min(self.offset, len(lines) - self.page))
        return [[(style, _fit(text[self.column:], width))]
                for style, text in lines[self.offset:self.offset + self.page]]

    def _render(self, width, height):
        from .convo_browser import _fit
        if self.mode == 'confirm':
            return self._confirmation(width, height)
        if not self.files:
            return [[('class:muted', _fit('  No changes to review.', width))]]
        f = self.file
        key = (self.index, self.unit)
        if self._preview_key != key:
            self._preview_key = key
            self._preview = f.preview(self.unit).expandtabs(4).splitlines()
        self.page = max(1, height - 2)
        self.offset = max(0, min(self.offset, len(self._preview) - self.page))
        side = 0 if width < 64 else min(44, width // 3)
        area = max(1, width - side)
        start = max(0, min(self.index - self.page // 2, len(self.files) - self.page))
        scope = ('File' if self.unit is None else
                 f'Hunk {self.unit + 1}/{len(f.patch.hunks)}')
        state = self.choices.get(self.index, {}).get(self.unit) or f.decisions.get(self.unit)
        if state:
            scope += ' · ' + state
        elif self.unit is None:
            marks = {**f.decisions, **self.choices.get(self.index, {})}
            if marks:
                values = list(marks.values())
                scope += f' · {values.count("accept")} accept · {values.count("reject")} reject'
        if f.locked:
            scope += ' · ' + f.locked
        rows = [[('class:column', _fit(' FILES', side)),
                 ('class:title', _fit(f' {scope} · {f.label()}', area))]]
        for pos in range(self.page):
            row = []
            i = start + pos
            if side:
                left, style = '', 'class:muted'
                if i < len(self.files):
                    other = self.files[i]
                    marks = {**other.decisions, **self.choices.get(i, {})}
                    mark = ('±' if len(set(marks.values())) > 1 else
                            '+' if 'accept' in marks.values() else '−' if marks else ' ')
                    left = f'{mark} {other.label()}'
                    style = 'class:selected' if i == self.index else ''
                row.append((style, _fit(left, side - 1)))
                row.append(('class:muted', '│'))
            line = self.offset + pos
            if line < len(self._preview):
                text = self._preview[line]
                style = ('class:notice' if text.startswith('@@') else
                         'class:done' if text.startswith('+') else
                         'class:failed' if text.startswith('-') else '')
                row.append((style, _fit(' ' + text[self.column:], area)))
            rows.append(row)
        return rows[:height]

    def _header(self, width, height):
        from .convo_browser import _fit
        label = 'Review changes' if not self.read_only else 'Review · read-only during turn'
        source = ''
        if self.files:
            f = self.file
            source = f'{self.index + 1}/{len(self.files)} · {f.source}'
            if f.job:
                source += ' · ' + _safe(f.job.spec['task']).split('\n')[0]
            elif self.turn:
                source += ' · ' + _TURN_NOTE
        return [[('class:title', _fit(f' {label} · {self.totals}', width))],
                [('class:notice', _fit(' ' + source, width))]]

    def _footer(self, width, height):
        from .convo_browser import _fit, _fit_hints
        if self.mode == 'confirm':
            question = self._question()
            hint = 'y confirm · n/Esc back'
            if self.pending.files[0].job and 'integrate' in question:
                hint += ' · unapplied hunks stay out'
            return [[('class:notice', _fit(' ' + question, width))],
                    [('class:title', _fit(' ' + hint, width))]]
        navigation = ['↑↓ file', '[ ] hunk', 'f whole file', 'PgUp/Dn scroll', '←→ pan', 'Esc quit']
        hints = []
        if self.mode == 'message':
            navigation = ['Enter review feedback', 'Esc cancel']
        elif not self.read_only and self.files:
            if not self.file.locked:
                hints = ['a accept', 'r reject', 'Enter apply', 'u unmark', 'c clear']
            if self.file.job and self.file.locked != 'protected path':
                hints.insert(0, 'm feedback')
                if not self.file.locked:
                    hints.insert(0, 'i integrate')
        detail = self.notice or _fit_hints(hints, width - 1)
        return [[('class:notice', _fit(' ' + detail, width))],
                [('class:muted', ' ' + _fit_hints(navigation, width - 1))]]

    def build(self, config, input, output):
        from prompt_toolkit import Application
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, Window
        from prompt_toolkit.output import ColorDepth
        from prompt_toolkit.widgets import TextArea
        from .convo_browser import _Pane
        from .themes import colors_disabled, current_scheme, style_for

        keys = KeyBindings()
        browsing = Condition(lambda: self.mode == 'browse')
        moving = browsing & Condition(lambda: bool(self.files))
        writing = moving & Condition(lambda: not self.read_only)
        confirming = Condition(lambda: self.mode == 'confirm')
        editing = Condition(lambda: self.mode == 'message')

        @keys.add('c-c', eager=True)
        @keys.add('q', filter=browsing)
        @keys.add('escape', filter=browsing, eager=True)
        def close(event):
            event.app.exit()

        @keys.add('escape', filter=confirming | editing, eager=True)
        @keys.add('n', filter=confirming)
        def back(event):
            self.pending = None
            self.mode = 'browse'
            event.app.layout.focus(self.body)

        @keys.add('y', filter=confirming)
        def confirm(event):
            event.app.exit(result=self.pending)

        @keys.add('enter', filter=editing)
        def feedback(event):
            self._finish_message(event.app)

        @keys.add('up', filter=moving)
        @keys.add('k', filter=moving)
        @keys.add('down', filter=moving)
        @keys.add('j', filter=moving)
        def move(event):
            self._move(-1 if event.key_sequence[-1].key in ('up', 'k') else 1)

        @keys.add('[', filter=moving)
        @keys.add(']', filter=moving)
        def hunk(event):
            self._hunk(1 if event.data == ']' else -1)

        @keys.add('f', filter=moving)
        def file(event):
            self._move(0)

        @keys.add('pageup', filter=moving | confirming)
        @keys.add('pagedown', filter=moving | confirming)
        def scroll(event):
            self.offset += (-1 if event.key_sequence[-1].key == 'pageup' else 1) * self.page

        @keys.add('left', filter=moving | confirming)
        @keys.add('right', filter=moving | confirming)
        def pan(event):
            self.column = max(0, self.column + (-12 if event.key_sequence[-1].key == 'left' else 12))

        @keys.add('a', filter=writing)
        @keys.add('r', filter=writing)
        @keys.add('u', filter=writing)
        def mark(event):
            self._mark({'a': 'accept', 'r': 'reject', 'u': ''}[event.data])

        @keys.add('c', filter=writing)
        def clear(event):
            self.choices.clear()

        @keys.add('i', filter=writing)
        @keys.add('enter', filter=writing)
        def apply(event):
            self._confirm(event.data == 'i')

        @keys.add('m', filter=writing)
        def message(event):
            self._message(event.app)

        self.editor = TextArea(height=1, multiline=False, prompt=' Feedback: ')
        self.body = Window(_Pane(self._render, focusable=True), always_hide_cursor=True)
        layout = HSplit([Window(_Pane(self._header), height=2), self.body,
                         ConditionalContainer(self.editor, editing),
                         Window(_Pane(self._footer), height=2)])
        scheme = current_scheme(config)
        app = Application(layout=Layout(layout, focused_element=self.body), full_screen=True,
                          enable_page_navigation_bindings=False, key_bindings=keys,
                          input=input, output=output, style=style_for(scheme),
                          color_depth=ColorDepth.DEPTH_1_BIT if colors_disabled() or
                          scheme == 'monochrome' else None)
        app.ttimeoutlen = 0.05
        app.key_processor.before_key_press += self._clear_notice
        return app

    def _clear_notice(self, sender):
        self.notice = ''
