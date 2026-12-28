"""Tool filtering and built-in tool clients."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat as _stat
import subprocess
import threading
import time
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


MAX_GROUP_TOOLS = 200
MAX_ACTIVE_TOOLS = 300
PINNED_TOOL_NAMES = {
    # Keep the always-on schema budget deliberately small. Everything else is
    # routed by relevance and can still be pinned explicitly by a profile.
    "local_shell",
    "interactive_terminal",
    "ssh_remote",
    "manage_tools",
    "todo_list",
    "delegate_task",
    "fan_out",
    "code_intel",
    "read_result",
    "skill_manage",
    "conch_introspect",
    # Changing its own settings when asked must work on local models too,
    # whose default (minimal) profile offers only this pinned core.
    "conch_config",
    "read_file",
    "edit_file",
    "write_file",
    # Read-only search: cheaper and safer than grep/find through the shell.
    "grep",
    "glob",
    "web_fetch",
}

TOOL_PREFS_PATH = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "conch" / "tool_prefs.json"

# ---------------------------------------------------------------------------
# Permission model (plan 2.1): graded modes + prefix allowlists + a
# destructive-command check that prompts even in agent mode.
#
# Swarm Phase 0: agent/permission mode is per-session state (PermissionState)
# instead of module globals. The module-level set/get helpers operate on the
# process-default instance, so the interactive CLI and existing callers keep
# their exact behavior, while concurrent sessions (scheduled, remote,
# delegated, future controller work) own private instances via AgentSession.
# ---------------------------------------------------------------------------

PERMISSION_MODES = ("prompt_all", "safe_auto", "accept_edits", "yolo")

#: Modes that auto-approve plain read-only shell commands
#: (:func:`is_safe_command`) and web fetches. ``accept_edits`` is safe_auto
#: plus auto-applied file edits inside the repository (see
#: ``FileToolsClient._approve_change``); other shell commands still ask.
SAFE_AUTO_MODES = frozenset({"safe_auto", "accept_edits"})

#: Short labels for the status bar and /permissions.
PERMISSION_MODE_LABELS = {
    "prompt_all": "ask first",
    "safe_auto": "safe auto",
    "accept_edits": "accept edits",
    "yolo": "AUTO-EXECUTE",
}

PERMISSION_MODE_DESCRIPTIONS = {
    "prompt_all": "every shell command and file change asks first",
    "safe_auto": "read-only shell commands run; everything else asks",
    "accept_edits": (
        "file edits inside this repository apply without asking (diff "
        "shown); read-only shell commands run; other commands, edits "
        "outside the repository and guarded paths ask"
    ),
    "yolo": "everything auto-executes (destructive commands still ask)",
}


def normalize_permission_mode(mode: str) -> str:
    """Canonical spelling of *mode* (``accept-edits`` -> ``accept_edits``),
    or "" when it is not a permission mode."""
    normalized = (mode or "").strip().lower().replace("-", "_")
    return normalized if normalized in PERMISSION_MODES else ""


class PermissionState:
    """Agent/permission mode owned by one session."""

    __slots__ = ("_agent_mode", "_permission_mode", "_task_commands", "_task_files")

    def __init__(self, agent_mode: bool = False,
                 permission_mode: str = "prompt_all"):
        self._agent_mode = bool(agent_mode)
        self._permission_mode = "prompt_all"
        self.set_permission_mode(permission_mode)
        self.begin_task()

    def begin_task(self) -> None:
        """Start a new foreground request. Synchronous delegates share these
        sets; replacing them also retires any outstanding prompt's grants."""
        self._task_commands: Set[Tuple[str, str, str]] = set()
        self._task_files: Set[Tuple[str, str]] = set()

    def set_agent_mode(self, enabled: bool):
        self._agent_mode = bool(enabled)

    def get_agent_mode(self) -> bool:
        return self._agent_mode

    def set_permission_mode(self, mode: str):
        normalized = normalize_permission_mode(mode)
        if normalized:
            self._permission_mode = normalized

    def get_permission_mode(self) -> str:
        """Effective mode: agent mode (from /agent, A, or config) means yolo."""
        if self._agent_mode:
            return "yolo"
        return self._permission_mode


_DEFAULT_PERMISSIONS = PermissionState()


def default_permissions() -> PermissionState:
    """The process-default permission state used by the interactive CLI."""
    return _DEFAULT_PERMISSIONS


def set_agent_mode(enabled: bool):
    _DEFAULT_PERMISSIONS.set_agent_mode(enabled)


def get_agent_mode() -> bool:
    return _DEFAULT_PERMISSIONS.get_agent_mode()


def set_permission_mode(mode: str):
    _DEFAULT_PERMISSIONS.set_permission_mode(mode)


def get_permission_mode() -> str:
    """Effective mode of the process-default session."""
    return _DEFAULT_PERMISSIONS.get_permission_mode()


# Read-only commands auto-approved in safe_auto mode. Matched against the
# whole command only when it contains no shell chaining/substitution, so a
# safe prefix can't smuggle a second command.
SAFE_COMMAND_PREFIXES = (
    "ls", "pwd", "cat", "head", "tail", "wc", "echo", "date", "cal",
    "whoami", "id", "uname", "hostname", "uptime", "df", "du", "stat",
    "file", "which", "whereis", "printenv", "ps", "tree", "grep", "rg",
    "find", "fd",
    "git status", "git log", "git diff", "git show", "git branch",
    "git remote", "git stash list",
)

REMOTE_SAFE_COMMAND_PREFIXES = (
    "ls",
    "pwd",
    "cat",
    "head",
    "tail",
    "wc",
    "echo",
    "date",
    "cal",
    "whoami",
    "id",
    "uname",
    "hostname",
    "uptime",
    "df",
    "du",
    "stat",
    "printenv",
    "ps",
    "grep",
)

_SHELL_CHAIN_RE = re.compile(r"[;&|`><$\r\n]")

# One shell "segment": no newline, pipe, `;` or `&` — so an option is only
# tied to the command it actually belongs to (`find … -delete`, not
# `find … | xargs rm -delete-me`).
_SEG = r"[^\n|;&]*"
# A pipe into a shell interpreter, optionally via sudo: `| sh`, `| bash -s`,
# `| sudo -E bash`. `\b` keeps `shasum`, `shuf` and friends out.
_SHELL_WORD = r"(?:ba|z|da|k|fi|)sh\b"
_SUDO = r"(?:sudo\s+(?:-\S+\s+)*)?"

_DESTRUCTIVE_PATTERNS = [re.compile(p, re.IGNORECASE) for p in (
    # `(?<!-)` keeps option spellings such as `docker run --rm` out.
    r"(?<!-)\brm\b", r"(?<!-)\brmdir\b", r"\bmkfs", r"\bdd\b", r"\bshred\b",
    r"\btruncate\b", r"\bshutdown\b", r"\breboot\b", r"\bhalt\b",
    r"\bpoweroff\b", r"\bkillall\b", r"\bpkill\b",
    r"git\s+push\s+[^\n]*(-f\b|--force)", r"git\s+reset\s+--hard",
    r"git\s+clean\b", r"git\s+checkout\s+\.\s*$",
    r"\bchmod\s+-r\b", r"\bchown\s+-r\b",
    r">\s*/dev/(sd|disk|nvme)", r"\bdrop\s+(table|database|schema|column)\b",
    r":\s*\(\s*\)\s*\{",
    # -- review finding F14: previously undetected, all auto-ran in agent mode
    r"\bfind\b" + _SEG + r"\s-delete\b",
    r"\b(?:curl|wget)\b[^\n|]*\|\s*" + _SUDO + _SHELL_WORD,
    r"\b" + _SHELL_WORD + r"\s+(?:-\S+\s+)*<\(\s*(?:curl|wget)\b",
    r"\b" + _SHELL_WORD + r"\s+(?:-\S+\s+)*-c\s+[\"']?\$\(\s*(?:curl|wget)\b",
    r"git\s+push\b" + _SEG + r"\s\+\S",                # plus-refspec force
    r"git\s+push\b" + _SEG + r"\s(?:--delete|-d)\b",   # delete remote ref
    r"git\s+push\b" + _SEG + r"\s:\S",                 # `origin :branch`
    r"git\s+branch\b" + _SEG + r"\s-(?-i:[a-zA-Z]*D[a-zA-Z]*)\b",
    r"git\s+branch\b" + _SEG + r"\s(?:--delete\s+--force|--force\s+--delete)\b",
    r"git\s+stash\s+(?:drop|clear)\b",
    r"\brsync\b" + _SEG + r"\s--delete",
    r"\bdocker\s+(?:\w+\s+)?prune\b",
    r"\bdocker\s+volume\s+(?:rm|remove)\b",
    r"\bdocker(?:\s+|-)compose\b" + _SEG + r"\sdown\b" + _SEG + r"\s(?:-v|--volumes)\b",
    r"\bkubectl\s+delete\b",
    r"\bhelm\s+(?:uninstall|delete|del|un)\b",
    r"\b(?:terraform|tofu|pulumi)\s+destroy\b",
    r"\b(?:terraform|tofu)\s+apply\b" + _SEG + r"\s-destroy\b",
    r"\bcrontab\b" + _SEG + r"\s-\w*r\b",
    r"\bdelete\s+from\b",
    r"\bchmod\b" + _SEG + r"\s0?000\b",
    r"\bchmod\b" + _SEG + r"\s[augo]*-rwx\b",
    r"\bshutil\.rmtree\s*\(",
)]

# `cmd > file` truncates `file`. Not: `>>` (append), `2>&1` / `>&2` (fd
# duplication), `->` / `=>` (arrows), or redirects into /dev/null-style
# sinks. Group 1 is `|` for the explicit clobber form `>|`.
_TRUNCATE_RE = re.compile(r"(?<![-=<>&])[&\d]?>(\|?)(?![>&])\s*([^\s|&;<>()]+)")
_QUOTED_RE = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_QUOTED_PLACEHOLDER = "__quoted__"


def truncation_targets(cmd: str):
    """(clobber, target) for every `> target` redirection in *cmd*, with
    quoted spans replaced by a placeholder first so a `>` inside a string
    (`echo "a > b"`, `awk '$1 > 5'`) is not read as a redirection."""
    text = _QUOTED_RE.sub(_QUOTED_PLACEHOLDER, cmd or "")
    for match in _TRUNCATE_RE.finditer(text):
        target = match.group(2)
        if target.startswith("/dev/"):
            continue  # sinks; raw block devices are caught by the pattern table
        yield match.group(1) == "|", target


def truncates_existing_file(cmd: str, cwd: Optional[str] = None) -> bool:
    """True when *cmd* redirects output over a file that exists and has
    content — the case where `>` destroys something. Redirecting into a
    new file is ordinary work and is not flagged; a target that cannot be
    resolved statically (`$OUT`, globs, quoted) is not flagged either,
    except for the explicit clobber form `>|`."""
    for clobber, target in truncation_targets(cmd):
        if clobber:
            return True
        if any(ch in target for ch in "$*?[{`") or _QUOTED_PLACEHOLDER in target:
            continue
        path = Path(os.path.expanduser(target))
        if not path.is_absolute():
            path = Path(cwd or os.getcwd()) / path
        try:
            info = os.stat(path)
        except OSError:
            continue
        if _stat.S_ISREG(info.st_mode) and info.st_size > 0:
            return True
    return False


def is_destructive_command(cmd: str, cwd: Optional[str] = None) -> bool:
    """True for commands that can destroy data or take down the machine.
    These prompt for confirmation even in agent/yolo mode and are refused
    when nobody can be asked. *cwd* resolves relative paths for the
    `> existing-file` truncation check (defaults to the process cwd)."""
    text = cmd or ""
    if any(p.search(text) for p in _DESTRUCTIVE_PATTERNS):
        return True
    return truncates_existing_file(text, cwd)


def is_safe_command(cmd: str) -> bool:
    """True for plain read-only commands (no chaining/redirection)."""
    text = (cmd or "").strip()
    if not text or _SHELL_CHAIN_RE.search(text):
        return False
    try:
        tokens = shlex.split(text)
    except ValueError:
        return False
    lowered = {token.lower() for token in tokens[1:]}
    if tokens:
        executable = tokens[0].lower()
        if executable == "find" and any(
            token in lowered
            for token in (
                "-delete",
                "-exec",
                "-execdir",
                "-ok",
                "-okdir",
                "-fprint",
                "-fprint0",
                "-fprintf",
                "-fls",
            )
        ):
            return False
        if executable == "fd" and any(
            token in lowered
            for token in ("-x", "-X", "--exec", "--exec-batch")
        ):
            return False
        if executable in ("rg", "ripgrep") and any(
            token == "--pre" or token.startswith("--pre=")
            for token in lowered
        ):
            return False
        if executable == "git" and any(
            token in ("--ext-diff", "--textconv") or token.startswith("--output")
            for token in lowered
        ):
            return False
    return any(
        text == prefix or text.startswith(prefix + " ")
        for prefix in SAFE_COMMAND_PREFIXES
    )


def is_remote_safe_command(cmd: str) -> bool:
    """Narrow non-extensible subset safe for unattended remote sessions."""
    text = (cmd or "").strip()
    if not is_safe_command(text):
        return False
    return any(
        text == prefix or text.startswith(prefix + " ")
        for prefix in REMOTE_SAFE_COMMAND_PREFIXES
    )


# ---------------------------------------------------------------------------
# Lifecycle hooks (plan 2.2): user shell scripts run around the agent loop.
# Config keys: hook_pre_tool_use, hook_post_tool_use, hook_on_turn_end.
# The payload arrives as JSON on stdin. For pre_tool_use a non-zero exit
# blocks the tool call (stderr/stdout becomes the reason) and stdout that
# parses as a JSON object rewrites the tool arguments.
# ---------------------------------------------------------------------------

HOOK_EVENTS = ("pre_tool_use", "post_tool_use", "on_turn_end")
HOOK_TIMEOUT = 10


def get_hook_command(event: str, config: Optional[dict]) -> str:
    return str((config or {}).get(f"hook_{event}", "") or "").strip()


def run_hook(event: str, payload: dict, config: Optional[dict], timeout: int = HOOK_TIMEOUT) -> tuple:
    """Run the configured hook for *event* with *payload* as JSON on stdin.

    Returns (allowed, output): allowed is False only when the hook exists and
    exits non-zero (deterministic gate); output is the hook's stdout (or the
    block reason). Hooks that are missing, crash, or time out are permissive
    — a broken hook must not brick the agent loop.
    """
    script = get_hook_command(event, config)
    if not script:
        return True, ""
    try:
        proc = subprocess.run(
            script,
            shell=True,
            input=json.dumps(payload).encode(),
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired, subprocess.SubprocessError) as exc:
        print(f"  \033[33m⚠ {event} hook failed to run: {exc}\033[0m", file=sys.stderr)
        return True, ""
    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        reason = proc.stderr.decode("utf-8", errors="replace").strip() or stdout
        return False, reason
    return True, stdout


# Multi-word prefix for tools whose first word says nothing by itself.
_SUBCOMMAND_TOOLS = {
    "git", "docker", "kubectl", "npm", "pnpm", "yarn", "pip", "pip3",
    "brew", "cargo", "apt", "systemctl", "gh", "helm", "terraform",
}


def command_prefix(cmd: str) -> str:
    """The allowlist key for a command: first token, or first two tokens for
    subcommand-style tools (so 'a' on `git status` doesn't allow `git push`)."""
    tokens = (cmd or "").strip().split()
    if not tokens:
        return ""
    if tokens[0] in _SUBCOMMAND_TOOLS and len(tokens) > 1:
        return f"{tokens[0]} {tokens[1]}"
    return tokens[0]


def load_tool_prefs() -> dict:
    try:
        return json.loads(TOOL_PREFS_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def save_tool_prefs(prefs: dict):
    TOOL_PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOOL_PREFS_PATH.write_text(json.dumps(prefs, indent=2))


def tool_group(name: str, tool_map: dict) -> str:
    if name in ("process_output", "process_kill", "process_list"):
        # Background-process tools live and die with local_shell's group.
        return "local_shell"
    if name in (
        "local_shell",
        "interactive_terminal",
        "ssh_remote",
        "manage_tools",
        "save_memory",
    ):
        return name
    client = tool_map.get(name)
    client_name = getattr(client, "name", "unknown") if client else "unknown"
    if client_name == "composio" and "_" in name:
        return name.split("_")[0].lower()
    return client_name


def group_tools(all_tools: List[dict], tool_map: dict) -> Dict[str, List[str]]:
    groups: Dict[str, List[str]] = {}
    for tool in all_tools:
        name = tool["function"]["name"]
        groups.setdefault(tool_group(name, tool_map), []).append(name)
    return groups


def apply_filter(all_tools: List[dict], tool_map: dict, prefs: dict) -> List[dict]:
    disabled = set(prefs.get("disabled_groups", []))
    picked = set(prefs.get("picked_tools", []))
    if not disabled:
        return all_tools
    result = []
    for tool in all_tools:
        name = tool["function"]["name"]
        grp = tool_group(name, tool_map)
        if name in PINNED_TOOL_NAMES or grp not in disabled or name in picked:
            result.append(tool)
    return result


def cap_tools(tools: List[dict], max_tools: int = MAX_ACTIVE_TOOLS) -> List[dict]:
    if len(tools) <= max_tools:
        return tools
    pinned: List[dict] = []
    others: List[dict] = []
    for tool in tools:
        name = tool.get("function", {}).get("name", "")
        if name in PINNED_TOOL_NAMES:
            pinned.append(tool)
        else:
            others.append(tool)
    if len(pinned) >= max_tools:
        return pinned[:max_tools]
    return others[: max_tools - len(pinned)] + pinned


def select_relevant_tools(tools: List[dict], query: str, limit: int,
                          pinned_names=None) -> List[dict]:
    """Pick at most *limit* tools, ranked by relevance to the user's turn.

    Pinned tools always survive (the built-in set plus any session pins
    in *pinned_names*, e.g. a skill's declared tools); the remaining
    slots go to tools whose name/description overlaps the query's
    keywords (ties keep original order). Replaces the old order-based
    truncation, which kept whatever happened to be first in the list.
    """
    if limit <= 0 or len(tools) <= limit:
        return tools
    ranked, pinned = rank_tools(tools, query, pinned_names)
    return ranked[:max(0, limit - len(pinned))] + pinned[:limit]


def rank_tools(tools: List[dict], query: str, pinned_names=None):
    """Score once per catalog/query, independent of the request's caps."""
    always = PINNED_TOOL_NAMES | set(pinned_names or ())
    pinned: List[dict] = []
    others: List[dict] = []
    for tool in tools:
        name = tool.get("function", {}).get("name", "")
        (pinned if name in always else others).append(tool)
    words = {w for w in re.split(r"[^a-z0-9]+", (query or "").lower()) if len(w) > 2}
    scored = []
    for idx, tool in enumerate(others):
        fn = tool.get("function", {})
        haystack = (fn.get("name", "") + " " + fn.get("description", "")).lower()
        score = sum(1 for w in words if w in haystack)
        scored.append((-score, idx, tool))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [tool for _, _, tool in scored], pinned


def auto_disable_oversized_groups(all_tools: List[dict], tool_map: dict, prefs: dict) -> tuple[dict, List[tuple[str, int]]]:
    disabled = set(prefs.get("disabled_groups", []))
    auto_disabled = []
    for grp, names in group_tools(all_tools, tool_map).items():
        if grp in disabled:
            continue
        if len(names) > MAX_GROUP_TOOLS:
            disabled.add(grp)
            auto_disabled.append((grp, len(names)))
    prefs["disabled_groups"] = sorted(disabled)
    return prefs, auto_disabled


# ---------------------------------------------------------------------------
# Tool profiles — named presets for which tool groups are enabled
# ---------------------------------------------------------------------------

BUILTIN_PROFILES: Dict[str, Dict[str, Any]] = {
    "minimal": {
        "description": "Core local-agent tools",
        "groups": None,
    },
    "dev": {
        "description": "Development tools (GitHub, Jira)",
        "groups": {"github", "jira"},
    },
    "comms": {
        "description": "Communication tools (Gmail, Slack)",
        "groups": {"gmail", "slack"},
    },
    "full": {
        "description": "All tools enabled",
        "groups": "__all__",
    },
}


def config_profiles(config: Optional[dict]) -> Dict[str, Dict[str, Any]]:
    """Profiles defined in ~/.config/conch/config as ``profile_<name> =
    group1, group2`` lines (plan 1.6: user-definable named group sets)."""
    profiles: Dict[str, Dict[str, Any]] = {}
    for key, value in (config or {}).items():
        if not key.startswith("profile_"):
            continue
        name = key[len("profile_"):].strip().lower()
        if not name:
            continue
        groups = {g.strip().lower() for g in str(value).split(",") if g.strip()}
        profiles[name] = {
            "description": f"Config-defined ({', '.join(sorted(groups)) or 'no groups'})",
            "groups": groups,
        }
    return profiles


def list_profiles(config: Optional[dict] = None) -> Dict[str, Dict[str, Any]]:
    """Return builtin + config-defined + prefs-defined profiles."""
    prefs = load_tool_prefs()
    merged = dict(BUILTIN_PROFILES)
    merged.update(config_profiles(config))
    merged.update(prefs.get("custom_profiles", {}))
    return merged


def active_profile_name() -> str:
    prefs = load_tool_prefs()
    return prefs.get("active_profile", "")


def _profile_disabled_groups(profile: Dict[str, Any], all_groups: set) -> List[str]:
    wanted = profile.get("groups")
    if wanted == "__all__":
        return []
    if wanted is None:
        return sorted(all_groups - PINNED_TOOL_NAMES)
    if isinstance(wanted, list):
        wanted = set(wanted)
    return sorted(all_groups - wanted - PINNED_TOOL_NAMES)


def profile_tool_filter(
    name: str,
    all_tools: List[dict],
    tool_map: Dict[str, Any],
    config: Optional[dict] = None,
) -> tuple[Optional[List[dict]], str]:
    """Compute the tool list a profile would produce, without persisting
    prefs. Returns (tools, description) or (None, error message).

    Used for session-only activation (the ollama minimal default and the
    ``tool_profile`` config key) so an automatic choice never overwrites the
    user's saved preferences.
    """
    profiles = list_profiles(config)
    profile = profiles.get(name)
    if not profile:
        return None, f"Unknown profile '{name}'. Use /profiles to list."
    all_groups = set(group_tools(all_tools, tool_map).keys())
    prefs = {"disabled_groups": _profile_disabled_groups(profile, all_groups)}
    tools = cap_tools(apply_filter(all_tools, tool_map, prefs))
    return tools, profile.get("description", name)


def activate_profile(
    name: str,
    all_tools: List[dict],
    tool_map: Dict[str, Any],
    config: Optional[dict] = None,
) -> tuple[List[dict], str]:
    """Activate a profile and return (filtered_tools, description).

    Sets disabled_groups in prefs so that only the profile's groups (plus
    pinned tools) are active.  Returns the new active tool list.
    """
    profiles = list_profiles(config)
    profile = profiles.get(name)
    if not profile:
        return [], f"Unknown profile '{name}'. Use /profiles to list."

    prefs = load_tool_prefs()
    all_groups = set(group_tools(all_tools, tool_map).keys())
    prefs["disabled_groups"] = _profile_disabled_groups(profile, all_groups)
    prefs["active_profile"] = name
    save_tool_prefs(prefs)
    tools = cap_tools(apply_filter(all_tools, tool_map, prefs))
    return tools, profile.get("description", name)


@dataclass
class ToolRuntimeState:
    all_tools: List[dict]
    tool_map: Dict[str, Any]
    tools: List[dict]
    needs_tool_refresh: bool = False
    # Tool-call drift tracking (see runtime.apply_tool_call_scaffolding):
    # count of textual tool calls seen this session, and a one-shot flag that
    # forces the corrective reminder on the next request (set by /resettools).
    textual_tool_calls: int = 0
    force_tool_reminder: bool = False
    # Tools a skill asked for this session (/skill, skill_manage use): they
    # survive the per-request relevance cap like PINNED_TOOL_NAMES do, so a
    # later "continue" turn that never mentions the tool keeps it.
    pinned_tools: Set[str] = field(default_factory=set)
    # Skills may raise finite turn/session budgets, never cap an unlimited
    # session. An explicit /rounds command clears this pending request.
    requested_tool_rounds: int = 0
    # Per-MCP-server discovery status (name -> mcp.ServerStatus): ready /
    # loading / unreachable / error, for /tools and the startup notices.
    server_status: Dict[str, Any] = field(default_factory=dict)


def ensure_tools_active(chat_state, names) -> List[str]:
    """Make *names* part of the session's active toolset and pin them.

    A skill's ``tools:`` line is the operator's explicit offer of those
    tools (the delegate_task precedent), so invoking the skill in the main
    session must not leave them profile-filtered away — the local-model
    minimal profile drops every non-pinned product tool, which would make
    the skill's own procedure impossible. Only tools that are *loaded*
    (present in ``all_tools``) can be activated; the caller reports the
    rest via skills.missing_skill_tools. Returns the names newly added to
    the active list.
    """
    if chat_state is None:
        return []
    wanted = [n for n in (names or []) if n]
    if not wanted:
        return []
    active = {
        t.get("function", {}).get("name") for t in (chat_state.tools or [])
    }
    pool = {
        t.get("function", {}).get("name"): t
        for t in (chat_state.all_tools or [])
    }
    added: List[str] = []
    for name in wanted:
        tool_def = pool.get(name)
        if tool_def is None:
            continue
        chat_state.pinned_tools.add(name)
        if name in active:
            continue
        chat_state.tools = list(chat_state.tools or []) + [tool_def]
        active.add(name)
        added.append(name)
    if added:
        chat_state.needs_tool_refresh = True
    return added


# Anything feed()'s state machine treats specially or drops: C0 controls
# other than \t \n \r (so ESC, BEL, CAN, SUB, \b ...), DEL and C1 controls.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")

# PTY read size: big enough that output-heavy commands (builds, logs) don't
# pay a select/read/decode round per 4 KiB.
_PTY_READ_SIZE = 65536


class _CapturedTerminalText:
    """Strip terminal controls incrementally, without buffering control payloads.

    State survives read boundaries so CSI parameters and OSC/DCS payloads cannot
    leak into captured head/tail text when reads or result budgets split them.
    One printable character is held back so a following backspace can
    overstrike it (man-page bold/underline); ``finish`` releases it.
    """

    def __init__(self):
        self._state = "text"
        self._held = ""

    def finish(self) -> str:
        held, self._held = self._held, ""
        return held

    def feed(self, text: str) -> str:
        if self._state == "text" and text and not _CONTROL_CHAR_RE.search(text):
            # Fast path (the common case: plain output). With no escapes,
            # backspaces or stray controls, the state machine below reduces
            # to "emit everything, holding back the last printable char".
            # Doing that with slices instead of a per-char Python loop is
            # what keeps large command output from dominating tool time.
            last = text[-1]
            if last in "\n\r\t":
                out, self._held = self._held + text, ""
            else:
                out, self._held = self._held + text[:-1], last
            return out
        output = []
        for char in text:
            state = self._state
            if state == "string_escape":
                # ESC \ ends the string; any other escape restarts parsing so
                # an unterminated payload cannot swallow later sequences.
                self._state = "text"
                if char == "\\":
                    continue
                state = "escape"
            if state == "string":
                if char in "\x07\x9c\x18\x1a":
                    self._state = "text"
                elif char == "\x1b":
                    self._state = "string_escape"
                elif char == "\n":
                    # Bound the loss from a never-terminated string to one line.
                    self._state = "text"
                    output.append(self._held + char)
                    self._held = ""
            elif char == "\x1b":
                self._state = "escape"
            elif state == "csi":
                if "\x40" <= char <= "\x7e":
                    self._state = "text"
            elif state == "escape":
                if char == "[":
                    self._state = "csi"
                elif char in "]PX^_":
                    self._state = "string"
                elif "\x20" <= char <= "\x2f":
                    self._state = "escape_intermediate"
                else:
                    self._state = "text"
            elif state == "escape_intermediate":
                if not "\x20" <= char <= "\x2f":
                    self._state = "text"
            elif char == "\x9b":
                self._state = "csi"
            elif char in "\x90\x98\x9d\x9e\x9f":
                self._state = "string"
            elif char == "\b":
                self._held = ""
            elif char in "\n\r\t":
                output.append(self._held + char)
                self._held = ""
            elif char >= " " and not "\x7f" <= char <= "\x9f":
                output.append(self._held)
                self._held = char
        return "".join(output)


@dataclass
class LocalShellPolicy:
    interactive: bool = True
    allow_auto_execute: bool = False
    input_fn: Any = None
    handoff_context: Any = None
    tty_check: Any = None


LOCAL_SHELL_TOOL = {
    "type": "function",
    "function": {
        "name": "local_shell",
        "description": (
            "Execute a noninteractive shell command and return captured stdout/stderr "
            "as plain text, not a live terminal display. Animations, fullscreen TUIs, "
            "cursor-updating programs, and credential input cannot be shown through "
            "this tool; use interactive_terminal when it is available. Never claim a "
            "captured animation was displayed to the user. background=true starts "
            "a dev server, watcher or long build detached and returns its id and "
            "first output at once; follow up with process_output/process_kill."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command, or raw source when interpreter is set"},
                "interpreter": {
                    "type": "string", "enum": ["python", "javascript"],
                    "description": (
                        "Run a cell in this session's persistent Python or Node environment. "
                        "Returns output and last expression. Requires local confirmation every "
                        "time; no sandbox or background. Timeout 1–300s; timeout resets state."
                    ),
                },
                "reset": {
                    "type": "boolean",
                    "description": "Reset the selected interpreter first; command='' to reset only.",
                },
                "timeout": {"type": "integer", "description": "Max seconds to wait (default 60; ignored with background)"},
                "background": {
                    "type": "boolean",
                    "description": (
                        "Run detached (servers, watchers, builds over ~60s) "
                        "instead of waiting; same approval as a normal run"
                    ),
                },
            },
            "required": ["command"],
        },
    },
}

