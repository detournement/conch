"""Remote agentic loop (plan 4.3): channel message → conversation →
chat_turn → reply back over the channel.

Safety posture (hard requirements from the plan):
- Inbound senders must be allowlisted per channel (enforced in channels.py —
  fail closed).
- Remote sessions are capped at **safe_auto** permissions regardless of the
  local agent/yolo mode: read-only commands run, anything else becomes an
  approval request posted over the channel ("approve <id>" / "deny <id>").
  Destructive commands are never auto-approved remotely.
- Remote sessions never get self-management or delegation tools.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from . import plugins
from .channels import ChannelManager, InboundMessage
from .policy import evaluate_required_policy
from .tooling import (
    LocalShellClient,
    LocalShellPolicy,
    is_destructive_command,
    is_remote_safe_command,
)


def _state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "conch"


REMOTE_REPLY_MAX_CHARS = 3000
REMOTE_APPROVAL_TTL_SECONDS = 600
_APPROVE_RE = re.compile(r"^\s*(approve|deny)\s+#?(\d+)\s*$", re.IGNORECASE)
# Never send malformed decisions or quoted mission approval IDs to a model
# or plugin, even when this host has no kernel bridge.
_DECISION_ATTEMPT = re.compile(r"^\s*/?(?:approve|deny)\b|\bapr-", re.IGNORECASE)
_MISSION_DECISION = re.compile(r"(?i:approve|deny)[ \t]+apr-\S+")
#: `input msn-<id> <text>` — a channel message addressed to a mission. The
#: text routes straight into the kernel inbox (an addressed wake), never
#: through a model turn; it is only honored when a kernel bridge is wired.
MISSION_INPUT_RE = re.compile(
    r"^\s*input\s+(msn-[0-9a-f]+-[0-9a-f]+)[\s:]+(.+)$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class RemoteContext:
    """One allowlisted inbound message and its origin-bound approval surface."""

    plugin: str
    config: dict
    message: InboundMessage
    approvals: ApprovalStore
    notify: Callable[[str, str, str], Any]
    interrupt: Callable[[str, str, str], Any]

    def request(self, kind: str, description: str, payload: dict) -> int:
        """Propose this plugin's registered action; never a shell command."""
        msg = self.message
        request_id = self.approvals.add(
            description, msg.channel, msg.thread_id, msg.sender,
            kind=kind, payload=payload, plugin=self.plugin,
        )
        self.interrupt(
            f"Approval needed [#{request_id}] ({self.plugin}: {kind}):\n"
            f"  {description}\nReply 'approve {request_id}' or 'deny {request_id}'.",
            msg.channel, msg.thread_id,
        )
        return request_id


@dataclass(frozen=True)
class RemoteTool:
    plugin: str
    factory: Callable[[RemoteContext], Any]


@dataclass(frozen=True)
class ChannelIntake:
    plugin: str
    handler: Callable[[RemoteContext], Optional[str]]


@dataclass(frozen=True)
class ApprovalAction:
    plugin: str
    handler: Callable[[RemoteContext, int, dict, str], str]
    reissue: Optional[Callable[[RemoteContext], Optional[str]]] = None
    revision: str = ""
    dependencies: tuple[str, ...] = ()

    def pin(self) -> Optional[dict]:
        """Bind supplied data and any other plugins implementing the action."""
        records = []
        for name in (self.plugin, *self.dependencies):
            record = plugins.active_plugin(name)
            if not record:
                return None
            records.append({key: record[key] for key in ("name", "version", "digest", "dependency_digests")
                            if key in record})
        pin = records[0]
        if self.dependencies:
            pin["dependencies"] = records[1:]
        if self.revision:
            pin["revision"] = self.revision
        return pin


def _registered(kind, registration):
    plugins.load_builtin_plugins()
    for name, value in plugins.extensions(kind):
        # A registration cannot borrow a different plugin's identity.
        if (isinstance(value, registration) and value.plugin
                and plugins.plugin_owner(kind, name) == value.plugin):
            yield name, value


