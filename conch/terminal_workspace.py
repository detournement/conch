"""Small, inert snapshots for the inline workspace and its search row."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .secretguard import redact_credentials


def safe_line(value) -> str:
    text = ' '.join(str(value).split())
    text = ''.join(c for c in text if c.isprintable())
    return redact_credentials(text, '[credential redacted]')[0]


def rank(query, name, description):
    """Prefer exact slash names and literal matches over loose subsequences."""
    name = name.casefold().lstrip('/')
    if not query or name == query:
        return 0
    if name.startswith(query):
        return 1
    if query in name:
        return 2
    combined = name + ' ' + description.casefold()
    words = query.split()
    if all(word in combined for word in words):
        return 3
    for score, haystack in ((4, name), (5, combined)):
        for word in words:
            chars = iter(haystack)
            if not all(letter in chars for letter in word):
                break
        else:
            return score
    return None


_MENTION = re.compile(r'(?<!\S)@(?:"[^"\n]*"?|[^\s"]*)')


def mention_at(text: str, cursor: int):
    """Return the complete token bounds, including text after the caret."""
    if text.lstrip().startswith(('!', '/')) or text.count('`', 0, cursor) % 2:
        return None
    start = text.rfind('\n', 0, cursor) + 1
    if text.find('@', start, cursor) < 0:
        return None
    for token in _MENTION.finditer(text, start):
        if token.start() >= cursor:
            break
        if cursor <= token.end():
            quoted = text.startswith('@"', token.start())
            end = token.end()
            if not quoted:
                while end > cursor and text[end - 1] in '.,;?!':
                    end -= 1
            return token.start(), end, text[token.start() + 1:cursor].strip('"')
    return None


_PROBLEMS = {'failed', 'blocked', 'error', 'cancelled', 'interrupted', 'timeout', 'timed_out'}


@dataclass(frozen=True)
class Snapshot:
    plan: str = ''
    blocked: bool = False
    work: tuple = ()
    problems: int = 0
    active: int = 0
    review: tuple = ()
    changes: str = ''
    activity: str = ''

    @classmethod
    def capture(cls, workspace):
        """Call all providers in a background thread, never in a renderer."""
        plan = workspace.plan()
        jobs = workspace.jobs()
        labels = {job['id']: safe_line(job.get('name') or job['id']) for job in jobs}
        states = {job['id']: job['status'] for job in jobs}
        completed = sum(row['status'] == 'completed' for row in plan)
        current = next((row for status in ('blocked', 'running', 'pending')
                        for row in plan if row['status'] == status), None)
        summary = f'Plan {completed}/{len(plan)}' if plan else ''
        blocked = False
        if current:
            blocked = current['status'] == 'blocked'
            owner = current.get('owner')
            summary += ' · ' + {'running': 'Now', 'blocked': 'Blocked', 'pending': 'Next'}[current['status']]
            if owner:
                summary += ' · ' + labels.get(owner, owner)
            summary += ': ' + current['text']
        issues, live, results, review = [], [], [], []
        for job in jobs:
            state = job['status']
            key = job['id']
            name = labels[key]
            identity = safe_line(f'{name} {key}' if name != key else key)
            if state == 'verified':
                if not job.get('integrated'):
                    review.append(identity)
                continue
            deps = job.get('depends_on', ())
            if state in _PROBLEMS:
                target = issues
            elif state in ('running', 'queued'):
                target = live
                if state == 'queued':
                    waiting = [dep for dep in deps if states.get(dep) not in ('finished', 'verified', 'done')]
                    state = 'waiting' if waiting else 'ready'
                    deps = waiting
            else:
                if job.get('integrated'):
                    continue
                target = results
                if state == 'finished':
                    state = 'done'
            label = f"{identity} {state}"
            if deps:
                label += ' ← ' + ', '.join(labels.get(dep, str(dep)) for dep in deps)
            target.append(safe_line(label))
        activity = workspace.activity() if not workspace.quiet else []
        return cls(safe_line(summary), blocked, tuple(issues + live + results),
                   len(issues), len(live), tuple(review), safe_line(workspace.changes()),
                   safe_line(' · '.join(activity[-2:])) if activity else '')

    def mode(self, layout):
        if layout != 'auto':
            return layout
        if self.active or self.problems or self.review:
            return 'swarm'
        return 'code' if self.changes or self.plan else 'focus'

    def rows(self, layout, quiet, keys, width):
        """Priority order is also the order in which short screens keep rows."""
        mode = self.mode(layout)
        rows = []
        if self.review:
            extra = f' +{len(self.review) - 1}' if len(self.review) > 1 else ''
            text = f'{self.review[0]} verified{extra} · /diff'
            if width < 36:
                text = f'/diff · {len(self.review)} verified · {self.review[0]}'
            else:
                text += f" {keys['diff']} · {len(self.review)} ready for review"
            rows.append(('ok', text))
        if self.problems or (mode == 'swarm' and not quiet and (self.work or not self.review)):
            if quiet or mode != 'swarm':
                labels = self.work[:self.problems]
            elif layout == 'auto':
                labels = self.work[:self.problems + self.active]
            else:
                labels = self.work
            # Keep a route to the full list even if only one label fits.
            prefix = f"{keys['agents']} /agents · " if width >= 55 else '/agents · '
            if not labels:
                rows.append(('muted', prefix + 'No active workers'))
            else:
                rows.append(('error' if self.problems else 'running', prefix + ' · '.join(labels)))
        if self.blocked or (mode != 'focus' and self.plan and not quiet):
            rows.append(('warning' if self.blocked else 'section', self.plan))
        if not quiet and mode in ('code', 'swarm'):
            if self.changes:
                rows.append(('status', f"{keys['diff']} /diff · {self.changes}"))
            elif mode == 'code' and not self.review:
                rows.append(('status', f"{keys['diff']} /diff · No changes"))
        if mode != 'focus' and not quiet and self.activity:
            rows.append(('muted', self.activity))
        return rows