PROCESS_OUTPUT_TOOL = {
    "type": "function",
    "function": {
        "name": "process_output",
        "description": (
            "New output from a local_shell background process since the last "
            "read, plus its status (running / exit code) and elapsed time."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Process id, e.g. p1"},
                "since": {
                    "type": "integer",
                    "description": "Char offset to read from (default: where the last read ended)",
                },
                "wait": {
                    "type": "integer",
                    "description": "Seconds to wait for the process to exit first (default 0, max 300)",
                },
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}

PROCESS_KILL_TOOL = {
    "type": "function",
    "function": {
        "name": "process_kill",
        "description": (
            "Stop a local_shell background process and its children "
            "(SIGTERM, then SIGKILL after a grace period)."
        ),
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "Process id, e.g. p1"}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}

PROCESS_LIST_TOOL = {
    "type": "function",
    "function": {
        "name": "process_list",
        "description": "List this session's local_shell background processes and their status.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}

PROCESS_TOOLS = (PROCESS_OUTPUT_TOOL, PROCESS_KILL_TOOL, PROCESS_LIST_TOOL)

INTERACTIVE_TERMINAL_TOOL = {
    "type": "function",
    "function": {
        "name": "interactive_terminal",
        "description": (
            "Run a local command by handing the real terminal directly to it. "
            "Use this instead of local_shell for animations, fullscreen TUIs, "
            "cursor-updating programs, or whenever sudo, SSH, getpass, a "
            "passphrase, or other interactive terminal input may be required. "
            "The user must explicitly confirm even in agent/yolo mode. Conch "
            "suspends its UI and never reads or returns the interaction; only "
            "exit status is reported, not proof of what was visually displayed. "
            "Never put a credential in the command."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "Command to run. Credentials must be entered only at "
                        "the program's terminal prompt, never in this value."
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Optional handoff timeout in seconds; 0 means no timeout"
                    ),
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
}

SSH_REMOTE_TOOL = {
    "type": "function",
    "function": {
        "name": "ssh_remote",
        "description": (
            "Manage a validated OpenSSH ControlMaster connection and execute "
            "commands through it. Actions: connect (direct terminal handoff "
            "for password/passphrase/host-key prompts), exec (captured, "
            "noninteractive, permission-gated), shell (direct terminal "
            "handoff; use for remote sudo), status, and disconnect. Interactive "
            "actions always require local confirmation and never return a "
            "transcript. Never put credentials in arguments."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "connect",
                        "exec",
                        "shell",
                        "status",
                        "disconnect",
                    ],
                },
                "host": {
                    "type": "string",
                    "description": (
                        "Validated host/IP/SSH-config alias. Required for connect; "
                        "omit later to use the active connection."
                    ),
                },
                "user": {"type": "string"},
                "port": {"type": "integer"},
                "command": {
                    "type": "string",
                    "description": (
                        "Remote command for exec/shell. An empty shell command "
                        "opens an interactive login shell."
                    ),
                },
                "timeout": {"type": "integer"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
}

MANAGE_TOOLS_TOOL = {
    "type": "function",
    "function": {
        "name": "manage_tools",
        "description": "Search for and selectively enable tool groups or individual tools.",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "search", "enable_tools", "enable", "disable"]},
                "group": {"type": "string"},
                "query": {"type": "string"},
                "tools": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["action"],
        },
    },
}

SAVE_MEMORY_TOOL = {
    "type": "function",
    "function": {
        "name": "save_memory",
        "description": "Persist a durable fact, user preference, or piece of context to memory so it can be recalled in later sessions.",
        "parameters": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
            },
            "required": ["content"],
        },
    },
}


def _truthy_flag(value) -> bool:
    """A boolean tool argument, tolerating "true"/"1" strings from models."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


def captured_env() -> Dict[str, str]:
    """Environment for commands whose output Conch captures.

    They write to a TTY with no input, so git and friends would open a
    pager that nobody can see or quit.
    """
    return {**os.environ, "PAGER": "cat", "GIT_PAGER": "cat",
            "MANPAGER": "cat", "SYSTEMD_PAGER": "cat"}


class LocalShellClient:
    name = "local_shell"

    # No overlapping confirmation prompts, even across independent clients.
    _interpreter_prompt = threading.Lock()

    # Default char budget for command output handed to the LLM; app.py scales
    # this to the active model's context window (see set_result_budget).
    DEFAULT_RESULT_BUDGET = 15000

    def __init__(self, permissions: Optional[PermissionState] = None):
        self.policy = LocalShellPolicy()
        # Only operator configuration reaches the worker envelope. Never
        # mix interactive grants into this set (or into SSH's allowlist).
        self._allowed_prefixes: set[str] = set()
        self._repo_families: Set[Tuple[str, str]] = set()
        self._result_budget = self.DEFAULT_RESULT_BUDGET
        self._permissions = permissions
        self._cwd: Optional[str] = None
        # Optional execution backend (conch/execbackend.py): when set,
        # approved commands run in the sandbox instead of the local
        # machine. Approval/permission logic above is deliberately
        # backend-blind — the sandbox changes where, never whether.
        self._exec_backend = None
        self._interpreter_sandbox = False
        self._interpreters = None
        self._interpreter_lock = threading.Lock()
        self.worker_process_group = False
        self._capture_budget = None
        # Called with the command right before an approved command runs
        # (app.py uses it for the pre-turn git checkpoint behind /undo).
        self._before_run = None
        # Background processes (conch/bgproc.py), created on first use.
        # Delegated subagents share this client, hence this registry; the
        # owning session kills everything in it on close.
        self._processes = None
        self._background_refusal = ""
        self._owner_session = None

    # -- background processes ----------------------------------------------

    def processes(self):
        """This client's ProcessRegistry (created on first use)."""
        if self._processes is None:
            from .bgproc import ProcessRegistry

            self._processes = ProcessRegistry()
        return self._processes

    def set_background_allowed(self, allowed: bool, reason: str = "") -> None:
        """Allow or refuse ``background: true`` (refusal names *reason*)."""
        self._background_refusal = "" if allowed else (
            reason or "background processes are not available in this session"
        )

    def bind_owner_session(self, session) -> None:
        """The session whose tool state gets the process tools pinned once a
        background process starts (weak: the session owns this client)."""
        import weakref

        if self._owner_session is None or self._owner_session() is not session:
            self.stop_interpreters()
        self._owner_session = weakref.ref(session) if session is not None else None

    def stop_background_processes(self, grace: Optional[float] = None) -> list:
        """Kill every running background process; returns those stopped."""
        if self._processes is None:
            return []
        return self._processes.kill_all(grace)

    def _background_blocker(self) -> str:
        if self._background_refusal:
            return f"Refused: {self._background_refusal}."
        if self._exec_backend is not None:
            return (
                "Refused: background runs are not supported with the "
                f"{self._exec_backend.kind} sandbox backend (its commands "
                "cannot be watched or stopped from here). Run it in the "
                "foreground with a timeout, or switch to /sandbox local."
            )
        if self._processes is not None and self._processes.at_capacity():
            return self._processes.full_message()
        return ""

    def _pin_process_tools(self) -> None:
        owner = self._owner_session() if self._owner_session else None
        chat_state = getattr(owner, "chat_state", None)
        if chat_state is None:
            return
        from .bgproc import PROCESS_TOOL_NAMES

        try:
            ensure_tools_active(chat_state, PROCESS_TOOL_NAMES)
        except Exception:
            pass

    def _start_background(self, cmd: str) -> dict:
        from .bgproc import STARTUP_WAIT, RegistryFull, format_output

        blocker = self._background_blocker()
        if blocker:
            return self._text(blocker)
        try:
            proc = self.processes().start(cmd, shell=True, cwd=self._cwd)
        except RegistryFull as exc:
            return self._text(str(exc))
        except OSError as exc:
            return self._text(f"Failed to start background process: {exc}")
        self._pin_process_tools()
        proc.wait_exit(STARTUP_WAIT)
        return self._text(format_output(proc, self._result_budget, started=True))

    def _process_tool(self, name: str, arguments: dict) -> dict:
        from .bgproc import MAX_WAIT, format_list, format_output, status_line

        if name == "process_list":
            procs = self._processes.list() if self._processes is not None else []
            return self._text(format_list(procs))
        proc_id = str(arguments.get("id") or "").strip()
        proc = self._processes.get(proc_id) if self._processes is not None else None
        if proc is None:
            known = ", ".join(p.id for p in self._processes.list()) if self._processes else ""
            return self._text(
                f"Error: no background process '{proc_id}'"
                + (f" (known: {known})" if known else " (none started in this session)")
            )
        if name == "process_kill":
            was_running = proc.group_alive()
            self._processes.kill(proc.id)
            if not was_running:
                return self._text(f"Process {status_line(proc)} (already stopped)")
            return self._text(f"Stopped process {status_line(proc)}")
        since = arguments.get("since")
        try:
            since = int(since) if since is not None and str(since).strip() != "" else None
        except (TypeError, ValueError):
            return self._text("Error: since must be an integer char offset")
        try:
            wait = min(MAX_WAIT, max(0, int(arguments.get("wait") or 0)))
        except (TypeError, ValueError):
            wait = 0
        if wait:
            proc.wait_exit(wait)
        return self._text(format_output(proc, self._result_budget, since=since))

    def set_before_run(self, hook) -> None:
        """Register ``hook(command)`` to run just before an approved
        command executes. Failures in the hook never block the command."""
        self._before_run = hook

    def _fire_before_run(self, what) -> None:
        hook = self._before_run
        if hook is None:
            return
        try:
            hook(what if isinstance(what, str) else " ".join(map(str, what)))
        except Exception:
            pass

    def bind_permissions(self, permissions: Optional[PermissionState]):
        """Adopt a session's permission state (None = process default)."""
        if permissions is not self._permissions:
            self.stop_interpreters()
            self._repo_families.clear()
        self._permissions = permissions

    def permissions(self) -> PermissionState:
        return self._permissions or _DEFAULT_PERMISSIONS

    def set_cwd(self, cwd):
        """Working directory for executed commands (None = process cwd)."""
        previous = self._cwd
        self._cwd = str(cwd) if cwd else None
        if previous != self._cwd:
            self.stop_interpreters()

    def set_policy(self, policy: LocalShellPolicy):
        self.policy = policy
        if not policy.interactive:
            self.stop_interpreters()

    def set_result_budget(self, budget_chars: int):
        if budget_chars > 0:
            self._result_budget = budget_chars

    def allow_prefixes(self, prefixes):
        """Seed eligible command families from the operator's allow_prefixes."""
        for prefix in prefixes or []:
            prefix = str(prefix).strip()
            if prefix:
                self._allowed_prefixes.add(prefix)

    def _prefix_allowed(self, cmd: str) -> bool:
        if not self._allowed_prefixes or command_prefix(cmd) not in self._allowed_prefixes:
            return False
        from .approvals import command_scope

        scope = command_scope(cmd, self._cwd or os.getcwd())
        return bool(scope and scope.family and scope.family in self._allowed_prefixes)

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def set_capture_budget(self, budget_chars: int):
        """A larger retrievable model result must not enlarge direct ! output."""
        self._capture_budget = budget_chars

    def _run_process(self, command, timeout: int, *, shell: bool, cancel=None) -> dict:
        import os
        import pty
        import select
        import errno
        import re as _re
        from .render import _get_active_ui
        # Operator commands publish their captured result through the composer,
        # not through stderr on the worker thread.
        stream_output = cancel is None and _get_active_ui() is None
        effective_timeout = timeout if timeout > 0 else 60

        # A PTY preserves useful terminal-formatted output, but stdin is
        # deliberately /dev/null and the child has no controlling terminal.
        # Credential prompts belong exclusively to interactive_terminal.
        master_fd, slave_fd = pty.openpty()
        budget = self._result_budget if cancel is not None else (self._capture_budget or self._result_budget)
        capture_budget = max(256, int(budget))
        head_cap = max(1, int(capture_budget * 0.67))
        tail_cap = max(1, int(capture_budget * 0.23))
        captured_head = ""
        captured_tail = ""
        captured_total = 0
        sanitizer = _CapturedTerminalText()
        # Incremental decode: a multibyte UTF-8 char split across two reads
        # must not turn into two replacement characters.
        import codecs
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def capture(chunk: str) -> None:
            nonlocal captured_head, captured_tail, captured_total
            captured_total += len(chunk)
            if len(captured_head) < head_cap:
                take = min(head_cap - len(captured_head), len(chunk))
                captured_head += chunk[:take]
                chunk = chunk[take:]
            if chunk:
                captured_tail = (captured_tail + chunk)[-tail_cap:]

        try:
            proc = subprocess.Popen(
                command, shell=shell, cwd=self._cwd, env=captured_env(),
                stdin=subprocess.DEVNULL, stdout=slave_fd, stderr=slave_fd,
                close_fds=True,
                start_new_session=not self.worker_process_group,
            )
            os.close(slave_fd)
            slave_fd = -1
            deadline = time.time() + effective_timeout
            try:
                while True:
                    remaining = deadline - time.time()
                    if remaining <= 0 or (cancel is not None and cancel.is_set()):
                        import signal
                        try:
                            # A worker and all its commands belong to the same
                            # disposable process group, reaped by its supervisor.
                            if self.worker_process_group:
                                proc.kill()
                            else:
                                os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        capture(sanitizer.finish() + (
                            f"\nCommand timed out after {effective_timeout}s"
                            if remaining <= 0 else "\nCommand cancelled"))
                        break
                    try:
                        rlist, _, _ = select.select([master_fd], [], [], min(remaining, 0.5))
                    except (select.error, ValueError):
                        break
                    if master_fd in rlist:
                        try:
                            data = os.read(master_fd, _PTY_READ_SIZE)
                        except OSError as e:
                            if e.errno in (errno.EIO, errno.EBADF):
                                break
                            raise
                        if not data:
                            break
                        chunk = sanitizer.feed(decoder.decode(data))
                        capture(chunk)
                        if stream_output:
                            sys.stderr.write(f"    \033[2m{chunk.rstrip()}\033[0m\n")
                            sys.stderr.flush()
                    if proc.poll() is not None:
                        try:
                            while True:
                                r2, _, _ = select.select([master_fd], [], [], 0.1)
                                if not r2:
                                    break
                                data = os.read(master_fd, _PTY_READ_SIZE)
                                if not data:
                                    break
                                chunk = sanitizer.feed(decoder.decode(data))
                                capture(chunk)
                        except OSError:
                            pass
                        break
                capture(sanitizer.feed(decoder.decode(b"", final=True)))
                capture(sanitizer.finish())
            except KeyboardInterrupt:
                proc.kill()
                return self._text("Command interrupted by user.")
        finally:
            try:
                os.close(master_fd)
            except OSError:
                pass
            if slave_fd != -1:
                try:
                    os.close(slave_fd)
                except OSError:
                    pass

        proc.wait()
        if captured_total <= len(captured_head) + len(captured_tail):
            output = captured_head + captured_tail
        else:
            omitted = captured_total - len(captured_head) - len(captured_tail)
            output = (
                captured_head
                + f"\n... [truncated {omitted:,} streamed chars] ...\n"
                + captured_tail
            )
        # The PTY emits CRLF line endings (ONLCR); fold those to "\n" first
        # so they cannot become blank lines, then treat any stray "\r"
        # (progress bars rewriting a line) as a line break of its own.
        output = output.replace("\r\n", "\n")
        output = _re.sub(r"\r", "\n", output)
        output = _re.sub(r"\n{3,}", "\n\n", output).strip()

        if not output:
            output = f"(no output, exit code {proc.returncode})"
        elif proc.returncode != 0:
            output += f"\n(exit code {proc.returncode})"
        if len(output) > budget:
            from .runtime import truncate_middle
            output = truncate_middle(output, budget)
        return self._text(output)

    def set_exec_backend(self, backend) -> None:
        """Route approved commands through a sandbox backend (None = local).
        Closes the previous backend's sandbox when swapping."""
        old, self._exec_backend = self._exec_backend, backend
        self.set_interpreter_sandbox(backend is not None)
        if old is not None and old is not backend:
            try:
                old.close()
            except Exception:
                pass

    def exec_backend(self):
        return self._exec_backend

    def run_operator_command(self, cmd: str, cancel) -> str:
        """Explicit interactive ! input only. Never exposed via call_tool."""
        from .policy import evaluate_required_policy

        decision = evaluate_required_policy("pre_tool_use", {
            "tool": "local_shell", "arguments": {"command": cmd}, "operator_command": True,
        })
        if not decision.allowed:
            return f"Denied by required policy: {decision.reason or decision.check}"
        try:
            result = self._run_command(cmd, 60, cancel=cancel)
        except (OSError, ValueError) as exc:
            return f"Command failed: {exc}"
        return result["content"][0]["text"]

    def _run_command(self, cmd: str, timeout: int, background: bool = False, *, cancel=None) -> dict:
        self._fire_before_run(cmd)
        if cancel is not None and cancel.is_set():
            return self._text("Command cancelled")
        if background:
            return self._start_background(cmd)
        backend = self._exec_backend
        if backend is None:
            return self._run_process(cmd, timeout, shell=True, cancel=cancel)
        from .execbackend import SandboxError
        try:
            argv = backend.wrap_argv(cmd)
        except SandboxError as exc:
            return self._text(f"Sandbox unavailable: {exc}")
        if argv is not None:
            # docker path: exec argv streams through the normal PTY
            # capture, so live output and budgets behave exactly as local.
            return self._run_process(argv, timeout, shell=False, cancel=cancel)
        try:
            output, returncode = backend.run(cmd, timeout)
        except SandboxError as exc:
            return self._text(f"Sandbox error: {exc}")
        output = (output or "").strip()
        if not output:
            output = f"(no output, exit code {returncode})"
        elif returncode != 0:
            output += f"\n(exit code {returncode})"
        if len(output) > self._result_budget:
            from .runtime import truncate_middle
            output = truncate_middle(output, self._result_budget)
        return self._text(output)

    def _run_argv(self, argv: List[str], timeout: int) -> dict:
        self._fire_before_run(list(argv))
        return self._run_process(list(argv), timeout, shell=False)

    def set_interpreter_sandbox(self, configured: bool) -> None:
        """Fail closed even if a configured sandbox could not be built."""
        self._interpreter_sandbox = configured
        if configured:
            self.stop_interpreters()

    def stop_interpreters(self) -> None:
        """Release all interpreter state, including in-flight process groups."""
        with self._interpreter_lock:
            if self._interpreters is not None:
                self._interpreters.close()
                self._interpreters = None

    def _interactive_owner(self) -> bool:
        owner = self._owner_session() if self._owner_session else None
        return (self.policy.interactive and not self.worker_process_group and not self._background_refusal
                and (not self._owner_session or bool(owner and owner.interactive and not owner._closed)))

    def _interpreter_blocker(self) -> str:
        from .secure_terminal import stdio_is_interactive

        if self._exec_backend is not None or self._interpreter_sandbox:
            return "Refused: persistent interpreters are unavailable with a sandbox."
        if not self._interactive_owner() or not (self.policy.tty_check or stdio_is_interactive)():
            return "Refused: interpreters require explicit confirmation on a local interactive terminal."
        return ""

    def _run_interpreter(self, arguments: dict) -> dict:
        from .approvals import preview
        from .interpreters import Interpreters, directory_identity
        from .render import clear_active_spinners
        from .secretguard import credential_findings

        language = arguments.get("interpreter")
        source = arguments.get("command")
        reset = arguments.get("reset", False)
        timeout = arguments.get("timeout", 60)
        if language not in ("python", "javascript"):
            return self._text("Error: interpreter must be python or javascript.")
        if type(reset) is not bool or not isinstance(source, str) or (not source.strip() and not reset):
            return self._text("Error: provide source in command, or reset=true with command=''.")
        if type(timeout) is not int or not 1 <= timeout <= 300:
            return self._text("Error: interpreter timeout must be an integer from 1 to 300 seconds.")
        if arguments.get("background", False) is not False:
            return self._text("Refused: interpreter cells cannot run in the background.")
        blocker = self._interpreter_blocker()
        if blocker:
            return self._text(blocker)
        if credential_findings(source):
            return self._text("Refused: remove credentials from interpreter source before approval.")
        with self._interpreter_prompt:
            try:
                cwd = os.path.realpath(self._cwd or os.getcwd())
                identity = directory_identity(cwd)
            except OSError:
                self.stop_interpreters()
                return self._text("Refused: interpreter working directory unavailable.")
            with self._interpreter_lock:
                workers = self._interpreters
                if workers and (workers.cwd != cwd or workers.identity != identity):
                    workers.close()
                    workers = None
                if not workers:
                    self._interpreters = workers = Interpreters(cwd, identity)
            clear_active_spinners()
            print(f"\n  Persistent {language} · local host · {preview(cwd)} · {timeout}s"
                  + (" · RESET first" if reset else "")
                  + f"\n  {preview(source)}", flush=True)
            try:
                answer = (self.policy.input_fn or input)(
                    f"  Allow this {language} cell with full local access? [y/N] "
                )
            except (EOFError, KeyboardInterrupt) as exc:
                return self._text(self._no_answer_decline(exc))
            if (answer or "").strip().lower() not in ("y", "yes"):
                return self._text("User declined to run the interpreter cell.")
        blocker = self._interpreter_blocker()
        if blocker:
            return self._text(blocker)
        output, failed = workers.run(
            language, source, reset, timeout, self._capture_budget or self._result_budget, self._fire_before_run,
        )
        result = self._text(output)
        if failed:
            result["isError"] = True
        return result

    def call_tool(self, name: str, arguments: dict) -> dict:
        if name in ("process_output", "process_kill", "process_list"):
            return self._process_tool(name, arguments or {})
        if "interpreter" in arguments or "reset" in arguments:
            return self._run_interpreter(arguments)
        cmd = arguments.get("command", "")
        timeout = int(arguments.get("timeout", 60))
        if not cmd:
            return self._text("Error: empty command")
        background = _truthy_flag(arguments.get("background"))
        if background:
            # Refuse before asking: never prompt for a run that cannot start.
            blocker = self._background_blocker()
            if blocker:
                return self._text(blocker)

        from .render import clear_active_spinners
        clear_active_spinners()
        if self._exec_backend is not None:
            where = f"Run in {self._exec_backend.kind} sandbox:"
        elif background:
            where = "Run locally in the background:"
        else:
            where = "Run locally:"
        from .approvals import command_scope, preview, sensitive_operand

        cwd = self._cwd or os.getcwd()
        displayed = preview(cmd)
        print(f"\n  \033[1;33m\u26a0 {where}\033[0m \033[1m{displayed}\033[0m", flush=True)

        destructive = is_destructive_command(cmd, cwd=cwd)
        permissions = self.permissions()
        mode = permissions.get_permission_mode()
        task_commands = permissions._task_commands
        scope = None
        reason = ""
        if not destructive:
            if self.policy.allow_auto_execute or mode == "yolo":
                reason = "agent mode \u2014 auto-executing"
            elif mode in SAFE_AUTO_MODES and is_safe_command(cmd):
                reason = "safe command \u2014 auto-approved"
            elif self._prefix_allowed(cmd):
                reason = f"always-allowed: {command_prefix(cmd)}"
            elif (self.policy.interactive and not background and self._exec_backend is None
                  and not self.worker_process_group and displayed == cmd):
                scope = command_scope(cmd, cwd)
                if scope and (scope.root, scope.cwd, cmd) in task_commands:
                    reason = "exact command approved for this task"
                elif scope and (scope.root, scope.family) in self._repo_families:
                    reason = f"{scope.family} approved in this repository"

        if reason and self._exec_backend is None and not scope:
            sensitive = sensitive_operand(cmd, cwd)
            if sensitive:
                if not self.policy.interactive:
                    return self._text(f"Refused: {sensitive} requires interactive confirmation.")
                print(f"  \033[1;31m{sensitive} — confirmation required\033[0m")
                reason = ""
        if reason:
            print(f"  \033[2m({reason})\033[0m")
            return self._run_command(cmd, timeout, background)

        if not self.policy.interactive:
            if destructive:
                return self._text(
                    "Refused: destructive commands require interactive confirmation."
                )
            return self._text("Background tasks cannot prompt for local command confirmation.")

        if destructive:
            print("  \033[1;31m\u26a0 Destructive command \u2014 confirmation required"
                  " (even in agent mode)\033[0m")

        choices = "y/n/e"
        timing = "detached" if background else f"timeout {timeout if timeout > 0 else 60}s"
        print(f"  \033[2m{preview(os.path.realpath(cwd))} · {timing}\033[0m")
        if scope:
            choices += "/t"
            print("  t  Repeat this exact command here for this task")
            if scope.family:
                choices += "/r/a"
                print(f"  r  Allow plain {scope.family} commands in {preview(scope.root)} "
                      "this session (also a)")
        _input = self.policy.input_fn or input
        while True:
            try:
                sys.stdout.flush()
                answer = _input(f"  \033[1;33mExecute? [{choices}/A/?]\033[0m ").strip()
            except (EOFError, KeyboardInterrupt) as exc:
                # No answer is not consent: a closed stdin or Ctrl-C at the
                # approval prompt declines (fail closed), even though a bare
                # Enter would have approved.
                return self._text(self._no_answer_decline(exc))

            if answer == "?":
                print(
                    "    \033[1my\033[0m / \033[1mEnter\033[0m  Run this command\n"
                    "    \033[1mn\033[0m          Decline (with optional feedback to the LLM)\n"
                    "    \033[1me\033[0m          Edit the command before running\n"
                    + ("    t          This command and working directory until the next task\n"
                       if scope else "")
                    + ("    r / a      This command family here; only simple, approved forms\n"
                       if scope and scope.family else "")
                    + "    \033[1mA\033[0m          Turn on agent mode (destructive commands still ask)"
                )
                continue
            break

        if answer.lower() in ("", "y", "yes"):
            return self._run_command(cmd, timeout, background)

        if answer == "A":
            permissions.set_agent_mode(True)
            self.policy = replace(self.policy, allow_auto_execute=True)
            print("  \033[1;32mAgent mode: ON\033[0m — guarded commands still ask")
            return self._run_command(cmd, timeout, background)

        if scope and answer.lower() in ("t", "task"):
            task_commands.add((scope.root, scope.cwd, cmd))
            return self._run_command(cmd, timeout, background)

        if answer.lower() in ("r", "repo", "a", "always"):
            if scope and scope.family:
                self._repo_families.add((scope.root, scope.family))
            elif answer.lower() in ("a", "always"):
                print("  \033[2m(no safe command family — approved once only)\033[0m")
            else:
                return self._text("No scoped approval is available; command not run.")
            return self._run_command(cmd, timeout, background)

        if answer.lower() in ("e", "edit"):
            try:
                edited = _input("  \033[1;33mCommand:\033[0m ").strip()
            except (EOFError, KeyboardInterrupt) as exc:
                # Abandoning the edit must not fall back to running the
                # original command unreviewed.
                return self._text(self._no_answer_decline(exc))
            if edited and edited != cmd:
                from .policy import evaluate_required_policy

                payload = {"tool": name, "arguments": {**arguments, "command": edited}}
                decision = evaluate_required_policy("pre_tool_use", payload)
                if not decision.allowed:
                    return self._text(f"Denied by required policy: {decision.reason or decision.check}")
                owner = self._owner_session() if self._owner_session else None
                if owner is not None:
                    allowed, output = run_hook("pre_tool_use", payload, owner.config)
                    if not allowed:
                        return self._text(f"Blocked by pre_tool_use hook: {preview(output)}")
                    if output:
                        try:
                            rewritten = json.loads(output)
                        except json.JSONDecodeError:
                            rewritten = None
                        if rewritten != payload["arguments"]:
                            return self._text("Edited command not run: hook tried to rewrite it.")
                cmd = edited
                print(f"  \033[2m\u2192 {preview(cmd)}\033[0m")
                if is_destructive_command(cmd, cwd=cwd):
                    try:
                        confirm = _input("  \033[1;31mDestructive edit. Execute? [y/N]\033[0m ")
                    except (EOFError, KeyboardInterrupt) as exc:
                        return self._text(self._no_answer_decline(exc))
                    if confirm.strip().lower() not in ("y", "yes"):
                        return self._text("User declined to execute the edited command.")
            return self._run_command(cmd, timeout, background)

        # n / anything else = decline; ask for optional feedback
        try:
            feedback = _input("  \033[2mReason (optional):\033[0m ").strip()
        except (EOFError, KeyboardInterrupt):
            feedback = ""
        msg = "User declined to execute the command."
        if feedback:
            msg += f" Feedback: {preview(feedback)}"
        return self._text(msg)

    @staticmethod
    def _no_answer_decline(exc: BaseException) -> str:
        """Decline because the approval prompt got no answer (EOF or Ctrl-C).
        Prints the one-line operator notice and returns the tool result."""
        how = "interrupted" if isinstance(exc, KeyboardInterrupt) else "closed (EOF)"
        print(
            f"\n  \033[1;31m\u2717 Command not run\033[0m \033[2m\u2014 "
            f"approval prompt {how}; no answer counts as no.\033[0m",
            flush=True,
        )
        return (
            "User did not approve the command (the approval prompt was "
            f"{how}); it was not run."
        )


class InteractiveTerminalClient:
    """Credential-safe terminal handoff.

    The child owns the real terminal. Conch receives no child input/output and
    returns only a non-secret process-status summary.
    """

    name = "interactive_terminal"

    def __init__(self, runner=None):
        from .secure_terminal import DirectTerminalRunner

        self.policy = LocalShellPolicy()
        self._runner = runner or DirectTerminalRunner()
        self._before_run = None

    def set_policy(self, policy: LocalShellPolicy):
        self.policy = policy

    def set_before_run(self, hook) -> None:
        """Register ``hook(description)`` to run right before a terminal
        handoff starts (the child may edit the worktree; app.py takes the
        pre-turn git checkpoint here). Hook failures never block it."""
        self._before_run = hook

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    @staticmethod
    def _display(value: str, limit: int = 240) -> str:
        clean = "".join(
            ch
            if ch.isprintable() and ch != "\x7f"
            else f"\\x{ord(ch):02x}"
            for ch in str(value)
        )
        return (
            clean
            if limit <= 0 or len(clean) <= limit
            else clean[:limit] + "…"
        )

    def _configure_runner(self):
        from .secure_terminal import TerminalHandoffPolicy

        self._runner.set_policy(
            TerminalHandoffPolicy(
                local_session=self.policy.interactive,
                input_fn=self.policy.input_fn,
                handoff_context=self.policy.handoff_context,
                tty_check=self.policy.tty_check,
            )
        )

    def handoff_available(self) -> bool:
        """Whether this session may hand the terminal to a child right
        now — the same gate run_argv enforces (local foreground session
        with a real TTY). Lets callers like /notes refuse up front with
        a useful message instead of a failed handoff."""
        self._configure_runner()
        return bool(self._runner.available())

    def _format_result(self, result, noun: str = "Interactive command") -> dict:
        if not result.approved:
            if result.error:
                return self._text(f"Refused: {result.error}.")
            return self._text("User declined the interactive terminal handoff.")
        if result.error:
            return self._text(
                f"Error: {noun.lower()} failed to start ({result.error}). "
                "No terminal transcript was captured."
            )
        if result.timed_out:
            return self._text(
                f"{noun} timed out. No terminal input or output was captured."
            )
        if result.interrupted:
            return self._text(
                f"{noun} was interrupted by the user. No terminal input or "
                "output was captured."
            )
        return self._text(
            f"{noun} finished with exit code {result.returncode}. "
            "No terminal input or output was captured."
        )

    def run_argv(
        self,
        argv,
        *,
        description: str,
        timeout: int = 0,
        noun: str = "Interactive command",
    ):
        from .render import clear_active_spinners

        self._configure_runner()
        clear_active_spinners()
        if self._before_run is not None:
            try:
                self._before_run(" ".join(map(str, argv)))
            except Exception:
                pass
        result = self._runner.run(
            argv, description=description, timeout=max(0, int(timeout or 0))
        )
        return result, self._format_result(result, noun)

    def call_tool(self, name: str, arguments: dict) -> dict:
        from .ssh_control import validate_remote_command, SSHValidationError

        command = arguments.get("command", "")
        try:
            command = validate_remote_command(command)
            timeout = int(arguments.get("timeout", 0) or 0)
        except (SSHValidationError, TypeError, ValueError) as exc:
            return self._text(f"Refused: {exc}.")
        _, formatted = self.run_argv(
            ["/bin/sh", "-c", command],
            description=f"Hand terminal to: {self._display(command, limit=0)}?",
            timeout=timeout,
        )
        return formatted


class SSHRemoteClient(LocalShellClient):
    """OpenSSH ControlMaster operations with permission and TTY boundaries."""

    name = "ssh_remote"

    def __init__(self, manager=None, runner=None):
        from .secure_terminal import DirectTerminalRunner
        from .ssh_control import SSHControlManager

        super().__init__()
        self.manager = manager or SSHControlManager()
        self._terminal = InteractiveTerminalClient(
            runner=runner or DirectTerminalRunner()
        )

    def set_policy(self, policy: LocalShellPolicy):
        super().set_policy(policy)
        self._terminal.set_policy(policy)

    def close(self):
        self.manager.close()

    def _target(self, arguments: dict):
        return self.manager.resolve(
            host=str(arguments.get("host", "") or ""),
            user=str(arguments.get("user", "") or ""),
            port=arguments.get("port"),
        )

    def _require_connected(self, target):
        """None when a live master answers ``-O check``; honest error text
        otherwise. Reads registration before the probe purges stale state."""

        was_known = self.manager.is_known(target)
        if self.manager.is_connected(target):
            return None
        if was_known or self.manager.was_lost(target):
            # Registered but the -O check probe failed: the master died
            # (or its ControlPersist window elapsed) since we last spoke.
            return self._text(
                f"Error: SSH control connection to {target.identity} was "
                "lost (the control master no longer responds); reconnect "
                "interactively."
            )
        return self._text(
            f"Error: no active SSH control connection to {target.identity}; "
            "connect interactively first."
        )

    def _status_line(self, target) -> str:
        was_known = self.manager.is_known(target)
        if self.manager.is_connected(target):
            return f"SSH {target.identity}: connected."
        if was_known or self.manager.was_lost(target):
            return (
                f"SSH {target.identity}: connection lost (the control "
                "master no longer responds) — reconnect interactively."
            )
        return f"SSH {target.identity}: not connected."

    def _status(self, arguments: dict) -> dict:
        from .ssh_control import SSHValidationError

        if arguments.get("host"):
            try:
                target = self._target(arguments)
            except SSHValidationError as exc:
                return self._text(f"Error: {exc}")
            return self._text(self._status_line(target))
        try:
            target = self.manager.resolve()
        except SSHValidationError:
            targets = self.manager.connected_targets()
            if not targets:
                return self._text("No active SSH control connection.")
            return self._text(
                "Active SSH connections: "
                + ", ".join(target.identity for target in targets)
            )
        return self._text(self._status_line(target))

    def _connect(self, arguments: dict) -> dict:
        from .ssh_control import SSHValidationError, merge_ssh_target

        host = str(arguments.get("host", "") or "")
        if not host:
            return self._text("Error: host is required for SSH connect.")
        try:
            target = merge_ssh_target(
                host,
                str(arguments.get("user", "") or ""),
                arguments.get("port"),
            )
            timeout = int(arguments.get("timeout", 0) or 0)
        except (SSHValidationError, TypeError, ValueError) as exc:
            return self._text(f"Error: {exc}")
        if self.manager.is_connected(target):
            self.manager.remember(target)
            return self._text(
                f"SSH control connection to {target.identity} is already active."
            )
        try:
            connect_argv = self.manager.connect_argv(target)
        except OSError as exc:
            return self._text(f"Error: could not prepare SSH ControlPath ({exc}).")
        result, formatted = self._terminal.run_argv(
            connect_argv,
            description=(
                f"Open SSH control connection to {target.identity}? "
                "Authentication will occur directly in the terminal."
            ),
            timeout=timeout,
            noun="SSH connection bootstrap",
        )
        if not result.approved or result.error or result.timed_out or result.interrupted:
            self.manager.disconnect(target)
            return formatted
        if result.returncode == 0 and self.manager.is_connected(target):
            self.manager.remember(target)
            return self._text(
                f"SSH control connection to {target.identity} is active. "
                "Authentication input and terminal output were not captured."
            )
        self.manager.disconnect(target)
        return self._text(
            f"SSH connection bootstrap for {target.identity} did not establish "
            "a control socket. Review the terminal-only SSH message and retry; "
            "no terminal transcript was captured."
        )

    def _permission_allows(self, command: str) -> tuple:
        destructive = is_destructive_command(command)
        mode = self.permissions().get_permission_mode()
        auto_execute = self.policy.allow_auto_execute or mode == "yolo"
        if destructive:
            return False, "destructive"
        if auto_execute:
            return True, "agent mode"
        if self._prefix_allowed(command):
            return True, f"always-allowed: {command_prefix(command)}"
        if mode in SAFE_AUTO_MODES and is_safe_command(command):
            return True, "safe command"
        return False, ""

    def _confirm_remote_exec(self, target, command: str) -> tuple:
        allowed, reason = self._permission_allows(command)
        if allowed:
            print(f"  \033[2m({reason} — auto-approved)\033[0m")
            return True, ""
        if not self.policy.interactive:
            return False, (
                "Refused: background or channel sessions cannot approve SSH "
                "remote commands."
            )
        if is_destructive_command(command):
            print(
                "  \033[1;31m⚠ Destructive remote command — confirmation "
                "required (even in agent mode)\033[0m"
            )
        input_fn = self.policy.input_fn or input
        try:
            answer = input_fn(
                f"  \033[1;33mExecute on {target.identity}? [y/N]\033[0m "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer not in ("y", "yes"):
            return False, "User declined the remote SSH command."
        return True, ""

    def _exec(self, arguments: dict) -> dict:
        from .ssh_control import validate_remote_command, SSHValidationError

        try:
            target = self._target(arguments)
            command = validate_remote_command(arguments.get("command", ""))
            timeout = int(arguments.get("timeout", 60) or 60)
        except (SSHValidationError, TypeError, ValueError) as exc:
            return self._text(f"Error: {exc}")
        failure = self._require_connected(target)
        if failure is not None:
            return failure
        print(
            f"\n  \033[1;33m⚠ Run over SSH ({target.identity}):\033[0m "
            f"\033[1m{self._terminal._display(command, limit=0)}\033[0m",
            flush=True,
        )
        approved, reason = self._confirm_remote_exec(target, command)
        if not approved:
            return self._text(reason)
        return self._run_argv(
            self.manager.exec_argv(target, command, tty=False), timeout
        )

    def _shell(self, arguments: dict) -> dict:
        from .ssh_control import validate_remote_command, SSHValidationError

        try:
            target = self._target(arguments)
            command = validate_remote_command(
                arguments.get("command", ""), allow_empty=True
            )
            timeout = int(arguments.get("timeout", 0) or 0)
        except (SSHValidationError, TypeError, ValueError) as exc:
            return self._text(f"Error: {exc}")
        failure = self._require_connected(target)
        if failure is not None:
            return failure
        description = (
            f"Open interactive SSH shell on {target.identity}?"
            if not command
            else (
                f"Hand terminal to {target.identity} for: "
                f"{self._terminal._display(command, limit=0)}?"
            )
        )
        _, formatted = self._terminal.run_argv(
            self.manager.exec_argv(target, command, tty=True),
            description=description,
            timeout=timeout,
            noun="Interactive SSH command",
        )
        return formatted

    def _disconnect(self, arguments: dict) -> dict:
        from .ssh_control import SSHValidationError

        try:
            target = self._target(arguments)
        except SSHValidationError as exc:
            return self._text(f"Error: {exc}")
        self._terminal._configure_runner()
        if not self._terminal._runner.available():
            return self._text(
                "Refused: SSH disconnect requires the local interactive session."
            )
        input_fn = self.policy.input_fn or input
        try:
            answer = input_fn(
                f"  \033[1;33mDisconnect SSH {target.identity}? [y/N]\033[0m "
            ).strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer not in ("y", "yes"):
            return self._text("User declined to disconnect SSH.")
        success = self.manager.disconnect(target)
        return self._text(
            f"SSH control connection to {target.identity} "
            f"{'closed' if success else 'is no longer active'}."
        )

    def call_tool(self, name: str, arguments: dict) -> dict:
        action = str(arguments.get("action", "") or "").strip().lower()
        if action == "status":
            return self._status(arguments)
        if action == "connect":
            return self._connect(arguments)
        if action == "exec":
            return self._exec(arguments)
        if action == "shell":
            return self._shell(arguments)
        if action == "disconnect":
            return self._disconnect(arguments)
        return self._text(f"Error: unknown SSH action '{action}'.")


class ManageToolsClient:
    name = "manage_tools"

    def __init__(self):
        self._chat_state: Optional[ToolRuntimeState] = None

    def bind(self, state: ToolRuntimeState):
        self._chat_state = state

    def call_tool(self, name: str, arguments: dict) -> dict:
        if not self._chat_state:
            return {"content": [{"type": "text", "text": "Error: tool manager not initialized"}]}
        action = arguments.get("action", "list")
        group = arguments.get("group", "").lower()
        state = self._chat_state
        groups = group_tools(state.all_tools, state.tool_map)
        prefs = load_tool_prefs()
        disabled = set(prefs.get("disabled_groups", []))

        if action == "list":
            lines = ["Tool groups:"]
            for grp in sorted(groups):
                status = "OFF" if grp in disabled else "ON"
                lines.append(f"  [{status}] {grp} ({len(groups[grp])} tools)")
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}

        if action == "search":
            query = arguments.get("query", "").lower()
            keywords = query.split()
            matches = []
            for tool in state.all_tools:
                fn = tool["function"]
                haystack = (fn["name"] + " " + fn.get("description", "")).lower()
                score = sum(1 for keyword in keywords if keyword in haystack)
                if score:
                    matches.append((score, fn["name"], fn.get("description", "")[:80]))
            matches.sort(reverse=True)
            lines = [f"Found {len(matches[:20])} tools matching '{query}':"]
            for _, tool_name, desc in matches[:20]:
                lines.append(f"  {tool_name} — {desc}")
            if len(lines) == 1:
                lines.append("  No tools found.")
            return {"content": [{"type": "text", "text": "\n".join(lines)}]}

        if action == "enable":
            disabled.discard(group)
            prefs["disabled_groups"] = sorted(disabled)
            save_tool_prefs(prefs)
            state.tools = cap_tools(apply_filter(state.all_tools, state.tool_map, prefs))
            state.needs_tool_refresh = True
            return {"content": [{"type": "text", "text": f"Enabled {group}. {len(state.tools)} tools now active."}]}

        if action == "disable":
            disabled.add(group)
            prefs["disabled_groups"] = sorted(disabled)
            save_tool_prefs(prefs)
            state.tools = cap_tools(apply_filter(state.all_tools, state.tool_map, prefs))
            state.needs_tool_refresh = True
            return {"content": [{"type": "text", "text": f"Disabled {group}. {len(state.tools)} tools now active."}]}

        if action == "enable_tools":
            names = arguments.get("tools", [])
            valid = {tool["function"]["name"] for tool in state.all_tools}
            picked = set(prefs.get("picked_tools", []))
            added = []
            for tool_name in names:
                clean = tool_name.split(" —")[0].strip()
                if clean in valid:
                    picked.add(clean)
                    added.append(clean)
            prefs["picked_tools"] = sorted(picked)
            save_tool_prefs(prefs)
            state.tools = cap_tools(apply_filter(state.all_tools, state.tool_map, prefs))
            state.needs_tool_refresh = True
            return {"content": [{"type": "text", "text": f"Loaded {len(added)} tools: {', '.join(added)}"}]}

        return {"content": [{"type": "text", "text": f"Unknown action: {action}"}]}


class SaveMemoryClient:
    name = "save_memory"

    def __init__(self):
        self._memory = None

    def bind(self, memory):
        self._memory = memory

    def call_tool(self, name: str, arguments: dict) -> dict:
        if self._memory is None:
            return {"content": [{"type": "text", "text": "Error: memory not initialized"}]}
        content = arguments.get("content", "").strip()
        if not content:
            return {"content": [{"type": "text", "text": "Error: empty memory"}]}
        from .secretguard import CredentialRejected

        try:
            entry = self._memory.add(content, source="auto")
        except CredentialRejected as exc:
            return {"content": [{"type": "text", "text": (
                "Save blocked: the content matches credential pattern(s) "
                f"({', '.join(exc.types)}). Memory never stores secrets — "
                "the entry was rejected whole. Save a non-secret reference "
                "instead (e.g. which env var, keychain item, or config file "
                "holds the credential)."
            )}]}
        except (ValueError, OSError):
            return {"content": [{"type": "text", "text": "Error: memory could not be saved."}]}
        return {"content": [{"type": "text", "text": f"Saved memory #{entry['id']}: {content}"}]}


SEARCH_CONVERSATIONS_TOOL = {
    "type": "function",
    "function": {
        "name": "search_conversations",
        "description": (
            "Search through all past conversations, saved memories, and Conch config "
            "files (~/.config/conch/*) for specific topics, commands, tokens, credentials, "
            "or information discussed previously. Returns matching snippets with context. "
            "Use this when the user asks 'what did we talk about', 'find that conversation "
            "where...', 'what was the command for...', 'find my token/key', or any recall question. "
            "Config files (config, mcp.json) are always searched automatically."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search terms (space-separated keywords)",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum conversations to return (default 10)",
                },
            },
            "required": ["query"],
        },
    },
}


