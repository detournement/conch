"""Native plugin API v1 and the local, user-authorized plan runner.

Trusted Python is not a sandbox. Plugins supply handlers and propose data;
only the shell accepts approvals, edits the conversation plan and advances
its durable cursor. Each invocation executes exactly one approved step.
"""
from __future__ import annotations

import fcntl
import hashlib
import inspect
import json
import re
import secrets
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, fields
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping, Optional, TypedDict

from . import plugins
from .conversations import _atomic_write_text, _state_dir
from .secretguard import CredentialRejected, credential_findings


__all__ = (
    "API_VERSION", "PluginAPI", "Step", "ProviderRequest", "ProviderReply",
    "ChatMessage", "FunctionTool", "ToolCall", "Theme", "ContextSource",
)
API_VERSION = plugins.API_VERSION


class _HistoryCall(TypedDict):
    id: str
    type: Literal["function"]
    function: dict[str, str]  # name and JSON-encoded arguments


class _MessageFields(TypedDict, total=False):
    name: str
    tool_calls: list[_HistoryCall]
    tool_call_id: str


class ChatMessage(_MessageFields):
    role: Literal["system", "user", "assistant", "tool"]
    content: str


class _Function(TypedDict):
    name: str
    description: str
    parameters: dict[str, Any]


class FunctionTool(TypedDict):
    type: Literal["function"]
    function: _Function


@dataclass(frozen=True)
class ProviderRequest:
    """One non-streaming text request. Nested chat messages and function
    schemas use the OpenAI chat format and are private copies for this call.
    No host config, credentials, clients or permission objects are supplied.
    """

    model: str
    messages: tuple[ChatMessage, ...]
    tools: tuple[FunctionTool, ...]
    max_output_tokens: Optional[int]


@dataclass(frozen=True)
class ToolCall:
    """Request an offered function. Only Conch validates and executes it."""

    name: str
    arguments: dict


@dataclass(frozen=True)
class ProviderReply:
    """Return text and/or native calls. Report actual token counts for budgets."""

    input_tokens: int
    output_tokens: int
    text: str = ""
    calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class Theme:
    """Semantic terminal colors, each a six-digit #RRGGBB value."""

    foreground: str
    background: str
    muted: str
    rule: str
    accent: str
    highlight: str
    success: str
    error: str
    warning: str
    status: str


@dataclass(frozen=True)
class ContextSource:
    """An authorized, cleaned explicit @ mention, before shared budget clipping."""

    key: str
    text: str


@dataclass(frozen=True)
class _Provider:
    name: str
    models: Mapping[str, int]
    complete: Callable[[ProviderRequest], ProviderReply]

    def __call__(self, config: dict, messages: list, tools=None) -> dict:
        from .providers import _plugin_request
        return _plugin_request(self, config, messages, tools)


def _callback(fn: Callable) -> None:
    if not callable(fn) or any(
        inspect.iscoroutinefunction(target) or inspect.isgeneratorfunction(target)
        or inspect.isasyncgenfunction(target) for target in (fn, fn.__call__)
    ):
        raise ValueError("Expected a synchronous single-request callback.")
    try:
        inspect.signature(fn).bind(object())
    except (ValueError, TypeError):
        raise ValueError("Expected a single-request callback.") from None


