"""Runs only inside the networkless agent container. No credentials or grader here."""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path


class Bridge(BaseHTTPRequestHandler):
    """Relay loopback Chat Completions via Docker pipes, never via host networking."""

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/chat/completions" or not 0 < size <= 131072:
            self.send_error(400)
            return
        request = json.loads(self.rfile.read(size))
        print(json.dumps({"request": request}), file=sys.__stdout__, flush=True)
        reply = sys.stdin.readline()
        if not reply:
            os._exit(1)  # supervisor disconnected; don't leave the client retrying
        response = json.loads(reply)
        if response.get("stop"):
            # Next model request is a quiescent boundary: all previous tool
            # results are in. Submit those edits without allowing a retry.
            submit(self.server.target, 0)
            os._exit(0)
        data = response["body"].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if request.get("stream") else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def conch_turn(job, endpoint):
    from conch.eval_policy import EvaluationPolicy
    from conch.filetools import EDIT_FILE_TOOL, READ_FILE_TOOL, WRITE_FILE_TOOL, FileToolsClient
    from conch.prompts import get_chat_prompt
    from conch.session import AgentSession
    from conch.tooling import LocalShellPolicy

    model = job["model"]
    config = dict(provider="custom", chat_model=model, custom_base_url=endpoint,
                  custom_context_window="128000", local_only="true")
    session = AgentSession(config, interactive=False)
    session.permissions.set_permission_mode("accept_edits")
    files = FileToolsClient(config=config)
    files.set_policy(LocalShellPolicy(interactive=False))
    tools = [READ_FILE_TOOL, EDIT_FILE_TOOL, WRITE_FILE_TOOL]
    session.attach_clients({spec["function"]["name"]: files for spec in tools})
    # The outer gateway owns admission. Let it observe the next attempted
    # request at the budget boundary, just as it does for Pi and OMP.
    policy = EvaluationPolicy("custom", model, max_calls=job["calls"] + 1,
                              max_tool_calls=job["calls"] * 128, output_tokens=job["tokens"])
    messages = [{"role": "system", "content": get_chat_prompt("custom", model, config)},
                {"role": "user", "content": job["prompt"]}]
    try:
        session.run_turn(messages, tools=tools, tool_map={}, max_tool_rounds=job["calls"] + 1,
                         evaluation=policy, input_fn=lambda _: "n")
    finally:
        session.close()
    return 0


def pi_command(job, endpoint):
    omp = job["agent"] == "omp"
    agent_dir = Path(os.environ["PI_CODING_AGENT_DIR"])
    agent_dir.mkdir(parents=True)
    model = job["model"]
    provider = {"baseUrl": endpoint, "api": "openai-completions", "apiKey": "local-pipe",
                "models": [{"id": model, "name": model, "reasoning": False, "input": ["text"],
                            "contextWindow": 128000, "maxTokens": job["tokens"]}]}
    (agent_dir / ("models.yml" if omp else "models.json")).write_text(
        json.dumps({"providers": {"bench": provider}}))
    command = [job["agent"], "--print", "--model", "bench/" + model, "--thinking", "off",
               "--offline", "--no-session", "--no-extensions", "--no-context-files", "--no-skills"]
    if omp:
        command += ["--no-rules", "--no-tools", "--no-title", "--no-pty", "--auto-approve"]
    else:
        command += ["--no-mcp", "--no-prompt-templates", "--no-themes", "--no-approve"]
    return command + ["--tools", "read,edit,write", job["prompt"]]


def submit(target, code):
    root = target.parent.parent
    if (not target.is_file() or target.stat().st_size > 65536 or
            set(root.rglob("*")) != {target, target.parent} or
            target.is_symlink() or target.parent.is_symlink()):
        os._exit(3)
    print(json.dumps({"exit": code, "candidate": target.read_text()}), file=sys.__stdout__, flush=True)


def main():
    job = json.loads(sys.stdin.readline())
    root = Path("/tmp/work")
    target = root / job["path"]
    target.parent.mkdir(parents=True)
    target.write_text(job["source"])
    os.chdir(root)
    with HTTPServer(("127.0.0.1", 0), Bridge) as server, contextlib.redirect_stdout(sys.stderr):
        server.target = target
        endpoint = f"http://127.0.0.1:{server.server_port}/v1"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        if job["agent"] == "conch":
            code = conch_turn(job, endpoint)
        else:
            code = subprocess.run(pi_command(job, endpoint), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL).returncode
    submit(target, code)


if __name__ == "__main__":
    main()
