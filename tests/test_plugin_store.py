"""Filesystem and trust boundary tests; no network, credentials or remote jobs."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from conch import plugin_store as store


class PluginStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.base), "XDG_DATA_HOME": str(self.base / "data"),
            "XDG_STATE_HOME": str(self.base / "state"), "XDG_CONFIG_HOME": str(self.base / "config"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(self._release_dirs)
        self.busy = self._patch("conch.plugin_runner.busy", return_value=False)
        self.validate = self._patch("conch.plugin_runner.validate_activation")

    def _patch(self, name, **kwargs):
        patcher = mock.patch(name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _release_dirs(self):
        for directory, _, _ in os.walk(self.base):
            Path(directory).chmod(0o700)

    def plugin(self, name="example", **fields):
        root = self.base / name
        root.mkdir(exist_ok=True)
        spec = {"api": 1, "name": name, "version": "1.0.0", **fields}
        (root / "conch-plugin.json").write_text(json.dumps(spec))
        return str(root)

    def market(self, *entries):
        market = self.base / "catalog"
        (market / ".claude-plugin").mkdir(parents=True, exist_ok=True)
        (market / ".claude-plugin/marketplace.json").write_text(json.dumps({
            "name": "catalog", "owner": {"name": "Test"}, "plugins": list(entries),
        }))
        return market

    def test_browse_filters_without_fetching_entries_or_running_code(self):
        market = self.market(
            {"name": "demo", "description": "Review a listing", "source": "./demo"},
            {"name": "other", "source": {"source": "url", "url": "https://example.org/a.git"}},
        )
        (market / "demo").mkdir()
        (market / "demo/plugin.py").write_text("raise RuntimeError('not during discovery')")
        git = self._patch("conch.plugin_store.subprocess.run")
        locator, results = store.browse("LISTING", str(market))
        self.assertEqual([row["name"] for row in results], ["demo"])
        self.assertFalse(store.state_path().exists())
        self.assertEqual(store.inspect_plugin(f"demo@{locator}")["name"], "demo")
        self.assertEqual(store.browse("absent", str(market))[1], [])
        git.assert_not_called()

    def test_browse_pins_only_the_official_branch_and_rejects_ambiguous_names(self):
        sha = "a" * 40
        market = self.market({"name": "demo", "source": "./demo"})
        lookup = self._patch("conch.plugin_store._run_git", return_value=sha + "\trefs/heads/main")
        checkout = self._patch("conch.plugin_store._git", return_value=market)
        locator, entries = store.browse()
        self.assertEqual(locator, "https://github.com/detournement/conch-plugins.git#" + sha)
        self.assertEqual(entries[0]["name"], "demo")
        self.assertEqual(checkout.call_args.args[1], sha)
        lookup.return_value = sha + "\trefs/heads/unreviewed"
        with self.assertRaisesRegex(ValueError, "commit"):
            store.browse()
        for row in ({"name": "demo"}, {"name": "other", "description": "bad\ncommand"}):
            self.market({"name": "demo"}, row)
            with self.assertRaises(ValueError):
                store.browse(source=str(market))

    def test_inspect_and_install_are_inert_private_and_detached(self):
        source = self.plugin(native="plugin.py", permissions=["calendar:read"])
        root = Path(source)
        marker = self.base / "executed"
        code = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        (root / "plugin.py").write_text(code)
        (root / "__init__.py").write_text(code)
        preview = store.inspect_plugin(source)
        self.assertFalse(store.state_path().exists())
        self.assertIn("calendar:read", preview["permissions"])
        self.assertIn("full host access", " ".join(preview["permissions"]))
        (root / ".git").mkdir()
        (root / "__pycache__").mkdir()
        (root / "__pycache__/plugin.pyc").write_bytes(b"stale")
        installed = store.install(source)
        self.assertEqual(preview["digest"], installed["digest"])
        pinned = Path(installed["root"])
        self.assertEqual(pinned.name, installed["digest"])
        self.assertFalse((pinned / ".git").exists())
        self.assertFalse((pinned / "__pycache__").exists())
        self.assertEqual(stat.S_IMODE(store.state_path().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(pinned.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(pinned.stat().st_mode), 0o500)
        self.assertEqual(stat.S_IMODE((pinned / "plugin.py").stat().st_mode), 0o400)
        (root / "plugin.py").write_text("raise RuntimeError()")
        with self.assertRaisesRegex(ValueError, "trust"):
            store.enable("example")
        self.assertEqual(store.active_plugins(), [])
        self.assertFalse(marker.exists())
        self.validate.assert_not_called()
        store.enable("example", trust=True)
        self.assertEqual((pinned / "plugin.py").read_text(), code)
        self.assertEqual(store.active_plugins()[0]["digest"], preview["digest"])

    def test_failed_upgrades_keep_current_and_rollback_pins(self):
        first = store.install(self.plugin(), trust=True)
        self.plugin(version="2", permissions=["write:data"])
        with self.assertRaisesRegex(ValueError, "trust"):
            store.install("example", update=True)
        self.assertEqual(store.active_plugins(), [first])
        second = store.install("example", update=True, trust=True)
        source = self.plugin(version="3")
        failed_root = store.state_path().parent / store.inspect_plugin(source)["digest"]
        self.validate.side_effect = ValueError("activation failed")
        with self.assertRaisesRegex(ValueError, "activation failed"):
            store.install(source, update=True, trust=True)
        self.validate.side_effect = None
        self.assertFalse(failed_root.exists())
        with mock.patch.object(store, "_atomic_write_text", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(ValueError, "disk full"):
                store.install(source, update=True, trust=True)
        self.assertFalse(failed_root.exists())
        self.assertEqual(store.active_plugins(), [second])
        with self.assertRaisesRegex(ValueError, "trust"):
            store.rollback("example")
        self.assertEqual(store.rollback("example", trust=True), first)
        self.assertEqual(store.active_plugins(), [first])
        user = self.base / "state/saved"
        user.parent.mkdir()
        user.write_text("resume me")
        store.uninstall("example")
        self.assertEqual(user.read_text(), "resume me")
        self.assertFalse(Path(first["root"]).exists())
        self.assertFalse(Path(second["root"]).exists())

    def test_provider_order_version_conflicts_and_removal_guards(self):
        consumer = self.plugin("a-client", requires=["queue@2"])
        store.install(consumer)
        store.install(self.plugin("z-service", provides=["queue@1"]), trust=True)
        with self.assertRaisesRegex(ValueError, "queue@2"):
            store.enable("a-client", trust=True)
        service = self.plugin("z-service", provides=["queue@2"])
        store.install(service, update=True, trust=True)
        store.enable("a-client", trust=True)
        self.assertEqual([r["name"] for r in store.active_plugins()], ["z-service", "a-client"])
        with self.assertRaisesRegex(ValueError, "queue@2"):
            store.install(self.plugin("other", provides=["queue@2"]), trust=True)
        for action in (store.disable, store.uninstall):
            with self.assertRaisesRegex(ValueError, "a-client"):
                action("z-service")
        with self.assertRaisesRegex(ValueError, "queue@2"):
            store.rollback("z-service", trust=True)
        self.busy.return_value = True
        for action in (store.disable, store.uninstall):
            with self.assertRaisesRegex(ValueError, "jobs"):
                action("a-client")
        with self.assertRaisesRegex(ValueError, "jobs"):
            store.install(self.plugin("a-client", version="2"), update=True, trust=True)
        self.busy.return_value = False
        store.disable("a-client")
        store.uninstall("a-client")
        store.uninstall("z-service")
        self.assertEqual(store.list_plugins(), [])

    def test_cycles_and_unversioned_capabilities_rejected_before_activation(self):
        store.install(self.plugin("a", provides=["a@1"], requires=["b@1"]))
        with self.assertRaisesRegex(ValueError, "cycle"):
            store.install(self.plugin("b", provides=["b@1"], requires=["a@1"]))
        with self.assertRaisesRegex(ValueError, "versioned"):
            store.install(self.plugin("b", provides=["b"]))
        with self.assertRaisesRegex(ValueError, "api"):
            store.install(self.plugin("b", api=True), trust=True)
        self.assertEqual([r["name"] for r in store.list_plugins()], ["a"])
        self.validate.assert_not_called()

    def test_damaged_snapshot_quarantines_only_affected_subgraph(self):
        first = store.install(self.plugin("provider", provides=["x@1"]), trust=True)
        store.install(self.plugin("client", requires=["x@1"]), trust=True)
        separate = store.install(self.plugin("other"), trust=True)
        manifest = Path(first["root"]) / "conch-plugin.json"
        manifest.chmod(0o600)
        manifest.write_text("{}")
        manifest.chmod(0o400)
        with self.assertWarnsRegex(RuntimeWarning, "digest mismatch"):
            self.assertEqual(store.active_plugins(), [separate])
        store.disable("client")
        store.disable("provider")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            store.enable("provider", trust=True)

    def test_invalid_index_cannot_redirect_native_loading_or_break_graph_parsing(self):
        src = self.plugin(native="plugin.py")
        (Path(src) / "plugin.py").write_text("pass")
        (Path(src) / "other.py").write_text("raise AssertionError()")
        store.install(src, trust=True)
        path = store.state_path()
        saved = json.loads(path.read_text())
        row = saved["current"]["example"]
        for key, value in (("native", "../plugin.py"), ("native", "/tmp/outside.py"),
                           ("package", "shell.plugin"), ("manifest", []), ("api", True),
                           ("requires", [None]), ("provides", "x@1"), ("dependencies", [{}]),
                           ("unsupported", False), ("permissions", None), ("source", {})):
            with self.subTest(field=key, value=value):
                original = row[key]
                row[key] = value
                path.write_text(json.dumps(saved))
                with self.assertRaises(ValueError):
                    store.active_plugins()
                row[key] = original
        # Even a different in-tree module is not the declared entry point.
        row["native"] = "other.py"
        path.write_text(json.dumps(saved))
        with self.assertWarnsRegex(RuntimeWarning, "Declarations"):
            self.assertEqual(store.active_plugins(), [])

    def test_marketplace_manifestless_components_and_required_hooks(self):
        entry = {"name": "hello", "source": "./plugins/hello", "version": "1", "commands": "./extras"}
        market = self.market(entry)
        root = market / "plugins/hello"
        (root / "extras").mkdir(parents=True)
        (root / "extras/greet.md").write_text("Greet $ARGUMENTS")
        source = f"hello@{market}"
        preview = store.inspect_plugin(source)
        self.assertEqual(preview["resolved_source"], str(root))
        self.assertIn("hello:greet", preview["components"]["commands"])
        self.assertFalse((root / ".claude-plugin").exists())
        first = store.install(source, trust=True)
        self.market({**entry, "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "false"}]}]}})
        incompatible = store.inspect_plugin(source)
        self.assertNotEqual(incompatible["digest"], first["digest"])
        self.assertIn("hook", " ".join(incompatible["unsupported"]).lower())
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            store.install("hello", update=True, trust=True)
        self.assertEqual(store.active_plugins(), [first])

    def test_marketplace_dependencies_do_not_resolve_to_unrelated_sources(self):
        market = self.market({"name": "pack", "source": "./pack", "dependencies": ["base"]},
                             {"name": "base", "source": "./base"})
        (market / "pack").mkdir()
        (market / "base").mkdir()
        store.install(self.plugin("base"), trust=True)
        with self.assertRaisesRegex(ValueError, "base"):
            store.install(f"pack@{market}", trust=True)
        store.uninstall("base")
        store.install(f"base@{market}", trust=True)
        store.install(f"pack@{market}", trust=True)
        with self.assertRaisesRegex(ValueError, "pack"):
            store.disable("base")

    def test_unsafe_sources_never_fetch_or_activate(self):
        run = self._patch("conch.plugin_store.subprocess.run")
        for locator in ("https://host/a.git#main", "http://host/a.git#" + "a" * 40,
                        "https://user@host/repo#" + "f" * 40, "ssh://host/repo"):
            with self.subTest(locator=locator), self.assertRaises(ValueError):
                store.inspect_plugin(locator)
        for target in ("./../outside", {"source": "command", "command": "echo setup"},
                       {"source": "github", "repo": "org/repo", "ref": "main"}):
            market = self.market({"name": "unsafe", "source": target})
            with self.subTest(target=target), self.assertRaises(ValueError):
                store.inspect_plugin(f"unsafe@{market}")
        src = self.plugin(native="../plugin.py")
        with self.assertRaisesRegex(ValueError, "inside"):
            store.install(src, trust=True)
        (Path(src) / "linked").symlink_to(self.base, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            store.install(src, trust=True)
        run.assert_not_called()
        self.validate.assert_not_called()

    def test_wrong_commit_refused_before_checkout(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=b"b" * 40)

        self._patch("conch.plugin_store.subprocess.run", side_effect=run)
        with self.assertRaisesRegex(ValueError, "pin"):
            store.inspect_plugin("https://host/repo#" + "a" * 40)
        self.assertFalse(any("checkout" in command for command in calls))

    def test_shared_digest_is_not_deleted_until_last_user_leaves(self):
        for name in ("one", "two"):
            path = self.base / name
            (path / "commands").mkdir(parents=True)
            (path / "commands/go.md").write_text("Run $ARGUMENTS")
            store.install(str(path), trust=True)
        one, two = store.active_plugins()
        self.assertEqual(one["root"], two["root"])
        store.uninstall(one["name"])
        self.assertEqual(store.active_plugins(), [two])
        store.uninstall(two["name"])
        self.assertFalse(Path(one["root"]).exists())