def _extension_id(owner: str, name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", name):
        raise ValueError("Expected a lowercase extension name.")
    # Provider and scheme selectors are case-insensitive, store identities are
    # not. Different installations must never inherit one another's selections.
    if owner.lower() != owner:
        raise ValueError("These extensions require a lowercase plugin name.")
    return f"plugin:{owner}:{name}"


class PluginAPI:
    """Passed to a native plugin's register(api) entry point."""

    version = API_VERSION

    def __init__(self, record: dict):
        self.name = record["name"]
        self.root = Path(record["root"])
        self._identity = _identity(record)

    def provider(self, name: str, complete: Callable[[ProviderRequest], ProviderReply], *,
                 models: Mapping[str, int]) -> str:
        """Register text chat with native calls. First model is /provider's default.
        Model IDs and token windows are declarations, never live verification.
        """
        key = _extension_id(self.name, name)
        _callback(complete)
        if not isinstance(models, Mapping) or not models:
            raise ValueError("Declare at least one model and its context window.")
        catalog = dict(models)
        for model, window in catalog.items():
            if (not isinstance(model, str) or model.startswith("llamaidx/")
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,255}", model)
                    or type(window) is not int or not 1024 <= window <= 100_000_000):
                raise ValueError("Expected a model ID and a positive context window (1024–100000000).")
        plugins.register_native(self.name, "provider", key,
                                _Provider(key, MappingProxyType(catalog), complete))
        return key

    def theme(self, name: str, palette: Theme, *, description: str) -> str:
        """Register semantic colors. NO_COLOR and TERM=dumb always win."""
        key = _extension_id(self.name, name)
        if (not isinstance(description, str) or not description.strip()
                or not description.isprintable() or len(description) > 160):
            raise ValueError("Expected a short, printable theme description.")
        if type(palette) is not Theme:
            raise ValueError("Expected a Theme.")
        for field in fields(Theme):
            color = getattr(palette, field.name)
            if not isinstance(color, str) or not re.fullmatch(r"#[a-fA-F0-9]{6}", color):
                raise ValueError(f"Expected #RRGGBB for {field.name}.")
        plugins.register_native(self.name, "theme", key, (description, palette))
        return key

    def context_strategy(self, name: str,
                         rank: Callable[[tuple[ContextSource, ...]], tuple[int, ...]]) -> str:
        """Return all zero-based indices once, in preferred attachment order.
        Called for previews as well as sends; keep ranking pure and cheap.
        """
        key = _extension_id(self.name, name)
        _callback(rank)
        plugins.register_native(self.name, "context_strategy", key, rank)
        return key

    def command(self, name, handler, *, description, spec="", help_lines=()):
        """Register /name; handler(argument, config) follows slash dispatch."""
        plugins.register_slash_command(plugins.SlashCommand(
            name, spec or name, description, handler, tuple(help_lines),
        ))

    def session_tool(self, name, provider):
        plugins.register_session_tool_provider(name, provider)

    def mission_tool(self, name, provider):
        plugins.register_mission_tool_provider(name, provider)

    def mission_spec(self, name, validator):
        plugins.register_extension("mission_spec", name, validator)

    def component(self, name, title, summary, status, setup):
        plugins.register_component(plugins.Component(name, title, summary, status, setup))

    def skill_directory(self, name, provider):
        plugins.register_skill_directory(name, provider)

    def folder(self, kind, factory):
        plugins.register_folder_handler(kind, factory)

    def daemon(self, factory):
        plugins.register_daemon_service(factory)

    def credentials(self, provider):
        plugins.register_credential_provider(provider)

    def capture(self, name, handler):
        plugins.register_extension("capture", name, handler)

    def channel(self, name, handler):
        from .remote import ChannelIntake
        plugins.register_extension("channel", name, ChannelIntake(self.name, handler))

    def approval(self, name, handler, *, reissue=None, revision="", dependencies=()):
        from .remote import ApprovalAction
        plugins.register_extension("approval", name, ApprovalAction(
            self.name, handler, reissue=reissue, revision=revision,
            dependencies=tuple(dependencies),
        ))

    def remote_tool(self, name, factory):
        from .remote import RemoteTool
        plugins.register_extension("remote_tool", name, RemoteTool(self.name, factory))

    def job(self, name: str, handler: Callable[[Step], Any]):
        """Register a step handler. Return JSON to checkpoint or finish."""
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or not callable(handler):
            raise ValueError("Expected a job name and callable step handler.")
        plugins.register_extension("job", f"{self.name}:{name}", handler)

    def propose(self, job: str, steps: list[str], payload: dict) -> str:
        """Queue an immutable request for local review. Never starts work."""
        from .tooling import TodoListClient

        _handler(self._identity, job)
        if not isinstance(payload, dict) or not isinstance(steps, list):
            raise ValueError("Provide a list of steps and a JSON object payload.")
        _check_data(payload)
        # Use /plan's validation and normalization, on an unbound scratch plan.
        draft = TodoListClient()
        draft.user_change(draft.view()[0], None, "add", items=steps)
        proposal = dict(plugin=self._identity, job=job, payload=payload,
                        steps=[row["text"] for row in draft.snapshot()],
                        nonce=secrets.token_hex(16))
        key = _proposal_id(proposal)
        _save(_path(key), dict(proposal=proposal, status="pending", completed=0,
                               previous=None, progress=""))
        return key


