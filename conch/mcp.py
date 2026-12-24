"""Minimal MCP transport with safer error handling."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import warnings
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple


CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "conch" / "mcp.json"

# Tool-schema cache (``tool_cache.json`` in the state dir): one entry per
# server, keyed on a fingerprint of that server's configuration, so a
# session can offer a server's tools before the server has answered. A
# changed entry in mcp.json invalidates only that server's tools; the
# background connection refreshes every entry on each interactive launch.
TOOL_CACHE_VERSION = 2
TOOL_CACHE_MAX_AGE = 7 * 86400.0
# How long a call to a tool whose server is still connecting waits for it.
PENDING_SERVER_WAIT = 30.0

# Discovery bounds. ``initialize`` is the first packet a server ever sees,
# so it is where an unreachable host shows up: a LAN address that is not on
# the current network drops the SYN and costs the whole connect timeout.
# Before these bounds the handshake and tools/list each waited the full
# request timeout (30s + 30s) and a hung stdio server blocked forever.
DEFAULT_CONNECT_TIMEOUT = 5.0  # HTTP initialize: the reachability probe
DEFAULT_REQUEST_TIMEOUT = 30.0  # HTTP tools/list, tools/call on a live server
DEFAULT_STDIO_READ_TIMEOUT = 60.0  # one reply from a stdio server


@dataclass
class ToolExecutionResult:
    ok: bool
    content: str
    raw: Any = None
    error: str = ""


@dataclass
class ServerStatus:
    """Discovery outcome for one MCP server (``/tools``, startup notices).

    ``state`` is ``loading`` until the server's ``tools/list`` finished,
    then ``ready``, ``unreachable`` (it never answered: connect refused or
    timed out, process gone, no reply in time) or ``error`` (it answered
    with a failure; ``detail`` carries the reason). A headless session
    that took a server's tools from the cache reports ``cached``: the
    server is started only when one of its tools is called.
    """

    name: str
    state: str = "loading"
    detail: str = ""
    tool_count: int = 0
    elapsed: float = 0.0

    def describe(self) -> str:
        if self.state == "ready":
            plural = "" if self.tool_count == 1 else "s"
            return f"ready ({self.tool_count} tool{plural}, {self.elapsed:.1f}s)"
        if self.state == "loading":
            return "loading"
        if self.state == "cached":
            plural = "" if self.tool_count == 1 else "s"
            return f"cached ({self.tool_count} tool{plural}; connects on first use)"
        return f"{self.state}: {self.detail}" if self.detail else self.state


def _transport_error(message: str) -> dict:
    """JSON-RPC-shaped error for "the server did not answer at all" —
    connect refused or timed out, pipe closed, no reply within the bound.
    Distinct from a server that answered with an error: a transport
    failure on the handshake means the real request must not be sent."""
    return {"error": {"message": message, "transport": True}}


def is_transport_error(message: Any) -> bool:
    error = message.get("error") if isinstance(message, dict) else None
    return isinstance(error, dict) and bool(error.get("transport"))


def _describe_network_error(exc: BaseException, timeout: float) -> str:
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (socket.timeout, TimeoutError)) or "timed out" in str(reason).lower():
        return f"timed out after {timeout:g}s"
    return str(reason) or exc.__class__.__name__


MCP_PROTOCOL_VERSION = "2025-06-18"
_SESSION_HEADER = "mcp-session-id"


def _parse_sse(body: str, request_id: Any = None) -> Optional[dict]:
    """The JSON-RPC message for *request_id* from an SSE body.

    A Streamable HTTP response may carry several events (progress or log
    notifications before the actual response); prefer the one whose ``id``
    matches, else the last parseable message.
    """
    last: Optional[dict] = None
    for line in body.split("\n"):
        if not line.startswith("data:"):
            continue
        try:
            message = json.loads(line[5:].strip())
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        if request_id is not None and message.get("id") == request_id:
            return message
        last = message
    return last


def _looks_like_session_error(response: dict) -> bool:
    error = response.get("error")
    if not isinstance(error, dict):
        return False
    message = str(error.get("message", "")).lower()
    return "session" in message and (
        "missing" in message or "invalid" in message or "not found" in message
        or "expired" in message or "terminated" in message
    )


class HttpMcpClient:
    """MCP client that communicates over HTTP using JSON-RPC.

    Speaks the Streamable HTTP transport: the first call performs the
    ``initialize`` handshake, keeps the ``mcp-session-id`` the server
    issues and sends it on every later request. Servers that answer
    plain JSON-RPC without sessions keep working — a server that
    *rejects* ``initialize`` is used as-is. A server that never answers
    it (``connect_timeout``, default 5s) is marked unreachable and gets
    no further request: the old fall-through to ``tools/list`` doubled
    the wait for every dead host.
    """

    name = "http"
    _plugin: Optional[Tuple[str, str]] = None

    def __init__(self, client_name: str, url: str,
                 headers: Optional[dict] = None,
                 connect_timeout: Optional[float] = None,
                 timeout: Optional[float] = None):
        self.name = client_name
        self.url = url.rstrip("/")
        # Extra request headers (e.g. an Authorization bearer for hosted
        # MCP servers); values are used by reference and never logged.
        self.headers = dict(headers or {})
        # The ``${VAR}`` names the mcp.json entry referenced (set by
        # create_clients) so a 401 can say which key to rotate.
        self.credential_names: List[str] = []
        self.connect_timeout = float(
            DEFAULT_CONNECT_TIMEOUT if connect_timeout is None else connect_timeout
        )
        self.timeout = float(DEFAULT_REQUEST_TIMEOUT if timeout is None else timeout)
        self._next_request_id = 1
        self._session_id: Optional[str] = None
        self._handshake_done = False
        self.server_info: Dict[str, Any] = {}
        # Discovery status (read by ToolDiscovery / ``/tools``): the last
        # failure message ("" after a success) and whether the server
        # never answered the handshake at all.
        self.last_error = ""
        self.unreachable = False

    def _post(self, payload: dict,
              timeout: Optional[float] = None) -> Tuple[dict, Dict[str, str]]:
        """POST one JSON-RPC message; return (message, response headers).

        Supports both plain JSON and SSE (Streamable HTTP) responses, as
        required by the MCP HTTP transport spec. Transport failures come
        back as a JSON-RPC-shaped ``{"error": {...}}`` so callers have one
        code path; the ones where the server never answered are flagged
        (see :func:`is_transport_error`).
        """
        # Previously issued clients (including lazy cache hits) may outlive
        # their registration. Do not send credentials or calls after revoke.
        if self._plugin:
            from .plugins import active_plugin

            owner, digest = self._plugin
            record = active_plugin(owner)
            if not record or record["digest"] != digest:
                return _transport_error(f"Plugin {owner} is disabled or changed"), {}
        timeout = self.timeout if timeout is None else timeout
        request_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "conch/1.0",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self._session_id:
            request_headers[_SESSION_HEADER] = self._session_id
        request_headers.update(self.headers)
        req = urllib.request.Request(
            self.url,
            data=json.dumps(payload).encode(),
            headers=request_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                response_headers = {
                    str(k).lower(): str(v) for k, v in response.headers.items()
                }
                ct = response_headers.get("content-type", "")
                body = response.read().decode("utf-8", errors="replace")
                if not body.strip():
                    # 202 Accepted: the server took a notification.
                    return {}, response_headers
                if "event-stream" in ct:
                    message = _parse_sse(body, payload.get("id"))
                    if message is None:
                        return {"error": {"message": "No valid SSE data received"}}, response_headers
                    return message, response_headers
                return json.loads(body), response_headers
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                exc.close()
            except Exception:
                pass
            try:
                parsed = json.loads(detail) if detail else {}
            except json.JSONDecodeError:
                parsed = {}
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                return parsed, {}
            return {"error": {"message": f"HTTP {exc.code}: {detail or exc.reason}"}}, {}
        except OSError as exc:
            # URLError (refused, unreachable, DNS), socket timeouts, resets:
            # the server never answered.
            return _transport_error(_describe_network_error(exc, timeout)), {}
        except Exception as exc:
            return {"error": {"message": str(exc)}}, {}

    def _handshake(self) -> bool:
        """Streamable HTTP session setup: initialize → session id →
        initialized notification. Never raises.

        Returns False only when the server never answered (transport
        failure within ``connect_timeout``); the caller must then not send
        its real request. A server that answers ``initialize`` with an
        error is a plain JSON-RPC server and is used as-is (True).
        """
        self._handshake_done = True
        self._session_id = None
        self.unreachable = False
        request_id = self._next_request_id
        self._next_request_id += 1
        message, response_headers = self._post({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "conch", "version": "1.0"},
            },
        }, timeout=self.connect_timeout)
        if is_transport_error(message):
            self.unreachable = True
            self.last_error = str(message["error"].get("message", "no answer"))
            return False
        if "error" in message:
            self.last_error = name_rejected_credential(
                self.name, str(message["error"].get("message", "")),
                self.credential_names,
            )
            return True
        result = message.get("result") or {}
        if isinstance(result, dict):
            info = result.get("serverInfo")
            if isinstance(info, dict):
                self.server_info = dict(info)
        session_id = response_headers.get(_SESSION_HEADER, "").strip()
        if session_id:
            self._session_id = session_id
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return True

    def _rpc(self, method: str, params: Optional[dict] = None) -> dict:
        """Send a JSON-RPC request to the MCP HTTP server.

        Performs the session handshake on first use (and again on every
        call while the server stays unreachable, so it can come back),
        and once more when the server reports the session gone (restart,
        expiry), replaying the request a single time. A handshake the
        server never answered ends the call right there.
        """
        if not self._handshake_done or self.unreachable:
            if not self._handshake():
                return _transport_error(self.last_error)
        request_id = self._next_request_id
        self._next_request_id += 1
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        message, _ = self._post(payload)
        if _looks_like_session_error(message):
            if not self._handshake():
                return _transport_error(self.last_error)
            message, _ = self._post(payload)
        return message

    def list_tools(self) -> List[dict]:
        """Query the server for available tools via JSON-RPC.

        Returns [] on failure and records why in ``last_error``."""
        response = self._rpc("tools/list")
        if "error" in response:
            self.last_error = name_rejected_credential(
                self.name,
                str(response["error"].get("message", "unknown error")),
                self.credential_names,
            )
            return []
        self.last_error = ""
        raw_tools = response.get("result", {}).get("tools", [])
        tools = []
        for tool in raw_tools:
            name = tool.get("name", "")
            if not name:
                continue
            tools.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.get("description", ""),
                    "parameters": tool.get("inputSchema", {"type": "object", "properties": {}}),
                },
            })
        return tools

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        response = self._rpc("tools/call", {"name": tool_name, "arguments": arguments})
        if "error" in response:
            msg = name_rejected_credential(
                self.name, response["error"].get("message", "unknown"),
                self.credential_names,
            )
            return {"content": [{"type": "text", "text": "MCP HTTP error: " + msg}]}
        return response.get("result", {"content": [{"type": "text", "text": "(no result)"}]})

    def close(self):
        return None


class StdioMcpClient:
    """MCP client over a child process's stdin/stdout.

    Every reply is waited for with a deadline (``read_timeout``, default
    60s): a server that never answers surfaces as a transport error
    instead of blocking the caller forever. A process that cannot be
    started is recorded as unreachable rather than raised, so one broken
    entry in mcp.json cannot take the other servers down with it.
    """

    def __init__(self, client_name: str, command: str,
                 args: Optional[List[str]] = None,
                 env: Optional[dict] = None,
                 read_timeout: Optional[float] = None):
        self.name = client_name
        self.read_timeout = float(
            DEFAULT_STDIO_READ_TIMEOUT if read_timeout is None else read_timeout
        )
        self._next_request_id = 1
        self._ready = False
        self.last_error = ""
        self.unreachable = False
        self._proc: Optional[subprocess.Popen] = None
        # Replies arrive through a reader thread that owns stdout: _send
        # waits on this queue with its deadline, and lines the child
        # wrote together (a banner plus the reply) are never stranded in
        # a buffer the way a select() on the raw pipe would leave them.
        self._lines: "queue.Queue[Optional[str]]" = queue.Queue()
        self.credential_names: List[str] = referenced_env_names(
            {"env": env or {}, "args": args or []}
        )
        # Inherit the parent environment so PATH/HOME still resolve, then
        # layer the server's own env (credentials) on top. Without this,
        # stdio servers configured purely via env (Jira, GitHub, ...) start
        # unauthenticated and advertise zero tools. A ${VAR} that is unset
        # is a configuration error naming the variable, never a blank.
        proc_env = dict(os.environ)
        try:
            proc_env.update(_expand_env(env, server=client_name))
            args = _expand_args(args, server=client_name)
        except McpConfigError as exc:
            self.unreachable = False
            self.last_error = str(exc)
            return
        # stderr -> DEVNULL: these servers emit banners/warnings, and an
        # undrained PIPE fills its buffer and deadlocks the child.
        try:
            self._proc = subprocess.Popen(
                [command] + (args or []),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env=proc_env,
            )
        except (OSError, ValueError) as exc:
            self.unreachable = True
            self.last_error = f"cannot start {command}: {exc}"
            return
        self._reader = threading.Thread(
            target=self._pump_stdout, daemon=True,
            name=f"mcp-stdio-{client_name}",
        )
        self._reader.start()

    def _pump_stdout(self) -> None:
        stdout = self._proc.stdout if self._proc else None
        if stdout is None:
            self._lines.put(None)
            return
        try:
            for line in iter(stdout.readline, ""):
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        self._lines.put(None)  # EOF sentinel: the server is gone

    def _notify(self, method: str, params: Optional[dict] = None) -> None:
        """Fire-and-forget JSON-RPC notification (no id, no reply)."""
        if self._proc is None or not self._proc.stdin:
            return
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._proc.stdin.write(json.dumps(payload) + "\n")
            self._proc.stdin.flush()
        except Exception:
            pass

    def _handshake(self) -> bool:
        """Perform the MCP initialize exchange once, before any real call.

        Spec-compliant servers (anything on FastMCP) refuse tools/list until
        initialize has completed, which previously surfaced as "0 tools".
        Returns False when the server never answered ``initialize`` (dead
        process, no reply within ``read_timeout``): the server is marked
        unreachable for the life of this client — a fresh client (``/reload``)
        starts a fresh process — and the real request is not sent.
        """
        if self._ready:
            return not self.unreachable
        self._ready = True
        response = self._send("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "conch", "version": "0.6.0"},
        })
        if is_transport_error(response):
            self.unreachable = True
            self.last_error = str(response["error"].get("message", "no answer"))
            return False
        self._notify("notifications/initialized")
        return True

    def _send(self, method: str, params: Optional[dict] = None) -> dict:
        if self._proc is None:
            if self.last_error.startswith("mcp.json:"):
                return {"error": {"message": self.last_error}}
            return _transport_error(self.last_error or "stdio server not started")
        if not self._proc.stdin or not self._proc.stdout:
            return {"error": {"message": "stdio client not initialized"}}
        request_id = self._next_request_id
        self._next_request_id += 1
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._proc.stdin.write(json.dumps(payload) + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            # Broken pipe: the process is gone.
            return _transport_error(f"failed to send MCP request: {exc}")
        except Exception as exc:
            return {"error": {"message": f"failed to send MCP request: {exc}"}}

        deadline = time.monotonic() + self.read_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _transport_error(
                    f"no reply to {method} within {self.read_timeout:g}s"
                )
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                return _transport_error(
                    f"no reply to {method} within {self.read_timeout:g}s"
                )
            if line is None:
                self._lines.put(None)  # keep EOF visible to later callers
                code = self._proc.poll()
                detail = f" (exit code {code})" if code is not None else ""
                return _transport_error(f"MCP server closed connection{detail}")
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("id") == request_id:
                return data

    def list_tools(self) -> List[dict]:
        """Returns [] on failure and records why in ``last_error``."""
        if not self._handshake():
            return []
        response = self._send("tools/list")
        if "error" in response:
            self.last_error = str(response["error"].get("message", "unknown error"))
            return []
        self.last_error = ""
        raw_tools = response.get("result", {}).get("tools", [])
        tools = []
        for tool in raw_tools:
            name = tool.get("name", "")
            if not name:
                continue
            tools.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.get("description", ""),
                    "parameters": tool.get("inputSchema", {"type": "object", "properties": {}}),
                },
            })
        return tools

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        if not self._handshake():
            return {"content": [{"type": "text", "text": (
                f"MCP server {self.name} unreachable: {self.last_error}"
            )}]}
        response = self._send("tools/call", {"name": tool_name, "arguments": arguments})
        return response.get("result", {"content": [{"type": "text", "text": response.get("error", {}).get("message", "Unknown MCP error")}]} )

    def close(self):
        if self._proc is None:
            return
        self._proc.terminate()
        try:
            self._proc.wait(timeout=1)
        finally:
            for stream in (self._proc.stdin, self._proc.stdout):
                try:
                    stream.close()
                except Exception:
                    pass


def _load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"mcpServers": {}}


class McpConfigError(ValueError):
    """An mcp.json entry cannot be used as written (a ``${VAR}`` whose
    variable is unset, a bad timeout). Carries the server name so the
    loader can mark exactly that server as failed and leave the others
    alone."""

    def __init__(self, server: str, message: str):
        super().__init__(message)
        self.server = server


_REFERENCE_RE = re.compile(r"\$\{(\w+)\}|\$(\w+)")
_SECRET_NAME_RE = re.compile(
    r"(TOKEN|KEY|SECRET|PASSWORD|PASSWD|BEARER|CREDENTIAL|AUTH)", re.IGNORECASE
)


def secret_like_name(name: str) -> bool:
    """Whether an env/header/query NAME looks like it holds a secret —
    the heuristic ``conch keys`` uses to flag inline values in
    mcp.json and to pick which referenced variable a 401 names."""
    return bool(_SECRET_NAME_RE.search(str(name or "")))


def referenced_env_names(value) -> List[str]:
    """Every ``${VAR}`` / ``$VAR`` name inside *value* (a string, or a
    dict/list of them), in first-seen order. The names mcp.json
    *references* — what ``conch keys`` lists as that server's
    credentials without ever reading the values here."""
    names: List[str] = []

    def walk(item) -> None:
        if isinstance(item, str):
            for match in _REFERENCE_RE.finditer(item):
                name = match.group(1) or match.group(2)
                if name and name not in names:
                    names.append(name)
        elif isinstance(item, dict):
            for child in item.values():
                walk(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)

    walk(value)
    return names


def expand_references(value: str, *, server: str, field: str) -> str:
    """Expand ``${VAR}`` / ``$VAR`` in one mcp.json string from the
    environment. A referenced variable that is unset or empty raises
    :class:`McpConfigError` naming the server, the field, the variable,
    and the fix — a header or env entry is never silently sent blank or
    with a literal ``${VAR}``."""
    from .providers import key_fix_hint

    def substitute(match: "re.Match[str]") -> str:
        name = match.group(1) or match.group(2)
        current = os.environ.get(name, "")
        if not current.strip():
            raise McpConfigError(
                server,
                f"mcp.json: server {server!r} {field} references ${{{name}}},"
                f" which is not set — {key_fix_hint(name)}",
            )
        return current

    return _REFERENCE_RE.sub(substitute, value)


def _expand_env(values: Optional[dict], *, server: str = "",
                field: str = "env") -> Dict[str, str]:
    """Expand ${VAR} / $VAR in an MCP ``env`` or ``headers`` block from
    the environment, so mcp.json references secrets by name instead of
    storing them in plaintext (``conch keys migrate-mcp`` rewrites inline
    values to this form). Raises :class:`McpConfigError` for a reference
    whose variable is unset: the server is reported as misconfigured,
    naming the variable, instead of starting unauthenticated."""
    out: Dict[str, str] = {}
    for key, value in (values or {}).items():
        if not isinstance(value, str):
            continue
        out[str(key)] = expand_references(
            value, server=server, field=f"{field}.{key}"
        )
    return out


def _expand_args(args, *, server: str) -> List[str]:
    expanded: List[str] = []
    for index, arg in enumerate(args or []):
        if isinstance(arg, str):
            expanded.append(expand_references(
                arg, server=server, field=f"args[{index}]"
            ))
        else:
            expanded.append(str(arg))
    return expanded


class MisconfiguredMcpClient:
    """Stand-in for a server whose mcp.json entry cannot be used
    (:class:`McpConfigError`). It answers with the exact reason — in
    ``/tools``, at startup, and in any tool call — and never spawns or
    connects, so one bad entry costs nothing and hides nothing."""

    def __init__(self, client_name: str, reason: str,
                 credential_names: Optional[List[str]] = None):
        self.name = client_name
        self.last_error = reason
        self.unreachable = False
        self.credential_names = list(credential_names or [])

    def list_tools(self) -> List[dict]:
        return []

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        return {"content": [{"type": "text", "text": self.last_error}]}

    def close(self):
        return None


def name_rejected_credential(server: str, message: str,
                             credential_names: List[str]) -> str:
    """Turn an MCP server's ``HTTP 401/403`` failure into the named form
    (``<NAME> was rejected by mcp/<server> (401) — run: conch keys set
    <NAME>``) when the server's mcp.json entry references credential
    variables; a server with no references keeps its raw message plus
    the generic pointer."""
    from .providers import auth_rejected_message, key_fix_hint

    match = re.search(r"HTTP (401|403)", message or "")
    if not match:
        return message
    status = int(match.group(1))
    detail = (message or "").strip()
    if credential_names:
        ordered = sorted(
            credential_names, key=lambda name: (not secret_like_name(name), name)
        )
        return auth_rejected_message(
            f"mcp/{server}", ordered[0], status, detail
        ) + (
            f" (also referenced: {', '.join(ordered[1:])})"
            if len(ordered) > 1 else ""
        )
    return (
        f"mcp/{server} rejected its credential ({status}: {detail}) — the"
        f" entry in mcp.json holds no ${{VAR}} reference to rotate;"
        f" {key_fix_hint('<NAME>')} after `conch keys migrate-mcp --apply`"
    )


def _timeout_option(name: str, cfg: dict, key: str) -> Optional[float]:
    """A positive number of seconds from a server's mcp.json block, or
    None for the default. A value that is not one is a configuration
    error and says so (fail loud) instead of silently becoming a
    default the user did not ask for."""
    value = cfg.get(key)
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds <= 0:
        raise ValueError(
            f"mcp.json: server {name!r} has {key}={value!r}; "
            "it must be a positive number of seconds"
        )
    return seconds


def _server_entries() -> List[Tuple[str, dict]]:
    """(name, block) for every mcp.json entry that yields a client, in
    config order."""
    entries: List[Tuple[str, dict]] = []
    for name, cfg in _load_config().get("mcpServers", {}).items():
        if not isinstance(cfg, dict):
            continue
        if (cfg.get("type") == "http" and cfg.get("url")) or cfg.get("command"):
            entries.append((str(name), cfg))
    return entries


class _PluginServer(dict):
    """An HTTP block with provenance that can't be set from mcp.json."""

    def __init__(self, block: dict, record: dict):
        super().__init__(block)
        self.plugin = (record["name"], record["digest"])


