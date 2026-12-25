"""The supervised ``conch-edge`` daemon: one kernel, one owner, no shells.

Responsibilities:

- **Exclusive ownership** of the kernel database: an OS-level ``flock`` on
  ``<kernel>/daemon.lock`` plus a monotonically increasing controller epoch
  adopted at start, so a superseded (zombie) daemon can never write again
  even if it still holds file handles.
- **Scheduler-driven session firing**: each tick claims due timers, fires
  them (exactly-once ledger effects), runs event sources (Capitol
  supervision, channel intake) ahead of the session slot so event wakes
  execute the same tick, runs at most one ready mission session, delivers
  the outbox, and periodically reconciles leases and expires approvals.
- **Channel intake hosting** (:mod:`conch.kernel.intake`): with
  ``remote_enabled`` set (and ``remote_host`` not ``shell``), the daemon
  polls Matrix/Slack/SMS/email under the kernel ``channel_intake`` lease and
  answers inbound messages 24/7 with full agent turns — no interactive
  shell required, every remote-safety invariant unchanged.
- **Graceful SIGTERM/SIGINT**: stop accepting work, finish the in-flight
  kernel transaction, release the intake lease, close the store, remove
  the socket, release the lock.
- **A permission-protected control socket** (0700 dir, 0600 socket)
  speaking the tiny versioned JSON protocol in :mod:`conch.kernel.control`;
  the shell attaches through it while the daemon runs.

``conch-controller`` (later phases) reuses this exact machinery with a
different mission surface, which is why nothing here is edge-specific
beyond naming and defaults.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import socket
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .control import (
    CONTROL_PROTOCOL_VERSION,
    MAX_CONTROL_LINE_BYTES,
    control_socket_path,
    ensure_runtime_dir,
)
from .engine import MissionEngine
from .migrate import migrate_tasks_json
from .model import (
    ApprovalError,
    KernelError,
    MissionKind,
    MissionState,
    StaleGenerationError,
)
from .store import MissionStore, default_kernel_dir, default_state_dir

DAEMON_LOG_MAX_BYTES = 1024 * 1024

#: Inbox/outbox projection retention (config ``kernel_retention_days``;
#: 0 disables). Journal events are never pruned. See
#: MissionStore.apply_retention for the safety argument.
DEFAULT_RETENTION_DAYS = 90
#: Retention runs on the first tick and then once per this many ticks.
RETENTION_EVERY_TICKS = 3600


class DaemonAlreadyRunning(KernelError):
    """Another daemon holds the kernel lock."""


class JournalVerificationFailed(KernelError):
    """The mission journal's hash chain did not verify at startup."""

    def __init__(self, detail: str, *, kernel_path: Path):
        super().__init__(detail)
        self.detail = detail
        self.kernel_path = Path(kernel_path)

    def operator_message(self) -> str:
        return (
            "conch-edge: refusing to start — the mission journal failed"
            " verification.\n"
            f"  {self.detail}\n"
            f"  kernel: {self.kernel_path}\n"
            "  The journal is append-only and hash-chained, so a mismatch"
            " means the database was changed outside the kernel or is"
            " damaged. Nothing was modified. To recover, stop here and"
            " restore your own backup copy of the kernel database, or move"
            " the file aside to start with an empty kernel (missions and"
            " history in it will no longer be visible)."
        )


class _KernelLock:
    """Exclusive, advisory, crash-released OS lock on the kernel dir."""

    def __init__(self, kernel_dir: Path):
        self.path = Path(kernel_dir) / "daemon.lock"
        self._handle = None

    def acquire(self, holder: str) -> None:
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise DaemonAlreadyRunning(
                    f"another conch-edge daemon holds {self.path} — two"
                    " daemons can never share one kernel database"
                )
            raise
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()} {holder}\n")
        handle.flush()
        self._handle = handle
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def release(self) -> None:
        if self._handle is not None:
            import fcntl

            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            self._handle.close()
            self._handle = None


