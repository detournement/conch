"""Disposable website transaction boundaries. No external packages or accounts."""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from conch import checkout_recovery, installation, recovery, update, website


class WebsiteTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.dict(os.environ, dict(HOME=str(self.home), PATH='/usr/bin:/bin',
                                                       OPENAI_API_KEY='synthetic-test-value'), clear=True))
        self.state = self.home / '.local/state/conch'
        self.target = self.home / '.local/share/conch/venv'
        self.launcher = self.home / '.local/bin/conch'
        self.launcher.parent.mkdir(parents=True)
        self.archive = self.home / 'download.tar.gz'
        self.source = 'https://github.com/detournement/conch/archive/refs/heads/edge.tar.gz'

    def install(self):
        website.install('venv', self.target, self.launcher, False, self.archive, self.source,
                        self.source, 'a' * 40, 'b' * 64, False)

    def test_refuses_dangling_companion_link_or_unrelated_file(self):
        for name in ('conch-ask', 'conch-keys', 'conch-capture-host'):
            path = self.launcher.parent / name
            for link in (False, True):
                with self.subTest(name=name, link=link):
                    if link:
                        path.symlink_to(self.home / 'unrelated')
                    else:
                        path.write_text('do not overwrite')
                    before = path.lstat()
                    with self.assertRaisesRegex(installation.InstallError, 'Conflicting launcher'):
                        self.install()
                    self.assertTrue(os.path.samestat(path.lstat(), before))
                    self.assertFalse(self.target.exists())
                    path.unlink()

    def test_shared_or_linked_destinations_never_build(self):
        self.target.parent.mkdir(parents=True)
        self.target.parent.chmod(0o777)
        with self.assertRaisesRegex(installation.InstallError, 'Unsafe'):
            self.install()
        self.target.parent.chmod(0o700)
        self.state.parent.mkdir(parents=True)
        self.state.symlink_to(self.launcher.parent)
        with self.assertRaisesRegex(installation.InstallError, 'Unsafe'):
            self.install()
        self.assertFalse(self.target.exists())
        self.assertFalse((self.launcher.parent / 'install-method').exists())

    def test_manager_journals_stay_outside_tool_roots_across_install_and_rollback(self):
        locations = set()
        for manager, receipt in [('uv', 'uv-receipt.toml'), ('pipx', 'pipx_metadata.json')]:
            for name in ('tools', 'custom'):
                target = self.home / (manager + '-' + name) / 'conch-shell'
                journal = installation.recovery_dir(target, manager=manager)
                self.assertEqual(journal.parent, self.home)
                self.assertNotIn(journal, locations)
                locations.add(journal)
                target.mkdir(parents=True)
                (target / receipt).touch()
                self.assertEqual(installation.recovery_dir(target), journal)
                with recovery.locked(journal), recovery.candidate(journal, target) as stage:
                    (stage / receipt).touch()
                    recovery.activate(journal, target, stage, verify=lambda: self.assertTrue((target / receipt).is_file()))
                    recovery.restore(installation.recovery_dir(target), target)
                    self.assertEqual(list(target.parent.iterdir()), [target])
        ordinary = self.home / 'venvs/conch-shell'
        self.assertEqual(installation.recovery_dir(ordinary).parent, ordinary.parent)

    def test_upstream_drift_refuses_before_git_integration(self):
        # A local upstream can advance between resolving the branch and
        # fetching it. Never build or merge a revision we did not download.
        origin, checkout = self.home / 'origin', self.home / 'checkout'
        origin.mkdir()

        def git(path, *args):
            return subprocess.run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=test@example.invalid',
                                   '-c', 'commit.gpgsign=false', *args], cwd=path, capture_output=True,
                                  text=True, check=True).stdout.strip()

        git(origin, 'init', '-q')
        git(origin, 'commit', '--allow-empty', '-m', 'first')
        git(self.home, 'clone', '-q', str(origin), str(checkout))
        pinned = git(checkout, 'rev-parse', 'HEAD')
        git(origin, 'commit', '--allow-empty', '-m', 'incoming')
        with self.assertRaisesRegex(update.UpdateError, 'branch moved'):
            with checkout_recovery.checkout(checkout, expected_commit=pinned):
                self.fail('unapproved revision reached deployment')
        self.assertEqual(git(checkout, 'rev-parse', 'HEAD'), pinned)
        self.assertFalse((checkout / '.git/conch-checkout/current').exists())

    def test_lock_blocks_fresh_install_before_creating_candidate(self):
        self.target.parent.mkdir(parents=True)
        private = installation.recovery_dir(self.target)
        with recovery.locked(private), self.assertRaisesRegex(recovery.RecoveryError, 'progress'):
            self.install()
        self.assertFalse(self.target.exists())
        self.assertEqual(list(private.iterdir()), [])

    def test_configuration_changes_prevent_first_install(self):
        config = self.home / '.config/conch/env'
        config.parent.mkdir(parents=True)
        config.write_text('OPENAI_API_KEY=before\n')

        def rotate(staged, *_):
            (staged / 'bin').mkdir()
            config.write_text('OPENAI_API_KEY=rotated\n')

        with patch.object(installation, '_build', rotate), \
                patch.object(installation, '_verify', return_value=website.__version__), \
                self.assertRaisesRegex(installation.InstallError, 'changed'):
            self.install()
        self.assertEqual(config.read_text(), 'OPENAI_API_KEY=rotated\n')
        self.assertFalse(self.target.exists())
        self.assertFalse(self.launcher.is_symlink())
        self.assertNotIn('synthetic-test-value', self.out.getvalue())

    def test_metadata_failure_restores_environment_startup_and_new_links(self):
        self.target.mkdir(parents=True)
        (self.target / 'old').write_text('known good')
        self.state.mkdir(parents=True)
        (self.state / 'install-method').write_text('old method\n')
        (self.state / 'install-source').symlink_to(self.target / 'old')
        profile = self.home / '.zshrc'
        profile.write_text('# keep me\n')
        private = installation.recovery_dir(self.target)
        with recovery.locked(private), recovery.candidate(private, self.target) as stage:
            (stage / 'bin').mkdir()
            for name in website._TOOLS:
                path = stage / 'bin' / name
                path.write_text('#!/usr/bin/env python3\nfrom conch.app import main\n')
                path.chmod(0o700)
            changes = []
            remember = recovery.startup_recorder(private, changes)

            def publish():
                website._publish(self.target, self.launcher, 'venv', 'new source\n', self.state, remember)

            with self.assertRaisesRegex(installation.InstallError, 'Unsafe installation record'):
                recovery.activate(private, self.target, stage, verify=publish, startup=changes)
        self.assertEqual(list(self.launcher.parent.iterdir()), [])
        self.assertEqual((self.target / 'old').read_text(), 'known good')
        self.assertEqual((self.state / 'install-method').read_text(), 'old method\n')
        self.assertEqual(profile.read_text(), '# keep me\n')
        self.assertFalse((self.home / '.bashrc').exists())