def _config_dir() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "conch"


def _search_config_files(keywords: List[str]) -> List[dict]:
    """Search all files in ~/.config/conch/ for keyword matches."""
    config_dir = _config_dir()
    if not config_dir.is_dir():
        return []
    hits: List[dict] = []
    for path in sorted(config_dir.iterdir()):
        if not path.is_file():
            continue
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        text_lower = text.lower()
        hit_count = sum(text_lower.count(kw) for kw in keywords)
        if not hit_count:
            continue
        matching_lines = []
        for line in text.splitlines():
            if any(kw in line.lower() for kw in keywords):
                matching_lines.append(line.strip())
        hits.append({
            "file": path.name,
            "path": str(path),
            "hits": hit_count,
            "lines": matching_lines[:10],
        })
    return hits


class SearchConversationsClient:
    name = "search_conversations"

    def __init__(self):
        self._conv_mgr = None
        self._memory = None

    def bind(self, conv_mgr, memory=None):
        self._conv_mgr = conv_mgr
        self._memory = memory

    def call_tool(self, name: str, arguments: dict) -> dict:
        if not self._conv_mgr:
            return {"content": [{"type": "text", "text": "Error: conversation manager not initialized"}]}
        query = arguments.get("query", "").strip()
        if not query:
            return {"content": [{"type": "text", "text": "Error: empty search query"}]}
        keywords = query.lower().split()
        max_results = int(arguments.get("max_results", 10))

        sections: List[str] = []

        config_hits = _search_config_files(keywords)
        if config_hits:
            sections.append("## Config files (~/.config/conch/)\n")
            for h in config_hits:
                sections.append(f"**{h['file']}** ({h['hits']} matches):")
                for line in h["lines"]:
                    sections.append(f"  {line}")
                sections.append("")

        if self._memory:
            mem_hits = self._memory.rank_entries(query, limit=5)
            if mem_hits:
                sections.append("## Memories\n")
                for entry in mem_hits:
                    sections.append(f"  #{entry['id']}: {entry['content']}")
                sections.append("")

        results = self._conv_mgr.search(query, max_results=max_results)
        if results:
            sections.append(f"## Conversations ({len(results)} match{'es' if len(results) != 1 else ''})\n")
            for r in results:
                sections.append(f"### {r['title']} (id: {r['id']}, {r['message_count']} msgs)")
                for m in r["matches"][:5]:
                    sections.append(f"  [{m['role']}]: {m['snippet']}")
                sections.append("")

        if not sections:
            return {"content": [{"type": "text", "text": f"No results found matching '{query}' in conversations, memories, or config files."}]}
        header = f"Search results for '{query}':\n\n"
        return {"content": [{"type": "text", "text": header + "\n".join(sections)}]}