def _plugin_servers(config: Optional[dict], existing: dict) -> Iterator[Tuple[str, dict]]:
    """Active native plugins supply HTTP blocks, never overriding user entries."""
    from .plugins import active_plugin, extensions, plugin_owner

    for name, factory in extensions("mcp_server"):
        if name in existing:
            continue
        owner = plugin_owner("mcp_server", name)
        record = active_plugin(owner) if owner else None
        if owner and not record:
            continue
        block = factory(config or {})
        if block is None:
            continue
        # A plugin cannot use this path to spawn an unsandboxed child.
        if (not isinstance(block, dict) or block.get("type") != "http"
                or not str(block.get("url")).lower().startswith(("https://", "http://"))):
            warnings.warn(f"Refused plugin MCP server {name!r}: only HTTP endpoints are supported")
            continue
        yield name, _PluginServer(block, record) if record else block


def configured_server_names(config: Optional[dict] = None) -> List[str]:
    """Names of the MCP servers a session will try, in config order,
    without constructing clients (no process is spawned): the startup
    loader reports these as "loading" before discovery has reached them."""
    return list(server_configs(config))


def create_clients() -> Dict[str, Any]:
    """MCP clients from ``mcp.json`` (config-keyed servers are added by
    :func:`mount_config_servers`).

    Optional per-server keys: ``connect_timeout`` (HTTP handshake bound,
    default 5s), ``timeout`` (HTTP request bound, default 30s; for stdio
    servers the per-reply read bound, default 60s).
    """
    return {name: create_client(name, cfg) for name, cfg in _server_entries()}


