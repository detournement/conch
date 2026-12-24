"""Compare real agents on pinned public source; never mount or edit the host checkout.

    image=$(docker build -q - < tools/benchmark.Dockerfile)
    python tools/benchmark.py --image "$image"          # offline admission + negative controls
    python tools/benchmark.py --image "$image" --live   # incurs OpenRouter charges
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from conch.config import load_config, local_only_enabled  # noqa: E402
from conch.evals.benchmark import (  # noqa: E402
    AGENTS, MAX_PRICE, MAX_REQUEST_BYTES, MODELS, Failure, Meter, prepare,
)
from conch.evals.benchmark_cases import REPOSITORY, REVISION, TASKS  # noqa: E402


VERSIONS = '''
import importlib.metadata, json, subprocess
versions = {"conch": importlib.metadata.version("conch-shell")}
for agent in ("pi", "omp"):
    output = subprocess.check_output([agent, "--version"], text=True)
    versions[agent] = output.strip().split("/")[-1]
print(json.dumps(versions))
'''


VERIFY = '''
import contextlib, os, sys
from pathlib import Path
Path('/tmp/candidate.py').write_bytes(sys.stdin.buffer.read())
sys.path.insert(0, '/tmp')
with open(os.devnull, 'w') as sink, contextlib.redirect_stdout(sink):
    try:
        exec(sys.argv[1], {})
    except AssertionError:
        sys.exit(2)
    except (SyntaxError, ImportError, AttributeError, NameError, TypeError, ValueError):
        sys.exit(3)
print('verified')
'''


def checkout(task, env):
    # No archive extraction, filters, worktree, refs, submodules or untracked files.
    data = subprocess.run(["git", "--no-replace-objects", "cat-file", "blob",
                           f"{REVISION}:{task.path}"], cwd=ROOT, timeout=5,
                          env=dict(env, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0"),
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
    if hashlib.sha256(data).hexdigest() != task.sha256:
        raise Failure("source_digest_mismatch")
    return data.decode()


def timed_out(_signum, _frame):
    raise Failure("timeout")


@contextlib.contextmanager
def sandbox(image, env, seconds, *command):
    name = "conch-bench-" + uuid.uuid4().hex
    args = ["docker", "run", "--rm", "-i", "--name", name, "--pull=never", "--network=none",
            "--read-only", "--user=65534:65534", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--tmpfs=/tmp:rw,nodev,nosuid,size=128m", "--pids-limit=128", "--memory=1g", "--cpus=1",
            # The OMP binary unpacks and loads its bundled native module under HOME.
            "--tmpfs=/tmp/home:rw,nodev,nosuid,exec,size=384m",
            "--log-driver=none", "--entrypoint=python", image, "-I", "-B", *command]
    with subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        previous = signal.signal(signal.SIGALRM, timed_out)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            yield proc
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            if proc.poll() is None:
                proc.kill()
                subprocess.run(["docker", "rm", "-f", name], env=env, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def versions(image, env):
    revision = subprocess.check_output([
        "docker", "image", "inspect", "--format", '{{index .Config.Labels "conch.revision"}}', image,
    ], env=env, text=True, timeout=5, stderr=subprocess.DEVNULL).strip()
    with sandbox(image, env, 10, "-c", VERSIONS) as proc:
        result = json.loads(proc.stdout.read(512))
        if (proc.wait() or not re.fullmatch(r"[a-f0-9]{40}", revision) or
                any(not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", result[a]) for a in AGENTS)):
            raise Failure("unknown_versions")
    return dict(result, conch_revision=revision)


def verify(image, env, task, source):
    # Nothing submitted by an agent is imported, compiled or run by the host.
    with sandbox(image, env, 8, "-c", VERIFY, task.checks) as proc:
        proc.stdin.write(source.encode())
        proc.stdin.close()
        marker = proc.stdout.read(64)
        status = proc.wait()
    if status == 0 and marker == b"verified\n":
        return "passed"
    if status == 2:
        return "failed"
    if status == 3:
        return "invalid_submission"
    return "verification_error"


def controls(image, env, task, source):
    if verify(image, env, task, source) != "failed":
        raise Failure("negative_control_failed")
    old, new = task.control
    if source.count(old) != 1 or verify(image, env, task, source.replace(old, new)) != "passed":
        raise Failure("positive_control_failed")


def send(proc, obj):
    proc.stdin.write(json.dumps(obj, ensure_ascii=False).encode() + b"\n")
    proc.stdin.flush()


def run_agent(args, env, job, meter, row):
    bridge = Path(__file__).with_name("benchmark_agent.py").read_text()
    deadline = time.monotonic() + args.seconds
    with sandbox(args.image, env, args.seconds, "-c", bridge) as proc:
        send(proc, job)
        while True:
            line = proc.stdout.readline(512 * 1024)
            if not line:
                raise Failure(f"agent_exit_{proc.wait()}")
            event = json.loads(line)
            if "request" not in event:
                if proc.wait() or event["exit"]:
                    raise Failure("agent_failed")
                if not meter.calls:
                    raise Failure("no_inference")
                return event["candidate"]
            if meter.calls >= args.calls:
                if row.get("termination"):
                    raise Failure("repeated_after_stop")
                row["termination"] = "call_budget"
                send(proc, {"stop": True})
                continue
            request = event["request"]
            body = prepare(request, job["agent"], args.model, args.tokens)
            if not args.live:
                return None  # kill the sandbox before any inference, even on retry
            send(proc, {"body": meter.complete(body, request, args.model, args.calls, deadline)})


ERRORS = (Failure, OSError, ValueError, TypeError, KeyError, http.client.HTTPException, subprocess.SubprocessError)


def run_row(args, env, name, agent, source):
    task = TASKS[name]
    job = dict(agent=agent, path=task.path, source=source, prompt=task.prompt,
               model=args.model, calls=args.calls, tokens=args.tokens)
    meter = Meter()
    row = {"task": name, "agent": agent, "status": "error", "interventions": 0,
           "verified": None, "source_sha256": task.sha256}
    started = time.monotonic()
    try:
        candidate = run_agent(args, env, job, meter, row)
        row["agent_seconds"] = round(time.monotonic() - started, 3)
        if not args.live:
            row.update(status="ready")
        elif candidate == source:
            row.update(status="failed", verified=False, reason="unchanged")
        else:
            row["candidate_sha256"] = hashlib.sha256(candidate.encode()).hexdigest()
            status = verify(args.image, env, task, candidate)
            row.update(status=status, verified=status == "passed")
    except ERRORS as exc:
        row["reason"] = str(exc) if isinstance(exc, Failure) else type(exc).__name__
    row.update(elapsed_seconds=round(time.monotonic() - started, 3), calls=meter.calls,
               tool_requests=meter.tool_requests, observed_models=sorted(meter.models), cost_usd=meter.cost)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--image", required=True, help="Local benchmark Docker image ID (sha256:...)")
    parser.add_argument("--live", action="store_true", help="Allow paid calls to OpenRouter")
    parser.add_argument("--task", choices=TASKS, help="Run one task instead of all")
    parser.add_argument("--model", choices=MODELS, default=MODELS[0])
    parser.add_argument("--calls", type=int, default=4, help="Maximum calls per agent per task (1-8)")
    parser.add_argument("--tokens", type=int, default=768, help="Output token limit per call (128-2048)")
    parser.add_argument("--seconds", type=int, default=60, help="Wall time per agent in seconds (5-180)")
    args = parser.parse_args()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", args.image):
        parser.error("Supply the immutable local image ID from docker build -q")
    if not (1 <= args.calls <= 8 and 128 <= args.tokens <= 2048 and 5 <= args.seconds <= 180):
        parser.error("Budget out of range; see --help")
    if args.live:
        if not os.environ.get("OPENROUTER_API_KEY"):
            parser.error("Set OPENROUTER_API_KEY in the environment for --live")
        if local_only_enabled(load_config()):
            parser.error("local_only blocks cloud benchmarks")
    report = {"mode": "live" if args.live else "offline", "repository": REPOSITORY,
              "revision": REVISION, "image": args.image, "provider": "openrouter", "model": args.model,
              "limits": {"calls": args.calls, "seconds": args.seconds, "output_tokens": args.tokens,
                         "input_bytes": MAX_REQUEST_BYTES, "max_price": MAX_PRICE}, "rows": []}
    with tempfile.TemporaryDirectory() as home:
        # No Docker config (including injected proxies), credential helpers, or agent profile.
        env = {"HOME": home, "PATH": os.defpath + ":/usr/local/bin:/opt/homebrew/bin"}
        try:
            report["versions"] = versions(args.image, env)
        except ERRORS as exc:
            reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
            parser.error(f"Cannot identify benchmark image ({reason}); build tools/benchmark.Dockerfile")
        report["controls"] = {}
        for name in ([args.task] if args.task else TASKS):
            task = TASKS[name]
            try:
                source = checkout(task, env)
                controls(args.image, env, task, source)
                report["controls"][name] = {"original": "failed", "reference": "passed"}
            except ERRORS as exc:
                reason = str(exc) if isinstance(exc, Failure) else type(exc).__name__
                for agent in AGENTS:
                    report["rows"].append(dict(task=name, agent=agent, status="setup_error", reason=reason))
                continue
            for agent in AGENTS:
                report["rows"].append(run_row(args, env, name, agent, source))
    if args.live:
        report["summary"] = {}
        for agent in AGENTS:
            rows = [r for r in report["rows"] if r["agent"] == agent]
            costs = [r.get("cost_usd") for r in rows]
            report["summary"][agent] = {
                "verified": sum(row.get("verified") is True for row in rows),
                "attempts": len(rows),
                "cost_usd": None if None in costs else round(sum(costs), 10),
            }
    print(json.dumps(report, indent=2, allow_nan=False))
    wanted = "passed" if args.live else "ready"
    return int(any(row["status"] != wanted for row in report["rows"]))


if __name__ == "__main__":
    sys.exit(main())
