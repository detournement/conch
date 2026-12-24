"""Session-scoped foreground routes. Discovery reads metadata, never generates tokens."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import llamaidx, modelcheck, providers
from .capabilities import _NoRedirect
from .config import local_only_enabled
from .fanout import ModelChoice, _BILLING_RANK, _choice, session_choice
from .modelcheck import Candidate

_DISCOVERY_SECONDS = 1.0
_METADATA_TTL = 30.0
_SERVERS = ("custom", "ollama")


@dataclass
class _RegistryChoice(ModelChoice):
    name: str = ""

    @property
    def label(self) -> str:
        return self.name


def label(choice: ModelChoice) -> str:
    """The selectable name, including the registry box rather than its adapter."""
    return choice.label


def _identity(choice: ModelChoice, config: dict) -> tuple:
    endpoint = choice.overrides.get(choice.provider + "_base_url")
    if not endpoint:
        endpoint = modelcheck._route_endpoint(choice.provider, config)
    model = choice.model.removesuffix(":latest") if choice.provider == "ollama" else choice.model
    return choice.provider, model, endpoint


def _allowed_url(url: str, local: bool) -> bool:
    try:
        parts = urlsplit(url)
        return bool(parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
                    and parts.username is None and not parts.query and not parts.fragment
                    and (not local or providers.is_local_inference_url(url)))
    except ValueError:
        return False


class _Metadata:
    """A single refresh budget, with neither redirects nor proxy forwarding."""

    def __init__(self, now: float):
        self.deadline = now + _DISCOVERY_SECONDS
        self.opener = None

    def read(self, url: str, *, headers=None, body=None) -> dict:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            return {}
        try:
            if self.opener is None:
                self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
            request = urllib.request.Request(url, headers=headers or {}, data=body)
            with self.opener.open(request, timeout=min(remaining, 0.5)) as response:
                result = json.loads(response.read(4 << 20))
        except urllib.error.HTTPError as error:
            error.close()
            return {}
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            return {}
        return result if isinstance(result, dict) else {}


def _ollama_models(base: str, wanted: set[str], metadata: _Metadata, active: str) -> list[str]:
    tags = metadata.read(base + "/api/tags").get("models")
    found = []
    for item in tags if isinstance(tags, list) else ():
        if time.monotonic() >= metadata.deadline:
            break
        if not isinstance(item, dict) or item.get("remote_host") or item.get("remote_model"):
            continue
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name or name.endswith((":cloud", "-cloud")):
            continue
        # Only :latest is interchangeable with a bare Ollama id. Do not
        # authorize one installed tag because a different tag supports tools.
        alias = name.removesuffix(":latest")
        if alias == active or (wanted and not (name in wanted or alias in wanted)):
            continue
        body = json.dumps({"model": name, "name": name}).encode()
        info = metadata.read(base + "/api/show", body=body,
                             headers={"Content-Type": "application/json"})
        caps = info.get("capabilities")
        if (isinstance(caps, list) and "tools" in caps
                and not info.get("remote_model") and not info.get("remote_host")):
            found.append(name)
            if alias in wanted and alias != name:
                found.append(alias)
    return found


def _custom_models(config: dict, wanted: set[str], metadata: _Metadata) -> list[str]:
    """A models list alone is not proof. Use successful native calls only."""
    base = providers.get_custom_base_url(config)
    now = time.monotonic()
    verdicts = {}
    with providers._local_model_cache_lock:
        fetched, records = providers._custom_models_cache.get(base, (0, None))
        if records is not None and now - fetched < providers._CUSTOM_CACHE_TTL_OK:
            for record in records:
                key = providers._custom_probe_key(config, record["id"], record["identity"])
                probe = providers._custom_probe_cache.get(key)
                if probe and now - probe[0] < providers._CUSTOM_CACHE_TTL_OK:
                    verdicts[record["id"]] = probe[1][0]
        else:
            records = None

    # Read the startup proof file once, not once per ID a server sends us.
    # Neither an unverified listing nor an older pass overrules a fresh failure.
    checks = modelcheck._read_verified()
    if records is not None:
        names = (record["id"] for record in records)
    elif wanted:
        names = wanted
    elif checks:
        data = metadata.read(base + "/models", headers=providers._custom_headers(config))
        names = modelcheck._model_ids(data)
    else:
        return []
    found = []
    wall_time = time.time()
    for name in names:
        if wanted and name not in wanted:
            continue
        if name in verdicts:
            if verdicts[name]:
                found.append(name)
        elif checks and time.monotonic() < metadata.deadline:
            when = checks.get(modelcheck.route_fingerprint("custom", name, config))
            if when is not None and 0 <= wall_time - when < modelcheck.VERIFIED_CACHE_TTL:
                found.append(name)
    return found


def _registry(config: dict, wanted: set[str], local: bool, metadata: _Metadata) -> dict[str, Candidate]:
    base = llamaidx.get_llamaidx_url(config)
    if not _allowed_url(base, local):
        return {}
    data = metadata.read(base + "/v1/inference?tools=true",
                         headers=llamaidx._llamaidx_headers(config))
    if (not llamaidx._schema_supported(data) or not isinstance(data.get("providers"), list)
            or any(not isinstance(box.get("models", []), list)
                   for box in data["providers"] if isinstance(box, dict))):
        return {}
    # Reuse the registry's schema, native-tools gate and adapter mapping, but
    # not its process-wide URL-only cache or redirect-following transport.
    found = {}
    for box in llamaidx._parse_catalog(config, data):
        if box["status"] != "up" or not _allowed_url(
                box["base_url"], local or local_only_enabled(config, "custom")):
            continue
        for model in box["models"]:
            if box["flavor"] == "ollama" and model["model_id"].endswith((":cloud", "-cloud")):
                continue
            for ref in {model["display_id"], model["model_id"]}:
                name = f"llamaidx/{box['name']}/{ref}"
                if name not in wanted:
                    continue
                overrides = llamaidx.llamaidx_selection_overrides({**box, **model})
                provider = overrides.pop("provider")
                if box["auth_required"] and not overrides.get("api_key_env"):
                    continue
                found[name] = Candidate(provider, model["model_id"], "llamaidx",
                                        overrides=overrides, display=name)
    return found


def _catalog_ok(provider: str, model: str, config: dict) -> bool:
    if model in providers.KNOWN_MODELS.get(provider, ()):
        return (provider in providers.SEAT_PROVIDERS or bool(re.match(
            r"\d{4}-\d{2}-\d{2}\b", providers.MODEL_VERIFIED.get(model, ""))))
    # An explicit addition must have passed a *native* check, not merely a
    # successful models-list request, on this provider, endpoint and key.
    return (provider in modelcheck.CLOUD_PROVIDERS
            and modelcheck._needs_native_probe(provider, model, config)
            and providers.validate_model_for_provider(provider, model, config)[0] is True
            and modelcheck.cached_check(provider, model, config) is not None)


class Inventory:
    """One per foreground session. The primary is first unless cooling down."""

    def __init__(self):
        self._until: dict[tuple, float] = {}
        self._scope = None
        self._expires = 0.0
        self._servers: dict[str, Candidate] = {}

    def cooldown(self, choice: ModelChoice, config: dict) -> None:
        now = time.monotonic()
        self._until = {key: end for key, end in self._until.items() if end > now}
        self._until[_identity(choice, config)] = now + 60

    def _discover(self, config, primary, entries, local, now):
        requested = {entry.partition("/")[0] for entry in entries} if entries else {primary.provider}
        if not requested.intersection((*_SERVERS, "llamaidx")):
            return {}
        active_env = providers.api_key_env_for(primary.provider, config)
        token_env = str(config.get("llamaidx_token_env") or "").strip()
        token = os.environ.get(token_env, "").strip()
        scope = (modelcheck.route_fingerprint(primary.provider, primary.model, config),
                 config.get("routing_mode"), entries, local, config.get("local_only"),
                 providers.get_ollama_base_url(config),
                 providers.get_custom_base_url(config), llamaidx.get_llamaidx_url(config),
                 token_env, hashlib.sha256(token.encode()).digest())
        if scope == self._scope and now < self._expires:
            return self._servers
        metadata = _Metadata(now)
        found = {}
        if "llamaidx" in requested and (not token_env or (
                token and token != os.environ.get(active_env, "").strip())):
            found.update(_registry(config, set(entries), local, metadata))
        for provider in _SERVERS:
            if provider not in requested:
                continue
            wanted = {entry.split("/", 1)[1] for entry in entries if entry.startswith(provider + "/")}
            base = modelcheck._route_endpoint(provider, config)
            if not _allowed_url(base, local or local_only_enabled(config, provider)):
                continue
            overrides = {provider + "_base_url": base, "api_key_env": ""}
            if provider == primary.provider:
                overrides = primary.overrides
            if provider == "ollama":
                active = primary.model.removesuffix(":latest") if provider == primary.provider else ""
                names = _ollama_models(base, wanted, metadata, active)
            else:
                key = overrides["api_key_env"]
                if key and not os.environ.get(key, "").strip():
                    continue
                names = _custom_models(overrides, wanted, metadata)
            for name in names:
                found[f"{provider}/{name}"] = Candidate(provider, name, provider, overrides=overrides)
        self._scope, self._servers = scope, found
        self._expires = now + _METADATA_TTL
        return found

    def choices(self, config: dict) -> list[ModelChoice]:
        primary = session_choice(config)
        provider = primary.provider
        if provider not in providers.RAW_FNS or not primary.model:
            return []
        mode = str(config.get("routing_mode") or "off").strip().lower()
        local = mode == "private" or local_only_enabled(config, provider)
        identity = _identity(primary, config)
        if provider in _SERVERS:
            if not _allowed_url(identity[2], local):
                return []
            if local and provider == "ollama" and primary.model.endswith((":cloud", "-cloud")):
                return []
        elif local:
            return []
        elif provider in modelcheck.CLOUD_PROVIDERS:
            primary.overrides["api_key_env"] = providers.api_key_env_for(provider, config)
        now = time.monotonic()
        found = {} if now < self._until.get(identity, 0) else {identity: primary}
        if mode not in ("private", "economy", "balanced", "performance", "custom"):
            return list(found.values())
        raw = str(config.get("routing_models") or "").strip()
        active_env = providers.api_key_env_for(provider, config)
        if not raw and provider not in _SERVERS:
            # A large gateway catalog is local data. No per-model config
            # copies, key lookups, discovery or reads of the verification file.
            if not active_env or os.environ.get(active_env, "").strip():
                for model in providers.KNOWN_MODELS[provider]:
                    route = (provider, model, identity[2])
                    if (model != primary.model and now >= self._until.get(route, 0)
                            and _catalog_ok(provider, model, config)):
                        found[route] = _choice(provider, model, config, primary.overrides)
            return list(found.values())
        entries = []
        for item in raw.split(","):
            name, _, model = item.strip().partition("/")
            name = name.strip().lower()
            if name and model.strip() and (provider not in providers.SEAT_PROVIDERS or name == provider):
                entries.append(f"{name}/{model.strip()}")
        if raw and not entries:
            return list(found.values())
        servers = self._discover(config, primary, tuple(entries), local or primary.billing == "local", now)
        if not raw:
            entries = servers.keys()
        for entry in entries:
            target = entry.partition("/")[0]
            if target in (*_SERVERS, "llamaidx"):
                candidate = servers.get(entry)
            elif target == provider or (primary.billing in ("api", "unknown")
                                        and target in modelcheck.CLOUD_PROVIDERS):
                candidate, _ = modelcheck.candidate_from_fallback(entry, config)
                if candidate and target == provider:
                    candidate.overrides = primary.overrides
                elif candidate and target == "cerebras":
                    candidate.overrides["base_url"] = ""
            else:
                continue
            if candidate is None:
                continue
            routed = dict(config)
            candidate.apply(routed)
            name, model = candidate.provider, candidate.model
            key = providers.api_key_env_for(name, routed)
            if key:
                value = os.environ.get(key, "").strip()
                if not value or ((name != provider or candidate.display)
                                 and value == os.environ.get(active_env, "").strip()):
                    continue
                # A registry record cannot grant itself access to an arbitrary
                # environment variable. Require an existing exact route proof.
                if candidate.display and not modelcheck.cached_check(name, model, routed):
                    continue
            if name not in _SERVERS and not _catalog_ok(name, model, routed):
                continue
            choice = _choice(name, model, routed, candidate.overrides)
            if _BILLING_RANK[choice.billing] > _BILLING_RANK[primary.billing]:
                continue
            route = _identity(choice, routed)
            if route in found or now < self._until.get(route, 0):
                continue
            if candidate.display:
                choice = _RegistryChoice(**vars(choice), name=candidate.display)
            found[route] = choice
        return list(found.values())