def mount_config_servers(clients: Dict[str, Any], config: Optional[dict]) -> Dict[str, Any]:
    """Add plugin-configured servers in place. Explicit user clients win."""
    for name, block in _plugin_servers(config, clients):
        clients[name] = create_client(name, block)
    return clients


def _client_status(name: str, client: Any, tools: List[dict],
                   error: str, elapsed: float = 0.0) -> ServerStatus:
    if not error:
        state = "ready"
    elif getattr(client, "unreachable", False):
        state = "unreachable"
    else:
        state = "error"
    return ServerStatus(name, state, error, len(tools), elapsed)


class ToolDiscovery:
    """Parallel ``tools/list`` across MCP clients with per-server status.

    One thread per server, each bounded by its client's own timeouts, so
    one dead server cannot delay the others. :meth:`statuses` is safe to
    read from another thread while :meth:`run` is in progress — the
    startup loader uses it to name the servers still loading when its
    wait expires, and ``/tools`` to show ready / loading / unreachable.
    """

    def __init__(self, clients: Dict[str, Any], on_server_done=None):
        self.clients: Dict[str, Any] = dict(clients)
        # Called as ``on_server_done(name, client, tools, error)`` from the
        # discovery thread as each server finishes (the startup loader
        # releases tool calls waiting on that server).
        self.on_server_done = on_server_done
        self._lock = threading.Lock()
        self._statuses = {name: ServerStatus(name) for name in self.clients}
        self._results: Dict[str, List[dict]] = {}

    def statuses(self) -> Dict[str, ServerStatus]:
        """Snapshot (copies) in config order."""
        with self._lock:
            return {name: replace(status) for name, status in self._statuses.items()}

    def pending(self) -> List[str]:
        with self._lock:
            return [n for n, s in self._statuses.items() if s.state == "loading"]

    def _discover(self, name: str, client: Any) -> None:
        started = time.monotonic()
        try:
            tools = client.list_tools()
            error = str(getattr(client, "last_error", "") or "")
        except Exception as exc:  # a client that raises is an error, not a hang
            tools, error = [], f"{exc.__class__.__name__}: {exc}"
        status = _client_status(name, client, tools, error, time.monotonic() - started)
        with self._lock:
            self._results[name] = list(tools)
            self._statuses[name] = status
        if self.on_server_done is not None:
            try:
                self.on_server_done(name, client, list(tools), error)
            except Exception:
                pass

    def run(self) -> Tuple[List[dict], Dict[str, Any]]:
        """Discover every server (blocking until each has finished or hit
        its bound) and return ``(tools, tool_map)``."""
        if self.clients:
            with ThreadPoolExecutor(
                max_workers=len(self.clients), thread_name_prefix="mcp-discover"
            ) as pool:
                futures = [
                    pool.submit(self._discover, name, client)
                    for name, client in self.clients.items()
                ]
                for future in futures:
                    future.result()
        return self.merged()

    def merged(self) -> Tuple[List[dict], Dict[str, Any]]:
        """Tools found so far, in config order even though discovery is
        parallel. Duplicate names are skipped after the first server so an
        offered schema can never route to a different, nondeterministically
        selected client."""
        with self._lock:
            results = {name: list(found) for name, found in self._results.items()}
        return ordered_tools(list(self.clients), results, self.clients)

    def results(self) -> Dict[str, List[dict]]:
        """``{server: tools}`` for the servers that answered successfully
        (what the tool cache records)."""
        with self._lock:
            return {
                name: list(self._results.get(name, []))
                for name, status in self._statuses.items()
                if status.state == "ready"
            }


