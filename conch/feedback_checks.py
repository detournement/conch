"""Local, side-effect-free checks. A passing document is not a passing run."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

from .terminal_drafts import private_text


_STOP = set('a an the to instead of you me for from be must please should this that task use always '
            'not after first before do then with and or in on when is it by only never now'.split())
_MARK = re.compile(r'^(\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?)(.+)$')


def words(text):
    tokens = []
    for word in re.findall(r'[^\W_]+', text.casefold()):
        if len(word) < 2 or word in _STOP:
            continue
        for ending in ('ing', 'ed', 's'):
            if len(word) >= len(ending) + 4 and word.endswith(ending):
                word = word[:-len(ending)]
                break
        tokens.append(word)
    return tokens


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def parse_check(text):
    kind, _, value = text.strip().partition(' ')
    value = value.strip()
    if not value or len(value) > 240 or not value.isprintable() or private_text(value):
        raise ValueError('Supply a short, non-sensitive check.')
    if kind in ('contains', 'excludes'):
        return [kind, value]
    if kind in ('order', 'tools'):
        parts = re.split(r'\s+(?:before|>)\s+', value, flags=re.I)
        if len(parts) == 2 and all(words(part) for part in parts) and parts[0].casefold() != parts[1].casefold():
            if kind == 'tools' and not all(re.fullmatch(r'[\w.:-]+', p) for p in parts):
                raise ValueError('Provide two exact tool names.')
            return [kind, *parts]
    raise ValueError('Use order A before B, tools A before B, contains TEXT or excludes TEXT.')


def infer(text):
    if re.search(r"\b(?:never|not|avoid|don['’]t)\b", text.split(' before ')[0], re.I):
        avoid = re.fullmatch(r'(?:avoid|never use|do not use)\s+(.+?)[.!]?', text, re.I)
        return ['excludes', avoid[1]] if avoid and 'before' not in text.lower() else None
    order = re.fullmatch(r'(.+?)\s+before\s+([^,.;]+)(?:,?\s+not after)?[.!]?', text, re.I)
    if order:
        a, b = (re.sub(r'^(?:please|always|first)\s+', '', s, flags=re.I) for s in order.groups())
        if words(a) and words(b) and words(a) != words(b):
            return ['order', a, b]
    return None


def _positions(tokens, part):
    query = words(part)
    if not query:
        return []
    return [i for i, t in enumerate(tokens) if t == query[0] and tokens[i:i+len(query)] == query]


def verdict(check, text, actions=()):
    """True/False only for an observable assertion. Missing evidence is unknown."""
    if not check:
        return None
    kind, *args = check
    if kind == 'tools':
        first, second = args
        for name, success in actions:
            if name == second:
                return False
            if name == first and success:
                return True if any(n == second and ok for n, ok in actions) else None
        return None
    if not text.strip():
        return None
    if kind in ('contains', 'excludes'):
        return (args[0].casefold() in text.casefold()) == (kind == 'contains')
    tokens = words(text)
    a, b = (_positions(tokens, part) for part in args)
    if not a or not b:
        return None
    # Interpret an explicit reverse connector rather than treating mention
    # order in “draft after checking stock” as execution order.
    left, right = (args if a[0] < b[0] else args[::-1])
    if re.search(r'\b(?:never|not|avoid|don\'t)\s+' + re.escape(left) + r'\b', text, re.I):
        return None
    reverse = re.search(re.escape(left) + r'\s+after\s+' + re.escape(right), text, re.I)
    return (a[0] < b[0]) != bool(reverse)


def label(check):
    return check[0] + ' ' + ' before '.join(check[1:])


def replay(row, old, new):
    check = row.get('check')
    if not check or check[0] == 'tools':
        return 'No document assertion. Execution unverified.'
    before, after = verdict(check, old), verdict(check, new)
    if after is False:
        raise ValueError('Proposed change still fails: ' + label(check))
    if before is False and after is True:
        return 'Walkthrough: failed before, passed after · ' + label(check) + '. Execution unverified.'
    return 'No failing-to-passing example for ' + label(check) + '. Execution unverified.'


def _paths(root, workspace):
    from .config import PROJECT_CONTEXT_FILES, loaded_project_instruction_files
    from .context_sources import _files
    seen = {}
    if workspace:
        skill_path = getattr(workspace, 'last_skill_path', None)
        if skill_path and skill_path.is_relative_to(root):
            seen[skill_path.relative_to(root).as_posix()] = 6
        sources = getattr(workspace, 'sources', None)
        if sources:
            for name in sources.attached_documents():
                seen[name] = 4
        for event in reversed(workspace.history.snapshot()):
            if event.name == 'read_file' and event.location and not event.failed and not event.declined:
                name = Path(event.location.rsplit(':', 1)[0])
                if not name.is_absolute() or name.is_relative_to(root):
                    seen.setdefault((name.relative_to(root) if name.is_absolute() else name).as_posix(), 3)
    for name in loaded_project_instruction_files():
        seen.setdefault(name.removesuffix(' (truncated)'), 2)
    for name in PROJECT_CONTEXT_FILES:
        seen.setdefault(name, 0)
    try:
        for name in _files(root):
            if re.search(r'(?i)(?:runbook|procedure|playbook|(?:^|/)skills?/|(?:^|/)skill\.md$)', name):
                seen.setdefault(name, 0)
                if len(seen) >= 64:
                    break
    except (OSError, ValueError):
        pass
    return list(seen.items())[:64]


def _steps(text):
    header = text.startswith('---\n') or text.startswith('---\r\n')
    fenced = False
    for i, line in enumerate(text.splitlines(), 1):
        if header:
            if i > 1 and line.strip() == '---':
                header = False
            continue
        if line.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
            continue
        if fenced or not line.strip() or line.lstrip().startswith(('#', '<', '|')) or len(line) > 2000:
            continue
        yield i, line


def suggest(row, root, workspace):
    """Rank whole instructions, not snippets of prompts or model output."""
    from .feedback_edits import _source
    target = set(words(row['text']))
    if not target:
        raise ValueError('Describe what should have happened before proposing a change.')
    candidates = []
    check = row.get('check')
    for name, weight in _paths(root, workspace):
        try:
            text = _source(root, name)
        except (ValueError, OSError):
            continue
        prior = None
        revision = digest(text)
        for number, line in _steps(text):
            match = _MARK.match(line)
            body = match[2] if match else line.strip()
            if check and check[0] == 'order' and prior and match and prior[0] == number - 1:
                previous = prior[1]
                if (verdict(check, previous[2] + '\n' + body) is False
                        and verdict(check, body + '\n' + previous[2]) is True):
                    candidates.append((100 + weight, name, number - 1,
                                       [previous[1] + body, match[1] + previous[2]], revision))
            prior = (number, match) if match else None
            overlap = target.intersection(words(body))
            if not overlap or body.casefold() == row['text'].casefold():
                continue
            if len(overlap) == 1 and not weight and len(target) > 1 and not match:
                continue
            if check and check[0] == 'order' and verdict(check, body) is True:
                continue
            score = len(overlap) * 5 + weight + int(bool(match))
            candidates.append((score, name, number, None, revision))
    if not candidates:
        owner = row.get('plugin', {}).get('name')
        scope = 'plugin:' + owner if owner else 'project'
        skill = row.get('skill')
        context = f'Skill {skill} has no matching writable workspace step.' if skill else 'No safe instruction matched.'
        raise ValueError(f"{context} Preview a local override: /feedback prefer {row['id']} {scope} {skill or 'TRIGGER'}")
    candidates.sort(key=lambda hit: -hit[0])
    best = candidates[0]
    if len(candidates) > 1 and candidates[1][0] == best[0]:
        raise ValueError('Several plausible steps. Choose /feedback propose ' + row['id'] + ' ' +
                         ' or '.join(f'{name}:{line}' for _, name, line, _, _ in candidates[:3]))
    return best[1:]
