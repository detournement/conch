"""Run the actual plugin commands across isolated shell restarts."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class OptionalPluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = {'HOME': tmp.name, 'PATH': os.defpath, 'LANG': 'en_US.UTF-8'}

    def launch(self, *args, code=None, ok=True):
        result = subprocess.run(
            [sys.executable, '-IB', '-c',
             'import sys; sys.path.insert(0, sys.argv.pop(1)); ' +
             (code or 'from conch.app import main;main()'), str(ROOT), 'plugin', *args],
            env=self.env, cwd=self.home, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=25,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout)
        return result.stdout

    def commands(self):
        return set(json.loads(self.launch(code='from conch.commands import slash_command_names; '
                                          'import json; print(json.dumps(slash_command_names()))')))

    def test_core_works_and_ebay_are_separate_reversible_installs(self):
        original = self.commands()
        self.assertIn('/plan', original)
        self.assertFalse(original.intersection(('/capitol', '/compile', '/ebay')))
        works, ebay = str(ROOT / 'conch/capitol'), str(ROOT / 'conch/ebay')
        self.assertIn('works@1', self.launch('install', ebay, '--trust', ok=False))
        self.assertIn('disabled', self.launch('install', works))
        self.assertEqual(self.commands(), original)
        self.launch('enable', 'works', ok=False)
        self.launch('enable', 'works', '--trust')
        self.assertEqual(self.commands(), original | {'/capitol', '/compile'})
        self.launch('install', ebay, '--trust')
        self.assertEqual(self.commands(), original | {'/capitol', '/compile', '/ebay'})
        self.launch('disable', 'works', ok=False)
        self.launch('uninstall', 'works', ok=False)
        self.launch('uninstall', 'ebay')
        binding = self.launch(code=(
            'from conch.kernel.store import MissionStore, default_kernel_db_path; '
            'store = MissionStore(default_kernel_db_path()); '
            'mission = store.create_mission({"goal":"Track pending workflow"}); '
            'print(store.record_binding(mission, "capitol_run", {"run_id":"r1"})); store.close()'
        )).strip()
        self.assertIn('active jobs', self.launch('uninstall', 'works', ok=False))
        self.launch(code=(
            'from conch.kernel.store import MissionStore, default_kernel_db_path; '
            'store = MissionStore(default_kernel_db_path()); '
            f'store.update_binding({binding!r}, status="completed"); store.close()'
        ))
        self.launch('uninstall', 'works')
        self.assertEqual(self.commands(), original)

    def test_rejected_update_keeps_enabled_code_and_rollback(self):
        root = self.home / 'standalone'
        root.mkdir()
        descriptor = root / 'conch-plugin.json'
        code = root / 'plugin.py'

        def version(number, name):
            descriptor.write_text(json.dumps({'name': 'example', 'api': 1, 'version': number,
                                              'native': 'plugin.py'}))
            code.write_text(f'def register(api):\n    api.command({name!r}, print, description="Example")\n')

        version('1', '/first')
        self.launch('install', str(root), '--trust')
        version('2', '/second')
        self.launch('update', 'example', '--trust')
        version('3', '/plan')
        self.launch('update', 'example', '--trust', ok=False)
        personal = self.home / '.config/conch/commands'
        personal.mkdir(parents=True, exist_ok=True)
        (personal / 'mine.md').write_text('Personal command')
        version('3', '/mine')
        self.launch('update', 'example', '--trust', ok=False)
        code.write_text('def register(api):\n    api.session_tool("local_shell", object())\n')
        self.launch('update', 'example', '--trust', ok=False)
        self.assertIn('/second', self.commands())
        code.write_text('raise RuntimeError("private detail")\n')
        self.assertNotIn('private detail', self.launch('update', 'example', '--trust', ok=False))
        self.launch('rollback', 'example', '--trust')
        self.assertIn('/first', self.commands())
        self.assertNotIn('/second', self.commands())

    def test_explicit_python_distribution_import_and_drift(self):
        # Real Python package metadata in an isolated import path. Discovery
        # alone and inspecting a package must never execute its module body.
        dist = self.home / 'weather-1.0.dist-info'
        dist.mkdir()
        (dist / 'METADATA').write_text('Metadata-Version: 2.1\nName: weather\nVersion: 1.0\n')
        (dist / 'entry_points.txt').write_text('[conch.plugins]\nweather = weather\n')
        (dist / 'RECORD').write_text('weather.py,,\nweather-1.0.dist-info/entry_points.txt,,\n')
        module = self.home / 'weather.py'
        module.write_text('from conch.plugins import SlashCommand, register_slash_command\n'
                          'register_slash_command(SlashCommand("/sun", "/sun", "Weather", print))\n')
        script = ('sys.path.insert(0, str(__import__("pathlib").Path.home())); '
                  'from conch.commands import slash_command_names;from conch.plugin_cli import main; '
                  'print("before", "/sun" in slash_command_names());raise SystemExit(main(sys.argv[2:]))')
        self.assertIn('before False', self.launch('inspect', 'python:weather', code=script))
        self.launch('install', 'python:weather', code=script)
        self.assertIn('before False', self.launch('list', code=script))
        load = ('sys.path.insert(0, str(__import__("pathlib").Path.home())); '
                'from conch import plugin_store, plugin_runner, plugins; '
                'plugins.load_builtin_plugins(); row = plugin_store.list_plugins()[0]; '
                'row["enabled"] = True; plugin_runner.load_records([row]); '
                'print("registered", bool(plugins.slash_handler("/sun")))')
        self.assertIn('registered True', self.launch(code=load))
        module.write_text('raise SystemExit("changed module must never run")')
        self.assertIn('registered False', self.launch(code=load))