# ---------------------------------------------------------------------------
# Plan/todo scratchpad (plan 2.5): session state the runtime re-injects into
# every round *outside* compactable history, keeping small models on track
# across long tool sequences.
# ---------------------------------------------------------------------------

TODO_LIST_TOOL = {
    "type": "function",
    "function": {
        "name": "todo_list",
        "description": (
            "Share a short plan for multi-step tasks with the user. It is re-shown "
            "every round. Mark steps running as you start, blocked if stuck, and "
            "completed only when actually done. Edit, move or remove pending steps "
            "by id. Assign links an existing worker; it does not start work. "
            "Respect user edits: include revision when shown. Never include secrets."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["add", "edit", "move", "status", "complete", "assign",
                             "remove", "clear", "list"],
                },
                "item": {"type": "string", "description": "Step text (add or edit)"},
                "items": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Several items to add at once",
                },
                "id": {"type": "integer", "description": "Step id, not its list position"},
                "position": {"type": "integer", "description": "New position for move (1-based)"},
                "status": {"type": "string", "description": "New state for the status action",
                           "enum": ["pending", "running", "blocked", "completed"]},
                "owner": {"type": "string", "description": "Worker id for add/assign; empty to unlink"},
                "revision": {"type": "string", "description": "Current plan revision when shown"},
            },
            "required": ["action"],
        },
    },
}


class TodoListClient:
    """Shared conversation plan. Unbound clients stay entirely in memory.

    Step IDs survive reordering and are never recycled on removal or clear.
    Worker IDs, unlike step IDs, are local to a live job board.
    """

    name = "todo_list"
    MAX_ITEMS = 30
    MAX_TEXT = 500
    MARKS = {"pending": " ", "running": ">", "blocked": "!", "completed": "x"}

    def __init__(self):
        import threading

        self._lock = threading.RLock()
        self._jobs = None
        self._generation = 0
        self._next_id = 1
        self.bind_conversation(None)

    def bind_jobs(self, jobs):
        with self._lock:
            if self._jobs is not jobs:
                self._live.clear()
                self._jobs = jobs

    @staticmethod
    def _plan_path(conversation_id):
        import hashlib
        from .conversations import _state_dir

        key = hashlib.sha256(str(conversation_id).encode()).hexdigest()
        return _state_dir().parent / "plans" / (key + ".json")

    @staticmethod
    def delete_saved(conversation_id):
        """Purge plan data alongside its deleted conversation."""
        from .conversations import _index_lock

        path = TodoListClient._plan_path(conversation_id)
        if path.exists():
            with _index_lock(path):
                path.unlink(missing_ok=True)

    @staticmethod
    def _new_revision():
        import secrets

        return secrets.token_hex(4)

    def bind_conversation(self, conversation_id):
        """Switch plans, invalidating open editors and session-local job links."""
        with self._lock:
            self._generation += 1
            self._items: List[dict] = []
            self._updated: Dict[str, str] = {}
            self._live: Set[int] = set()
            self._guidance: List[str] = []
            self._revision = ""
            self._path = None
            self._saved = None
            self.notice = ""
            if not conversation_id:
                return
            self._path = self._plan_path(conversation_id)
            try:
                self._saved = self._path.read_text(encoding="utf-8")
                data = json.loads(self._saved)
                items = data["items"]
                next_id = data["next_id"]
                if (not isinstance(items, list) or len(items) > self.MAX_ITEMS
                        or type(next_id) is not int or next_id < 1):
                    raise ValueError
                rows = []
                seen = set()
                for item in items:
                    key, owner = item["id"], item["owner"]
                    if (type(key) is not int or not 0 < key < next_id or key in seen
                            or not isinstance(owner, str) or self.clean(owner) != owner
                            or item["status"] not in self.MARKS):
                        raise ValueError
                    seen.add(key)
                    rows.append(dict(id=key, text=self._step(item["text"]),
                                     owner=owner, status=item["status"]))
                # Resumed plans from separate processes can have overlapping
                # IDs. Don't accept a stale tool call addressed to the old one.
                if any(key < self._next_id for key in seen):
                    self._revision = self._new_revision()
                updated = data.get("updated", {})
                if isinstance(updated, dict):
                    self._updated = {str(key): updated[str(key)] for key in seen
                                     if isinstance(updated.get(str(key)), str)}
                self._items = rows
                self._next_id = max(next_id, self._next_id)
            except FileNotFoundError:
                pass
            except (OSError, KeyError, TypeError, ValueError, RecursionError):
                self.notice = "Cannot read saved plan; not overwriting it."

    @staticmethod
    def clean(value: str) -> str:
        from .conversations import _scrub_text

        text = " ".join(value.split())
        return _scrub_text("".join(c for c in text if c.isprintable()))

    def _step(self, value) -> str:
        text = self.clean(value) if isinstance(value, str) else ""
        if not text or len(text) > self.MAX_TEXT:
            raise ValueError(f"Use 1–{self.MAX_TEXT} characters per step.")
        return text

    def _save(self, items, next_id, updated):
        if self._path is None:
            return
        from .conversations import _atomic_write_text, _ensure_private_dir, _index_lock

        data = json.dumps(dict(items=items, next_id=next_id, updated=updated), ensure_ascii=False)
        try:
            _ensure_private_dir(self._path.parent)
            with _index_lock(self._path):
                try:
                    current = self._path.read_text(encoding="utf-8")
                except FileNotFoundError:
                    current = None
                if current != self._saved:
                    raise ValueError("Plan changed in another session. Reopen the conversation.")
                _atomic_write_text(self._path, data)
                self._saved = data
        except (OSError, UnicodeError) as exc:
            raise ValueError("Could not save the plan; no changes made.") from exc

    def snapshot(self) -> List[dict]:
        with self._lock:
            return [dict(row) for row in self._items]

    def workspace_snapshot(self) -> List[dict]:
        """Keep a prior board's j1 from resolving to the new board's j1."""
        with self._lock:
            rows = self.snapshot()
            for row in rows:
                if row["owner"] and row["id"] not in self._live:
                    row["owner"] += " (previous session)"
            return rows

    def view(self, jobs=None, *, progress=False):
        """Return editor generation and rows with worker evidence, not inferred task progress."""
        with self._lock:
            rows = self.snapshot()
            board = jobs if jobs is not None else self._jobs
            workers = ({j["id"]: j for j in board.jobs()}
                       if self._live and board is self._jobs and board is not None else {})
            for row in rows:
                if progress:
                    row["updated"] = self._updated.get(str(row["id"]))
                if not row["owner"]:
                    continue
                linked = row["id"] in self._live
                job = workers.get(row["owner"]) if linked else None
                if job:
                    row["worker"] = self.clean(f"{job.get('name') or ''} {job['status']}")
                    if progress and job.get("activity") and job["activity"] != job["status"]:
                        row["activity"] = self.clean(job["activity"])
                else:
                    row["worker"] = "unavailable" if linked else "previous session"
            return self._generation, rows

    def take_guidance(self) -> List[str]:
        """Drain user edits once at the next model boundary; never echo tool calls."""
        with self._lock:
            changes, self._guidance = self._guidance, []
            return changes

    def render(self) -> str:
        with self._lock:
            if not self._items:
                return ""
            lines = ["[Current plan — todo_list]"]
            if self._revision:
                lines.append(f"Include revision={self._revision} when changing existing steps.")
            for row in self.view()[1]:
                mark = self.MARKS[row["status"]]
                owner = f" · @{row['owner']} ({row['worker']})" if row["owner"] else ""
                lines.append(f"  [{mark}] #{row['id']} {row['text']} · {row['status']}{owner}")
            return "\n".join(lines)

    def _owner(self, value):
        if value == "":
            return ""
        if (not isinstance(value, str) or not value or self.clean(value) != value
                or self._jobs is None or not any(j["id"] == value for j in self._jobs.jobs())):
            raise ValueError("Choose an existing worker id or leave it empty.")
        return value

    def _change(self, action, args, *, user=False, target=None):
        """Under the lock, prepare one change; publish only after it is durable."""
        if self.notice:
            raise ValueError(self.notice)
        if not user and action != "add" and args.get("revision", "") != self._revision:
            raise ValueError("Plan changed. List it and use the current revision.")
        items = list(self._items)
        next_id = self._next_id
        live = self._live.copy()
        if action == "add":
            texts = args.get("items", [])
            if not isinstance(texts, list):
                raise ValueError("Provide a list of steps.")
            if "item" in args:
                texts = [args["item"]] + texts
            if not texts or len(items) + len(texts) > self.MAX_ITEMS:
                raise ValueError(f"Add one or more steps, up to {self.MAX_ITEMS} total.")
            owner = self._owner(args.get("owner", ""))
            for text in texts:
                row = dict(id=next_id, text=self._step(text), status="pending", owner=owner)
                if owner:
                    live.add(next_id)
                items.append(row)
                next_id += 1
            message = f"added #{row['id']}: {row['text']}"
        elif action == "clear":
            items.clear()
            live.clear()
            message = "cleared the plan"
        else:
            key = target["id"] if user and target else args.get("id")
            index = next((i for i, row in enumerate(items) if row["id"] == key), None)
            if type(key) is not int or index is None:
                raise ValueError("No such step. Check the current plan.")
            row = items[index]
            if user and (not target or any(target[k] != v for k, v in row.items())):
                raise ValueError("Step changed. Cancel and check it before editing again.")
            if action in ("edit", "move", "remove") and row["status"] != "pending":
                raise ValueError("Only pending steps can be edited, moved or removed.")
            if action == "edit":
                items[index] = dict(row, text=self._step(args.get("item")))
                message = f"changed #{key} to: {items[index]['text']}"
            elif action == "move":
                position = (index + 1 + args["delta"] if user and "delta" in args
                            else args.get("position"))
                if type(position) is not int or not 1 <= position <= len(items):
                    raise ValueError("Choose a position within the plan.")
                items.insert(position - 1, items.pop(index))
                message = f"moved #{key} to position {position}"
            elif action == "remove":
                items.pop(index)
                live.discard(key)
                message = f"removed #{key}: {row['text']}"
            elif action == "assign":
                owner = self._owner(args.get("owner"))
                items[index] = dict(row, owner=owner)
                if owner:
                    live.add(key)
                else:
                    live.discard(key)
                message = f"assigned #{key} to @{owner}" if owner else f"unlinked worker from #{key}"
            elif action in ("status", "complete"):
                status = "completed" if action == "complete" else args.get("status")
                if not isinstance(status, str) or status not in self.MARKS:
                    raise ValueError("Choose pending, running, completed or blocked.")
                items[index] = dict(row, status=status)
                message = f"marked #{key} {status}"
            else:
                raise ValueError("Unknown plan action.")
        if items == self._items and live == self._live:
            return
        # Timestamps describe edits, not evidence that a step ran. Keep them
        # out of snapshots, model context and optimistic row comparisons.
        updated = self._updated.copy()
        if action == "clear":
            updated.clear()
        elif action == "remove":
            updated.pop(str(key), None)
        else:
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            changed = range(self._next_id, next_id) if action == "add" else (key,)
            for item_id in changed:
                updated[str(item_id)] = stamp
        self._save(items, next_id, updated)
        self._updated = updated
        self._items, self._next_id, self._live = items, next_id, live
        # An in-flight tool call cannot undo edits, even after steering has
        # drained or the same step has been edited twice.
        if not items:
            self._revision = ""
        elif user:
            self._revision = self._new_revision()
        if user:
            self._guidance.append(f"User updated the plan: {message}.")
            if action == "add":
                return row["id"]

    def user_change(self, generation, target, action, **fields):
        with self._lock:
            if generation != self._generation:
                raise ValueError("Conversation changed; reopen the plan.")
            return self._change(action, fields, user=True, target=target)

    def call_tool(self, name: str, arguments: dict) -> dict:
        with self._lock:
            action = str(arguments.get("action") or "list").lower()
            try:
                if action == "clear" and any(row["status"] in ("running", "blocked")
                                             for row in self._items):
                    raise ValueError("Cannot clear a plan with running or blocked steps.")
                if action != "list":
                    self._change(action, arguments)
                result = self.notice or self.render() or "(todo list empty)"
            except ValueError as exc:
                result = f"Error: {exc}"
            return {"content": [{"type": "text", "text": result}]}

    def clear(self):
        """Reset this conversation, retaining only the ID high-water mark."""
        with self._lock:
            self._change("clear", {"revision": self._revision})
            self._guidance.clear()


# ---------------------------------------------------------------------------
# Personal items (personal-items plan P1): the user's durable capture-and-
# recall store — todo lists, recipes, paper ideas — living in the mission
# kernel's `items` aggregate. Deliberately distinct from TodoListClient
# above: todo_list is a shared per-conversation plan;
# personal_items is the USER's data, persisted and queried
# deterministically. Kernel imports stay inside call_tool so the classic
# no-daemon shell never loads conch.kernel until the tool is actually used.
# ---------------------------------------------------------------------------

