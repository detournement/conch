"""Per-session agent execution context (Swarm Phase 0).

``AgentSession`` owns what used to be process-global mutable state: provider
and model configuration, built-in tool clients, permission/agent mode, the
working directory for executed commands, execution budgets, and a cooperative
pause controller. It supplies ``runtime.chat_turn`` with an explicit context,
so the interactive shell, scheduled tasks, remote channel turns, and delegated
subagents need not mutate module globals. Independent sessions cannot leak
policy, cwd, tool state, or their emergency-brake state into each other.

The interactive CLI keeps its exact behavior by constructing its session
around :func:`conch.tooling.default_permissions`, which the module-level
``set_agent_mode``/``set_permission_mode`` helpers (and therefore ``/agent``,
the ``A`` approval answer, and config defaults) continue to operate on.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .ebrake import PauseController, agent_scope
from .tooling import PermissionState

_UNSET = object()


@dataclass
class SessionBudgets:
    """Execution budgets owned by one session.

    ``max_tool_rounds=0`` leaves the round count unlimited; positive values
    bound explicitly budgeted work such as background tasks and subagents.

    ``turn_token_budget`` of ``None`` defers to the session config's
    ``turn_token_budget`` key (current behavior); a number overrides it for
    this session only.
    """

    max_tool_rounds: int = 0
    turn_token_budget: Optional[int] = None


class AgentSession:
    """One agent execution context: config, clients, policy, cwd, budgets."""

    def __init__(
        self,
        config: dict,
        *,
        interactive: bool = False,
        permissions: Optional[PermissionState] = None,
        budgets: Optional[SessionBudgets] = None,
        cwd: Optional[str] = None,
        memory=None,
        pause_controller: Optional[PauseController] = None,
    ):
        # Live reference by design: interactive model/provider switches and
        # chat_turn's API fallback update the config dict in place.
        self.config = config
        self.interactive = bool(interactive)
        self.permissions = (
            permissions if permissions is not None else PermissionState()
        )
        self.budgets = budgets or SessionBudgets()
        self.cwd = str(cwd) if cwd else os.getcwd()
        self.memory = memory
        self.builtin_clients: Dict[str, Any] = {}
        self.chat_state = None
        self.mcp_clients: Dict[str, Any] = {}
        self._closed = False
        self._owns_clients = False
        self._closed_event = threading.Event()
        self._pause_controller = pause_controller or PauseController()
        self._owns_pause_controller = pause_controller is None

    @property
    def agents_paused(self) -> bool:
        """Whether this session tree is parked at its next safe boundary."""
        return self._pause_controller.paused

    def pause_agents(self) -> None:
        """Pause new requests, dispatches and spawns without cancelling work."""
        self._pause_controller.pause()

    def resume_agents(self) -> None:
        """Continue preserved work; closing a session cannot be undone."""
        self._pause_controller.resume()

    def agent_scope(self):
        """Enroll synchronous nested calls (or an explicit thread target)."""
        return agent_scope(self._pause_controller, self._closed_event)

    # -- derived provider/model state (always read live from config) --------

    @property
    def provider(self) -> str:
        return (self.config.get("provider") or "").lower()

    @property
    def model(self) -> str:
        return self.config.get("chat_model", self.config.get("model", "")) or ""

    def raw_fn(self):
        from .providers import RAW_FNS

        return RAW_FNS.get(self.provider)

    # -- tool clients --------------------------------------------------------

    def attach_clients(
        self,
        builtin_clients: Dict[str, Any],
        chat_state=None,
        mcp_clients: Optional[Dict[str, Any]] = None,
        *,
        bind: bool = True,
    ):
        """Adopt tool clients for this session.

        With ``bind=True`` (fresh clients owned by this session) every client
        that supports it is bound to this session's permission state and cwd.
        Use ``bind=False`` when the clients are shared with a parent session
        and must keep the parent's bindings (delegated subagents).
        """
        self.builtin_clients = builtin_clients or {}
        # Only a session that owns its clients stops their background
        # processes on close (a delegated child shares its parent's shell).
        self._owns_clients = bool(bind)
        if chat_state is not None:
            self.chat_state = chat_state
        if mcp_clients is not None:
            self.mcp_clients = mcp_clients
        if bind:
            for client in self.builtin_clients.values():
                if hasattr(client, "bind_permissions"):
                    client.bind_permissions(self.permissions)
                if hasattr(client, "set_cwd"):
                    client.set_cwd(self.cwd)
                if hasattr(client, "bind_owner_session"):
                    client.bind_owner_session(self)
        return self

    # -- turn execution ------------------------------------------------------

    def run_turn(
        self,
        messages: List[dict],
        *,
        tools=_UNSET,
        tool_map=_UNSET,
        max_tool_rounds: Optional[int] = None,
        on_token=None,
        input_fn=None,
        steering_fn=None,
        evaluation=None,
        route=None,
    ) -> tuple:
        """Run one agent turn through ``runtime.chat_turn``.

        The session installs its pause context for the whole turn, including
        synchronous nested skill calls, retries, compaction and summaries.

        ``steering_fn``, when supplied, atomically consumes pending user
        guidance at safe boundaries without interrupting inference or tools.
        """
        config = self.config
        provider = self.provider
        if route is not None:
            if not self.interactive or evaluation is not None or not self._owns_clients:
                raise ValueError("Routing requires the foreground terminal session")
            from .providers import RAW_FNS

            config = route.config
            provider = route.choice.provider
            raw_fn = RAW_FNS.get(provider)
        else:
            raw_fn = self.raw_fn()
        if raw_fn is None:
            if evaluation is not None:
                from .eval_policy import EvaluationError
                raise EvaluationError("unsupported", "Evaluation provider has no request adapter")
            if provider.startswith("plugin:"):
                import sys
                print("Plugin provider unavailable; choose a new provider.", file=sys.stderr)
                return "", {"error": "Plugin provider unavailable; choose a new provider.",
                            "input_tokens": 0, "output_tokens": 0, "model": self.model}
            raise RuntimeError(f"unknown provider '{self.provider}'")
        if tools is _UNSET:
            tools = getattr(self.chat_state, "tools", None)
        if tool_map is _UNSET:
            tool_map = getattr(self.chat_state, "tool_map", {}) or {}
        if self.budgets.turn_token_budget is not None:
            config = dict(config)
            config["turn_token_budget"] = self.budgets.turn_token_budget
        from .runtime import chat_turn

        try:
            with self.agent_scope():
                return chat_turn(
                    config,
                    provider,
                    raw_fn,
                    messages,
                    tools,
                    tool_map,
                    self.builtin_clients,
                    max_tool_rounds=(
                        max_tool_rounds
                        if max_tool_rounds is not None
                        else self.budgets.max_tool_rounds
                    ),
                    chat_state=self.chat_state,
                    on_token=on_token,
                    input_fn=input_fn,
                    steering_fn=steering_fn,
                    evaluation=evaluation,
                    route=route,
                )
        finally:
            # A skill can raise a finite session budget, never cap an
            # unlimited session. /rounds explicitly replaces that budget.
            wanted = int(
                getattr(self.chat_state, "requested_tool_rounds", 0) or 0
            )
            if evaluation is None and 0 < self.budgets.max_tool_rounds < wanted:
                self.budgets.max_tool_rounds = wanted

    # -- lifecycle -----------------------------------------------------------

    def close(self):
        """Release session-owned resources (SSH control sockets, MCP clients,
        local_shell background processes).

        Idempotent and never raises. Child sessions built on a parent's
        shared clients never include ``ssh_remote`` (it is excluded from
        delegated and remote toolsets), so closing a child cannot tear down
        the parent's connections.
        """
        if self._closed:
            return
        self._closed = True
        self._closed_event.set()
        if self._owns_pause_controller:
            self._pause_controller.close()
        shell = self.builtin_clients.get("local_shell")
        if self._owns_clients:
            for stop in ("stop_interpreters", "stop_background_processes"):
                try:
                    if hasattr(shell, stop):
                        getattr(shell, stop)()
                except Exception:
                    pass
        fanout = self.builtin_clients.get("fan_out")
        if fanout is not None and (self._owns_clients or getattr(fanout, "_session", None) is self):
            try:
                if hasattr(fanout, "close"):
                    fanout.close()
                else:
                    fanout.stop()
            except Exception:
                pass
        if self._owns_clients:
            for name in ("code_intel", "read_result"):
                client = self.builtin_clients.get(name)
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass
        ssh = self.builtin_clients.get("ssh_remote")
        if hasattr(ssh, "close"):
            try:
                ssh.close()
            except Exception:
                pass
        if self.mcp_clients:
            try:
                from . import mcp as mcp_mod

                mcp_mod.close_all(self.mcp_clients)
            except Exception:
                pass
            self.mcp_clients = {}
