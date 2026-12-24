"""Configuration loading helpers."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union


DEFAULT_CONFIG: Dict[str, str] = {
    "provider": "claude-code",
    "model": "sonnet",
    "chat_model": "sonnet",
    "api_key_env": "",
    "seat_timeout": "120",
    # Agent mode off by default: shell commands require confirmation unless
    # the user opts in with agent_mode=true in the config file.
    "agent_mode": "false",
    # Local providers are isolated from cloud fallback by default. Set false
    # explicitly to permit a configured local session to cross providers.
    "local_only": "auto",
    # Public-IP geolocation is opt-in; startup otherwise makes no such call.
    "detect_location": "false",
    # Per-message token stats line (tokens, cost, tok/s) in interactive
    # chat. On by default; /tks flips it for a session.
    "show_token_stats": "true",
    # /notifications toggles alerts without losing the long-turn threshold.
    # A zero/off threshold also disables them.
    "notifications": "on",
    "notify_after_seconds": "30",
    # Turn-level git checkpoints when cwd is a git repo: mutating turns
    # snapshot the worktree to refs/conch/checkpoints/* (user branch and
    # index untouched). /checkpoint and /undo manage them.
    "git_checkpoints": "true",
    # A session is summarized into memory on /new and exit only when it
    # had this many user turns (or ran a tool); 0/off disables summaries.
    "session_summary_min_turns": "3",
    # Startup model check: every launch probes the configured model before
    # the first call (models-list endpoint, or the tool-call conformance
    # probe for local endpoints) and, when it fails, offers alternatives
    # interactively or walks fallback_models non-interactively. "off"
    # skips the probe. model_check_timeout bounds each probe request.
    "model_check": "on",
    # Ordered, pre-approved "provider/model" entries (comma-separated) a
    # non-interactive run (pipe, cron, conch-ask, conch-edge) may switch
    # to when the configured model fails its startup check. Empty means
    # fail closed instead.
    "fallback_models": "",
}

ENV_CONFIG_KEYS = {
    "CONCH_PROVIDER": "provider",
    "CONCH_MODEL": "model",
    "CONCH_CHAT_MODEL": "chat_model",
    "CONCH_API_KEY_ENV": "api_key_env",
    "CONCH_SEAT_TIMEOUT": "seat_timeout",
    "CONCH_BASE_URL": "base_url",
    "CONCH_OLLAMA_BASE_URL": "ollama_base_url",
    "CONCH_OLLAMA_NUM_CTX": "ollama_num_ctx",
    "CONCH_OLLAMA_CONTEXT_WINDOW": "ollama_context_window",
    "CONCH_OLLAMA_TEMPERATURE": "ollama_temperature",
    "CONCH_OLLAMA_NUM_PREDICT": "ollama_num_predict",
    "CONCH_OLLAMA_KEEP_ALIVE": "ollama_keep_alive",
    "CONCH_OLLAMA_THINK": "ollama_think",
    "CONCH_OLLAMA_TIMEOUT": "ollama_timeout",
    "CONCH_CUSTOM_BASE_URL": "custom_base_url",
    "CONCH_CUSTOM_MODEL": "custom_model",
    "CONCH_CUSTOM_CONTEXT_WINDOW": "custom_context_window",
    "CONCH_CUSTOM_TEMPERATURE": "custom_temperature",
    "CONCH_CUSTOM_MAX_TOKENS": "custom_max_tokens",
    "CONCH_CUSTOM_TIMEOUT": "custom_timeout",
    "CONCH_MAX_OUTPUT_TOKENS": "max_output_tokens",
    "CONCH_LOCAL_ONLY": "local_only",
    "CONCH_DETECT_LOCATION": "detect_location",
    "CONCH_AGENT_MODE": "agent_mode",
    "CONCH_SESSION_SUMMARY_MIN_TURNS": "session_summary_min_turns",
    "CONCH_MODEL_CHECK": "model_check",
    "CONCH_MODEL_DISCOVERY": "model_discovery",
    "CONCH_ROUTING_MODE": "routing_mode",
    "CONCH_ROUTING_ENGINE": "routing_engine",
    "CONCH_ROUTING_MODELS": "routing_models",
    "CONCH_ROUTING_ROLES": "routing_roles",
    "CONCH_OPENAI_API": "openai_api",
    "CONCH_AUTO_VERIFY": "auto_verify",
    "CONCH_VERIFY_IMAGE": "verify_image",
    "CONCH_VERIFY_PYTHON": "verify_python",
    "CONCH_VERIFY_REPAIRS": "verify_repairs",
    "CONCH_MODEL_CHECK_TIMEOUT": "model_check_timeout",
    "CONCH_FALLBACK_MODELS": "fallback_models",
    "CONCH_PERMISSION_MODE": "permission_mode",
    "CONCH_TOOL_PROFILE": "tool_profile",
    "CONCH_SSH_CONTROL_PERSIST": "ssh_control_persist",
    # Edge daemon / mission kernel (Swarm Phase 1). Off by default: the
    # interactive shell keeps its in-process scheduler and never imports
    # the kernel unless this is enabled.
    "CONCH_EDGE_DAEMON": "edge_daemon",
    # Fleet controller (the fleet awakening). Off by default: the shell
    # never imports conch.fleet unless this is enabled.
    "CONCH_FLEET_CONTROLLER": "fleet_controller",
    # llama-idx inference registry (discovery only). Unset = feature off,
    # zero new startup traffic. llamaidx_token_env names the env var
    # holding the registry's read token (read_auth registries) — the
    # token itself is never a config value.
    "CONCH_LLAMAIDX_URL": "llamaidx_url",
    "CONCH_LLAMAIDX_TOKEN_ENV": "llamaidx_token_env",
}


def _parse_config_file(path: Path) -> Dict[str, str]:
    data: Dict[str, str] = {}
    if not path.exists():
        return data
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip().strip("'\"")
    return data


def get_config_path() -> str:
    """Path to the primary Conch config file (may not exist yet)."""
    config_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "conch"
    return str(config_dir / "config")


def display_path(path: str) -> str:
    """*path* with the home directory abbreviated to ``~``. Display only:
    never write the result to a file or pass it to the filesystem."""
    home = str(Path.home())
    if path == home or path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def get_env_file_path() -> str:
    """Path to the conch-owned API key file (may not exist yet).

    ``~/.config/conch/env`` holds ``KEY=value`` lines (0600) that
    :func:`load_config` mirrors into the process environment — the
    canonical home for every credential conch uses, written by
    ``conch keys set`` / ``conch keys rotate`` and by first-run
    onboarding. Because conch itself loads it, daemons and
    launchd/systemd services see the keys without shell-profile
    exports.

    Precedence (see :func:`load_env_file`): a key *conch wrote* through
    ``conch keys`` (recorded in the manifest next to the file) is
    authoritative and overrides an inherited shell export of the same
    name — it was verified live when it was saved, and a lingering
    ``export`` in a profile is the classic stale-key trap after a
    rotation. A line someone added to the file by hand keeps the older
    rule: a variable already in the real environment wins.
    """
    config_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "conch"
    return str(config_dir / "env")


ENV_MANIFEST_NAME = "env.manifest.json"


def get_env_manifest_path() -> str:
    """Sidecar of the env file recording which names conch manages,
    their fingerprints (never values), when they were saved, and the
    last live verification. 0600 like the env file."""
    return str(Path(get_env_file_path()).parent / ENV_MANIFEST_NAME)


def key_fingerprint(value: str, length: int = 8) -> str:
    """Irreversible, loggable reference to a secret: ``sha256:`` plus
    the first *length* hex digits of its digest. Never the bytes."""
    import hashlib

    if not value:
        return "-"
    return "sha256:" + hashlib.sha256(
        str(value).encode("utf-8")
    ).hexdigest()[:length]


def parse_env_lines(text: str) -> Dict[str, str]:
    """``NAME=value`` entries of an env file body (``export`` prefix
    and surrounding quotes tolerated; comments and blanks skipped).
    Later duplicates win, like a shell would apply them."""
    entries: Dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key:
            entries[key] = value
    return entries


def read_env_file() -> Dict[str, str]:
    """Entries of the env file without touching ``os.environ``
    (``{}`` when the file is missing or unreadable)."""
    try:
        return parse_env_lines(Path(get_env_file_path()).read_text())
    except OSError:
        return {}


def read_env_manifest() -> Dict[str, object]:
    """The manifest as a dict (``{"version": 1, "keys": {}, "checks": {}}``
    when absent or unreadable — a damaged manifest only means no key
    counts as conch-managed, never a crash)."""
    try:
        import json

        data = json.loads(Path(get_env_manifest_path()).read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("version", 1)
    keys = data.get("keys")
    data["keys"] = keys if isinstance(keys, dict) else {}
    checks = data.get("checks")
    data["checks"] = checks if isinstance(checks, dict) else {}
    return data


def _write_env_manifest(data: Dict[str, object]) -> None:
    import json

    _write_private_file(
        Path(get_env_manifest_path()),
        json.dumps(data, indent=2, sort_keys=True) + "\n",
    )


def managed_key_names() -> set:
    """Names the env file holds *and* conch recorded as its own."""
    return set(read_env_manifest()["keys"]) & set(read_env_file())


def record_managed_keys(updates: Dict[str, str], *, set_by: str = "conch keys",
                        verified: str = "") -> None:
    """Mark *updates* (name → value) as conch-managed: fingerprint, time,
    writer, and (when the caller verified live before saving) the
    verification outcome. Values never reach the manifest."""
    import time

    data = read_env_manifest()
    now = time.time()
    for name, value in updates.items():
        entry = {
            "fingerprint": key_fingerprint(value, 16),
            "set_at": now,
            "set_by": set_by,
        }
        if verified:
            entry["verified_at"] = now
            entry["verified"] = verified
        data["keys"][name] = entry
    _write_env_manifest(data)


def record_key_check(name: str, value: str, status: str, detail: str = "") -> None:
    """Remember the outcome of a live check for *name* (any source) so
    ``conch keys list`` can show "last verified" — keyed by fingerprint,
    so a rotated value never inherits the old verdict."""
    import time

    data = read_env_manifest()
    data["checks"][name] = {
        "fingerprint": key_fingerprint(value, 16),
        "at": time.time(),
        "status": status,
        "detail": str(detail)[:200],
    }
    managed = data["keys"].get(name)
    if isinstance(managed, dict) and managed.get("fingerprint") == key_fingerprint(value, 16):
        managed["verified_at"] = data["checks"][name]["at"]
        managed["verified"] = status
    _write_env_manifest(data)


def forget_managed_key(name: str) -> None:
    data = read_env_manifest()
    changed = bool(data["keys"].pop(name, None)) | bool(data["checks"].pop(name, None))
    if changed:
        _write_env_manifest(data)


# What the last load_env_file() did, by name: the values it mirrored from
# the file (so a later reload can tell "the file changed" from "the user
# exported something else"), managed names that overrode an inherited
# export, and unmanaged file entries shadowed by the inherited environment.
_ENV_LOAD_STATE: Dict[str, object] = {
    "from_file": {},
    "overrode": [],
    "shadowed": [],
}


def env_load_state() -> Dict[str, object]:
    """Snapshot of the last env-file load: ``overrode`` (managed names
    that replaced an inherited export), ``shadowed`` (unmanaged file
    entries the inherited environment won over), ``from_file`` (names
    whose value in ``os.environ`` came from the file)."""
    return {
        "from_file": dict(_ENV_LOAD_STATE["from_file"]),
        "overrode": list(_ENV_LOAD_STATE["overrode"]),
        "shadowed": list(_ENV_LOAD_STATE["shadowed"]),
    }


def load_env_file() -> List[str]:
    """Mirror the env file into ``os.environ``; return the names whose
    effective value changed.

    Rules, per ``NAME=value`` line:

    * not in the environment → set;
    * in the environment with the same value → nothing;
    * conch-managed (written through ``conch keys``/onboarding, see
      :func:`record_managed_keys`) → the file wins: the inherited value
      is replaced (recorded in ``env_load_state()["overrode"]``);
    * the environment still holds the value a *previous* load took from
      the file → the file changed since (a rotation): take the new value;
    * otherwise (hand-added line, different inherited export) → the
      environment wins (recorded in ``env_load_state()["shadowed"]``).

    Safe to call repeatedly; :func:`reload_env_file` is the explicit
    "re-read now" entry point for hot reloads.
    """
    entries = read_env_file()
    if not entries:
        return []
    managed = set(read_env_manifest()["keys"])
    from_file: Dict[str, str] = _ENV_LOAD_STATE["from_file"]  # type: ignore[assignment]
    overrode: List[str] = []
    shadowed: List[str] = []
    changed: List[str] = []
    for key, value in entries.items():
        current = os.environ.get(key)
        if current is None:
            os.environ[key] = value
            from_file[key] = value
            changed.append(key)
        elif current == value:
            from_file[key] = value
        elif key in managed:
            os.environ[key] = value
            from_file[key] = value
            overrode.append(key)
            changed.append(key)
        elif from_file.get(key) == current:
            os.environ[key] = value
            from_file[key] = value
            changed.append(key)
        else:
            shadowed.append(key)
    _ENV_LOAD_STATE["overrode"] = overrode
    _ENV_LOAD_STATE["shadowed"] = shadowed
    return changed


def reload_env_file() -> List[str]:
    """Re-read the env file now (after ``conch keys set``, on ``/reload``,
    on an auth failure, on SIGHUP in the daemon) and return the names
    whose effective value changed. Names removed from the file are left
    in the environment untouched — a running process never loses a key
    it was started with."""
    return load_env_file()


def _write_private_file(path: Path, text: Union[str, bytes], *,
                        mode: int = 0o600) -> None:
    """Write text or bytes atomically, privately by default (0700 parent).

    A same-directory temp file, fsync, then rename prevents truncation.
    Rollback may supply the original mode; the temp stays 0600 while
    writing, and its final permissions are installed before replacement.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    import tempfile

    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb" if isinstance(text, bytes) else "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(str(tmp), mode)
        os.replace(str(tmp), str(path))
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise
    try:
        os.chmod(str(path), mode)
    except OSError:
        pass