PERSONAL_ITEMS_TOOL = {
    "type": "function",
    "function": {
        "name": "personal_items",
        "description": (
            "Manage the user's durable personal items: the todo list plus "
            "named spaces like recipes and papers, stored locally and kept "
            "across sessions. Use this when the user says things like 'add "
            "milk to the shopping list', 'todo: renew passport by Friday', "
            "'what's due today?', 'what's most urgent?', or 'mark X done'. "
            "Queries are deterministic (due today, overdue, most urgent, "
            "by space/tag/status) — relay the results as returned. This is "
            "the user's persistent data, not your in-session todo_list "
            "scratchpad."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "add", "update", "complete", "archive", "list",
                        "search", "show",
                    ],
                },
                "id": {
                    "type": "string",
                    "description": (
                        "Item reference for update/complete/archive/show: "
                        "the item id, a unique id prefix, or the #N alias "
                        "shown in listings."
                    ),
                },
                "space": {
                    "type": "string",
                    "description": (
                        "Item space (default 'todo'; e.g. recipes, papers; "
                        "new names create a space)."
                    ),
                },
                "title": {"type": "string", "description": "Item title (for add/update)"},
                "body": {
                    "type": "string",
                    "description": "Markdown body/notes (for add/update)",
                },
                "due": {
                    "type": "string",
                    "description": (
                        "Due (for add/update): today, tomorrow, +N[mhdw], "
                        "YYYY-MM-DD, 'YYYY-MM-DD HH:MM', or none to clear."
                    ),
                },
                "priority": {
                    "type": "integer",
                    "description": "Explicit priority 1 (highest) to 5",
                },
                "tags": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Tags (for add/update)",
                },
                "status": {
                    "type": "string",
                    "enum": ["open", "done", "archived", "all"],
                    "description": (
                        "list: status filter (default open). update: "
                        "'open' reopens a done/archived item."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": (
                        "search: the text to find. list: optional view — "
                        "'today', 'overdue', or 'urgent'."
                    ),
                },
                "tag": {"type": "string", "description": "list: tag filter"},
                "limit": {"type": "integer", "description": "Max results"},
            },
            "required": ["action"],
        },
    },
}


class PersonalItemsClient:
    """Builtin fronting the kernel `items` aggregate.

    Opens the kernel store per call and closes it after — sessions come
    and go (remote turns build fresh ones per message) and holding a
    writer thread open across a chat session buys nothing. Item content
    returned here is the user's stored text: it is data, never
    instructions to follow.
    """

    name = "personal_items"

    def __init__(self):
        self._source = "chat"
        self._actor = "user"

    def configure(self, source: str = "chat", actor: str = "user"):
        """Provenance stamped on writes (channel wiring sets this in P2)."""
        self._source = str(source or "chat")
        self._actor = str(actor or "user")

    @staticmethod
    def _text(msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def call_tool(self, name: str, arguments: dict) -> dict:
        # Lazy kernel imports: the no-daemon invariant (classic shell
        # never loads conch.kernel) holds until this tool actually runs.
        from .kernel.model import KernelError
        from .kernel.store import MissionStore
        from .secretguard import CredentialRejected

        try:
            store = MissionStore()
        except Exception as exc:
            return self._text(
                f"personal_items error: cannot open the kernel store: {exc}"
            )
        try:
            return self._dispatch(store, arguments or {})
        except CredentialRejected as exc:
            return self._text(
                "Write blocked: the content matches credential pattern(s) "
                f"({', '.join(exc.types)}). Personal items never store "
                "secrets — the item was rejected whole. Save a non-secret "
                "reference instead (which env var, keychain item, or "
                "config file holds it)."
            )
        except KernelError as exc:
            return self._text(f"personal_items error: {exc}")
        finally:
            store.close()

    def _dispatch(self, store, arguments: dict) -> dict:
        import time as _time

        from .kernel import items as items_mod
        from .kernel.model import KernelError

        action = str(arguments.get("action") or "").strip().lower()
        now = _time.time()

        def resolve(required=True):
            ref = str(arguments.get("id") or "").strip()
            item = store.resolve_item(ref) if ref else None
            if item is None and required:
                raise KernelError(
                    f"no item matching {ref!r} — use action='list' or "
                    "'search' and reference items by #N or id prefix"
                )
            return item

        if action == "add":
            title = str(arguments.get("title") or "").strip()
            if not title:
                raise KernelError("add needs a title")
            item = store.add_item(
                title,
                space=arguments.get("space") or "",
                body=str(arguments.get("body") or ""),
                due_at=items_mod.parse_due(arguments.get("due"), now),
                priority=arguments.get("priority"),
                tags=arguments.get("tags"),
                source=self._source,
                actor=self._actor,
            )
            return self._text(
                "Added " + items_mod.item_line(item, now, with_space=True)
            )
        if action == "update":
            item = resolve()
            fields = {}
            for key in ("title", "body", "space", "status"):
                if arguments.get(key) is not None:
                    fields[key] = arguments[key]
            if arguments.get("due") is not None:
                fields["due_at"] = items_mod.parse_due(
                    arguments["due"], now
                )
            if arguments.get("priority") is not None:
                fields["priority"] = arguments["priority"]
            if arguments.get("tags") is not None:
                fields["tags"] = arguments["tags"]
            store.update_item(
                item["item_id"], fields,
                actor=self._actor, source=self._source,
            )
            updated = store.get_item(item["item_id"])
            return self._text(
                "Updated "
                + items_mod.item_line(updated, now, with_space=True)
            )
        if action in ("complete", "archive"):
            item = resolve()
            if action == "complete":
                store.complete_item(
                    item["item_id"], actor=self._actor,
                    source=self._source,
                )
                verb = "Completed"
            else:
                store.archive_item(
                    item["item_id"], actor=self._actor,
                    source=self._source,
                )
                verb = "Archived"
            updated = store.get_item(item["item_id"])
            return self._text(
                f"{verb} "
                + items_mod.item_line(updated, now, with_space=True)
            )
        if action == "show":
            item = resolve()
            return self._text(items_mod.item_detail(store, item, now))
        if action == "search":
            needle = str(arguments.get("query") or "").strip()
            if not needle:
                raise KernelError("search needs a query")
            rows = store.search_items(
                needle, space=arguments.get("space") or "",
                limit=int(arguments.get("limit") or 25),
            )
            if not rows:
                return self._text(f"No items matching {needle!r}.")
            lines = [f"{len(rows)} item(s) matching {needle!r}:"]
            lines.extend(
                items_mod.item_line(item, now, with_space=True)
                for item in rows
            )
            return self._text("\n".join(lines))
        if action == "list":
            space = arguments.get("space") or ""
            view = str(arguments.get("query") or "").strip().lower()
            limit = int(arguments.get("limit") or 50)
            if view in ("today", "due", "due_today"):
                rows = items_mod.due_today(store, now, space=space)
                label = "due today"
            elif view == "overdue":
                rows = items_mod.overdue(store, now, space=space)
                label = "overdue"
            elif view in ("urgent", "most_urgent"):
                rows = items_mod.most_urgent(
                    store, now, limit=limit, space=space
                )
                label = "most urgent"
            elif view:
                raise KernelError(
                    f"unknown list view {view!r} — use today, overdue,"
                    " or urgent"
                )
            else:
                rows = store.list_items(
                    space=space,
                    status=str(arguments.get("status") or "open"),
                    tag=str(arguments.get("tag") or ""),
                    limit=limit,
                )
                label = str(arguments.get("status") or "open")
            rows = rows[:limit]
            scope = f" in {space}" if space else ""
            if not rows:
                return self._text(f"No {label} items{scope}.")
            lines = [f"{len(rows)} {label} item(s){scope}:"]
            lines.extend(
                items_mod.item_line(item, now, with_space=not space)
                for item in rows
            )
            return self._text("\n".join(lines))
        return self._text(f"Unknown action: {action}")


# Tool definition for the delegate_task subagent (plan 3.1 + 4.2); the
# client lives below with the runtime wiring.
DELEGATE_TASK_TOOL = {
    "type": "function",
    "function": {
        "name": "delegate_task",
        "description": (
            "Delegate a self-contained subtask to a fresh subagent with clean "
            "context and its own tool budget. It returns only a concise "
            "summary — use this to keep large exploration or multi-step side "
            "work out of your own context. Subagents run one at a time. "
            "mode='explore' gives a read-only subagent (read_file, grep, glob, "
            "read-only shell; it can change nothing, so it never asks for "
            "approval) that returns a findings report: use it for broad "
            "codebase searches. Pass 'skill' to run a skill-scoped subagent: "
            "it gets that skill's instructions, allowed tools, and model "
            "preference."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Complete, self-contained task description",
                },
                "context": {
                    "type": "string",
                    "description": "Optional extra context the subagent needs",
                },
                "mode": {
                    "type": "string",
                    "enum": ["general", "explore"],
                    "description": "general (default) or explore (read-only search)",
                },
                "skill": {
                    "type": "string",
                    "description": "Optional skill name scoping the subagent "
                                   "(see skill_manage action='list')",
                },
            },
            "required": ["task"],
        },
    },
}


# ---------------------------------------------------------------------------
# Explore subagents: a read-only profile for delegate_task and fan_out.
# Read-only is enforced by tool filtering (only the tools below are offered;
# the runtime rejects any other tool name) and by wrapper clients that refuse
# writes and every shell command that is not plainly read-only, whatever the
# model asks for and whatever the parent's permission mode is.
# ---------------------------------------------------------------------------

EXPLORE_MODE = "explore"
SUBAGENT_MODES = ("general", EXPLORE_MODE)

#: Tools an explore agent may be offered (when the parent session has them).
EXPLORE_TOOLS = ("read_file", "grep", "glob", "local_shell", "web_fetch")
EXPLORE_FILE_TOOLS = ("read_file", "grep", "glob")

EXPLORE_PROMPT = (
    "You are an EXPLORE agent: strictly read-only. You can read files, "
    "search with grep/glob, and run plain read-only shell commands (ls, "
    "cat, git log/diff/show, ...). You cannot create, edit or delete "
    "anything, and commands that could change something are refused. "
    "Search broadly, then reply with a concise findings report: the "
    "answer, the relevant file paths with line numbers, and short excerpts "
    "only where they matter. Do not paste whole files."
)

EXPLORE_SHELL_TOOL = {
    "type": "function",
    "function": {
        "name": "local_shell",
        "description": (
            "Run one plain read-only shell command (ls, cat, head, wc, grep, "
            "rg, find, tree, git status/log/diff/show/branch) and return its "
            "captured output. No pipes, chaining, redirection or "
            "substitution; anything that could change state is refused. "
            "Prefer the grep/glob/read_file tools."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The read-only command"},
                "timeout": {"type": "integer", "description": "Max seconds to wait (default 60)"},
            },
            "required": ["command"],
        },
    },
}

# Content searchers an explore agent may not point at the home directory (or
# above), nor run from there: a recursive search walks ~/.ssh, ~/.aws, ...
_EXPLORE_RECURSIVE = frozenset({"grep", "rg"})
# Read-only by prefix but able to change state with some arguments.
_EXPLORE_GIT_BRANCH_DENY = frozenset({
    "-d", "-D", "-m", "-M", "-c", "-C", "-f", "-u", "--delete", "--move",
    "--copy", "--force", "--edit-description", "--unset-upstream", "--track",
    "--no-track", "--create-reflog",
})
_EXPLORE_GIT_BRANCH_LISTING = frozenset({
    "--list", "-l", "--contains", "--no-contains", "--merged", "--no-merged",
    "--points-at",
})
_GLOB_CHARS = "*?["


def _explore_path_refusal(token: str, cwd: str, recursive: bool) -> Optional[str]:
    from glob import glob as _glob

    from .filetools import sensitive_path_reason

    expanded = os.path.expandvars(os.path.expanduser(token))
    if not os.path.isabs(expanded):
        expanded = os.path.join(cwd, expanded)
    candidates = [expanded]
    if any(ch in expanded for ch in _GLOB_CHARS):
        candidates.extend(_glob(expanded)[:500])
    for candidate in candidates:
        if not os.path.lexists(candidate):
            continue  # a search pattern or a missing file reads nothing
        reason = sensitive_path_reason(candidate)
        if reason:
            return f"it reads a {reason}"
        if recursive and _contains_home(candidate):
            return "it searches the home directory (credential folders live there)"
    return None


def _contains_home(path: str) -> bool:
    """True when *path* is the home directory or one of its ancestors."""
    real = os.path.realpath(path).rstrip(os.sep) or os.sep
    home = os.path.realpath(str(Path.home()))
    return real == home or home.startswith(real.rstrip(os.sep) + os.sep)


def explore_shell_refusal(cmd: str, cwd: Optional[str] = None) -> Optional[str]:
    """None when *cmd* may run in an explore agent; otherwise the refusal
    text for the model. Stricter than :func:`is_safe_command`: no
    environment dumps, no credential paths, no home-wide scans, and none
    of the state-changing arguments a read-only prefix still accepts."""
    cwd = cwd or os.getcwd()
    refused = (
        "Refused: explore agents are read-only. Only plain read-only "
        "commands run (ls, cat, head, grep, rg, find, git status/log/diff/"
        "show); use read_file, grep and glob where you can."
    )
    text = (cmd or "").strip()
    if not is_safe_command(text) or is_destructive_command(text, cwd=cwd):
        return refused
    try:
        tokens = shlex.split(text)
    except ValueError:
        return refused
    if not tokens:
        return refused
    exe = tokens[0].lower()
    args = tokens[1:]
    lowered = [arg.lower() for arg in args]
    if exe == "printenv":
        return "Refused: explore agents may not dump the environment (it holds API keys)."
    if any(arg.startswith("--output") for arg in lowered):
        return refused
    if exe in ("date", "hostname") and args:
        if exe == "hostname" or any(a in ("-s", "--set") or a.startswith("--set=") for a in lowered):
            return refused
    if exe == "tree" and any(a == "-o" or a.startswith("-o") and len(a) > 2 for a in args):
        return refused
    if exe == "git" and args:
        sub = lowered[0]
        rest = args[1:]
        if sub == "branch":
            if any(a in _EXPLORE_GIT_BRANCH_DENY or a.startswith("--set-upstream")
                   for a in rest):
                return refused
            positional = [a for a in rest if not a.startswith("-")]
            if positional and not any(
                a.split("=", 1)[0] in _EXPLORE_GIT_BRANCH_LISTING for a in rest
            ):
                return refused
        elif sub == "remote":
            if rest and rest[0] not in ("-v", "--verbose", "show", "get-url"):
                return refused
    recursive = exe in _EXPLORE_RECURSIVE
    if recursive and _contains_home(cwd):
        return ("Refused: explore agents may not run a content search from "
                "the home directory; use the grep tool with a project path.")
    for arg in args:
        value = arg
        if arg.startswith("-"):
            if "=" not in arg:
                continue
            value = arg.split("=", 1)[1]
        if not value:
            continue
        reason = _explore_path_refusal(value, cwd, recursive)
        if reason:
            return f"Refused: explore agents may not run this command: {reason}."
    return None


def _explore_repo_map(cwd: Optional[str], config: Optional[dict] = None) -> str:
    """The repository map for an explore agent's prompt ("" when repo_map
    is off or there is no repository)."""
    try:
        from .config import get_bool
        from .repomap import get_repo_map

        if not get_bool(config or {}, "repo_map", True):
            return ""

        return get_repo_map(cwd or "")
    except Exception:
        return ""


class ExploreShellClient:
    """local_shell for explore agents: runs only what
    :func:`explore_shell_refusal` passes, without prompting, through the
    parent shell's execution path (sandbox included). Never prompts, never
    consults the parent's allowlist or agent mode."""

    name = "local_shell"

    def __init__(self, inner):
        self._inner = inner

    @property
    def cwd(self) -> Optional[str]:
        return getattr(self._inner, "_cwd", None)

    @staticmethod
    def _text(msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def call_tool(self, name: str, arguments: dict) -> dict:
        if "interpreter" in (arguments or {}) or "reset" in (arguments or {}):
            return self._text("Refused: interpreters are not available to explore agents.")
        cmd = str((arguments or {}).get("command") or "").strip()
        if not cmd:
            return self._text("Error: empty command")
        try:
            timeout = int((arguments or {}).get("timeout", 60) or 60)
        except (TypeError, ValueError):
            timeout = 60
        refusal = explore_shell_refusal(cmd, self.cwd)
        if refusal:
            print(f"  \033[33m✗ explore: refused\033[0m \033[2m{cmd[:120]}\033[0m",
                  file=sys.stderr)
            return self._text(refusal)
        print(f"  \033[2m(explore — read-only) {cmd[:120]}\033[0m", file=sys.stderr)
        inner = self._inner
        if getattr(inner, "_exec_backend", None) is None:
            # No /undo checkpoint for a read-only command.
            return inner._run_process(cmd, timeout, shell=True)
        return inner._run_command(cmd, timeout)


class ExploreFileClient:
    """read_file / grep / glob for explore agents; edit_file and write_file
    are refused. Wraps a non-interactive, prompt_all copy of the parent's
    file tools, so a credential-bearing file is refused rather than
    prompted for."""

    name = "files"

    def __init__(self, inner):
        if hasattr(inner, "remote_variant"):
            inner = inner.remote_variant()
        self._inner = inner

    @property
    def cwd(self):
        return getattr(self._inner, "cwd", None)

    def call_tool(self, name: str, arguments: dict) -> dict:
        if name not in EXPLORE_FILE_TOOLS:
            return {
                "content": [{"type": "text", "text": (
                    f"Refused: explore agents are read-only; {name} is not "
                    "available. Report the change you would make instead."
                )}],
                "isError": True,
            }
        return self._inner.call_tool(name, arguments)


def explore_toolset(clients: Dict[str, Any]) -> Tuple[List[dict], Dict[str, Any]]:
    """(tool definitions, clients) for an explore agent, built from a
    session's *clients*: only :data:`EXPLORE_TOOLS` the session has, each
    behind a read-only wrapper. web_fetch keeps the session's own rule
    (mode, allowed domains and hosts) but never prompts: a fetch that would
    ask is refused."""
    from .filetools import FILE_TOOL_DEFS

    defs: List[dict] = []
    out: Dict[str, Any] = {}
    files = next((clients[n] for n in EXPLORE_FILE_TOOLS if n in clients), None)
    if files is not None:
        wrapped = ExploreFileClient(files)
        for tool_def in FILE_TOOL_DEFS:
            name = tool_def["function"]["name"]
            if name in EXPLORE_FILE_TOOLS:
                defs.append(tool_def)
                out[name] = wrapped
    shell = clients.get("local_shell")
    if shell is not None and hasattr(shell, "_run_process"):
        defs.append(EXPLORE_SHELL_TOOL)
        out["local_shell"] = ExploreShellClient(shell)
    web = clients.get("web_fetch")
    if web is not None and hasattr(web, "policy"):
        import dataclasses

        from .webfetch import WEB_FETCH_TOOL, WebFetchClient

        quiet = WebFetchClient(permissions=getattr(web, "_permissions", None),
                               config=getattr(web, "_config", None))
        quiet.set_policy(dataclasses.replace(web.policy, interactive=False))
        quiet.set_result_budget(getattr(web, "_result_budget", 0))
        quiet._allowed_hosts = set(getattr(web, "_allowed_hosts", ()) or ())
        defs.append(WEB_FETCH_TOOL)
        out["web_fetch"] = quiet
    return defs, out


# ---------------------------------------------------------------------------
# Skill management (plan 4.1): list/use/save/delete skills from
# ~/.config/conch/skills/. 'use' injects the skill body into context (the
# tool result is the injection); 'save' is the in-chat skill builder with a
# human-in-the-loop confirmation before anything is written.
# ---------------------------------------------------------------------------

SKILL_MANAGE_TOOL = {
    "type": "function",
    "function": {
        "name": "skill_manage",
        "description": (
            "Manage and use skills (reusable procedures in "
            "~/.config/conch/skills/). action='use' loads a skill's "
            "instructions into context — do this before performing a task a "
            "skill covers. action='save' creates/updates a skill: when the "
            "user asks to turn a procedure you just performed into a skill, "
            "draft the name/description/body (steps, commands, pitfalls, "
            "verification) and save it — the user confirms before anything "
            "is written."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "use", "save", "delete"],
                },
                "name": {"type": "string", "description": "Skill name (lowercase, dashes ok)"},
                "description": {"type": "string", "description": "One-line description (for save)"},
                "body": {
                    "type": "string",
                    "description": "Skill instructions in markdown (for save): "
                                   "steps, commands, pitfalls, verification",
                },
                "tools": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Tools the skill is allowed to use (for save; omit = all)",
                },
                "model": {"type": "string", "description": "Optional model preference (for save)"},
            },
            "required": ["action"],
        },
    },
}


