"""Failure injection with disposable environments. No external providers or packages."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conch import installation, recovery, update


class TransactionTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.target = self.root / 'private venv'
        self.target.mkdir()
        (self.target / 'version').write_text('old')
        self.state = installation.recovery_dir(self.target)
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.env = dict(PATH=os.environ['PATH'], HOME=str(self.root), OPENAI_API_KEY='synthetic-only-credential',
                        OTHER_SECRET='another-test-canary', PYTHONPATH='/not/trusted', PIP_TARGET='/wrong')
        stack.enter_context(patch.dict(os.environ, self.env, clear=True))

    def active(self):
        return (self.target / 'version').read_text()

    def install(self, version, verify):
        with recovery.locked(self.state), recovery.candidate(self.state, self.target) as staged:
            (staged / 'version').write_text(version)
            recovery.activate(self.state, self.target, staged, verify=verify)

    def test_rollback_from_standalone_helper_after_new_binary_breaks(self):
        self.install('new', lambda: self.assertEqual(self.active(), 'new'))
        self.assertIn(str(self.state / 'rollback.py'), self.output.getvalue())
        (self.target / 'version').unlink()
        for _ in range(2):
            run = subprocess.run([sys.executable, '-I', self.state / 'rollback.py'], cwd=self.root,
                                 capture_output=True, text=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(self.active(), 'old')
        self.assertEqual(self.state.stat().st_mode & 0o077, 0)
        self.assertNotIn('synthetic-only-credential', (self.state / 'transaction.json').read_text())

    def test_interrupted_between_exchange_and_commit(self):
        code = '''import os, sys
from pathlib import Path
from conch import recovery
state, dest = map(Path, sys.argv[1:])
with recovery.locked(state), recovery.candidate(state, dest) as stage:
    (stage / 'version').write_text('incomplete')
    recovery.activate(state, dest, stage, verify=lambda: os._exit(42))
'''
        run = subprocess.run([sys.executable, '-E', '-c', code, self.state, self.target],
                             cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=10)
        self.assertEqual(run.returncode, 42, run.stderr)
        self.assertEqual(self.active(), 'incomplete')
        with self.assertRaisesRegex(recovery.RecoveryError, 'Recover'):
            self.install('other', lambda: None)
        with recovery.locked(self.state):
            recovery.restore(self.state, self.target)
        self.assertEqual(self.active(), 'old')

    def test_repeated_upgrades_keep_last_good_environment(self):
        self.install('second', lambda: self.assertEqual(self.active(), 'second'))
        self.install('third', lambda: self.assertEqual(self.active(), 'third'))
        with recovery.locked(self.state):
            recovery.restore(self.state)
        self.assertEqual(self.active(), 'second')

    def test_failed_check_and_cancel_restore_previous_installation(self):
        for failure in [OSError(28, 'disk full'), PermissionError('denied'), KeyboardInterrupt()]:
            def verify():
                self.assertEqual(self.active(), 'bad')
                raise failure
            with self.assertRaises(type(failure)):
                self.install('bad', verify)
            self.assertEqual(self.active(), 'old')

    def test_concurrent_and_unrelated_replacement_refused(self):
        with recovery.locked(self.state):
            with self.assertRaisesRegex(recovery.RecoveryError, 'progress'):
                self.install('race', lambda: None)
        self.install('second', lambda: self.assertEqual(self.active(), 'second'))
        self.target.rename(self.root / 'moved')
        self.target.mkdir()
        (self.target / 'version').write_text('separate install')
        with recovery.locked(self.state), self.assertRaisesRegex(recovery.RecoveryError, 'different'):
            recovery.restore(self.state)
        self.assertEqual(self.active(), 'separate install')

    def test_failed_build_keeps_launchers_and_previous_recovery(self):
        self.install('working', lambda: self.assertEqual(self.active(), 'working'))
        with recovery.locked(self.state), patch.object(installation, '_build', side_effect=TimeoutError()), \
                self.assertRaises(TimeoutError):
            installation.deploy(self.target, self.state, 'invalid', snapshot='old')
        self.assertEqual(self.active(), 'working')
        with recovery.locked(self.state):
            recovery.restore(self.state)
        self.assertEqual(self.active(), 'old')

    def test_changed_credential_source_blocks_activation_without_rewriting_it(self):
        def build(staged, *_):
            (staged / 'version').write_text('candidate')
            (staged / 'bin').mkdir()
            os.environ['OPENAI_API_KEY'] = 'rotated-during-upgrade'
        original = installation.readiness.fingerprint()
        with recovery.locked(self.state), patch.object(installation, '_build', build), \
                patch.object(installation, '_verify', return_value='1.2.0'), \
                self.assertRaisesRegex(installation.InstallError, 'credential sources changed'):
            installation.deploy(self.target, self.state, 'invalid', snapshot=original)
        self.assertEqual(self.active(), 'old')
        self.assertEqual(os.environ['OPENAI_API_KEY'], 'rotated-during-upgrade')

    def test_build_neither_inherits_secrets_nor_echoes_untrusted_output(self):
        probe = 'import os; print([n for n in ("OPENAI_API_KEY", "OTHER_SECRET", "PIP_TARGET", "PYTHONPATH") if n in os.environ])'
        self.assertEqual(installation._run([sys.executable, '-c', probe], self.root, 'build'), '[]')
        with self.assertRaises(installation.InstallError) as failure:
            installation._run([sys.executable, '-c', 'raise SystemExit("sensitive backend output")'], self.root, 'build')
        self.assertNotIn('sensitive backend output', str(failure.exception))

    def test_venv_survives_removal_of_bootstrap_python_shim(self):
        shim = self.root / 'python3'
        shim.symlink_to(sys.executable)
        staged = self.root / 'candidate'
        # Use a real stdlib venv; stop at the package installation boundary.
        with patch.object(sys, 'executable', str(shim)), self.assertRaisesRegex(
                installation.InstallError, 'Installing the candidate package'):
            installation._build(staged, None, 'unreachable', False, self.root, shutil.which('false') or '/bin/false')
        shim.unlink()
        self.assertEqual(installation._run([staged / 'bin/python', '-I', '-c', 'import sys;print(sys.prefix)'],
                                           self.root, 'verify'), str(staged))

    def test_fresh_preflight_refuses_symlink_or_full_volume_before_writes(self):
        link = self.root / 'linked'
        link.symlink_to(self.target)
        with self.assertRaisesRegex(installation.InstallError, 'symlinked'):
            installation.preflight(link, self.root / 'conch', fresh=True)
        new = self.root / 'new'
        usage = shutil.disk_usage(self.root)._replace(free=0)
        with patch.object(shutil, 'disk_usage', return_value=usage), self.assertRaisesRegex(installation.InstallError, 'space'):
            installation.preflight(new, self.root / 'conch', fresh=True)
        self.assertFalse(new.exists())
        self.assertEqual(self.active(), 'old')

    def test_pinned_archive_tracks_its_original_branch_on_next_upgrade(self):
        commit = '1' * 40
        spec = update._source_spec(update._OFFICIAL_SOURCE)
        with patch.object(update, '_remote_refs', return_value={'refs/heads/edge': commit}):
            resolved, revision = update._resolve_archive(self.root, spec)
        url = resolved.split(' @ ')[1]
        self.assertEqual(url, f'{update._OFFICIAL_REPOSITORY}/archive/{commit}.tar.gz')
        record = dict(commit=revision, source=update._OFFICIAL_SOURCE, resolved=url)
        with patch.object(update.identity, 'install_source_record', return_value=record), \
                patch.object(update, '_direct_url', return_value={'url': url, 'archive_info': {}}):
            self.assertEqual(update._installed_source(None)[0], spec)
            record.pop('resolved')
            self.assertEqual(update._installed_source(None)[0], resolved)

    def test_failed_activation_keeps_previous_rollback_and_restores_profile(self):
        from conch.launchers import RepairReport, _save

        self.install('working', lambda: self.assertEqual(self.active(), 'working'))
        profile = self.root / '.zshrc'
        profile.write_text('original')
        changes = []
        report = RepairReport(self.target, before_write=recovery.startup_recorder(self.state, changes))

        def verify():
            _save(profile, 'new', 'original', self.root, report)
            raise PermissionError('second profile is read only')

        with recovery.locked(self.state), recovery.candidate(self.state, self.target) as staged:
            with self.assertRaises(PermissionError):
                recovery.activate(self.state, self.target, staged, verify=verify, startup=changes)
            self.assertEqual(self.active(), 'working')
            self.assertEqual(profile.read_text(), 'original')
            recovery.restore(self.state)
            self.assertEqual(self.active(), 'old')

    def test_corrupt_release_and_interrupted_download_never_reach_installer(self):
        spec = update._source_spec(update._OFFICIAL_REPOSITORY + '/releases/download/v1.1.0/conch_shell-1.1.0.tar.gz')
        for response, message in (([b'incomplete', TimeoutError()], 'download failed'),
                                  ([b'corrupt', b''], 'checksum mismatch')):
            with tempfile.TemporaryDirectory(dir=self.root) as tmp, patch.object(update, 'build_opener') as opener:
                opener.return_value.open.return_value.__enter__.return_value.read.side_effect = response
                with self.assertRaisesRegex(update.UpdateError, message):
                    update._release_archive(spec + '#sha256=' + 'a' * 64, Path(tmp))
            self.assertEqual(self.active(), 'old')

    def test_rejects_credential_sources_and_corrupt_release_metadata(self):
        for url in ('https://example.org/app?token=private', 'https://account:private@example.org/app',
                    'http://example.org/app', 'https://example.org/app#token=private'):
            with self.assertRaises(update.UpdateError) as error:
                update._source_spec(url)
            self.assertNotIn('private', str(error.exception))
        spec = update._source_spec(update._OFFICIAL_REPOSITORY + '/releases/download/v1.1.0/conch_shell-1.1.0.tar.gz')
        with patch.object(update, 'build_opener') as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'garbage'
            with self.assertRaisesRegex(update.UpdateError, 'checksum'):
                update._verified_spec(spec)
            response.read.return_value = b'a' * 64 + b'  conch_shell-1.1.0.tar.gz\n'
            self.assertEqual(update._verified_spec(spec), spec + '#sha256=' + 'a' * 64)
