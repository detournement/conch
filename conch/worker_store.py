"""Private, single-writer board checkpoints. No envelopes or saved authority."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from .secretguard import credential_findings
from .worker_team import profile, schema, typed_result

_SPEC = ('name', 'task', 'context', 'files', 'mode', 'effort', 'specialist', 'result_schema',
         'depends_on', 'base', 'patch_from', 'resolve_ids', 'review_id', 'resume_id')
_RESULT = ('ok', 'error', 'status', 'summary', 'data', 'received', 'input_tokens', 'output_tokens',
           'seconds', 'cost', 'files', 'checks', 'patch', 'base', 'snapshot', 'inputs', 'resolves',
           'review_of', 'findings', 'review_rejected', 'integrated_files', 'partial_integration',
           'superseded_by')
_JOB = re.compile(r'j[1-9][0-9]{0,14}')
_SECRET = re.compile(r'(?i)(?:password|passwd|passphrase|secret|token|api[ _-]?key|access[ _-]?key|auth(?:orization)?|credentials?)$')
_ASSIGNMENT = re.compile(r'''(?ix)(?:password|passwd|passphrase|secret|token|api[\s_-]?key|access[\s_-]?key|authorization|credentials?)\\?['"]?\s*[:=]|\bbearer\s+\S+|://[^/\s]+:[^/\s]+@''')


def _root():
    return Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'conch' / 'teams'


def _digest(value):
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def _private(path, directory=False):
    info = path.lstat()
    match = stat.S_ISDIR if directory else stat.S_ISREG
    if not match(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError('team state must be private and not a symlink')
    return info


def delete_saved(conversation):
    root = _root()
    if not conversation or not root.exists():
        return
    _private(root, True)
    prefix = _digest(str(conversation)) + '.'
    for path in root.glob(prefix + '*'):
        if not re.fullmatch('[a-f0-9]{64}', path.name[len(prefix):]):
            continue
        _private(path, True)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise OSError("worker board still open; close its session before deleting") from exc
            if not os.path.samestat(os.fstat(fd), _private(path, True)):
                raise OSError("worker board changed during deletion")
            for item in path.iterdir():
                item.unlink(missing_ok=True)
            path.rmdir()
        finally:
            os.close(fd)


def sensitive(text, *configs):
    # Credentials can recur in prompts, diffs, output, structured fields or
    # peer guidance. Withhold the entire record rather than edit a receipt.
    if _ASSIGNMENT.search(text) or credential_findings(text):
        return True
    for source in (*configs, os.environ):
        for key, value in source.items():
            if isinstance(value, str) and len(value) >= 4 and _SECRET.search(key):
                if json.dumps(value, ensure_ascii=False)[1:-1] in text:
                    return True
    return False


class BoardStore:
    def __init__(self, conversation, session):
        self.session = session
        self.cwd = os.path.realpath(session.cwd)
        self.key = _digest(str(conversation)) + '.' + _digest(self.cwd)
        self.path = _root() / self.key
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        _private(self.path.parent, True)
        self.path.mkdir(mode=0o700, exist_ok=True)
        _private(self.path, True)
        self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # A second shell must never claim that a live job was interrupted.
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.close()
            raise ValueError('worker board already open in another session') from exc

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def check(self):
        if (self.fd is None or os.path.realpath(self.session.cwd) != self.cwd
                or not os.path.samestat(os.fstat(self.fd), _private(self.path, True))):
            raise ValueError('worker workspace changed; reopen the conversation')

    def _write(self, name, text):
        self.check()
        checksum = _digest(self.key + name + text)
        fd, tmp = tempfile.mkstemp(dir=self.path)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(checksum + '\n')
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path / name)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _read(self, name):
        path = self.path / name
        if _private(path).st_size > 8 * 1024 * 1024:
            raise ValueError('team checkpoint too large')
        checksum, _, text = path.read_text(encoding='utf-8').partition('\n')
        if _digest(self.key + name + text) != checksum:
            raise ValueError('invalid worker checkpoint checksum')
        return json.loads(text)

    def save_profiles(self, profiles):
        text = json.dumps(profiles, ensure_ascii=False)
        if sensitive(text, self.session.config):
            raise ValueError('credentials cannot be saved in specialist profiles')
        self._write('profiles', text)

    def profiles(self):
        try:
            data = self._read('profiles')
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or len(data) > 64:
            raise ValueError('invalid specialist profiles')
        return {key: profile(key, value) for key, value in data.items()}

    def save(self, job):
        plan = (job.replacement or job).spec
        spec = {k: plan[k] for k in _SPEC if k in plan}
        result = {k: job.result[k] for k in _RESULT if k in job.result}
        data = dict(spec=spec, status=job.status, model=plan['choice'].label,
                    result=result, integrated=job.integrated, messages=job.messages,
                    seconds=job.describe()['seconds'])
        text = json.dumps(data, ensure_ascii=False, allow_nan=False)
        if (len(text.encode()) > 7 * 1024 * 1024
                or sensitive(text, self.session.config, plan.get('session_config', {}))):
            self._write(job.id, 'null')  # Never reuse an ID, even for withheld evidence.
            job.saved = False
        else:
            self._write(job.id, text)
            job.saved = True

    def remove(self, job):
        self.check()
        (self.path / job.id).unlink(missing_ok=True)

    def pending(self, ids):
        # A crash between applying a batch and saving the consumed receipts
        # must never leave those receipts available for a second integration.
        if ids:
            self._write('applying', json.dumps(ids))
        else:
            self.check()
            (self.path / 'applying').unlink(missing_ok=True)

    def restore(self):
        names = sorted((p.name for p in self.path.iterdir() if _JOB.fullmatch(p.name)),
                       key=lambda key: int(key[1:]))
        try:
            applying = self._read('applying')
            if not isinstance(applying, list) or not all(isinstance(v, str) and _JOB.fullmatch(v)
                                                       for v in applying):
                raise ValueError('invalid integration checkpoint')
            pending = set(applying)
        except FileNotFoundError:
            pending = set()
        jobs = {}
        for name in names:
            try:
                job = self._restore_one(name, self._read(name))
                if job.spec.get('review_id') and job.result.get('ok'):
                    from .coding_jobs import validate_review
                    validate_review(job, jobs[job.spec['review_id']])
                if name in pending:
                    job.status = 'blocked'
                    job.integrated = True
                    job.result = dict(ok=False, error='integration interrupted; inspect the checkout')
                    job.activity = job.result['error']
            except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
                job = self._restore_one(name, None)
                job.activity = 'Invalid checkpoint or withdrawn source; unavailable'
                job.result['error'] = job.activity
            jobs[name] = job
        if pending:
            for name in pending & jobs.keys():
                self.save(jobs[name])
            self.pending([])
        return jobs

    def _restore_one(self, name, data):
        from .fanout import EFFORTS, SUBAGENT_MODES, ModelChoice
        from .worker_jobs import Job
        if data is None:
            data = dict(status='withheld', spec=dict(task='Private or oversized worker data withheld',
                        mode='explore', effort='standard'), model='-/-', seconds=0,
                        integrated=False, messages=[], result={'ok': False})
        spec = data['spec']
        if (not isinstance(spec, dict) or spec.keys() - set(_SPEC)
                or spec['mode'] not in SUBAGENT_MODES or spec['effort'] not in EFFORTS
                or not isinstance(spec['task'], str)):
            raise ValueError('invalid worker spec')
        provider, _, model = data['model'].partition('/')
        spec['choice'] = ModelChoice(provider, model, spec['effort'], 'unknown')
        status = data['status']
        result = data['result']
        if status in ('running', 'paused', 'queued', 'reassigning'):
            status = 'interrupted'
            result = dict(ok=False, error='interrupted before completion; explicitly resume or retry')
        if 'result_schema' in spec and result.get('ok'):
            if typed_result(result['summary'], schema(spec['result_schema'])) != result['data']:
                raise ValueError('invalid typed result')
        job = Job(spec, {'cwd': self.session.cwd}, id=name, status=status, result=result,
                  integrated=data['integrated'], messages=data['messages'], restored=True, saved=True)
        job.ended = time.monotonic()
        job.started = job.ended - data['seconds']
        job.activity = result.get('error') or status
        job.done.set()
        if status == 'verified':
            from .coding_jobs import validate_receipt
            validate_receipt(job)
        return job