def _action(kind: str) -> Optional[ApprovalAction]:
    for name, action in _registered("approval", ApprovalAction):
        if name == kind:
            return action
    return None


# ---------------------------------------------------------------------------
# Approval store (durable: approvals survive a conch restart)
# ---------------------------------------------------------------------------

def _fingerprint(request_id: int, entry: dict) -> str:
    # Include the ID so an intact proposal cannot be moved to another slot.
    data = json.dumps([request_id, entry], sort_keys=True, separators=(",", ":"),
                      allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


class ApprovalStore:
    def __init__(self):
        self._path = _state_dir() / "remote_approvals.json"

    @contextmanager
    def _locked(self):
        # The daemon and the shell may both consume. Lock a stable inode,
        # not the approvals file which is atomically replaced on each write.
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self._path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield self._load()

    def _load(self) -> Dict[str, Any]:
        try:
            return json.loads(self._path.read_text())
        except FileNotFoundError:
            # Never recycle request IDs because state was unreadable.
            return {"next_id": 1, "pending": {}}

    def _save(self, data: Dict[str, Any]):
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self._path.parent, delete=False
        ) as tmp:
            try:
                json.dump(data, tmp, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self._path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def add(
        self,
        command: str,
        channel: str,
        thread_id: str,
        sender: str = "",
        timeout: int = 60,
        *,
        kind: str = "command",
        payload: Optional[Dict[str, Any]] = None,
        plugin: Optional[str] = None,
    ) -> int:
        """Pin a shell command or a registered action and its exact payload."""
        if kind == "command":
            if plugin is not None or payload is not None:
                raise ValueError("A plugin action cannot request shell approval")
        else:
            action = _action(kind)
            pin = action.pin() if action else None
            if not pin or (plugin is not None and plugin != pin["name"]):
                raise ValueError(f"No active approval handler for {kind!r}")
            if not (channel and thread_id and sender and isinstance(payload, dict)):
                raise ValueError("Plugin approvals require an origin and payload")
        with self._locked() as data:
            request_id = int(data["next_id"])
            data["next_id"] = request_id + 1
            entry: Dict[str, Any] = {
                "command": command,
                "channel": channel,
                "thread_id": thread_id,
                "sender": sender,
                "timeout": timeout,
                "created_at": time.time(),
            }
            if kind != "command":
                entry.update(kind=kind, plugin=pin, payload=payload)
            entry["fingerprint"] = _fingerprint(request_id, entry)
            data["pending"][str(request_id)] = entry
            self._save(data)
            return request_id

    def pop(self, request_id: int) -> Optional[Dict[str, Any]]:
        with self._locked() as data:
            entry = data["pending"].pop(str(request_id), None)
            if entry is not None:
                self._save(data)
            return entry

    def consume(
        self,
        request_id: int,
        *,
        channel: str,
        thread_id: str,
        sender: str,
        max_age: float = REMOTE_APPROVAL_TTL_SECONDS,
    ) -> tuple:
        """Atomically consume an unexpired approval bound to its origin."""
        entry, error, _ = self._consume(request_id, channel, thread_id, sender, max_age)
        return entry, error

    def _consume(self, request_id, channel, thread_id, sender, max_age):
        """Return the exact action checked, including for expiry reissue."""
        with self._locked() as data:
            pending = data["pending"]
            entry = pending.get(str(request_id))
            if entry is None:
                return None, "missing", None
            origin = (entry.get("channel"), entry.get("thread_id"), entry.get("sender"))
            if origin != (channel, thread_id, sender):
                return None, "origin_mismatch", None
            del pending[str(request_id)]
            self._save(data)

        # Burn the ID before handing control to any plugin. In particular,
        # an interrupted or denied dispatch must not be retryable.
        fingerprint = entry.pop("fingerprint", None)
        if fingerprint != _fingerprint(request_id, entry):
            return None, "stale", None
        action = None
        if "kind" in entry:
            action = _action(entry["kind"])
            if not action or not entry.get("plugin") or action.pin() != entry["plugin"]:
                return None, "stale", None
        if max_age > 0 and time.time() - entry["created_at"] > max_age:
            return None, "expired", action
        return entry, "", action

    def pending(self) -> Dict[str, Any]:
        return self._load()["pending"]


# ---------------------------------------------------------------------------
# Remote-capped shell
# ---------------------------------------------------------------------------

class RemoteShellClient(LocalShellClient):
    """local_shell for remote sessions: capped at safe_auto regardless of the
    local agent mode. Safe/allowlisted commands run; everything else posts an
    approval request over the channel and returns immediately."""

    def __init__(
        self,
        approvals: ApprovalStore,
        notify_fn,
        channel: str,
        thread_id: str,
        sender: str = "",
    ):
        super().__init__()
        self.set_policy(LocalShellPolicy(interactive=False, allow_auto_execute=False))
        self._approvals = approvals
        self._notify_fn = notify_fn
        self._channel = channel
        self._thread_id = thread_id
        self._sender = sender

    def call_tool(self, name: str, arguments: dict) -> dict:
        if "interpreter" in arguments or "reset" in arguments:
            return self._text("Refused: interpreters are not available in remote channel sessions.")
        cmd = (arguments.get("command") or "").strip()
        timeout = int(arguments.get("timeout", 60))
        if not cmd:
            return self._text("Error: empty command")
        if arguments.get("background") not in (None, False, "", "false", 0):
            # This client lives for one inbound turn and nobody at the
            # machine could watch or stop what it left running.
            return self._text(
                "Refused: background processes are not available in remote "
                "channel sessions. Run the command in the foreground (it is "
                "bounded by its timeout) or ask the user to start it locally."
            )
        # safe_auto cap: only plain read-only commands (or explicitly
        # allowlisted prefixes) run unattended — never destructive ones.
        if not is_destructive_command(cmd) and (
            is_remote_safe_command(cmd) or self._prefix_allowed(cmd)
        ):
            return self._run_command(cmd, timeout)
        request_id = self._approvals.add(
            cmd,
            self._channel,
            self._thread_id,
            self._sender,
            timeout,
        )
        self._notify_fn(
            f"Approval needed [#{request_id}]:\n  {cmd}\n"
            f"Reply 'approve {request_id}' or 'deny {request_id}'.",
            self._thread_id,
        )
        return self._text(
            f"Command requires user approval (request #{request_id} sent over "
            f"{self._channel}). Do not retry it; tell the user it is pending "
            "and continue with what you can do without it."
        )


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------

REMOTE_SYSTEM_PROMPT = (
    "You are Conch, an LLM shell assistant, operating REMOTELY over {channel}. "
    "The user is not at the machine. Keep replies short and plain-text "
    "(no markdown tables; this may be SMS). Shell access is restricted: "
    "read-only commands run immediately; anything else creates an approval "
    "request the user must confirm — when that happens, say so and move on. "
    "Interactive terminal and SSH-control tools are unavailable remotely."
)

# Tools a remote session must never see. personal_items is deliberately
# NOT here: channel capture ("todo: renew passport by Oct 1" over SMS) is
# a design goal of the personal-items plan, and the fail-closed sender
# allowlists in channels.py gate who can reach it. Plugin session tools
# additionally require an explicit, origin-bound remote factory.
REMOTE_EXCLUDED_TOOLS = {
    "delegate_task", "fan_out", "conch_config", "manage_tools", "skill_manage",
    "todo_list", "api_layer", "conch_introspect", "interactive_terminal",
    "ssh_remote", "fleet_delegate",
    # No way to review a diff over a channel. read_file and web_fetch stay:
    # their per-turn remote variants never prompt (see _remote_clients).
    "edit_file", "write_file", "code_intel", "read_result",
    # Background processes belong to the hosting terminal session; remote
    # turns can neither start them nor watch or stop the host's.
    "process_output", "process_kill", "process_list",
}


class RemoteLoop:
    """Polls channels, maps threads to conversations, runs turns, replies.

    Hosting: the interactive shell shares its live session state
    (``session=``/``chat_state=``/``builtin_clients=``); the edge daemon
    instead passes ``turn_session_factory`` so every inbound turn gets a
    fresh, fully wired host session — the same bootstrap wiring (provider
    config, env overrides, tool state) its mission sessions use. Either
    way the per-turn safety posture is identical: safe_auto cap, excluded
    tools, origin-bound approvals, bounded replies.

    Coordination: when ``intake_gate`` is set (kernel mode), every polling
    pass must first acquire the kernel channel-intake lease through it —
    exactly one consumer polls the channels no matter how many processes
    are running; ``stop()`` releases the lease for immediate handoff.
    """

    def __init__(self, config: dict, conv_mgr=None, chat_state=None,
                 builtin_clients: Optional[Dict[str, Any]] = None,
                 session=None, turn_session_factory=None,
                 mission_input=None, intake_gate=None, mission_decision=None):
        # An AgentSession may be passed instead of loose config/state; the
        # explicit keyword arguments still win so tests and older callers
        # keep working unchanged.
        self._session = session
        if session is not None:
            config = config or session.config
            chat_state = chat_state or session.chat_state
            builtin_clients = builtin_clients or session.builtin_clients
        self.config = config or {}
        self.manager = ChannelManager(self.config)
        self.approvals = ApprovalStore()
        self._conv_mgr = conv_mgr
        self._chat_state = chat_state
        self._builtin_clients = builtin_clients or {}
        self._turn_session_factory = turn_session_factory
        self._mission_input = mission_input
        self._mission_decision = mission_decision
        self._intake_gate = intake_gate
        self._sessions_path = _state_dir() / "remote_sessions.json"
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._turn_lock = threading.RLock()

    # --- session mapping (channel thread == conch conversation) -----------

    def _load_sessions(self) -> Dict[str, str]:
        try:
            return json.loads(self._sessions_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    def _save_sessions(self, sessions: Dict[str, str]):
        self._sessions_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._sessions_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(sessions, indent=2))
        tmp.replace(self._sessions_path)
        try:
            self._sessions_path.chmod(0o600)
        except OSError:
            pass

    def _conversation_for(self, message: InboundMessage):
        """Load (or create) the conversation mapped to this channel thread."""
        if self._conv_mgr is None:
            from .conversations import ConversationManager
            self._conv_mgr = ConversationManager()
        key = f"{message.channel}:{message.thread_id}"
        sessions = self._load_sessions()
        conv = None
        if key in sessions:
            conv = self._conv_mgr.load(sessions[key])
        if conv is None:
            provider = (self.config.get("provider") or "").lower()
            model = self.config.get("chat_model", self.config.get("model", ""))
            conv = self._conv_mgr.create(model=model, provider=provider)
            conv.title = f"[{message.channel}] {message.sender}"
            sessions[key] = conv.id
            self._save_sessions(sessions)
        return conv

    # --- turn execution ----------------------------------------------------

    def _notify_interrupt(self, text: str, channel: str, thread_id: str):
        """Approval requests are interrupts: deliver over the thread's
        channel AND (when ``notify_push = ntfy`` is routed) as a push
        notification, so a phone buzzes even when the conversation
        transport is quiet. Push is best-effort and never gates the
        channel delivery."""
        self.manager.push_interrupt(
            text, title="Conch: approval needed", priority="high",
            tags="lock",
        )
        return self.manager.notify(text, channel=channel, thread_id=thread_id)

    def _context(self, plugin: str, message: InboundMessage) -> RemoteContext:
        return RemoteContext(
            plugin, self.config, message, self.approvals,
            self.manager.notify, self._notify_interrupt,
        )

    def _remote_clients(
        self, pool: Dict[str, Any], channel: str, thread_id: str, sender: str,
        *, message: Optional[InboundMessage] = None,
    ) -> Dict[str, Any]:
        plugins.load_builtin_plugins()
        clients = {
            k: v for k, v in (pool or {}).items()
            if k not in REMOTE_EXCLUDED_TOOLS and k != "local_shell"
            and not plugins.plugin_owner("session_tool", k)
        }
        clients["local_shell"] = RemoteShellClient(
            self.approvals,
            lambda text, tid: self._notify_interrupt(text, channel, tid),
            channel,
            thread_id,
            sender,
        )
        variants: Dict[int, Any] = {}
        for key in ("read_file", "grep", "glob", "web_fetch"):
            # The pool's clients carry the hosting session's interactive
            # policy and permission mode; remote turns get non-interactive
            # prompt_all copies, so guarded reads and unlisted fetches
            # refuse instead of prompting the local terminal (or riding
            # the host's /agent mode). One copy per shared client.
            client = clients.get(key)
            if hasattr(client, "remote_variant"):
                if id(client) not in variants:
                    variants[id(client)] = client.remote_variant()
                clients[key] = variants[id(client)]
        for name, tool in _registered("remote_tool", RemoteTool):
            if (name not in pool or name in REMOTE_EXCLUDED_TOOLS or name == "local_shell"
                    or plugins.plugin_owner("session_tool", name) != tool.plugin):
                continue
            origin = message or InboundMessage(channel, sender, "", thread_id)
            client = tool.factory(self._context(tool.plugin, origin))
            if client is not None:
                clients[name] = client
        return clients

    def _remote_tools(self, chat_state, clients):
        # The host's tool_map also contains its local clients. Never leave a
        # fallback route through it to an excluded or unswapped local tool.
        def allowed(name):
            return (name not in REMOTE_EXCLUDED_TOOLS and
                    (name in clients or not plugins.plugin_owner("session_tool", name)))

        tools = [
            t for t in getattr(chat_state, "tools", None) or []
            if allowed(t.get("function", {}).get("name"))
        ]
        tool_map = {
            name: clients.get(name, client)
            for name, client in (getattr(chat_state, "tool_map", None) or {}).items()
            if allowed(name)
        }
        return tools or None, tool_map

    def _run_turn(self, message: InboundMessage) -> str:
        from .providers import RAW_FNS
        from .session import AgentSession
        from .tooling import PermissionState

        provider = (self.config.get("provider") or "").lower()
        raw_fn = RAW_FNS.get(provider)
        if raw_fn is None:
            return f"conch: unknown provider '{provider}'"
        conv = self._conversation_for(message)
        system_prompt = REMOTE_SYSTEM_PROMPT.format(channel=message.channel)
        messages = conv.messages
        if not messages or messages[0].get("role") != "system":
            messages.insert(0, {"role": "system", "content": system_prompt})
        else:
            messages[0]["content"] = system_prompt
        messages.append({"role": "user", "content": message.text})

        host = None
        session = None
        chat_state = self._chat_state
        clients_pool = self._builtin_clients
        try:
            if self._turn_session_factory is not None:
                # Headless host (edge daemon): a fresh fully-wired session
                # per inbound turn, closed when the turn ends.
                host = self._turn_session_factory()
                chat_state = host.chat_state
                clients_pool = host.builtin_clients
            # Each inbound turn is its own child session with a fresh,
            # never-agent-mode permission state: the local /agent toggle can
            # never lift the remote safe_auto cap, and remote turns cannot
            # mutate the hosting session's policy. Shared clients keep their
            # own bindings (bind=False); the shell is a per-turn
            # RemoteShellClient.
            parent = self._session or host
            session = AgentSession(
                dict(self.config),
                interactive=False,
                permissions=PermissionState(),
                pause_controller=getattr(parent, "_pause_controller", None),
            )
            session.attach_clients(
                self._remote_clients(
                    clients_pool, message.channel, message.thread_id,
                    message.sender, message=message,
                ),
                bind=False,
            )
            tools, tool_map = self._remote_tools(chat_state, session.builtin_clients)
            reply, usage = session.run_turn(
                messages,
                tools=tools,
                tool_map=tool_map,
                max_tool_rounds=int(self.config.get("remote_rounds", 8) or 8),
            )
        finally:
            if session is not None:
                session.close()
            if host is not None:
                host.close()
        if usage.get("error"):
            reply = ("conch: the model backend is unreachable right now — "
                     "try again later.")
        in_tok = usage.get("input_tokens", 0)
        out_tok = usage.get("output_tokens", 0)
        if in_tok or out_tok:
            from .providers import record_session_usage

            record_session_usage(
                conv.usage, provider,
                usage.get("model") or self.config.get("chat_model", self.config.get("model", "")),
                in_tok, out_tok, self.config,
                cache_read_tokens=usage.get("cache_read_input_tokens", 0),
                cache_write_tokens=usage.get("cache_creation_input_tokens", 0),
            )
        if reply:
            messages.append({"role": "assistant", "content": reply})
        conv.messages = messages
        if self._conv_mgr is not None:
            self._conv_mgr.save(conv)
        return reply or "(no response)"

    def _maybe_channel_intake(self, message: InboundMessage) -> Optional[str]:
        """First matching intake handles the message instead of a model turn."""
        for _, intake in _registered("channel", ChannelIntake):
            reply = intake.handler(self._context(intake.plugin, message))
            if reply is not None:
                return reply
        return None

    # --- mission-addressed input ------------------------------------------------

    def _maybe_mission_input(self, message: InboundMessage) -> Optional[str]:
        """`input msn-… <text>` delivers the text to that mission through
        the kernel inbox and wakes it — an addressed event, never a model
        turn. Only active when a kernel bridge is wired (daemon-hosted
        intake, or a kernel-mode shell); otherwise the text falls through
        to the normal turn."""
        if self._mission_input is None:
            return None
        match = MISSION_INPUT_RE.match(message.text)
        if match is None:
            return None
        return self._mission_input(
            match.group(1), match.group(2).strip(), message
        )

    # --- inbound dispatch ----------------------------------------------------

    def handle_inbound(self, message: InboundMessage) -> str:
        """Process one allowlisted inbound message; returns the reply text
        that was sent back over the channel."""
        from .runtime import serialized_agent_execution

        with self._turn_lock, serialized_agent_execution():
            match = _APPROVE_RE.match(message.text)
            if match:
                reply = self._handle_approval(match, message)
            elif _DECISION_ATTEMPT.search(message.text):
                reply = "Mission decision not accepted."
                text = message.text.strip()
                if self._mission_decision and _MISSION_DECISION.fullmatch(text):
                    channel = self.manager.get(message.channel)
                    if (channel and channel.name == message.channel != "local"
                            and message.thread_id.strip()
                            and channel.sender_allowed(message.sender)):
                        verb, approval_id = text.split()
                        reply = self._mission_decision(approval_id, verb.lower(), message)
            else:
                reply = self._maybe_mission_input(message)
                if reply is None:
                    reply = self._maybe_channel_intake(message)
                if reply is None:
                    reply = self._run_turn(message)
            reply = self._bound_reply(reply)
            self.manager.notify(
                reply, channel=message.channel, thread_id=message.thread_id
            )
            return reply

    def _bound_reply(self, reply: str) -> str:
        from .runtime import truncate_middle
        return truncate_middle(reply or "(no response)", REMOTE_REPLY_MAX_CHARS)

    def _handle_approval(self, match, message: InboundMessage) -> str:
        verb = match.group(1).lower()
        request_id = int(match.group(2))
        try:
            ttl = float(
                self.config.get(
                    "remote_approval_ttl", REMOTE_APPROVAL_TTL_SECONDS
                )
                or REMOTE_APPROVAL_TTL_SECONDS
            )
        except (TypeError, ValueError):
            ttl = REMOTE_APPROVAL_TTL_SECONDS
        entry, error, action = self.approvals._consume(
            request_id, message.channel, message.thread_id, message.sender, ttl,
        )
        if entry is None:
            if error == "expired":
                if action and action.reissue:
                    reissued = action.reissue(self._context(action.plugin, message))
                    if reissued:
                        return reissued
                return f"Approval #{request_id} expired; request it again."
            if error == "origin_mismatch":
                return (
                    f"Approval #{request_id} belongs to a different sender "
                    "or conversation."
                )
            if error == "stale":
                return (
                    f"Approval #{request_id} is stale or the plugin is unavailable; "
                    "nothing was done. Request it again."
                )
            return f"No pending approval #{request_id}."
        if action:
            if verb == "approve":
                decision = evaluate_required_policy(
                    "remote.approval", {"id": request_id, **deepcopy(entry)}
                )
                if not decision.allowed:
                    return (
                        f"Approval #{request_id} denied by required policy: "
                        f"{decision.reason or decision.check or 'no reason given'}"
                    )
            return action.handler(
                self._context(action.plugin, message), request_id, entry, verb
            )
        if verb == "deny":
            return f"Denied #{request_id}: `{entry['command']}` will not run."
        from .tooling import run_hook

        command = entry["command"]
        arguments = {
            "command": command,
            "timeout": int(entry.get("timeout", 60) or 60),
        }
        # Even an explicitly user-approved command passes required policy:
        # deterministic policy authorizes, and it fails closed.
        decision = evaluate_required_policy(
            "pre_tool_use",
            {
                "tool": "local_shell",
                "arguments": arguments,
                "remote_approval": {
                    "id": request_id,
                    "channel": message.channel,
                    "thread_id": message.thread_id,
                    "sender": message.sender,
                },
            },
        )
        if not decision.allowed:
            return (
                f"Approval #{request_id} denied by required policy: "
                f"{decision.reason or decision.check or 'no reason given'}"
            )
        allowed, hook_out = run_hook(
            "pre_tool_use",
            {
                "tool": "local_shell",
                "arguments": arguments,
                "remote_approval": {
                    "id": request_id,
                    "channel": message.channel,
                    "thread_id": message.thread_id,
                    "sender": message.sender,
                },
            },
            self.config,
        )
        if not allowed:
            return (
                f"Approval #{request_id} was blocked by pre_tool_use hook: "
                f"{hook_out or 'no reason provided'}"
            )
        if hook_out:
            return (
                f"Approval #{request_id} was not run because the hook tried "
                "to rewrite an already-approved command."
            )
        # Explicit user approval: run the exact command that was proposed.
        shell = LocalShellClient()
        shell.set_policy(LocalShellPolicy(interactive=False, allow_auto_execute=True))
        result = shell.call_tool("local_shell", arguments)
        output = result.get("content", [{}])[0].get("text", "")
        run_hook(
            "post_tool_use",
            {
                "tool": "local_shell",
                "arguments": arguments,
                "result": output,
                "remote_approval_id": request_id,
            },
            self.config,
        )
        return f"Ran #{request_id}: {command}\n\n{output}"

    # --- polling -------------------------------------------------------------

    def poll_once(self) -> int:
        """One polling pass; returns the number of messages handled.

        With an intake gate wired, the pass runs only while this process
        holds the kernel channel-intake lease — channel cursors advance
        exactly once, under exactly one consumer.
        """
        if self._intake_gate is not None and not self._intake_gate.acquire():
            return 0
        handled = 0
        for message in self.manager.poll_all():
            try:
                self.handle_inbound(message)
                handled += 1
            except Exception as exc:
                import sys
                print(f"  \033[33m⚠ remote loop error: {exc}\033[0m", file=sys.stderr)
        return handled

    def _loop(self):
        interval = float(self.config.get("remote_poll_interval", 60) or 60)
        while not self._stop.is_set():
            self.poll_once()
            self._stop.wait(interval)

    def start(self):
        if not self.manager.configured():
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        if self._intake_gate is not None:
            # Immediate handoff: the next consumer (usually the daemon)
            # acquires the lease on its next pass instead of waiting out
            # the lease TTL.
            try:
                self._intake_gate.release()
            except Exception:
                pass