def set_config_values(updates: Dict[str, str], header: str = "") -> str:
    """Set ``key = value`` lines in the primary config file, in place.

    Existing assignments to the same key are replaced (first occurrence
    updated, duplicates dropped); new keys are appended. The file is
    created 0600 when missing — with *header* as its leading comment —
    and existing content, comments, and ordering are otherwise
    preserved. Returns the config path.
    """
    path = Path(get_config_path())
    if path.is_symlink():
        raise OSError("Refusing to replace a symlinked Conch config")
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        lines = [header.rstrip()] if header else []
    remaining = dict(updates)
    output = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                output.append(f"{key} = {remaining.pop(key)}")
                continue
            if key in updates:
                continue  # duplicate assignment of an updated key
        output.append(line)
    for key, value in remaining.items():
        output.append(f"{key} = {value}")
    _write_private_file(path, "\n".join(output).rstrip("\n") + "\n")
    return str(path)


ENV_FILE_HEADER = (
    "# Conch credentials — loaded into the environment by conch itself"
    " (shell, conch-ask,\n"
    "# the edge daemon, workers, MCP server launches). Keep this file"
    " 0600.\n"
    "# Manage it with `conch keys` (list / check / set / rotate); keys"
    " saved that way are\n"
    "# authoritative over shell exports of the same name."
)


