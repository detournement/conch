"""The distributed task plane (Swarm Phase 2): controller-side scheduling,
leases, fencing, heartbeats, retries, and brokered delegation.

The plane is the controller's view of dispatched work. It owns no worker
process; it drives workers through a :class:`WorkerTransport`-shaped client
(``call(op, args) -> RpcResponse``) supplied by a factory, and it records
every state change in the kernel's dispatch tables so the whole plane is
crash-recoverable and replayable.

Invariants enforced here:

- **Offer/start handshake**: a dispatch is offered (worker persists its
  receipt) then started; duplicates are safe because the worker returns
  the recorded receipt.
- **Controller epoch + fencing**: every offer carries the controller epoch
  and a per-dispatch fence that increases each attempt. The kernel's epoch
  guard stops a superseded controller from writing at all; a worker result
  is committed only when its ``(attempt, fence)`` matches the dispatch's
  current values — a stale fence can never commit.
- **Heartbeats with monotonic deadlines**: a worker that misses its
  heartbeat deadline is marked UNREACHABLE and its in-flight dispatches are
  requeued (fence bumped), so a lost worker never strands work.
- **Retries by failure class** with exponential backoff + jitter and an
  attempt cap; ``unknown_external_outcome`` parks in NEEDS_RECONCILE and is
  never blind-retried.
- **Bounded scheduling**: filter → score over protocol/state/labels/
  capabilities/model residency/capacity, plus shared-endpoint resource
  groups so one Ollama box is never oversubscribed.
- **Brokered delegation**: a worker's ``delegation_requested`` event is
  validated (depth, fan-out, budget, authority-subset, trust placement)
  into a child dispatch; the parent parks WAITING_CHILD and its child's
  result is returned as a complete tool-result group on resume.
"""

from __future__ import annotations

import hashlib
import os
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from ..kernel.model import DispatchState, KernelError, WorkerState
from ..kernel.store import MissionStore
from ..swarm.protocol import (
    ActionClass,
    FailureClass,
    TaskEnvelope,
    classification_rank,
    new_id,
)
from .mission import MISSION_KEY, coding_verified
from .registry import FleetRegistry

#: Failure classes that a retry may clear.
RETRYABLE = frozenset({FailureClass.TRANSIENT, FailureClass.RESOURCE})

DEFAULTS = {
    "max_attempts": 3,
    "backoff_base_seconds": 2.0,
    "backoff_cap_seconds": 300.0,
    "heartbeat_deadline_seconds": 90.0,
    "max_delegation_depth": 3,
    "max_fan_out": 8,
    "child_token_budget": 100000,
    "default_required_trust": 0,
    # Per-worker backoff after a transport (connection) failure: the rest
    # of that worker's calls are skipped until it expires, so a dead host
    # costs one bounded attempt per window instead of one per call.
    "transport_backoff_base_seconds": 1.0,
    "transport_backoff_cap_seconds": 30.0,
}

#: Bound on one pulled artifact (matches the worker's per-task publish
#: bound, conch.fleet.taskexec.ARTIFACT_MAX_BYTES).
ARTIFACT_PULL_MAX_BYTES = 64 * 1024 * 1024

#: Raw bytes per chunk on the legacy ``artifact.get``/``artifact.put`` RPC
#: path (workers whose hostctl cannot stream).
ARTIFACT_RPC_CHUNK_BYTES = 256 * 1024

#: Worker task states that end polling (task.status carries the receipt).
_WORKER_TERMINAL = frozenset({"completed", "failed", "cancelled"})


class PlaneError(KernelError):
    pass


TransportFactory = Callable[[Dict[str, Any]], Any]


class WorkerBackoff(PlaneError):
    """A call was skipped: the worker failed a transport call recently."""


class _GuardedTransport:
    """Wraps one worker's transport with the plane's per-worker backoff.

    Any exception from ``call`` is a transport failure (RPC-level errors
    come back as ``ok=False`` responses, not exceptions): it starts or
    extends the worker's backoff, and every further call to that worker is
    skipped without spawning anything until the backoff expires.
    """

    def __init__(self, plane: "TaskPlane", worker_id: str, inner: Any):
        self._plane = plane
        self._worker_id = worker_id
        self.inner = inner

    def call(self, op: str, args: Optional[Dict[str, Any]] = None):
        self._plane._check_available(self._worker_id)
        try:
            response = self.inner.call(op, args)
        except Exception:
            self._plane._note_transport_failure(self._worker_id)
            raise
        self._plane._note_transport_success(self._worker_id)
        return response


class _Capacity:
    """One placement snapshot, including loads on draining peers."""

    def __init__(self, workers, loads, caps):
        self.workers = {w["worker_id"]: w for w in workers}
        self.loads = loads
        self.group_loads: Dict[str, int] = {}
        self.caps = {}
        for worker in workers:
            group = worker["resource_group"]
            if group:
                load = loads.get(worker["worker_id"], 0)
                self.group_loads[group] = self.group_loads.get(group, 0) + load
                # By default, peers share the largest member's capacity.
                self.caps[group] = max(
                    self.caps.get(group, 0), int(worker["max_concurrency"])
                )
        self.caps.update(caps)

    def available(self, worker: Dict[str, Any]) -> bool:
        group = worker["resource_group"]
        load = self.loads.get(worker["worker_id"], 0)
        return load < int(worker["max_concurrency"]) and (
            not group or self.group_loads[group] < int(self.caps[group])
        )

    def take(self, worker: Dict[str, Any]) -> None:
        worker_id = worker["worker_id"]
        self.loads[worker_id] = self.loads.get(worker_id, 0) + 1
        group = worker["resource_group"]
        if group:
            self.group_loads[group] += 1


