"""One disposable, offline container per autonomous worker command.

Only a private task scratch directory crosses the boundary. In particular,
the worker's task.json, events, result file, config and credential-bearing
environment are outside the mount. Verification gets a fresh read-only view.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
import uuid

from ..execbackend import SandboxError
from ..secretguard import redact_credentials
from ..swarm.protocol import ActionClass


class TaskSandbox:
    kind = "docker"

    def __init__(self, root, config, envelope):
        self.root = root
        self.image = str(config.get("sandbox_docker_image") or "python:3.12-slim")
        self.deadline = envelope.issued_at + envelope.wall_clock_seconds
        self.writable = ActionClass.WRITE_LOCAL in envelope.action_classes
        backend = str(config.get("exec_backend") or "local").strip().lower()
        mount = str(config.get("sandbox_docker_mount") or "rw").strip().lower()
        if (backend not in ("local", "docker") or mount not in ("rw", "ro")
                or (self.writable and mount != "rw") or "," in str(root)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/@:-]{0,255}", self.image)
                or (os.environ.get("DOCKER_HOST") and not os.environ["DOCKER_HOST"].startswith("unix://"))):
            raise SandboxError("worker sandbox cannot safely mount this task")
        try:
            root.mkdir(mode=0o700)
        except OSError as exc:
            raise SandboxError("worker scratch directory must be fresh") from exc

    def wrap_argv(self, cmd):
        # Use run(), not LocalShellClient's host environment or PTY.
        return None

    def run(self, cmd, timeout, *, verify=False):
        seconds = min(timeout if timeout > 0 else 60, int(self.deadline - time.time()))
        if seconds < 1:
            raise SandboxError("worker wall budget exhausted")
        mount = f"type=bind,src={self.root},dst=/workspace"
        if verify or not self.writable:
            mount += ",readonly"
        uid = os.geteuid()
        if not uid:
            raise SandboxError("mission worker must run as an unprivileged user")
        name = "conch-task-" + uuid.uuid4().hex
        argv = ["docker", "run", "--rm", "--name", name, "--pull=never", "--network=none",
                "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--pids-limit=128", "--memory=512m", "--cpus=1", "--log-driver=none",
                "--user", f"{uid}:{os.getegid()}", "--tmpfs=/tmp:rw,nosuid,nodev,size=64m",
                "--mount", mount, "-w", "/workspace", "-e", "HOME=/tmp", "--entrypoint", "timeout",
                self.image, "-s", "KILL", str(seconds), "sh", "-c", cmd]
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryFile() as out:
            env = {"HOME": home, "PATH": os.defpath + ":/usr/local/bin:/opt/homebrew/bin"}
            if os.environ.get("DOCKER_HOST"):
                env["DOCKER_HOST"] = os.environ["DOCKER_HOST"]
            try:
                proc = subprocess.run(argv, env=env, timeout=seconds, stdin=subprocess.DEVNULL,
                                      stdout=out, stderr=subprocess.STDOUT)
            except subprocess.TimeoutExpired as exc:
                subprocess.run(["docker", "rm", "-f", name], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                raise SandboxError("worker sandbox timed out") from exc
            except OSError as exc:
                raise SandboxError("worker Docker sandbox unavailable") from exc
            out.seek(max(0, out.tell() - 16384))
            text = out.read(16384).decode(errors="replace")
            return redact_credentials(text, "[redacted]")[0], proc.returncode