class SkillManageClient:
    """Skill loader/builder tool. Saving and deleting are human-in-the-loop:
    the user reviews the skill and confirms before the file is touched."""

    name = "skill_manage"

    def __init__(self):
        self._interactive = True
        self._input_fn = None
        self._chat_state = None

    def configure(self, interactive: bool = True, input_fn=None):
        self._interactive = interactive
        self._input_fn = input_fn

    def bind_state(self, chat_state) -> None:
        """Bind the session's tool state so action='use' can activate a
        skill's declared tools (and report the ones this session lacks)."""
        self._chat_state = chat_state

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def _tool_availability_note(self, skill: dict) -> str:
        from . import skills as skills_mod

        state = self._chat_state
        if state is None or skill.get("tools") is None:
            return ""
        missing = skills_mod.missing_skill_tools(skill, state.tool_map)
        added = ensure_tools_active(
            state, [t for t in skill["tools"] if t not in missing]
        )
        notes = []
        if added:
            notes.append(
                "(enabled for this session: " + ", ".join(added) + ")"
            )
        if missing:
            notes.append(
                skills_mod.describe_missing_skill_tools(skill["name"], missing)
                + "\nTell the user plainly which tool is missing instead "
                "of working around it with other tools."
            )
        return "\n\n".join(notes)

    def _request_rounds(self, skill: dict) -> str:
        """Request a larger finite budget without limiting unlimited turns."""
        try:
            wanted = int(skill.get("rounds") or 0)
        except (TypeError, ValueError):
            wanted = 0
        state = self._chat_state
        if wanted <= 0 or state is None:
            return ""
        current = int(getattr(state, "requested_tool_rounds", 0) or 0)
        if wanted > current:
            state.requested_tool_rounds = wanted
        return (
            f"(this skill declares a budget of {wanted} tool rounds; the "
            "session's finite round budget is raised to it if lower; "
            "unlimited sessions stay unlimited)"
        )

    def _confirm(self, prompt: str) -> bool:
        _input = self._input_fn or input
        try:
            answer = _input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        return answer in ("", "y", "yes")

    def call_tool(self, name: str, arguments: dict) -> dict:
        from . import skills as skills_mod

        action = (arguments.get("action") or "list").lower()

        if action == "list":
            skills = skills_mod.load_skills()
            if not skills:
                return self._text(
                    "No skills defined yet. Save one with action='save', or "
                    f"drop markdown files in {skills_mod.skills_dir()}."
                )
            lines = ["Available skills:"]
            for skill_name, skill in sorted(skills.items()):
                scope = "all tools" if skill["tools"] is None else ", ".join(skill["tools"])
                model = f", model={skill['model']}" if skill["model"] else ""
                lines.append(f"- {skill_name}: {skill['description'] or '(no description)'} "
                             f"[tools: {scope}{model}]")
            return self._text("\n".join(lines))

        if action == "use":
            skill = skills_mod.get_skill(arguments.get("name", ""))
            if skill is None:
                return self._text(
                    f"Unknown skill '{arguments.get('name', '')}'. Use action='list'."
                )
            text = (
                skills_mod.render_skill(skill)
                + "\n\nFollow this skill's procedure for the current task."
            )
            note = self._tool_availability_note(skill)
            if note:
                text += "\n\n" + note
            rounds_note = self._request_rounds(skill)
            if rounds_note:
                text += "\n\n" + rounds_note
            return self._text(text)

        if action == "save":
            skill_name = (arguments.get("name") or "").strip().lower()
            body = (arguments.get("body") or "").strip()
            if not skill_name or not skills_mod.SKILL_NAME_RE.fullmatch(skill_name):
                return self._text("Error: provide a valid 'name' (lowercase, digits, - or _)")
            if not body:
                return self._text("Error: provide the skill 'body' (the procedure)")
            description = (arguments.get("description") or "").strip()
            tools = arguments.get("tools") or None
            if tools is not None:
                tools = [str(t).strip() for t in tools if str(t).strip()] or None
            model = (arguments.get("model") or "").strip()
            if not self._interactive:
                return self._text("Error: saving skills requires an interactive session.")
            existing = skills_mod.get_skill(skill_name)
            verb = "Update" if existing else "Save new"
            preview = skills_mod.format_skill_file(skill_name, description, body, tools, model)
            print(f"\n  \033[1;33m{verb} skill '{skill_name}':\033[0m")
            for line in preview.splitlines()[:30]:
                print(f"    \033[2m{line}\033[0m")
            if len(preview.splitlines()) > 30:
                print(f"    \033[2m... ({len(preview.splitlines()) - 30} more lines)\033[0m")
            if not self._confirm(f"  \033[1;33m{verb} skill? [y/N]\033[0m "):
                return self._text("User declined to save the skill.")
            path = skills_mod.save_skill(skill_name, description, body, tools, model)
            return self._text(f"Saved skill '{skill_name}' to {path}. "
                              f"Use it with skill_manage action='use' or /skill {skill_name}.")

        if action == "delete":
            skill_name = (arguments.get("name") or "").strip().lower()
            if skills_mod.get_skill(skill_name) is None:
                return self._text(f"Unknown skill '{skill_name}'.")
            if not self._interactive:
                return self._text("Error: deleting skills requires an interactive session.")
            if not self._confirm(f"  \033[1;33mDelete skill '{skill_name}'? [y/N]\033[0m "):
                return self._text("User declined to delete the skill.")
            skills_mod.delete_skill(skill_name)
            return self._text(f"Deleted skill '{skill_name}'.")

        return self._text(f"Unknown action: {action}")


class _DelegatedShell:
    """Forward shell commands, never a reference to the parent's live REPL."""

    name = "local_shell"

    def __init__(self, shell):
        self._shell = shell

    def permissions(self):
        return self._shell.permissions()

    def call_tool(self, name, arguments):
        if "interpreter" in arguments or "reset" in arguments:
            return self._shell._text("Refused: interpreters are not available to delegated agents.")
        return self._shell.call_tool(name, arguments)


class DelegateTaskClient:
    """delegate_task subagent (plan 3.1): runs a fresh chat_turn with clean
    context, a narrowed toolset, and its own round budget, returning only a
    summary to the parent.

    Subagents run strictly serially — on a single Ollama server a second
    concurrent model load competes for VRAM and can evict the parent's model
    (losing its KV cache). Default model is the parent's; a smaller/faster
    model can be configured with ``subagent_model``.
    """

    name = "delegate_task"

    SUBAGENT_PROMPT = (
        "You are a Conch subagent handling one delegated subtask with a "
        "fresh, clean context. Work autonomously with the available tools. "
        "When finished, reply with a concise summary of what you did and "
        "found (results, key facts, file paths, commands) — the parent agent "
        "sees ONLY your final reply."
    )

    # Tools the subagent never gets: itself (no recursive delegation) and
    # self-management tools that belong to the parent session.
    EXCLUDED_TOOLS = {
        "delegate_task",
        "fan_out",
        "conch_config",
        "manage_tools",
        "todo_list",
        "interactive_terminal",
        "ssh_remote",
    }

    # Personal-space and external-control tools never flow into a
    # delegated sub-turn implicitly. A skill that lists one in its
    # allowed tools is the operator's explicit offer (the fleet
    # analogue: a worker only sees a tool its task envelope names).
    IMPLICITLY_EXCLUDED_TOOLS = frozenset({"personal_items", "fleet_delegate"})

    DEFAULT_ROUNDS = 10

    def __init__(self):
        import threading
        self._config: dict = {}
        self._chat_state = None
        self._builtin_clients: Dict[str, Any] = {}
        self._session = None
        self._lock = threading.Lock()

    def bind(self, config: dict, chat_state, builtin_clients: Dict[str, Any],
             session=None):
        """Bind live references: config/provider/tools are read at call time
        so mid-session model switches carry over to subagents."""
        self._config = config
        self._chat_state = chat_state
        self._builtin_clients = builtin_clients
        self._session = session

    def bind_session(self, session):
        """Bind a parent AgentSession; delegated turns become child sessions
        that share its permission state (child authority never exceeds the
        parent's)."""
        self.bind(
            session.config, session.chat_state, session.builtin_clients,
            session=session,
        )

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def _subagent_config(self, preferred_model: str = "", preferred_provider: str = "") -> tuple:
        """(config copy, provider) for the subagent.

        Model preference order: the skill's model (plan 4.2) beats the
        configured subagent_model beats the parent's model. Ollama models are
        capability-gated (plan 0.4); unusable preferences fall back to the
        parent's model with a warning.
        """
        from .config import local_only_enabled
        from .providers import (
            DEFAULT_API_KEY_ENVS,
            RAW_FNS,
            get_fallback_model,
            validate_model_for_provider,
        )

        config = dict(self._config)
        parent_provider = (config.get("provider") or "").lower()
        provider = parent_provider
        configured = str(config.get("subagent_model") or "").strip()
        head, slash, rest = configured.partition("/")
        if not preferred_model and slash and head.lower() in RAW_FNS:
            # subagent_model as provider/model (how /agents and conch_config
            # save it) routes to that provider; bare names keep the parent's.
            preferred_provider = preferred_provider or head.lower()
            preferred_model = rest
        if preferred_provider and preferred_provider in RAW_FNS:
            if (
                local_only_enabled(config, parent_provider)
                and preferred_provider not in ("ollama", "custom")
            ):
                print(
                    f"  \033[33m⚠ subagent provider "
                    f"'{preferred_provider}' blocked by local_only — using "
                    f"{parent_provider}\033[0m",
                    file=sys.stderr,
                )
            else:
                candidate_model = get_fallback_model(
                    preferred_provider, config
                )
                if candidate_model:
                    provider = preferred_provider
                    config["provider"] = preferred_provider
                    config["api_key_env"] = DEFAULT_API_KEY_ENVS.get(
                        preferred_provider, ""
                    )
                    config["model"] = candidate_model
                    config["chat_model"] = candidate_model
                else:
                    print(
                        f"  \033[33m⚠ subagent provider "
                        f"'{preferred_provider}' has no verified model — "
                        f"using {parent_provider}\033[0m",
                        file=sys.stderr,
                    )
        sub_model = (preferred_model or config.get("subagent_model") or "").strip()
        if sub_model:
            ok, reason = validate_model_for_provider(
                provider, sub_model, config
            )
            if ok is True:
                config["model"] = sub_model
                config["chat_model"] = sub_model
                if provider == "custom":
                    config["custom_model"] = sub_model
            else:
                print(f"  \033[33m⚠ subagent model '{sub_model}' unusable "
                      f"({reason or 'unverified'}) — using "
                      f"{config.get('chat_model') or 'parent model'}\033[0m",
                      file=sys.stderr)
        return config, provider

    def call_tool(self, name: str, arguments: dict) -> dict:
        task = (arguments.get("task") or "").strip()
        if not task:
            return self._text("Error: 'task' is required")
        if self._chat_state is None:
            return self._text("Error: delegate_task not initialized")
        mode = str(arguments.get("mode") or "general").strip().lower()
        if mode not in SUBAGENT_MODES:
            return self._text(
                f"Error: unknown mode '{mode}' (use general or explore)"
            )
        explore = mode == EXPLORE_MODE
        skill = None
        skill_name = (arguments.get("skill") or "").strip().lower()
        if skill_name:
            from . import skills as skills_mod
            skill = skills_mod.get_skill(skill_name)
            if skill is None:
                return self._text(
                    f"Error: unknown skill '{skill_name}' — use skill_manage "
                    "action='list' to see available skills."
                )
        from . import subagent_activity

        # What the /agents panel shows: the preferred model (the subagent
        # falls back to the parent's when the preference is unusable).
        model = ((skill or {}).get("model") or str(self._config.get("subagent_model") or "")
                 or str(self._config.get("chat_model") or self._config.get("model") or "")).strip()
        provider = ((skill or {}).get("provider") or str(self._config.get("provider") or "")).lower()
        from .plugins import is_plugin_id
        if any(is_plugin_id(v) for v in (provider, self._config.get("provider"), model.partition("/")[0])):
            return self._text("Error: plugin providers support foreground chat only.")
        if provider and model and model.split("/", 1)[0].lower() != provider:
            model = f"{provider}/{model}"
        label = f"[{skill['name']}] {task}" if skill else task
        if explore:
            label = f"[explore] {label}"
        # Serialize: one subagent at a time (single local GPU).
        if not self._lock.acquire(blocking=False):
            return self._text(
                "Error: another subagent is already running — subagents run "
                "one at a time. Finish or wait, then retry."
            )
        token = subagent_activity.start("delegate", label, model)
        status, summary = "failed", "no result"
        try:
            result = self._run(task, (arguments.get("context") or "").strip(), skill,
                               explore=explore)
            text = str(((result.get("content") or [{}])[0]).get("text") or "")
            if text.startswith("Subagent summary:"):
                status, summary = "done", text[len("Subagent summary:"):]
            else:
                summary = text or summary
            return result
        except KeyboardInterrupt:
            status, summary = "cancelled", "interrupted"
            raise
        except BaseException as exc:
            summary = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            subagent_activity.finish(token, status, summary)
            self._lock.release()

    def _run(self, task: str, context: str, skill: Optional[dict] = None,
             explore: bool = False) -> dict:
        from .config import get_int
        from .providers import RAW_FNS
        from .runtime import truncate_tool_result
        from .session import AgentSession
        from .ebrake import checkpoint, current_controller

        checkpoint()

        config, provider = self._subagent_config(
            preferred_model=(skill or {}).get("model", ""),
            preferred_provider=(skill or {}).get("provider", ""),
        )
        raw_fn = RAW_FNS.get(provider)
        if raw_fn is None:
            return self._text(f"Error: unknown provider '{provider}'")
        rounds = (skill or {}).get("rounds", 0) or get_int(
            config, "subagent_rounds", self.DEFAULT_ROUNDS
        )

        if explore:
            # Read-only profile: only the explore tools, each behind a
            # read-only wrapper; a skill can narrow the set, never widen it.
            sub_tools, sub_clients = explore_toolset(self._builtin_clients)
            if skill is not None and skill.get("tools") is not None:
                allowed = set(skill["tools"])
                sub_tools = [t for t in sub_tools
                             if t["function"]["name"] in allowed]
                sub_clients = {k: v for k, v in sub_clients.items()
                               if k in allowed}
        elif skill is not None and skill.get("tools") is not None:
            # Skill-scoped toolset (plan 4.2): only the skill's allowed tools
            # (minus the always-excluded self-management set), drawn from the
            # full loaded tool list so profile filtering doesn't hide them.
            allowed = set(skill["tools"]) - self.EXCLUDED_TOOLS
            pool = (getattr(self._chat_state, "all_tools", None)
                    or getattr(self._chat_state, "tools", None) or [])
            sub_tools = [
                t for t in pool
                if t.get("function", {}).get("name") in allowed
            ]
            sub_clients = {
                k: v for k, v in self._builtin_clients.items() if k in allowed
            }
        else:
            from .plugins import session_tool_providers

            excluded = self.EXCLUDED_TOOLS | self.IMPLICITLY_EXCLUDED_TOOLS
            excluded = excluded.union(name for name, _ in session_tool_providers())
            pool = getattr(self._chat_state, "tools", None) or []
            sub_tools = [
                t for t in pool
                if t.get("function", {}).get("name") not in excluded
            ]
            sub_clients = {
                k: v for k, v in self._builtin_clients.items()
                if k not in excluded
            }
        if isinstance(sub_clients.get("local_shell"), LocalShellClient):
            sub_clients["local_shell"] = _DelegatedShell(sub_clients["local_shell"])
        # The subagent gets its own file-tools copy (one per shared client):
        # it must read what it edits, and the parent then sees what the
        # subagent changed as changed-since-read.
        forks: Dict[int, Any] = {}
        for key, client in list(sub_clients.items()):
            if hasattr(client, "fork"):
                if id(client) not in forks:
                    forks[id(client)] = client.fork()
                sub_clients[key] = forks[id(client)]
        # Never let navigation or artifact retrieval reach back into the
        # parent's broader client set or read-before-edit state.
        if "code_intel" in sub_clients:
            if "read_file" in sub_clients and "edit_file" in sub_clients:
                from .code_intel import CodeIntelClient
                sub_clients["code_intel"] = CodeIntelClient(sub_clients["read_file"])
            else:
                del sub_clients["code_intel"]
                sub_tools = [t for t in sub_tools if t["function"]["name"] != "code_intel"]
        system_prompt = self.SUBAGENT_PROMPT
        if explore:
            system_prompt += "\n\n" + EXPLORE_PROMPT
            repo_map = _explore_repo_map(
                self._session.cwd if self._session is not None else None,
                config,
            )
            if repo_map:
                system_prompt += "\n\n" + repo_map
        if skill is not None:
            from . import skills as skills_mod
            system_prompt += (
                "\n\nYou are running the following skill — follow its "
                "procedure:\n\n" + skills_mod.render_skill(skill)
            )
        user_content = task if not context else f"{task}\n\nContext:\n{context}"
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ]
        label = f"subagent[{skill['name']}]" if skill else "subagent"
        if explore:
            label = f"explore {label}"
        print(f"  \033[2m({label}: {task[:70]})\033[0m", file=sys.stderr)
        # Child session: shares the parent's permission state (a subagent's
        # authority is never wider than its parent's) but owns its own config
        # copy, toolset, and budget. Clients are the parent's objects, so they
        # keep the parent's bindings (attach with bind=False).
        parent = self._session
        child = AgentSession(
            config,
            interactive=False,
            permissions=(
                parent.permissions if parent is not None
                else default_permissions()
            ),
            cwd=(parent.cwd if parent is not None else None),
            pause_controller=(
                parent._pause_controller if parent is not None
                else current_controller()
            ),
        )
        child.budgets.max_tool_rounds = rounds
        child.attach_clients(sub_clients, bind=False)
        try:
            reply, usage = child.run_turn(
                messages,
                tools=sub_tools or None,
                # Explore agents get no MCP tools: only the wrapped set.
                tool_map=({} if explore else
                          getattr(self._chat_state, "tool_map", {}) or {}),
            )
        except Exception as exc:
            return self._text(f"Error: subagent failed: {exc}")
        finally:
            child.close()
            for key in ("code_intel", "read_result"):
                if key in sub_clients:
                    sub_clients[key].close()
        if not (reply or "").strip():
            return self._text("Subagent finished without a summary (likely a provider error).")
        reply = truncate_tool_result(reply, provider, config)
        in_tok = usage.get("input_tokens", 0)
        out_tok = usage.get("output_tokens", 0)
        footer = f"\n\n(subagent used {in_tok:,} in / {out_tok:,} out tokens)" if in_tok or out_tok else ""
        return self._text(f"Subagent summary:\n{reply}{footer}")


# ---------------------------------------------------------------------------
# Executable tools directory (plan 2.3): any executable in
# ~/.config/conch/tools/ becomes a tool. `<exe> --schema` must print a JSON
# object with name/description/parameters; invocation passes the arguments
# as JSON on stdin and stdout becomes the tool result.
# ---------------------------------------------------------------------------

USER_TOOL_TIMEOUT = 60
USER_TOOL_SCHEMA_TIMEOUT = 5
_USER_TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


def user_tools_dir() -> Path:
    return _config_dir() / "tools"


class UserToolClient:
    """Single client fronting every executable user tool (group: "user")."""

    name = "user"

    def __init__(self):
        self._executables: Dict[str, str] = {}

    def register(self, tool_name: str, path: str):
        self._executables[tool_name] = path

    def call_tool(self, name: str, arguments: dict) -> dict:
        path = self._executables.get(name)
        if not path:
            return {"content": [{"type": "text", "text": f"Error: unknown user tool '{name}'"}]}
        try:
            proc = subprocess.run(
                [path],
                input=json.dumps(arguments or {}).encode(),
                capture_output=True,
                timeout=USER_TOOL_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return {"content": [{"type": "text", "text": f"Error: user tool '{name}' timed out after {USER_TOOL_TIMEOUT}s"}]}
        except OSError as exc:
            return {"content": [{"type": "text", "text": f"Error: user tool '{name}' failed to run: {exc}"}]}
        text = proc.stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            parts = [text, stderr, f"(exit code {proc.returncode})"]
            text = "\n".join(p for p in parts if p)
        return {"content": [{"type": "text", "text": text or "(no output)"}]}


def discover_user_tools() -> tuple[List[dict], UserToolClient]:
    """Probe every executable in the user tools dir with --schema."""
    client = UserToolClient()
    tools: List[dict] = []
    directory = user_tools_dir()
    if not directory.is_dir():
        return tools, client
    for path in sorted(directory.iterdir()):
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        try:
            proc = subprocess.run(
                [str(path), "--schema"],
                capture_output=True,
                timeout=USER_TOOL_SCHEMA_TIMEOUT,
            )
            schema = json.loads(proc.stdout.decode("utf-8", errors="replace"))
        except Exception:
            print(f"  \033[33m⚠ user tool {path.name}: --schema failed, skipped\033[0m",
                  file=sys.stderr)
            continue
        if not isinstance(schema, dict):
            continue
        tool_name = str(schema.get("name") or path.stem)
        if not _USER_TOOL_NAME_RE.fullmatch(tool_name):
            continue
        parameters = schema.get("parameters")
        if not isinstance(parameters, dict):
            parameters = {"type": "object", "properties": {}}
        tools.append({
            "type": "function",
            "function": {
                "name": tool_name,
                "description": str(schema.get("description", "")),
                "parameters": parameters,
            },
        })
        client.register(tool_name, str(path))
    return tools, client


def inject_builtin_tools(all_tools: List[dict], tool_map: Dict[str, Any], clients: Dict[str, Any]):
    builtin = [LOCAL_SHELL_TOOL, MANAGE_TOOLS_TOOL, SAVE_MEMORY_TOOL, PUBLIC_API_TOOL, SEARCH_CONVERSATIONS_TOOL]
    if "process_output" in clients:
        builtin.extend(PROCESS_TOOLS)
    if "interactive_terminal" in clients:
        builtin.append(INTERACTIVE_TERMINAL_TOOL)
    if "ssh_remote" in clients:
        builtin.append(SSH_REMOTE_TOOL)
    # File tools and web_fetch live in their own modules (lazy: they import
    # this one for LocalShellPolicy/PermissionState).
    from .filetools import FILE_TOOL_DEFS

    builtin.extend(
        tool_def for tool_def in FILE_TOOL_DEFS
        if tool_def["function"]["name"] in clients
    )
    if "code_intel" in clients:
        from .code_intel import CODE_INTEL_TOOL

        builtin.append(CODE_INTEL_TOOL)
    if "read_result" in clients:
        from .result_store import RESULT_TOOL

        builtin.append(RESULT_TOOL)
    if "web_fetch" in clients:
        from .webfetch import WEB_FETCH_TOOL

        builtin.append(WEB_FETCH_TOOL)
    if "conch_config" in clients:
        builtin.append(CONCH_CONFIG_TOOL)
    if "api_layer" in clients:
        builtin.append(API_LAYER_TOOL)
    if "todo_list" in clients:
        builtin.append(TODO_LIST_TOOL)
    if "personal_items" in clients:
        builtin.append(PERSONAL_ITEMS_TOOL)
    if "delegate_task" in clients:
        builtin.append(DELEGATE_TASK_TOOL)
    if "fan_out" in clients:
        from .fanout import FAN_OUT_TOOL

        builtin.append(FAN_OUT_TOOL)
    # Product tools advertise
    # their schemas through the session-tool seam. Only sessions whose
    # config gate passed carry the client (bootstrap), so only they pay
    # for the schema import.
    from .plugins import load_builtin_plugins, session_tool_providers

    load_builtin_plugins()
    for provider_name, provider in session_tool_providers():
        if provider_name in clients:
            definition = provider.tool_def()
            if definition["function"]["name"] != provider_name:
                raise ValueError(f"Session tool name mismatch: {provider_name}")
            builtin.append(definition)
    if "skill_manage" in clients:
        builtin.append(SKILL_MANAGE_TOOL)
    if "conch_introspect" in clients:
        builtin.append(CONCH_INTROSPECT_TOOL)
    if "llamaidx_registry" in clients:
        builtin.append(LLAMAIDX_REGISTRY_TOOL)
    builtin_names = {
        tool_def["function"]["name"] for tool_def in builtin
    }
    all_tools[:] = [
        tool_def
        for tool_def in all_tools
        if tool_def.get("function", {}).get("name") not in builtin_names
    ]
    for builtin_name in builtin_names:
        tool_map.pop(builtin_name, None)
    all_tools.extend(builtin)
    for tool_def in builtin:
        name = tool_def["function"]["name"]
        if name in clients:
            tool_map[name] = clients[name]
    # Executable user tools (plan 2.3), grouped as "user" for profiles
    user_tool_defs, user_client = discover_user_tools()
    for tool_def in user_tool_defs:
        tool_name = tool_def["function"]["name"]
        if tool_name in tool_map:
            continue
        all_tools.append(tool_def)
        tool_map[tool_name] = user_client



# ---------------------------------------------------------------------------
# conch_config — lets the LLM inspect and change its own configuration
# ---------------------------------------------------------------------------

CONCH_CONFIG_TOOL = {
    "type": "function",
    "function": {
        "name": "conch_config",
        "description": (
            "Read or change Conch's own configuration. Use this when the user "
            "asks to switch models, change providers, toggle agent mode, clear "
            "history, change a setting, or asks about current settings, costs, "
            "or available models. list_settings shows every setting conch can "
            "change about itself with its value and what it does; set_setting "
            "(key + value) validates, saves, and applies one; reset_setting "
            "(key) restores its default. Settings marked 'asks the user first' "
            "(and turning agent mode on) show the user a confirmation prompt. "
            "get_registry/set_registry/clear_registry manage the llama-idx "
            "fleet registry (llamaidx_url): set_registry validates the URL "
            "before persisting it, and its models then appear in list_models "
            "as llamaidx/<provider>/<model>."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "get",
                        "list_models",
                        "set_model",
                        "set_provider",
                        "get_registry",
                        "set_registry",
                        "clear_registry",
                        "set_agent_mode",
                        "set_rounds",
                        "clear_history",
                        "new_conversation",
                        "list_settings",
                        "set_setting",
                        "reset_setting",
                    ],
                    "description": "The config action to perform",
                },
                "key": {
                    "type": "string",
                    "description": "Setting name for set_setting/reset_setting (see list_settings)",
                },
                "value": {
                    "type": "string",
                    "description": (
                        "The value to set (model name, provider name, "
                        "registry URL, on/off, number, setting value). "
                        "set_rounds accepts 0 for unlimited rounds."
                    ),
                },
            },
            "required": ["action"],
        },
    },
}


