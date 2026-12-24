"""Read-only user-level access inventory for installers and updaters.

Never load a project, mirror the env file into this process, start a CLI,
activate plugins, expand a command, or discover models over the network.
Project overrides belong to `setup --check`, not an installation identity.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from . import auth, config, modelcheck, providers, seats
from .keys.inventory import CHANNEL_TOKENS, mcp_config_path
from .mcp import referenced_env_names


# Endpoint overrides outside ENV_CONFIG_KEYS also affect which account is used.
_ROUTE_ENV = {
    "OLLAMA_HOST", "CEREBRAS_BASE_URL", "AWS_REGION", "AWS_DEFAULT_REGION",
    "CODEX_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_SYSTEM_KEYCHAIN",
    *(f"CONCH_{provider.upper()}_API_BASE" for provider in modelcheck.CLOUD_PROVIDERS),
}
_OPTIONAL_KEYS = {
    "TYPESAFE_API_KEY", "E2B_API_KEY", "COMPOSIO_API_KEY",
    "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", *(row[2] for row in CHANNEL_TOKENS),
}


def _read(path):
    # A dangling link isn't a missing config. Never follow a link to e.g.
    # a vendor's token file, or wait indefinitely on a FIFO.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("Expected a regular Conch configuration file")
        return handle.read()


def _settings(data):
    # Config and env share the same quoted NAME=value grammar, except that
    # config._parse_config_file does not treat `export NAME` as `NAME`.
    text = (data or b"").decode()
    if "export " in text:
        text = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("export "))
    return config.parse_env_lines(text)


class _Snapshot:
    def __init__(self):
        cfg, home_rc = Path(config.get_config_path()), Path.home() / ".conchrc"
        env, manifest = Path(config.get_env_file_path()), Path(config.get_env_manifest_path())
        mcp = mcp_config_path()
        if cfg.parent.is_symlink():
            raise OSError("Conch configuration directory is a symlink")
        self.files = {path: _read(path) for path in (cfg, home_rc, env, manifest, mcp)}
        self.entries = config.parse_env_lines((self.files[env] or b"").decode())
        self.warnings = []
        self.managed = self._mapping(manifest, "keys")
        servers = self._mapping(mcp, "mcpServers")
        self.refs = referenced_env_names(servers)
        self.loaded = config.env_load_state()["from_file"]
        # config.load_config() is intentionally not used: it mutates os.environ,
        # reads the current checkout and can print untrusted project key names.
        settings = _settings(self.files[cfg])
        settings.update(_settings(self.files[home_rc]))
        for name, key in config.ENV_CONFIG_KEYS.items():
            value, _ = self.resolve(name)
            if value is not None:
                settings[key] = value.strip()
        provider = settings.setdefault("provider", config.DEFAULT_CONFIG["provider"]).lower()
        settings["provider"] = provider
        model = (settings.get("custom_model") if provider == "custom"
                 else providers.DEFAULT_CHAT_MODEL_BY_PROVIDER.get(provider))
        settings["chat_model"] = settings.get("chat_model") or settings.get("model") or model or ""
        if not settings.get("ollama_base_url") and not (provider == "ollama" and settings.get("base_url")):
            settings["ollama_base_url"] = self.resolve("OLLAMA_HOST")[0] or "http://localhost:11434"
        self.settings = settings

    def _mapping(self, path, member):
        if self.files[path] is None:
            return {}
        try:
            data = json.loads(self.files[path])
            if isinstance(data, dict) and isinstance(data.get(member), dict):
                return data[member]
        except (ValueError, RecursionError):
            pass
        self.warnings.append(f"Invalid {path.name}: repair the {member} object before upgrading.")
        return {}

    def resolve(self, name):
        """Mirror load_env_file precedence, including *empty* shell exports."""
        current = os.environ.get(name)
        if name in self.entries:
            saved = self.entries[name]
            if name in self.managed:
                return saved, "managed env file"
            if current is None or current == saved or self.loaded.get(name) == current:
                return saved, "hand-written env file"
        return current, "shell export" if current is not None else "unset"

    def names(self):
        names = set(self.entries) | set(self.refs) | _OPTIONAL_KEYS
        names.update(providers.DEFAULT_API_KEY_ENVS.values())
        names.update(value for key, value in self.settings.items() if key.endswith("_env"))
        names.discard("")
        return names

    def credential(self, name):
        value, source = self.resolve(name)
        if not safe_env_name(name):
            return "invalid credential variable name; correct the configuration"
        if not (value or "").strip():
            return f"{name} missing ({source}); run conch keys set {name}"
        notice = ""
        if name in self.entries and os.environ.get(name, value) != self.entries[name] and (
                name in self.managed or source == "shell export"):
            notice = "; stale export ignored" if name in self.managed else "; saved value shadowed"
        elif source == "shell export":
            notice = "; daemon may not see it"
        return f"{name} present ({source}{notice})"


def fingerprint() -> str:
    """Stable SHA-256 identity. An unreadable snapshot must never compare equal."""
    try:
        state = _Snapshot()
    except (OSError, ValueError, RecursionError):
        raise OSError("Cannot safely read Conch configuration and credentials") from None
    digest = hashlib.sha256()
    for path, data in state.files.items():
        digest.update(os.fsencode(path) + b'\0')
        digest.update(hashlib.sha256(data).digest() if data is not None else bytes(32))
    names = state.names() | _ROUTE_ENV | set(config.ENV_CONFIG_KEYS)
    for name in sorted(names):
        value, source = state.resolve(name)
        if value is not None:
            digest.update(json.dumps([name, source, value], ensure_ascii=True).encode())
    return digest.hexdigest()


def safe_env_name(name):
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name)
                and not name.startswith(("sk_", "ghp_", "github_pat_")))


def route_label(provider, model):
    """Do not print arbitrary config strings, URLs, or terminal controls."""
    if provider not in providers.DEFAULT_API_KEY_ENVS and provider != "llamaidx":
        return "unknown provider"
    if not model:
        return f"{provider}/(no model)"
    if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/+\[\]-]{0,159}", model)
            or "://" in model or model.startswith(("sk-", "ghp_", "xox"))):
        return f"{provider}/(redacted)"
    return f"{provider}/{model}"


def route_problem(settings, provider, model):
    """Local routing constraints apply before *any* status or HTTP request."""
    private = settings.get("routing_mode") == "private"
    local = private or config.local_only_enabled(settings) or config.local_only_enabled(settings, provider)
    if local and provider not in ("ollama", "custom"):
        return "blocked by local_only or private routing; choose a local primary with conch setup"
    if provider == "custom":
        base = providers.get_custom_base_url(settings)
        if not base:
            return "missing custom_base_url; configure it with conch setup"
    elif provider == "ollama":
        base = providers.get_ollama_base_url(settings)
        if local and model.lower().endswith((":cloud", "-cloud")):
            return "blocked by local_only; choose a local Ollama model with conch setup"
    elif provider not in providers.DEFAULT_API_KEY_ENVS:
        return "unknown provider; run conch setup"
    else:
        base = ""
    if local and base and not providers.is_local_inference_url(base):
        return "non-local endpoint blocked by local_only or private routing; configure a local endpoint"
    if not model:
        return "missing model; run conch setup"
    return ""


def _routes(settings):
    provider = settings["provider"]
    yield "primary", provider, settings["chat_model"]
    for entry in modelcheck.parse_fallback_models(settings.get("fallback_models", "")):
        other, _, model = entry.partition("/")
        yield "fallback", other.lower(), model
    if settings.get("weak_model"):
        yield "weak (side tasks)", (settings.get("weak_provider") or provider).lower(), settings["weak_model"]
    for key in ("subagent_model", "fanout_model"):
        entry = settings.get(key, "")
        if not entry or entry.lower() in ("auto", "default"):
            continue
        other, slash, model = entry.partition("/")
        if not slash or (other.lower() not in providers.DEFAULT_API_KEY_ENVS and other != "llamaidx"):
            other, model = provider, entry
        yield f"worker ({key})", other.lower(), model
    for key in ("routing_models", "routing_roles"):
        for entry in settings.get(key, "").split(","):
            if not entry.strip():
                continue
            other, _, model = entry.split("=", 1)[-1].strip().partition("/")
            yield f"optional routing ({key})", other.lower(), model


def _daemon(settings):
    from .keys.verify import daemon_view

    view = daemon_view(settings, [], timeout=0.3)
    version = view.get("version")
    if isinstance(version, str) and re.fullmatch(r"v?\d{1,5}(?:\.\d{1,5}){1,3}(?:rc\d{1,4})?", version):
        return f"version {version}"
    state = view.get("state")
    if state == "protocol":
        return "old protocol; restart the daemon"
    return state if state in ("not running", "disabled", "error") else "version unknown"


def report() -> str:
    """Human-readable, offline evidence only. Never attest to a live login."""
    try:
        state = _Snapshot()
    except (OSError, ValueError, RecursionError):
        return ("Access unverified: cannot safely read Conch configuration and credentials. "
                "Check file permissions, symlinks and encoding; retry conch setup --check.")
    settings = state.settings
    private = settings.get("routing_mode") == "private"
    local = private or config.local_only_enabled(settings)
    lines = ["User routes (offline; project overrides excluded)", *state.warnings,
             "  local_only: " + ("on" if local else "off")]
    if config.get_bool(settings, "edge_daemon"):
        lines.append("  edge daemon: " + _daemon(settings))
    used = set()
    for role, provider, model in _routes(settings):
        problem = route_problem(settings, provider, model)
        if provider == "llamaidx":
            detail = "registry not queried; verify with /model"
        elif problem:
            detail = problem
        elif provider in seats.PROVIDERS:
            installed = auth.cli_installed(provider)
            detail = ("CLI installed" if installed else "CLI missing; " + auth.install_hint(provider)[0])
            detail += f"; run conch auth status {provider}"
        else:
            name = providers.api_key_env_for(provider, settings if provider == settings["provider"] else {})
            detail = state.credential(name) if name else "keyless"
            used.add(name)
        lines.append(f"  {role}: {route_label(provider, model)} - {detail}")
    if settings.get("fanout_model", "").lower() == "auto":
        lines.append("  worker (fanout_model): auto; candidates not probed")
    mode = settings.get("routing_mode", "off")
    engine = settings.get("routing_engine", "local")
    if mode in ("custom", "balanced", "economy", "performance") and engine in ("openai", "jev"):
        name = "TYPESAFE_API_KEY" if engine == "jev" else "OPENAI_API_KEY"
        used.add(name)
        policy = ("local classification only" if local or settings["provider"] in seats.PROVIDERS
                  else "local classification if unavailable")
        lines.append(f"  optional routing ({engine}): {state.credential(name)}; {policy}; manual chat unaffected")
    for name in state.refs:
        lines.append(f"  MCP reference: {state.credential(name)}")
    optional = _OPTIONAL_KEYS | set(providers.DEFAULT_API_KEY_ENVS.values())
    # A retained, inactive plugin's *_env setting is not a request for a key.
    fields = {"api_key_env", "e2b_api_key_env", "llamaidx_token_env", *(row[1] for row in CHANNEL_TOKENS)}
    declared = {settings[field] for field in fields if settings.get(field)}
    for name in sorted((optional | declared) - used - set(state.refs) - {""}):
        if name in declared or state.resolve(name)[0]:
            lines.append(f"  optional: {state.credential(name)}")
    lines.append("Authenticated: unverified | Model entitled: unverified | Native tools verified: no (not tested)")
    if not modelcheck.model_check_enabled(settings):
        lines.append("Checks disabled: enable model_check before verification.")
    lines.append("Check the primary: conch setup --check (metadata only); "
                 "conch setup --check --probe (may incur charges). Repair: conch setup.")
    return "\n".join(lines)