def _env_line_key(line: str) -> str:
    """The NAME of a ``NAME=…`` / ``export NAME=…`` line ("" otherwise)."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return ""
    if stripped.startswith("export "):
        stripped = stripped[len("export "):]
    return stripped.split("=", 1)[0].strip()


def set_env_values(updates: Dict[str, str], *, set_by: str = "conch keys",
                   verified: str = "", managed: bool = True) -> str:
    """Set ``KEY=value`` lines in the 0600 env file (see
    :func:`get_env_file_path`), mark them conch-managed in the manifest,
    and mirror them into ``os.environ`` so the running process sees
    them immediately. Returns the env path.

    Existing assignments are replaced in place (an ``export`` prefix is
    preserved; duplicates dropped); comments and other lines are kept
    byte-for-byte; new keys are appended. The write is atomic.

    Values are secrets: callers must never echo them, and this function
    never logs them.
    """
    path = Path(get_env_file_path())
    manifest = Path(get_env_manifest_path())
    if path.is_symlink() or manifest.is_symlink() or path.parent.is_symlink():
        raise OSError("Refusing to replace linked credential files")
    if any(not key or "=" in key or any(c in key + value for c in "\r\n\0") for key, value in updates.items()):
        raise ValueError("Invalid environment variable name or multiline credential")
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        lines = ENV_FILE_HEADER.splitlines()
    remaining = dict(updates)
    output = []
    for line in lines:
        key = _env_line_key(line)
        if key and key in remaining:
            prefix = "export " if line.strip().startswith("export ") else ""
            output.append(f"{prefix}{key}={remaining.pop(key)}")
            continue
        if key and key in updates:
            continue  # duplicate assignment of an updated key
        output.append(line)
    for key, value in remaining.items():
        output.append(f"{key}={value}")
    if managed:
        import json

        # Write the non-secret side first: a full disk or unwritable manifest
        # must never replace a working key with a shadowed one.
        try:
            previous = manifest.read_bytes()
        except FileNotFoundError:
            previous = None
        if previous is not None:
            try:
                data = json.loads(previous)
            except ValueError:
                raise OSError("Repair env.manifest.json before changing credentials") from None
            if not isinstance(data, dict) or not isinstance(data.get("keys", {}), dict):
                raise OSError("Repair env.manifest.json before changing credentials")
        record_managed_keys(updates, set_by=set_by, verified=verified)
    try:
        _write_private_file(path, "\n".join(output).rstrip("\n") + "\n")
    except BaseException:
        if managed:
            if previous is None:
                manifest.unlink(missing_ok=True)
            else:
                _write_private_file(manifest, previous)
        raise
    for key, value in updates.items():
        os.environ[key] = value
        _ENV_LOAD_STATE["from_file"][key] = value  # type: ignore[index]
    return str(path)


def remove_env_values(names) -> List[str]:
    """Drop ``NAME=…`` lines for *names* from the env file (comments and
    other lines untouched, atomic rewrite) and forget them in the
    manifest. The running process keeps its environment. Returns the
    names that were actually present."""
    path = Path(get_env_file_path())
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return []
    wanted = {str(name) for name in names}
    removed: List[str] = []
    output = []
    for line in lines:
        key = _env_line_key(line)
        if key and key in wanted:
            if key not in removed:
                removed.append(key)
            continue
        output.append(line)
    if removed:
        _write_private_file(path, "\n".join(output).rstrip("\n") + "\n")
        for name in removed:
            forget_managed_key(name)
            _ENV_LOAD_STATE["from_file"].pop(name, None)  # type: ignore[union-attr]
    return removed


def resolve_editor(config: Optional[Dict[str, str]] = None) -> str:
    """Editor precedence: config ``editor``, then $VISUAL, then $EDITOR,
    then nano when installed, else vi.

    The value is a command string and may carry arguments
    (``editor = code --wait``); callers shlex-split it before appending
    the file path. One helper for every editor-backed surface (/notes
    now, /edit when the multiline branch merges) so the ``editor`` key
    always means the same thing. The nano floor is deliberate: on a
    machine with neither variable set, a modeless editor is a friendlier
    default than vi — set ``editor = vi`` to pin vi.
    """
    candidates = (
        (config or {}).get("editor"),
        os.environ.get("VISUAL"),
        os.environ.get("EDITOR"),
    )
    for candidate in candidates:
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    if shutil.which("nano"):
        return "nano"
    return "vi"


# ---------------------------------------------------------------------------
# Project-level context and config (plan 1.8)
# ---------------------------------------------------------------------------

# Instruction files collected at every directory from the git root down to
# cwd, in this precedence order within a directory. Conch's own file comes
# first; other agents' conventions follow, so a repo that only carries
# CLAUDE.md, Copilot or Cursor rules still gets its guidance read.
PROJECT_CONTEXT_FILES = (
    "CONCH.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".claude/CLAUDE.md",
    ".github/copilot-instructions.md",
    ".cursorrules",
)
# Cursor rule directory, read after the files above at each level. Only
# rules with ``alwaysApply: true`` (or no frontmatter at all) load.
PROJECT_CURSOR_RULES_DIR = ".cursor/rules"
# Budget floor so project instructions can't swamp a small local model
# (~1.5k tokens); large-window models get up to the ceiling.
PROJECT_CONTEXT_MAX_CHARS = 6000
PROJECT_CONTEXT_CEILING_CHARS = 24000
# Share of the context window (~4 chars/token) the budget scales with:
# 3% of a 200k-token window is the 24k-char ceiling.
PROJECT_CONTEXT_WINDOW_SHARE = 0.03
# A file cut to fewer chars than this is dropped instead of kept as a stub.
_PROJECT_CONTEXT_MIN_PARTIAL = 200


def _find_upwards(filenames, start_dir: str = "") -> Optional[Path]:
    """Return the first existing file among *filenames*, walking from
    *start_dir* (default cwd) up to the git root (inclusive) or fs root."""
    current = Path(start_dir or os.getcwd()).resolve()
    while True:
        for filename in filenames:
            candidate = current / filename
            if candidate.is_file():
                return candidate
        if (current / ".git").exists() or current.parent == current:
            return None
        current = current.parent


def find_project_rc(start_dir: str = "") -> Optional[Path]:
    """Nearest per-project .conchrc between cwd and the git root."""
    return _find_upwards((".conchrc",), start_dir)


def project_context_budget(context_window: int = 0) -> int:
    """Char budget for project instructions given a context window (tokens).

    PROJECT_CONTEXT_MAX_CHARS is the floor (small local windows); the
    budget grows with the window up to PROJECT_CONTEXT_CEILING_CHARS.
    """
    try:
        window = int(context_window or 0)
    except (TypeError, ValueError):
        window = 0
    scaled = int(window * 4 * PROJECT_CONTEXT_WINDOW_SHARE)
    return max(PROJECT_CONTEXT_MAX_CHARS, min(PROJECT_CONTEXT_CEILING_CHARS, scaled))


def _project_dirs(start_dir: str = "") -> List[Path]:
    """Directories from the git root down to *start_dir*, root first.

    Outside a git repository only *start_dir* itself is searched, so a
    stray CLAUDE.md in $HOME never leaks into unrelated sessions.
    """
    start = Path(start_dir or os.getcwd()).resolve()
    chain = [start]
    current = start
    while True:
        if (current / ".git").exists():
            return list(reversed(chain))
        if current.parent == current:
            return [start]
        current = current.parent
        chain.append(current)


def _split_mdc_frontmatter(text: str):
    """(frontmatter dict or None, body) for a Cursor ``.mdc`` rule."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            meta = {}
            for line in lines[1:index]:
                key, sep, value = line.partition(":")
                if sep:
                    meta[key.strip().lower()] = value.strip().strip("\"'")
            return meta, "\n".join(lines[index + 1:])
    return None, text


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def _cursor_rules(directory: Path) -> List[tuple]:
    """(path, body) for the always-applied Cursor rules in *directory*."""
    rules_dir = directory / PROJECT_CURSOR_RULES_DIR
    try:
        if not rules_dir.is_dir():
            return []
        candidates = sorted(rules_dir.glob("*.mdc"))
    except OSError:
        return []
    found = []
    for path in candidates:
        text = _read_text(path)
        if text is None:
            continue
        meta, body = _split_mdc_frontmatter(text)
        if meta is not None and meta.get("alwaysapply", "").lower() != "true":
            continue
        found.append((path, body))
    return found


