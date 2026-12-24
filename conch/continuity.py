"""Private interactive repo defaults and local, on-demand conversation handoffs."""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .config import _project_dirs, get_bool
from .secretguard import credential_findings, redact_credentials

_RECENT = 32
_MAX_STATE = 1024 * 1024
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_STATE_ERROR = "Private repository history unavailable. Check ownership and permissions of the Conch state directory."
_CHANGED = "Repository moved or replaced. Reopen it before continuing."


def _identity(root, git):
    # A worktree's .git is a pointer file. An in-place retarget counts as a
    # replacement; ordinary changes *inside* a .git directory do not.
    if not (stat.S_ISDIR(git.st_mode) or stat.S_ISREG(git.st_mode)):
        raise ValueError(_CHANGED)
    return (root.st_dev, root.st_ino, getattr(root, 'st_birthtime', 0),
            git.st_dev, git.st_ino, getattr(git, 'st_birthtime', 0),
            git.st_mtime_ns if stat.S_ISREG(git.st_mode) else 0)


@dataclass(frozen=True)
class Repository:
    path: str
    identity: tuple

    def enter(self) -> None:
        """Recheck the selection after teardown and enter the checked fd, not its name."""
        fd = os.open(self.path, _DIRECTORY)
        try:
            marker = os.stat('.git', dir_fd=fd, follow_symlinks=False)
            if (os.path.realpath(self.path) != self.path or
                    _identity(os.fstat(fd), marker) != self.identity):
                raise ValueError(_CHANGED)
            os.fchdir(fd)
        finally:
            os.close(fd)

    def check(self, cwd):
        if _repository(cwd) != self:
            raise ValueError(_CHANGED)


def _repository(cwd=None) -> Optional[Repository]:
    root = _project_dirs(cwd)[0]
    try:
        git = (root / '.git').lstat()
    except FileNotFoundError:
        return None
    path = str(root)
    if not path.isprintable() or _clean(path) != path:
        raise ValueError('Cannot display or save this repository path safely.')
    return Repository(path, _identity(root.lstat(), git))


def _owned(info, *, private=False):
    if info.st_uid != os.getuid() or info.st_mode & (0o077 if private else 0o022):
        raise PermissionError(_STATE_ERROR)