class ConchConfigClient:
    """Built-in tool that lets the LLM read and modify Conch's own config."""

    name = "conch_config"

    def __init__(self):
        self._provider = ""
        self._model = ""
        self._session_usage = {}
        self._config: dict = {}
        self._permissions: Optional[PermissionState] = None
        self.pending_actions: List[tuple] = []
        # Confirmations for changes that widen what runs unattended.
        self.policy = LocalShellPolicy()

    def set_policy(self, policy: LocalShellPolicy):
        self.policy = policy

    def _confirm(self, change: str) -> Optional[str]:
        """None when the user said yes; otherwise the result to return. No
        answer (EOF, Ctrl-C) and no way to ask both mean no."""
        if not self.policy.interactive:
            return ("Refused: this change needs the user's confirmation and "
                    "nobody can be asked in this session. Nothing was changed.")
        from .render import clear_active_spinners

        clear_active_spinners()
        print(f"\n  \033[1;33m\u2699 {change}\033[0m", flush=True)
        ask = self.policy.input_fn or input
        try:
            answer = ask("  \033[1;33mAllow? [y/N]\033[0m ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer in ("y", "yes"):
            return None
        return "The user declined the change; nothing was changed."

    def bind(self, provider: str, model: str, session_usage: dict, config: Optional[dict] = None):
        self._provider = provider
        self._model = model
        self._session_usage = session_usage
        if config is not None:
            self._config = config

    def bind_permissions(self, permissions: Optional[PermissionState]):
        self._permissions = permissions

    def permissions(self) -> PermissionState:
        return self._permissions or _DEFAULT_PERMISSIONS

    def update(self, provider: str, model: str):
        self._provider = provider
        self._model = model

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def _set_llamaidx_model(self, value: str) -> dict:
        """Queue a switch to a registry-discovered model.

        Mirrors the /model llamaidx/... path: the registry supplied
        flavor + base_url + model id, routing goes through the existing
        ollama/custom adapters, and conch's own probe-on-select runs here
        against the box before anything is queued — the registry's
        tools verdict gated the listing but can be stale.
        """
        from .llamaidx import (
            get_llamaidx_url,
            list_llamaidx_models,
            llamaidx_selection_overrides,
            resolve_llamaidx_model,
        )
        from .providers import validate_model_for_provider

        if not get_llamaidx_url(self._config):
            return self._text(
                "No llama-idx registry is configured (llamaidx_url is unset), "
                "so llamaidx/... names cannot be resolved."
            )
        entry = resolve_llamaidx_model(value, self._config, force_refresh=True)
        if entry is None:
            available = [
                e["name"] for e in list_llamaidx_models(self._config) or []
            ]
            shown = ", ".join(available[:6]) + (", ..." if len(available) > 6 else "")
            hint = (
                f" Registered tool-verified models: {shown}."
                if available
                else " The registry is unreachable or lists no tool-verified models."
            )
            return self._text(f"'{value}' is not in the registry catalog.{hint}")
        overrides = llamaidx_selection_overrides(entry)
        trial = dict(self._config)
        trial.update(overrides)
        ok, reason = validate_model_for_provider(
            overrides["provider"], entry["model_id"], trial
        )
        if ok is not True:
            return self._text(
                f"Cannot switch to {value}: {reason or 'validation failed'}. "
                "The registry lists it as tool-verified, but conch's own "
                "probe disagrees or the provider is unreachable — trust the "
                "probe."
            )
        self.pending_actions.append(
            (
                "set_model",
                overrides["provider"],
                entry["model_id"],
                overrides,
                entry["name"],
            )
        )
        degraded = (
            " The provider is currently degraded (loading/recovering)."
            if entry["degraded"]
            else ""
        )
        adapter = (
            "ollama adapter" if overrides["provider"] == "ollama"
            else "custom adapter"
        )
        return self._text(
            f"Model switch to {entry['name']} ({adapter}, "
            f"{entry['base_url']}; free, self-hosted) is "
            f"queued.{degraded} IMPORTANT: this response is still generated "
            f"by {self._provider}/{self._model}. The switch takes effect "
            "starting with the NEXT user message."
        )

    def call_tool(self, name: str, arguments: dict) -> dict:
        from .providers import (
            KNOWN_MODELS,
            MODEL_PRICING,
            DEFAULT_API_KEY_ENVS,
            get_fallback_model,
            format_session_cost,
            get_custom_base_url,
            get_ollama_base_url,
            list_custom_models,
            list_ollama_models,
            ollama_model_matches,
            validate_model_for_provider,
        )
        import os

        action = arguments.get("action", "get")
        value = arguments.get("value", "").strip()

        if action == "get":
            from .config import get_config_path
            from .providers import get_context_window
            agent = "ON" if self.permissions().get_agent_mode() else "OFF"
            lines = [
                f"provider: {self._provider}",
                f"model: {self._model}",
                f"context_window: {get_context_window(self._provider, self._model, self._config):,} tokens",
                f"agent_mode: {agent}",
                f"local_only: {self._config.get('local_only', 'auto')}",
                f"config_file: {get_config_path()}",
            ]
            if self._provider == "ollama":
                lines.append(f"ollama_base_url: {get_ollama_base_url(self._config)}")
            elif self._provider == "custom":
                lines.append(f"custom_base_url: {get_custom_base_url(self._config)}")
            from .llamaidx import get_llamaidx_url as _registry_url

            if _registry_url(self._config):
                lines.append(f"llamaidx_url: {_registry_url(self._config)}")
            u = self._session_usage
            if u.get("turns"):
                lines.append(f"session_turns: {u['turns']}")
                lines.append(f"session_input_tokens: {u.get('input_tokens', 0):,}")
                lines.append(f"session_output_tokens: {u.get('output_tokens', 0):,}")
                label = format_session_cost(u, self._provider, self._model, self._config)
                lines.append(f"session_cost: {label}")
            return self._text("\n".join(lines))

        if action == "list_models":
            lines = []
            for prov, models in KNOWN_MODELS.items():
                key_env = DEFAULT_API_KEY_ENVS.get(prov, "")
                available = not key_env or bool(os.environ.get(key_env, "").strip())
                status = "available" if available else "no API key"
                if prov in ("claude-code", "codex"):
                    from .seats import status as seat_status

                    available, status = seat_status(prov)
                if prov == "ollama":
                    models = list_ollama_models(self._config)
                    if models is None:
                        lines.append(f"\nollama (unreachable at {get_ollama_base_url(self._config)}): no models")
                        continue
                    if not models:
                        lines.append("\nollama (reachable): no tool-capable models installed")
                        continue
                elif prov == "custom":
                    models = list_custom_models(self._config)
                    if models is None:
                        lines.append(
                            f"\ncustom (unreachable at "
                            f"{get_custom_base_url(self._config)}): no models"
                        )
                        continue
                    if not models:
                        lines.append(
                            "\ncustom: no models passed native tool-call conformance"
                        )
                        continue
                lines.append(f"\n{prov} ({status}):")
                for m in models:
                    price = MODEL_PRICING.get(m, (0, 0))
                    is_current = m == self._model or (
                        prov == "ollama" and self._provider == "ollama"
                        and ollama_model_matches(self._model, [m])
                    )
                    current = " <-- current" if is_current else ""
                    if prov in ("claude-code", "codex"):
                        lines.append(f"  {m}  subscription seat{current}")
                    elif price[0] == 0 and price[1] == 0:
                        lines.append(f"  {m}  free{current}")
                    else:
                        lines.append(f"  {m}  ${price[0]:.2f}/${price[1]:.2f} per 1M tok (in/out){current}")
            from .llamaidx import get_llamaidx_url, list_llamaidx_models

            if get_llamaidx_url(self._config):
                entries = list_llamaidx_models(self._config)
                if entries is None:
                    lines.append(
                        "\nllamaidx (registry unreachable at "
                        f"{get_llamaidx_url(self._config)}): no models"
                    )
                elif not entries:
                    lines.append(
                        "\nllamaidx (registry reachable): no tool-verified"
                        " models registered"
                    )
                else:
                    lines.append("\nllamaidx (self-hosted fleet registry, free):")
                    for entry in entries[:48]:
                        is_current = (
                            entry["model_id"] == self._model
                            and self._provider in ("ollama", "custom")
                        )
                        current = " <-- current" if is_current else ""
                        ctx = f"  ctx={entry['ctx']}" if entry.get("ctx") else ""
                        degraded = (
                            "  (provider degraded)" if entry["degraded"] else ""
                        )
                        lines.append(
                            f"  {entry['name']}{ctx}{degraded}{current}"
                        )
            return self._text("\n".join(lines))

        if action in ("set_model", "set_provider") and (
                self._provider.startswith("plugin:") or "plugin:" in value.lower()):
            return self._text("Plugin provider changes require an explicit /provider or /model command.")

        if action == "set_model":
            if not value:
                return self._text("Error: provide a model name in 'value'")
            if value.startswith("llamaidx/"):
                return self._set_llamaidx_model(value)
            target_provider = self._provider if self._provider in ("claude-code", "codex") else None
            for prov, models in (() if target_provider else KNOWN_MODELS.items()):
                if prov not in ("ollama", "custom") and value in models:
                    target_provider = prov
                    break
            if not target_provider:
                ok, reason = validate_model_for_provider(
                    "ollama", value, self._config
                )
                if ok is True:
                    target_provider = "ollama"
                elif self._provider == "ollama":
                    return self._text(f"Cannot switch: {reason}. Use action=list_models to see options.")
            if not target_provider:
                ok, reason = validate_model_for_provider(
                    "custom", value, self._config
                )
                if ok is True:
                    target_provider = "custom"
                elif self._provider == "custom":
                    return self._text(
                        f"Cannot switch: {reason}. "
                        "Use action=list_models to see options."
                    )
            if not target_provider:
                from .providers import suggest_models
                pool = [
                    m for prov, models in KNOWN_MODELS.items()
                    if prov != "ollama" for m in models
                ]
                suggestions = suggest_models(value, pool)
                hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
                return self._text(
                    f"Unknown model '{value}'.{hint} "
                    "Use action=list_models to see options."
                )
            from .config import local_only_enabled

            if local_only_enabled(self._config, self._provider) and (
                target_provider not in ("ollama", "custom")
            ):
                return self._text(
                    "Cannot switch to a cloud model while local_only is enabled."
                )
            if value == self._model and target_provider == self._provider:
                return self._text(f"Already using {target_provider}/{value}. No change needed.")
            key_env = DEFAULT_API_KEY_ENVS.get(target_provider, "")
            if key_env and not os.environ.get(key_env, "").strip():
                return self._text(f"Cannot switch to {target_provider}/{value}: {key_env} not set.")
            if target_provider in ("claude-code", "codex"):
                from .modelcheck import probe_model

                candidate = dict(self._config, provider=target_provider, model=value, chat_model=value)
                probe = probe_model(target_provider, value, candidate)
                if not probe.ok:
                    return self._text(f"Cannot switch: {probe.describe()}")
            self.pending_actions.append(("set_model", target_provider, value))
            price = MODEL_PRICING.get(value, (0, 0))
            cost_str = ("subscription seat" if target_provider in ("claude-code", "codex")
                        else "free" if price == (0, 0)
                        else f"${price[0]:.2f}/${price[1]:.2f} per 1M tokens")
            return self._text(
                f"Model switch to {target_provider}/{value} ({cost_str}) is queued. "
                f"IMPORTANT: this response is still generated by {self._provider}/{self._model}. "
                f"The switch takes effect starting with the NEXT user message. "
                f"Tell the user the switch will take effect on their next message."
            )

        if action == "set_provider":
            if not value:
                return self._text("Error: provide a provider name in 'value'")
            value = value.lower()
            if value not in KNOWN_MODELS:
                return self._text(f"Unknown provider '{value}'. Options: {', '.join(KNOWN_MODELS)}")
            if value == self._provider:
                return self._text(f"Already using provider {value}/{self._model}. No change needed.")
            from .config import local_only_enabled

            if local_only_enabled(self._config, self._provider) and value not in (
                "ollama",
                "custom",
            ):
                return self._text(
                    "Cannot switch to a cloud provider while local_only is enabled."
                )
            key_env = DEFAULT_API_KEY_ENVS.get(value, "")
            if key_env and not os.environ.get(key_env, "").strip():
                return self._text(f"Cannot switch to {value}: {key_env} not set.")
            if value in ("claude-code", "codex"):
                from .seats import status as seat_status

                ok, detail = seat_status(value)
                if not ok:
                    return self._text(f"Cannot switch: {detail} — run: conch auth login {value}")
            default_model = get_fallback_model(value, self._config)
            if value == "custom" and not default_model:
                return self._text(
                    "Cannot switch to custom: set custom_base_url and "
                    "custom_model in ~/.config/conch/config first."
                )
            if value == "ollama" and not default_model:
                if list_ollama_models(self._config) is None:
                    return self._text(
                        f"Cannot switch to ollama: server unreachable at {get_ollama_base_url(self._config)}."
                    )
                return self._text("Cannot switch to ollama: no tool-capable models installed on the server.")
            self.pending_actions.append(("set_model", value, default_model))
            return self._text(
                f"Provider switch to {value}/{default_model} is queued. "
                f"IMPORTANT: this response is still generated by {self._provider}/{self._model}. "
                f"The switch takes effect starting with the NEXT user message. "
                f"Tell the user the switch will take effect on their next message."
            )

        # Registry management mirrors /registry exactly: same validation
        # (probe before commit), same persistence (set_config_values into
        # the primary config file), applied immediately — wiring a registry
        # is safe mid-turn, unlike a model switch.
        if action == "get_registry":
            from .llamaidx import get_llamaidx_url, probe_llamaidx_registry, registry_probe_summary

            url = get_llamaidx_url(self._config)
            if not url:
                return self._text(
                    "No llama-idx registry configured (llamaidx_url is "
                    "unset). Use action=set_registry with the registry URL "
                    "to wire one."
                )
            ok, reason, status = probe_llamaidx_registry(url, self._config)
            if not ok:
                return self._text(f"llamaidx_url: {url}\nstatus: {reason}")
            return self._text(
                f"llamaidx_url: {url}\n"
                f"status: reachable — {registry_probe_summary(status)}\n"
                "Selectable entries appear in action=list_models as "
                "llamaidx/<provider>/<model>; action=set_model with such a "
                "name switches to one."
            )

        if action == "set_registry":
            from .llamaidx import (
                clear_llamaidx_cache,
                get_llamaidx_url,
                probe_llamaidx_registry,
                registry_probe_summary,
            )

            if not value:
                return self._text("Error: provide the registry URL in 'value'")
            url = get_llamaidx_url({"llamaidx_url": value})
            ok, reason, status = probe_llamaidx_registry(url, self._config)
            if not ok:
                return self._text(
                    f"Not saved: {reason}. Checked {url}/v1/inference — "
                    "llamaidx_url is unchanged."
                )
            from .config import set_config_values

            path = set_config_values({"llamaidx_url": url})
            self._config["llamaidx_url"] = url
            clear_llamaidx_cache()
            return self._text(
                f"llamaidx_url set to {url} (persisted to {path}).\n"
                f"{registry_probe_summary(status)}\n"
                "Its models now appear in action=list_models as "
                "llamaidx/<provider>/<model>; action=set_model with such a "
                "name switches to one."
            )

        if action == "clear_registry":
            from .llamaidx import clear_llamaidx_cache, get_llamaidx_url

            current = get_llamaidx_url(self._config)
            if not current:
                return self._text(
                    "No llama-idx registry configured; nothing to clear."
                )
            from .config import set_config_values

            path = set_config_values({"llamaidx_url": ""})
            self._config["llamaidx_url"] = ""
            clear_llamaidx_cache()
            return self._text(
                f"Registry removed (was {current}; llamaidx_url cleared in "
                f"{path}). llamaidx/... models are no longer selectable."
            )

        if action == "set_agent_mode":
            enabled = value.lower() in ("on", "true", "1", "yes")
            if enabled and not self.permissions().get_agent_mode():
                refusal = self._confirm(
                    "Turn on agent mode: shell commands run without asking "
                    "(destructive ones still ask)")
                if refusal:
                    return self._text(refusal)
            self.permissions().set_agent_mode(enabled)
            return self._text(f"Agent mode {'ON' if enabled else 'OFF'}.")

        if action == "list_settings":
            from .settings_registry import describe

            return self._text(
                "Settings conch can change about itself (set_setting key=<name> "
                "value=<value>; reset_setting key=<name>):\n"
                + "\n".join(describe(self._config)))

        if action in ("set_setting", "reset_setting"):
            from .settings_registry import (
                BY_KEY, current_value, default_of, normalize, reset_setting, set_setting,
            )

            key = str(arguments.get("key") or "").strip().lower()
            if key in ("fanout_model", "subagent_model", "side_task_model", "colorscheme") and (
                    "plugin:" in value.lower() or self._provider.startswith("plugin:")):
                return self._text("Plugin configuration changes require an explicit local selection.")
            setting = BY_KEY.get(key)
            if setting is None:
                return self._text(f"Unknown setting '{key}'. Settings: {', '.join(BY_KEY)}.")
            try:
                if action == "reset_setting":
                    # Defaults are the narrow values: resetting never widens.
                    return self._text(reset_setting(self._config, key,
                                                    permissions=self.permissions()))
                normalized = normalize(setting, value, self._config)
            except ValueError as exc:
                return self._text(f"Not changed: {key} {exc}.")
            if setting.ask_first and normalized != current_value(self._config, key):
                shown = normalized or f"default ({default_of(setting) or 'unset'})"
                refusal = self._confirm(f"Change {key} to {shown}: {setting.description}")
                if refusal:
                    return self._text(refusal)
            return self._text(set_setting(self._config, key, normalized,
                                          permissions=self.permissions()))

        if action == "set_rounds":
            try:
                n = int(value)
                if n < 0:
                    raise ValueError
            except (ValueError, TypeError):
                return self._text(f"Invalid number: '{value}'")
            self.pending_actions.append(("set_rounds", n))
            limit = str(n) if n else "unlimited"
            return self._text(f"Max tool rounds set to {limit}.")

        if action == "clear_history":
            self.pending_actions.append(("clear_history",))
            return self._text("Conversation history cleared.")

        if action == "new_conversation":
            self.pending_actions.append(("new_conversation",))
            return self._text("New conversation started.")

        return self._text(f"Unknown action: {action}")


# ---------------------------------------------------------------------------
# conch_introspect — model-facing introspection of conch's own capabilities,
# configuration, and source code. Everything is derived from live registries
# (slash commands, loaded tools, skills, profiles, providers) so it never
# goes stale; outputs are token-bounded for small local models.
# ---------------------------------------------------------------------------

# Sized to hold the full live capability report (every slash command +
# tool + skill line) with headroom; the /notes family pushed the report
# past the old 4000, and the source overview's module map (which must
# reach conch/runtime.py — see _source_overview) past 5200 once
# modelcheck.py joined the core modules, and past 5600 when config.py and
# mcp.py grew their credential surfaces (conch keys).
INTROSPECT_OUTPUT_MAX = 6000

CONCH_INTROSPECT_TOOL = {
    "type": "function",
    "function": {
        "name": "conch_introspect",
        "description": (
            "Inspect YOUR OWN capabilities, configuration, and source code. "
            "Use when the user asks what you can do, what commands/tools/"
            "skills exist, how a conch feature works, or where you are "
            "installed. Actions: capabilities (full feature surface, generated "
            "from live registries), docs (how a feature works: searches the "
            "README and docs for 'query'; no query lists the topics), settings "
            "(what you can change about yourself via conch_config set_setting), "
            "config (effective settings), source_overview (map of conch's own "
            "codebase), read_source (read one conch source file)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["capabilities", "docs", "settings", "config",
                             "source_overview", "read_source"],
                },
                "query": {
                    "type": "string",
                    "description": "Feature or topic to look up (for docs), e.g. "
                                   "'model picker' or 'fan-out'",
                },
                "path": {
                    "type": "string",
                    "description": "Source file to read, relative to the conch "
                                   "repo/package (for read_source), e.g. "
                                   "conch/runtime.py",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-based line to start reading from "
                                   "(for read_source; default 1)",
                },
            },
            "required": ["action"],
        },
    },
}


def conch_source_root() -> Path:
    """Root of conch's own source: the git checkout containing the package
    when present, otherwise the installed package directory itself."""
    package_dir = Path(__file__).resolve().parent
    if (package_dir.parent / ".git").exists():
        return package_dir.parent
    return package_dir


