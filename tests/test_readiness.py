"""Read-only preflight never loads vendor credentials or executes discovery."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from conch import config, readiness


class TestReadiness(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "xdg" / "conch"
        self.root.mkdir(parents=True)
        environment = patch.dict(os.environ, {
            "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.root.parent),
            "PATH": str(self.home / "bin"),
        }, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        loaded = patch.dict(config._ENV_LOAD_STATE, {
            "from_file": {}, "overrode": [], "shadowed": [],
        }, clear=True)
        loaded.start()
        self.addCleanup(loaded.stop)

    def put(self, name, text):
        (self.root / name).write_text(text)

    def test_no_home_initialization_no_status_no_registry_or_mcp_execution(self):
        self.put("config", "provider=codex\nfallback_models=llamaidx/box/one\n")
        self.put("mcp.json", json.dumps({"mcpServers": {"private": {
            "command": "not-a-command", "headers": {"X": "Bearer ${CUSTOM_REF}"},
            "args": ["--token", "inline-canary"],
        }}}))
        os.environ["CUSTOM_REF"] = "process-canary"
        before = dict(os.environ)
        paths = set(self.home.rglob("*"))
        with patch("subprocess.Popen", side_effect=AssertionError("executed CLI")), \
                patch("socket.getaddrinfo", side_effect=AssertionError("network")), \
                patch("conch.seats.status", side_effect=AssertionError("native credentials")):
            text = readiness.report()
            digest = readiness.fingerprint()
        self.assertEqual(dict(os.environ), before)
        self.assertEqual(paths, set(self.home.rglob("*")))
        for hidden in ("inline-canary", "process-canary", "not-a-command"):
            self.assertNotIn(hidden, digest + text)
        self.assertIn("conch auth status codex", text)
        self.assertIn("registry not queried", text)
        self.assertIn("MCP reference: CUSTOM_REF present", text)
        os.environ["CUSTOM_REF"] = "changed"
        self.assertNotEqual(readiness.fingerprint(), digest)

    def test_daemon_metadata_is_redacted_and_never_part_of_identity(self):
        with patch("conch.keys.verify.daemon_view") as view:
            readiness.report()
            view.assert_not_called()
            self.put("config", "edge_daemon=true\n")
            digest = readiness.fingerprint()
            view.assert_not_called()
            view.return_value = {"state": "ok", "version": "1.2.3", "detail": "canary"}
            text = readiness.report()
            self.assertIn("edge daemon: version 1.2.3", text)
            self.assertNotIn("canary", text)
            self.assertEqual(view.call_args.args[1], [])
            self.assertEqual(view.call_args.kwargs["timeout"], 0.3)
            view.return_value = {"state": "not running", "version": "1.2.3\\ncanary", "detail": "canary"}
            text = readiness.report()
            self.assertIn("edge daemon: not running", text)
            self.assertNotIn("canary", text)
            self.assertEqual(digest, readiness.fingerprint())

    def test_snapshot_independent_of_project_and_dependencies(self):
        self.put("config", "provider=openrouter\nedge_daemon=true\n")
        self.put("env", "OPENROUTER_API_KEY=synthetic\n")
        self.put("env.manifest.json", '{"keys":{"OPENROUTER_API_KEY":{}}}')
        self.put("mcp.json", '{"mcpServers":{"one":{"env":{"key":"${TOKEN}"}}}}')
        os.environ.update(TOKEN="private-value", OPENROUTER_API_KEY="ignored-export")
        project = self.home / "checkout"
        project.mkdir()
        (project / ".conchrc").write_text("provider=anthropic\nDO-NOT-PRINT=canary\n")
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from conch import readiness; "
                  "print(readiness.fingerprint()); print(readiness.report())")
        result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", script,
                                 str(Path(__file__).resolve().parents[1])],
                                cwd=project, text=True, capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.stdout.splitlines()[0], readiness.fingerprint())
        self.assertIn("primary: openrouter/", result.stdout)
        self.assertNotIn("private-value", result.stdout)
        self.assertNotIn("synthetic", result.stdout)
        self.assertNotIn("ignored-export", result.stdout)

    def test_managed_and_hand_added_precedence_including_empty_exports(self):
        self.put("config", "provider=openai\napi_key_env=MY_PIN\n")
        self.put("env", "export MY_PIN='saved-value'\n")
        self.put("env.manifest.json", '{"keys":{"MY_PIN":{}}}')
        os.environ["MY_PIN"] = "stale-value"
        digest = readiness.fingerprint()
        self.assertIn("MY_PIN present (managed env file; stale export ignored)", readiness.report())
        os.environ["MY_PIN"] = "another-stale-value"
        self.assertEqual(digest, readiness.fingerprint())
        self.assertEqual(os.environ["MY_PIN"], "another-stale-value")
        self.assertEqual(config.env_load_state()["from_file"], {})
        self.put("env.manifest.json", '{"keys":{}}')
        unmanaged = readiness.fingerprint()
        self.assertNotEqual(unmanaged, digest)
        self.assertIn("shell export; saved value shadowed", readiness.report())
        os.environ["MY_PIN"] = ""
        self.assertNotEqual(unmanaged, readiness.fingerprint())
        self.assertIn("MY_PIN missing", readiness.report())
        del os.environ["MY_PIN"]
        self.assertIn("MY_PIN present (hand-written env file)", readiness.report())
        unloaded = readiness.fingerprint()
        config.load_config()
        self.assertEqual(unloaded, readiness.fingerprint())
        self.put("env", "MY_PIN=rotated\n")
        rotated = readiness.fingerprint()
        self.assertNotEqual(unloaded, rotated)
        config.load_config()
        self.assertEqual(rotated, readiness.fingerprint())

    def test_digest_tracks_user_files_and_effective_pins_without_ambient_noise(self):
        self.put("config", "provider=custom\ncustom_model=pinned\napi_key_env=MY_SERVER\n")
        before = readiness.fingerprint()
        os.environ.update(PWD="/some/other/dir", PIP_VERSION="unrelated")
        self.assertEqual(before, readiness.fingerprint())
        for name in ("MY_SERVER", "CONCH_CUSTOM_BASE_URL", "CONCH_MODEL", "CONCH_PROVIDER",
                     "CONCH_ROUTING_MODELS", "CONCH_API_KEY_ENV", "CONCH_LOCAL_ONLY",
                     "AWS_REGION", "TYPESAFE_API_KEY", "OLLAMA_HOST", "ANTHROPIC_API_KEY"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "changed"}):
                self.assertNotEqual(before, readiness.fingerprint())
        for path in (self.home / ".conchrc", self.root / "env", self.root / "env.manifest.json",
                     self.root / "mcp.json", self.root / "config"):
            with self.subTest(file=path.name):
                path.write_text("# changed")
                self.assertNotEqual(before, readiness.fingerprint())
                path.unlink()

    def test_optional_and_secondary_keys_are_never_borrowed_from_primary(self):
        self.put("config", "provider=custom\ncustom_base_url=https://user:canary@example.com/v1\n"
                 "custom_model=one\napi_key_env=MY_PIN\nlocal_only=false\n"
                 "weak_provider=anthropic\nweak_model=two\nfallback_models=openai/three,custom/other\n"
                 "subagent_model=bedrock/four\nfanout_model=codex/five\n"
                 "routing_mode=custom\nrouting_engine=jev\nrouting_roles=coding=cerebras/six\n"
                 "routing_models=openrouter/vendor/seven\n")
        os.environ["MY_PIN"] = "secret-canary"
        text = readiness.report()
        for part in ("primary: custom/one - MY_PIN present", "weak (side tasks): anthropic/two - ANTHROPIC_API_KEY missing",
                     "fallback: openai/three - OPENAI_API_KEY missing", "fallback: custom/other - MY_PIN present",
                     "worker (subagent_model): bedrock/four - AWS_BEARER_TOKEN_BEDROCK missing",
                     "worker (fanout_model): codex/five", "routing (routing_roles): cerebras/six - CEREBRAS_API_KEY missing",
                     "openrouter/vendor/seven - OPENROUTER_API_KEY missing", "optional routing (jev): TYPESAFE_API_KEY missing",
                     "manual chat unaffected", "Authenticated: unverified", "Model entitled: unverified",
                     "Native tools verified: no"):
            self.assertIn(part, text)
        self.assertNotIn("canary", text)
        self.assertNotIn("\033", text)

    def test_retained_plugin_settings_do_not_request_keys(self):
        self.put("config", "provider=ollama\ncapitol_bearer_env=TEAM_BEARER\n"
                 "status_page_token_env=LISTING_TOKEN\nslack_token_env=MY_SLACK_TOKEN\n")
        os.environ["CONCH_STATUS_WRITE_TOKEN"] = "synthetic-status-token"
        text = readiness.report()
        self.assertIn("MY_SLACK_TOKEN missing", text)
        for name in ("TEAM_BEARER", "LISTING_TOKEN", "CONCH_STATUS_WRITE_TOKEN"):
            self.assertNotIn(name, text)

    def test_local_only_and_keyless_custom(self):
        self.put("config", "provider=custom\ncustom_model=local\nbase_url=http://localhost/v1\n"
                 "fallback_models=anthropic/remote\nmodel_check=off\n")
        text = readiness.report()
        self.assertIn("custom/local - keyless", text)
        self.assertIn("anthropic/remote - blocked by local_only", text)
        self.assertIn("enable model_check", text)
        os.environ["CONCH_CUSTOM_BASE_URL"] = "https://external.example/v1"
        self.assertIn("non-local endpoint blocked", readiness.report())

    def test_unsafe_and_malformed_inputs_do_not_leak(self):
        self.put("mcp.json", "not-json: secret-canary")
        self.put("env.manifest.json", "[\"secret-canary\"]")
        self.put("config", "provider=openai\nchat_model=sk-secret-canary\napi_key_env=x;secret-canary\n")
        text = readiness.report()
        self.assertNotIn("secret-canary", text)
        self.assertIn("Invalid mcp.json", text)
        self.assertIn("Invalid env.manifest.json", text)
        (self.root / "env").symlink_to(self.home / ".codex" / "auth.json")
        self.assertIn("cannot safely read", readiness.report())
        with self.assertRaises(OSError):
            readiness.fingerprint()
