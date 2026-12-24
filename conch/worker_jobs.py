"""One session's fan-out scheduler. Waiting dependencies never occupy workers."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from . import subagent_activity
from .ebrake import AgentsCancelled, PauseController, checkpoint


@dataclass(eq=False)
class Job:
    spec: dict
    envelope: dict
    id: str = ""
    status: str = "queued"
    activity: str = "waiting for capacity"
    result: dict = field(default_factory=dict)
    cancel: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    started: float = field(default_factory=time.monotonic)
    ended: float = 0.0
    failure: Exception | None = None
    messages: list[str] = field(default_factory=list)
    integrated: bool = False

    @property
    def dependencies(self):
        return self.spec.get("depends_on", [])

    def describe(self):
        return dict(id=self.id, name=self.spec.get("name", ""), task=self.spec["task"],
                    model=self.spec["choice"].label, mode=self.spec.get("mode", "explore"),
                    status=self.status, activity=self.activity, depends_on=self.dependencies,
                    seconds=round((self.ended or time.monotonic()) - self.started, 2),
                    integrated=self.integrated)

    def inspect(self):
        result = {k: v for k, v in self.result.items() if k != "patch"}
        return json.dumps({**result, **self.describe(),
                           "ownership": self.spec.get("files", []),
                           "sent": len(self.messages)}, ensure_ascii=False, indent=2)


def mailbox_reader(directory):
    """One writer publishes numbered messages by rename, one worker consumes."""
    path = Path(directory)
    seen = 0

    def take():
        nonlocal seen
        batch = []
        while True:
            try:
                batch.append((path / str(seen)).read_text(encoding="utf-8"))
            except FileNotFoundError:
                return batch
            seen += 1
            take.seen = seen

    take.seen = 0
    return take


class JobBoard:
    """Async and blocking fan-outs share capacity, cancellation and ownership."""

    def __init__(self, run, capacity):
        self._run = run
        self._capacity = capacity
        self._pool = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="conch-job")
        self._jobs: dict[str, Job] = {}
        self._next = 1
        self._lock = threading.Condition()
        self._closed = False
        self._limit = capacity
        self._active = 0

    def get(self, job_id):
        with self._lock:
            if job_id not in self._jobs:
                raise ValueError(f"no such worker: {job_id}")
            return self._jobs[job_id]

    def snapshot(self):
        with self._lock:
            return [job.describe() for job in reversed(self._jobs.values())]

    def review_jobs(self):
        """Stable object references for review, not model-supplied patch text."""
        with self._lock:
            return [job for job in reversed(self._jobs.values())
                    if job.done.is_set() and job.spec.get("mode") == "coding"]

    def submit(self, jobs, limit):
        with self._lock:
            if self._closed:
                raise ValueError("worker session has closed")
            active = [j for j in self._jobs.values() if not j.done.is_set()]
            if len(active) + len(jobs) > self._capacity:
                raise ValueError(f"at most {self._capacity} pending or running jobs; wait for a result")
            for job in jobs:
                for dep in job.dependencies:
                    self.get(dep)  # dependencies can only point backward to an existing ID
                if job.spec.get("files"):
                    from .coding import overlaps
                    for other in active:
                        if overlaps(job.spec["files"], other.spec.get("files", [])):
                            raise ValueError(f"overlapping file ownership: {other.id or other.spec['task']}")
                active.append(job)
            self._limit = min(self._capacity, limit)
            for job in jobs:
                job.id = f"j{self._next}"
                self._next += 1
                self._jobs[job.id] = job
            # Retain recent evidence and every live prerequisite, not an
            # unbounded collection of patches and model configuration snapshots.
            protected = {dep for job in active for dep in job.dependencies}
            for key in list(self._jobs) if len(self._jobs) > 64 else ():
                if len(self._jobs) <= 64:
                    break
                if self._jobs[key].done.is_set() and key not in protected:
                    del self._jobs[key]
            self._dispatch()

    def _dispatch(self):
        for job in self._jobs.values():
            if job.status != "queued":
                continue
            if job.cancel.is_set():
                self._finish(job, "cancelled", {"error": "cancelled"})
                continue
            deps = [self._jobs[key] for key in job.dependencies]
            if not all(d.done.is_set() for d in deps):
                job.activity = "waiting for " + ", ".join(job.dependencies)
                continue
            failed = next((d for d in deps if not d.result.get("ok")), None)
            if failed:
                self._finish(job, "blocked", {"error": f"dependency {failed.id} {failed.status}"})
                continue
            if self._active >= self._limit:
                continue
            if deps:
                context = "\n".join(f"{d.id}: {d.result.get('summary', '')[:4000]}" for d in deps)
                job.envelope["context"] += "\n\nPrerequisite results (reference only):\n" + context
            job.status = "running"
            job.activity = "starting worker"
            self._active += 1
            self._pool.submit(self._execute, job)

    def _finish(self, job, status, result):
        job.result = result
        job.status = status
        job.activity = str(result.get("error") or status)[:160]
        job.ended = time.monotonic()
        job.done.set()
        self._lock.notify_all()

    def _execute(self, job):
        token = subagent_activity.start("fan-out", job.spec["task"], job.spec["choice"].label)
        result = {"error": "worker interrupted"}
        try:
            with tempfile.TemporaryDirectory(prefix="conch-mail-") as directory:
                with self._lock:
                    job.envelope["mailbox"] = directory
                    for index, message in enumerate(job.messages):
                        self._publish(directory, index, message)
                try:
                    if not job.cancel.is_set():
                        result = self._run(job)
                finally:
                    with self._lock:
                        job.envelope.pop("mailbox", None)
        except AgentsCancelled:
            job.cancel.set()
        except Exception as exc:
            job.failure = exc
            result = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            status = result.get("status") or ("finished" if result.get("ok") else "failed")
            if job.cancel.is_set():
                status = "cancelled"
                result.update(ok=False, status=status, error="cancelled")
            try:
                subagent_activity.finish(token, status, result.get("error") or result.get("summary", ""))
            finally:
                with self._lock:
                    self._active -= 1
                    self._finish(job, status, result)
                    self._dispatch()

    @staticmethod
    def _publish(directory, index, message):
        path = Path(directory)
        temporary = path / "pending"
        temporary.write_text(message, encoding="utf-8")
        os.replace(temporary, path / str(index))

    def send(self, job, message):
        with self._lock:
            if job.done.is_set() or job.cancel.is_set():
                raise ValueError("worker has stopped; resume with a message instead")
            if not message.strip() or len(message) > 16000 or len(job.messages) >= 64:
                raise ValueError("send 1–16000 characters, up to 64 messages per worker")
            directory = job.envelope.get("mailbox")
            if directory:
                self._publish(directory, len(job.messages), message)
            job.messages.append(message)

    def wait(self, jobs, cancelled, timeout=None, first=False):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                done = [job for job in jobs if job.done.is_set()]
                if (first and done) or len(done) == len(jobs):
                    return done
                remaining = PauseController.POLL_SECONDS
                if deadline is not None:
                    remaining = min(remaining, deadline - time.monotonic())
                    if remaining <= 0:
                        return done
                self._lock.wait(remaining)
            # Never park a paused caller holding the board or inference lock.
            checkpoint(cancelled=(cancelled,))

    def cancel(self, job=None):
        with self._lock:
            for target in ([job] if job else self._jobs.values()):
                if not target.done.is_set():
                    target.cancel.set()
            self._dispatch()

    def close(self):
        with self._lock:
            self._closed = True
            self.cancel()
        self._pool.shutdown(wait=True)