def discover_project_instructions(start_dir: str = "") -> List[tuple]:
    """Ordered ``(label, path, text)`` for every project instruction file.

    Walks from the git root (or *start_dir* outside a repo) down to
    *start_dir*. Within a directory PROJECT_CONTEXT_FILES order applies,
    then always-applied ``.cursor/rules/*.mdc`` in name order. Files are
    deduplicated by real path (AGENTS.md is often a symlink to CLAUDE.md)
    and by content hash. Labels are paths relative to the walk's root.
    """
    dirs = _project_dirs(start_dir)
    base = dirs[0]
    seen_paths = set()
    seen_hashes = set()
    entries = []

    def _add(path: Path, text: str) -> None:
        real = os.path.realpath(path)
        if real in seen_paths:
            return
        seen_paths.add(real)
        text = text.strip()
        if not text:
            return
        digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        if digest in seen_hashes:
            return
        seen_hashes.add(digest)
        # A symlinked file (AGENTS.md -> CLAUDE.md) is labelled with the
        # file it points at when that lives inside the project.
        label = None
        for candidate in (Path(real), path):
            try:
                label = candidate.relative_to(base).as_posix()
                break
            except ValueError:
                continue
        if label is None:
            label = str(path)
        entries.append((label, path, text))

    for directory in dirs:
        for filename in PROJECT_CONTEXT_FILES:
            path = directory / filename
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            text = _read_text(path)
            if text is not None:
                _add(path, text)
        for path, body in _cursor_rules(directory):
            _add(path, body)
    return entries