class EdgeDaemon:
    """Headless supervisor owning one mission kernel."""

    def __init__(self, config: dict, *,
                 kernel_dir: Optional[Path] = None,
                 state_dir: Optional[Path] = None,
                 socket_path: Optional[Path] = None,
                 clock: Callable[[], float] = time.time,
                 tick_seconds: float = 1.0,
                 session_factory: Optional[Callable] = None,
                 notifier: Optional[Callable] = None,
                 intake_loop_factory: Optional[Callable] = None):
        self.config = config or {}
        self.state_dir = Path(state_dir) if state_dir else (
            default_state_dir()
        )
        self.kernel_dir = Path(kernel_dir) if kernel_dir else (
            default_kernel_dir()
        )
        self._socket_path = Path(socket_path) if socket_path else None
        self.clock = clock
        self.tick_seconds = float(tick_seconds)
        self.holder = f"edge-{socket.gethostname()}-{os.getpid()}"
        self._session_factory = session_factory
        self._notifier = notifier
        self._intake_loop_factory = intake_loop_factory
        self._lock = _KernelLock(self.kernel_dir)
        self.store: Optional[MissionStore] = None
        self.engine: Optional[MissionEngine] = None
        self.intake = None
        self._services: Optional[list] = None
        self.epoch = 0
        self._stop = threading.Event()
        self._server: Optional[socket.socket] = None
        self._server_thread: Optional[threading.Thread] = None
        # The path actually bound by _start_socket_server: shutdown removes
        # exactly that file, never whatever the environment resolves to at
        # exit time (a process whose XDG_* changed must not unlink another
        # daemon's socket).
        self._bound_socket_path: Optional[Path] = None
        self._started_at = 0.0
        self._tick_count = 0
        self._log_lock = threading.Lock()
        # Report of the startup journal verification (see start()).
        self.journal_verification: Optional[Dict[str, Any]] = None
        # Credential hot reload: (mtime_ns, size) of ~/.config/conch/env
        # as of the last load, so every tick can notice a rotation with
        # one stat() and re-read the file (no restart to hunt for).
        self._env_file_signature: Optional[tuple] = self._env_file_stat()
        self._reload_requested = threading.Event()

    # -- logging (never secrets) ----------------------------------------------

    @property
    def log_path(self) -> Path:
        return self.kernel_dir / "daemon.log"

    def log(self, line: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        text = f"[{stamp}] {line}\n"
        with self._log_lock:
            try:
                self.kernel_dir.mkdir(parents=True, exist_ok=True)
                if (self.log_path.exists()
                        and self.log_path.stat().st_size > DAEMON_LOG_MAX_BYTES):
                    tail = self.log_path.read_bytes()[-65536:]
                    self.log_path.write_bytes(
                        b"[log rotated]\n" + tail
                    )
                with open(self.log_path, "a") as handle:
                    handle.write(text)
            except OSError:
                pass

    # -- lifecycle -------------------------------------------------------------

    def start(self) -> None:
        """Acquire the lock, open the kernel, adopt the epoch, migrate,
        reconcile, and bring up the control socket."""
        self._lock.acquire(self.holder)
        try:
            self.store = MissionStore(
                self.kernel_dir / "kernel.db", clock=self.clock
            )
            self._verify_journal_or_refuse()
            self.epoch = self.store.adopt_epoch()
            # Real mission sessions go through the startup model check
            # (fallback_models or fail closed, logged) before each run;
            # an injected factory (tests, embedders) is used as given.
            session_factory = self._session_factory
            if session_factory is None:
                from .engine import checked_session_factory

                session_factory = checked_session_factory(self.config, log=self.log)
            self.engine = MissionEngine(
                self.store, self.config, holder=self.holder,
                session_factory=session_factory,
                kernel_dir=self.kernel_dir, log=self.log,
            )
            report = migrate_tasks_json(
                self.engine, state_dir=self.state_dir, log=self.log
            )
            if report["migrated"]:
                self.log(
                    f"migrated {report['migrated']} legacy scheduled task(s)"
                    f" into the kernel (backup: {report['backup']})"
                )
            reconciled = self.store.reconcile(self.holder)
            if reconciled["sessions_abandoned"]:
                self.log(
                    f"recovered {reconciled['sessions_abandoned']}"
                    " abandoned session(s) from a previous run"
                )
            from .intake import ChannelIntake

            self.intake = ChannelIntake(
                self.store, self.engine, self.config, self.holder,
                log=self.log, clock=self.clock,
                loop_factory=self._intake_loop_factory,
            )
            if self.intake.enabled():
                self.log(
                    "channel intake: hosted by this daemon"
                    " (remote_host=daemon)"
                )
            self._start_socket_server()
            self._started_at = float(self.clock())
            self.log(
                f"daemon started: holder={self.holder} epoch={self.epoch}"
                f" kernel={self.kernel_dir / 'kernel.db'}"
            )
        except BaseException:
            self.shutdown()
            raise

    def _verify_journal_or_refuse(self) -> None:
        """Startup gate: verify the event hash chains before adopting the
        epoch or executing anything. A tampered or damaged journal must not
        be built upon — refusing to start is the only safe answer, and the
        operator gets the exact failing position.

        Incremental: events after the verified-through checkpoint are
        recomputed and the checkpoint itself is re-anchored (see
        MissionStore.verify_chain_incremental), so start-up cost tracks
        new events, not journal size. ``conch mission verify`` (the
        ``mission.verify`` op) still recomputes every hash on demand."""
        try:
            report = self.store.verify_journal(incremental=True)
        except KernelError as exc:
            self.log(f"journal verification FAILED: {exc}")
            raise JournalVerificationFailed(
                str(exc), kernel_path=self.kernel_dir / "kernel.db"
            ) from exc
        self.journal_verification = report
        self.log(
            f"journal verified: {report['events_verified']} event(s) across"
            f" {report['missions']} mission(s) in {report['seconds']:.3f}s"
            + (
                f" (incremental from seq {report['from_seq']})"
                if report.get("from_seq") else ""
            )
        )

    def startup_model_check(self) -> str:
        """Probe the configured model once at start and log the outcome.

        Never fatal: a model that is down at boot parks missions (the
        per-session check plus the engine's error backoff) rather than
        crash-looping the daemon under launchd/systemd. Works on a copy of
        the config so a fallback used here never becomes the daemon's
        default — every session re-checks the configured model first.
        """
        from ..bootstrap import StartupError
        from ..modelcheck import ensure_working_model

        resolved = dict(self.config)
        try:
            outcome = ensure_working_model(
                resolved, interactive=False, announce=self.log, discover=True,
            )
        except StartupError as exc:
            summary = (
                "model check FAILED — mission sessions will park with backoff"
                f" until a configured or fallback model answers: {exc}"
            )
            self.log(summary)
            return summary
        if not outcome.checked:
            summary = "model check off (model_check=off): sessions run unverified"
        elif outcome.via_fallback:
            summary = (
                f"model check: configured model unavailable; fallback_models"
                f" entry {outcome.label} answers"
            )
        else:
            elapsed = outcome.result.elapsed if outcome.result is not None else 0.0
            summary = f"model check: {outcome.label} ok ({elapsed:.1f}s)"
        self.log(summary)
        return summary

    def shutdown(self) -> None:
        self._stop.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        if self._server_thread is not None:
            self._server_thread.join(timeout=5)
            self._server_thread = None
        socket_path = self._bound_socket_path
        if socket_path is not None:
            try:
                if socket_path.exists():
                    socket_path.unlink()
            except OSError:
                pass
            self._bound_socket_path = None
        if self.intake is not None and self.store is not None:
            self.intake.release()
            self.intake = None
        if self.store is not None:
            self.store.close()
            self.store = None
        self._lock.release()
        self.log("daemon stopped")

    def request_stop(self) -> None:
        self._stop.set()

    def install_signal_handlers(self) -> None:
        def handle(signum, frame):
            self.log(f"signal {signum} received — shutting down gracefully")
            self._stop.set()

        def reload(signum, frame):
            # SIGHUP = "re-read your credentials" (conch keys set/rotate
            # send it when the control socket cannot). Handled on the
            # tick thread, never inside the handler.
            self._reload_requested.set()

        signal.signal(signal.SIGTERM, handle)
        signal.signal(signal.SIGINT, handle)
        if hasattr(signal, "SIGHUP"):
            signal.signal(signal.SIGHUP, reload)

    # -- credential hot reload --------------------------------------------------

    @staticmethod
    def _env_file_stat() -> Optional[tuple]:
        from ..config import get_env_file_path

        try:
            info = os.stat(get_env_file_path())
        except OSError:
            return None
        return (info.st_mtime_ns, info.st_size)

    def reload_credentials(self, reason: str = "requested") -> Dict[str, Any]:
        """Re-read ~/.config/conch/env now; log and return the names whose
        effective value changed (fingerprints only — never values). Every
        consumer in this process reads keys from the environment at call
        time, so a changed provider key, Capitol bearer, status token, or
        MCP ``${VAR}`` is live from the next session/tick."""
        from ..config import key_fingerprint, reload_env_file

        self._reload_requested.clear()
        self._env_file_signature = self._env_file_stat()
        changed = reload_env_file()
        report = {
            name: key_fingerprint(os.environ.get(name, "")) for name in changed
        }
        if changed:
            self.log(
                f"credentials reloaded ({reason}): "
                + ", ".join(f"{name} {fp}" for name, fp in report.items())
            )
        else:
            self.log(f"credentials reload ({reason}): no change")
        return {"changed": report}

    def _maybe_reload_credentials(self) -> None:
        if self._reload_requested.is_set():
            self.reload_credentials("SIGHUP")
            return
        signature = self._env_file_stat()
        if signature != self._env_file_signature:
            self._env_file_signature = signature
            self.reload_credentials("env file changed")

    def credential_status(self, names) -> Dict[str, Any]:
        """What this daemon process sees for *names*: presence,
        fingerprint, and whether the value came from the env file or the
        inherited process environment — for ``conch keys check``'s daemon
        column. Values never leave the process."""
        from .. import __version__
        from ..config import env_load_state, get_env_file_path, key_fingerprint

        from_file = env_load_state()["from_file"]
        keys: Dict[str, Any] = {}
        for name in names or []:
            name = str(name)
            value = os.environ.get(name, "")
            keys[name] = {
                "present": bool(value.strip()),
                "fingerprint": key_fingerprint(value) if value.strip() else "",
                "source": (
                    "env file" if value and from_file.get(name) == value
                    else ("process env" if value.strip() else "")
                ),
            }
        try:
            from ..keys.identity import install_identity

            identity = install_identity()
        except Exception as exc:  # identity is advisory
            identity = {"error": f"{type(exc).__name__}: {exc}"}
        return {
            "pid": os.getpid(),
            "version": __version__,
            "started_at": self._started_at,
            "env_file": get_env_file_path(),
            "identity": identity,
            "keys": keys,
        }

    def run_forever(self) -> None:
        while not self._stop.is_set():
            started = time.time()
            try:
                self.tick()
            except Exception as exc:
                self.log(f"tick error: {type(exc).__name__}: {exc}")
            elapsed = time.time() - started
            self._stop.wait(max(0.05, self.tick_seconds - elapsed))
        self.shutdown()

    # -- the tick ----------------------------------------------------------------

    def tick(self) -> Dict[str, int]:
        """One supervision pass. Every step is crash-safe: timers are
        exactly-once ledger effects, sessions are lease-guarded, and outbox
        delivery is at-least-once with dedupe keys.

        Event sources (due timers, Capitol supervision, channel intake) run
        *before* the session slot so a mission woken by an event observed
        this tick runs its session in this same tick — immediate wakes,
        never a wait for the next cadence timer.
        """
        if self.store is None or self.engine is None:
            raise KernelError("daemon is not started")
        stats = {"fired": 0, "sessions": 0, "delivered": 0}
        self._maybe_reload_credentials()
        for claim in self.store.claim_due_timers(
            self.holder, lease_seconds=120.0
        ):
            if self._stop.is_set():
                break
            try:
                result = self.store.fire_timer(
                    claim["timer_id"], claim["generation"],
                    holder=self.holder,
                )
                stats["fired"] += 1
                if result["fires"]:
                    self.log(
                        f"timer {claim['mission_id']}:{claim['logical_key']}"
                        f" fired x{len(result['fires'])}"
                    )
            except StaleGenerationError:
                continue  # another pass already advanced it
        for service in self._plugin_services():
            try:
                service.tick(stats)
            except Exception as exc:
                self.log(f"Service {type(service).__name__} failed: {type(exc).__name__}")
        if not self._stop.is_set() and self.intake is not None:
            try:
                handled = self.intake.tick()
            except Exception as exc:
                handled = 0
                self.log(
                    f"channel intake error: {type(exc).__name__}: {exc}"
                )
            if handled:
                stats["intake"] = handled
        if not self._stop.is_set():
            for result in self.engine.run_ready_sessions(limit=1):
                stats["sessions"] += 1
                self.log(
                    f"session {result.get('session_id', '?')} for"
                    f" {result['mission_id']}: {result['outcome']}"
                    + (f" ({result['error']})" if result.get("error") else "")
                )
        stats["delivered"] = self.deliver_outbox()
        self._tick_count += 1
        if self._tick_count % 60 == 0:
            self.store.reconcile(self.holder)
            self.store.expire_approvals()
        if self._tick_count % RETENTION_EVERY_TICKS == 1:
            self._apply_retention()
        return stats

    def retention_days(self) -> int:
        """Inbox/outbox retention horizon in days; 0 disables pruning.
        Never shorter than the compile-suggestion window, which mines
        browser events from the inbox."""
        from ..config import get_int
        from .patterns import parse_window_days

        days = get_int(
            self.config, "kernel_retention_days", DEFAULT_RETENTION_DAYS
        )
        if days <= 0:
            return 0
        return max(days, parse_window_days(self.config))

    def _apply_retention(self) -> Dict[str, int]:
        days = self.retention_days()
        if not days or self.store is None:
            return {"inbox_pruned": 0, "outbox_pruned": 0}
        try:
            result = self.store.apply_retention(days * 86400.0)
        except Exception as exc:
            self.log(f"retention pass failed: {type(exc).__name__}: {exc}")
            return {"inbox_pruned": 0, "outbox_pruned": 0}
        if result["inbox_pruned"] or result["outbox_pruned"]:
            self.log(
                f"retention: pruned {result['inbox_pruned']} inbox and"
                f" {result['outbox_pruned']} outbox row(s) older than"
                f" {days} day(s) (journal events kept)"
            )
        return result

    # -- product daemon services (plugin seam) ----------------------------------

    def _plugin_services(self) -> list:
        """Product supervision passes (Capitol run supervision, ...)
        registered through the daemon-service seam. Each service owns
        its config gate, cadence, and error handling: unconfigured
        installs never import an adapter, and a failing pass degrades
        its product, never the daemon. The kernel never imports the
        products — they register against conch.plugins."""
        from ..plugins import daemon_service_factories, load_builtin_plugins

        load_builtin_plugins()
        factories = daemon_service_factories()
        if self._services is None or self._service_factories != factories:
            self._service_factories = factories
            from .folderwatch import FolderWatchService

            self._services = [
                # Kernel-owned generic services first: folder watches
                # resolve their product handlers through the plugin
                # registry, so the kernel still never imports a product.
                FolderWatchService(
                    self.engine, self.store, self.config,
                    log=self.log, clock=self.clock,
                ),
            ]
            for factory in factories:
                try:
                    self._services.append(factory(
                        self.store, self.config, log=self.log, clock=self.clock,
                    ))
                except Exception as exc:
                    self.log(f"Plugin service unavailable: {type(exc).__name__}")
        return self._services

    # -- outbox delivery ---------------------------------------------------------

    def _notify(self, payload: Dict[str, Any]):
        """Deliver one channel notification. Returns (ok, transport, error).

        With no channel configured the notification is delivered to the
        daemon log — a real, queryable delivery record. Configuring a
        channel (Matrix/Slack/SMS/email) upgrades the same path to a live
        channel without any mission changes. With ``notify_push = ntfy``
        routed, every outbox notification (digests, approval requests,
        mission milestones) is ALSO pushed — best-effort, and when no
        conversation channel is configured a successful push counts as
        the delivery (transport ``ntfy``).
        """
        if self._notifier is not None:
            return self._notifier(payload)
        text = str(payload.get("text") or "")
        channel = str(payload.get("channel") or "")
        from ..channels import ChannelManager

        manager = ChannelManager(self.config)
        if payload.get("approval_id"):
            target = manager.get(channel)
            if not target or not target.sender_allowed(payload["sender"]):
                return False, "", "approval destination unavailable or not allowlisted"
            ok, detail = manager.notify(text, channel=channel, thread_id=payload["thread_id"])
            return ok, channel if ok else "", "" if ok else str(detail)
        target = channel or (self.config.get("notify_channel") or "")
        pushed, _push_detail = manager.push_interrupt(
            text, title=str(payload.get("title") or "conch"),
        )
        if not manager.configured() or not manager.get(target or ""):
            if target and manager.get(target) is None and manager.configured():
                pass  # named channel missing; fall through to log delivery
            if pushed:
                return True, "ntfy", ""
            self.log(f"notify (no channel configured):\n{text}")
            return True, "log", ""
        ok, detail = manager.notify(text, channel=target)
        if ok:
            transport = target or "default"
            return True, transport + ("+ntfy" if pushed else ""), ""
        if pushed:
            # The conversation channel failed but the interrupt landed:
            # record the real transport; the channel will heal on retry
            # of future notifications.
            return True, "ntfy", ""
        return False, "", str(detail)

    def deliver_outbox(self, limit: int = 8) -> int:
        delivered = 0
        for item in self.store.claim_deliverable_outbox(limit=limit):
            if item["kind"] != "channel_notify":
                self.store.mark_outbox_failed(
                    item["outbox_id"],
                    f"unknown outbox kind {item['kind']!r}", permanent=True,
                )
                self.log(
                    f"outbox #{item['outbox_id']}: unknown kind"
                    f" {item['kind']!r} — parked as failed"
                )
                continue
            try:
                payload = json.loads(item["payload"])
            except ValueError:
                self.store.mark_outbox_failed(
                    item["outbox_id"], "malformed payload", permanent=True
                )
                continue
            if payload.get("approval_id"):
                request = self.store.get_approval(payload["approval_id"])
                if (not request or request["status"] != "pending"
                        or request["expires_at"] <= self.store.clock()):
                    self.store.mark_outbox_failed(item["outbox_id"], "approval closed", permanent=True)
                    continue
                mission = self.store.get_mission(request["mission_id"])
                if mission["status"] != MissionState.WAITING_APPROVAL or mission["stop_requested"]:
                    self.store.mark_outbox_failed(item["outbox_id"], "mission not awaiting approval",
                                                  permanent=mission["status"] in MissionState.TERMINAL)
                    continue
            try:
                ok, transport, error = self._notify(payload)
            except Exception as exc:
                ok, transport, error = False, "", f"{type(exc).__name__}: {exc}"
            if ok:
                if self.store.mark_outbox_delivered(
                    item["outbox_id"], transport
                ):
                    delivered += 1
                    self.log(
                        f"outbox #{item['outbox_id']} delivered via"
                        f" {transport} (dedupe {item['dedupe_key']})"
                    )
            else:
                self.store.mark_outbox_failed(item["outbox_id"], error)
                self.log(
                    f"outbox #{item['outbox_id']} delivery failed: {error}"
                    " (will retry with backoff)"
                )
        return delivered

    # -- control socket ------------------------------------------------------------

    @property
    def socket_path(self) -> Path:
        if self._socket_path is not None:
            return self._socket_path
        return control_socket_path()

    def _start_socket_server(self) -> None:
        path = self.socket_path
        if self._socket_path is None:
            ensure_runtime_dir()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(path.parent, 0o700)
        # We hold the exclusive kernel lock: any existing socket file is a
        # leftover from a dead daemon.
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        self._bound_socket_path = path
        os.chmod(path, 0o600)
        server.listen(8)
        server.settimeout(0.5)
        self._server = server
        self._server_thread = threading.Thread(
            target=self._serve_loop, name="conch-edge-control", daemon=True
        )
        self._server_thread.start()

    def _serve_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(10.0)
                self._serve_one(conn)
            except Exception as exc:
                self.log(f"control error: {type(exc).__name__}: {exc}")
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _serve_one(self, conn: socket.socket) -> None:
        chunks = []
        total = 0
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > MAX_CONTROL_LINE_BYTES:
                self._respond(conn, ok=False, error="request too large")
                return
            if chunk.endswith(b"\n"):
                break
        raw = b"".join(chunks)
        if not raw.strip():
            return
        try:
            request = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._respond(conn, ok=False, error="malformed request")
            return
        if not isinstance(request, dict) or request.get("v") != (
            CONTROL_PROTOCOL_VERSION
        ):
            self._respond(conn, ok=False, error=(
                f"unsupported control protocol version"
                f" {request.get('v') if isinstance(request, dict) else '?'!r}"
                f" (supported: {CONTROL_PROTOCOL_VERSION})"
            ))
            return
        op = str(request.get("op") or "")
        args = request.get("args") or {}
        if not isinstance(args, dict):
            self._respond(conn, ok=False, error="args must be an object")
            return
        try:
            result = self._dispatch(op, args)
        except (KernelError, ApprovalError) as exc:
            self._respond(conn, ok=False, error=str(exc))
            return
        except Exception as exc:
            self._respond(
                conn, ok=False, error=f"{type(exc).__name__}: {exc}"
            )
            return
        self._respond(conn, ok=True, result=result)

    @staticmethod
    def _respond(conn: socket.socket, *, ok: bool, result: Any = None,
                 error: str = "") -> None:
        body: Dict[str, Any] = {"v": CONTROL_PROTOCOL_VERSION, "ok": ok}
        if ok:
            body["result"] = result
        else:
            body["error"] = error
        try:
            conn.sendall((json.dumps(body) + "\n").encode("utf-8"))
        except OSError:
            pass

    # -- control operations ---------------------------------------------------------

    def _dispatch(self, op: str, args: Dict[str, Any]) -> Any:
        from .views import (
            approval_entries,
            mission_detail,
            mission_summary,
            schedule_entries,
        )
        if op == "status":
            from .intake import INTAKE_LEASE_KIND, INTAKE_LEASE_RESOURCE

            missions = self.store.list_missions()
            by_status: Dict[str, int] = {}
            for mission in missions:
                by_status[mission["status"]] = (
                    by_status.get(mission["status"], 0) + 1
                )
            intake_lease = self.store.get_lease(
                INTAKE_LEASE_KIND, INTAKE_LEASE_RESOURCE
            )
            return {
                "protocol": CONTROL_PROTOCOL_VERSION,
                "holder": self.holder,
                "epoch": self.epoch,
                "uptime_seconds": max(
                    0.0, float(self.clock()) - self._started_at
                ),
                "missions": by_status,
                "pending_approvals": len(self.store.pending_approvals()),
                "pending_outbox": self.store.count_outbox(status="pending"),
                "kernel": str(self.kernel_dir / "kernel.db"),
                "events": self.store.event_count(),
                "journal_verification": self.journal_verification,
                "channel_intake": (
                    {
                        "holder": intake_lease["holder"],
                        "expires_at": float(intake_lease["expires_at"]),
                    }
                    if intake_lease else None
                ),
            }
        if op == "missions.list":
            return [
                mission_summary(self.store, mission)
                for mission in self.store.list_missions()
            ]
        if op == "mission.get":
            mission_id = str(args.get("mission_id") or "")
            mission = self.store.get_mission(mission_id)
            if mission is None:
                raise KernelError(f"unknown mission {mission_id!r}")
            return mission_detail(self.store, mission)
        if op == "mission.new":
            spec = args.get("spec")
            if not isinstance(spec, dict):
                raise KernelError("mission.new needs a spec object")
            mission_id = self.engine.create_mission(
                spec, activate=bool(args.get("activate", True))
            )
            return {"mission_id": mission_id}
        if op == "mission.pause":
            self.engine.pause_mission(str(args.get("mission_id") or ""))
            return {"ok": True}
        if op == "mission.resume":
            self.engine.resume_mission(str(args.get("mission_id") or ""))
            return {"ok": True}
        if op == "mission.resolve":
            self.engine.resolve_action(str(args.get("mission_id") or ""),
                                       str(args.get("action_id") or ""), str(args.get("status") or ""))
            return {"ok": True}
        if op == "mission.abort":
            self.engine.abort_mission(str(args.get("mission_id") or ""))
            return {"ok": True}
        if op == "mission.verify":
            # Read-only; raises KernelError (reported to the caller) on
            # any chain break, exactly like the startup gate.
            return self.store.verify_journal(full=bool(args.get("full")))
        if op == "mission.input":
            result = self.engine.provide_input(
                str(args.get("mission_id") or ""),
                str(args.get("text") or ""),
                source=str(args.get("source") or "local"),
            )
            return {"ok": True, "woken": result["woken"]}
        if op == "event.post":
            payload = args.get("payload")
            if not isinstance(payload, dict):
                raise KernelError("event.post needs a payload object")
            return self.engine.deliver_event(
                str(args.get("source") or "control"),
                str(args.get("key") or ""),
                payload,
                str(args.get("mission_id") or ""),
                wake=bool(args.get("wake", True)),
            )
        if op == "intake.acquire":
            # A shell-hosted remote loop (remote_host=shell) takes the same
            # channel-intake lease this daemon's own intake uses, so exactly
            # one consumer polls even when process configs disagree.
            from .intake import INTAKE_LEASE_KIND, INTAKE_LEASE_RESOURCE

            holder = str(args.get("holder") or "").strip()
            if not holder:
                raise KernelError("intake.acquire needs a holder")
            try:
                seconds = float(args.get("seconds") or 0)
            except (TypeError, ValueError):
                seconds = 0.0
            seconds = min(max(seconds, 5.0), 3600.0)
            lease = self.store.acquire_lease(
                INTAKE_LEASE_KIND, INTAKE_LEASE_RESOURCE, holder, seconds
            )
            return {"granted": lease is not None}
        if op == "intake.release":
            from .intake import INTAKE_LEASE_KIND, INTAKE_LEASE_RESOURCE

            holder = str(args.get("holder") or "").strip()
            if not holder:
                raise KernelError("intake.release needs a holder")
            return {
                "released": self.store.release_lease(
                    INTAKE_LEASE_KIND, INTAKE_LEASE_RESOURCE, holder
                )
            }
        if op == "approvals.list":
            return approval_entries(self.store)
        if op == "approval.decide":
            return self.engine.decide_approval(
                str(args.get("approval_id") or ""),
                str(args.get("verb") or ""),
                nonce=str(args.get("nonce") or ""),
                origin_channel="local",
                decided_by=str(args.get("decided_by") or "shell"),
            )
        if op == "schedule.add":
            prompt = str(args.get("prompt") or "").strip()
            try:
                interval = int(args.get("interval") or 0)
            except (TypeError, ValueError):
                interval = 0
            if not prompt or interval <= 0:
                raise KernelError(
                    "schedule.add needs a prompt and a positive interval"
                )
            mission_id = self.engine.create_mission({
                "goal": f"scheduled task: {prompt[:120]}",
                "kind": MissionKind.SCHEDULED_PROMPT,
                "prompt": prompt,
                "cadence_seconds": interval,
                "run_once": bool(args.get("run_once")),
                "budgets": {},
            }, activate=True)
            return {"mission_id": mission_id, "interval": interval}
        if op == "schedule.list":
            return schedule_entries(self.store)
        if op == "schedule.cancel":
            mission_id = str(args.get("mission_id") or "")
            mission = self.store.get_mission(mission_id)
            if mission is None or mission["kind"] != (
                MissionKind.SCHEDULED_PROMPT
            ):
                raise KernelError(
                    f"no scheduled task with mission id {mission_id!r}"
                )
            self.engine.abort_mission(mission_id)
            return {"ok": True}
        if op == "keys.status":
            return self.credential_status(args.get("names") or [])
        if op == "keys.reload":
            return self.reload_credentials(
                str(args.get("reason") or "control socket")
            )
        if op == "shutdown":
            self._stop.set()
            return {"ok": True}
        raise KernelError(f"unknown control op {op!r}")


def run_edge_daemon(config: dict, *, foreground: bool = True,
                    once: bool = False) -> int:
    """Entry for ``conch-edge``: start, supervise, exit cleanly."""
    # Honor agent_mode/permission_mode from config exactly like the
    # interactive shell does at startup — mission sessions execute headless
    # with the same authority scheduled tasks have always had.
    from ..bootstrap import apply_agent_mode_from_config

    apply_agent_mode_from_config(config)
    daemon = EdgeDaemon(config)
    try:
        daemon.start()
    except DaemonAlreadyRunning as exc:
        print(f"conch-edge: {exc}", flush=True)
        return 75  # EX_TEMPFAIL: already running
    except JournalVerificationFailed as exc:
        print(exc.operator_message(), flush=True)
        return 65  # EX_DATAERR: the kernel database cannot be trusted
    verification = daemon.journal_verification or {}
    print(
        f"conch-edge: journal verified ({verification.get('events_verified', 0)}"
        f" event(s), {verification.get('seconds', 0.0):.3f}s)",
        flush=True,
    )
    print(
        f"conch-edge: daemon running (epoch {daemon.epoch}, socket"
        f" {daemon.socket_path}, log {daemon.log_path})",
        flush=True,
    )
    # Non-interactive model rule, applied once up front and logged: the
    # daemon cannot ask anyone, so only fallback_models may replace a
    # failing configured model; otherwise sessions fail closed and park.
    print(f"conch-edge: {daemon.startup_model_check()}", flush=True)
    if once:
        try:
            stats = daemon.tick()
            print(f"conch-edge: single tick complete: {stats}", flush=True)
        finally:
            daemon.shutdown()
        return 0
    daemon.install_signal_handlers()
    daemon.run_forever()
    return 0
