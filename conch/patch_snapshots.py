"""Bind verified worker diffs to their evidence and exact prerequisite receipts."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re

from .coding import _MAX_PATCH


def fingerprint(job, result):
    """Review votes and integration state can change; the verified inputs cannot."""
    evidence = [job.id, job.spec['files'], result['base'], result['files'], result['checks'],
                result['inputs'], result['resolves']]
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode())
    digest.update(result['patch'].encode())
    return digest.hexdigest()


def validate_receipt(job):
    """Validate even recovered receipts before considering them for replay.

    A fingerprint identifies evidence, it doesn't authorize a write. Git must
    still reconstruct every applied patch and the parent must re-run checks.
    """
    spec, result = job.spec, job.result
    try:
        resolves = set(spec.get('resolve_ids', ()))
        if spec.get('resume_id'):
            resolves.add(spec['resume_id'])
        files, patch = result['files'], result['patch']
        valid = (spec['mode'] == 'coding' and job.status == result['status'] == 'verified'
                 and result['ok'] is True and not result.get('error')
                 and spec['base'] == result['base']
                 and re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', result['base'])
                 and isinstance(patch, str) and patch.startswith('diff --git ')
                 and len(patch.encode()) <= _MAX_PATCH
                 and isinstance(files, list) and files and len(files) == len(set(files))
                 and all(any(name == p or name.startswith(p + '/') for p in spec['files'])
                         for name in files)
                 and isinstance(result['checks'], list) and result['checks']
                 and all(c['exit_code'] == 0 and c['command'] for c in result['checks'])
                 and result['inputs'].keys() == set(spec.get('patch_from', ()))
                 and result['resolves'].keys() == resolves
                 and result['snapshot'] == fingerprint(job, result))
    except (AttributeError, KeyError, TypeError, UnicodeError):
        valid = False
    if not valid:
        raise ValueError(f'{job.id}: missing or changed verified patch receipt')


@dataclass(frozen=True)
class Snapshot:
    id: str
    base: str
    files: tuple[str, ...]
    patch: str
    digest: str
    inputs: tuple[tuple[str, str], ...]
    resolves: tuple[tuple[str, str], ...]
    rejected: tuple[tuple[str, tuple[int, ...]], ...]

    @classmethod
    def capture(cls, job, cwd):
        if (not job.done.is_set() or job.integrated or job.result.get('superseded_by')
                or job.envelope['cwd'] != cwd):
            raise ValueError(f'{job.id}: select only verified, unapplied coding jobs from this checkout')
        validate_receipt(job)
        result = job.result
        return cls(job.id, result['base'], tuple(result['files']), result['patch'], result['snapshot'],
                   tuple(result['inputs'].items()), tuple(result['resolves'].items()),
                   tuple((k, tuple(v)) for k, v in result.get('review_rejected', {}).items()))


class Snapshots:
    """One operation's immutable view; never infer consent to apply an ancestor."""

    def __init__(self, cwd, get_job):
        self.cwd = cwd
        self.get_job = get_job
        self._seen = {}
        self._visiting = set()

    def take(self, key, *, base=None, subset=False):
        if key in self._visiting:
            raise ValueError('Circular patch dependency')
        if key not in self._seen:
            job = self.get_job(key)
            item = Snapshot.capture(job, self.cwd)
            self._visiting.add(key)
            for dep, digest in item.inputs + item.resolves:
                other = self.take(dep, base=item.base if (dep, digest) in item.inputs else None)
                if other.digest != digest:
                    raise ValueError(f'{key}: snapshot of {dep} changed')
            self._visiting.remove(key)
            self._seen[key] = (job, item)
        item = self._seen[key][1]
        if item.rejected and not subset:
            raise ValueError(f'{key}: patch has rejected hunks; use /diff to integrate a selection')
        if base and item.base != base:
            raise ValueError(f'{key}: stale base; propose a resolution against current HEAD')
        return item

    def select(self, keys, *, base=None, subset=False):
        items = [self.take(key, base=base, subset=subset) for key in keys]
        if len(items) != len(set(keys)):
            raise ValueError('Duplicate patch snapshot')
        missing = {dep for item in items for dep, _ in item.inputs} - set(keys)
        if missing:
            raise ValueError('Explicitly include required snapshots together: ' + ', '.join(sorted(missing)))
        return items

    def recheck(self):
        for key, (job, item) in self._seen.items():
            if self.get_job(key) is not job or Snapshot.capture(job, self.cwd) != item:
                raise ValueError(f'{key}: snapshot or review decisions changed')

    def replacements(self, items):
        """A resolution consumes its sources instead of applying them again."""
        replaced = {}
        selected = {item.id for item in items}

        def visit(item, owner):
            for key, _ in item.resolves:
                if key in selected or (key in replaced and replaced[key] != owner):
                    raise ValueError(f'{key}: cannot apply a source and its replacement together')
                if key not in replaced:
                    replaced[key] = owner
                    visit(self._seen[key][1], owner)

        for item in items:
            visit(item, item.id)
        return [(self._seen[key][0], owner) for key, owner in replaced.items()]