@contextmanager
def _state(*, write=False):
    """Lock the private directory over read/modify/rename, never a replaced inode.

    Reject project-relative, project-contained, linked and writable-by-others
    state. Don't chmod or follow a pre-existing unsafe file to 'repair' it.
    """
    import fcntl
    import secrets
    from contextlib import ExitStack

    base = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state'))
    if not base.is_absolute() or '..' in base.parts:
        raise PermissionError(_STATE_ERROR)
    # Check before mkdir, even when the state root hasn't been created yet.
    # Resolving the path alone would miss a symlink planted inside a project.
    if any((part / '.git').exists() for part in (base, *base.parents)):
        raise PermissionError(_STATE_ERROR)
    if (_project_dirs(base)[0] / '.git').exists():
        raise PermissionError(_STATE_ERROR)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        parent = os.open(base, _DIRECTORY)
        stack.callback(os.close, parent)
        _owned(os.fstat(parent))
        for part in ('conch', 'continuity'):
            try:
                os.mkdir(part, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            parent = os.open(part, _DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
            _owned(os.fstat(parent), private=part == 'continuity')
            try:
                os.stat('.git', dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise PermissionError(_STATE_ERROR)
        fcntl.flock(parent, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        name = 'repositories.json'
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            rows = []
        else:
            with os.fdopen(fd, 'rb') as src:
                info = os.fstat(fd)
                _owned(info, private=True)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_STATE:
                    raise PermissionError(_STATE_ERROR)
                rows = json.load(src)
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise ValueError(_STATE_ERROR)
        yield rows
        if write:
            data = json.dumps(rows, ensure_ascii=True).encode('ascii')
            if len(data) > _MAX_STATE:
                raise ValueError('Repository history is full. Clear an unused preset.')
            tmp = secrets.token_hex(12)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, 'wb') as out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
            except BaseException:
                os.unlink(tmp, dir_fd=parent)
                raise


def _row(rows, repo):
    return next((r for r in rows if r.get('path') == repo.path and
                 r.get('identity') == list(repo.identity)), {})


def _remember(repo, cwd, *, preset=None):
    with _state(write=True) as rows:
        repo.check(cwd)
        existing = _row(rows, repo)
        if preset is None:
            preset = existing.get('preset')
        item = {'path': repo.path, 'identity': repo.identity}
        if preset:
            item['preset'] = preset
        rows[:] = [r for r in rows if r.get('path') != repo.path]
        rows.insert(0, item)
        # Recency expires; intentionally saved preferences don't.
        rows[_RECENT:] = [r for r in rows[_RECENT:] if r.get('preset')]
    return preset


def _preset_fields(preset):
    from .tooling import PERMISSION_MODES

    if not isinstance(preset, dict):
        raise ValueError('Invalid repository preset.')
    route = preset.get('route', '')
    mode = preset.get('mode', '')
    if not isinstance(route, str) or mode not in ('', *PERMISSION_MODES):
        raise ValueError('Invalid repository preset.')
    if route:
        from .model_catalog import PROVIDER_ORDER, _MODEL_ID
        provider, _, model = route.partition('/')
        if (provider not in PROVIDER_ORDER or len(route) > 512 or
                not _MODEL_ID.fullmatch(model) or credential_findings(route)):
            raise ValueError('Invalid repository model. Choose another with /preset.')
    return route, mode


def _route_updates(config, route):
    """Resolve using the normal fallback policy. Never restore config from disk."""
    if not route:
        return {}
    from .modelcheck import candidate_from_fallback
    from .providers import validate_model_for_provider

    candidate, reason = candidate_from_fallback(route, config)
    if candidate is None:
        raise ValueError(_line(reason))
    updates = candidate.config_updates()
    ok, reason = validate_model_for_provider(candidate.provider, candidate.model, {**config, **updates})
    if ok is not True:
        raise ValueError(_line(reason) or 'Could not verify this model.')
    return updates


def _consent(repo, current, mode, input_fn):
    from .tooling import PERMISSION_MODE_DESCRIPTIONS

    if input_fn is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return False
        input_fn = input
    prompt = (f'\nRepository preset · {repo.path}\n'
              f'  {current} → {mode}: {PERMISSION_MODE_DESCRIPTIONS[mode]}.\n'
              f'  Type {mode} to allow for this session, or Enter to decline: ')
    try:
        return input_fn(prompt).strip() == mode
    except (EOFError, KeyboardInterrupt):
        return False


def prepare_repository(config, cwd=None, *, input_fn=None) -> str:
    """Interactive startup only, before the ordinary provider and permission checks."""
    try:
        repo = _repository(cwd)
        if not repo:
            return ''
        preset = _remember(repo, cwd)
        if not preset:
            return ''
    except (OSError, ValueError, RuntimeError):
        return _STATE_ERROR
    from .tooling import PERMISSION_MODES, PermissionState

    try:
        route, mode = _preset_fields(preset)
    except ValueError:
        return 'Invalid repository preset ignored. Use /preset to replace or clear it.'
    current = PermissionState(get_bool(config, 'agent_mode'), config.get('permission_mode')).get_permission_mode()
    widen = mode and (mode == 'yolo' or PERMISSION_MODES.index(mode) > PERMISSION_MODES.index(current))
    notices = []
    try:
        updates = _route_updates(config, route)
        if route:
            notices.append(route)
    except (ValueError, OSError) as exc:
        updates = {}
        notices.append(f'model skipped: {_line(exc)}')
    try:
        repo.check(cwd)
        if widen and ((route and not updates) or not _consent(repo, current, mode, input_fn)):
            mode = 'prompt_all' if current == 'yolo' else current
            notices.append('saved permissions not granted')
        repo.check(cwd)
    except (OSError, ValueError):
        return _CHANGED
    if mode:
        updates.update(permission_mode=mode, agent_mode='false')
        notices.append(mode)
    config.update(updates)
    return 'Repository preset · ' + ' · '.join(notices)


def _recent_repos(cwd):
    current = _repository(cwd)
    with _state() as rows:
        recent = rows[:_RECENT]
    repos = [current] if current else []
    for row in recent:
        path = row.get('path')
        if not isinstance(path, str) or not os.path.isabs(path) or not path.isprintable():
            continue
        try:
            repo = _repository(path)
        except (OSError, ValueError, RuntimeError):
            continue
        if repo and repo not in repos and _row((row,), repo):
            repos.append(repo)
    return current, repos


async def _menu(config, title, options, details, hints, *, selected=0, shortcuts=None,
                filter_paths=False, input=None, output=None):
    """Choose one action. A search box is used only on the repository list."""
    from prompt_toolkit import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.output import ColorDepth
    from prompt_toolkit.widgets import TextArea
    from .convo_browser import _fit, _fit_hints, _Pane, _para
    from .themes import colors_disabled, current_scheme, style_for

    keys = KeyBindings()
    visible = list(range(len(options)))
    query = TextArea(multiline=False, prompt=[('class:prompt', ' Filter: ')]) if filter_paths else None
    if query:
        def refresh(_):
            nonlocal selected
            selected = 0
            visible[:] = [i for i, row in enumerate(options) if query.text.casefold() in row.casefold()]
        query.buffer.on_text_changed += refresh

    def body(width, height):
        if not visible:
            return [[('class:muted', _fit(' No recent matches. Type a Git directory path to open it.', width))]]
        top = max(0, selected - height + 1)
        lines = []
        for i in range(top, min(top + height, len(visible))):
            marker, style = (' › ', 'class:selected') if i == selected else ('   ', '')
            lines.append([(style, _fit(marker + options[visible[i]], width))])
        return lines

    def notes(width, height):
        text = details(visible[selected] if visible else None)
        return [[row] for row in _para(text, width, 'class:status', 1, max_lines=max(1, height))]

    @keys.add('up')
    @keys.add('c-p')
    @keys.add('down')
    @keys.add('c-n')
    def move(event):
        nonlocal selected
        delta = -1 if event.key_sequence[-1].key in ('up', 'c-p') else 1
        selected = (selected + delta) % max(len(visible), 1)

    @keys.add('escape', eager=True)
    @keys.add('c-c', eager=True)
    @keys.add('c-d', eager=True)
    def cancel(event):
        event.app.exit()

    @keys.add('enter', eager=True)
    def choose(event):
        if query and query.text and (not visible or query.text.startswith(('/', '~/', './', '../'))):
            # An explicit path must never silently select a similarly named repo.
            event.app.exit(result=query.text)
        elif visible:
            event.app.exit(result=visible[selected])

    if shortcuts:
        for key, index in shortcuts.items():
            keys.add(key)(lambda event, result=index: event.app.exit(result=result))

    window = Window(_Pane(body, focusable=True), wrap_lines=False, always_hide_cursor=True)
    root = HSplit([
        Window(_Pane(lambda w, h: [[('class:bar', _fit(' ' + title, w))]]), height=1),
        *([query] if query else []), window,
        Window(_Pane(notes), height=4),
        Window(_Pane(lambda w, h: [[('class:muted', _fit_hints(hints, w))]]), height=1),
    ])
    scheme = current_scheme(config)
    app = Application(layout=Layout(root, focused_element=query or window), key_bindings=keys,
                      full_screen=True, input=input, output=output, mouse_support=False,
                      color_depth=ColorDepth.DEPTH_1_BIT if colors_disabled() or scheme == 'monochrome' else None,
                      style=style_for(scheme))
    app.ttimeoutlen = 0.05
    return await app.run_async(handle_sigint=False)


async def pick_repo(config, cwd=None, *, input=None, output=None) -> Optional[Repository]:
    """Choose a recent checkout or type a path. Never chdir from the UI thread."""
    notice = ''
    try:
        current, repos = await asyncio.to_thread(_recent_repos, cwd)
    except (OSError, ValueError, RuntimeError):
        current, repos, notice = None, [], _STATE_ERROR
    labels = [f"{Path(r.path).name}{' · current' if r == current else ''}   {r.path}" for r in repos]
    while True:
        choice = await _menu(config, 'Recent repositories', labels,
                             lambda i: notice or (repos[i].path if i is not None else 'Enter a Git directory path.'),
                             ['Enter open', '↑↓ select', 'Type to filter or enter a path', 'Esc stay'],
                             filter_paths=True, input=input, output=output)
        if choice is None:
            return None
        try:
            if isinstance(choice, str):
                path = Path(cwd or os.getcwd()) / Path(choice).expanduser()
                repo = await asyncio.to_thread(lambda: _repository(path) if path.is_dir() else None)
                if not repo:
                    notice = 'Not a Git repository. Enter another path or Esc to stay.'
                    continue
            else:
                repo = repos[choice]
                await asyncio.to_thread(repo.check, repo.path)
            return None if repo == current else repo
        except (OSError, ValueError, RuntimeError):
            notice = _CHANGED


async def edit_preset(config, provider, model, permission_mode, cwd=None, *, input=None, output=None) -> str:
    """Edit private defaults for future interactive launches, never a live session."""
    from .tooling import PERMISSION_MODES, PERMISSION_MODE_DESCRIPTIONS

    def read_preset():
        repo = _repository(cwd)
        if not repo:
            return None, None
        with _state() as rows:
            return repo, _row(rows, repo).get('preset')

    try:
        repo, saved = await asyncio.to_thread(read_preset)
    except (OSError, ValueError, RuntimeError):
        return _STATE_ERROR
    if not repo:
        return 'Open a Git repository to save a preset.'
    modes = ('', *PERMISSION_MODES)
    current = f'{provider}/{model}' if provider and model else ''
    route, mode = current, permission_mode
    notice = ''
    if not route.isprintable() or _clean(route) != route:
        route = current = ''
        notice = 'Choose a model; the current model ID cannot be saved safely.'
    if saved:
        try:
            route, mode = _preset_fields(saved)
        except ValueError:
            notice = 'Invalid preset. Save to replace or clear it.'
    position = 0
    while True:
        choices = [f'Model          {route or "from config"}', f'Permissions    {mode or "from config"}',
                   'Save for future sessions', 'Clear saved preset']
        details = ['Enter to choose a provider and model. Backspace to inherit config.',
                   PERMISSION_MODE_DESCRIPTIONS.get(mode, 'Use the usual startup permissions.') +
                   ' · Backspace to inherit config.',
                   'Only this checkout. Wider permissions and yolo require consent on each launch.',
                   'Revert to your config on the next launch.']
        action = await _menu(config, 'Repository preset · ' + Path(repo.path).name, choices,
                             lambda i: repo.path + '\n' + (notice or details[i]),
                             ['Enter edit', 'm model', 'p cycle mode', 's save', 'd clear', 'Esc cancel'],
                             selected=position, shortcuts={'m': 0, 'p': 1, 's': 2, 'd': 3, 'backspace': 4},
                             input=input, output=output)
        notice = ''
        if action is None:
            return ''
        if action == 4:
            if position == 0:
                route = ''
            elif position == 1:
                mode = ''
            continue
        position = action
        if action == 0:
            from .model_picker import ModelPicker
            from .convo_browser import _fit_hints

            class PresetPicker(ModelPicker):
                def _render_footer(self, width, height):
                    hints = ['Enter select', 'Type to filter', '^R refresh', 'Esc back']
                    return [[('class:muted', _fit_hints(hints, width))]]

            p, _, m = (route or current).partition('/')
            picker = PresetPicker(config, p, m, purpose='repository preset', selection_only=True)
            await picker.build(input=input, output=output).run_async(pre_run=picker.start_live, handle_sigint=False)
            if picker.result:
                try:
                    route, mode = _preset_fields(dict(route=picker.result.label, mode=mode))
                except ValueError as exc:
                    notice = str(exc)
            continue
        if action == 1:
            mode = modes[(modes.index(mode) + 1) % len(modes)]
            continue
        clearing = action == 3 or not (mode or route)
        if not clearing:
            try:
                _preset_fields(dict(route=route, mode=mode))
            except ValueError as exc:
                notice = str(exc)
                continue
        description = ('Clear this preset?' if clearing else
                       f'Save {mode or "configured permissions"} · {route or "configured model"}?')
        confirmed = await _menu(config, 'Confirm repository defaults', ['Cancel', description],
                                lambda i: repo.path + '\n' + ('' if clearing else
                                    PERMISSION_MODE_DESCRIPTIONS.get(mode, 'Use configured permissions.')),
                                ['y confirm', 'Esc cancel'], shortcuts={'y': 1, 'n': 0},
                                input=input, output=output)
        if not confirmed:
            return ''
        if not clearing:
            try:
                await asyncio.to_thread(_route_updates, config, route)
            except (OSError, ValueError) as exc:
                notice = f'Model not saved: {_line(exc)}'
                continue
        try:
            preset = {} if clearing else dict(route=route, mode=mode)
            await asyncio.to_thread(_remember, repo, cwd, preset=preset)
        except (OSError, ValueError, RuntimeError) as exc:
            return _CHANGED if str(exc) == _CHANGED else _STATE_ERROR
        return ('Repository preset cleared.' if clearing else
                'Repository preset saved for future interactive sessions. This session is unchanged.')


# Handoffs are projections of the existing transcript, not another memory
# tier. Never read files from a previous session, execute git, call a model,
# include command output wholesale, or put this text back into a prompt.
_REDACTED = '[credential redacted]'
_ANSI = re.compile(r'(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)')
_CREDENTIAL = re.compile(
    r'''(?ix)(?:\b(?:authorization|cookie|set-cookie)\s*:\s*[^\n]+'''
    r'''|\bbearer[ \t]+\S+|://[^/\s]+:[^/\s]+@'''
    r'''|(?:password|passwd|secret|token|api[_ -]?key|credential)s?['"]?\s*[:=]\s*'''
    r'''(?:"[^"\n]*"|'[^'\n]*'|[^\s,;]+))'''
)
_CHECK = re.compile(r'\b(?:pytest|unittest|tox|mypy|pyright|ruff|eslint|vitest|jest|'
                    r'(?:npm|pnpm|yarn|go|cargo|make|bun|deno|uv)(?: run)? (?:test|check|lint|build)|'
                    r'git diff --check)\b', re.I)
_POST_EDIT = re.compile(r'^\[post_edit_check `([^`\n]+)` (passed \(exit 0\)|exited -?\d+|'
                        r'timed out after \d+s|could not start)[^\n]*\]', re.M)


def _clean(value):
    text = _ANSI.sub('', str(value or '')[:8192])
    text = ''.join(c for c in text if c.isprintable() or c in '\t\n')
    if 'PRIVATE KEY-----' in text:
        return _REDACTED
    text = _CREDENTIAL.sub(_REDACTED, text)
    return redact_credentials(text, _REDACTED)[0]


def _clip(text, limit):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _line(value, limit=180):
    return _clip(' '.join(_clean(value).split()), limit)


def _evidence(messages, changes, checks):
    """Pair calls with their actual results (OpenAI or Anthropic). A proposed
    write isn't a change; not seeing an exit code isn't a passing check."""
    pending = {}

    def call(key, name, arguments):
        if not isinstance(key, str) or name not in ('edit_file', 'write_file', 'local_shell', 'code_intel'):
            return
        if isinstance(arguments, str) and len(arguments) <= 262144:
            try:
                arguments = json.loads(arguments)
            except (ValueError, RecursionError):
                return
        if not isinstance(arguments, dict):
            return
        if 'interpreter' in arguments or (name == 'code_intel' and not arguments.get('apply')):
            return
        arg = arguments.get('command' if name == 'local_shell' else 'path', '')
        if isinstance(arg, str):
            pending[key] = name, arg

    def result(key, content):
        invoked = pending.pop(key, None) if isinstance(key, str) else None
        if not invoked:
            return
        name, arg = invoked
        if isinstance(content, list):
            content = next((b.get('text') for b in content if isinstance(b, dict)
                            and b.get('type') == 'text'), '')
        if not isinstance(content, str):
            return
        if name != 'local_shell':
            verified = re.match(r'^\[verification: (passed|failed|unverified)\]\n', content)
            if verified:
                checks.append(f'automatic tests: {verified[1]}')
                content = content[verified.end():]
            if content.startswith(('Edited ', 'Created ', 'Overwrote ')):
                if arg and name != 'code_intel':
                    changes.append(_line(arg, 120))
                else:
                    for line in content[:4096].splitlines():
                        match = re.match(r'(?:Edited|Created) (.+?) \(\+\d+ ', line)
                        if not match:
                            break
                        changes.append(_line(match[1], 120))
                for label, status in _POST_EDIT.findall(content[:4096]):
                    checks.append(f'{_line(label, 90)}: {status}')
            return
        match = _CHECK.search(arg[:1024])
        if not match:
            return
        # Only copy fixed status patterns, never arbitrary stdout or shell secrets.
        tail = content[-2000:]
        outcome = re.search(r'exit code -?\d+\)?\s*$', tail)
        if outcome:
            status = outcome.group().rstrip().rstrip(')')
        elif re.search(r'^(?:Error|Denied|Command declined|Sandbox unavailable|Blocked)', content):
            status = 'not run'
        else:
            counts = re.findall(r'\b\d+ (?:passed|failed|skipped|errors?)\b', tail)
            unit = re.search(r'Ran (\d+) tests? in .*\n\s*(OK|FAILED)', tail)
            status = (f'{unit[1]} tests {unit[2]}' if unit else
                      ', '.join(counts[-4:]) or 'outcome not recorded')
        checks.append(f'{match.group()}: {status}')

    for message in messages:
        if not isinstance(message, dict):
            continue
        role, content = message.get('role'), message.get('content')
        if role == 'assistant':
            for entry in message.get('tool_calls') or ():
                fn = entry.get('function') if isinstance(entry, dict) else None
                if isinstance(fn, dict):
                    call(entry.get('id'), fn.get('name'), fn.get('arguments'))
        elif role == 'tool':
            result(message.get('tool_call_id'), content)
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if role == 'assistant' and block.get('type') == 'tool_use':
                    call(block.get('id'), block.get('name'), block.get('input'))
                elif role == 'user' and block.get('type') == 'tool_result':
                    result(block.get('tool_use_id'), block.get('content'))


def _report_lines(messages):
    """Published assistant text only: no reasoning blocks, tool args or code dumps."""
    count = 0
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get('role') != 'assistant' or message.get('tool_calls'):
            continue
        content = message.get('content')
        if isinstance(content, list):
            if any(isinstance(b, dict) and b.get('type') == 'tool_use' for b in content):
                continue
            content = '\n'.join(str(b.get('text', ''))[:4096] for b in content[:8]
                                if isinstance(b, dict) and b.get('type') == 'text')
        if not isinstance(content, str) or not content:
            continue
        code = False
        published = re.sub(r'<(?:think|reasoning)>.*?(?:</(?:think|reasoning)>|$)', '',
                           content[:8192], flags=re.DOTALL)
        for line in _clean(published).splitlines():
            line = line.strip()
            if line.startswith(('```', '~~~')):
                code = not code
            elif not code and line:
                yield _clip(line.lstrip('#*- •').replace('**', ''), 220)
        count += 1
        if count >= 3:
            break


def _goal(message):
    from .conversations import prompt_text
    text = prompt_text(message)
    text = re.split(r'(?:^|\n)Shell command: |\n\n\[Conch (?:source|summary) @', text, maxsplit=1)[0]
    return _line(text.removeprefix('[Earlier conversation context]\n'), 240)


def handoff(messages, *, jobs=(), plan=(), activity=(), cwd=None, conversation_id='') -> str:
    """Bounded, local text for both /handoff and revisiting a saved conversation."""
    from .conversations import is_user_prompt

    recent = messages[-256:]
    first = next((text for m in messages if is_user_prompt(m) and (text := _goal(m))), '')
    latest = next((text for m in reversed(recent) if is_user_prompt(m) and (text := _goal(m))), '')
    changes, checks, results, next_steps, blockers, workers = [], [], [], [], [], []
    _evidence(recent, changes, checks)
    for step in plan:
        status = step.get('status')
        owner = _line(step.get('owner'), 30)
        label = _line(step.get('text'), 140)
        if owner:
            label += ' · ' + owner
        if status == 'completed':
            results.append('Done: ' + label)
        elif status == 'blocked':
            blockers.append(label)
        else:
            next_steps.append(f'{_line(status, 20)}: {label}')
    for job in jobs:
        status = job.get('status')
        label = ' '.join(filter(None, (_line(job.get('id'), 24), _line(job.get('name'), 36),
                                      _line(status, 20))))
        if job.get('integrated'):
            changes.append(f'{label} · integrated')
        elif status in ('failed', 'blocked'):
            blockers.append(f"{label}: {_line(job.get('activity') or job.get('task'), 120)}")
        elif status in ('running', 'queued', 'verified'):
            task = _line(job.get('task'), 120)
            workers.append(f'{label}: {task}' + (' · review patch' if status == 'verified' else ''))
        elif status == 'finished':
            results.append(f"{label}: {_line(job.get('task'), 120)}")
    reported = []
    for text in _report_lines(recent):
        if re.match(r'(?i)^(?:blocked|blockers?|unable to|cannot|waiting for)\b', text):
            blockers.append(text)
        elif re.match(r'(?i)^(?:next(?: steps?)?|remaining|todo|still need|follow[- ]?up)\b', text):
            next_steps.append(text)
        elif re.match(r'(?i)^(?:tests?|verification|checks?|validated|tested)\b', text):
            checks.append('Reported: ' + text)
        elif re.match(r'(?i)^(?:changes?|edited|created|modified|updated)\b', text):
            changes.append('Reported: ' + text)
        else:
            reported.append(text)
    title = 'Session handoff'
    if conversation_id:
        title += ' · ' + _line(conversation_id, 60)
    if cwd:
        title += ' · ' + _line(cwd, 160)
    lines = [title, 'Goal: ' + (first or latest or 'No request recorded.')]
    if latest and latest != first:
        lines.append('Latest request: ' + latest)

    def section(label, items, default, size=360):
        unique = {}
        used = 0
        for item in items:
            if item and item not in unique:
                unique[item] = None
                used += len(item) + 3
                if used > size:
                    break
        lines.append(f'{label}: ' + (_clip(' · '.join(unique), size) or default))

    section('Decisions / results', reported[:2] + results[-3:], 'No result recorded.')
    section('Changes', reversed(changes), 'No confirmed file changes recorded.')
    section('Next steps', next_steps, 'None recorded.')
    section('Open jobs', workers, 'None listed.')
    section('Blockers', blockers, 'None recorded.')
    section('Checks', reversed(checks), 'No check result recorded.')
    if activity:
        section('Recent activity', (_line(item, 100) for item in activity[-3:]), 'None recorded.', 240)
    return '\n'.join(lines)