class TaskPlane:
    def __init__(self, store: MissionStore, registry: FleetRegistry,
                 transport_factory: TransportFactory, *,
                 config: Optional[Dict[str, Any]] = None,
                 clock: Callable[[], float] = time.time,
                 log: Optional[Callable[[str], None]] = None):
        self.store = store
        self.registry = registry
        self._factory = transport_factory
        self.config = dict(DEFAULTS)
        self.config.update(config or {})
        self.clock = clock
        self._log = log or (lambda line: None)
        self.resource_group_caps: Dict[str, int] = dict(
            self.config.get("resource_group_caps", {}) or {}
        )
        #: worker_id -> (monotonic retry-at, consecutive failures).
        self._worker_backoff: Dict[str, Tuple[float, int]] = {}
        #: worker_id -> when it failed a transport call this round. Every
        #: further call to it is skipped until the next round starts (or,
        #: for callers that never start rounds, until the cap elapses).
        self._round_failed: Dict[str, float] = {}
        self._backoff_lock = threading.Lock()
        # The epoch owner serializes capacity selection through reservation.
        self._admission_lock = threading.Lock()
        #: worker_id -> the last heartbeat sweep's ``worker.status`` result
        #: (reused for skill inventories instead of a second call).
        self.last_sweep_statuses: Dict[str, Dict[str, Any]] = {}
        #: Called with each dispatch row the plane finalizes as SUCCEEDED
        #: (the controller uses it to queue artifact pulls).
        self.on_success: Optional[Callable[[Dict[str, Any]], None]] = None

    @property
    def epoch(self) -> int:
        return self.store.current_epoch()

    # -- per-worker transport health ------------------------------------------

    def transport(self, worker: Dict[str, Any]) -> _GuardedTransport:
        """The worker's transport, guarded by its transport backoff."""
        return _GuardedTransport(
            self, worker["worker_id"], self._factory(worker)
        )

    def begin_round(self) -> None:
        """Start a new pass (each schedule_once): workers that failed in
        the previous pass are retried once their time backoff expires."""
        with self._backoff_lock:
            self._round_failed.clear()

    def worker_available(self, worker_id: str) -> bool:
        now = time.monotonic()
        cap = float(self.config["transport_backoff_cap_seconds"])
        with self._backoff_lock:
            failed_at = self._round_failed.get(worker_id)
            if failed_at is not None and now - failed_at < cap:
                return False
            entry = self._worker_backoff.get(worker_id)
        return entry is None or now >= entry[0]

    def _check_available(self, worker_id: str) -> None:
        if not self.worker_available(worker_id):
            raise WorkerBackoff(
                f"worker {worker_id} is backing off after a transport"
                " failure"
            )

    def _note_transport_failure(self, worker_id: str) -> None:
        base = float(self.config["transport_backoff_base_seconds"])
        cap = float(self.config["transport_backoff_cap_seconds"])
        with self._backoff_lock:
            self._round_failed[worker_id] = time.monotonic()
            entry = self._worker_backoff.get(worker_id)
            failures = (entry[1] if entry else 0) + 1
            delay = min(base * (2 ** (failures - 1)), cap)
            self._worker_backoff[worker_id] = (
                time.monotonic() + delay, failures,
            )

    def _note_transport_success(self, worker_id: str) -> None:
        with self._backoff_lock:
            self._worker_backoff.pop(worker_id, None)

    # -- submission -----------------------------------------------------------

    def submit(self, envelope: Any, max_attempts: Optional[int] = None,
               required_trust: Optional[int] = None,
               allowed_workers: Optional[List[str]] = None) -> str:
        """Persist placement before enqueue. A restarted scheduler must
        never lose a caller's worker allowlist or trust floor."""
        if not isinstance(envelope, TaskEnvelope):
            envelope = TaskEnvelope.from_dict(envelope)
        autonomous = envelope.idempotency_key.startswith(MISSION_KEY)
        if autonomous:
            if not allowed_workers or not envelope.token_budget or "delegate_task" in envelope.tools:
                raise PlaneError("mission tasks require scoped workers and a finite, non-recursive budget")
            required_trust = max(1, int(required_trust or 0))
            max_attempts = 1
            # The controller has its own kernel. Chain under the real mission
            # ID without copying the edge mission's prompt, credentials or grants.
            if not self.store.get_mission(envelope.mission_id):
                self.store.create_mission({"goal": "Fleet mission dispatches"},
                                          mission_id=envelope.mission_id)
        worker_ids = None
        if allowed_workers is not None:
            worker_ids = [w["worker_id"] for w in self.registry.list() if w["name"] in allowed_workers]
            if not worker_ids:
                raise PlaneError("no enrolled worker matches the allowed workers")
        if worker_ids is not None or required_trust is not None:
            if self.store.get_dispatch(envelope.task_id):
                raise PlaneError(f"dispatch {envelope.task_id} already exists")
            self.store.record_binding(envelope.mission_id, f"fleet_placement:{envelope.task_id}", {
                "worker_ids": worker_ids, "required_trust": int(required_trust or 0),
            }, task_id=envelope.task_id)
        return self.store.create_dispatch(
            envelope.to_dict(), max_attempts=int(
                max_attempts if max_attempts is not None else self.config["max_attempts"]
            ),
        )

    def _placement(self, mission_id, task_id):
        # Kind is indexed; do not scan the history of the ad-hoc mission
        # every time the scheduler considers one queued task.
        rows = self.store.find_bindings(kind=f"fleet_placement:{task_id}", mission_id=mission_id)
        if len(rows) > 1:
            raise PlaneError(f"ambiguous placement for {task_id}")
        return rows[0]["resource"] if rows else {}

    # -- scheduling -----------------------------------------------------------

    def _capacity(self) -> _Capacity:
        return _Capacity(
            self.registry.list(), self.store.worker_dispatch_loads(),
            self.resource_group_caps,
        )

    def _offer_capacity(self) -> _Capacity:
        capacity = self._capacity()
        # Scheduling precedes polling, including on controller restart.
        # Leave a slot for each ready parent, not for parents whose child
        # still needs to run. Don't pin an endpoint for an offline peer.
        for parent in self.store.list_dispatches(
            state=DispatchState.WAITING_CHILD
        ):
            worker = capacity.workers.get(parent["worker_id"])
            if (not parent["resume_reserved"] and worker
                    and capacity.available(worker)
                    and self.worker_available(worker["worker_id"])
                    and self._resume_result(parent) is not None):
                capacity.take(worker)
        return capacity

    def _score(self, worker: Dict[str, Any], load: int,
               envelope: TaskEnvelope) -> tuple:
        model_resident = 1 if (
            envelope.model
            and self.registry.worker_has_model(worker, envelope.model)
        ) else 0
        # Prefer resident model, then lowest load, then higher trust.
        return (model_resident, -load, int(worker["trust_level"]))

    def pick_worker(self, envelope: TaskEnvelope,
                    required_trust: int) -> Optional[Dict[str, Any]]:
        return self._pick_worker(
            envelope, required_trust, self._offer_capacity()
        )

    def _pick_worker(self, envelope: TaskEnvelope, required_trust: int,
                     capacity: _Capacity, worker_ids=None) -> Optional[Dict[str, Any]]:
        autonomous = envelope.idempotency_key.startswith(MISSION_KEY)
        if autonomous and not worker_ids:
            return None
        candidates = (
            worker for worker in capacity.workers.values()
            if (worker_ids is None or worker["worker_id"] in worker_ids)
            and (not autonomous or (worker["autonomy_capable"] and worker["trust_level"] >= 1))
            and capacity.available(worker)
            and self.worker_available(worker["worker_id"])
            and self.registry.eligible(
                worker, envelope, required_trust=required_trust
            )
        )
        return max(
            candidates, default=None,
            key=lambda w: self._score(
                w, capacity.loads.get(w["worker_id"], 0), envelope
            ),
        )

    def schedule_once(self, limit: int = 16) -> List[Dict[str, Any]]:
        self.begin_round()
        now = float(self.clock())
        results = []
        queued = (
            d for d in self.store.list_dispatches(state=DispatchState.QUEUED)
            if float(d["not_before"]) <= now
        )
        while len(results) < limit:
            with self._admission_lock:
                offer = self._claim_offer(queued)
            if offer is None:
                break
            results.append(self._offer_and_start(*offer))
        return results

    def _claim_offer(self, queued: Iterator[dict]) -> Optional[Tuple[dict, dict]]:
        # Reuse one capacity snapshot until admission. Refresh after any
        # network call, which runs outside the admission lock.
        capacity = None
        for dispatch in queued:
            if capacity is None:
                capacity = self._offer_capacity()
            task_id = dispatch["task_id"]
            envelope = TaskEnvelope.from_dict(dispatch["envelope"])
            if (envelope.idempotency_key.startswith(MISSION_KEY)
                    and self.clock() >= envelope.issued_at + envelope.wall_clock_seconds):
                self.store.transition_dispatch(
                    task_id, DispatchState.FAILED, expected_version=dispatch["version"],
                    failure_class=FailureClass.RESOURCE, error="mission dispatch expired in queue",
                )
                continue
            placement = self._placement(envelope.mission_id, task_id)
            worker = self._pick_worker(
                envelope, max(int(self.config["default_required_trust"]),
                              placement.get("required_trust", 0)),
                capacity, placement.get("worker_ids"),
            )
            if worker is None:
                continue
            self.store.transition_dispatch(
                task_id, DispatchState.OFFERING,
                expected_version=dispatch["version"],
                attempt=dispatch["attempt"] + 1, fence=dispatch["fence"] + 1,
                worker_id=worker["worker_id"],
                reason=f"offer to {worker['worker_id']}",
            )
            return dispatch, worker
        return None

    def _offer_and_start(self, dispatch: Dict[str, Any],
                         worker: Dict[str, Any]) -> Dict[str, Any]:
        task_id = dispatch["task_id"]
        attempt = int(dispatch["attempt"]) + 1
        fence = int(dispatch["fence"]) + 1
        worker_id = worker["worker_id"]
        envelope = dispatch["envelope"]
        transport = self.transport(worker)
        try:
            offer = transport.call("task.offer", {
                "envelope": envelope, "attempt": attempt, "fence": fence,
                "controller_epoch": self.epoch,
            })
        except Exception as exc:
            return self._offer_failed(
                dispatch, worker, f"offer transport error: {exc}",
                mark_unreachable=True,
            )
        if not offer.ok:
            return self._offer_failed(
                dispatch, worker,
                f"offer refused: {offer.error}",
                retry_after=offer.retry_after,
                error_class=offer.error_class,
            )
        autonomous = envelope["idempotency_key"].startswith(MISSION_KEY)
        if autonomous and offer.result.get("mission_isolation") != 1:
            return self._offer_failed(
                dispatch, worker, "worker lacks mission isolation", error_class=FailureClass.POLICY,
            )
        try:
            start = transport.call("task.start", {
                "task_id": task_id, "attempt": attempt, "fence": fence,
            })
        except Exception as exc:
            if autonomous:
                # Start may have committed. Retain this worker and fence;
                # task.status, never another offer, resolves the outcome.
                self.store.transition_dispatch(task_id, DispatchState.RUNNING,
                                               reason="start response lost; querying original worker")
                return {"task_id": task_id, "state": DispatchState.RUNNING, "worker_id": worker_id}
            return self._offer_failed(
                dispatch, worker, f"start transport error: {exc}",
                mark_unreachable=True,
            )
        if not start.ok:
            return self._offer_failed(
                dispatch, worker, f"start refused: {start.error}",
                retry_after=start.retry_after, error_class=start.error_class,
            )
        self.store.transition_dispatch(
            task_id, DispatchState.RUNNING, reason="worker started",
            result={"offer_receipt": offer.result.get("receipt_id", "")},
        )
        self._log(f"dispatch {task_id} running on {worker_id} (fence {fence})")
        return {"task_id": task_id, "worker_id": worker_id,
                "state": DispatchState.RUNNING, "attempt": attempt,
                "fence": fence}

    def _offer_failed(self, dispatch: Dict[str, Any], worker: Dict[str, Any],
                      reason: str, *, retry_after: float = 0.0,
                      error_class: str = "", mark_unreachable: bool = False
                      ) -> Dict[str, Any]:
        task_id = dispatch["task_id"]
        if mark_unreachable:
            try:
                self.registry.mark_unreachable(
                    worker["worker_id"], reason="offer transport error"
                )
            except KernelError:
                pass
        now = float(self.clock())
        attempt = int(dispatch["attempt"]) + 1
        # A refused/failed offer returns to the queue (no worker) with
        # backoff — unless the attempt cap is spent.
        if attempt >= int(dispatch["max_attempts"]) and error_class not in (
            FailureClass.RESOURCE, "",
        ):
            self.store.transition_dispatch(
                task_id, DispatchState.FAILED, worker_id="",
                failure_class=error_class or FailureClass.TRANSIENT,
                error=reason, reason="offer failed, attempts exhausted",
            )
            state = DispatchState.FAILED
        else:
            backoff = retry_after or self._backoff(attempt)
            self.store.transition_dispatch(
                task_id, DispatchState.QUEUED, worker_id="",
                not_before=now + backoff,
                reason=f"offer failed, requeued: {reason}",
            )
            state = DispatchState.QUEUED
        self._log(f"dispatch {task_id} offer failed: {reason}")
        return {"task_id": task_id, "state": state, "error": reason}

    def _backoff(self, attempt: int) -> float:
        base = float(self.config["backoff_base_seconds"])
        cap = float(self.config["backoff_cap_seconds"])
        raw = min(base * (2 ** max(0, attempt - 1)), cap)
        return raw * (0.5 + random.random() * 0.5)  # full jitter (half..full)

    # -- polling / completion -------------------------------------------------

    def poll_once(self) -> Dict[str, int]:
        stats = {"events": 0, "completed": 0, "failed": 0, "requeued": 0,
                 "delegated": 0, "resumed": 0, "skipped": 0}
        inflight = self.store.list_dispatches(states=DispatchState.IN_FLIGHT)
        # Reap children and free completed slots before competing resumes.
        inflight.sort(key=lambda d: d["state"] == DispatchState.WAITING_CHILD)
        for dispatch in inflight:
            try:
                self._poll_dispatch(dispatch, stats)
            except Exception as exc:  # a single bad worker can't stall others
                self._log(
                    f"poll error on {dispatch['task_id']}:"
                    f" {type(exc).__name__}: {exc}"
                )
        return stats

    def _poll_dispatch(self, dispatch: Dict[str, Any],
                       stats: Dict[str, int]) -> None:
        task_id = dispatch["task_id"]
        worker = self.registry.get(dispatch["worker_id"])
        if worker is None:
            return
        if not self.worker_available(worker["worker_id"]):
            # A transport failure earlier this pass (or a live backoff):
            # skip without spawning ssh; the heartbeat sweep decides
            # reachability on evidence.
            stats["skipped"] = stats.get("skipped", 0) + 1
            return
        transport = self.transport(worker)
        attempt = int(dispatch["attempt"])
        # Ingest events (idempotent) and advance the ack watermark.
        since = self.store.dispatch_event_watermark(task_id, attempt)
        try:
            events_resp = transport.call("task.events", {
                "task_id": task_id, "attempt": attempt, "since_seq": since,
            })
        except Exception as exc:
            self._log(f"events poll failed for {task_id}: {exc}")
            return
        if events_resp.ok and events_resp.result.get("events"):
            batch = events_resp.result["events"]
            stats["events"] += self.store.record_dispatch_events(batch)
            # The worker watermark covers its whole spool, not just this
            # bounded batch. Never acknowledge or finalize past unread data.
            watermark = int(batch[-1]["sequence"])
            try:
                transport.call("task.events_ack", {
                    "task_id": task_id, "upto_seq": watermark,
                })
            except Exception:
                pass
            if watermark < int(events_resp.result.get("watermark", watermark)):
                return
        if dispatch["state"] == DispatchState.WAITING_CHILD:
            # A parked parent drives its own resume from its children's
            # outcomes — deterministic, no cross-dispatch callback.
            self._try_resume(dispatch, transport, stats)
            return
        if dispatch["state"] not in (
            DispatchState.OFFERING, DispatchState.RUNNING
        ):
            return
        reported = (
            events_resp.result.get("state") if events_resp.ok else None
        )
        if (dispatch["state"] == DispatchState.OFFERING
                and dispatch["envelope"]["idempotency_key"].startswith(MISSION_KEY)
                and reported in _WORKER_TERMINAL | {DispatchState.RUNNING}):
            # Controller crashed between task.start and the local commit.
            self.store.transition_dispatch(
                task_id, DispatchState.RUNNING, expected_version=dispatch["version"],
                reason="adopting previously started mission task",
            )
            dispatch = self.store.get_dispatch(task_id)
        if reported == DispatchState.WAITING_CHILD:
            self._handle_delegations(dispatch, transport, stats)
            return
        if reported and reported not in _WORKER_TERMINAL:
            # task.events already reported a live worker-side state: the
            # receipt (task.status) is only needed once it is terminal.
            return
        try:
            status = transport.call("task.status", {"task_id": task_id})
        except Exception as exc:
            self._log(f"status poll failed for {task_id}: {exc}")
            return
        if not status.ok:
            return
        worker_state = status.result.get("state")
        if worker_state == DispatchState.WAITING_CHILD:
            self._handle_delegations(dispatch, transport, stats)
        elif worker_state in _WORKER_TERMINAL:
            current = self.store.get_dispatch(task_id)
            if current["version"] == dispatch["version"]:
                self._finalize_from_receipt(
                    current, status.result.get("receipt") or {}, stats
                )

    def _handle_delegations(self, dispatch: Dict[str, Any], transport,
                            stats: Dict[str, int]) -> None:
        task_id = dispatch["task_id"]
        attempt = int(dispatch["attempt"])
        # The event can precede the worker reaper. Release the running
        # slot only when the worker confirms it has actually parked.
        if dispatch["state"] != DispatchState.RUNNING:
            return
        mapping = dict(dispatch["result"].get("delegations", {}))
        changed = False
        for payload in self.store.dispatch_delegations(task_id, attempt):
            delegation_id = payload.get("delegation_id", "")
            if not delegation_id or delegation_id in mapping:
                continue
            entry = self._broker_one(dispatch, payload)
            mapping[delegation_id] = entry
            changed = True
            if entry["status"] == "pending":
                stats["delegated"] += 1
        if changed:
            self.store.transition_dispatch(
                task_id, DispatchState.WAITING_CHILD,
                expected_version=dispatch["version"],
                result={**dispatch["result"], "delegations": mapping},
                reason="parked on brokered delegation",
            )
            self._try_resume(self.store.get_dispatch(task_id), transport, stats)

    def _broker_one(self, parent: Dict[str, Any],
                    payload: Dict[str, Any]) -> Dict[str, Any]:
        """Validate one delegation into a child dispatch. Returns a mapping
        entry: pending(child_id), or rejected(reason). Never raises past a
        subset violation (which is a fail-closed rejection)."""
        parent_env = TaskEnvelope.from_dict(parent["envelope"])
        if parent_env.idempotency_key.startswith(MISSION_KEY):
            return {"status": "rejected", "reason": "mission jobs cannot recursively delegate",
                    "resumed": False}
        depth = self._depth(parent["task_id"])
        if depth >= int(self.config["max_delegation_depth"]):
            self._log(
                f"delegation from {parent['task_id']} rejected: max depth"
            )
            return {"status": "rejected", "reason": "max delegation depth",
                    "resumed": False}
        siblings = self.store.list_dispatches(
            parent_task_id=parent["task_id"]
        )
        if len(siblings) >= int(self.config["max_fan_out"]):
            return {"status": "rejected", "reason": "max fan-out",
                    "resumed": False}
        child_env = self._child_envelope(parent_env, payload)
        try:
            self._assert_subset(child_env, parent_env)
        except PlaneError as exc:
            return {"status": "rejected", "reason": str(exc),
                    "resumed": False}
        placement = self._placement(parent_env.mission_id, parent_env.task_id)
        if placement:
            self.store.record_binding(parent_env.mission_id, f"fleet_placement:{child_env.task_id}",
                                      placement, task_id=child_env.task_id)
        child_id = self.store.create_dispatch(
            child_env.to_dict(),
            max_attempts=int(self.config["max_attempts"]),
        )
        self._log(
            f"brokered child {child_id} for {parent['task_id']}"
            f" (depth {depth + 1})"
        )
        return {"status": "pending", "child": child_id, "resumed": False}

    def _child_envelope(self, parent: TaskEnvelope,
                        payload: Dict[str, Any]) -> TaskEnvelope:
        task = str(payload.get("task") or "").strip() or "(delegated task)"
        context = str(payload.get("context") or "")
        parent_budget = int(parent.token_budget)
        child_budget = (
            min(parent_budget, int(self.config["child_token_budget"]))
            if parent_budget else int(self.config["child_token_budget"])
        )
        return TaskEnvelope(
            task_id=new_id("task"),
            mission_id=parent.mission_id,
            principal=parent.principal,
            task=task,
            idempotency_key=new_id("task"),
            issued_at=float(self.clock()),
            parent_task_id=parent.task_id,
            delegator=parent.principal,
            role=parent.role,
            context=context,
            model=parent.model,
            skills=parent.skills,
            tools=parent.tools,                        # ⊆ parent (equal)
            action_classes=parent.action_classes,      # ⊆ parent (equal)
            data_classification=parent.data_classification,  # ≤ parent
            max_tool_rounds=parent.max_tool_rounds,
            token_budget=child_budget,
            wall_clock_seconds=parent.wall_clock_seconds,
        )

    @staticmethod
    def _assert_subset(child: TaskEnvelope, parent: TaskEnvelope) -> None:
        if not set(child.tools).issubset(set(parent.tools)):
            raise PlaneError("child tools exceed the parent's — refusing")
        if not set(child.action_classes).issubset(
            set(parent.action_classes) | {ActionClass.READ}
        ):
            raise PlaneError(
                "child action classes exceed the parent's — refusing"
            )
        if classification_rank(child.data_classification) > (
            classification_rank(parent.data_classification)
        ):
            raise PlaneError(
                "child data classification exceeds the parent's — refusing"
            )
        if child.token_budget and parent.token_budget and (
            child.token_budget > parent.token_budget
        ):
            raise PlaneError("child token budget exceeds the parent's")

    def _resume_result(self, parent: Dict[str, Any]
                       ) -> Optional[Tuple[str, str]]:
        mapping = parent["result"].get("delegations", {})
        for delegation_id, entry in mapping.items():
            if not isinstance(entry, dict) or entry.get("resumed"):
                continue
            result_text = None
            if entry["status"] == "rejected":
                result_text = f"delegation refused: {entry.get('reason')}"
            elif entry["status"] == "pending":
                child = self.store.get_dispatch(entry.get("child", ""))
                if child is None:
                    result_text = "delegated subtask vanished"
                elif child["state"] == DispatchState.SUCCEEDED:
                    payload = child.get("result") or {}
                    result_text = str(payload.get("summary") or "(no result)")
                elif child["state"] == DispatchState.FAILED:
                    result_text = (
                        "delegated subtask failed: "
                        + str(child.get("error") or "unknown error")
                    )
                elif child["state"] == DispatchState.CANCELLED:
                    result_text = "delegated subtask was cancelled"
                else:
                    continue  # child still in flight — keep waiting
            if result_text is not None:
                return delegation_id, result_text
        return None

    def _try_resume(self, parent: Dict[str, Any], transport,
                    stats: Dict[str, int]) -> None:
        ready = self._resume_result(parent)
        if ready is None:
            return
        delegation_id, result_text = ready
        task_id = parent["task_id"]
        version = parent["version"]
        if not parent["resume_reserved"]:
            with self._admission_lock:
                capacity = self._capacity()
                worker = capacity.workers.get(parent["worker_id"])
                if worker is None or not capacity.available(worker):
                    return
                self.store.set_resume_reservation(task_id, version, True)
        try:
            resume = transport.call("task.resume", {
                "task_id": task_id, "attempt": parent["attempt"],
                "fence": parent["fence"], "tool_call_id": delegation_id,
                "result_text": result_text,
            })
        except Exception as exc:
            # Ambiguous outcome: retain the slot even across restart and
            # redeliver the same idempotent RPC without claiming it twice.
            self._log(f"resume of {task_id} failed: {exc}")
            return
        if not resume.ok:
            self.store.set_resume_reservation(task_id, version, False)
            self._log(f"worker refused resume of {task_id}: {resume.error}")
            return
        result = parent["result"]
        result["delegations"][delegation_id]["resumed"] = True
        self.store.transition_dispatch(
            task_id, DispatchState.RUNNING, result=result,
            expected_version=version, reason="resumed with child result",
        )
        stats["resumed"] += 1

    def _depth(self, task_id: str) -> int:
        depth = 0
        seen = set()
        current = self.store.get_dispatch(task_id)
        while current and current.get("parent_task_id"):
            if current["task_id"] in seen:
                break
            seen.add(current["task_id"])
            depth += 1
            current = self.store.get_dispatch(current["parent_task_id"])
        return depth

    def _finalize_from_receipt(self, dispatch: Dict[str, Any],
                               receipt: Dict[str, Any],
                               stats: Dict[str, int]) -> None:
        task_id = dispatch["task_id"]
        # Fencing: only a receipt matching the dispatch's current
        # (attempt, fence) may commit. A stale worker/attempt can't.
        if not receipt:
            return
        if int(receipt.get("attempt", -1)) != int(dispatch["attempt"]) or (
            int(receipt.get("fence", -1)) != int(dispatch["fence"])
        ):
            self._log(
                f"ignoring stale receipt for {task_id}"
                f" (receipt fence {receipt.get('fence')} !="
                f" {dispatch['fence']})"
            )
            return
        outcome = receipt.get("outcome")
        if outcome == "success":
            envelope = dispatch["envelope"]
            if envelope.get("role") == "coding" and not envelope.get("parent_task_id"):
                # An older worker may know the wire shape but not the role.
                # A prose-only success must not satisfy a coding dispatch.
                if not coding_verified(receipt.get("payload"),
                                       isolated=envelope["idempotency_key"].startswith(MISSION_KEY)):
                    self._handle_failure(dispatch, {
                        "failure_class": FailureClass.POLICY,
                        "error": "Worker returned no passing coding checks or deliverable",
                    }, stats)
                    return
            self.store.transition_dispatch(
                task_id, DispatchState.SUCCEEDED,
                result=receipt.get("payload") or {},
                reason="worker success",
            )
            self._record_side_effect(dispatch)
            stats["completed"] += 1
            if self.on_success is not None:
                try:
                    self.on_success(self.store.get_dispatch(task_id))
                except Exception as exc:
                    self._log(f"on_success hook for {task_id}: {exc}")
        elif outcome == "cancelled":
            self.store.transition_dispatch(
                task_id, DispatchState.CANCELLED, reason="worker cancelled",
            )
        else:
            self._handle_failure(dispatch, receipt, stats)

    #: Action classes that constitute an external side effect the ledger
    #: must record effectively-once (task-local writes are excluded).
    _SIDE_EFFECTING = frozenset({
        ActionClass.COMMUNICATE, ActionClass.PUBLISH, ActionClass.PURCHASE,
        ActionClass.ACCOUNT_CHANGE, ActionClass.DELETE,
        ActionClass.PROVISION,
    })

    def _record_side_effect(self, dispatch: Dict[str, Any]) -> None:
        """Record a completed side-effecting dispatch in the kernel's
        external-action ledger, keyed by the envelope idempotency key.

        Idempotent by construction: redelivery (a re-polled completion)
        finds the existing ledger row and does not double-effect — the
        non-negotiable effectively-once property, on the controller where
        mission truth lives, not on the replaceable worker.
        """
        envelope = dispatch["envelope"]
        classes = [
            c for c in envelope.get("action_classes", [])
            if c in self._SIDE_EFFECTING
        ]
        if not classes:
            return
        try:
            self.store.record_action(
                envelope["mission_id"],
                classes[0],
                idempotency_key=envelope["idempotency_key"],
                task_id=dispatch["task_id"],
                detail={"dispatch": dispatch["task_id"],
                        "action_classes": classes},
            )
        except KernelError as exc:
            self._log(f"ledger record for {dispatch['task_id']} failed: {exc}")

    def _handle_failure(self, dispatch: Dict[str, Any],
                        receipt: Dict[str, Any],
                        stats: Dict[str, int]) -> None:
        task_id = dispatch["task_id"]
        failure_class = receipt.get("failure_class") or FailureClass.TRANSIENT
        error = receipt.get("error", "")
        attempt = int(dispatch["attempt"])
        if failure_class == FailureClass.UNKNOWN_EXTERNAL_OUTCOME:
            self.store.transition_dispatch(
                task_id, DispatchState.NEEDS_RECONCILE,
                failure_class=failure_class, error=error,
                reason="unknown external outcome — reconcile, never retry",
            )
            return
        if failure_class in RETRYABLE and attempt < int(
            dispatch["max_attempts"]
        ):
            self.store.transition_dispatch(
                task_id, DispatchState.QUEUED, worker_id="",
                not_before=float(self.clock()) + self._backoff(attempt),
                failure_class=failure_class, error=error,
                reason=f"retry after {failure_class} failure",
            )
            stats["requeued"] += 1
            return
        self.store.transition_dispatch(
            task_id, DispatchState.FAILED, failure_class=failure_class,
            error=error, reason="terminal failure", result=receipt.get("payload") or {},
        )
        stats["failed"] += 1

    # -- heartbeats / reaping -------------------------------------------------

    def heartbeat_sweep(self) -> Dict[str, int]:
        """Poll each ACTIVE/DRAINING worker's status, record heartbeats, and
        mark unreachable workers whose deadline has passed."""
        stats = {"heartbeats": 0, "unreachable": 0}
        now = float(self.clock())
        deadline = float(self.config["heartbeat_deadline_seconds"])
        statuses: Dict[str, Dict[str, Any]] = {}
        for worker in self.registry.list():
            if worker["state"] not in (
                WorkerState.ACTIVE, WorkerState.DRAINING,
                WorkerState.UPDATING,
            ):
                continue
            status = None
            if self.worker_available(worker["worker_id"]):
                try:
                    status = self.transport(worker).call("worker.status", {})
                except Exception:
                    status = None
            if status is not None and status.ok:
                self.registry.heartbeat(
                    worker["worker_id"], status.result.get("heartbeat_seq", 0)
                )
                statuses[worker["worker_id"]] = dict(status.result or {})
                stats["heartbeats"] += 1
                continue
            last = worker.get("last_heartbeat_at")
            reference = float(last) if last else float(
                worker.get("updated_at") or now
            )
            if now - reference >= deadline:
                self._mark_unreachable(worker)
                stats["unreachable"] += 1
        self.last_sweep_statuses = statuses
        return stats

    def _mark_unreachable(self, worker: Dict[str, Any]) -> None:
        try:
            self.registry.mark_unreachable(
                worker["worker_id"], reason="heartbeat deadline exceeded"
            )
        except KernelError:
            return
        # Requeue its in-flight work (fence bumped on the next offer).
        for state in (DispatchState.OFFERING, DispatchState.RUNNING,
                      DispatchState.WAITING_CHILD):
            for dispatch in self.store.list_dispatches(
                state=state, worker_id=worker["worker_id"]
            ):
                if dispatch["envelope"]["idempotency_key"].startswith(MISSION_KEY):
                    # Polling continues against the original identity even
                    # while the registry excludes it from new placements.
                    continue
                self.store.transition_dispatch(
                    dispatch["task_id"], DispatchState.QUEUED, worker_id="",
                    not_before=float(self.clock()),
                    reason="worker unreachable — requeued",
                )
        self._log(f"worker {worker['worker_id']} marked unreachable")

    # -- cancellation ---------------------------------------------------------

    def cancel(self, task_id: str, reason: str = "operator cancel") -> bool:
        dispatch = self.store.get_dispatch(task_id)
        if dispatch is None:
            raise PlaneError(f"unknown dispatch {task_id!r}")
        if dispatch["state"] in DispatchState.TERMINAL:
            return False
        worker = self.registry.get(dispatch["worker_id"])
        if worker is not None and dispatch["state"] in (
            DispatchState.RUNNING, DispatchState.OFFERING,
            DispatchState.WAITING_CHILD,
        ):
            try:
                self._factory(worker).call("task.cancel", {
                    "task_id": task_id, "reason": reason,
                })
            except Exception as exc:
                self._log(f"worker cancel of {task_id} failed: {exc}")
        self.store.transition_dispatch(
            task_id, DispatchState.CANCELLED, reason=reason,
        )
        return True

    # -- artifact transfer (content-addressed, digest-verified both ways) -----
    #
    # Preferred path: ONE ``conch-hostctl artifact-get/put --worker`` session
    # per artifact, streamed (over the worker's shared SSH master in
    # production). Workers whose hostctl predates streaming fall back to
    # the chunked ``artifact.get``/``artifact.put`` RPCs. Pulls write
    # incrementally to a ``.part`` file and only bytes whose digest
    # verifies are renamed into place; nothing is buffered whole in memory.

    def push_artifact(self, worker: Dict[str, Any], digest: str,
                      data: bytes) -> Dict[str, Any]:
        import base64

        from .transport import ArtifactStreamUnsupported

        if hashlib.sha256(data).hexdigest() != digest:
            raise PlaneError("refusing to push data that mismatches digest")
        inner = self._factory(worker)
        if hasattr(inner, "stream_artifact_put"):
            try:
                return inner.stream_artifact_put(digest, data)
            except ArtifactStreamUnsupported:
                pass
            except Exception as exc:
                raise PlaneError(f"artifact push failed: {exc}")
        transport = self.transport(worker)
        offset = 0
        result: Dict[str, Any] = {}
        while offset < len(data) or not data:
            piece = data[offset:offset + ARTIFACT_RPC_CHUNK_BYTES]
            resp = transport.call("artifact.put", {
                "digest": digest, "offset": offset,
                "total_size": len(data),
                "data_b64": base64.b64encode(piece).decode("ascii"),
            })
            if not resp.ok:
                raise PlaneError(f"artifact push failed: {resp.error}")
            result = resp.result
            if result.get("complete"):
                break
            offset += len(piece)
            if not piece:
                break
        return result

    def pull_artifact_to(self, worker: Dict[str, Any], digest: str,
                         dest, *, max_bytes: int = ARTIFACT_PULL_MAX_BYTES,
                         cancel: Optional[threading.Event] = None) -> int:
        """Pull one artifact into the file *dest* (atomic, digest-verified,
        idempotent) and return its size. Raises PlaneError on a refusal and
        the transport's own error on a connection failure."""
        from .transport import ArtifactStreamUnsupported, TransportError

        digest = str(digest or "").strip().lower()
        if len(digest) != 64 or any(
            c not in "0123456789abcdef" for c in digest
        ):
            raise PlaneError(f"invalid artifact digest {digest!r}")
        dest = Path(dest)
        if dest.is_file():
            return dest.stat().st_size
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(
            f"{dest.name}.part-{os.getpid()}-{threading.get_ident()}"
        )
        try:
            with open(part, "wb") as sink:
                hasher = _HashingSink(sink)
                inner = self._factory(worker)
                streamed = False
                if hasattr(inner, "stream_artifact_get"):
                    try:
                        inner.stream_artifact_get(
                            digest, hasher, max_bytes=max_bytes,
                            cancel=cancel,
                        )
                        streamed = True
                    except ArtifactStreamUnsupported:
                        sink.seek(0)
                        sink.truncate()
                        hasher = _HashingSink(sink)
                    except TransportError:
                        self._note_transport_failure(worker["worker_id"])
                        raise
                    except Exception as exc:
                        raise PlaneError(f"artifact pull failed: {exc}")
                if not streamed:
                    self._pull_chunked(
                        worker, digest, hasher, max_bytes, cancel
                    )
            if hasher.hexdigest() != digest:
                raise PlaneError(
                    "pulled artifact digest mismatch — refusing the bytes"
                )
            os.replace(part, dest)
            return hasher.size
        finally:
            try:
                part.unlink()
            except OSError:
                pass

    def _pull_chunked(self, worker: Dict[str, Any], digest: str, sink,
                      max_bytes: int,
                      cancel: Optional[threading.Event]) -> None:
        import base64

        transport = self.transport(worker)
        offset = 0
        while True:
            if cancel is not None and cancel.is_set():
                raise PlaneError("artifact pull cancelled")
            resp = transport.call("artifact.get", {
                "digest": digest, "offset": offset,
                "length": ARTIFACT_RPC_CHUNK_BYTES,
            })
            if not resp.ok:
                raise PlaneError(f"artifact pull failed: {resp.error}")
            piece = base64.b64decode(resp.result["data_b64"])
            offset += len(piece)
            if offset > max_bytes:
                raise PlaneError(
                    f"artifact exceeds the {max_bytes}-byte bound"
                )
            sink.write(piece)
            if resp.result.get("eof") or not piece:
                break

    def pull_artifact(self, worker: Dict[str, Any],
                      digest: str) -> bytes:
        """Compatibility wrapper: pull via a temp file, return the bytes."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "artifact"
            self.pull_artifact_to(worker, digest, target)
            return target.read_bytes()

    # -- one full pass --------------------------------------------------------

    def tick(self) -> Dict[str, Any]:
        scheduled = self.schedule_once()
        polled = self.poll_once()
        return {"scheduled": len(scheduled), **polled}


class _HashingSink:
    """File-like writer that hashes and counts what passes through."""

    def __init__(self, sink):
        self._sink = sink
        self._hash = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self._hash.update(data)
        self.size += len(data)
        return self._sink.write(data)

    def hexdigest(self) -> str:
        return self._hash.hexdigest()