def collect_tools(clients: Dict[str, Any]) -> Tuple[List[dict], Dict[str, Any]]:
    """Collect tools from all MCP clients in parallel (see ToolDiscovery)."""
    return ToolDiscovery(clients).run()


def server_statuses(clients: Dict[str, Any],
                    tool_map: Dict[str, Any]) -> Dict[str, ServerStatus]:
    """Final per-server status after a :func:`collect_tools` pass, derived
    from what each client recorded (``last_error`` / ``unreachable``) and
    how many tools routed to it."""
    counts: Dict[str, int] = {}
    for client in tool_map.values():
        for name, candidate in clients.items():
            if candidate is client:
                counts[name] = counts.get(name, 0) + 1
                break
    statuses: Dict[str, ServerStatus] = {}
    for name, client in clients.items():
        error = str(getattr(client, "last_error", "") or "")
        status = _client_status(name, client, [], error)
        status.tool_count = counts.get(name, 0)
        statuses[name] = status
    return statuses


def tool_cache_path() -> Path:
    """``tool_cache.json`` in conch's state dir (resolved per call, so a
    changed ``XDG_STATE_HOME`` is honoured)."""
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return state / "conch" / "tool_cache.json"


def server_fingerprint(cfg: dict) -> str:
    """A short hash of one server's configuration, the tool cache's key.

    ``env`` and ``headers`` contribute their *names* only: their values
    are credentials and never feed the hash. Everything else (command,
    args, url, type, timeouts) is hashed as written in mcp.json, with
    ``${VAR}`` references unexpanded.
    """
    safe: Dict[str, Any] = {}
    for key, value in (cfg or {}).items():
        if key in ("env", "headers") and isinstance(value, dict):
            safe[key] = sorted(str(name) for name in value)
        else:
            safe[key] = value
    identity = [TOOL_CACHE_VERSION, safe]
    if isinstance(cfg, _PluginServer):
        identity.append(cfg.plugin)
    blob = json.dumps(identity, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:24]


