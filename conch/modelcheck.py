"""Startup model validation: verify the selected model before the first call.

Every surface that is about to talk to a model — the interactive shell,
the one-shot ``conch "…"``, ``conch-ask``, the first-run wizard, and the
edge daemon's mission sessions — first runs one cheap, bounded probe of
the configured provider/model. The probe itself never prompts and never
needs a TTY. What happens when it fails depends on the surface:

* **interactive TTY** — a one-line diagnosis (by failure class), then a
  ranked list of alternatives probed in parallel within a few seconds:
  other verified models of the same provider (only when the failure is
  model-level), other providers whose key variable is present, and the
  local endpoints conch can see (the configured endpoint, Ollama, the
  llama-idx registry). The user picks one; the pick is verified; only
  then is it used — for this session, or, with a second explicit
  approval, saved as the new default. Declining exits cleanly, non-zero.
* **non-interactive** (``--non-interactive``, a pipe, cron, conch-ask,
  the daemon) — never prompts. ``fallback_models`` is the user's
  pre-consent: its entries are tried in order and the one in use is
  announced. With no list, or no working entry, the run fails closed
  with a message naming the problem and the alternatives that answered.

Nothing here switches a model without one of those two forms of
approval, and nothing here prints or logs a credential — keys are only
ever referred to by the name of their environment variable.

The interactive shell and one-shots remember a successful check for
:data:`VERIFIED_CACHE_TTL` (``model_check_cache.json`` in the state dir,
keyed on a hash of provider, model, endpoint and a short fingerprint of
the key — never the key), so a launch normally sends no probe at all.
When the shell has no fresh result it checks in the background
(:class:`RouteCheck` with ``startup=True``) and shows its prompt at once;
the first message waits only while the check is still running, and a
failure then offers the usual alternatives with the message unsent.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import shutil
import socket
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .config import display_path, get_config_path, local_only_enabled, set_config_values
from .connectivity import is_outage
from .plugins import is_plugin_id
from .render import Spinner

# Exit status for a run that fails closed on the model check (sysexits
# EX_UNAVAILABLE: "a service is unavailable"). Distinct from the config
# errors (2) and the daemon's lock/journal codes (75/65/78).
MODEL_CHECK_EXIT_CODE = 69

DEFAULT_TIMEOUT = 4.0
MIN_TIMEOUT, MAX_TIMEOUT = 0.5, 60.0
# Parallel alternative discovery is bounded by this many seconds in total.
MAX_DISCOVERY_BUDGET = 30.0
# Candidate caps keep the probe fan-out (and the menu) small.
SAME_PROVIDER_CANDIDATES = 3
LOCAL_ENDPOINT_CANDIDATES = 2
LLAMAIDX_CANDIDATES = 4

CLOUD_PROVIDERS = ("cerebras", "anthropic", "openai", "bedrock", "openrouter")

# Failure classes.
OK = "ok"
NO_KEY = "no_key"
UNREACHABLE = "unreachable"
AUTH_FAILED = "auth_failed"
MODEL_NOT_FOUND = "model_not_found"
TIMEOUT = "timeout"
CONFORMANCE_FAILED = "conformance_failed"
RATE_LIMITED = "rate_limited"
QUOTA = "quota"
SERVER_ERROR = "server_error"
MISCONFIGURED = "misconfigured"
ERROR = "error"

# Classes where the provider (endpoint, key, account) is at fault, so its
# other models would fail the same way and are not offered.
PROVIDER_LEVEL = frozenset(
    {NO_KEY, UNREACHABLE, AUTH_FAILED, TIMEOUT, QUOTA, SERVER_ERROR, MISCONFIGURED}
)

STATUS_LABELS = {
    OK: "verified",
    NO_KEY: "no API key",
    UNREACHABLE: "unreachable",
    AUTH_FAILED: "authentication failed",
    MODEL_NOT_FOUND: "model not found",
    TIMEOUT: "timed out",
    CONFORMANCE_FAILED: "failed tool-call conformance",
    RATE_LIMITED: "rate limited",
    QUOTA: "quota/billing exhausted",
    SERVER_ERROR: "server error",
    MISCONFIGURED: "misconfigured",
    ERROR: "error",
}


@dataclass
class ProbeResult:
    provider: str
    model: str
    status: str
    detail: str = ""
    elapsed: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == OK

    @property
    def label(self) -> str:
        return f"{self.provider}/{self.model}"

    def describe(self) -> str:
        """``<class label>: <detail>`` — the one-line diagnosis."""
        head = STATUS_LABELS.get(self.status, self.status)
        return f"{head} — {self.detail}" if self.detail else head


@dataclass
class Candidate:
    """One alternative the user may switch to."""

    provider: str
    model: str
    source: str  # same-provider | provider | ollama | custom | llamaidx | fallback
    overrides: Dict[str, str] = field(default_factory=dict)
    note: str = ""
    display: str = ""
    result: Optional[ProbeResult] = None

    @property
    def label(self) -> str:
        return self.display or f"{self.provider}/{self.model}"

    def config_updates(self) -> Dict[str, str]:
        """Config keys that route a session through this candidate.

        Also exactly what gets persisted on "save as default": provider,
        model, the key *variable name* (never a key), and the endpoint
        keys the candidate carries (llama-idx entries bring their own
        base URL). Nothing else in the config is touched.
        """
        from .providers import DEFAULT_API_KEY_ENVS

        updates: Dict[str, str] = {
            "provider": self.provider,
            "model": self.model,
            "chat_model": self.model,
        }
        updates.update(self.overrides)
        if self.provider == "custom":
            updates["custom_model"] = self.model
        if "api_key_env" not in updates:
            # Always explicit: the previous provider's key variable must
            # never ride along to a different endpoint. A custom endpoint
            # that needs a key names it in its overrides (the registry
            # does; a same-endpoint candidate inherits the configured one).
            updates["api_key_env"] = (
                DEFAULT_API_KEY_ENVS.get(self.provider, "")
                if self.provider in CLOUD_PROVIDERS else ""
            )
        return updates

    def apply(self, config: dict) -> None:
        config.update(self.config_updates())


@dataclass
class ModelCheckOutcome:
    provider: str
    model: str
    result: Optional[ProbeResult]  # None when the check is disabled
    checked: bool = True
    switched: bool = False
    saved: bool = False
    via_fallback: bool = False
    # A fresh successful check was remembered (no probe was sent).
    cached: bool = False
    # Still being checked in the background (interactive shell startup).
    pending: bool = False

    @property
    def label(self) -> str:
        return f"{self.provider}/{self.model}"


# ---------------------------------------------------------------------------
# Remembered successful checks
# ---------------------------------------------------------------------------

# How long a successful check is trusted before the next launch probes again.
VERIFIED_CACHE_TTL = 24 * 3600.0
_VERIFIED_CACHE_VERSION = 1


def verified_cache_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return state / "conch" / "model_check_cache.json"


def _route_endpoint(provider: str, config: dict) -> str:
    from .providers import get_custom_base_url, get_ollama_base_url

    if provider in CLOUD_PROVIDERS:
        return cloud_base_url(provider, config)
    if provider == "custom":
        return get_custom_base_url(config)
    if provider == "ollama":
        return get_ollama_base_url(config)
    return ""


def route_fingerprint(provider: str, model: str, config: dict) -> str:
    """Hash of what a successful check vouches for: provider, model,
    endpoint, the key's variable name and a short hash of its value (so a
    rotated key is re-checked). The key itself is never stored."""
    from .providers import api_key_env_for

    provider = (provider or "").lower()
    key_env = api_key_env_for(provider, config) if provider else ""
    key = os.environ.get(key_env, "").strip() if key_env else ""
    key_print = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12] if key else ""
    blob = json.dumps([
        _VERIFIED_CACHE_VERSION, provider, (model or "").strip(),
        _route_endpoint(provider, config), key_env, key_print,
        config.get("openai_api", "auto") if provider == "openai" else "",
        _needs_native_probe(provider, model, config),
    ]).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:32]


def _read_verified() -> Dict[str, float]:
    try:
        data = json.loads(verified_cache_path().read_text())
    except (OSError, ValueError):
        return {}
    routes = data.get("routes") if isinstance(data, dict) else None
    if not isinstance(routes, dict) or data.get("version") != _VERIFIED_CACHE_VERSION:
        return {}
    return {
        key: float(value) for key, value in routes.items()
        if isinstance(value, (int, float))
    }


def cached_check(provider: str, model: str, config: dict,
                 ttl: float = VERIFIED_CACHE_TTL) -> Optional[ProbeResult]:
    """An OK result when this exact route passed a check within *ttl*
    seconds, else None. Never touches the network."""
    try:
        when = _read_verified().get(route_fingerprint(provider, model, config))
    except Exception:
        return None
    if when is None or not 0 <= time.time() - when < ttl:
        return None
    return ProbeResult(
        (provider or "").lower(), model, OK, "verified earlier (cached)"
    )


def remember_check(result: ProbeResult, config: dict) -> None:
    """Record a successful check of *result*'s route. Never raises."""
    if not result.ok:
        return
    try:
        routes = _read_verified()
        now = time.time()
        routes = {
            key: when for key, when in routes.items()
            if 0 <= now - when < VERIFIED_CACHE_TTL
        }
        routes[route_fingerprint(result.provider, result.model, config)] = now
        path = verified_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"version": _VERIFIED_CACHE_VERSION, "routes": routes}))
        os.replace(tmp, path)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Config knobs
