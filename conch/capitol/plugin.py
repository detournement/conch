"""Capitol's registrations against the foundation plugin seams.

This module is what the foundation actually imports (via
:func:`conch.plugins.load_builtin_plugins`); everything heavy —
``CapitolRuntime``, the supervisor, the drivers — stays behind lazy
imports inside the registered callables, so unconfigured installs never
load the adapter and the shell-first invariant holds.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..plugins import (
    Component,
    SlashCommand,
    register_component,
    register_credential_provider,
    extensions,
    register_daemon_service,
    register_extension,
    register_mission_tool_provider,
    register_session_tool_provider,
    register_skill_directory,
    register_slash_command,
)
from . import docs_plugin, mission_plugin, remote_plugin  # noqa: F401


# Only the names of credential environment variables are configuration.
for key in (
    "capitol_base_url", "capitol_org", "capitol_agent", "capitol_bearer_env",
    "capitol_poll_seconds", "capitol_admin", "capitol_platform_url",
    "capitol_admin_token_env", "capitol_docs_url",
):
    register_extension("config_env", f"CONCH_{key.upper()}", key)

register_skill_directory("works", lambda: Path(__file__).parent / "skills_data")


def _tool_hint() -> str:
    """Tools load at startup, so settings saved since then need only a
    restart."""
    from ..config import load_config

    config = load_config()
    if all(str(config.get(key) or "").strip() for key in
           ("capitol_base_url", "capitol_org", "capitol_agent")):
        return ("the Capitol runtime tool: it is installed and configured, "
                "but this session did not load it. Exit and restart conch")
    return ("the Capitol runtime tool: `/install works`, then set "
            "capitol_base_url (+ capitol_org, capitol_agent) in the conch "
            "config and restart conch")


register_extension("tool_hint", "capitol_control", _tool_hint)


def _configured(config: dict) -> bool:
    return bool(str(config.get("capitol_base_url") or "").strip())


# ---------------------------------------------------------------------------
# Session tool: capitol_control for local sessions (bootstrap/tooling seam).
# ---------------------------------------------------------------------------

class CapitolSessionToolProvider:
    """The model-callable Capitol runtime surface (never admin).

    Config-gated on ``capitol_base_url``. Mission sessions swap this
    client out for the envelope-scoped one (mission provider below);
    remote turns swap in an origin-bound variant whose start proposes an
    approval.
    """

    def build_session_client(self, config: dict):
        if not _configured(config):
            return None
        from .tool import CapitolSessionClient

        return CapitolSessionClient(config)

    def tool_def(self) -> dict:
        from .tool import CAPITOL_SESSION_TOOL

        return CAPITOL_SESSION_TOOL


# ---------------------------------------------------------------------------
# Mission tool: envelope-scoped capitol_control (kernel engine seam).
# ---------------------------------------------------------------------------

class CapitolMissionToolProvider:
    """Mission authority is spec-derived: the interactive builtin is
    dropped by the engine, and the envelope-scoped tool exists only when
    the mission spec grants a capitol envelope at all."""

    def attach_mission_control(self, control, store, mission,
                               session_id: str, config: dict) -> None:
        spec = mission.get("spec") or {}
        capitol_spec = spec.get("capitol") or {}
        if capitol_spec.get("allow_start") or capitol_spec.get(
            "allow_respond"
        ):
            # Import stays lazy: missions without Capitol authority never
            # load the adapter (shell-first invariant).
            from .supervisor import CapitolControlClient

            control.capitol = CapitolControlClient(
                store, mission, session_id, config
            )

    def build_mission_tool(
        self, mission: Dict[str, Any], config: dict, control
    ) -> Optional[Tuple[dict, Any]]:
        client = getattr(control, "capitol", None)
        if client is None:
            return None
        from .supervisor import CAPITOL_CONTROL_TOOL

        return CAPITOL_CONTROL_TOOL, client


# ---------------------------------------------------------------------------
# Daemon service: Capitol run supervision on its own cadence.
# ---------------------------------------------------------------------------

class CapitolDaemonService:
    """One Capitol supervision pass per cadence inside the daemon tick.

    Unconfigured installs never import the adapter; a failing pass logs
    once per distinct error and retries on cadence — Capitol being down
    degrades bindings, never the daemon.
    """

    def __init__(self, store, config: dict, log=print, clock=None):
        import time

        self.store = store
        self.config = config
        self.log = log
        self.clock = clock or time.time
        self.supervisor = None
        self.last_poll = 0.0
        self._error = ""

    def _fully_configured(self) -> bool:
        return bool(
            str(self.config.get("capitol_base_url") or "").strip()
            and str(self.config.get("capitol_org") or "").strip()
            and str(self.config.get("capitol_agent") or "").strip()
        )

    def tick(self, stats: Dict[str, int]) -> None:
        if not self._fully_configured():
            return
        now = float(self.clock())
        try:
            poll_seconds = float(
                self.config.get("capitol_poll_seconds") or 10.0
            )
        except (TypeError, ValueError):
            poll_seconds = 10.0
        if now - self.last_poll < max(poll_seconds, 1.0):
            return
        self.last_poll = now
        try:
            if self.supervisor is None:
                from .supervisor import CapitolSupervisor

                self.supervisor = CapitolSupervisor(
                    self.store, self.config, log=self.log,
                    clock=self.clock,
                )
            capitol_stats = self.supervisor.tick()
            self._error = ""
            for key, value in capitol_stats.items():
                if value:
                    stats[f"capitol_{key}"] = (
                        stats.get(f"capitol_{key}", 0) + value
                    )
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            if message != self._error:
                self._error = message
                self.log(f"capitol supervision error: {message}")


# ---------------------------------------------------------------------------
# Slash commands: /capitol and /compile.
# ---------------------------------------------------------------------------

def _run_capitol(arg: str, config: dict):
    # Generic Capitol control surface (A2Actrl parity): runtime reads
    # and steering over CapitolRuntime, gated admin over CapitolAdmin,
    # and the flow-pack surface.
    from .commands import run_capitol_command

    run_capitol_command(arg, config)
    return None


def _run_compile(arg: str, config: dict):
    # ProcessCompiler (process-compiler plan C1/C2): goal → reviewed
    # Architecture Card → materialized, drilled, supervised process.
    # Interactive-only in v1; imported lazily like /capitol.
    from .compiler.commands import run_compile_command

    run_compile_command(arg, config, origin="local")
    return None


# ---------------------------------------------------------------------------
# Component: /install works (component seam).
# ---------------------------------------------------------------------------

def _component_status(config: dict) -> str:
    if not all(
        str(config.get(key) or "").strip()
        for key in ("capitol_base_url", "capitol_org", "capitol_agent")
    ):
        return (
            "installed-unconfigured — "
            "/install works to connect a Capitol org"
        )
    return (f"healthy — {config.get('capitol_org') or '?'} at"
            f" {config.get('capitol_base_url')}")


def _component_setup(config: dict) -> None:
    from ..config import set_config_values

    print(
        "\n  \033[1mWorks\033[0m — governed business workflows over the"
        " Capitol A2A\n  gateway: /capitol drives runs, /compile turns"
        " goals into reviewed\n  processes, and missions supervise runs"
        " from the edge daemon."
    )
    current = str(config.get("capitol_base_url") or "").strip()
    current_platform = str(
        config.get("capitol_platform_url") or ""
    ).strip()
    current_org = str(config.get("capitol_org") or "").strip()
    current_agent = str(config.get("capitol_agent") or "").strip()
    current_env = str(
        config.get("capitol_bearer_env") or "CAPITOL_A2A_BEARER"
    ).strip()
    prompt = ("Capitol gateway base URL"
              + (f" [{current}]" if current else "") + ": ")
    try:
        base_url = input(f"  {prompt}").strip() or current
        if not base_url:
            print("  \033[2mNo gateway URL — leaving works unconfigured."
                  "\033[0m\n")
            return
        platform_url = input(
            "  Platform API URL"
            + (f" [{current_platform}]" if current_platform else "")
            + ": "
        ).strip() or current_platform
        org = input(
            "  Organization id"
            + (f" [{current_org}]" if current_org else "")
            + ": "
        ).strip() or current_org
        agent = input(
            "  Agent id"
            + (f" [{current_agent}]" if current_agent else "")
            + ": "
        ).strip() or current_agent
        bearer_env = input(
            f"  Bearer environment variable [{current_env}]: "
        ).strip() or current_env
    except (EOFError, KeyboardInterrupt):
        print("\n  \033[2mWorks setup cancelled.\033[0m\n")
        return
    updates = {
        "capitol_base_url": base_url,
        "capitol_bearer_env": bearer_env,
    }
    if platform_url:
        updates["capitol_platform_url"] = platform_url
    if org:
        updates["capitol_org"] = org
    if agent:
        updates["capitol_agent"] = agent
    path = set_config_values(updates)
    config.update(updates)
    print(f"\n  \033[1;32m✓ Works configured.\033[0m \033[2m({path})"
          "\033[0m \033[2mTry /capitol card, /capitol workflows, or"
          " /compile <goal>. Export the named bearer variable or use the"
          " existing A2Actrl registry; bearer bytes were not stored in"
          " config.\033[0m\n")


register_component(Component(
    "works", "Works",
    "governed Capitol workflows: /capitol control, /compile, run"
    " supervision",
    _component_status, _component_setup,
))


register_session_tool_provider(
    "capitol_control", CapitolSessionToolProvider()
)
register_mission_tool_provider(
    "capitol_control", CapitolMissionToolProvider()
)
register_daemon_service(CapitolDaemonService)


# ---------------------------------------------------------------------------
# Credentials (``conch keys``): the Capitol bearers — the configured
# runtime agent, agents added by plugins, and the admin token — resolved
# exactly the way the adapter resolves them (env var first, then the
# A2Actrl registry), verified with the cheapest authenticated call (the
# agent card). Values never leave this module; the inventory gets names,
# sources, and fingerprints.
# ---------------------------------------------------------------------------

class CapitolCredentialProvider:
    def credentials(self, config: dict):
        config = config or {}
        if not _configured(config):
            return []
        entries = []
        org = str(config.get("capitol_org") or "").strip()
        base_url = str(config.get("capitol_base_url") or "").strip()
        agents = []
        runtime_agent = str(config.get("capitol_agent") or "").strip()
        if runtime_agent:
            agents.append(("capitol runtime", runtime_agent))
        for label, key in extensions("works_agent"):
            agent = str(config.get(key) or "").strip()
            if agent and agent != runtime_agent:
                agents.append((label, agent))
        for label, agent in agents:
            entries.append(self._bearer_entry(config, label, org, agent, base_url))
        from ..config import get_bool

        if get_bool(config, "capitol_admin"):
            entries.append(self._admin_entry(config, org, base_url))
        return [entry for entry in entries if entry]

    @staticmethod
    def _short(value: str) -> str:
        value = str(value or "")
        return value[:8] + "…" if len(value) > 9 else value

    def _bearer_entry(self, config: dict, label: str, org: str, agent: str,
                      base_url: str) -> Optional[dict]:
        from .credentials import (
            DEFAULT_BEARER_ENV,
            bearer_fingerprint,
            resolve_bearer,
        )
        from .errors import CapitolAuthError, CapitolError

        env_name = str(config.get("capitol_bearer_env") or DEFAULT_BEARER_ENV).strip()
        consumer = f"{label} org {self._short(org)} / agent {self._short(agent)} ({base_url})"
        try:
            bearer, source = resolve_bearer(config, org, agent, base_url)
        except CapitolAuthError as exc:
            return {
                "name": env_name, "env_name": env_name, "service": "capitol",
                "consumers": [consumer], "required": True, "source": "",
                "fingerprint": "", "notes": [str(exc)],
                "verify": lambda timeout, _m=str(exc): ("missing", _m),
            }
        except CapitolError as exc:
            return {
                "name": env_name, "env_name": env_name, "service": "capitol",
                "consumers": [consumer], "required": True, "source": "",
                "fingerprint": "", "notes": [str(exc)],
                "verify": lambda timeout, _m=str(exc): ("skipped", _m),
            }
        from_env = source.startswith("env:")
        display = env_name if from_env else f"capitol registry ({source[len('registry:'):]})"
        fingerprint = "sha256:" + bearer_fingerprint(bearer)[len("sha256:"):][:8]

        def verify(timeout: float, _config=dict(config), _agent=agent,
                   _source=source) -> Tuple[str, str]:
            from .client import CapitolRuntime

            merged = dict(_config)
            merged["capitol_agent"] = _agent
            try:
                runtime = CapitolRuntime.from_config(merged, timeout=float(timeout))
                card = runtime.discover(refresh=True)
            except CapitolAuthError as exc:
                return "rejected", str(exc)
            except CapitolError as exc:
                text = str(exc)
                if "unreachable" in text or "timed out" in text:
                    return "unreachable", text
                return "error", text
            except Exception as exc:  # never take the check down
                return "error", f"{type(exc).__name__}: {exc}"
            name = str((card or {}).get("name") or "agent card")
            return "ok", f"agent card answered ({name}) with bearer from {_source}"

        return {
            "name": display, "env_name": env_name if from_env else "",
            "service": "capitol", "consumers": [consumer], "required": True,
            "source": source if from_env else display, "fingerprint": fingerprint,
            "setup_hint": "" if from_env else "re-bootstrap (Capitol registry)",
            "notes": [] if from_env else [
                "registry bearer: rotated by re-bootstrapping/re-minting the agent"
                " (A2Actrl or `/capitol bootstrap`), not by conch keys set"
            ],
            "verify": verify,
        }

    def _admin_entry(self, config: dict, org: str, base_url: str) -> Optional[dict]:
        from .credentials import (
            DEFAULT_ADMIN_TOKEN_ENV,
            bearer_fingerprint,
            resolve_admin_token,
        )
        from .errors import CapitolAuthError

        env_name = str(
            config.get("capitol_admin_token_env") or DEFAULT_ADMIN_TOKEN_ENV
        ).strip()
        platform = str(config.get("capitol_platform_url") or base_url).strip()
        consumer = f"capitol admin (builder) org {self._short(org)} ({platform})"
        try:
            token, source = resolve_admin_token(config, org, platform)
        except CapitolAuthError as exc:
            return {
                "name": env_name, "env_name": env_name, "service": "capitol-admin",
                "consumers": [consumer], "required": True, "source": "",
                "fingerprint": "", "notes": [str(exc)],
                "verify": lambda timeout, _m=str(exc): ("missing", _m),
            }
        from_env = source.startswith("env:")
        display = env_name if from_env else f"capitol admin token ({source[len('registry:'):]})"
        return {
            "name": display, "env_name": env_name if from_env else "",
            "service": "capitol-admin", "consumers": [consumer],
            "required": True, "source": source if from_env else display,
            "setup_hint": "" if from_env else "re-bootstrap (Capitol registry)",
            "fingerprint": "sha256:" + bearer_fingerprint(token)[len("sha256:"):][:8],
            "notes": [],
            "verify": lambda timeout: (
                "skipped", "no read-only admin probe; verified on first admin call"
            ),
        }


register_credential_provider(CapitolCredentialProvider())
register_slash_command(SlashCommand(
    "/capitol",
    "/capitol <subcommand> [...]",
    "Control Capitol workflows, runs, artifacts, and flow packs (A2Actrl parity; /capitol help)",
    _run_capitol,
    help_lines=(
        "  \033[1m/capitol <subcommand>\033[0m  Control Capitol workflows/runs/artifacts/packs (/capitol help)\n",
    ),
))
register_slash_command(SlashCommand(
    "/compile",
    "/compile <goal|subcommand> [...]",
    "ProcessCompiler: compile a goal into a reviewed Architecture Card, then materialize it (/compile help)",
    _run_compile,
    help_lines=(
        "  \033[1m/compile <goal>\033[0m      Compile a goal into a reviewed, materialized process (/compile help)\n",
    ),
))
