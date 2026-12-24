"""Session-local Python and Node workers for explicitly approved local_shell cells.

These processes have the user's full host privileges. The separate control
socket is framing, not isolation: stdout, stderr and subprocess output can
contain arbitrary bytes without being mistaken for a completed request.
"""

from __future__ import annotations

import codecs
import json
import os
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
import weakref

from .bgproc import REDACTION_MARKER, RING_CHARS, _signal_group
from .repomap import find_git_root
from .secretguard import redact_credentials


_PYTHON = r'''
import ast, json, os, socket, sys, traceback

cwd = os.getcwd()
control = socket.socket(fileno=int(sys.argv.pop()))
sys.path.insert(0, cwd)
namespace = {"__name__": "__main__"}
for line in control.makefile("rb"):
    os.chdir(cwd)
    try:
        tree = ast.parse(json.loads(line), filename="<cell>")
        last = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
        exec(compile(tree, "<cell>", "exec"), namespace)
        if last:
            value = eval(compile(ast.Expression(last.value), "<cell>", "eval"), namespace)
            if value is not None:
                print(repr(value))
            del value
        status = b"0"
    except Exception:
        traceback.print_exc()
        status = b"1"
    sys.stdout.flush()
    sys.stderr.flush()
    control.sendall(status)
'''

_JAVASCRIPT = r'''
(async () => {
    const vm = require('node:vm');
    const cwd = process.cwd();
    const control = new (require('node:net').Socket)({fd: Number(process.argv.pop()),
                                                     readable: true, writable: true});
    const lines = require('node:readline').createInterface({input: control});
    const flush = stream => new Promise(resolve => stream.write('', resolve));
    for await (const line of lines) {
        process.chdir(cwd);
        let status = '0';
        try {
            const result = await vm.runInThisContext(JSON.parse(line), {filename: '<cell>'});
            if (result !== undefined) console.dir(result);
        } catch (error) {
            console.error(error);
            status = '1';
        }
        await Promise.all([flush(process.stdout), flush(process.stderr)]);
        control.write(status);
    }
})();
'''


class _Worker:
    def __init__(self, language: str, cwd: str):
        argv = ([sys.executable, "-I", "-u", "-c", _PYTHON] if language == "python"
                else ["node", "-e", _JAVASCRIPT])
        self.control, child = socket.socketpair()
        with child:
            fd = child.fileno()
            try:
                self.proc = subprocess.Popen(
                    [*argv, str(fd)], cwd=cwd, pass_fds=(fd,), start_new_session=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                )
            except BaseException:
                self.control.close()
                raise

    def interrupt(self):
        # Signal even if the leader exited: a grandchild may own the pipes.
        _signal_group(self.proc.pid, signal.SIGKILL)
        try:
            self.control.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # already disconnected

    def close(self):
        self.interrupt()
        self.control.close()
        self.proc.stdout.close()
        self.proc.wait()

    def execute(self, source: str, timeout: int, budget: int):
        from .tooling import _CapturedTerminalText, _PTY_READ_SIZE

        deadline = time.monotonic() + timeout
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        sanitizer = _CapturedTerminalText()
        parts = []
        left = budget
        status = None
        pipe = self.proc.stdout.fileno()
        os.set_blocking(pipe, False)
        self.control.settimeout(timeout)
        _signal_group(self.proc.pid, signal.SIGCONT)
        self.control.sendall(json.dumps(source).encode("ascii") + b"\n")
        with selectors.DefaultSelector() as selector:
            selector.register(pipe, selectors.EVENT_READ)
            selector.register(self.control, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                if status is None:
                    ready = selector.select(remaining)
                    if not ready:
                        raise TimeoutError
                    if any(key.fileobj is self.control for key, _ in ready):
                        status = self.control.recv(1)
                        if status not in (b"0", b"1"):
                            raise BrokenPipeError
                        # Suspend the whole group between approvals, including
                        # timers and children. Drain final writes after the ack.
                        _signal_group(self.proc.pid, signal.SIGSTOP)
                try:
                    chunk = os.read(pipe, _PTY_READ_SIZE)
                except BlockingIOError:
                    if status is not None:
                        break
                    continue
                if not chunk:
                    raise BrokenPipeError
                if left >= 0:
                    text = sanitizer.feed(decoder.decode(chunk))
                    if text:
                        parts.append(text[:left])
                        left -= len(text)
        if left >= 0:
            parts.append(sanitizer.feed(decoder.decode(b"", final=True)) + sanitizer.finish())
        output = "".join(parts).replace("\r\n", "\n").replace("\r", "\n")
        truncated = left < 0 or len(output) > budget
        output, _ = redact_credentials(output.strip(), REDACTION_MARKER)
        if truncated or len(output) > budget:
            marker = "\n... [truncated]"
            output = output[:max(0, budget - len(marker))] + marker
        return (output or "(no output)")[:budget], status != b"0"


# Arbitrary cells can mutate files. Serialize both languages, even across
# clients in the same worktree, without blocking independent workspaces.
_workspace_locks = weakref.WeakValueDictionary()
_lock = threading.Lock()


def directory_identity(cwd: str) -> tuple:
    directory = os.stat(cwd)
    return directory.st_dev, directory.st_ino


def _cleanup(workers):
    for worker in workers.values():
        worker.close()


class Interpreters:
    """One shell's workers, discarded together on a binding or directory change."""

    def __init__(self, cwd: str, identity: tuple):
        self.cwd = cwd
        self.identity = identity
        self._workers = {}
        self._lock = threading.Lock()
        self._active = None
        self._closed = False
        root = find_git_root(cwd)
        workspace = directory_identity(root) if root else identity
        with _lock:
            self._workspace = _workspace_locks.setdefault(workspace, threading.Lock())
        weakref.finalize(self, _cleanup, self._workers)

    def close(self):
        with self._lock:
            self._closed = True
            if self._active:
                # The reader owns its fds until it unwinds.
                self._active.interrupt()
            for language, worker in list(self._workers.items()):
                if worker is not self._active:
                    worker.close()
                    del self._workers[language]

    def run(self, language: str, source: str, reset: bool, timeout: int, budget: int, before_run):
        with self._workspace:
            # Approval and waiting for a prior cell both give the directory
            # time to be replaced, even if its canonical path hasn't changed.
            try:
                same_directory = directory_identity(self.cwd) == self.identity
            except OSError:
                same_directory = False
            if not same_directory:
                self.close()
                return "Refused: interpreter working directory changed; state reset.", True
            if source and not self._closed:
                before_run(f"{language} interpreter")
            with self._lock:
                if self._closed:
                    return "Refused: interpreter session closed.", True
                worker = self._workers.get(language)
                if reset and worker:
                    self._workers.pop(language).close()
                    worker = None
                if not source:
                    return f"{language} interpreter reset.", False
                if worker is None:
                    try:
                        worker = _Worker(language, self.cwd)
                    except OSError as exc:
                        return f"Error: cannot start {language} interpreter: {exc}", True
                    self._workers[language] = worker
                self._active = worker
            keep = False
            try:
                result = worker.execute(source, timeout, min(RING_CHARS, budget))
                keep = True
                return result
            except (TimeoutError, socket.timeout):
                return f"Error: {language} timed out after {timeout}s; interpreter reset.", True
            except OSError:
                return f"Error: {language} interpreter disconnected; state reset.", True
            finally:
                with self._lock:
                    self._active = None
                    if not keep or self._closed:
                        self._workers.pop(language).close()