# ---------------------------------------------------------------------------


def model_check_enabled(config: dict) -> bool:
    """``model_check`` (default on). ``off``/``false``/``0`` disables the
    startup probe entirely — nothing is probed and nothing is switched."""
    raw = str((config or {}).get("model_check", "on")).strip().lower()
    if raw in ("off", "false", "0", "no", "disabled"):
        return False
    return True


def model_check_timeout(config: dict, *, provider: Optional[str] = None) -> float:
    """Per-request probe deadline; explicit settings win over provider defaults."""
    config = config or {}
    provider = (provider or config.get("provider") or "").lower()
    default = 60.0 if provider in ("claude-code", "codex") else DEFAULT_TIMEOUT
    raw = config.get("model_check_timeout", default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = default
    return min(MAX_TIMEOUT, max(MIN_TIMEOUT, value))


def discovery_budget(timeout: float) -> float:
    """Wall-clock bound for probing every alternative in parallel."""
    return min(MAX_DISCOVERY_BUDGET, max(5.0, 2.0 * timeout))


def parse_fallback_models(raw: str) -> List[str]:
    """``fallback_models`` entries in order: ``provider/model`` tokens
    separated by commas, whitespace, or newlines."""
    if not raw:
        return []
    entries: List[str] = []
    for chunk in str(raw).replace("\n", ",").replace(";", ",").split(","):
        for token in chunk.split():
            token = token.strip()
            if token and token not in entries:
                entries.append(token)
    return entries


# ---------------------------------------------------------------------------
# HTTP plumbing (bounded, classified)
# ---------------------------------------------------------------------------


class _Unreachable(Exception):
    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    reason = getattr(exc, "reason", None)
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return True
    return "timed out" in str(exc).lower()


def _request(url: str, headers: Dict[str, str], timeout: float,
             body: Optional[dict] = None) -> Tuple[int, object]:
    """One bounded HTTP exchange. Returns ``(status, parsed_json_or_text)``
    for any HTTP response (errors included); raises :class:`_Unreachable`
    (classified ``timeout``/``unreachable``) when no response came back."""
    data = json.dumps(body).encode() if body is not None else None
    merged = {"User-Agent": "conch/1.0"}
    merged.update(headers)
    if data is not None:
        merged.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(
        url, data=data, method="POST" if data is not None else "GET"
    )
    for name, value in merged.items():
        # In particular, never forward a probe's API key to a redirect target.
        req.add_unredirected_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            status = getattr(response, "status", 200) or 200
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read()
        except Exception:
            raw = b""
        finally:
            close = getattr(exc, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        status = exc.code
    except Exception as exc:
        if not is_outage(exc):
            raise _Unreachable(ERROR, f"request failed ({type(exc).__name__})") from exc
        if _is_timeout(exc):
            raise _Unreachable(TIMEOUT, f"timed out after {timeout:g}s") from exc
        reason = getattr(exc, "reason", None) or exc
        raise _Unreachable(UNREACHABLE, f"connection failed ({type(reason).__name__})") from exc
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    try:
        return int(status), json.loads(text) if text.strip() else {}
    except ValueError:
        return int(status), text


def _error_message(payload) -> Tuple[str, str]:
    """(message, code) pulled from the usual provider error envelopes."""
    if isinstance(payload, str):
        return payload, ""
    if not isinstance(payload, dict):
        return "", ""
    err = payload.get("error")
    if isinstance(err, dict):
        message = err.get("message") or err.get("msg") or json.dumps(err)
        code = str(err.get("code") or err.get("type") or "")
        return str(message), code
    if err is not None:
        return str(err), str(payload.get("code") or payload.get("type") or "")
    for key in ("message", "detail", "msg"):
        if payload.get(key):
            return str(payload[key]), str(payload.get("code") or payload.get("type") or "")
    return "", str(payload.get("code") or payload.get("type") or "")


_AUTH_TEXT_MARKERS = (
    "api key", "unauthorized", "authentication", "forbidden", "credential", "bearer",
    "invalid token", "expired token", "token expired", "token invalid", "access token",
)
_MODEL_MISSING_MARKERS = (
    "not found", "does not exist", "doesn't exist", "unknown model", "no such",
    "not a valid model", "invalid model", "is not supported", "unsupported model",
    "not available", "could not find", "no model", "is not exposed",
)
_QUOTA_MARKERS = ("quota", "credit", "billing", "insufficient", "balance", "exceeded your")
_PARAM_NIT_MARKERS = (
    "max_tokens", "max_completion_tokens", "thinking", "temperature", "reasoning",
    "unsupported parameter", "unsupported value",
)


def _classify_http(status: int, payload, model: str) -> Tuple[str, str]:
    message, code = _error_message(payload)
    low = f"{message} {code}".lower()
    shown = f"request for model {model!r} rejected"
    if status in (401, 403):
        return AUTH_FAILED, f"HTTP {status}: {shown}"
    if status == 402:
        return QUOTA, f"HTTP {status}: {shown}"
    if status == 429:
        if any(marker in low for marker in _QUOTA_MARKERS):
            return QUOTA, f"HTTP 429: {shown}"
        return RATE_LIMITED, f"HTTP 429: {shown}"
    if status == 404:
        return MODEL_NOT_FOUND, f"HTTP 404: {shown}"
    if status == 400 or status == 422:
        # Classify the original envelope, never the redacted display detail.
        # Normalize code spellings (invalid_api_key / invalid-token) without
        # mistaking completion parameters such as max_tokens for credentials.
        auth_text = low.replace("_", " ").replace("-", " ")
        if any(marker in auth_text for marker in _AUTH_TEXT_MARKERS):
            return AUTH_FAILED, f"HTTP {status}: {shown}"
        if code == "model_not_found" or (
            "model" in low and any(marker in low for marker in _MODEL_MISSING_MARKERS)
        ):
            return MODEL_NOT_FOUND, f"HTTP {status}: {shown}"
        if any(marker in low for marker in _QUOTA_MARKERS):
            return QUOTA, f"HTTP {status}: {shown}"
        if any(marker in low for marker in _PARAM_NIT_MARKERS):
            # The request reached model validation: the model exists and
            # the key works; only the probe's minimal parameters were
            # rejected. That is a pass for a reachability check.
            return OK, f"model accepted the request (probe parameter nit: {shown})"
        return ERROR, f"HTTP {status}: {shown}"
    if status >= 500:
        return SERVER_ERROR, f"HTTP {status}: {shown}"
    return ERROR, f"HTTP {status}: {shown}"


# ---------------------------------------------------------------------------
# Per-provider probes
# ---------------------------------------------------------------------------


def cloud_base_url(provider: str, config: dict) -> str:
    """API root for a cloud provider's models-list / completion endpoints.
    Cerebras and Bedrock honour the same overrides their adapters use.

    ``CONCH_<PROVIDER>_API_BASE`` (e.g. ``CONCH_ANTHROPIC_API_BASE``)
    redirects the *probes* only — a hook for test doubles and for
    checking a key through a proxy; the chat adapters keep their own
    endpoints.
    """
    from .providers import OPENROUTER_BASE_URL, get_bedrock_base_url

    override = os.environ.get(
        f"CONCH_{(provider or '').upper()}_API_BASE", ""
    ).strip()
    if override:
        return override.rstrip("/")
    if provider == "openai":
        return "https://api.openai.com/v1"
    if provider == "anthropic":
        return "https://api.anthropic.com/v1"
    if provider == "openrouter":
        return OPENROUTER_BASE_URL
    if provider == "cerebras":
        return (
            (config.get("base_url") or "").strip()
            or os.environ.get("CEREBRAS_BASE_URL", "").strip()
            or "https://api.cerebras.ai/v1"
        ).rstrip("/")
    if provider == "bedrock":
        return get_bedrock_base_url(config)
    return ""


def _cloud_endpoints(provider: str, config: dict, api_key: str):
    base = cloud_base_url(provider, config).rstrip("/")
    if provider == "anthropic":
        headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
        return f"{base}/models?limit=1000", f"{base}/messages", headers
    headers = {"Authorization": f"Bearer {api_key}"}
    return f"{base}/models", f"{base}/chat/completions", headers


def _model_ids(payload) -> List[str]:
    if not isinstance(payload, dict):
        return []
    data = payload.get("data", payload.get("models", []))
    ids: List[str] = []
    for item in data if isinstance(data, list) else []:
        if isinstance(item, str):
            ids.append(item.strip())
        elif isinstance(item, dict):
            value = item.get("id") or item.get("model") or item.get("name")
            if value:
                ids.append(str(value).strip())
    return [value for value in ids if value]


def _listed(model: str, ids: List[str]) -> Optional[str]:
    """The listed id matching *model*: exact, or the dated form
    (``claude-sonnet-5`` ↔ ``claude-sonnet-5-20260101``)."""
    if model in ids:
        return model
    prefix = model + "-"
    for value in ids:
        if value.startswith(prefix) and value[len(prefix):].isdigit():
            return value
    return None


def _minimal_completion_body(provider: str, model: str) -> dict:
    messages = [{"role": "user", "content": "ping"}]
    if provider == "anthropic":
        return {"model": model, "max_tokens": 1, "messages": messages}
    if provider == "openai":
        from .providers import build_openai_chat_request_body

        return build_openai_chat_request_body(
            model, messages, temperature=0, max_completion_tokens=1
        )
    return {"model": model, "messages": messages, "max_tokens": 1}


def _no_key_result(provider: str, model: str, key_env: str) -> ProbeResult:
    from .providers import key_fix_hint

    name = key_env or "api_key_env"
    return ProbeResult(
        provider, model, NO_KEY,
        f"{name} is not set — {key_fix_hint(name)}",
    )


def _named_auth_failure(provider: str, key_env: str, status: int,
                        detail: str) -> str:
    """Rewrite a classified auth failure so it names the key variable and the
    fix (``<NAME> was rejected by <service> (401) — run: conch keys set
    <NAME>``) instead of a bare HTTP line."""
    from .providers import auth_rejected_message

    return auth_rejected_message(provider, key_env, status)


def _needs_native_probe(provider: str, model: str, config: dict) -> bool:
    from .providers import KNOWN_MODELS, uses_responses

    if provider == "openai" and uses_responses(model, config):
        return True
    return (config.get("model_discovery") == "cloud" and provider in CLOUD_PROVIDERS
            and model not in KNOWN_MODELS.get(provider, ()))


def _native_check(provider, model, config, headers, timeout):
    from .capabilities import probe_request, probe_result

    cached = cached_check(provider, model, config)
    if cached:
        return cached
    path, body = probe_request(provider, model, config)
    url = cloud_base_url(provider, config).rstrip("/") + path
    status, payload = _request(url, headers, timeout, body=body)
    if status != 200:
        kind, detail = _classify_http(status, payload, model)
        if kind == OK:  # A rejected parameter is never a tool-capability pass.
            kind, detail = CONFORMANCE_FAILED, f"HTTP {status}: tool request rejected"
        return ProbeResult(provider, model, kind, detail)
    ok, detail = probe_result(path, payload)
    if not ok:
        return ProbeResult(provider, model, CONFORMANCE_FAILED, detail)
    result = ProbeResult(provider, model, OK, "native tool call verified")
    remember_check(result, config)
    return result


def _probe_cloud(provider: str, model: str, config: dict, timeout: float) -> ProbeResult:
    from .providers import KNOWN_MODELS, api_key_env_for, suggest_models

    key_env = api_key_env_for(provider, config)
    api_key = os.environ.get(key_env, "").strip() if key_env else ""
    if not api_key:
        return _no_key_result(provider, model, key_env)
    if not model:
        return ProbeResult(provider, model, MISCONFIGURED, "no model configured")
    from .model_catalog import added_for

    known = KNOWN_MODELS.get(provider)
    if known is not None and model not in known and model not in added_for(config, provider):
        suggestions = suggest_models(model, known)
        hint = f" — did you mean {', '.join(suggestions)}?" if suggestions else ""
        return ProbeResult(
            provider, model, MODEL_NOT_FOUND,
            f"'{model}' isn't in conch's {provider} catalog of tool-capable"
            f" models{hint}",
        )
    models_url, completions_url, headers = _cloud_endpoints(provider, config, api_key)
    try:
        if _needs_native_probe(provider, model, config):
            return _native_check(provider, model, config, headers, timeout)
        status, payload = _request(models_url, headers, timeout)
    except _Unreachable as exc:
        return ProbeResult(provider, model, exc.status, exc.detail)
    if status == 200:
        match = _listed(model, _model_ids(payload))
        if match:
            detail = "listed by the provider"
            if match != model:
                detail += f" as {match}"
            return ProbeResult(provider, model, OK, detail)
        # Not listed (an alias the list omits, or gone): let a minimal
        # completion decide.
    elif status in (401, 402, 403, 429) or status >= 500:
        klass, detail = _classify_http(status, payload, model)
        if klass == AUTH_FAILED:
            detail = _named_auth_failure(provider, key_env, status, detail)
        return ProbeResult(provider, model, klass, detail)
    # A list endpoint that 404s/400s (gateways without one) also falls
    # through to the completion probe.
    try:
        status, payload = _request(
            completions_url, headers, timeout, body=_minimal_completion_body(provider, model)
        )
    except _Unreachable as exc:
        return ProbeResult(provider, model, exc.status, exc.detail)
    if status == 200:
        return ProbeResult(provider, model, OK, "answered a 1-token completion")
    klass, detail = _classify_http(status, payload, model)
    if klass == AUTH_FAILED:
        detail = _named_auth_failure(provider, key_env, status, detail)
    return ProbeResult(provider, model, klass, detail)


def probe_key(provider: str, config: dict, *,
              timeout: Optional[float] = None,
              api_key: Optional[str] = None) -> ProbeResult:
    """The *credential* verdict for a cloud provider, independent of the
    configured model: ``ok`` when the key is accepted, ``auth_failed`` on
    credential rejection, ``no_key`` when the variable is unset, else the transport
    or server class. Used by ``conch keys check``; the same request
    plumbing and classes as :func:`probe_model`, no second probe.

    One models-list request settles it for every provider that has one;
    an endpoint without a list (404/400) falls back to the 1-token
    completion against the provider's default model, where a
    ``model_not_found`` still means the key itself was accepted.

    *api_key* verifies that value instead of the environment's (so
    ``conch keys check`` can test a stale duplicate next to the
    effective key without touching ``os.environ``).
    """
    from .providers import DEFAULT_CHAT_MODEL_BY_PROVIDER, api_key_env_for

    provider = (provider or "").lower()
    config = config or {}
    timeout = model_check_timeout(config, provider=provider) if timeout is None else float(timeout)
    key_env = api_key_env_for(provider, config)
    if api_key is None:
        api_key = os.environ.get(key_env, "").strip() if key_env else ""
    api_key = (api_key or "").strip()
    started = time.monotonic()
    model = (config.get("chat_model") or config.get("model") or "").strip() \
        or DEFAULT_CHAT_MODEL_BY_PROVIDER.get(provider, "")
    if provider == "custom":
        from .providers import _custom_headers, get_custom_base_url

        base = get_custom_base_url(config)
        if not base:
            result = ProbeResult(provider, model, MISCONFIGURED,
                                 "custom_base_url is not configured")
        else:
            headers = {k: v for k, v in _custom_headers(config).items()
                       if k != "Content-Type"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            elif key_env:
                headers.pop("Authorization", None)
            try:
                status, payload = _request(f"{base}/models", headers, timeout)
                if status == 200:
                    result = ProbeResult(provider, model, OK,
                                         f"{base}/models accepted the request"
                                         + (f" with {key_env}" if key_env else " (no key)"))
                else:
                    klass, detail = _classify_http(status, payload, model)
                    if klass == AUTH_FAILED:
                        detail = _named_auth_failure(provider, key_env, status, detail)
                    elif klass == MODEL_NOT_FOUND:
                        klass, detail = SERVER_ERROR, f"{detail} ({base}/models)"
                    result = ProbeResult(provider, model, klass, detail)
            except _Unreachable as exc:
                result = ProbeResult(provider, model, exc.status,
                                     f"endpoint {exc.detail} at {base}")
        result.elapsed = time.monotonic() - started
        return result
    if provider not in CLOUD_PROVIDERS:
        return ProbeResult(provider, model, MISCONFIGURED,
                           f"{provider or '(none)'} needs no API key")
    if not api_key:
        result = _no_key_result(provider, model, key_env)
        result.elapsed = time.monotonic() - started
        return result
    models_url, completions_url, headers = _cloud_endpoints(provider, config, api_key)
    try:
        status, payload = _request(models_url, headers, timeout)
    except _Unreachable as exc:
        result = ProbeResult(provider, model, exc.status, f"{exc.detail} ({models_url})")
        result.elapsed = time.monotonic() - started
        return result
    if status == 200:
        count = len(_model_ids(payload))
        result = ProbeResult(provider, model, OK,
                             f"{key_env} accepted by {provider}"
                             + (f" ({count} models listed)" if count else ""))
    elif status in (401, 402, 403, 429) or status >= 500:
        klass, detail = _classify_http(status, payload, model)
        if klass == AUTH_FAILED:
            detail = _named_auth_failure(provider, key_env, status, detail)
        result = ProbeResult(provider, model, klass, detail)
    else:
        try:
            status, payload = _request(
                completions_url, headers, timeout,
                body=_minimal_completion_body(provider, model),
            )
            if status == 200:
                result = ProbeResult(provider, model, OK,
                                     f"{key_env} accepted by {provider}"
                                     " (1-token completion)")
            else:
                klass, detail = _classify_http(status, payload, model)
                if klass == AUTH_FAILED:
                    detail = _named_auth_failure(provider, key_env, status, detail)
                elif klass in (MODEL_NOT_FOUND, CONFORMANCE_FAILED) or (
                    klass == ERROR and status in (400, 404, 422)
                ):
                    # The request was authenticated and then rejected on its
                    # body (model id, parameters): the credential is valid.
                    klass = OK
                    detail = (f"{key_env} accepted by {provider}; the probe"
                              f" request itself was rejected ({detail})")
                result = ProbeResult(provider, model, klass, detail)
        except _Unreachable as exc:
            result = ProbeResult(provider, model, exc.status,
                                 f"{exc.detail} ({completions_url})")
    result.elapsed = time.monotonic() - started
    return result


def _probe_ollama(model: str, config: dict, timeout: float) -> ProbeResult:
    from .providers import (
        get_ollama_base_url,
        local_endpoint_policy_error,
        ollama_model_matches,
        ollama_model_supports_tools,
    )

    base = get_ollama_base_url(config)
    policy = local_endpoint_policy_error("ollama", base, config)
    if policy:
        return ProbeResult("ollama", model, MISCONFIGURED, policy)
    if not model:
        return ProbeResult("ollama", model, MISCONFIGURED, "no model configured")
    try:
        status, payload = _request(f"{base}/api/tags", {}, timeout)
    except _Unreachable as exc:
        return ProbeResult(
            "ollama", model, exc.status, f"Ollama server {exc.detail}"
        )
    if status != 200:
        klass, detail = _classify_http(status, payload, model)
        if klass == MODEL_NOT_FOUND:
            klass = SERVER_ERROR  # /api/tags itself missing: not an Ollama server
        return ProbeResult("ollama", model, klass, f"{detail} ({base}/api/tags)")
    names = _model_ids(payload)
    if not names:
        return ProbeResult(
            "ollama", model, MODEL_NOT_FOUND,
            f"no models installed on the Ollama server at {base}"
            " (e.g. `ollama pull qwen2.5`)",
        )
    if not ollama_model_matches(model, names):
        shown = ", ".join(names[:6]) + (", …" if len(names) > 6 else "")
        return ProbeResult(
            "ollama", model, MODEL_NOT_FOUND,
            f"'{model}' is not installed on the Ollama server at {base}"
            f" (installed: {shown})",
        )
    resolved = model if model in names else next(
        (name for name in names if name.split(":", 1)[0] == model), model
    )
    try:
        support = ollama_model_supports_tools(resolved, config, timeout=timeout, report_outage=True)
    except ConnectionError:
        return ProbeResult("ollama", model, UNREACHABLE, "Ollama capability endpoint unreachable")
    if support is True:
        return ProbeResult("ollama", model, OK, f"installed at {base}, tools capability advertised")
    if support is None:
        return ProbeResult(
            "ollama", model, CONFORMANCE_FAILED,
            f"'{resolved}' has no verifiable native tool capability"
            " (the server did not report capabilities)",
        )
    return ProbeResult(
        "ollama", model, CONFORMANCE_FAILED,
        f"'{resolved}' does not advertise tool calling on the Ollama server",
    )


def _probe_custom(model: str, config: dict, timeout: float) -> ProbeResult:
    from .providers import (
        _custom_headers,
        _custom_model_records,
        get_custom_base_url,
        local_endpoint_policy_error,
        probe_custom_model,
    )

    base = get_custom_base_url(config)
    if not base:
        return ProbeResult(
            "custom", model, MISCONFIGURED,
            "custom_base_url is not configured",
        )
    policy = local_endpoint_policy_error("custom", base, config)
    if policy:
        return ProbeResult("custom", model, MISCONFIGURED, policy)
    if not model:
        return ProbeResult(
            "custom", model, MISCONFIGURED,
            f"custom_model is not configured for {base}",
        )
    headers = {
        key: value for key, value in _custom_headers(config).items()
        if key != "Content-Type"
    }
    try:
        status, payload = _request(f"{base}/models", headers, timeout)
    except _Unreachable as exc:
        return ProbeResult("custom", model, exc.status, f"endpoint {exc.detail}")
    if status != 200:
        klass, detail = _classify_http(status, payload, model)
        if klass == MODEL_NOT_FOUND:
            klass = SERVER_ERROR  # the list endpoint itself is missing
        return ProbeResult("custom", model, klass, f"{detail} ({base}/models)")
    ids = _model_ids(payload)
    if model not in ids:
        shown = ", ".join(ids[:6]) + (", …" if len(ids) > 6 else "")
        return ProbeResult(
            "custom", model, MODEL_NOT_FOUND,
            f"'{model}' is not exposed by {base}/models"
            + (f" (exposed: {shown})" if ids else " (the endpoint lists no models)"),
        )
    # Prime the adapter's own record cache (identity-keyed probe cache)
    # so the first real turn does not repeat the conformance call.
    records = _custom_model_records(config, timeout=timeout, force_refresh=True) or []
    record = next((item for item in records if item["id"] == model), None)
    ok, reason = probe_custom_model(
        config, model, timeout=timeout,
        identity=record["identity"] if record else "",
        force_refresh=True,
    )
    if ok is True:
        return ProbeResult("custom", model, OK, f"native tool call verified at {base}")
    low = (reason or "").lower()
    if ok is None:
        if "timed out" in low:
            return ProbeResult("custom", model, TIMEOUT, "native tool-call probe timed out")
        return ProbeResult("custom", model, UNREACHABLE, "native tool-call endpoint unreachable")
    if any(marker in low for marker in ("authentication", "api key", "unauthorized", "forbidden")):
        return ProbeResult("custom", model, AUTH_FAILED,
                           "native tool-call authentication failed; check the configured key")
    return ProbeResult("custom", model, CONFORMANCE_FAILED, "no native tool call returned")


def _probe_seat(provider: str, model: str, config: dict, timeout: float) -> ProbeResult:
    from .seats import complete, status

    started = time.monotonic()
    ok, detail = status(provider, timeout=timeout)
    if not ok:
        return ProbeResult(provider, model, AUTH_FAILED,
                           f"{detail} — run: conch auth login {provider}")
    if not model:
        return ProbeResult(provider, model, MISCONFIGURED, "no model configured")
    probe_tool = {
        "type": "function",
        "function": {
            "name": "conch_probe", "description": "Verify the Conch tool response path",
            "parameters": {"type": "object", "properties": {
                "ok": {"type": "boolean"}}, "required": ["ok"]},
        },
    }
    remaining = timeout - (time.monotonic() - started)
    if remaining <= 0:
        return ProbeResult(provider, model, TIMEOUT, "native authentication check exhausted the probe deadline")
    probe_config = dict(config, provider=provider, model=model, chat_model=model,
                        seat_timeout=str(remaining))
    response = complete(probe_config, [
        {"role": "user", "content": "Call conch_probe with ok=true. Do not return a text answer."},
    ], [probe_tool])
    if response.get("_error"):
        return ProbeResult(provider, model, ERROR,
                           "native model verification failed; check account access"
                           f" or run `conch auth login {provider}`")
    for call in response.get("tool_calls") or []:
        if call["function"]["name"] == "conch_probe":
            try:
                confirmed = json.loads(call["function"]["arguments"]).get("ok") is True
            except (ValueError, AttributeError):
                confirmed = False
            if confirmed:
                return ProbeResult(provider, model, OK, "seat authenticated; structured tool response verified")
    return ProbeResult(provider, model, CONFORMANCE_FAILED, "native client did not return the probe tool call")


def probe_model(provider: str, model: str, config: dict, *,
                timeout: Optional[float] = None) -> ProbeResult:
    """One bounded probe of *provider*/*model* using *config* for
    endpoints and key variable names. Never raises, never prompts.

    Cloud providers: the catalog gate, then the models-list endpoint
    (the configured id must be listed), then — only when the list does
    not settle it — a 1-token completion. Direct Responses and new cloud
    routes with discovery enabled instead require a native tool-call probe.
    Ollama: ``/api/tags`` plus the
    advertised ``tools`` capability. Custom endpoints: ``/v1/models``
    plus the forced native tool-call conformance probe.
    """
    provider = (provider or "").lower()
    model = (model or "").strip()
    config = config or {}
    timeout = model_check_timeout(config, provider=provider) if timeout is None else float(timeout)
    started = time.monotonic()
    if local_only_enabled(config, provider) and provider not in ("ollama", "custom"):
        return ProbeResult(provider, model, MISCONFIGURED,
                           "local_only blocks this cloud route; no credentials sent")
    try:
        if provider in ("claude-code", "codex"):
            result = _probe_seat(provider, model, config, timeout)
        elif provider == "ollama":
            result = _probe_ollama(model, config, timeout)
        elif provider == "custom":
            result = _probe_custom(model, config, timeout)
        elif provider in CLOUD_PROVIDERS:
            result = _probe_cloud(provider, model, config, timeout)
        elif is_plugin_id(provider):
            result = ProbeResult(provider, model, MISCONFIGURED,
                                 "SDK v1 plugin models are declared, not live-verifiable.")
        else:
            result = ProbeResult(provider, model, MISCONFIGURED, f"unknown provider '{provider}'")
    except Exception as exc:  # probe errors must not disclose credentials or provider bodies
        result = ProbeResult(provider, model, ERROR, f"probe failed ({type(exc).__name__})")
    result.elapsed = time.monotonic() - started
    return result


def probe_candidate(candidate: Candidate, config: dict, timeout: float) -> ProbeResult:
    merged = dict(config)
    merged.update(candidate.config_updates())
    result = probe_model(candidate.provider, candidate.model, merged, timeout=timeout)
    candidate.result = result
    return result


# ---------------------------------------------------------------------------
# Background verification of a /model switch
# ---------------------------------------------------------------------------

ROUTE_KEYS = ("provider", "api_key_env", "chat_model", "model", "custom_model")
# Runtime-only config key (like _evaluation_policy): the switch whose probe
# the shell has not settled yet.
ROUTE_CHECK_KEY = "_route_check"


def _configured_route(config: dict) -> Tuple[str, str]:
    """(provider, model) the session routes to, as AgentSession reads them."""
    provider = str(config.get("provider") or "").lower()
    return provider, config.get("chat_model", config.get("model", "")) or ""


class RouteCheck:
    """The live probe of a route /model just committed, running in the
    background so the switch takes effect at once (a seat probe is a full
    native-client generation). The shell settles it before the next message
    uses the route and restores *previous*, the last route known to work,
    when it fails."""

    def __init__(self, provider: str, model: str, config: dict, previous: dict,
                 timeout: Optional[float] = None, *, startup: bool = False):
        self.provider, self.model = provider, model
        self.previous = dict(previous)
        # The shell's launch check of its configured route: there is no
        # earlier route to go back to, so a failure offers alternatives
        # instead; a success is remembered (VERIFIED_CACHE_TTL).
        self.startup = startup
        self._result: Optional[ProbeResult] = None
        # Bind the probe now: the thread runs what was in effect at the switch.
        self._thread = threading.Thread(
            target=self._run, args=(probe_model, dict(config), timeout),
            name=f"conch-route-check-{provider}", daemon=True,
        )
        self._thread.start()

    @classmethod
    def begin(cls, config: dict, provider: str, model: str, probe_config: dict, *,
              timeout: Optional[float] = None) -> "RouteCheck":
        """Start checking *provider*/*model* just before the caller commits it
        to *config*, and record the check there for the shell to settle."""
        pending = config.get(ROUTE_CHECK_KEY)
        if isinstance(pending, cls) and (pending.provider, pending.model) == _configured_route(config):
            previous = pending.previous  # the route in use is itself unverified
        else:
            previous = {key: config.get(key) for key in ROUTE_KEYS}
        check = cls(provider, model, probe_config, previous, timeout)
        config[ROUTE_CHECK_KEY] = check
        return check

    @classmethod
    def begin_startup(cls, config: dict, provider: str, model: str, *,
                      timeout: Optional[float] = None) -> "RouteCheck":
        """Check the configured route in the background at shell launch and
        record the check in *config* for the first message to settle."""
        previous = {key: config.get(key) for key in ROUTE_KEYS}
        check = cls(provider, model, dict(config), previous, timeout, startup=True)
        config[ROUTE_CHECK_KEY] = check
        return check

    def _run(self, probe, config: dict, timeout: Optional[float]) -> None:
        self._result = probe(self.provider, self.model, config, timeout=timeout)
        if self.startup and self._result is not None and self._result.ok:
            remember_check(self._result, config)

    def done(self) -> bool:
        return not self._thread.is_alive()

    def wait(self, timeout: Optional[float] = None) -> ProbeResult:
        """The probe's result; with *timeout*, an ERROR result when it has
        not finished by then (check :meth:`done`)."""
        self._thread.join(timeout)
        if self._thread.is_alive():
            return ProbeResult(
                self.provider, self.model, ERROR, "verification still running")
        return self._result or ProbeResult(
            self.provider, self.model, ERROR, "verification did not finish")

    def restore(self, config: dict) -> None:
        """Put the last working route back into *config*."""
        for key, value in self.previous.items():
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value


def take_route_check(config: dict, provider: str, model: str) -> Optional[RouteCheck]:
    """Remove the pending switch check from *config*; return it when it is
    for the route now in use (a switch by another path supersedes it)."""
    check = config.pop(ROUTE_CHECK_KEY, None)
    if isinstance(check, RouteCheck) and (check.provider, check.model) == (provider, model):
        return check
    return None


def _routing_key(candidate: Optional[Candidate], config: dict) -> tuple:
    """(provider, model, endpoint) a candidate would route to — or the
    configured routing when *candidate* is None."""
    from .providers import get_custom_base_url, get_ollama_base_url

    merged = dict(config)
    if candidate is not None:
        merged.update(candidate.config_updates())
    provider = (merged.get("provider") or "").lower()
    model = (merged.get("chat_model") or merged.get("model") or "").strip()
    endpoint = ""
    if provider == "custom":
        endpoint = get_custom_base_url(merged)
    elif provider == "ollama":
        endpoint = get_ollama_base_url(merged)
    return provider, model, endpoint


# ---------------------------------------------------------------------------
# Alternatives
# ---------------------------------------------------------------------------


def _same_provider_models(provider: str, model: str, config: dict, timeout: float) -> List[str]:
    from .providers import (
        DEFAULT_CHAT_MODEL_BY_PROVIDER,
        KNOWN_MODELS,
        list_custom_models,
        list_ollama_models,
    )

    if provider == "ollama":
        names = list_ollama_models(config, timeout=timeout) or []
    elif provider == "custom":
        names = list_custom_models(config, timeout=timeout, tool_capable_only=False) or []
    else:
        names = list(KNOWN_MODELS.get(provider, []))
    preferred = DEFAULT_CHAT_MODEL_BY_PROVIDER.get(provider, "")
    ordered: List[str] = []
    if preferred and preferred in names:
        ordered.append(preferred)
    ordered.extend(name for name in names if name not in ordered)
    return [name for name in ordered if name != model][:SAME_PROVIDER_CANDIDATES]


def _same_endpoint_overrides(provider: str, config: dict) -> Dict[str, str]:
    """Routing keys another model on the *configured* endpoint shares with
    the current one (its key variable name and base URL)."""
    if provider == "custom":
        from .providers import get_custom_base_url

        return {
            "custom_base_url": get_custom_base_url(config),
            "api_key_env": str(config.get("api_key_env") or ""),
        }
    if provider == "ollama":
        from .providers import get_ollama_base_url

        return {"ollama_base_url": get_ollama_base_url(config)}
    return {"api_key_env": str(config.get("api_key_env") or "")}


def discover_alternatives(config: dict, provider: str, model: str,
                          failure: ProbeResult, *, timeout: float) -> Tuple[List[Candidate], List[str]]:
    """Ranked, unprobed candidates plus explanatory notes.

    Order: same-provider models (model-level failures only), other
    providers whose key variable is present (policy permitting), then the
    local endpoints — the Ollama server, a configured custom endpoint not
    currently in use, and the llama-idx registry (when configured). Every
    network lookup here is bounded by *timeout*.
    """
    from .providers import (
        CROSS_PROVIDER_FALLBACK_ORDER,
        DEFAULT_API_KEY_ENVS,
        DEFAULT_CHAT_MODEL_BY_PROVIDER,
        _has_key,
        get_custom_base_url,
        get_ollama_base_url,
        list_custom_models,
        list_ollama_models,
    )

    candidates: List[Candidate] = []
    notes: List[str] = []
    provider_level = failure.status in PROVIDER_LEVEL
    if provider in ("claude-code", "codex"):
        # Seat failures never offer unrequested API billing as recovery.
        if failure.status in (NO_KEY, AUTH_FAILED):
            return [], [f"sign in with: conch auth login {provider}"]
        return [], [
            "native sign-in was detected, but model execution failed; resolve"
            " the diagnostic above and restart conch (no automatic API-key fallback)"
        ]
    local_only = local_only_enabled(config, provider)

    if provider_level:
        notes.append(
            f"other {provider} models skipped: the failure is provider-level"
            f" ({STATUS_LABELS.get(failure.status, failure.status)})"
        )
    else:
        try:
            same = _same_provider_models(provider, model, config, timeout)
        except Exception:
            same = []
        same_overrides = _same_endpoint_overrides(provider, config)
        for name in same:
            candidates.append(Candidate(
                provider, name, "same-provider", overrides=dict(same_overrides),
                note="same provider",
            ))

    excluded: List[str] = []
    for other in CROSS_PROVIDER_FALLBACK_ORDER:
        if other == provider or other not in CLOUD_PROVIDERS:
            continue
        if not _has_key(other):
            continue
        if local_only:
            excluded.append(other)
            continue
        candidates.append(Candidate(
            other, DEFAULT_CHAT_MODEL_BY_PROVIDER.get(other, ""), "provider",
            note=f"key {DEFAULT_API_KEY_ENVS.get(other, '')} present",
        ))
    if excluded:
        notes.append(
            "cloud providers with keys present excluded by local_only="
            f"{config.get('local_only', 'auto')}: {', '.join(excluded)}"
            " (set local_only=false to offer them)"
        )

    if provider != "ollama":
        base = get_ollama_base_url(config)
        try:
            names = list_ollama_models(config, timeout=timeout) or []
        except Exception:
            names = []
        preferred = DEFAULT_CHAT_MODEL_BY_PROVIDER.get("ollama", "")
        ordered = [n for n in names if n.split(":", 1)[0] == preferred or n == preferred]
        ordered += [n for n in names if n not in ordered]
        for name in ordered[:LOCAL_ENDPOINT_CANDIDATES]:
            candidates.append(Candidate("ollama", name, "ollama", note=f"Ollama at {base}"))

    custom_base = get_custom_base_url(config)
    if provider != "custom" and custom_base:
        try:
            ids = list_custom_models(config, timeout=timeout, tool_capable_only=False) or []
        except Exception:
            ids = []
        for name in ids[:LOCAL_ENDPOINT_CANDIDATES]:
            candidates.append(Candidate(
                "custom", name, "custom",
                overrides={"custom_base_url": custom_base},
                note=f"custom endpoint {custom_base}",
            ))

    candidates.extend(_llamaidx_candidates(config, provider, provider_level))

    seen = set()
    unique: List[Candidate] = []
    for candidate in candidates:
        key = (
            candidate.provider, candidate.model,
            candidate.overrides.get("custom_base_url", ""),
            candidate.overrides.get("ollama_base_url", ""),
        )
        if key in seen or not candidate.model:
            continue
        seen.add(key)
        unique.append(candidate)
    return unique, notes


def _llamaidx_candidates(config: dict, provider: str, provider_level: bool) -> List[Candidate]:
    from .llamaidx import get_llamaidx_url, list_llamaidx_models, llamaidx_selection_overrides
    from .providers import get_custom_base_url, get_ollama_base_url

    if not get_llamaidx_url(config):
        return []  # feature off: zero registry traffic
    try:
        entries = list_llamaidx_models(config) or []
    except Exception:
        return []
    failing_bases = set()
    if provider_level and provider in ("ollama", "custom"):
        base = (
            get_ollama_base_url(config) if provider == "ollama"
            else get_custom_base_url(config)
        ).rstrip("/")
        failing_bases.add(base)
        if base.endswith("/v1"):
            failing_bases.add(base[: -len("/v1")])
    usable = [
        entry for entry in entries
        if not entry.get("degraded")
        and entry["base_url"].rstrip("/") not in failing_bases
    ]
    usable.sort(key=lambda entry: (-(entry.get("ctx") or 0), entry["name"]))
    result = []
    for entry in usable[:LLAMAIDX_CANDIDATES]:
        overrides = llamaidx_selection_overrides(entry)
        mapped = overrides.pop("provider")
        for key in ("model", "chat_model", "custom_model"):
            overrides.pop(key, None)
        result.append(Candidate(
            mapped, entry["model_id"], "llamaidx", overrides=overrides,
            note=f"llama-idx {entry['provider_name']} ({entry['base_url']})",
            display=entry["name"],
        ))
    return result


def probe_candidates(candidates: List[Candidate], config: dict, *,
                     timeout: float, budget: Optional[float] = None) -> None:
    """Probe every candidate in parallel, bounded by *budget* seconds in
    total; candidates still unanswered at the deadline are marked
    ``timeout`` (the threads finish on their own socket timeouts)."""
    if not candidates:
        return
    budget = discovery_budget(timeout) if budget is None else budget
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(candidates)))
    futures = {
        pool.submit(probe_candidate, candidate, config, timeout): candidate
        for candidate in candidates
    }
    done, pending = concurrent.futures.wait(futures, timeout=budget)
    for future in pending:
        candidate = futures[future]
        candidate.result = ProbeResult(
            candidate.provider, candidate.model, TIMEOUT,
            f"no answer within the {budget:g}s discovery budget",
        )
    pool.shutdown(wait=False)


def _rank(candidate: Candidate) -> tuple:
    order = {"same-provider": 0, "provider": 1, "ollama": 2, "custom": 3, "llamaidx": 4, "fallback": 5}
    verified = 0 if (candidate.result is not None and candidate.result.ok) else 1
    return (verified, order.get(candidate.source, 9), candidate.label)


# ---------------------------------------------------------------------------
# fallback_models (pre-approved, non-interactive)
# ---------------------------------------------------------------------------


def candidate_from_fallback(entry: str, config: dict) -> Tuple[Optional[Candidate], str]:
    """Resolve one ``fallback_models`` token; ``(None, reason)`` when it
    cannot be used (bad syntax, unknown provider, policy, unresolvable
    registry entry)."""
    from .providers import RAW_FNS

    entry = (entry or "").strip()
    if "/" not in entry:
        return None, f"'{entry}' is not provider/model"
    provider, model = entry.split("/", 1)
    provider = provider.strip().lower()
    model = model.strip()
    if not model:
        return None, f"'{entry}' has no model"
    if is_plugin_id(provider) or is_plugin_id(config.get("provider")):
        return None, "Plugin provider routes require manual selection."
    if provider == "llamaidx":
        from .llamaidx import NAMESPACE_PREFIX, resolve_llamaidx_model, llamaidx_selection_overrides

        resolved = resolve_llamaidx_model(f"{NAMESPACE_PREFIX}{model}", config)
        if resolved is None:
            return None, f"'{entry}' is not in the llama-idx registry (or the registry is unreachable)"
        overrides = llamaidx_selection_overrides(resolved)
        mapped = overrides.pop("provider")
        for key in ("model", "chat_model", "custom_model"):
            overrides.pop(key, None)
        return Candidate(
            mapped, resolved["model_id"], "fallback", overrides=overrides, display=entry
        ), ""
    if provider not in RAW_FNS:
        return None, f"'{entry}' names an unknown provider"
    current = (config.get("provider") or "").lower()
    if provider not in ("ollama", "custom") and local_only_enabled(config, current):
        return None, f"'{entry}' skipped by local_only={config.get('local_only', 'auto')}"
    overrides: Dict[str, str] = {}
    if provider == current:
        overrides = _same_endpoint_overrides(provider, config)
    elif provider == "custom":
        from .providers import get_custom_base_url

        base = get_custom_base_url(config)
        if not base:
            return None, f"'{entry}' needs custom_base_url in the config"
        overrides = {"custom_base_url": base}
    return Candidate(provider, model, "fallback", overrides=overrides), ""


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def persist_default(candidate: Candidate) -> str:
    """Write the candidate's routing keys to the primary config file (in
    place; keys and every other setting untouched). Returns the path."""
    updates = {key: str(value) for key, value in candidate.config_updates().items()}
    return set_config_values(updates)


def _override_files() -> List[str]:
    """Config files that take precedence over the primary one, so the
    user knows a saved default may be shadowed."""
    from pathlib import Path

    from .config import find_project_rc

    found = []
    home_rc = Path.home() / ".conchrc"
    if home_rc.exists():
        found.append(str(home_rc))
    try:
        project = find_project_rc()
    except Exception:
        project = None
    if project is not None and project != home_rc:
        found.append(str(project))
    return found


# ---------------------------------------------------------------------------
# The entry point
# ---------------------------------------------------------------------------


_YES = ("y", "yes")
_DECLINE = ("q", "quit", "n", "no", "exit", "abort")


def _startup_error(message: str, *, network_error: bool = False):
    from .bootstrap import StartupError

    return StartupError(message, code=MODEL_CHECK_EXIT_CODE, network_error=network_error)


# How long a background startup check is given to settle on its own: a
# failure needing no network (no key, a catalog miss) or a refused
# connection lands well within it and gets the usual recovery prompt.
STARTUP_SETTLE_SECONDS = 0.25


def recover_startup_failure(config: dict, failure: ProbeResult, *,
                            input_fn: Optional[Callable[[str], str]] = None,
                            out=None) -> ModelCheckOutcome:
    """The interactive recovery for a background startup check that failed
    after the prompt appeared: the same diagnosis and approved alternatives
    as at launch. Raises :class:`conch.bootstrap.StartupError` when nothing
    is chosen (the shell reports it and keeps running)."""
    return _interactive_recovery(
        config, failure, timeout=model_check_timeout(config),
        input_fn=input_fn, out=out, persist_mode="ask", restart_hint=False,
    )


def ensure_working_model(config: dict, *, interactive: bool,
                         input_fn: Optional[Callable[[str], str]] = None,
                         out=None,
                         announce: Optional[Callable[[str], None]] = None,
                         persist_mode: str = "ask",
                         discover: bool = True,
                         restart_hint: bool = True,
                         use_cache: bool = False,
                         background: bool = False) -> ModelCheckOutcome:
    """Validate the configured model; recover with approval or fail closed.

    Mutates *config* in place when a switch is approved (interactive) or a
    ``fallback_models`` entry takes over (non-interactive) — callers that
    need isolation pass a copy. Raises :class:`conch.bootstrap.StartupError`
    (exit code :data:`MODEL_CHECK_EXIT_CODE`) when no working model is
    selected.

    ``input_fn``/``out`` drive the interactive flow (defaults: builtins
    ``input``/stdout, so scripted-input harnesses work); ``announce``
    receives the non-interactive one-liners (default: stderr).
    ``persist_mode`` is ``ask`` (session or default — the user chooses),
    ``always`` (the wizard: the pick becomes the default), or ``never``.
    ``restart_hint=False`` omits the "edit the config and restart" advice
    for a caller that offers its own next step (first-run setup).

    ``use_cache`` trusts a success remembered within
    :data:`VERIFIED_CACHE_TTL` (no probe is sent) and remembers a new one.
    ``background`` (interactive only) never waits on the network: the probe
    runs as a startup :class:`RouteCheck` recorded in *config*, and the
    outcome comes back ``pending`` for the shell to settle before the first
    message. A failure that is known within :data:`STARTUP_SETTLE_SECONDS`
    (no key, a catalog miss, a refused connection) is handled here as usual.
    """
    provider = (config.get("provider") or "").lower()
    model = (config.get("chat_model") or config.get("model") or "").strip()
    if is_plugin_id(provider):
        # Never bill a test request, mark this model as verified, redirect to
        # another model, or trust a cached result for a replaced implementation.
        from .bootstrap import StartupError
        from .providers import validate_model_for_provider

        valid, reason = validate_model_for_provider(provider, model, config)
        if not valid:
            raise StartupError(f"conch: {reason}", code=MODEL_CHECK_EXIT_CODE)
        return ModelCheckOutcome(provider, model, None, checked=False)
    if not model_check_enabled(config):
        return ModelCheckOutcome(provider, model, None, checked=False)
    if use_cache:
        remembered = cached_check(provider, model, config)
        if remembered is not None:
            return ModelCheckOutcome(provider, model, remembered, cached=True)
    timeout = model_check_timeout(config)
    if background and interactive:
        check = RouteCheck.begin_startup(config, provider, model, timeout=timeout)
        result = check.wait(STARTUP_SETTLE_SECONDS)
        if not check.done():
            return ModelCheckOutcome(provider, model, None, pending=True)
        config.pop(ROUTE_CHECK_KEY, None)
    else:
        with Spinner("Verifying configured model") if interactive else nullcontext():
            result = probe_model(provider, model, config, timeout=timeout)
        if result.ok and use_cache:
            remember_check(result, config)
    if result.ok:
        return ModelCheckOutcome(provider, model, result)
    if interactive:
        return _interactive_recovery(
            config, result, timeout=timeout, input_fn=input_fn, out=out,
            persist_mode=persist_mode, restart_hint=restart_hint,
        )
    return _non_interactive_recovery(
        config, result, timeout=timeout, announce=announce, discover=discover
    )


def _non_interactive_recovery(config: dict, failure: ProbeResult, *, timeout: float,
                              announce: Optional[Callable[[str], None]],
                              discover: bool) -> ModelCheckOutcome:
    say = announce or (lambda line: print(line, file=sys.stderr))
    entries = parse_fallback_models(str(config.get("fallback_models", "")))
    tried: List[str] = []
    for entry in entries:
        candidate, reason = candidate_from_fallback(entry, config)
        if candidate is None:
            tried.append(f"{entry}: {reason}")
            continue
        if _routing_key(candidate, config) == _routing_key(None, config):
            tried.append(f"{candidate.label}: the model that just failed")
            continue
        result = probe_candidate(candidate, config, timeout)
        if result.ok:
            candidate.apply(config)
            say(
                f"conch: {failure.label} unavailable ({failure.describe()});"
                f" using fallback_models entry {candidate.label}"
            )
            return ModelCheckOutcome(
                candidate.provider, candidate.model, result,
                switched=True, via_fallback=True,
            )
        tried.append(f"{candidate.label}: {result.describe()}")

    lines = [f"conch: model check failed — {failure.label} {failure.describe()}"]
    if entries:
        lines.append("  fallback_models exhausted: " + "; ".join(tried))
    else:
        lines.append(
            "  no fallback_models configured (the pre-approved alternatives"
            " a non-interactive run may switch to)"
        )
    if discover:
        candidates, notes = discover_alternatives(
            config, failure.provider, failure.model, failure, timeout=timeout
        )
        probe_candidates(candidates, config, timeout=timeout)
        working = [c.label for c in candidates if c.result is not None and c.result.ok]
        if working:
            lines.append("  alternatives that answered: " + ", ".join(working))
        elif candidates:
            lines.append("  no alternative answered: " + "; ".join(
                f"{c.label} {c.result.describe()}" for c in candidates if c.result is not None
            ))
        lines.extend(f"  {note}" for note in notes)
    lines.append(
        "  fix: run `conch` in a terminal to pick and save a working model,"
        f" or set fallback_models = <provider/model, …> in {get_config_path()}"
    )
    # Only the configured route's HTTP probe can attest to a lost connection.
    # The diagnostic can also mention unrelated, unavailable alternatives.
    outage = (failure.provider in (*CLOUD_PROVIDERS, "ollama", "custom")
              and failure.status in (UNREACHABLE, TIMEOUT))
    raise _startup_error("\n".join(lines), network_error=outage)


def _interactive_recovery(config: dict, failure: ProbeResult, *, timeout: float,
                          input_fn, out, persist_mode: str,
                          restart_hint: bool = True) -> ModelCheckOutcome:
    import builtins

    ask = input_fn or builtins.input
    stream = out or sys.stdout

    def say(line: str = "") -> None:
        print(line, file=stream, flush=True)

    def explain(text: str, color: str) -> None:
        """Prose wrapped on words at the terminal width, colored afterwards."""
        width = max(40, shutil.get_terminal_size((80, 24)).columns) - 3
        for line in textwrap.wrap(text, width=width, break_long_words=False,
                                  break_on_hyphens=False):
            say(f"{color}  {line}\033[0m")

    def read(prompt: str) -> Optional[str]:
        try:
            return ask(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            say()
            return None
    from . import onboarding

    setup_available = (
        onboarding._interactive_terminal()
        and not os.environ.get("CONCH_NO_WIZARD", "").strip()
    )

    def setup() -> ModelCheckOutcome:
        if not setup_available:
            raise _startup_error("conch: run `conch setup` in a terminal to reconnect")
        try:
            outcome = onboarding.run_first_run_wizard()
        except (KeyboardInterrupt, EOFError):
            raise _startup_error("conch: setup cancelled; existing configuration is unchanged")
        config.update(onboarding.load_config())
        outcome.switched = True
        return outcome


    explain(f"⚠ {failure.label} is not usable: {failure.describe()}", "\033[33m")
    say("\033[2m  Looking for alternatives…\033[0m")
    with Spinner("Discovering alternative models"):
        candidates, notes = discover_alternatives(
            config, failure.provider, failure.model, failure, timeout=timeout
        )
    with Spinner("Verifying alternative models"):
        probe_candidates(candidates, config, timeout=timeout)
    for note in notes:
        explain(f"({note})", "\033[2m")
    working = any(c.result is not None and c.result.ok for c in candidates)
    if setup_available and not working:
        explain("No verified alternatives. Setup can reconnect Claude/ChatGPT"
                " or choose an API/local provider.", "\033[33m")
        answer = read("  [s=setup, q=quit, Enter=setup]: ")
        if answer is not None and answer.lower() in ("", "s", "setup"):
            return setup()
        raise _startup_error("conch: no working model; run `conch setup` to reconnect")
    if not candidates:
        say("\033[31m  No alternatives found.\033[0m")
        if restart_hint:
            explain(
                "Fix the configured model or fallback_models in"
                f" {display_path(get_config_path())}, then restart conch.", "\033[2m")
            explain(
                "/models, /model, and /provider work only inside a running Conch"
                " session, not at your system shell prompt.", "\033[2m")
        raise _startup_error(
            f"conch: no working model — {failure.label} {failure.describe()} and no alternative"
            " was found"
        )

    remaining = sorted(candidates, key=_rank)
    chosen: Optional[Candidate] = None
    while remaining:
        say("  Alternatives:")
        for index, candidate in enumerate(remaining, start=1):
            result = candidate.result
            if result is not None and result.ok:
                mark = f"\033[1;32m✓ {result.describe()}\033[0m"
            elif result is not None:
                mark = f"\033[31m✗ {result.describe()}\033[0m"
            else:
                mark = "\033[2munverified\033[0m"
            note = f" \033[2m— {candidate.note}\033[0m" if candidate.note else ""
            say(f"    \033[1m{index}\033[0m. {candidate.label}{note}")
            say(f"       {mark}")
        default = next(
            (i for i, c in enumerate(remaining, start=1) if c.result is not None and c.result.ok),
            None,
        )
        hint = f", Enter={default}" if default else ""
        answer = read(f"  Switch to [1-{len(remaining)}{hint}, s=setup, q=quit]: ")
        if answer is None or answer.lower() in _DECLINE:
            raise _startup_error("conch: no model switch approved — exiting")
        if answer.lower() in ("s", "setup"):
            return setup()
        if not answer:
            if default is None:
                say("\033[31m  Pick a number (no verified alternative to default to).\033[0m")
                continue
            answer = str(default)
        pick: Optional[Candidate] = None
        if answer.isdigit() and 1 <= int(answer) <= len(remaining):
            pick = remaining[int(answer) - 1]
        else:
            pick = next((c for c in remaining if c.label == answer), None)
        if pick is None:
            say(f"\033[31m  Pick a number between 1 and {len(remaining)}.\033[0m")
            continue
        if pick.result is None or not pick.result.ok:
            say(f"\033[2m  Verifying {pick.label}…\033[0m")
            with Spinner("Verifying selected model"):
                probe_candidate(pick, config, timeout)
        if pick.result is not None and pick.result.ok:
            chosen = pick
            break
        say(f"\033[31m  ✗ {pick.label}: {pick.result.describe() if pick.result else 'failed'}\033[0m")
        remaining.remove(pick)
        remaining.sort(key=_rank)
    if chosen is None:
        raise _startup_error(
            f"conch: no working model — every alternative to {failure.label} failed"
        )

    chosen.apply(config)
    say(f"\033[1;32m  ✓ Using {chosen.label} for this session\033[0m")
    saved = False
    if persist_mode == "always":
        path = persist_default(chosen)
        say(f"\033[2m  Saved as the default in {path}\033[0m")
        saved = True
    elif persist_mode == "ask":
        answer = read(
            f"  Save {chosen.label} as the new default in {get_config_path()}?"
            " [y/N] (Enter = this session only): "
        )
        if answer is not None and answer.lower() in _YES:
            path = persist_default(chosen)
            say(f"\033[2m  Saved as the default in {path}\033[0m")
            for shadow in _override_files():
                say(f"\033[33m  note: {shadow} takes precedence over that file\033[0m")
            saved = True
        else:
            say("\033[2m  Session only — the configured default is unchanged.\033[0m")
    return ModelCheckOutcome(
        chosen.provider, chosen.model, chosen.result, switched=True, saved=saved
    )
