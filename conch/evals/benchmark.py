"""Matched, text-only OpenRouter admission and accounting for repository benchmarks."""
from __future__ import annotations

import http.client
import json
import math
import os
import time
from dataclasses import dataclass, field


MODELS = ("openai/gpt-4.1-nano", "google/gemini-2.5-flash-lite", "qwen/qwen4-35b-a3b")
AGENTS = ("conch", "pi", "omp")
MAX_REQUEST_BYTES = 65536
MAX_PRICE = {"prompt": 0.1, "completion": 0.4, "request": 0}  # USD per million tokens


class Failure(Exception):
    """Only fixed, safe reason codes cross the report boundary."""


def prepare(request, agent, model, tokens):
    if request.get("model") != model or model not in MODELS:
        raise Failure("wrong_model")
    expected = {"read", "edit", "write"}
    if agent == "conch":
        expected = {name + "_file" for name in expected}
    tools = request.get("tools") or []
    if (any(tool.get("type") != "function" for tool in tools) or
            {tool["function"]["name"] for tool in tools} != expected):
        raise Failure("unexpected_tools")
    messages = request["messages"]
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            if any(part.get("type") != "text" for part in content):
                raise Failure("non_text_content")
        elif content is not None and not isinstance(content, str):
            raise Failure("non_text_content")
    # No pass-through headers, extra models, paid plugins, transforms, or provider URLs.
    body = {"model": model, "messages": messages, "tools": tools, "temperature": 0,
            "max_tokens": tokens, "provider": {"max_price": MAX_PRICE, "require_parameters": True}}
    if request.get("stream"):
        body.update(stream=True, stream_options={"include_usage": True})
    encoded = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > MAX_REQUEST_BYTES:
        raise Failure("request_budget")
    return encoded


@dataclass
class Meter:
    calls: int = 0
    costs: list = field(default_factory=list)
    models: set = field(default_factory=set)
    tool_requests: int = 0

    def observe(self, raw, stream, model):
        if stream:
            events = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
            if not events or events.pop() != "[DONE]":
                raise Failure("incomplete_stream")
            chunks = (json.loads(event) for event in events)
        else:
            chunks = [json.loads(raw)]
        usage = {}
        observed = set()
        finished = False
        for chunk in chunks:
            if chunk.get("error"):
                raise Failure("provider_error")
            if chunk.get("model"):
                observed.add(chunk["model"])
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices", []):
                message = choice.get("delta" if stream else "message", {})
                self.tool_requests += sum(bool(call.get("id")) for call in message.get("tool_calls") or [])
                if choice.get("finish_reason") in ("tool_calls", "stop"):
                    finished = True
        cost = usage.get("cost")
        if type(cost) in (int, float) and math.isfinite(cost) and cost >= 0:
            self.costs.append(cost)
        if observed != {model}:
            raise Failure("unverified_model")
        self.models.update(observed)
        if not finished:
            raise Failure("incomplete_completion")

    @property
    def cost(self):
        if self.calls and len(self.costs) == self.calls:
            return round(math.fsum(self.costs), 10)
        return None

    def complete(self, body, request, model, max_calls, deadline):
        if self.calls >= max_calls:
            raise Failure("call_budget")
        if time.monotonic() >= deadline:
            raise Failure("timeout")
        self.calls += 1
        # Direct TLS to the official origin only. No proxy discovery, redirect, retry,
        # shell argument, subprocess environment or harness can receive this key.
        conn = http.client.HTTPSConnection("openrouter.ai", timeout=max(.1, deadline - time.monotonic()))
        try:
            conn.request("POST", "/api/v1/chat/completions", body, {
                "Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"],
                "Content-Type": "application/json",
            })
            response = conn.getresponse()
            if response.status != 200:
                raise Failure(f"provider_http_{response.status}")
            raw = response.read(1048577)
            if len(raw) > 1048576:
                raise Failure("response_too_large")
            text = raw.decode()
            self.observe(text, request.get("stream"), model)
            return text
        finally:
            conn.close()