def server_configs(config: Optional[dict] = None) -> Dict[str, dict]:
    """``{name: mcp.json block}`` for every server a session would use, in
    config order, including active plugin contributions. No client is
    created and nothing is spawned."""
    configs = dict(_server_entries())
    configs.update(_plugin_servers(config, configs))
    return configs


def server_fingerprints(config: Optional[dict] = None) -> Dict[str, str]:
    """``{server name: fingerprint}`` for every configured server, in
    config order."""
    return {
        name: server_fingerprint(cfg)
        for name, cfg in server_configs(config).items()
    }


def _read_tool_cache() -> Dict[str, Any]:
    try:
        data = json.loads(tool_cache_path().read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != TOOL_CACHE_VERSION:
        return {}
    servers = data.get("servers")
    return servers if isinstance(servers, dict) else {}


def load_server_cache(fingerprints: Dict[str, str],
                      max_age: float = TOOL_CACHE_MAX_AGE) -> Dict[str, List[dict]]:
    """Cached tool schemas for each server in *fingerprints* whose entry
    was saved under the same fingerprint within *max_age* seconds. A
    server missing from the result has no usable cache."""
    entries = _read_tool_cache()
    now = time.time()
    found: Dict[str, List[dict]] = {}
    for name, fingerprint in fingerprints.items():
        entry = entries.get(name)
        if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
            continue
        try:
            age = now - float(entry.get("ts", 0))
        except (TypeError, ValueError):
            continue
        tools = entry.get("tools")
        if not 0 <= age < max_age or not isinstance(tools, list):
            continue
        found[name] = [
            tool for tool in tools
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
            and tool["function"].get("name")
        ]
    return found


def save_server_cache(fingerprints: Dict[str, str],
                      results: Dict[str, List[dict]]) -> None:
    """Record *results* (``{server: tools}``, servers that answered) under
    their current fingerprints. Entries for other configured servers are
    kept; entries for servers no longer configured are dropped. Never
    raises: the cache is an optimisation."""
    try:
        entries = {
            name: entry for name, entry in _read_tool_cache().items()
            if name in fingerprints
        }
        now = time.time()
        for name, tools in results.items():
            if name not in fingerprints:
                continue
            entries[name] = {
                "fingerprint": fingerprints[name],
                "ts": now,
                "tools": [
                    {"type": tool.get("type", "function"), "function": tool["function"]}
                    for tool in tools
                ],
            }
        path = tool_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"version": TOOL_CACHE_VERSION, "servers": entries}))
        os.replace(tmp, path)
    except (OSError, TypeError, KeyError, ValueError):
        pass


