"""Foreground inventories never discover by spending tokens or exercising credentials."""

import io
import json
import os
import tempfile
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from conch import modelcheck, providers
from conch.route_inventory import Inventory, label


class InventoryTests(unittest.TestCase):
    def setUp(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        self.now = 100.0
        self.requests = []
        self.metadata = {}
        self.inventory = Inventory()
        self.config = {"provider": "openai", "chat_model": "gpt-6-sol", "routing_mode": "balanced",
                       "api_key_env": "MY_KEY"}
        for guard in (
            patch.dict(os.environ, {"MY_KEY": "primary", "XDG_STATE_HOME": state.name}, clear=True),
            patch("conch.route_inventory.time"),
            patch("urllib.request.build_opener"),
            patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")),
            patch("subprocess.Popen", side_effect=AssertionError("seat probe")),
            patch.object(providers, "probe_custom_model", side_effect=AssertionError("inference")),
            patch.object(providers, "_custom_models_cache", {}),
            patch.object(providers, "_custom_probe_cache", {}),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        from conch import route_inventory
        route_inventory.time.monotonic.side_effect = lambda: self.now
        route_inventory.time.time.side_effect = time.time
        route_inventory.urllib.request.build_opener.return_value.open.side_effect = self.open

    def open(self, request, timeout):
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 1)
        self.requests.append(request)
        url = request.full_url
        if request.data:
            self.assertTrue(url.endswith("/api/show"))
            url += "/" + json.loads(request.data)["model"]
        if url not in self.metadata:
            raise TimeoutError(url)
        return io.BytesIO(json.dumps(self.metadata[url]).encode())

    def choices(self, **updates):
        return self.inventory.choices(dict(self.config, **updates))

    def labels(self, **updates):
        return [label(choice) for choice in self.choices(**updates)]

    def remember(self, provider, model, **updates):
        modelcheck.remember_check(modelcheck.ProbeResult(provider, model, modelcheck.OK),
                                  dict(self.config, **updates))

    def test_unlisted_primary_and_only_its_audited_catalog_by_default(self):
        os.environ.update(ANTHROPIC_API_KEY="other", OPENAI_API_KEY="not-selected")
        self.config.update(chat_model="personal", extra_models="openai/personal,openai/added")
        with patch.dict(providers.MODEL_VERIFIED, {"gpt-5.5": "unverified 2026-11-01"}):
            choices = self.choices()
        self.assertEqual(choices[0].label, "openai/personal")
        self.assertIn("openai/gpt-6-luna", [c.label for c in choices])
        self.assertNotIn("openai/added", [c.label for c in choices])
        self.assertNotIn("openai/gpt-5.5", [c.label for c in choices])
        self.assertTrue(all(c.provider == "openai" and c.apply(self.config)["api_key_env"] == "MY_KEY"
                            for c in choices))
        del os.environ["MY_KEY"]
        self.assertEqual(self.labels(), ["openai/personal"])
        self.assertEqual(self.requests, [])

    def test_allowlist_only_scopes_alternatives_and_rechecks_each_key(self):
        os.environ.update(ANTHROPIC_API_KEY="other", OPENROUTER_API_KEY="gateway")
        self.config["routing_models"] = (
            "openai/gpt-6-sol,garbage, unknown/gpt-6-sol,anthropic/claude-haiku-4-5,"
            "openrouter/moonshotai/kimi-k3,openai/gpt-6-luna, openai/gpt-6-luna,openai/nope")
        choices = self.choices()
        self.assertEqual([c.label for c in choices], ["openai/gpt-6-sol", "anthropic/claude-haiku-4-5",
                                                     "openrouter/moonshotai/kimi-k3", "openai/gpt-6-luna"])
        self.assertEqual(choices[1].apply(self.config)["api_key_env"], "ANTHROPIC_API_KEY")
        self.assertEqual(self.config["api_key_env"], "MY_KEY")
        del os.environ["ANTHROPIC_API_KEY"]
        os.environ["OPENROUTER_API_KEY"] = "primary"
        self.assertEqual(self.labels(), ["openai/gpt-6-sol", "openai/gpt-6-luna"])
        self.assertEqual(self.labels(routing_models=" ,bad, "), ["openai/gpt-6-sol"])
        self.assertEqual(self.labels(routing_mode="off"), ["openai/gpt-6-sol"])
        self.assertEqual(self.requests, [])

    def test_extra_requires_configured_model_and_exact_native_proof(self):
        self.config.update(routing_models="openai/added", extra_models="openai/added", openai_api="chat")
        self.remember("openai", "added")  # mere existence, not native tool support
        self.assertNotIn("openai/added", self.labels())
        self.config["model_discovery"] = "cloud"
        self.remember("openai", "added")
        self.assertIn("openai/added", self.labels())
        self.assertNotIn("openai/added", self.labels(extra_models=""))
        os.environ["MY_KEY"] = "rotated"
        self.assertNotIn("openai/added", self.labels())
        self.assertEqual(self.requests, [])

    def test_seat_never_changes_provider_or_spawns_client(self):
        os.environ["OPENAI_API_KEY"] = "paid"
        self.config.update(provider="claude-code", chat_model="sonnet")
        self.assertIn("claude-code/opus", self.labels())
        self.assertEqual(self.labels(routing_models="codex/default,openai/gpt-6-sol,claude-code/fake,"
                                     "ollama/local,claude-code/haiku"),
                         ["claude-code/sonnet", "claude-code/haiku"])
        self.assertEqual(self.requests, [])

    def test_privacy_requires_a_local_primary_before_any_discovery(self):
        self.config.update(routing_models="ollama/local,llamaidx/box/one", llamaidx_url="http://box")
        for policy in ({"local_only": "true"}, {"local_only": "false", "routing_mode": "private"}):
            self.assertEqual(self.labels(**policy), [])
            for provider in ("ollama", "custom"):
                self.assertEqual(self.labels(provider=provider, base_url="https://api.example.org", **policy), [])
        self.assertEqual(self.labels(provider="ollama", chat_model="large:cloud", routing_mode="private"), [])
        self.assertEqual(self.requests, [])

    def test_ollama_metadata_rechecks_tools_on_expiry_and_endpoint_switch(self):
        base = "http://local:11434"
        self.config.update(provider="ollama", chat_model="main", ollama_base_url=base)
        self.metadata[base + "/api/tags"] = {"models": [
            {"name": "main:latest"}, {"name": "small:latest"}, {"name": "embed"},
            {"name": "hosted", "remote_host": "elsewhere"}]}
        self.metadata[base + "/api/show/small:latest"] = {"capabilities": ["tools"]}
        self.metadata[base + "/api/show/embed"] = {"capabilities": ["embedding"]}
        self.assertEqual(self.labels(), ["ollama/main", "ollama/small:latest"])
        self.metadata[base + "/api/show/small:latest"] = {"capabilities": []}
        self.assertEqual(self.labels(), ["ollama/main", "ollama/small:latest"])
        self.assertEqual(len(self.requests), 3)
        self.now += 31
        self.assertEqual(self.labels(), ["ollama/main"])
        self.assertEqual(self.labels(ollama_base_url="http://box"), ["ollama/main"])
        self.assertEqual(self.requests[-1].full_url, "http://box/api/tags")
        self.assertTrue(all(not r.has_header("Authorization") for r in self.requests))

    def test_explicit_ollama_does_not_inherit_another_providers_base_or_key(self):
        os.environ["OLLAMA_HOST"] = "127.0.0.1:11434"
        self.config.update(base_url="https://unrelated.example.com", routing_models="ollama/small")
        base = "http://127.0.0.1:11434"
        self.metadata[base + "/api/tags"] = {"models": [{"name": "small:latest"}, {"name": "other"}]}
        self.metadata[base + "/api/show/small:latest"] = {"capabilities": ["tools"]}
        primary, other = self.choices()
        self.assertEqual(primary.label, "openai/gpt-6-sol")
        self.assertEqual(other.label, "ollama/small")
        routed = other.apply(self.config)
        self.assertEqual(providers.get_ollama_base_url(routed), base)
        self.assertEqual(routed["api_key_env"], "")
        self.assertEqual(len(self.requests), 2)

    def test_custom_only_cached_native_proof_and_no_cloud_even_with_key(self):
        os.environ["OPENAI_API_KEY"] = "paid"
        base = "http://box/v1"
        self.config.update(provider="custom", custom_base_url=base, chat_model="main", local_only="false")
        self.metadata[base + "/models"] = {"data": [{"id": "verified"}, {"id": "just-listed"}]}
        self.remember("custom", "verified")
        self.assertEqual(self.labels(), ["custom/main", "custom/verified"])
        self.assertEqual(self.labels(routing_models="openai/gpt-6-sol,custom/verified,custom/just-listed"),
                         ["custom/main", "custom/verified"])
        os.environ["MY_KEY"] = "different"
        self.assertEqual(self.labels(), ["custom/main"])
        self.assertEqual(self.labels(custom_base_url="http://another/v1"), ["custom/main"])
        self.assertTrue(all(req.get_method() == "GET" for req in self.requests))

    def test_custom_uses_only_live_native_probe_matching_server_model_identity(self):
        base = "http://box/v1"
        self.config.update(provider="custom", custom_base_url=base, chat_model="main")
        now = self.now
        self.remember("custom", "failed")
        providers._custom_models_cache[base] = (now, [{"id": "other", "identity": "new"},
                                                       {"id": "failed", "identity": "fail"},
                                                       {"id": "verified", "identity": "same"}])
        providers._custom_probe_cache[base, "failed", "fail"] = (now, (False, "no native tools"))
        providers._custom_probe_cache[base, "other", "old"] = (now, (True, ""))
        providers._custom_probe_cache[base, "verified", "same"] = (now, (True, ""))
        self.assertEqual(self.labels(), ["custom/main", "custom/verified"])
        self.assertEqual(self.requests, [])

    def test_named_registry_labels_and_cooldowns_are_endpoint_specific(self):
        url = "http://registry"
        self.config.update(provider="ollama", chat_model="main", routing_mode="private", local_only="false",
                           llamaidx_url=url, routing_models="llamaidx/one/light,llamaidx/two/light,"
                           "llamaidx/cloud/light,llamaidx/down/light,llamaidx/raw/light,openai/gpt-6-sol")
        self.metadata[url + "/v1/inference?tools=true"] = {"registry_version": "0.2", "providers": [
            {"name": name, "flavor": "llamacpp", "base_url": "http://" + host, "status": status,
             "models": [{"id": "real/id", "display_id": "light", "tools": name != "raw"}]}
            for name, host, status in [("one", "a", "up"), ("two", "b", "up"),
                                       ("cloud", "api.example.com", "up"), ("down", "c", "down"),
                                       ("raw", "d", "up")]]}
        primary, one, two = self.choices()
        self.assertEqual(label(replace(one, reason="selected")), "llamaidx/one/light")
        self.assertEqual(two.label, "llamaidx/two/light")
        self.assertEqual(one.apply(self.config)["custom_base_url"], "http://a/v1")
        self.assertEqual(two.apply(self.config)["custom_model"], "real/id")
        self.assertEqual(two.apply(self.config)["api_key_env"], "")
        self.inventory.cooldown(one, self.config)
        self.assertEqual(self.labels(), [primary.label, two.label])
        self.inventory.cooldown(primary, self.config)
        self.inventory.cooldown(two, self.config)
        self.now += 59
        self.assertEqual(self.labels(), [])
        self.now += 1
        self.assertEqual(self.labels(), [primary.label, one.label, two.label])
        self.assertEqual(self.labels(llamaidx_url="https://registry.example.org"), [primary.label])
        self.assertTrue(all(r.full_url.startswith(url + "/") for r in self.requests))

    def test_registry_cannot_choose_a_secret_to_forward(self):
        self.config.update(llamaidx_url="http://fleet", routing_models="llamaidx/box/small")
        os.environ["BOX_KEY"] = "separate"
        self.metadata["http://fleet/v1/inference?tools=true"] = {"registry_version": "0", "providers": [
            {"name": "box", "flavor": "openai", "base_url": "http://box", "status": "up",
             "auth_required": True, "api_key_env": "BOX_KEY", "models": [{"id": "small", "tools": True}]}]}
        self.assertEqual(self.labels(), ["openai/gpt-6-sol"])
        self.remember("custom", "small", custom_base_url="http://box/v1", api_key_env="BOX_KEY")
        self.assertEqual(self.choices()[1].apply(self.config)["api_key_env"], "BOX_KEY")
        del os.environ["BOX_KEY"]
        self.assertEqual(self.labels(), ["openai/gpt-6-sol"])
        self.assertEqual(self.labels(llamaidx_token_env="MY_KEY"), ["openai/gpt-6-sol"])
        self.assertEqual(len(self.requests), 1)
