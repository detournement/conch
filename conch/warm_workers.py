"""Session-local fan-out pool. Only imports survive from one job to the next.

Each slot is a freshly exec'd, single-threaded fork server. The session sends
it a private socket descriptor per job, never the envelope. EOF on the control
socket (including parent death) means kill the job, reap it, and exit.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
from typing import Callable

from .ebrake import PauseController

_ENTRY = "from conch.warm_workers import _serve; _serve()"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def supported() -> bool:
    return (os.name == "posix" and hasattr(os, "fork") and hasattr(os, "setsid")
            and hasattr(socket, "send_fds") and hasattr(socket, "recv_fds"))


def _serve() -> None:
    # -c's empty search path must not follow a child into an untrusted cwd.
    if sys.path[0] == "":
        sys.path.pop(0)
    from . import bootstrap, providers, runtime  # noqa: F401 - preload before fork
    from .fanout import worker_main

    control = socket.socket(fileno=int(sys.argv[1]))
    cwd = sys.argv[2]
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    while threading.active_count() == 1:
        control.sendall(b"R")
        command, fds, _, _ = socket.recv_fds(control, 1, 1)
        if not command:
            return
        channel, = fds
        pid = os.fork()
        if pid == 0:
            status = 1
            try:
                control.close()
                os.setsid()
                os.chdir(cwd)
                os.environ["CONCH_FANOUT_CHILD"] = "1"
                # worker_main moves the result off stdout. Don't let a tool
                # inherit the other copy of that socket via its stdin either.
                os.dup2(channel, 0, inheritable=False)
                os.dup2(channel, 1)
                os.close(channel)
                status = worker_main()
            finally:
                os._exit(status)
        os.close(channel)
        try:
            # The parent sends one byte after reading EOF, or disconnects
            # on interruption. Never reap early: the PID must stay reserved.
            if not control.recv(1):
                return
        finally:
            # Cancellation may precede setsid. Stop the child itself first,
            # then clean up any commands left in its group, even on success.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            # macOS reports EPERM for an already-dead group.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


class _Stopped(Exception):
    pass


def _receive(channel, poll):
    while True:
        channel.settimeout(poll())
        try:
            return channel.recv(65536)
        except socket.timeout:
            continue


class _Server:
    def __init__(self, cwd, env):
        self.cwd = cwd
        self.env = env
        self.control, peer = socket.socketpair()
        try:
            with peer:
                self.process = subprocess.Popen(
                    [sys.executable, "-c", _ENTRY, str(peer.fileno()), cwd],
                    pass_fds=(peer.fileno(),), start_new_session=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, env=env, cwd=_ROOT,
                )
        except BaseException:
            self.control.close()
            raise

    def ready(self, poll):
        if _receive(self.control, poll) != b"R":
            raise OSError("fork server exited")

    def exchange(self, payload, poll):
        channel, peer = socket.socketpair()
        with channel:
            with peer:
                self.control.settimeout(poll())
                socket.send_fds(self.control, [b"J"], [peer.fileno()])
            # Both directions may exceed the socket buffer. Never restart
            # a partial write, or block cancellation on a stuck reader.
            pending = memoryview(payload)
            while pending:
                channel.settimeout(poll())
                try:
                    pending = pending[channel.send(pending):]
                except socket.timeout:
                    continue
            channel.shutdown(socket.SHUT_WR)
            result = bytearray()
            while True:
                data = _receive(channel, poll)
                if not data:
                    break
                result.extend(data)
        self.control.sendall(b"D")
        self.ready(poll)  # Group cleanup and waitpid precede reuse.
        return json.loads(result)

    def close(self):
        self.control.close()
        try:
            self.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()


class WarmPool:
    """Bounded lazy slots. Only pre-dispatch OSError is safe to retry cold."""

    def __init__(self, limit: int):
        self._limit = max(1, limit)
        self._condition = threading.Condition()
        self._closed = threading.Event()
        self._busy = 0
        self._idle = []

    def run(self, envelope: dict, timeout: float, cancel: Callable[[], bool],
            clock: Callable[[], float]) -> dict:
        deadline = clock() + timeout
        dispatched = False

        def poll():
            if self._closed.is_set() or cancel():
                raise _Stopped("cancelled")
            remaining = deadline - clock()
            if remaining <= 0:
                raise _Stopped(f"timed out after {timeout:g}s")
            return min(PauseController.POLL_SECONDS, remaining)

        try:
            with self._condition:
                while self._busy >= self._limit:
                    self._condition.wait(poll())
                poll()
                if not supported():
                    raise OSError("warm workers unavailable")
                self._busy += 1
                server = self._idle.pop() if self._idle else None
            reusable = False
            try:
                cwd = envelope.get("cwd") or os.getcwd()
                if not os.path.isabs(cwd):
                    cwd = os.path.join(os.getcwd(), cwd)
                env = dict(os.environ, CONCH_NO_WIZARD="1")
                existing = env.get("PYTHONPATH")
                env["PYTHONPATH"] = _ROOT + (os.pathsep + existing if existing else "")
                if server is not None and (server.cwd != cwd or server.env != env
                                           or server.process.poll() is not None):
                    server.close()
                    server = None
                if server is None:
                    server = _Server(cwd, env)
                    server.ready(poll)
                payload = json.dumps(envelope).encode("ascii")
                dispatched = True
                try:
                    result = server.exchange(payload, poll)
                except (OSError, ValueError):
                    # The task may already have made edits. Never replay it.
                    result = None
                if isinstance(result, dict):
                    reusable = True
                else:
                    result = {"ok": False, "status": "failed",
                              "error": "worker exited without a valid result"}
            finally:
                with self._condition:
                    if server is not None and reusable and not self._closed.is_set():
                        self._idle.append(server)
                        server = None
                try:
                    if server is not None:
                        server.close()
                finally:
                    with self._condition:
                        self._busy -= 1
                        self._condition.notify_all()
            poll()  # A stop racing the last bytes wins, without signalling a new job.
            return result
        except _Stopped as exc:
            return {"ok": False, "error": str(exc)}
        except OSError:
            if not dispatched:
                raise
            # Cleanup/IPC failed after a worker could already have sent peer
            # messages or written files. Never ask the caller to retry cold.
            return {"ok": False, "status": "failed", "error": "lost worker after dispatch"}

    def close(self) -> None:
        """Cancel queued and active calls and reap every server."""
        with self._condition:
            self._closed.set()
            self._condition.notify_all()
            idle, self._idle = self._idle, []
        for server in idle:
            server.close()
        with self._condition:
            self._condition.wait_for(lambda: self._busy == 0)