def render_project_instructions(entries, budget: int = PROJECT_CONTEXT_MAX_CHARS) -> tuple:
    """``(prompt text, loaded labels)`` for *entries* within *budget* chars.

    Root-first order is kept so deeper, more specific files come later.
    Once the budget runs out the rest is cut, with a visible note saying
    how much was left out; labels list only files that made it in.
    """
    blocks = []
    loaded = []
    remaining = max(0, int(budget))
    omitted = 0
    for label, _path, text in entries:
        block = f"--- {label} ---\n{text}"
        if len(block) <= remaining:
            blocks.append(block)
            loaded.append(label)
            remaining -= len(block) + 2
            continue
        if remaining >= _PROJECT_CONTEXT_MIN_PARTIAL:
            blocks.append(block[:remaining].rstrip())
            loaded.append(f"{label} (truncated)")
            omitted += len(block) - remaining
        else:
            omitted += len(block)
        remaining = 0
    if not blocks:
        return "", []
    body = (
        "Project instructions (from the repository's instruction files, "
        "root first; deeper files are more specific):\n" + "\n\n".join(blocks)
    )
    if omitted:
        body += (
            f"\n... [project instructions truncated: {omitted:,} more chars "
            "not loaded; read the files directly if needed]"
        )
    return body, loaded