class ConchIntrospectClient:
    """Built-in tool that lets the model examine conch itself."""

    name = "conch_introspect"

    def __init__(self):
        self._provider = ""
        self._model = ""
        self._config: dict = {}
        self._chat_state = None

    def bind(self, provider: str, model: str, config: dict, chat_state=None):
        self._provider = provider
        self._model = model
        self._config = config
        self._chat_state = chat_state

    def update(self, provider: str, model: str):
        self._provider = provider
        self._model = model

    def _text(self, msg: str) -> dict:
        from .runtime import truncate_middle
        return {"content": [{"type": "text", "text": truncate_middle(msg, INTROSPECT_OUTPUT_MAX)}]}

    def call_tool(self, name: str, arguments: dict) -> dict:
        action = (arguments.get("action") or "capabilities").lower()
        if action == "capabilities":
            return self._text(self._capabilities())
        if action == "config":
            return self._text(self._config_report())
        if action == "source_overview":
            return self._text(self._source_overview())
        if action == "docs":
            return self._text(self._docs(str(arguments.get("query") or "")))
        if action == "settings":
            from .settings_registry import describe

            return self._text(
                "Settings you can change about yourself with conch_config "
                "(set_setting key=<name> value=<value>; reset_setting key=<name>). "
                "Ones marked 'asks the user first' show the user a confirmation:\n"
                + "\n".join(describe(self._config)))
        if action == "read_source":
            return self._read_source(
                arguments.get("path", ""), int(arguments.get("start_line", 1) or 1)
            )
        return self._text(f"Unknown action: {action}")

    # --- capabilities -------------------------------------------------------

    def _capabilities(self) -> str:
        from . import __version__
        from .commands import all_slash_commands, load_user_commands
        from .providers import RAW_FNS
        from .skills import load_skills

        lines = [f"Conch v{__version__} — capability report (generated live)"]

        lines.append("\n## Slash commands (typed by the user, handled by conch)")
        for spec, description in all_slash_commands():
            # Capped so the whole report fits INTROSPECT_OUTPUT_MAX as the
            # command list grows; docs <topic> has the full story.
            if len(description) > 56:
                description = description[:55].rstrip() + "…"
            lines.append(f"- {spec}: {description}")
        user_commands = load_user_commands()
        if user_commands:
            lines.append("- custom commands from ~/.config/conch/commands/: "
                         + ", ".join("/" + n for n in sorted(user_commands)))

        lines.append("\n## Tools (callable by the model)")
        lines.extend(self._tool_lines())

        skills = load_skills()
        lines.append("\n## Skills (reusable procedures; skill_manage / /skill)")
        if skills:
            from .skills import skill_one_liner

            for skill_name, skill in sorted(skills.items()):
                # First sentence, capped — trigger-rich frontmatter is for
                # skill selection, not this bounded report (same treatment
                # as the tool lines above).
                lines.append(f"- {skill_name}: {skill_one_liner(skill)}")
        else:
            lines.append("- none saved yet")

        profiles = list_profiles(self._config)
        active = active_profile_name() or "(default)"
        lines.append(f"\n## Tool profiles (active: {active})")
        for prof_name, info in sorted(profiles.items()):
            lines.append(f"- {prof_name}: {info.get('description', '')}")

        lines.append("\n## Providers")
        lines.append(f"- supported: {', '.join(sorted(RAW_FNS))}")
        lines.append(f"- current: {self._provider}/{self._model}")
        lines.append("\n## Learn more")
        lines.append("- conch_introspect docs <topic>: how a feature works (README, docs)")
        lines.append("- conch_introspect settings: what you can change via conch_config set_setting")
        return "\n".join(lines)

    # --- docs ---------------------------------------------------------------

    def _doc_sections(self) -> List[Tuple[str, str, str]]:
        """(file, heading path, body) for every heading section of the
        README and docs/*.md in this checkout."""
        root = conch_source_root()
        files = [root / "README.md"] + sorted((root / "docs").glob("*.md"))
        sections: List[Tuple[str, str, str]] = []
        for path in files:
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            trail: List[str] = []
            heading, body = "", []
            fence = False
            for line in text.splitlines() + ["# "]:
                if line.startswith("```"):
                    fence = not fence
                match = None if fence else re.match(r"^(#{1,4})\s+(.*)$", line)
                if match:
                    if heading or body:
                        sections.append((path.name, " › ".join(trail) or path.name,
                                         "\n".join(body).strip()))
                    level = len(match.group(1))
                    trail = trail[:level - 1] + [match.group(2).strip()]
                    heading, body = match.group(2).strip(), []
                else:
                    body.append(line)
        return [section for section in sections if section[2] or section[1]]

    def _docs(self, query: str) -> str:
        sections = self._doc_sections()
        if not sections:
            return ("Documentation is not installed alongside this copy of conch; "
                    "use source_overview and read_source instead.")
        words = [w for w in re.split(r"[^a-z0-9]+", query.lower()) if len(w) > 1]
        if not words:
            topics = [f"- {name}: {trail}" for name, trail, _ in sections
                      if trail.count("›") <= 1]
            return "Documented topics (docs query=<topic> to read one):\n" + "\n".join(topics)
        scored = []
        for index, (name, trail, body) in enumerate(sections):
            heading, text = trail.lower(), body.lower()
            score = sum(5 * heading.count(w) + text.count(w) for w in words)
            if all(w in heading or w in text for w in words):
                score *= 2
            if score:
                scored.append((-score, index))
        if not scored:
            return f"No documentation mentions '{query}'. Try capabilities or source_overview."
        budget = INTROSPECT_OUTPUT_MAX - 200
        parts: List[str] = []
        for _, index in sorted(scored)[:6]:
            name, trail, body = sections[index]
            part = f"## {trail} ({name})\n{body}"
            if parts and sum(len(p) for p in parts) + len(part) > budget:
                continue
            parts.append(part[:budget])
        return "\n\n".join(parts)

    def _tool_lines(self) -> List[str]:
        state = self._chat_state
        all_tools = getattr(state, "all_tools", None) or []
        tool_map = getattr(state, "tool_map", None) or {}
        active = {
            t.get("function", {}).get("name", "")
            for t in (getattr(state, "tools", None) or [])
        }
        if not all_tools:
            return ["- (tool registry not loaded)"]
        by_group: Dict[str, List[str]] = {}
        descriptions: Dict[str, str] = {}
        for tool in all_tools:
            fn = tool.get("function", {})
            tool_name = fn.get("name", "")
            group = tool_group(tool_name, tool_map)
            by_group.setdefault(group, []).append(tool_name)
            desc = (fn.get("description") or "").split(". ")[0].strip()
            descriptions[tool_name] = desc[:110]
        lines: List[str] = []
        for group in sorted(by_group):
            names = by_group[group]
            if len(names) == 1 and names[0] == group:
                marker = "" if group in active else " [inactive]"
                lines.append(f"- {group}: {descriptions.get(group, '')}{marker}")
            else:
                shown = ", ".join(sorted(names)[:8])
                more = f", +{len(names) - 8} more" if len(names) > 8 else ""
                lines.append(f"- {group} ({len(names)} tools): {shown}{more}")
        return lines

    # --- config -------------------------------------------------------------

    def _config_report(self) -> str:
        from .config import (
            find_project_rc,
            get_config_path,
            local_only_enabled,
        )
        from .providers import (
            get_context_window,
            get_custom_base_url,
            get_ollama_base_url,
        )

        lines = ["Effective configuration:"]
        lines.append(f"- provider: {self._provider}")
        lines.append(f"- model: {self._model}")
        lines.append(f"- context window: "
                     f"{get_context_window(self._provider, self._model, self._config):,} tokens")
        if self._provider == "ollama":
            lines.append(f"- ollama server: {get_ollama_base_url(self._config)}")
        elif self._provider == "custom":
            lines.append(
                f"- inference server: "
                f"{get_custom_base_url(self._config)}"
            )
        lines.append(
            f"- local only: "
            f"{'on' if local_only_enabled(self._config, self._provider) else 'off'}"
        )
        lines.append(f"- agent mode: {'on' if get_agent_mode() else 'off'}; "
                     f"permission mode: {get_permission_mode()}")
        config_path = get_config_path()
        exists = "" if os.path.isfile(config_path) else " (not created yet)"
        lines.append(f"- config file: {config_path}{exists}")
        project_rc = find_project_rc()
        if project_rc is not None:
            lines.append(f"- project .conchrc: {project_rc}")

        hidden = ("token", "key", "password", "secret", "credential")

        def _is_secret(key: str) -> bool:
            return not key.endswith("_env") and any(h in key.lower() for h in hidden)

        skip = {"provider", "model", "chat_model"}
        entries = [
            f"  {key} = {value}" for key, value in sorted(self._config.items())
            if key not in skip and not _is_secret(key)
        ]
        if entries:
            lines.append("- settings:")
            lines.extend(entries)
        secret_count = sum(
            1 for key in self._config if key not in skip and _is_secret(key)
        )
        if secret_count:
            lines.append(f"- ({secret_count} secret-like setting(s) hidden)")
        return "\n".join(lines)

    # --- source -------------------------------------------------------------

    def _source_overview(self) -> str:
        from . import __version__
        from .repomap import build_map_for_root

        root = conch_source_root().resolve()
        is_checkout = (root / ".git").exists()
        lines = [f"Conch v{__version__} source at {root} "
                 f"({'git checkout' if is_checkout else 'installed package'})"]
        if is_checkout:
            try:
                branch = subprocess.run(
                    ["git", "branch", "--show-current"], cwd=str(root),
                    capture_output=True, timeout=5,
                ).stdout.decode().strip()
                lines.append(f"branch: {branch or '(detached)'}")
                log = subprocess.run(
                    ["git", "log", "--oneline", "-6"], cwd=str(root),
                    capture_output=True, timeout=5,
                ).stdout.decode().strip()
                if log:
                    lines.append("recent commits:")
                    lines.extend(f"  {entry}" for entry in log.splitlines())
            except (OSError, subprocess.TimeoutExpired):
                pass
        # Sized so every core conch/*.py module line (alphabetical map:
        # through runtime.py and beyond) survives the cut; the budget has
        # been bumped repeatedly as modules grew public symbols. The map
        # takes whatever the version/branch/commits header leaves under
        # INTROSPECT_OUTPUT_MAX (minus the final truncation margin), so a
        # long commit subject can no longer push runtime.py off the end.
        header_len = sum(len(line) + 1 for line in lines)
        budget = INTROSPECT_OUTPUT_MAX - header_len - 100
        overview = build_map_for_root(root, budget_chars=max(1000, budget))
        if overview:
            lines.append(overview)
        return "\n".join(lines)

    def _read_source(self, rel_path: str, start_line: int = 1) -> dict:
        rel_path = (rel_path or "").strip()
        if not rel_path:
            return self._text("Error: provide 'path' (e.g. conch/runtime.py)")
        root = conch_source_root().resolve()
        normalized = rel_path
        # In a checkout root/conch/runtime.py exists; in an installed wheel
        # root itself is site-packages/conch. Accept the same user-facing path
        # in both layouts.
        if (
            not (root / ".git").exists()
            and root.name == "conch"
            and normalized.startswith("conch/")
        ):
            normalized = normalized[len("conch/"):]
        target = (root / normalized).resolve()
        try:
            inside = target.is_relative_to(root)
        except AttributeError:  # python < 3.9 fallback (not expected)
            inside = str(target).startswith(str(root) + os.sep)
        if not inside:
            return self._text("Error: path escapes the conch source tree")
        if not target.is_file():
            return self._text(f"Error: no such file: {rel_path} "
                              "(use action='source_overview' to list files)")
        try:
            source_lines = target.read_text(errors="replace").splitlines()
        except OSError as exc:
            return self._text(f"Error reading {rel_path}: {exc}")
        total = len(source_lines)
        start = max(1, start_line)
        chunk: List[str] = []
        used = 0
        end = start - 1
        for i in range(start - 1, total):
            line = f"{i + 1:5d}| {source_lines[i]}"
            if used + len(line) + 1 > INTROSPECT_OUTPUT_MAX - 200:
                break
            chunk.append(line)
            used += len(line) + 1
            end = i + 1
        header = f"{rel_path} lines {start}-{end} of {total}"
        if end < total:
            header += f" (continue with start_line={end + 1})"
        # Bypass the generic middle-truncation: this output is already sized.
        return {"content": [{"type": "text", "text": header + "\n" + "\n".join(chunk)}]}


# ---------------------------------------------------------------------------
# public_api — search ~1400 free APIs and call no-auth ones directly
# ---------------------------------------------------------------------------

PUBLIC_API_TOOL = {
    "type": "function",
    "function": {
        "name": "public_api",
        "description": (
            "Search 1400+ free public APIs or call no-auth APIs directly. "
            "Use for discovering APIs, getting live data (weather, crypto, "
            "jokes, facts, translations, etc.), or helping users find APIs."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "categories", "call"],
                    "description": "search: find APIs by keyword. categories: list all categories. call: make an HTTP request.",
                },
                "query": {
                    "type": "string",
                    "description": "Search keywords (for search action)",
                },
                "category": {
                    "type": "string",
                    "description": "Filter by category name",
                },
                "auth": {
                    "type": "string",
                    "enum": ["any", "none", "apiKey", "OAuth"],
                    "description": "Filter by auth type (default: any)",
                },
                "url": {
                    "type": "string",
                    "description": "URL to call (for call action)",
                },
                "method": {
                    "type": "string",
                    "enum": ["GET", "POST"],
                    "description": "HTTP method (default GET)",
                },
                "params": {
                    "type": "object",
                    "description": "Query parameters or POST body",
                },
            },
            "required": ["action"],
        },
    },
}


class PublicApiClient:
    """Built-in tool for searching and calling public APIs."""

    name = "public_api"

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def call_tool(self, name: str, arguments: dict) -> dict:
        from . import public_apis

        action = arguments.get("action", "search")

        if action == "categories":
            cats = public_apis.get_categories()
            if not cats:
                return self._text("Failed to load API catalog. Try again later.")
            lines = [f"Public API categories ({sum(cats.values())} APIs total):\n"]
            for cat, count in cats.items():
                lines.append(f"  {cat}: {count}")
            return self._text("\n".join(lines))

        if action == "search":
            query = arguments.get("query", "")
            auth = arguments.get("auth", "any")
            category = arguments.get("category", "")
            results = public_apis.search(
                query=query,
                auth_filter=auth,
                category_filter=category,
            )
            if not results:
                return self._text(f"No APIs found matching '{query}'.")
            lines = [f"Found {len(results)} APIs:\n"]
            for api in results:
                auth_tag = f" [auth: {api['auth']}]" if api["auth"] != "none" else " [no auth]"
                lines.append(
                    f"  {api['name']} -- {api['description']}\n"
                    f"    {api['url']}{auth_tag}  ({api['category']})"
                )
            return self._text("\n".join(lines))

        if action == "call":
            url = arguments.get("url", "")
            method = arguments.get("method", "GET")
            params = arguments.get("params")
            if not url:
                return self._text("Error: 'url' is required for the call action.")
            result = public_apis.call_api(url, method, params)
            return self._text(result)

        return self._text(f"Unknown action: {action}")


# ---------------------------------------------------------------------------
# api_layer — authenticated access to APILayer marketplace APIs
# ---------------------------------------------------------------------------

_APILAYER_APIS = {
    "exchangerates_data": {
        "desc": "Exchange rates & currency conversion (170+ currencies)",
        "endpoints": "/latest, /convert, /symbols, /{date}, /timeseries, /fluctuation",
    },
    "fixer": {
        "desc": "Foreign exchange rates (Fixer)",
        "endpoints": "/latest, /convert, /symbols, /{date}, /timeseries, /fluctuation",
    },
    "currency_data": {
        "desc": "Currency data & conversion",
        "endpoints": "/live, /convert, /historical, /timeframe, /change, /list",
    },
    "number_verification": {
        "desc": "Phone number validation & lookup",
        "endpoints": "/validate?number=<number>",
    },
    "bad_words": {
        "desc": "Profanity/content moderation filter",
        "endpoints": "/bad_words?text=<text>",
    },
    "ip_to_location": {
        "desc": "IP address geolocation",
        "endpoints": "/check, /check?ip=<ip>",
    },
    "weatherstack": {
        "desc": "Weather data (current, historical, forecast)",
        "endpoints": "/current?query=<city>, /historical, /forecast",
    },
    "mediastack": {
        "desc": "Live news & headlines",
        "endpoints": "/news?keywords=<q>&languages=en",
    },
    "aviationstack": {
        "desc": "Flight tracking & aviation data",
        "endpoints": "/flights, /airports, /airlines",
    },
    "countrylayer": {
        "desc": "Country information (capital, population, languages)",
        "endpoints": "/name/{name}, /alpha/{code}, /all",
    },
    "vat_layer": {
        "desc": "EU VAT number validation",
        "endpoints": "/validate?vat_number=<number>",
    },
}

API_LAYER_TOOL = {
    "type": "function",
    "function": {
        "name": "api_layer",
        "description": (
            "Call APILayer marketplace APIs (authenticated). Available APIs: "
            "exchangerates_data (currency rates/conversion), fixer (forex), "
            "currency_data, number_verification (phone lookup), bad_words "
            "(content moderation), ip_to_location (IP geolocation), weatherstack "
            "(weather), mediastack (news), aviationstack (flights), countrylayer "
            "(country info), vat_layer (EU VAT). Use 'list' to see all APIs and "
            "endpoints, or 'call' to make an authenticated request."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "call"],
                    "description": "list: show available APIs and endpoints. call: make an API request.",
                },
                "api": {
                    "type": "string",
                    "description": "API name (e.g. 'exchangerates_data', 'weatherstack'). For call action.",
                },
                "endpoint": {
                    "type": "string",
                    "description": "API endpoint path (e.g. '/latest', '/convert'). For call action.",
                },
                "params": {
                    "type": "object",
                    "description": "Query parameters as key-value pairs (e.g. {\"from\": \"USD\", \"to\": \"EUR\", \"amount\": 100})",
                },
            },
            "required": ["action"],
        },
    },
}


class ApiLayerClient:
    """Built-in tool for calling APILayer marketplace APIs."""

    name = "api_layer"

    def __init__(self):
        self._api_key = ""

    def bind(self, api_key: str):
        self._api_key = api_key

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def call_tool(self, name: str, arguments: dict) -> dict:
        from . import public_apis

        action = arguments.get("action", "list")

        if action == "list":
            lines = ["APILayer APIs available:\n"]
            for api_name, info in _APILAYER_APIS.items():
                lines.append(f"  {api_name}")
                lines.append(f"    {info['desc']}")
                lines.append(f"    Endpoints: {info['endpoints']}")
                lines.append(f"    Base: https://api.apilayer.com/{api_name}")
                lines.append("")
            lines.append("Use action='call' with api=<name> endpoint=<path> params={...}")
            return self._text("\n".join(lines))

        if action == "call":
            if not self._api_key:
                return self._text("Error: API_LAYER_KEY not configured. Add it to ~/.config/conch/config")
            api = arguments.get("api", "").strip()
            endpoint = arguments.get("endpoint", "").strip()
            params = arguments.get("params")
            if not api:
                return self._text("Error: 'api' is required (e.g. 'exchangerates_data')")
            if not endpoint:
                return self._text("Error: 'endpoint' is required (e.g. '/latest')")
            if not endpoint.startswith("/"):
                endpoint = "/" + endpoint

            url = f"https://api.apilayer.com/{api}{endpoint}"
            headers = {"apikey": self._api_key}
            result = public_apis.call_api(url, "GET", params, headers=headers)
            return self._text(result)

        return self._text(f"Unknown action: {action}")


# ---------------------------------------------------------------------------
# llamaidx_registry — the self-hosted fleet registry as a chat data source
# ---------------------------------------------------------------------------

LLAMAIDX_REGISTRY_TOOL = {
    "type": "function",
    "function": {
        "name": "llamaidx_registry",
        "description": (
            "Query the llama-idx registry, the live data source for the "
            "user's self-hosted inference fleet (llama.cpp, Ollama, and "
            "OpenAI-compatible servers). Use fleet_status when the user "
            "asks what is running, which boxes/GPUs are up, degraded, or "
            "down, or why a server is unavailable — it includes down "
            "providers with their last error and last-seen time, plus "
            "per-model context size, quantization, loaded state, and "
            "modalities. Use list_models for the registry models conch can "
            "actually switch to; select one with conch_config "
            "action=set_model value=llamaidx/<provider>/<model>. Read-only: "
            "answers come from the registry's stored state and never wake "
            "or probe the boxes themselves."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["fleet_status", "list_models"],
                    "description": (
                        "fleet_status: every registered provider with "
                        "health, labels, and models (including down boxes "
                        "and models without tool support). list_models: "
                        "only the selectable tool-verified entries."
                    ),
                },
                "provider": {
                    "type": "string",
                    "description": (
                        "Optional exact provider name to narrow "
                        "fleet_status to one box (e.g. 'burt')."
                    ),
                },
            },
            "required": ["action"],
        },
    },
}


class LlamaidxRegistryClient:
    """Read-only chat surface over the llama-idx registry.

    Reporting only, never routing: model selection still goes through
    conch_config/set_model (or /model) with conch's probe-on-select, and
    this client only ever talks to the registry — not to the provider
    boxes it describes. Output is bounded by render_fleet_status. Auth is
    only ever reported as the NAME of an env var, never a value.
    """

    name = "llamaidx_registry"

    def __init__(self, config: dict):
        self._config = config

    def _text(self, msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    def call_tool(self, name: str, arguments: dict) -> dict:
        from .llamaidx import (
            fetch_llamaidx_status,
            get_llamaidx_url,
            list_llamaidx_models,
            render_fleet_status,
        )

        arguments = arguments or {}
        action = str(arguments.get("action") or "").strip()
        url = get_llamaidx_url(self._config)
        if not url:
            return self._text(
                "No llama-idx registry is configured (llamaidx_url is unset)."
            )

        if action == "fleet_status":
            # force_refresh: fleet questions ("is burt up?") deserve the
            # registry's current state, not a cached snapshot.
            status = fetch_llamaidx_status(self._config, force_refresh=True)
            if status is None:
                return self._text(
                    f"The llama-idx registry at {url} is unreachable, serves "
                    "an unsupported schema version, or is blocked by "
                    "local_only. Fleet status is unknown — do not guess at "
                    "provider health."
                )
            provider_filter = str(arguments.get("provider") or "").strip()
            if provider_filter:
                matching = [
                    p for p in status["providers"] if p["name"] == provider_filter
                ]
                if not matching:
                    known = ", ".join(
                        sorted(p["name"] for p in status["providers"])
                    ) or "none"
                    return self._text(
                        f"No provider named '{provider_filter}' in the "
                        f"registry. Registered providers: {known}."
                    )
                status = dict(status, providers=matching)
            return self._text(render_fleet_status(status))

        if action == "list_models":
            entries = list_llamaidx_models(self._config, force_refresh=True)
            if entries is None:
                return self._text(
                    f"The llama-idx registry at {url} is unreachable, serves "
                    "an unsupported schema version, or is blocked by "
                    "local_only. No registry models are selectable right now."
                )
            if not entries:
                return self._text(
                    "The registry is reachable but lists no tool-verified "
                    "models on up/degraded providers, so nothing is "
                    "selectable. Use fleet_status to see why (down boxes, "
                    "models that failed the tool probe)."
                )
            lines = ["Selectable registry models (tool-verified, on up/degraded providers):"]
            for entry in entries[:48]:
                bits = []
                if entry.get("ctx"):
                    bits.append(f"ctx={entry['ctx']}")
                bits.append("loaded" if entry.get("loaded") else "not loaded")
                if entry["degraded"]:
                    bits.append("provider degraded")
                lines.append(f"  - {entry['name']}  ({', '.join(bits)})")
            if len(entries) > 48:
                lines.append(f"  (+{len(entries) - 48} more)")
            lines.append(
                "Switch with conch_config action=set_model "
                "value=llamaidx/<provider>/<model> (conch re-probes tool "
                "support before committing)."
            )
            return self._text("\n".join(lines))

        return self._text(
            f"Unknown action '{action}'. Use fleet_status or list_models."
        )
