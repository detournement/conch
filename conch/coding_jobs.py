"""Parent-owned evidence and approval gates for isolated coding jobs."""
from __future__ import annotations

import json
import os
from pathlib import Path

from .coding import CodingWorkspace, base_commit, integrate, normalize_files, select_patch
from .ebrake import checkpoint
from .policy import REQUIRED_POLICY


def validate_authority(session):
    if getattr(session.builtin_clients.get('local_shell'), '_exec_backend', None) is not None:
        raise ValueError('coding checks cannot run outside the configured sandbox')
    if REQUIRED_POLICY.names():
        raise ValueError('process-local required policies cannot be inherited by coding workers')
    active = {tool['function']['name'] for tool in session.chat_state.tools}
    if not {'read_file', 'edit_file', 'write_file'} <= active & session.builtin_clients.keys():
        raise ValueError('coding requires active read_file, edit_file and write_file tools')
    if session.permissions.get_permission_mode() not in ('accept_edits', 'yolo'):
        raise ValueError('coding workers require accept_edits or agent mode for unattended edits')


class _OwnedEdit:
    """Check the actual tool arguments, after any hook rewrite, before touching disk."""
    name = 'files'

    def __init__(self, files, owned, cwd):
        self.files = files
        self.owned = owned
        self.cwd = cwd

    def call_tool(self, name, arguments):
        raw = str(arguments.get('path') or '').strip()
        try:
            if name not in ('edit_file', 'write_file') or os.path.isabs(raw) or raw.startswith('~'):
                raise ValueError('expected a relative file path')
            target, = normalize_files(self.cwd, [raw])
            if not any(target == f or target.startswith(f + '/') for f in self.owned):
                raise ValueError('outside declared ownership')
        except ValueError as exc:
            return {'isError': True, 'content': [{'type': 'text', 'text': f'Refused: {exc}'}]}
        return self.files.call_tool(name, arguments)


def restrict_edits(clients, owned, cwd):
    for name in ('edit_file', 'write_file'):
        if name in clients:
            clients[name] = _OwnedEdit(clients[name], owned, cwd)


def _checks(config):
    command = str(config.get('fanout_check') or '').strip()
    return [command] if command else []


def run_coding(job, envelope, execute, serial, controller):
    spec = job.spec
    result = {}
    try:
        controller.wait((job.cancel,))
        with CodingWorkspace(envelope['cwd'], spec['files'], spec['base']) as workspace:
            if spec.get('initial_patch'):
                integrate(workspace.cwd, [spec['initial_patch']])
            result = execute(dict(envelope, cwd=workspace.cwd), spec['timeout'], serial)
            if not result.get('ok'):
                return result
            controller.wait((job.cancel,))
            job.activity = 'checking changed files'
            receipt = workspace.finish(_checks(envelope['config']), job.cancel, spec['timeout'])
            if not receipt['error'] and (not receipt['patch'] or not receipt['checks']):
                receipt.update(status='blocked', error=(
                    'No changes to verify' if not receipt['patch'] else
                    'No trusted fanout_check configured; patch not verified'))
            result.update(receipt, base=spec['base'], ok=receipt['status'] == 'verified')
    except (ValueError, OSError) as exc:
        result.update(ok=False, status='blocked', error=str(exc))
    return result


def apply_jobs(session, jobs, cancel, *, selections=None, before_write=None):
    """Verify the batch against current HEAD, approve it, then preflight the real targets."""
    from .fanout import DEFAULT_TIMEOUT, _positive_int
    from .secretguard import redact_credentials

    if any(not j.done.is_set() or j.status != 'verified' or j.integrated
           or j.envelope['cwd'] != session.cwd for j in jobs):
        raise ValueError('select only verified, unapplied coding jobs from this checkout')
    if selections is not None:
        # Runs under the same lock as ordinary integration. Record explicit
        # rejections even if checks or approvals later block the accepted set.
        for job in jobs:
            original, accepted, rejected = selections[job.id]
            if job.result['patch'] != original:
                raise ValueError('Worker patch changed; reopen /diff')
            if rejected:
                prior = job.result.setdefault('review_rejected', {})
                for name, ids in rejected.items():
                    prior[name] = sorted(ids | set(prior.get(name, ())))
        jobs = [job for job in jobs if selections[job.id][1]]
        if not jobs:
            return 'Rejected selection. No files changed.'
    validate_authority(session)
    checks = _checks(session.config)
    if not checks:
        raise ValueError('integration requires a trusted fanout_check')
    checkpoint(cancelled=(cancel,))
    base = base_commit(session.cwd)
    proposals = []
    for job in jobs:
        result = job.result
        files, patch = result['files'], result['patch']
        rejected = result.get('review_rejected', {})
        if selections is not None:
            accepted = selections[job.id][1]
            if any(set(ids) & set(rejected.get(name, ())) for name, ids in accepted.items()):
                raise ValueError('Worker patch or review decisions changed; reopen /diff')
            files, patch = select_patch(session.cwd, base, patch, files, accepted)
        elif rejected:
            raise ValueError('Patch has rejected hunks; use /diff to integrate a selection')
        proposals.append((job, files, patch))
    patches = [patch for _, _, patch in proposals]
    paths = [path for _, files, _ in proposals for path in files]
    with CodingWorkspace(session.cwd, paths, base) as workspace:
        integrate(workspace.cwd, patches)
        receipt = workspace.finish(checks, cancel, _positive_int(
            session.config, 'fanout_timeout', DEFAULT_TIMEOUT))
        if receipt['status'] != 'verified':
            return 'Integration refused: ' + json.dumps({k: v for k, v in receipt.items() if k != 'patch'})
        root = Path(workspace.root)
    client = session.builtin_clients['edit_file']
    for job, files, patch in proposals:
        # Approval must describe the same subset we verified and will apply.
        preview, _ = redact_credentials(patch, '[credential redacted]')
        reason = client._approve_change('Integrate', job.id, str(root / files[0]),
                                        preview.splitlines())
        if reason:
            return reason
    checkpoint(cancelled=(cancel,))
    if cancel.is_set() or session._closed_event.is_set() or base_commit(session.cwd) != base:
        raise ValueError('integration cancelled or HEAD changed during verification')
    label = 'integrate ' + ', '.join(job.id for job in jobs)
    (before_write or client._fire_before_run)(label)
    checkpoint(cancelled=(cancel,))
    validate_authority(session)
    if (cancel.is_set() or session._closed_event.is_set() or base_commit(session.cwd) != base
            or checks != _checks(session.config)):
        raise ValueError('integration cancelled, HEAD or verification settings changed')
    applied = integrate(session.cwd, patches)
    for job, files, patch in proposals:
        # A partial integration consumes the original receipt too. Never offer
        # the full stale patch to another integration or resume operation.
        if selections is not None:
            job.result['integrated_files'] = files
            job.result['partial_integration'] = patch != job.result['patch']
            job.activity = 'partially integrated' if job.result['partial_integration'] else 'integrated'
        job.integrated = True
    return json.dumps(dict(status='integrated', files=applied, checks=receipt['checks'], base=base))