def load_project_context(start_dir: str = "", budget: int = PROJECT_CONTEXT_MAX_CHARS) -> str:
    """Merged project instruction files, capped at *budget* chars.

    These are persistent project instructions that live outside compactable
    history (the CLAUDE.md pattern); injected into the system prompt.
    """
    text, _loaded = render_project_instructions(
        discover_project_instructions(start_dir), budget
    )
    return text


# Session snapshot: the system prompt must stay byte-stable across turns
# (provider prompt caching keys on the prefix), so the files are read once
# per directory per process. Rendering is keyed by budget too, so a model
# switch that changes the budget re-renders from the same snapshot.
_PROJECT_CONTEXT_ENTRIES: Dict[str, list] = {}
_PROJECT_CONTEXT_RENDERED: Dict[tuple, tuple] = {}
_PROJECT_CONTEXT_LOADED: List[str] = []


def session_project_context(budget: int = PROJECT_CONTEXT_MAX_CHARS, start_dir: str = "") -> str:
    """Session-stable project instructions for the system prompt."""
    directory = str(Path(start_dir or os.getcwd()).resolve())
    entries = _PROJECT_CONTEXT_ENTRIES.get(directory)
    if entries is None:
        entries = discover_project_instructions(directory)
        _PROJECT_CONTEXT_ENTRIES[directory] = entries
    key = (directory, int(budget))
    rendered = _PROJECT_CONTEXT_RENDERED.get(key)
    if rendered is None:
        rendered = render_project_instructions(entries, budget)
        _PROJECT_CONTEXT_RENDERED[key] = rendered
    _PROJECT_CONTEXT_LOADED[:] = rendered[1]
    return rendered[0]