def ordered_tools(server_order: List[str], results: Dict[str, List[dict]],
                  clients: Dict[str, Any]) -> Tuple[List[dict], Dict[str, Any]]:
    """``(tools, tool_map)`` from per-server results in *server_order*
    (config order, so the list is identical run to run and prompt caching
    holds). Duplicate names keep the first server's tool, so an offered
    schema never routes to a nondeterministically selected client."""
    tools: List[dict] = []
    tool_map: Dict[str, Any] = {}
    for name in server_order:
        client = clients.get(name)
        if client is None:
            continue
        for tool in results.get(name, []):
            tool_name = tool.get("function", {}).get("name", "")
            if not tool_name or tool_name in tool_map:
                continue
            tools.append(tool)
            tool_map[tool_name] = client
    return tools, tool_map


def _tool_error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


class PendingMcpClient:
    """Routes calls to a server whose tools were offered from the cache
    before the server itself was connected.

    A call waits (bounded by ``wait_timeout``) for the connection, then
    runs on the real client if the server still offers the tool; if the
    server never connected, or no longer offers the tool, the call returns
    a clear tool error instead. Two ways to get connected:

    * :meth:`resolve`, called by background discovery (the interactive
      shell's loader, which owns and closes the real client);
    * a *connect* factory (headless sessions), run on the first call so a
      session that never uses the server never starts it; this client
      then owns the connection and closes it.
    """

    def __init__(self, name: str, connect=None,
                 wait_timeout: float = PENDING_SERVER_WAIT):
        self.name = name
        self.wait_timeout = float(wait_timeout)
        self.credential_names: List[str] = []
        self._connect = connect
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._client: Any = None
        self._offered: set = set()
        self._error = ""
        self._closed = False

    @property
    def last_error(self) -> str:
        return self._error

    @property
    def unreachable(self) -> bool:
        return bool(getattr(self._client, "unreachable", False))

    @property
    def connected(self) -> bool:
        return self._done.is_set()

    def resolve(self, client: Any, tools: List[dict], error: str = "") -> None:
        """The server finished connecting (or failed with *error*)."""
        with self._lock:
            self._client = client
            self._offered = {
                tool.get("function", {}).get("name", "") for tool in tools or []
            }
            self._error = str(error or "")
        self._done.set()

    def _connect_now(self) -> None:
        with self._lock:
            if self._done.is_set() or self._closed:
                return
            client = None
            try:
                client = self._connect()
                tools = client.list_tools()
                error = str(getattr(client, "last_error", "") or "")
            except Exception as exc:  # a failed connect is a tool error, not a crash
                tools, error = [], f"{exc.__class__.__name__}: {exc}"
            self._client = client
            self._offered = {
                tool.get("function", {}).get("name", "") for tool in tools or []
            }
            self._error = error
            self._done.set()

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        if self._connect is not None and not self._done.is_set():
            self._connect_now()
        if not self._done.wait(self.wait_timeout):
            return _tool_error(
                f"Error: MCP server {self.name} is still connecting (waited "
                f"{self.wait_timeout:.0f}s); {tool_name} was not run. Try again "
                "shortly (/tools shows its status)."
            )
        with self._lock:
            client, offered, error = self._client, set(self._offered), self._error
        if client is None or (error and tool_name not in offered):
            reason = f": {error}" if error else ""
            return _tool_error(
                f"Error: MCP server {self.name} is unavailable{reason}; "
                f"{tool_name} was not run (/tools for status, /reload to retry)."
            )
        if tool_name not in offered:
            return _tool_error(
                f"Error: MCP server {self.name} no longer offers {tool_name} "
                "(the cached tool list was out of date); it was not run."
            )
        return client.call_tool(tool_name, arguments)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            client = self._client if self._connect is not None else None
        if client is not None:
            client.close()