@dataclass(frozen=True)
class Step:
    """A single authorized invocation. index is zero-based; id is stable."""

    id: str
    index: int
    text: str
    payload: dict
    previous: Any
    config: dict
    progress: Callable[[str], None]


def _identity(record):
    return {key: record[key] for key in ("name", "version", "digest", "dependency_digests")
            if key in record}


def _handler(identity, job):
    name = identity["name"]
    record = plugins.active_plugin(name)
    if not record or _identity(record) != identity:
        raise ValueError(f"Plugin {name} is disabled or this proposal is stale.")
    key = f"{name}:{job}"
    for registered, handler in plugins.extensions("job"):
        if registered == key and plugins.plugin_owner("job", key) == name:
            return handler
    raise ValueError(f"No registered plugin job {key}.")


def _json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _check_data(value):
    # Reject lossy coercion (e.g. numeric object keys) and credential-shaped
    # values before anything leaves live memory.
    try:
        text = _json(value)
    except TypeError as exc:
        raise ValueError("Expected JSON data.") from exc
    if json.loads(text) != value:
        raise ValueError("Plugin data must round-trip as JSON.")
    findings = credential_findings(text)
    if findings:
        raise CredentialRejected(findings)


def _proposal_id(proposal):
    return hashlib.sha256(_json(proposal).encode()).hexdigest()[:24]


def _directory():
    return _state_dir().parent / "plugin-jobs"


def _path(key):
    if not re.fullmatch(r"[0-9a-f]{24}", key):
        raise ValueError("Use the full ID from plugin pending or plugin jobs.")
    return _directory() / f"{key}.json"


def _save(path, job):
    job["updated_at"] = datetime.now().isoformat(" ", timespec="seconds")
    _atomic_write_text(path, _json(job))


def _checkpoint(key, job):
    # The proposal ID binds immutable inputs. Also detect accidental edits to
    # the authorization and the saved output that feeds the next callback.
    data = (key, job["conversation"], job["first"], job["completed"], job["previous"])
    return hashlib.sha256(_json(data).encode()).hexdigest()


def _load(path):
    try:
        job = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"Unknown plugin job {path.stem}.") from None
    return job


def _integrity_error(path, job):
    if _proposal_id(job["proposal"]) != path.stem:
        return f"Proposal {path.stem} changed; refusing to run it."
    if job["status"] == "paused" and (
        not job.get("checkpoint") or job["checkpoint"] != _checkpoint(path.stem, job)
    ):
        return f"Checkpoint {path.stem} changed; refusing to run it."
    return ""


def busy(record: dict) -> bool:
    """Called under the lifecycle lock; never import a plugin to answer."""
    for path in _directory().glob("*.json"):
        job = _load(path)
        if job["status"] in ("running", "paused"):
            identity = job["proposal"]["plugin"]
            if record["name"] == identity["name"] or record["name"] in identity.get("dependency_digests", {}):
                return True
    return False


@contextmanager
def _claim(path):
    # Lock a stable sidecar, not the JSON inode replaced at each checkpoint.
    # A crash releases the lock, not the consumed approval. The user can deny
    # an interrupted job but cannot replay its possibly-effectful last step.
    if not path.is_file():
        raise ValueError(f"Unknown plugin job {path.stem}.")
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("This job is already running.") from None
        yield _load(path)


def _step_status(job, number):
    if number <= job["completed"]:
        return "executed"
    status = job["status"]
    current = number == job["completed"] + 1
    if status == "pending":
        return "proposed"
    if status == "paused":
        return "approved · next" if current else "approved"
    if status == "denied":
        if current and "first" in job and job.get("denied_from") != "paused":
            return "outcome unknown"
        return "withdrawn"
    if current:
        return "failed" if status == "failed" else "started · outcome unknown"
    return "not started"