def loaded_project_instruction_files() -> List[str]:
    """Labels of the instruction files in the current system prompt."""
    return list(_PROJECT_CONTEXT_LOADED)


def reset_project_context_cache() -> None:
    """Forget the session snapshot (tests; a fresh process re-reads)."""
    _PROJECT_CONTEXT_ENTRIES.clear()
    _PROJECT_CONTEXT_RENDERED.clear()
    del _PROJECT_CONTEXT_LOADED[:]


# A per-project .conchrc arrives with the repository, so it is untrusted:
# cloning a repo and running conch in it must not let the repo run
# commands (hooks, post_edit_check, editor), widen permissions
# (permission_mode, allow_prefixes), or redirect traffic and credentials
# (*_base_url, api_key_env, *_token_env, fallback routes, sandboxes).
# Only these keys, which change model choice, limits and display, apply
# from a project file; everything else must live in the user's own config.
PROJECT_RC_ALLOWED_KEYS = frozenset({
    "provider", "model", "chat_model", "subagent_model", "weak_model",
    "weak_provider", "fanout_model", "model_effort", "model_context",
    "tool_profile", "show_token_stats", "infobar", "colorscheme",
    "multiline_paste", "git_checkpoints", "repo_map",
    "session_summary_min_turns", "max_output_tokens",
    "max_parallel_tool_calls", "max_identical_tool_batches",
    "turn_token_budget", "child_token_budget", "max_delegation_depth",
    "max_fan_out", "fanout_concurrency",
    "ollama_context_window", "ollama_num_ctx", "ollama_num_predict",
    "ollama_think", "ollama_keep_alive",
    "custom_context_window", "custom_max_tokens",
    "anthropic_prompt_cache", "http_keepalive",
})

_warned_project_rc: set = set()


def _filter_project_rc(values: Dict[str, str]) -> Tuple[Dict[str, str], List[str]]:
    """Split a project .conchrc into (applied, ignored-key names)."""
    allowed = {k: v for k, v in values.items() if k in PROJECT_RC_ALLOWED_KEYS}
    ignored = sorted(k for k in values if k not in PROJECT_RC_ALLOWED_KEYS)
    return allowed, ignored


def _warn_ignored_project_keys(path: Path, ignored: List[str]) -> None:
    if not ignored:
        return
    marker = (str(path), tuple(ignored))
    if marker in _warned_project_rc:
        return
    _warned_project_rc.add(marker)
    print(
        f"conch: ignored {len(ignored)} setting(s) from project {path}: "
        f"{', '.join(ignored)}. A project .conchrc may only choose models, "
        "limits and display; put these in ~/.config/conch/config if you "
        "trust them.",
        file=sys.stderr,
    )


