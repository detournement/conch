"""Bridge the mission and fleet journals without a distributed transaction.

A charged intent in the mission journal precedes the only submit. Even if
that reply disappears, later sessions have the exact task ID to query. An
unconfirmed outcome is never permission to allocate a new worker attempt.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from ..kernel.model import BindingStatus, DispatchState, KernelError, MissionState
from ..secretguard import credential_findings, redact_credentials
from ..swarm.protocol import TaskEnvelope, canonical_json

BINDING = "fleet_dispatch"
MISSION_KEY = "mission-fleet:"
ISOLATED_TOOLS = frozenset({"local_shell", "todo_list", "public_api"})
_TERMINAL = {
    DispatchState.SUCCEEDED: BindingStatus.COMPLETED,
    DispatchState.FAILED: BindingStatus.FAILED,
    DispatchState.CANCELLED: BindingStatus.CANCELLED,
}


def coding_verified(payload, *, isolated):
    """Controller and mission gate use the same evidence, never just prose."""
    if not isinstance(payload, dict):
        return False
    proof = payload.get("verification")
    if not isinstance(proof, dict) or proof.get("status") != "verified":
        return False
    checks, artifacts = proof.get("checks"), payload.get("artifacts")
    return (
        isinstance(checks, list) and bool(checks)
        and all(isinstance(c, dict) and c.get("command") and type(c.get("exit_code")) is int
                and c["exit_code"] == 0 and (not isolated or c.get("isolation") == "docker")
                for c in checks)
        and isinstance(artifacts, list) and bool(artifacts)
        and all(isinstance(a, dict) and isinstance(a.get("digest"), str)
                and re.fullmatch("[0-9a-f]{64}", a["digest"]) for a in artifacts)
    )


def _safe(value):
    clean, _ = redact_credentials(str(value or ""), "[redacted]")
    return "".join(c if c.isprintable() else " " for c in clean)[:1000]


def _status(binding, dispatch):
    resource = binding["resource"]
    prefix = f"step_id={resource['step_id']} "
    status = {"task_id": binding["task_id"], "state": DispatchState.NEEDS_RECONCILE,
              "summary": prefix + "Outcome unknown; query this step. Do not resubmit as new work."}
    if not dispatch:
        return status
    envelope = dispatch.get("envelope") or {}
    state = dispatch.get("state")
    if (dispatch.get("task_id") != binding["task_id"] or state not in DispatchState.ALL
            or envelope.get("mission_id") != binding["mission_id"]
            or envelope.get("idempotency_key") != resource["key"]
            or TaskEnvelope.from_dict(envelope).digest() != resource["envelope_digest"]):
        return status
    result = dispatch.get("result") or {}
    summary = dispatch.get("error") or result.get("summary") or ""
    if state == DispatchState.SUCCEEDED and envelope.get("role") == "coding":
        if not coding_verified(result, isolated=True):
            return status
        summary = "Verified coding deliverables. " + str(summary)
    return {"task_id": binding["task_id"], "state": state, "summary": prefix + _safe(summary)}


def _local_status(binding):
    if binding["status"] in BindingStatus.TERMINAL:
        return {"task_id": binding["task_id"], **binding["detail"]}
    # The controller may have finished while the mission was disconnected.
    # Do not attach, start a writer, tick the plane, or import the daemon.
    uri = Path(binding["resource"]["fleet_db"]).as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT task_id, state, result, error, envelope FROM dispatches "
                "WHERE mission_id=? AND task_id=?", (binding["mission_id"], binding["task_id"]),
            ).fetchone()
        if row:
            return _status(binding, {**row, "result": json.loads(row["result"]),
                                     "envelope": json.loads(row["envelope"])})
    except (sqlite3.Error, ValueError):
        pass
    return _status(binding, None)


def mission_dispatch_status(store, mission_id):
    """All charged steps in intent order, including unresolved submissions."""
    return [_local_status(binding) for binding in
            store.find_bindings(kind=BINDING, mission_id=mission_id)]


def _render(status):
    return f"Fleet task {status['task_id']} {status['state']}: {status['summary']}"


def _positive(args, name, default):
    value = args.get(name, default)
    if type(value) is not int or value <= 0:
        raise KernelError(f"{name} must be a positive integer")
    return value


class MissionDispatch:
    def __init__(self, mission, control):
        self.mission = mission
        self.mid = mission["mission_id"]
        self.spec = mission["spec"]
        self.store = control._store
        self.deadline = getattr(control, "deadline", None)
        if self.deadline is None:
            self.deadline = self.store.clock() + self.spec["session_wall_seconds"]

    def _remaining(self):
        current = self.store.get_mission(self.mid)
        if (not current or current["stop_requested"] or current["spec"] != self.spec
                or self.spec.get("dry_run") is not False
                or current["status"] != MissionState.ACTIVE
                or (self.store.path.parent / "STOP").exists()):
            raise KernelError("mission stopped, changed, or not live")
        remaining = int(self.deadline - self.store.clock())
        if remaining < 1:
            raise KernelError("mission session wall budget exhausted")
        return min(remaining, self.spec["session_wall_seconds"])

    def _binding(self, task_id, digest):
        for binding in self.store.find_bindings(kind=BINDING, mission_id=self.mid):
            if binding["task_id"] == task_id:
                if binding["resource"]["payload_digest"] != digest:
                    raise KernelError(f"step_id already bound to {task_id} with a different payload")
                return binding
        return None

    def _envelope(self, arguments, task, skill, caller, principal, task_id, key):
        from .client import DEFAULT_TOOL_ROUNDS, DEFAULT_WALL_SECONDS, build_task_envelope

        lines = self.store.budget_status(self.mission["root_scope_id"])
        tokens = min(_positive(arguments, "token_budget", caller["token_budget"]),
                     self.spec["session_token_budget"], caller["token_budget"],
                     lines.get("fleet_tokens", {}).get("available", 0))
        if tokens <= 0 or self.spec["fleet"].get("token_budget") == 0:
            raise KernelError("mission fleet_tokens budget exhausted")
        wall = min(self._remaining(), _positive(arguments, "wall_clock_seconds", DEFAULT_WALL_SECONDS))
        if "tools" in arguments and not isinstance(arguments["tools"], list):
            raise KernelError("tools must be a list")
        envelope = build_task_envelope(
            task=task, mission_id=self.mid, task_id=task_id, idempotency_key=key,
            principal=principal, caller=caller, skill=skill, role=arguments.get("role", ""),
            tools=arguments.get("tools"), context=arguments.get("context", ""),
            model=arguments.get("model", ""), data=caller["data"], token_budget=tokens,
            wall_clock_seconds=wall, max_tool_rounds=min(DEFAULT_TOOL_ROUNDS,
                                                         self.spec["session_max_tool_rounds"]),
        )
        # No uncharged recursive work, even via a skill's preferred tool list.
        if "delegate_task" in envelope.tools:
            if "tools" in arguments:
                raise KernelError("mission fleet jobs cannot delegate recursively")
            envelope = replace(envelope, tools=tuple(t for t in envelope.tools if t != "delegate_task"))
        if set(envelope.tools) - ISOLATED_TOOLS:
            raise KernelError("requested tools are outside worker isolation")
        return envelope

    def run(self, config, attach, arguments, task, worker, skill, caller, principal, allowed_workers):
        step = arguments.get("step_id")
        if not isinstance(step, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", step):
            raise KernelError("a stable step_id is required (1-128 letters, digits, . _ : -)")
        self._remaining()
        identity = hashlib.sha256(f"{self.mid}:{step}".encode()).hexdigest()
        task_id = f"task-{identity[:13]}-{identity[13:29]}"
        payload = canonical_json(arguments)
        if credential_findings(payload):
            raise KernelError("fleet tasks cannot contain credentials")
        digest = hashlib.sha256(payload.encode("ascii")).hexdigest()
        binding = self._binding(task_id, digest)
        if binding and binding["status"] in BindingStatus.TERMINAL:
            return _render(_local_status(binding))
        from .client import attach_fleet
        try:
            client = (attach or attach_fleet)(config)
        except (KernelError, OSError):
            if binding:
                return _render(_local_status(binding))
            raise KernelError("fleet unavailable; no task submitted")
        with closing(client):
            if not binding:
                envelope = self._envelope(arguments, task, skill, caller, principal,
                                          task_id, MISSION_KEY + identity)
                names = [entry["name"] for entry in client.list_workers()
                         if entry["name"] in allowed_workers and worker in ("auto", entry["name"])
                         and entry["state"] == "active" and entry["trust_level"] >= 1
                         and entry["autonomy_capable"]]
                if not names:
                    raise KernelError("no active trusted autonomy-capable worker allowed")
                self._remaining()
                try:
                    bid = self.store.record_binding(
                        self.mid, BINDING, {"step_id": step, "key": envelope.idempotency_key,
                                            "payload_digest": digest, "envelope_digest": envelope.digest(),
                                            "fleet_db": str(client.kernel_dir.resolve() / "kernel.db")},
                        task_id=task_id, charge={"fleet_tokens": envelope.token_budget},
                    )
                except KernelError:
                    binding = self._binding(task_id, digest)
                    if not binding:
                        raise
                else:
                    binding = self.store.get_binding(bid)
                    try:
                        self._remaining()
                        submitted = client.submit(envelope, allowed_workers=names, caller=caller)
                    except (OSError, KernelError):
                        return _render(_local_status(binding))
                    if submitted != task_id:
                        return _render(_status(binding, None))
            try:
                dispatch = client.get_task(task_id)
                if dispatch["state"] in DispatchState.IN_FLIGHT | {DispatchState.QUEUED}:
                    wall = dispatch["envelope"]["wall_clock_seconds"]
                    dispatch = client.wait(task_id, timeout=min(wall, self._remaining()))
            except (OSError, KernelError):
                return _render(_local_status(binding))
            status = _status(binding, dispatch)
            terminal = _TERMINAL.get(status["state"])
            if terminal:
                try:
                    self.store.update_binding(binding["binding_id"], status=terminal,
                                              detail={"state": status["state"], "summary": status["summary"]})
                except KernelError:
                    # A concurrent query can have cached this same final result.
                    if self.store.get_binding(binding["binding_id"])["status"] != terminal:
                        raise
            return _render(status)