def _failure_hint(job):
    return (f"Steps saved: {job['completed']}; failed step not checkpointed. "
            "Check for partial effects before proposing only unfinished work.")


def _next_action(path, job, state):
    key = path.stem
    status = job["status"]
    if status in ("pending", "paused"):
        proposal = job["proposal"]
        try:
            _handler(proposal["plugin"], proposal["job"])
            if status == "paused":
                _next_row(_plan(job, state), job)
        except ValueError as exc:
            return f"{exc} Check existing effects first. /plugin deny {key}"
        if status == "pending":
            return f"Waiting for your review: /plugin approve {key}  or  /plugin deny {key}"
        return f"Waiting for you: /plugin resume {key}  or  /plugin deny {key}"
    if status == "running":
        # A killed process leaves the consumed approval marked running. Check
        # the runner's lock without creating a file or attempting recovery.
        try:
            with path.with_suffix(".lock").open("r") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return f"Waiting for the runner. Check /plugin jobs {key}"
        except OSError:
            return "Runner status unknown. Check for partial effects."
        return f"Interrupted. Check for partial effects, then retire with /plugin deny {key}"
    if status == "failed":
        return _failure_hint(job)
    if status == "denied":
        if "first" not in job:
            return "Not approved; no steps run. Review any new proposal separately."
        return "No further steps. Check earlier effects; denial does not undo them."
    return "Verify the result independently; execution is not verification."


def _show(path, job, state=None):
    error = _integrity_error(path, job)
    if error or job.get("denied_from") == "damaged":
        print(error or f"Denied {path.stem}; cannot trust the saved checkpoint.")
        if job["status"] in ("pending", "paused"):
            print(f"  Check existing effects, then /plugin deny {path.stem}")
        return
    proposal = job["proposal"]
    plugin = proposal["plugin"]
    print(f"{path.stem}  {plugin['name']}@{plugin['version']}:{proposal['job']}"
          f"  {job['status']}  {job['completed']}/{len(proposal['steps'])}")
    stamp = job.get("updated_at")
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", stamp):
        stamp = "unknown"
    print(f"  owner: {plugin['name']} · updated: {stamp} · cost: unknown")
    print(f"  digest: {plugin['digest']}")
    for number, text in enumerate(proposal["steps"], 1):
        print(f"  {number}. {text}  [{_step_status(job, number)}]")
    print("  payload:", _json(proposal["payload"]))
    if job["progress"]:
        print("  progress:", job["progress"])
    print("  " + _next_action(path, job, state))
    print(f"  /feedback wrong @job:{path.stem}")
    if job["completed"]:
        label = "result" if job["status"] == "completed" else "checkpoint"
        print(f"  {label}:", _json(job["previous"]))


def _plan(job, state):
    from .tooling import TodoListClient

    if state is not None and state.conversation_id == job["conversation"]:
        return state.todo
    todo = TodoListClient()
    todo.bind_conversation(job["conversation"])
    return todo


def _deny(path, job, state):
    # Even a damaged checkpoint must be cancellable without touching a plan.
    error = _integrity_error(path, job)
    job["denied_from"] = "damaged" if error else job["status"]
    job["status"] = "denied"
    _save(path, job)
    print(f"Denied {path.stem}.")
    if error or "first" not in job:
        return
    # Keep evidence of work already attempted. Withdraw untouched pending
    # steps, never a row edited or assigned by the user.
    todo = _plan(job, state)
    generation, rows = todo.view()
    steps = job["proposal"]["steps"]
    for row in rows:
        i = row["id"] - job["first"]
        if (job["completed"] <= i < len(steps) and row["text"] == steps[i]
                and not row["owner"]):
            if row["status"] == "pending":
                todo.user_change(generation, row, "remove")
            elif i == job["completed"] and row["status"] == "running":
                todo.user_change(generation, row, "status", status="blocked")