def create_client(name: str, cfg: dict) -> Any:
    """One MCP client for the mcp.json block *cfg* (see :func:`create_clients`)."""
    credential_names = referenced_env_names({
        key: cfg.get(key) for key in ("headers", "env", "url", "args")
    })
    if isinstance(cfg, _PluginServer) and credential_names:
        return MisconfiguredMcpClient(
            name, f"Plugin MCP server {name!r} cannot expand environment variables; "
                  "configure an explicit mcp.json entry to authorize credential references."
        )
    try:
        if cfg.get("type") == "http" and cfg.get("url"):
            client = HttpMcpClient(
                name,
                expand_references(str(cfg["url"]), server=name, field="url"),
                _expand_env(cfg.get("headers"), server=name, field="headers"),
                connect_timeout=_timeout_option(name, cfg, "connect_timeout"),
                timeout=_timeout_option(name, cfg, "timeout"),
            )
            if isinstance(cfg, _PluginServer):
                client._plugin = cfg.plugin
        else:
            client = StdioMcpClient(
                name, cfg["command"], cfg.get("args", []), cfg.get("env"),
                read_timeout=_timeout_option(name, cfg, "timeout"),
            )
    except McpConfigError as exc:
        client = MisconfiguredMcpClient(name, str(exc), credential_names)
    client.credential_names = credential_names
    return client


def execute_tool_result(tool_map: Dict[str, Any], name: str, arguments: dict) -> ToolExecutionResult:
    client = tool_map.get(name)
    if not client:
        return ToolExecutionResult(ok=False, content=f"Unknown tool: {name}", error="tool_not_found")
    raw = client.call_tool(name, arguments)
    content = raw.get("content", [])
    if isinstance(content, list):
        text_parts = []
        for block in content:
            if isinstance(block, dict):
                text_parts.append(str(block.get("text", block.get("content", ""))))
            else:
                text_parts.append(str(block))
        text = "\n".join(part for part in text_parts if part).strip()
    else:
        text = str(content)
    return ToolExecutionResult(ok=True, content=text or "(no output)", raw=raw)


def execute_tool(tool_map: Dict[str, Any], name: str, arguments: dict) -> str:
    return execute_tool_result(tool_map, name, arguments).content


def close_all(clients: Dict[str, Any]):
    for client in clients.values():
        try:
            client.close()
        except Exception:
            pass