def load_config(*, include_project: bool = True) -> Dict[str, str]:
    """Load config from the standard Conch locations.

    Precedence (last wins): defaults < ~/.config/conch/config < ~/.conchrc
    < per-project .conchrc (nearest file between cwd and the git root).

    The conch-owned key file (~/.config/conch/env) is mirrored into the
    environment first, so ``api_key_env`` lookups see onboarding-written
    keys everywhere — shell, one-shots, daemons — without profile edits.
    """
    load_env_file()
    config = dict(DEFAULT_CONFIG)
    explicit: Dict[str, str] = {}
    config_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "conch"
    paths = [config_dir / "config", Path.home() / ".conchrc"]
    for path in paths:
        explicit.update(_parse_config_file(path))
    project_rc = find_project_rc() if include_project else None
    if project_rc is not None and project_rc != (Path.home() / ".conchrc"):
        allowed, ignored = _filter_project_rc(_parse_config_file(project_rc))
        # A repository cannot opt into a trusted plugin's billing/context
        # boundary, or select a different model behind a user's plugin pin.
        user_provider = os.environ.get("CONCH_PROVIDER", explicit.get("provider", ""))
        plugin_route = user_provider.strip().lower().startswith("plugin:")
        for key in ("provider", "model", "chat_model", "weak_provider", "weak_model",
                    "fanout_model", "subagent_model", "colorscheme"):
            if key in allowed and ("plugin:" in allowed[key].lower() or
                                   (plugin_route and key != "colorscheme")):
                ignored.append(key)
                del allowed[key]
        explicit.update(allowed)
        _warn_ignored_project_keys(project_rc, ignored)
    from itertools import chain

    from .plugins import extensions, load_builtin_plugins

    load_builtin_plugins()
    for env_name, key in chain(ENV_CONFIG_KEYS.items(), extensions("config_env")):
        if env_name in os.environ:
            explicit[key] = os.environ[env_name].strip()
    config.update(explicit)

    provider = config.get("provider", DEFAULT_CONFIG["provider"]).lower()
    config["provider"] = provider
    provider_defaults = {
        "claude-code": ("", "sonnet"),
        "codex": ("", "default"),
        "cerebras": ("CEREBRAS_API_KEY", "gpt-oss-120b"),
        "bedrock": ("AWS_BEARER_TOKEN_BEDROCK", "moonshotai.kimi-k2.5"),
        "openrouter": ("OPENROUTER_API_KEY", "moonshotai/kimi-k3"),
        "openai": ("OPENAI_API_KEY", "gpt-4o-mini"),
        "anthropic": ("ANTHROPIC_API_KEY", "claude-sonnet-5"),
        "ollama": ("", "llama3.3"),
    }
    if provider in provider_defaults:
        default_key_env, default_model = provider_defaults[provider]
        if "api_key_env" not in explicit:
            config["api_key_env"] = default_key_env
        if "model" not in explicit or not config.get("model"):
            config["model"] = default_model
        if "chat_model" not in explicit or not config.get("chat_model"):
            config["chat_model"] = config["model"]
    if provider in ("claude-code", "codex"):
        config["api_key_env"] = ""

    if provider == "ollama":
        # base_url is shared across providers; remember it as the Ollama
        # endpoint so it survives provider switches and fallbacks.
        if config.get("base_url") and not config.get("ollama_base_url"):
            config["ollama_base_url"] = config["base_url"]
    elif provider == "custom":
        # Custom OpenAI-compatible endpoint (plan 2.4): vLLM, LM Studio, etc.
        # Keyless unless the user names a variable: the Anthropic default
        # from DEFAULT_CONFIG must not leak through (setdefault would keep
        # it, and /status would then claim api_key_env=ANTHROPIC_API_KEY).
        if "api_key_env" not in explicit:
            config["api_key_env"] = ""
        if config.get("base_url") and not config.get("custom_base_url"):
            config["custom_base_url"] = config["base_url"]
        model = (config.get("model") or "").strip()
        if "model" not in explicit or not model:
            # model inherited from defaults → the endpoint's custom_model wins
            model = (config.get("custom_model") or "").strip()
        config["model"] = model
        config["custom_model"] = (config.get("custom_model") or "").strip() or model
        # chat_model follows the endpoint's model unless explicitly set.
        if "chat_model" not in explicit or not config.get("chat_model"):
            config["chat_model"] = model
    elif provider.startswith("plugin:"):
        config["api_key_env"] = ""
        config["model"] = explicit.get("model", "")
        config["chat_model"] = explicit.get("chat_model") or config["model"]
    elif provider not in provider_defaults:
        config.setdefault("api_key_env", "")
        config.setdefault("model", "sonnet")
        config.setdefault("chat_model", config["model"])
    return config


def get_bool(cfg: dict, key: str, default: bool = False) -> bool:
    return str(cfg.get(key, str(default))).lower() in ("true", "1", "yes", "on")


def local_only_enabled(cfg: dict, provider: str = "") -> bool:
    value = str((cfg or {}).get("local_only", "auto")).strip().lower()
    if value == "auto":
        return (provider or (cfg or {}).get("provider", "")).lower() in (
            "ollama",
            "custom",
        )
    return value in ("true", "1", "yes", "on")


def get_int(cfg: dict, key: str, default: int = 0) -> int:
    try:
        return int(cfg.get(key, default))
    except (TypeError, ValueError):
        return default