def _next_row(todo, job):
    # Never run against an edited, reassigned or reordered plan. Step IDs
    # survive unrelated user edits, unlike list positions.
    generation, rows = todo.view()
    steps = job["proposal"]["steps"]
    start = job["first"]
    remaining = [row for row in rows
                 if start + job["completed"] <= row["id"] < start + len(steps)]
    if len(remaining) != len(steps) - job["completed"]:
        raise ValueError("Approved plan steps are missing. Deny and propose again.")
    for i, row in enumerate(remaining, job["completed"]):
        if (row["id"] != start + i or row["text"] != steps[i]
                or row["owner"] or row["status"] != "pending"):
            raise ValueError("Approved plan changed. Deny and propose again.")
    return generation, remaining[0]


def _run(path, job, config, state):
    from .plugin_store import lifecycle_lock
    from .tooling import TodoListClient

    error = _integrity_error(path, job)
    if error:
        raise ValueError(error)
    proposal = job["proposal"]
    steps = proposal["steps"]
    i = job["completed"]
    # Admission and disabling share a lock. Never hold it over plugin code.
    with lifecycle_lock():
        handler = _handler(proposal["plugin"], proposal["job"])
        if job["status"] == "pending":
            job["conversation"] = state.conversation_id if state else "plugin-job:" + path.stem
            todo = _plan(job, state)
            last = todo.user_change(todo.view()[0], None, "add", items=steps)
            job["first"] = last - len(steps) + 1
        else:
            todo = _plan(job, state)
        generation, row = _next_row(todo, job)
        job.pop("checkpoint", None)
        job.update(status="running", progress="")
        _save(path, job)

    def progress(message):
        if job["status"] != "running":
            raise ValueError("Step already finished.")
        job["progress"] = TodoListClient.clean(message)
        _save(path, job)
        print(job["progress"])

    todo.user_change(generation, row, "status", status="running")
    running = dict(row, status="running")
    try:
        # Isolate mutable inputs from the approved record and progress writes.
        step = Step(path.stem, i, steps[i], deepcopy(proposal["payload"]),
                    deepcopy(job["previous"]), config, progress)
        result = handler(step)
        _check_data(result)
    except Exception as exc:
        # An exception may follow an irreversible action. Do not retry it.
        job.update(status="failed", progress=f"Step {i + 1} failed: {type(exc).__name__}")
        _save(path, job)
        todo.user_change(generation, running, "status", status="blocked")
        raise ValueError(f"{job['progress']}. {_failure_hint(job)}\n"
                         f"  /feedback wrong @job:{path.stem}") from exc
    job.update(status="completed" if i + 1 == len(steps) else "paused",
               previous=result, completed=i + 1)
    if job["status"] == "paused":
        job["checkpoint"] = _checkpoint(path.stem, job)
    _save(path, job)
    todo.user_change(generation, running, "status", status="completed")
    _show(path, job, state)


def command(args: list[str], config: dict, state=None) -> int:
    """Local user commands only; remote approvals have a separate origin."""
    try:
        if args in (["pending"], ["jobs"]):
            found = False
            for path in sorted(_directory().glob("*.json")):
                job = _load(path)
                if args[0] == "jobs" or job["status"] == "pending":
                    _show(path, job, state)
                    found = True
            if not found:
                print("No pending proposals." if args[0] == "pending" else "No plugin jobs.")
            return 0
        if len(args) != 2 or args[0] not in ("jobs", "approve", "resume", "deny"):
            raise ValueError("Usage: plugin pending | jobs [ID] | approve ID | resume ID | deny ID")
        verb, key = args
        path = _path(key)
        if verb == "jobs":
            _show(path, _load(path), state)
            return 0
        if verb != "deny":
            plugins.load_builtin_plugins()
        with _claim(path) as job:
            if verb == "deny" and job["status"] in ("pending", "paused", "running"):
                _deny(path, job, state)
            elif (verb, job["status"]) in (("approve", "pending"), ("resume", "paused")):
                _run(path, job, config, state)
            else:
                raise ValueError(f"Cannot {verb} a {job['status']} job.")
        return 0
    except (OSError, ValueError) as exc:
        print(f"Plugin: {exc}")
        return 1
