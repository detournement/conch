"""Chat runtime helpers."""

from __future__ import annotations

import contextlib
import functools
import logging
import math
import os
import re
import json
import sys
import time
import uuid
from typing import Any, Dict, List, Optional

from . import mcp as mcp_mod
from .ebrake import AgentsCancelled, checkpoint, current_controller, serialized_execution
from .images import IMAGE_TOKENS, is_image_block, placeholder, without_payloads
from .render import Spinner, StreamPrinter, _get_active_ui, clear_active_spinners
from .eval_policy import EvaluationError

logger = logging.getLogger("conch.runtime")


# ---------------------------------------------------------------------------
# Tool-execution visibility helpers
# ---------------------------------------------------------------------------

_verbose_tools = True


def set_verbose_tools(enabled: bool):
    global _verbose_tools
    _verbose_tools = enabled


def get_verbose_tools() -> bool:
    return _verbose_tools

def _summarize_args(arguments: dict) -> str:
    """One-line summary of tool arguments for display."""
    if not arguments:
        return ""
    if "command" in arguments and (
        len(arguments) == 1 or (len(arguments) == 2 and "timeout" in arguments)
    ):
        cmd = str(arguments["command"])
        cmd = cmd.replace("\n", " \u23ce ")
        if len(cmd) > 79:
            cmd = cmd[:79] + "\u2026"
        return cmd
    raw = json.dumps(arguments, ensure_ascii=False)
    raw = raw.replace("\n", " \u23ce ")
    if len(raw) > 79:
        raw = raw[:79] + "\u2026"
    return raw


def _safe_tool_summary(arguments: dict) -> str:
    """Redact before truncating, using the credential inventory's name rules."""
    from .secretguard import redact_credentials

    def scrub(value):
        if isinstance(value, dict):
            return {
                key: "[redacted]" if mcp_mod.secret_like_name(key) else scrub(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, str):
            # Shell/header strings need the same caution as structured keys:
            # quoted assignments and positional auth flags evade token scans.
            if mcp_mod.secret_like_name(value) or re.search(
                r"://[^/\s]*@|(?:^|\s)(?:-u|--user|-p)(?:\s|=)", value
            ):
                return "[redacted]"
            return redact_credentials(value, "[redacted]")[0]
        return value

    return _summarize_args(scrub(arguments))


def _summarize_result(
    text: str, *, max_lines: int = 6, max_chars: int = 400
) -> str:
    """Compact summary of a tool result for the user."""
    if not text:
        return "(empty)"
    lines = text.split("\n")
    if len(lines) > max_lines:
        kept = lines[:max_lines]
        remaining = len(lines) - max_lines
        kept.append(f"  ... ({remaining} more lines)")
        text = "\n".join(kept)
    if len(text) > max_chars:
        text = text[:max_chars] + "\u2026"
    return text


def _print_tool_preview(
    name: str, arguments: dict, *, verbose: bool = True
):
    """Start a surface tool row, or retain the legacy stderr preview."""
    ui = _get_active_ui()
    if ui is not None:
        return ui, ui.tool_started(name, _safe_tool_summary(arguments))
    clear_active_spinners()
    summary = _safe_tool_summary(arguments) if verbose else ""
    if summary:
        summary = "".join(c for c in summary if c.isprintable())
        print(f"  \033[2m\u26a1 {name}\033[0m \033[2m{summary}\033[0m", file=sys.stderr)
    else:
        print(f"  \033[2m\u26a1 {name}\033[0m", file=sys.stderr)


def _print_tool_result(
    text: str, *, verbose: bool = True, error: bool = False, activity=None,
    name: str = "", arguments=None,
) -> None:
    """Settle a surface tool row, or retain the legacy result summary."""
    if activity is not None:
        ui, token = activity
        workspace = getattr(ui, "workspace", None)
        if workspace is not None and name:
            error = workspace.history.record(name, arguments, text, error)
        ui.tool_finished(token, text, error=error, verbose=verbose)
        return
    if error:
        summary = _summarize_result(text, max_lines=3, max_chars=200)
        print(f"    \033[31m\u2717 {summary}\033[0m", file=sys.stderr)
        return
    if not verbose:
        return
    summary = _summarize_result(text)
    for line in summary.split("\n"):
        print(f"    \033[2m{line}\033[0m", file=sys.stderr)


# ---------------------------------------------------------------------------
# Provider error signaling (single [API error: ...] prefix + _error flag)
# ---------------------------------------------------------------------------

_TRANSIENT_ERROR_MARKERS = (
    # rate limits / server-side blips
    "429", "500", "502", "503", "504", "overloaded", "rate",
    # network-level failures (dead/unreachable server, DNS, timeouts)
    "connection refused", "connection reset", "timed out", "timeout",
    "unreachable", "getaddrinfo", "name or service not known",
    # missing model on the server (404) — recoverable via fallback chain
    "404",
)

_STRUCTURAL_ERROR_MARKERS = (
    "invalid_request", "invalid request",
    "authentication", "invalid api key", "invalid x-api-key",
    "was rejected by",
)

# A credential problem specifically (unset or rejected key) — the one
# class of error a re-read of ~/.config/conch/env can fix mid-session.
_AUTH_ERROR_MARKERS = (
    "was rejected by", "authentication", "invalid api key",
    "invalid x-api-key", "is not set —",
)

_CONNECTION_ERROR_MARKERS = (
    "connection refused", "connection reset", "timed out", "timeout",
    "unreachable", "getaddrinfo", "name or service not known", "errno 61",
    "errno 111",
)


def is_error_response(response: dict) -> bool:
    """True when a provider result signals failure (structured flag first,
    content prefix as fallback for anything that missed the helper)."""
    if response.get("_error"):
        return True
    content = response.get("content", "")
    return isinstance(content, str) and content.startswith("[API error:")


def error_detail(response: dict) -> str:
    """Human-readable error message from a failed provider result."""
    content = response.get("content", "")
    if not isinstance(content, str):
        return str(content)
    if content.startswith("[API error: ") and content.endswith("]"):
        return content[len("[API error: "):-1]
    return content


def is_transient_error(message: str) -> bool:
    lower = message.lower()
    return any(marker in lower for marker in _TRANSIENT_ERROR_MARKERS)


def is_structural_error(message: str) -> bool:
    lower = message.lower()
    return any(marker in lower for marker in _STRUCTURAL_ERROR_MARKERS)


def is_connection_error(message: str) -> bool:
    lower = message.lower()
    return any(marker in lower for marker in _CONNECTION_ERROR_MARKERS)


def is_auth_error(message: str) -> bool:
    lower = (message or "").lower()
    return any(marker in lower for marker in _AUTH_ERROR_MARKERS)


def retry_after_key_reload(provider: str, config: dict, err_detail: str) -> bool:
    """Hot reload for a rotated key: on an auth failure, re-read
    ``~/.config/conch/env``; True when the variable the failing provider
    reads *changed* on disk (a ``conch keys set`` / ``rotate`` landed
    since this process loaded it), in which case the caller retries the
    request exactly once. Any other outcome returns False and the usual
    error handling proceeds — nothing loops on a bad key."""
    if not is_auth_error(err_detail):
        return False
    from .config import reload_env_file
    from .providers import api_key_env_for

    try:
        changed = reload_env_file()
    except Exception:
        return False
    key_env = api_key_env_for(provider, config)
    return bool(key_env) and key_env in changed


CHARS_PER_TOKEN = 3.5  # default until calibrated against real usage counts
# Legacy fallback limits, used only when no config is available to look up the
# active model's real context window (see get_context_limit).
CONTEXT_LIMITS = {
    "openai": 120000,
    "anthropic": 180000,
    "ollama": 28000,
}

# Running (chars sent, prompt tokens reported) totals, isolated per
# provider/model so switching tokenizers cannot poison later estimates.
_token_calibration: Dict[str, dict] = {}
_CALIBRATION_MIN_TOKENS = 200  # don't trust tiny samples
_CALIBRATION_CLAMP = (1.5, 8.0)


def calibration_key(provider: str, config: Optional[dict] = None) -> str:
    model = (config or {}).get(
        "chat_model", (config or {}).get("model", "")
    )
    return f"{(provider or '').lower()}:{model}" if provider else "default"


def record_token_calibration(
    char_count: int, token_count: int, key: str = "default"
) -> None:
    if char_count <= 0 or token_count <= 0:
        return
    bucket = _token_calibration.setdefault(
        key, {"chars": 0.0, "tokens": 0}
    )
    bucket["chars"] += char_count
    bucket["tokens"] += token_count


def reset_token_calibration(key: Optional[str] = None) -> None:
    if key is None:
        _token_calibration.clear()
    else:
        _token_calibration.pop(key, None)


def get_chars_per_token(key: str = "default") -> float:
    bucket = _token_calibration.get(key, {"chars": 0.0, "tokens": 0})
    if bucket["tokens"] >= _CALIBRATION_MIN_TOKENS:
        ratio = bucket["chars"] / bucket["tokens"]
        low, high = _CALIBRATION_CLAMP
        return max(low, min(high, ratio))
    return CHARS_PER_TOKEN


def get_context_limit(provider: str, config: Optional[dict] = None) -> int:
    """Token budget for the conversation: the active model's real context
    window (per providers.get_context_window) minus ~10% headroom for the
    model's reply. Falls back to CONTEXT_LIMITS when config is missing."""
    if config is None:
        return CONTEXT_LIMITS.get(provider, 120000)
    from .providers import get_context_window
    model = config.get("chat_model", config.get("model", ""))
    window = get_context_window(provider, model, config)
    return max(1, int(window * 0.9))


def _json_chars(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _wire_key(value):
    """Snapshot mutable JSON containers, sharing the immutable text leaves."""
    if isinstance(value, str) or value is None:
        return value
    if isinstance(value, dict):
        return (dict, tuple((k, _wire_key(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return (list, tuple(map(_wire_key, value)))
    # 1, True and 1.0 compare equal but have different wire sizes.
    return type(value), str(value)


class _TurnCosts:
    """Cache wire lengths, never calibrated token counts, for one chat_turn."""

    def __init__(self):
        self._previous = {}
        self._current = {}
        self._ranking_key = None
        self._ranking = None
        self.schema_chars = 0

    def next_round(self):
        # Retain only the last round's history, normalized request and tools.
        # Compaction and refresh must also free discarded text in a long loop.
        self._previous, self._current = self._current, {}

    def json_chars(self, item, key=None) -> int:
        if key is None:
            key = _wire_key(item)
        size = self._current.get(key)
        if size is None:
            size = self._previous.get(key)
            if size is None:
                size = _json_chars(item)
            self._current[key] = size
        return size

    def rank(self, tools, query, pins, keys):
        from .tooling import rank_tools

        # Return the actual current definitions, even after a refresh that
        # installed equivalent new objects. In-place edits change keys too.
        signature = query, pins, keys, tuple(map(id, tools))
        if signature != self._ranking_key:
            self._ranking = rank_tools(tools, query, pins)
            self._ranking_key = signature
        return self._ranking

    def measure(self, messages):
        messages, images = without_payloads(messages)
        chars = self.schema_chars + sum(map(self.json_chars, messages))
        return chars, images

    def estimate(self, messages, key):
        chars, images = self.measure(messages)
        return int(chars / get_chars_per_token(key) + images * IMAGE_TOKENS)

    def calibration_chars(self, messages):
        chars, images = self.measure(messages)
        return chars + int(images * IMAGE_TOKENS * CHARS_PER_TOKEN)


def _prompt_size(messages, tools):
    # Include role/ID framing and tool-call arguments, not just content.
    messages, images = without_payloads(messages)
    chars = sum(map(_json_chars, messages))
    return chars + (_json_chars(tools) if tools else 0), images


def char_count(messages: List[dict], tools: Optional[List[dict]] = None) -> int:
    chars, images = _prompt_size(messages, tools)
    return chars + int(images * IMAGE_TOKENS * CHARS_PER_TOKEN)


def _token_cost(
    messages: List[dict],
    tools: Optional[List[dict]] = None,
    *,
    key: str = "default",
) -> float:
    """Unrounded estimate_tokens: costs of disjoint message lists add up
    exactly, so a budget can be tracked group by group."""
    # Images are a fixed per-image cost; only text goes through the ratio.
    chars, images = _prompt_size(messages, tools)
    return chars / get_chars_per_token(key) + images * IMAGE_TOKENS


def estimate_tokens(
    messages: List[dict],
    tools: Optional[List[dict]] = None,
    *,
    key: str = "default",
) -> int:
    return int(_token_cost(messages, tools, key=key))


def format_context_gauge(used_tokens: int, window: int) -> str:
    """Compact colored context-usage gauge for the per-turn usage line."""
    if not window or window <= 0:
        return ""
    pct = max(0, used_tokens) / window * 100
    if "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb":
        return f"ctx {pct:.0f}%"
    color = "\033[31m" if pct >= 80 else "\033[33m" if pct >= 60 else "\033[32m"
    return f"ctx {color}{pct:.0f}%\033[0m"


def format_token_speed(usage: dict) -> str:
    """Generation speed for one turn, e.g. ``42.3 tok/s`` or ``~118 tok/s``.

    Server-reported generation time (Ollama ``eval_duration``, llama.cpp
    ``timings``) gives the exact figure. When any generating call lacked
    it, the whole turn falls back to wall-clock — which also counts
    prompt processing and network — so the value is an estimate and
    carries a leading ``~``. Empty string when there is nothing honest
    to say (no output tokens, or no measured duration at all).
    """
    out_tokens = usage.get("output_tokens") or 0
    if not out_tokens:
        return ""
    gen_seconds = float(usage.get("gen_seconds") or 0.0)
    if gen_seconds > 0 and not usage.get("speed_estimated"):
        seconds, prefix = gen_seconds, ""
    else:
        seconds, prefix = float(usage.get("wall_seconds") or 0.0), "~"
    if seconds <= 0:
        return ""
    speed = out_tokens / seconds
    text = f"{speed:.0f}" if speed >= 100 else f"{speed:.1f}"
    return f"{prefix}{text} tok/s"


def record_call_timing(total_usage: dict, usage: dict,
                       wall_seconds: float) -> None:
    """Accumulate one model call's timing onto the turn's usage.

    ``wall_seconds`` is measured around the provider call (so it never
    includes tool execution). Calls that produced output without a
    server-reported ``gen_seconds`` mark the turn ``speed_estimated``:
    a single opaque call downgrades the whole turn's tok/s to the
    labeled wall-clock estimate rather than mixing exact and estimated
    denominators.
    """
    total_usage["wall_seconds"] = (
        total_usage.get("wall_seconds", 0.0) + max(float(wall_seconds), 0.0)
    )
    gen_seconds = float(usage.get("gen_seconds") or 0.0)
    if gen_seconds > 0:
        total_usage["gen_seconds"] = (
            total_usage.get("gen_seconds", 0.0) + gen_seconds
        )
    elif usage.get("output_tokens"):
        total_usage["speed_estimated"] = True


# ---------------------------------------------------------------------------
# Tool-result truncation: budget scaled to the context window (plan 1.5)
# ---------------------------------------------------------------------------

TOOL_RESULT_BUDGET_FRACTION = 0.10  # ≤10% of the context budget per result
_TOOL_RESULT_MIN_TOKENS = 500


def truncate_middle(text: str, budget_chars: int) -> str:
    """Cap *text* to ~budget_chars keeping head and tail (the useful parts of
    command output are usually at both ends)."""
    if budget_chars <= 0 or len(text) <= budget_chars:
        return text
    marker = "\n... [truncated — head and tail kept] ...\n"
    if budget_chars <= len(marker) + 20:
        return text[:budget_chars]
    usable = budget_chars - len(marker)
    head = int(usable * 0.67)
    tail = max(0, usable - head)
    omitted = len(text) - head - tail
    marker = (
        f"\n... [truncated {omitted:,} chars — head and tail kept] ...\n"
    )
    # The digit count changes marker length, so recalculate once.
    usable = max(1, budget_chars - len(marker))
    head = int(usable * 0.67)
    tail = max(0, usable - head)
    omitted = len(text) - head - tail
    marker = (
        f"\n... [truncated {omitted:,} chars — head and tail kept] ...\n"
    )
    if head + tail + len(marker) > budget_chars:
        tail = max(0, budget_chars - head - len(marker))
    return (
        text[:head]
        + marker
        + (text[-tail:] if tail else "")
    )


def tool_result_char_budget(provider: str, config: Optional[dict] = None) -> int:
    """Char budget for a single tool result, scaled to the model's window."""
    limit = get_context_limit(provider, config)
    tokens = max(_TOOL_RESULT_MIN_TOKENS, int(limit * TOOL_RESULT_BUDGET_FRACTION))
    return int(
        tokens * get_chars_per_token(calibration_key(provider, config))
    )


def truncate_tool_result(text: str, provider: str, config: Optional[dict] = None) -> str:
    return truncate_middle(text, tool_result_char_budget(provider, config))


# ---------------------------------------------------------------------------
# Model-generated compaction (plan 1.4)
# ---------------------------------------------------------------------------

AUTO_COMPACT_THRESHOLD = 0.7  # of the context budget
AUTO_COMPACT_KEEP_RECENT = 6  # messages kept verbatim
# Tool schemas are re-sent with every request. Holding them to half the
# auto-compaction threshold leaves the conversation at least as much room
# as the tools before summarization starts.
TOOL_SCHEMA_BUDGET_FRACTION = AUTO_COMPACT_THRESHOLD / 2

_COMPACT_SYSTEM_PROMPT = (
    "You compress conversation history. Summarize the transcript into a "
    "concise brief that preserves: established facts, decisions made, open "
    "tasks, and important file paths, commands, and results. Use short plain "
    "bullet points. No preamble."
)


def _message_as_text(message: dict) -> str:
    content = message.get("content", "")
    if isinstance(content, list):
        rendered = []
        for block in content:
            if not isinstance(block, dict):
                rendered.append(str(block))
            elif block.get("type") == "text":
                rendered.append(str(block.get("text", "")))
            elif block.get("type") == "tool_use":
                rendered.append(
                    f"tool call {block.get('name', '')}: "
                    f"{json.dumps(block.get('input', {}), ensure_ascii=False)}"
                )
            elif is_image_block(block):
                rendered.append(placeholder(block))
            elif block.get("type") == "tool_result":
                rendered.append(
                    f"tool result {block.get('tool_use_id', '')}: "
                    f"{block.get('content', '')}"
                )
        content = " ".join(rendered)
    if not isinstance(content, str):
        content = str(content)
    parts = [content.strip()] if content.strip() else []
    for tool_call in message.get("tool_calls") or []:
        fn = tool_call.get("function", {}) if isinstance(tool_call, dict) else {}
        parts.append(
            f"tool call {fn.get('name', '')}: "
            f"{str(fn.get('arguments', '{}'))[:2000]}"
        )
    if message.get("role") == "tool" and message.get("tool_call_id"):
        parts.insert(0, f"tool result {message['tool_call_id']}:")
    return " ".join(part for part in parts if part).strip()


def _history_group_spans(messages: List[dict], start: int = 0) -> List[tuple]:
    """Return half-open spans that never split a tool call from its results."""
    spans: List[tuple] = []
    i = start
    while i < len(messages):
        begin = i
        message = messages[i]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            i += 1
            while i < len(messages) and messages[i].get("role") == "tool":
                i += 1
        elif has_anthropic_tool_use(message):
            i += 1
            if i < len(messages) and is_anthropic_tool_result(messages[i]):
                i += 1
        else:
            i += 1
        spans.append((begin, i))
    return spans


def _recent_group_start(
    messages: List[dict], start: int, minimum_messages: int
) -> int:
    spans = _history_group_spans(messages, start)
    if not spans:
        return len(messages)
    count = 0
    recent_start = len(messages)
    for begin, end in reversed(spans):
        recent_start = begin
        count += end - begin
        if count >= minimum_messages:
            break
    return recent_start


def _is_user_request(message: dict) -> bool:
    """Something the user said (a request or mid-turn guidance), not the
    tool results Anthropic carries in a user-role message."""
    return message.get("role") == "user" and not is_anthropic_tool_result(message)


def _current_turn_start(messages: List[dict], start: int = 0) -> int:
    """Index of the user message that opened the turn in progress: the
    earliest user message after the last assistant reply that called no
    tools. ``len(messages)`` when the history ends with such a reply."""
    turn = len(messages)
    for index in range(len(messages) - 1, start - 1, -1):
        message = messages[index]
        if message.get("role") == "assistant" and not (
            message.get("tool_calls") or has_anthropic_tool_use(message)
        ):
            break
        if _is_user_request(message):
            turn = index
    return turn


def _prepend_history_note(recent: List[dict], text: str) -> List[dict]:
    """Insert a compaction note without creating a second system message."""
    note = f"[Earlier conversation context]\n{text}"
    if recent and recent[0].get("role") == "user" and isinstance(
        recent[0].get("content"), str
    ):
        first = dict(recent[0])
        first["content"] = note + "\n\n" + first.get("content", "")
        return [first] + recent[1:]
    return [{"role": "user", "content": note}] + recent


def _compaction_span(messages: List[dict]) -> tuple:
    """(start, cut): ``messages[start:cut]`` is the older history a
    compaction summarizes — after the system prompt, before the last few
    whole tool-call groups and before the turn in progress. The current
    request and its tool rounds stay verbatim; compress_context bounds a
    turn that outgrows the budget by itself."""
    start = 1 if messages and messages[0].get("role") == "system" else 0
    return start, min(
        _recent_group_start(messages, start, AUTO_COMPACT_KEEP_RECENT),
        _current_turn_start(messages, start),
    )


def can_compact(messages: List[dict]) -> bool:
    """Whether there is enough older history to be worth a summary call."""
    start, cut = _compaction_span(messages)
    return cut - start >= 4


def auto_compact(
    messages: List[dict],
    tools: Optional[List[dict]],
    provider: str,
    config: Optional[dict],
    raw_fn,
    *,
    force: bool = False,
    focus: str = "",
    route=None,
) -> bool:
    """LLM-generated compaction: at ~70% of the context budget, replace older
    history with a single model-written summary, keeping the system prompt,
    the turn in progress, and at least the last few messages verbatim.
    *force* (/compact) skips the threshold; *focus* is appended to the
    summarizer's instruction.

    Returns True when history was compacted. On any failure (summary call
    errors, empty summary) leaves messages untouched — the cheap char-capping
    compress_context still runs afterwards as a backstop.
    """
    limit = get_context_limit(provider, config)
    key = calibration_key(provider, config)
    if not force and estimate_tokens(
        messages, tools, key=key
    ) < limit * AUTO_COMPACT_THRESHOLD:
        return False
    has_system = bool(messages) and messages[0].get("role") == "system"
    if not can_compact(messages):
        return False  # too little old history to be worth an LLM call
    start, cut = _compaction_span(messages)
    old = messages[start:cut]

    lines = []
    for message in old:
        text = _message_as_text(message)
        if not text:
            continue
        role = message.get("role", "")
        role = "tool result" if role == "tool" else role
        lines.append(f"{role}: {text[:2000]}")
    transcript = "\n".join(lines)
    if not transcript.strip():
        return False
    # Compaction is a side task: run it on the weak model when configured
    # (plan 2.7) so the main model's KV cache and VRAM stay untouched.
    if route is not None:
        summary_config = route.compactor.apply(route.router.config)
        if route.router.mode == "private":
            summary_config["local_only"] = "true"
    else:
        summary_fn, summary_config = side_task_fn(config, raw_fn, config)
        if summary_fn is None:
            return False
    summary_provider = str(
        (summary_config or {}).get("provider", provider) or provider
    ).lower()
    summary_limit = get_context_limit(summary_provider, summary_config)
    # Size the transcript for the side model, which may have a much smaller
    # context than the main model.
    transcript = truncate_middle(transcript, int(summary_limit * 2))
    summary_messages = [
        {"role": "system", "content": _COMPACT_SYSTEM_PROMPT + (
            f"\n\nGive particular attention to: {focus.strip()}"
            if focus and focus.strip() else ""
        )},
        {"role": "user", "content": transcript},
    ]
    try:
        checkpoint()
        response = (route.compact(summary_config, summary_messages) if route is not None
                    else summary_fn(summary_config, summary_messages, None))
    except Exception:
        return False
    if is_error_response(response):
        return False
    summary = (response.get("content") or "").strip()
    if not summary:
        return False

    kept_recent = _prepend_history_note(
        list(messages[cut:]), f"Summary:\n{summary}"
    )
    new_messages = ([messages[0]] if has_system else []) + kept_recent
    messages.clear()
    messages.extend(new_messages)
    return True


def summarize_message(message: dict, keep_images: bool = False) -> dict:
    """Char-capped copy of *message*. Images become ``[image: name]`` text
    unless *keep_images* (the current turn): base64 is never sliced."""
    content = message.get("content", "")
    if isinstance(content, str) and len(content) > 500:
        return {**message, "content": content[:200] + "\n...[compressed]...\n" + content[-100:]}
    if isinstance(content, list):
        blocks = []
        for block in content:
            if is_image_block(block):
                blocks.append(
                    block if keep_images
                    else {"type": "text", "text": placeholder(block)}
                )
                continue
            if isinstance(block, dict):
                text = block.get("text", block.get("content", ""))
                if isinstance(text, str) and len(text) > 500:
                    block = dict(block)
                    key = "text" if "text" in block else "content"
                    block[key] = text[:200] + "\n...[compressed]...\n" + text[-100:]
            blocks.append(block)
        return {**message, "content": blocks}
    return message


_DROPPED_NOTE = re.compile(
    r"\[Earlier conversation context\]\n(\d+) older messages were dropped to "
    r"fit the active model context window\.(?: (\d+) of them were from "
    r"earlier tool calls on the current request\.)?(?:\n\n|\Z)"
)


def _dropped_note(dropped: int, from_turn: int) -> str:
    text = (
        f"{dropped} older messages were dropped to fit the active model "
        "context window."
    )
    if from_turn:
        text += (
            f" {from_turn} of them were from earlier tool calls on the "
            "current request."
        )
    return text


def _take_dropped_note(message: dict) -> tuple:
    """(rest, dropped, from_turn): *message* without a leading drop note and
    the counts that note carried; *rest* is None when the note was the whole
    message. Folding the counts into the next note keeps repeated passes from
    stacking notes on the current request."""
    content = message.get("content")
    match = (
        _DROPPED_NOTE.match(content)
        if message.get("role") == "user" and isinstance(content, str)
        else None
    )
    if match is None:
        return message, 0, 0
    rest = content[match.end():]
    return (
        {**message, "content": rest} if rest else None,
        int(match.group(1)),
        int(match.group(2) or 0),
    )


def compress_context(
    messages: List[dict],
    tools: Optional[List[dict]],
    provider: str,
    config: Optional[dict] = None,
    *,
    _over_budget: Optional[_TurnCosts] = None,
) -> List[dict]:
    """Fit an over-budget request by giving up the oldest material first.

    Older history is char-capped, then dropped one whole group at a time (a
    tool call never loses its results); then the turn in progress gives up
    its earlier tool rounds the same way, and its latest round is capped.
    The user's own messages in the turn in progress go last, and the latest
    one is never dropped: the model must always see the request it is
    working on.
    """
    limit = get_context_limit(provider, config)
    key = calibration_key(provider, config)
    if _over_budget is None and estimate_tokens(messages, tools, key=key) <= limit:
        return messages
    has_system = bool(messages) and messages[0].get("role") == "system"
    system = [messages[0]] if has_system else []
    history = messages[len(system):]
    dropped = from_turn = 0
    if history:
        first, dropped, from_turn = _take_dropped_note(history[0])
        history = ([first] if first is not None else []) + history[1:]
    spans = _history_group_spans(history)
    turn = _current_turn_start(history)
    # The latest user message keeps its images when capped (base64 is never
    # sliced); older images collapse to placeholders.
    latest = max(
        (index for index, message in enumerate(history) if _is_user_request(message)),
        default=len(history),
    )
    older, rounds, asks = [], [], []
    for group, (begin, _end) in enumerate(spans):
        if begin < turn:
            older.append(group)
        elif _is_user_request(history[begin]):
            asks.append(group)
        else:
            rounds.append(group)
    last = len(spans) - 1
    steps = (
        [("cap", group) for group in older]
        + [("drop", group) for group in older if group != last]
        + [("cap", group) for group in rounds if group != last]
        + [("drop", group) for group in rounds if group != last]
        + [("cap", group) for group in rounds if group == last]
        + [("cap", group) for group in asks]
        + [("drop", group) for group in asks[:-1]]
    )
    groups = [history[begin:end] for begin, end in spans]
    ratio = get_chars_per_token(key)

    def message_cost(members):
        plain, images = without_payloads(members)
        size = _over_budget.json_chars if _over_budget else _json_chars
        return sum(map(size, plain)) / ratio + images * IMAGE_TOKENS

    costs = [message_cost(members) for members in groups]
    schema_chars = _over_budget.schema_chars if _over_budget else (
        _json_chars(tools) if tools else 0
    )
    total = message_cost(system) + schema_chars / ratio + sum(costs)
    in_turn = set(rounds)
    removed = set()

    def note_cost() -> float:
        if not dropped:
            return 0.0
        note = _prepend_history_note([], _dropped_note(dropped, from_turn))
        return _token_cost(note, key=key)

    for action, group in steps:
        if total + note_cost() <= limit:
            break
        if action == "drop":
            removed.add(group)
            total -= costs[group]
            dropped += len(groups[group])
            if group in in_turn:
                from_turn += len(groups[group])
            continue
        begin, end = spans[group]
        capped = [
            summarize_message(history[index], keep_images=index >= latest)
            for index in range(begin, end)
        ]
        cost = message_cost(capped)
        total += cost - costs[group]
        groups[group], costs[group] = capped, cost
    body = [
        message
        for group, members in enumerate(groups)
        if group not in removed
        for message in members
    ]
    if dropped:
        body = _prepend_history_note(body, _dropped_note(dropped, from_turn))
    return system + body


def canonical_tool_call(raw: dict, index: int) -> dict:
    """Coerce one tool call into the canonical OpenAI history shape."""
    fn = (raw or {}).get("function")
    if not isinstance(fn, dict):
        fn = {}
    name = fn.get("name") or (raw or {}).get("name") or ""
    if "arguments" in fn:
        args = fn["arguments"]
    elif "arguments" in (raw or {}):
        args = (raw or {})["arguments"]
    else:
        args = "{}"
    if isinstance(args, (dict, list)):
        args = json.dumps(args)
    elif args is None or not isinstance(args, str):
        args = json.dumps(args)
    if not args.strip():
        args = "{}"
    return {
        "id": str((raw or {}).get("id") or f"call_{index}"),
        "type": "function",
        "function": {"name": name, "arguments": args},
    }


def _existing_tool_call_ids(messages: List[dict]) -> set:
    ids = set()
    for message in messages:
        for tool_call in message.get("tool_calls") or []:
            if isinstance(tool_call, dict) and tool_call.get("id"):
                ids.add(str(tool_call["id"]))
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("id")
                ):
                    ids.add(str(block["id"]))
    return ids


def canonicalize_tool_calls(
    raw_tool_calls: Any, messages: Optional[List[dict]] = None
) -> List[dict]:
    """Canonicalize calls once, assigning collision-free IDs before execution."""
    if isinstance(raw_tool_calls, dict):
        raw_tool_calls = [raw_tool_calls]
    if not isinstance(raw_tool_calls, list):
        return []
    used = _existing_tool_call_ids(messages or [])
    canonical: List[dict] = []
    for index, raw in enumerate(raw_tool_calls):
        if not isinstance(raw, dict):
            raw = {"name": "", "arguments": raw}
        tool_call = canonical_tool_call(raw, index)
        tool_id = str(raw.get("id") or "")
        if not tool_id or tool_id in used:
            tool_id = f"call_{uuid.uuid4().hex}"
        tool_call["id"] = tool_id
        used.add(tool_id)
        canonical.append(tool_call)
    return canonical


def append_results_openai(messages: List[dict], response: dict, results: List[dict]):
    assistant_message: Dict[str, Any] = {"role": "assistant", "content": response.get("content") or ""}
    raw_tool_calls = response.get("tool_calls")
    if raw_tool_calls:
        assistant_message["tool_calls"] = [
            canonical_tool_call(tool_call, index)
            for index, tool_call in enumerate(raw_tool_calls)
            if isinstance(tool_call, dict)
        ]
    messages.append(assistant_message)
    for result in results:
        messages.append({"role": "tool", "tool_call_id": result["id"], "content": result["content"]})


def append_results_anthropic(messages: List[dict], response: dict, results: List[dict]):
    messages.append({
        "role": "assistant",
        "content": response.get("_anthropic_content", [{"type": "text", "text": response.get("content", "")}]),
    })
    messages.append({
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": result["id"], "content": result["content"]} for result in results],
    })


def has_anthropic_tool_use(message: dict) -> bool:
    return message.get("role") == "assistant" and isinstance(message.get("content"), list) and any(
        isinstance(block, dict) and block.get("type") == "tool_use" for block in message["content"]
    )


def is_anthropic_tool_result(message: dict) -> bool:
    return message.get("role") == "user" and isinstance(message.get("content"), list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in message["content"]
    )


def sanitize_anthropic_messages(messages: List[dict]):
    if not messages:
        return
    cleaned: List[dict] = []
    i = 0
    if messages[0].get("role") == "system":
        cleaned.append(messages[0])
        i = 1
    while i < len(messages):
        message = messages[i]
        if has_anthropic_tool_use(message):
            if i + 1 < len(messages) and is_anthropic_tool_result(messages[i + 1]):
                cleaned.extend([message, messages[i + 1]])
                i += 2
            else:
                i += 1
            continue
        if is_anthropic_tool_result(message):
            i += 1
            continue
        cleaned.append(message)
        i += 1
    if len(cleaned) != len(messages):
        messages.clear()
        messages.extend(cleaned)


def _tool_call_from_json_payload(payload, idx: int) -> Optional[dict]:
    """Build a tool_use block from a {"name": ..., "arguments": ...} dict.

    Returns None unless the payload looks exactly like a tool call (string
    name, only tool-call keys) so ordinary JSON replies aren't executed.
    """
    if not isinstance(payload, dict):
        return None
    name = payload.get("name")
    if not isinstance(name, str) or not name:
        return None
    if not ("arguments" in payload or "parameters" in payload):
        return None
    if not set(payload) <= {"name", "arguments", "parameters", "id"}:
        return None
    tool_input = payload.get("arguments", payload.get("parameters", {}))
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except json.JSONDecodeError:
            tool_input = {}
    if not isinstance(tool_input, dict):
        tool_input = {}
    return {
        "type": "tool_use",
        "id": str(payload.get("id") or f"json_tool_call_{idx}"),
        "name": name,
        "input": tool_input,
    }


# Claude-style XML tool calls. Observed live from qwen3.6 against an older
# local Ollama server: when the server drops/ignores the request's `tools`
# array, the model knows tool names only from the system prompt and
# improvises the Anthropic XML syntax it saw in training. Plan 0.5
# deliberately deleted the old loose `<tool_called .../>` regex path; this
# is a *different, real-world-observed* format and is recovered under strict
# guards: full well-formed wrapper required, and (at the chat_turn call
# site) the tool name must match a registered tool — prose is never executed.
_FN_CALLS_RE = re.compile(r"<function_calls>\s*(.*?)\s*</function_calls>", re.DOTALL)
_INVOKE_RE = re.compile(r'<invoke\s+name="([^"]+)"\s*>(.*?)</invoke>', re.DOTALL)
_PARAM_RE = re.compile(r'<parameter\s+name="([^"]+)"\s*>(.*?)</parameter>', re.DOTALL)


def _coerce_param_value(raw: str):
    """Parameter values arrive as text; keep strings but un-JSON obvious
    numbers/booleans/objects so schemas with typed params still work."""
    value = raw.strip()
    if value and (value[0] in "{[" or value in ("true", "false", "null")
                  or value.lstrip("-").replace(".", "", 1).isdigit()):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    return value


def _extract_claude_xml_blocks(raw: str, known_tools: Optional[set]) -> Optional[List[dict]]:
    if "<function_calls>" not in raw or "<invoke" not in raw:
        return None
    normalized: List[dict] = []
    for wrapper in _FN_CALLS_RE.finditer(raw):
        for invoke in _INVOKE_RE.finditer(wrapper.group(1)):
            name = invoke.group(1).strip()
            if not name:
                continue
            if known_tools is not None and name not in known_tools:
                continue  # never execute calls to tools that don't exist
            arguments = {
                param.group(1).strip(): _coerce_param_value(param.group(2))
                for param in _PARAM_RE.finditer(invoke.group(2))
                if param.group(1).strip()
            }
            normalized.append({
                "type": "tool_use",
                "id": f"xml_fn_call_{len(normalized) + 1}",
                "name": name,
                "input": arguments,
            })
    return normalized or None


def extract_textual_tool_use_blocks(
    text: str, known_tools: Optional[set] = None
) -> Optional[List[dict]]:
    """Guarded recovery of tool calls the serving layer failed to parse into
    structured tool_calls.

    Live testing showed qwen2.5-coder via Ollama emitting calls either as
    bare JSON content ({"name": ..., "arguments": {...}}) or inside
    <tool_call>...</tool_call> tags, and qwen3.6 on an older server emitting
    Claude-style <function_calls><invoke name=...> XML. All paths require a
    well-formed, tool-call-shaped payload; when *known_tools* is given, any
    recovered call naming an unregistered tool is rejected. Quoted prose and
    ordinary JSON answers are never executed. The old loose regex/
    ast.literal_eval paths remain removed (plan 0.5).
    """
    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw:
        return None

    xml_blocks = _extract_claude_xml_blocks(raw, known_tools)
    if xml_blocks:
        return xml_blocks

    # Bare JSON tool call: qwen2.5 via Ollama often emits the call as the
    # entire message content — {"name": ..., "arguments": {...}} — with no
    # wrapper tags, and Ollama passes it through unparsed.
    bare = raw
    if bare.startswith("```") and bare.endswith("```"):
        bare = bare.strip("`").strip()
        if "\n" in bare and bare.split("\n", 1)[0].strip().lower() in ("json", ""):
            bare = bare.split("\n", 1)[1].strip()
    if bare.startswith("{") and bare.endswith("}") or bare.startswith("[") and bare.endswith("]"):
        try:
            payload = json.loads(bare)
        except json.JSONDecodeError:
            payload = None
        candidates = payload if isinstance(payload, list) else [payload]
        normalized = []
        for candidate in candidates:
            block = _tool_call_from_json_payload(candidate, len(normalized) + 1)
            if block is None:
                normalized = []
                break
            normalized.append(block)
        if known_tools is not None:
            normalized = [b for b in normalized if b["name"] in known_tools]
        if normalized:
            return normalized

    # Parse qwen2.5/qwen3-style <tool_call>{"name": ..., "arguments": ...}</tool_call>
    # blocks. Qwen models emit these as plain text when the serving layer
    # fails to parse them into structured tool calls.
    if "<tool_call>" in raw:
        normalized = []
        for m in re.finditer(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", raw, re.DOTALL):
            try:
                payload = json.loads(m.group(1))
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            name = payload.get("name")
            if not isinstance(name, str) or not name:
                continue
            tool_input = payload.get("arguments", payload.get("parameters", {}))
            if isinstance(tool_input, str):
                try:
                    tool_input = json.loads(tool_input)
                except json.JSONDecodeError:
                    tool_input = {}
            if not isinstance(tool_input, dict):
                tool_input = {}
            normalized.append({
                "type": "tool_use",
                "id": f"qwen_tool_call_{len(normalized) + 1}",
                "name": name,
                "input": tool_input,
            })
        if known_tools is not None:
            normalized = [b for b in normalized if b["name"] in known_tools]
        if normalized:
            return normalized

    return None



def _ollama_wire_tool_calls(tool_calls: list) -> list:
    """Convert internal OpenAI-shaped tool_calls to Ollama's wire format.

    Ollama's /api/chat expects ``function.arguments`` to be a JSON *object*;
    sending the OpenAI-style JSON string makes the request fail to decode
    (or the model re-reads its own calls as garbage on the next round).
    """
    wire = []
    for tc in tool_calls or []:
        fn = (tc or {}).get("function", {})
        arguments = fn.get("arguments", {})
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError:
                arguments = {}
        if not isinstance(arguments, dict):
            arguments = {}
        wire.append({
            "function": {"name": fn.get("name", ""), "arguments": arguments},
        })
    return wire


def normalize_messages_for_provider(messages: list, provider: str) -> list:
    """Prepare messages for the target provider.

    For Anthropic: pass through as-is (fix None content).
    For OpenAI-compatible: keep native OpenAI tool messages (role=tool,
    assistant+tool_calls) intact so multi-turn tool use works.  Only
    convert Anthropic-style structured content blocks to plain text.
    For Ollama: additionally convert tool_calls arguments back to JSON
    objects and link tool results via tool_name.
    """
    if provider == "anthropic":
        # The raw/stream anthropic functions fold system-role messages into
        # the API's top-level system param (last one wins), so a mid-history
        # system note (e.g. a model-switch note) would silently REPLACE the
        # real system prompt. Keep only the leading system message as
        # system-role; turn later ones into ordinary context.
        cleaned = []
        for msg in messages:
            role = msg.get("role", "user")
            if role == "tool":
                continue
            if role == "system" and cleaned:
                cleaned.append({
                    "role": "user",
                    "content": "[conversation context]\n"
                               + str(msg.get("content") or ""),
                })
                continue
            if role == "assistant" and msg.get("tool_calls") and not str(msg.get("content", "")).strip():
                continue
            if role == "assistant" and msg.get("tool_calls"):
                cleaned.append({"role": "assistant", "content": msg.get("content", "")})
                continue
            out = dict(msg)
            if out.get("content") is None:
                out["content"] = ""
            cleaned.append(out)
        return cleaned

    normalized = []
    tool_names_by_id: dict = {}
    i = 0
    while i < len(messages):
        msg = messages[i]
        role = msg.get("role", "user")
        content = msg.get("content", "")

        # Keep OpenAI-format tool result messages as-is
        if role == "tool":
            if provider == "ollama":
                out = {"role": "tool", "content": msg.get("content") or ""}
                tool_name = tool_names_by_id.get(msg.get("tool_call_id", ""), "")
                if tool_name:
                    out["tool_name"] = tool_name
                normalized.append(out)
            else:
                normalized.append(msg)
            i += 1
            continue

        # Handle Anthropic-style structured content (list of blocks)
        if isinstance(content, list):
            has_tool = any(
                isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result")
                for b in content
            )
            text_parts = [
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            text_content = "\n".join(p for p in text_parts if p).strip()

            if not has_tool and any(is_image_block(b) for b in content):
                # A user turn with attachments stays a text+image block
                # list; each adapter converts images to its wire shape.
                normalized.append({"role": role, "content": [
                    b for b in content
                    if isinstance(b, dict) and b.get("type") in ("text", "image")
                ]})
                i += 1
                continue
            if has_tool and not text_content:
                # Pure Anthropic tool block — skip it and its tool_result pair
                i += 1
                if i < len(messages):
                    nxt = messages[i]
                    nxt_c = nxt.get("content", "")
                    if isinstance(nxt_c, list) and any(
                        isinstance(b, dict) and b.get("type") == "tool_result"
                        for b in nxt_c
                    ):
                        i += 1
                continue
            elif text_content:
                normalized.append({"role": role, "content": text_content})
                i += 1
                continue
            else:
                i += 1
                continue

        # Keep assistant messages with tool_calls (OpenAI native format)
        if role == "assistant" and msg.get("tool_calls"):
            clean = dict(msg)
            clean.pop("_responses_items", None)
            if clean.get("content") is None:
                clean["content"] = ""
            for tc in clean["tool_calls"]:
                fn = (tc or {}).get("function", {})
                if tc.get("id") and fn.get("name"):
                    tool_names_by_id[tc["id"]] = fn["name"]
            if provider == "ollama":
                clean["tool_calls"] = _ollama_wire_tool_calls(clean["tool_calls"])
            normalized.append(clean)
            i += 1
            continue

        # Regular text messages
        if content is None:
            content = ""
        if content.strip():
            normalized.append({"role": role, "content": content})
        i += 1
    if provider in ("ollama", "custom"):
        # Local Jinja templates generally require exactly one leading system
        # role. Convert legacy mid-history system notes into ordinary context
        # rather than sending an invalid role sequence.
        leading_system = None
        body = []
        for message in normalized:
            if message.get("role") != "system":
                body.append(message)
                continue
            text = str(message.get("content") or "")
            if leading_system is None and not body:
                leading_system = {"role": "system", "content": text}
            else:
                body.append({
                    "role": "user",
                    "content": f"[conversation context]\n{text}",
                })
        return ([leading_system] if leading_system else []) + body
    return normalized


def normalize_messages_on_switch(messages: list, new_provider: str):
    """Normalize message history in-place when switching providers mid-conversation.

    Drops tool execution pairs entirely so the new provider gets clean text context
    with no provider-specific artifacts the model might echo back.
    """
    system = messages[0] if messages and messages[0].get("role") == "system" else None
    cleaned = []
    if system:
        cleaned.append(system)

    msgs = messages[1 if system else 0:]
    i = 0
    while i < len(msgs):
        msg = msgs[i]
        role = msg.get("role", "user")
        content = msg.get("content", "")

        # Drop OpenAI-style tool-role messages entirely
        if role == "tool":
            i += 1
            continue

        # Handle structured content lists
        if isinstance(content, list):
            has_tool = any(
                isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result")
                for b in content
            )
            if has_tool:
                # Extract only text parts
                text_parts = [
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                content = "\n".join(p for p in text_parts if p).strip()
                if not content:
                    # Skip this message and the following tool_result user message if any
                    i += 1
                    if i < len(msgs):
                        nxt = msgs[i]
                        nxt_content = nxt.get("content", "")
                        if isinstance(nxt_content, list) and any(
                            isinstance(b, dict) and b.get("type") == "tool_result"
                            for b in nxt_content
                        ):
                            i += 1
                    continue
            elif any(is_image_block(b) for b in content):
                # Keep attachments across the switch; the new provider's
                # adapter converts canonical image blocks at request time.
                cleaned.append({"role": role, "content": [
                    b for b in content
                    if isinstance(b, dict) and b.get("type") in ("text", "image")
                ]})
                i += 1
                continue
            else:
                text_parts = [
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                content = "\n".join(p for p in text_parts if p).strip()
                if not content:
                    i += 1
                    continue

        if content is None:
            content = ""
        # Drop assistant messages that were pure tool calls (no text content)
        if role == "assistant" and msg.get("tool_calls") and not content.strip():
            i += 1
            continue

        if not content.strip():
            i += 1
            continue

        cleaned.append({"role": role, "content": content})
        i += 1

    messages.clear()
    messages.extend(cleaned)


def append_model_switch_note(
    messages: Optional[list],
    *,
    provider: str,
    model: str,
    config: dict,
    registry_name: str = "",
    cause: str = "",
) -> Optional[str]:
    """Record a committed mid-conversation model switch in the history.

    Field failure this fences off: after a switch, the new model kept
    trusting stale pre-switch turns (e.g. an earlier claim that only some
    other model was available) and misdescribed itself. One compact
    system-role note at the switch boundary tells it which model now
    serves the conversation and that older statements about the active
    model are stale. Persisted like any other message; the per-provider
    wire normalization already makes mid-history system notes safe
    (converted to context for providers that require a single leading
    system message).

    *cause* marks automatic switches: the fallback chain passes what
    failed (e.g. ``custom/gone-model failed``) and the note leads with
    "Model switched automatically (fallback after ...)" instead of the
    deliberate-switch lead. Only COMMITTED fallbacks note: candidates are
    trialed on a config copy and same-provider transient retries never
    switch, so neither reaches this function.

    Appends nothing at conversation start (no prior non-system turns:
    initial model selection isn't a switch) and skips an exact duplicate
    of the immediately preceding note (re-selecting the current model is
    not a boundary worth recording twice). Returns the note text, or
    None when nothing was appended.
    """
    if not messages or not any(
        m.get("role") != "system" for m in messages
    ):
        return None
    from .providers import get_custom_base_url, get_ollama_base_url

    if registry_name:
        adapter = "ollama adapter" if provider == "ollama" else "custom adapter"
        label = f"{registry_name}, {adapter}"
    else:
        label = provider
    base_url = ""
    if provider == "ollama":
        base_url = get_ollama_base_url(config)
    elif provider == "custom":
        base_url = get_custom_base_url(config)
    served_at = f" at {base_url}" if base_url else ""
    lead = (
        f"Model switched automatically (fallback after {cause})"
        if cause
        else "Model switched"
    )
    note = (
        f"{lead}: this conversation is now served by {model} "
        f"({label}){served_at}. Prior turns may reference a different "
        "active model; statements about the previously active model no "
        "longer describe the current one."
    )
    last = messages[-1]
    if last.get("role") == "system" and last.get("content") == note:
        return None
    messages.append({"role": "system", "content": note})
    return note


# ---------------------------------------------------------------------------
# Tool-call drift control (few-shot anchor + corrective reset)
# ---------------------------------------------------------------------------
#
# Small local models sometimes fall out of native function-calling and start
# emitting tool calls as *text* (bare JSON, <tool_call> tags, Claude XML,
# fenced json). The guarded recovery in chat_turn executes and re-stores the
# well-formed ones as structured tool_calls, so those replay correctly. The
# corrupting case is a *malformed* or unregistered-tool textual call: recovery
# declines it, it becomes the assistant reply, and it is persisted as plain
# prose. On the next turn the model sees its own "tool call" rendered as
# ordinary text with no structured tool_calls — and imitates it, compounding
# the drift ("once it starts it keeps doing it").
#
# Three defenses, all gated to local providers and all transient (never
# persisted into the saved conversation):
#   1. a tiny few-shot EXEMPLAR of a correct native tool call, prepended to
#      every local request so the model always has a good pattern to copy;
#   2. drift DETECTION (count textual tool calls this session) that escalates
#      to a corrective REMINDER injected into subsequent requests;
#   3. a manual reset (reset_tool_calling / the /resettools command) that
#      scrubs already-persisted textual-tool-call prose from history and forces
#      the reminder on the next turn.

LOCAL_PROVIDERS = ("ollama", "custom")

# After this many textual tool calls in a session, start appending the
# corrective reminder to requests (the exemplar is always present for local
# providers regardless).
DRIFT_REMINDER_THRESHOLD = 2

TOOL_CALL_REMINDER = (
    "Reminder: call tools ONLY through the native function-calling mechanism "
    "(structured tool calls). Do NOT write tool calls as text — no JSON "
    "objects, no <tool_call> tags, no <function_calls> XML, no fenced code "
    "blocks. Either call a tool natively or reply in plain prose."
)

TOOL_CALL_EXEMPLAR_INSTRUCTION = (
    "The following short exchange is a format example. Tool use must be sent "
    "through native structured tool_calls, never written as JSON/XML/text."
)

# Prefixes that mark content as a *textual* tool-call attempt rather than an
# ordinary reply (mirrors providers._TEXTUAL_TOOL_MARKERS).
_TEXTUAL_TOOL_CALL_PREFIXES = ("{", "[", "<tool_call", "<function_calls", "```")


def looks_like_textual_tool_call(text: str) -> bool:
    """True when *text* is (or clearly attempts to be) a tool call written as
    plain text rather than a native structured call.

    Conservative on purpose: a well-formed tool-call-shaped payload always
    counts (via extract_textual_tool_use_blocks with no registry filter), and
    a malformed one counts only when it both starts with a tool-call marker
    and carries name+arguments hints — so ordinary JSON answers or prose that
    merely contains braces are not misread as drift.
    """
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if extract_textual_tool_use_blocks(stripped, None):
        return True
    if stripped.startswith("<tool_call") or stripped.startswith("<function_calls"):
        return True
    if stripped.startswith(("{", "[", "```")) and '"name"' in stripped and (
        '"arguments"' in stripped or '"parameters"' in stripped
    ):
        return True
    return False


def build_tool_call_exemplar(provider: str) -> List[dict]:
    """A tiny synthetic user→assistant(native tool_call)→tool→assistant
    exchange demonstrating correct tool-calling, in the normalized wire shape
    for *provider*. Returns [] for non-local providers.

    Kept deliberately small (small local context budgets) and clearly framed
    as an example so it is never mistaken for real conversation history. It is
    only ever added to the per-request message list, never persisted.
    """
    if provider not in LOCAL_PROVIDERS:
        return []
    if provider == "ollama":
        # Ollama wire shape: arguments as a JSON object, results linked by
        # tool_name (see _ollama_wire_tool_calls).
        call = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "local_shell",
                        "arguments": {"command": "printf conch-tool-example"},
                    }
                }
            ],
        }
        result = {
            "role": "tool",
            "content": "conch-tool-example",
            "tool_name": "local_shell",
        }
    else:
        # OpenAI wire shape for custom endpoints: arguments MUST be a JSON
        # string and results link via tool_call_id — strict backends (e.g.
        # Moonshot Kimi behind OpenRouter) 400 on object-shaped arguments.
        call = {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "exemplar_call_0",
                "type": "function",
                "function": {
                    "name": "local_shell",
                    "arguments": "{\"command\": \"printf conch-tool-example\"}",
                },
            }],
        }
        result = {
            "role": "tool",
            "content": "conch-tool-example",
            "tool_call_id": "exemplar_call_0",
        }
    return [
        {"role": "user", "content": "(format example) print a marker"},
        call,
        result,
        {"role": "assistant", "content": "(format example) Marker printed."},
    ]


def _leading_system_count(messages: List[dict]) -> int:
    return 1 if messages and messages[0].get("role") == "system" else 0


def _append_leading_system_context(messages: List[dict], text: str) -> None:
    """Keep local chat templates to one leading system message."""
    if messages and messages[0].get("role") == "system":
        first = dict(messages[0])
        first["content"] = str(first.get("content") or "") + "\n\n" + text
        messages[0] = first
    else:
        messages.insert(0, {"role": "system", "content": text})


def apply_tool_call_scaffolding(
    send_messages: List[dict],
    provider: str,
    config: Optional[dict],
    chat_state=None,
    available_tool_names: Optional[set] = None,
) -> List[dict]:
    """Inject the few-shot exemplar (always, for local providers) and — when
    the session is drifting — the corrective reminder into a *copy-safe*
    per-request message list. Never touches persisted history.

    Gated to local providers. The exemplar can be disabled with config
    ``local_tool_exemplar = false``.
    """
    if provider not in LOCAL_PROVIDERS:
        return send_messages
    cfg = config or {}
    exemplar_enabled = str(cfg.get("local_tool_exemplar", "true")).strip().lower() not in (
        "false", "0", "no", "off",
    )
    if exemplar_enabled and (
        available_tool_names is None or "local_shell" in available_tool_names
    ):
        _append_leading_system_context(
            send_messages, TOOL_CALL_EXEMPLAR_INSTRUCTION
        )
        insert_at = _leading_system_count(send_messages)
        exemplar = build_tool_call_exemplar(provider)
        if exemplar:
            send_messages[insert_at:insert_at] = exemplar

    drift = 0
    force = False
    if chat_state is not None:
        drift = int(getattr(chat_state, "textual_tool_calls", 0) or 0)
        force = bool(getattr(chat_state, "force_tool_reminder", False))
    if force or drift >= DRIFT_REMINDER_THRESHOLD:
        _append_leading_system_context(send_messages, TOOL_CALL_REMINDER)
        if chat_state is not None:
            # One-shot force flag: consumed once the reminder is sent.
            chat_state.force_tool_reminder = False
    return send_messages


def note_textual_tool_call(chat_state) -> None:
    """Record that the model emitted a tool call as text (drift signal)."""
    if chat_state is None:
        return
    chat_state.textual_tool_calls = int(
        getattr(chat_state, "textual_tool_calls", 0) or 0
    ) + 1


def reset_tool_calling(messages: List[dict]) -> int:
    """Scrub persisted textual-tool-call prose from *messages* in place so it
    stops reinforcing drift on replay. Structured tool_calls (the correct
    form) are left untouched. Returns the number of messages removed."""
    kept: List[dict] = []
    removed = 0
    for msg in messages:
        if (
            msg.get("role") == "assistant"
            and not msg.get("tool_calls")
            and isinstance(msg.get("content"), str)
            and looks_like_textual_tool_call(msg["content"])
        ):
            removed += 1
            continue
        kept.append(msg)
    if removed:
        messages.clear()
        messages.extend(kept)
    return removed


# ---------------------------------------------------------------------------
# Weak-model side tasks (plan 2.7): run summaries/compaction on a small fast
# model (config: weak_model, optional weak_provider) instead of the chat model.
# ---------------------------------------------------------------------------

def weak_model_config(config: Optional[dict]) -> Optional[dict]:
    """Config copy pointing at the configured weak model, or None."""
    config = config or {}
    weak = str(config.get("weak_model", "") or "").strip()
    if not weak or config.get("_mission_isolated") is True:
        return None
    cfg = dict(config)
    provider = str(config.get("weak_provider", "") or config.get("provider", "") or "").lower()
    from .config import local_only_enabled
    from .plugins import is_plugin_id

    if is_plugin_id(provider) or is_plugin_id(config.get("provider")):
        # Side tasks must not redirect a prompt to or from a plugin route.
        return None

    if local_only_enabled(config, config.get("provider", "")) and provider not in (
        "ollama",
        "custom",
    ):
        return None
    cfg["provider"] = provider
    cfg["model"] = weak
    cfg["chat_model"] = weak
    from .providers import validate_model_for_provider

    verified, _ = validate_model_for_provider(provider, weak, cfg)
    if verified is not True:
        return None
    return cfg


def side_task_fn(config: Optional[dict], default_fn=None, default_config: Optional[dict] = None):
    """(raw_fn, config) to use for side tasks (titles, summaries, compaction):
    the weak model when configured, otherwise the provided defaults."""
    cfg = weak_model_config(config)
    if cfg is not None:
        from .providers import RAW_FNS
        fn = RAW_FNS.get(cfg["provider"])
        if fn is not None:
            return fn, cfg
    return default_fn, (default_config if default_config is not None else config)


def _graceful_exhaustion(
    config: dict,
    provider: str,
    raw_fn,
    messages: List[dict],
    total_usage: dict,
    reason: str,
) -> str:
    """Budget exhausted (plan 2.6): ask the model to summarize progress
    instead of returning a bare '[max tool call rounds reached]'."""
    fallback = f"[{reason} reached]"
    if raw_fn is None:
        return fallback
    prompt = (
        f"You've reached the {reason} for this turn and cannot call more "
        "tools. Summarize for the user: what you accomplished, key findings "
        "or partial results, and what remains to be done."
    )
    send = normalize_messages_for_provider(messages, provider)
    send.append({"role": "user", "content": prompt})
    try:
        checkpoint()
        response = raw_fn(config, send, None)
    except Exception:
        return fallback
    if is_error_response(response):
        if response.get("network_error") is True:
            total_usage["error"] = error_detail(response)
            total_usage["network_error"] = True
            total_usage.setdefault("tools_executed", False)
        return fallback
    usage = response.get("_usage", {})
    _add_cache_usage(total_usage, usage)
    total_usage["input_tokens"] += usage.get("input_tokens", 0)
    total_usage["output_tokens"] += usage.get("output_tokens", 0)
    content = (response.get("content") or "").strip()
    if not content:
        return fallback
    return f"{content}\n\n({reason} reached — reply to continue)"


def _latest_user_text(messages: List[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        # A turn with image attachments is text+image blocks; its text is
        # still the latest request (tool-result lists are not).
        if isinstance(content, list) and any(is_image_block(b) for b in content):
            return "\n".join(
                str(b.get("text", "")) for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
    return ""


def select_request_tools(
    tools: Optional[List[dict]],
    provider: str,
    messages: List[dict],
    provider_tool_limits: Dict[str, int],
    pinned_names=None,
    query: Optional[str] = None,
    config: Optional[dict] = None,
    *,
    _costs: Optional[_TurnCosts] = None,
) -> Optional[List[dict]]:
    """Select the exact tools offered to the model for this request.

    *pinned_names* are session pins (a skill's declared tools) that must
    survive the per-provider relevance cap alongside the built-in pins.
    *query* is the text relevance is judged against; it defaults to the
    latest user message.

    Every request re-sends the schemas, so beyond the provider's count cap
    they are held to TOOL_SCHEMA_BUDGET_FRACTION of the context budget
    (*config* sizes it): the pinned tools plus the most relevant others
    that fit. A large catalog must not crowd the conversation itself out.
    """
    from .tooling import PINNED_TOOL_NAMES

    costs = _costs or _TurnCosts()
    costs.schema_chars = 0
    if not tools:
        return None
    limit = provider_tool_limits.get(provider) or len(tools)
    ratio = get_chars_per_token(calibration_key(provider, config))
    budget = get_context_limit(provider, config) * TOOL_SCHEMA_BUDGET_FRACTION
    keys = tuple(map(_wire_key, tools))
    # Default JSON list framing: two brackets and n-1 ", " separators,
    # i.e. exactly two extra characters per schema for non-empty lists.
    sizes = {id(t): costs.json_chars(t, k) + 2 for t, k in zip(tools, keys)}
    total = sum(sizes[id(t)] for t in tools)
    if len(tools) <= limit and int(total / ratio) <= budget:
        costs.schema_chars = total
        return list(tools)

    pins = frozenset(PINNED_TOOL_NAMES).union(pinned_names or ())
    if query is None:
        query = _latest_user_text(messages)
    ranked, pinned = costs.rank(tools, query, pins, keys)
    pinned = pinned[:limit]
    used = sum(sizes[id(t)] for t in pinned)
    count = 0
    for tool in ranked:
        if count + len(pinned) >= limit:
            break
        candidate = used + sizes[id(tool)]
        if (count or pinned) and int(candidate / ratio) > budget:
            break
        used = candidate
        count += 1
    costs.schema_chars = used
    return ranked[:count] + pinned


def _tool_name(tool: dict) -> str:
    fn = tool.get("function", {}) if isinstance(tool, dict) else {}
    return str(fn.get("name") or "")


def _schema_type_matches(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _validate_schema_value(
    value: Any, schema: Any, path: str = "arguments", depth: int = 0
) -> Optional[str]:
    """Small dependency-free JSON Schema validator for tool inputs."""
    if not isinstance(schema, dict) or depth > 16:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return f"{path} contains a non-finite number"
    if "enum" in schema and value not in schema["enum"]:
        return f"{path} must be one of {schema['enum']!r}"
    alternatives = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(alternatives, list) and alternatives:
        errors = [
            _validate_schema_value(value, option, path, depth + 1)
            for option in alternatives
        ]
        if all(error is not None for error in errors):
            return errors[0]
        return None
    expected = schema.get("type")
    expected_types = expected if isinstance(expected, list) else [expected]
    expected_types = [item for item in expected_types if isinstance(item, str)]
    if expected_types and not any(
        _schema_type_matches(value, item) for item in expected_types
    ):
        return f"{path} must be {' or '.join(expected_types)}"
    if isinstance(value, dict):
        required = schema.get("required", [])
        if isinstance(required, list):
            missing = [key for key in required if key not in value]
            if missing:
                return f"{path} is missing required field(s): {', '.join(missing)}"
        properties = schema.get("properties", {})
        if isinstance(properties, dict):
            for key, item in value.items():
                if key in properties:
                    error = _validate_schema_value(
                        item, properties[key], f"{path}.{key}", depth + 1
                    )
                    if error:
                        return error
                elif schema.get("additionalProperties") is False:
                    return f"{path} contains unsupported field: {key}"
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        for index, item in enumerate(value):
            error = _validate_schema_value(
                item, schema["items"], f"{path}[{index}]", depth + 1
            )
            if error:
                return error
    return None


def parse_and_validate_tool_arguments(
    tool_call: dict, tool_definition: dict
) -> tuple:
    fn = tool_call.get("function", {})
    raw_arguments = fn.get("arguments")
    if isinstance(raw_arguments, str):
        if len(raw_arguments) > 262144:
            return None, "arguments exceed the 262144-character safety limit"

        def reject_constant(value):
            raise ValueError(f"non-JSON numeric constant {value}")

        def reject_duplicate_keys(pairs):
            parsed = {}
            for key, value in pairs:
                if key in parsed:
                    raise ValueError(f"duplicate object key {key!r}")
                parsed[key] = value
            return parsed

        try:
            arguments = json.loads(
                raw_arguments,
                parse_constant=reject_constant,
                object_pairs_hook=reject_duplicate_keys,
            )
        except (json.JSONDecodeError, ValueError, RecursionError) as exc:
            detail = getattr(exc, "msg", str(exc))
            if isinstance(exc, json.JSONDecodeError):
                detail += (f" at character {exc.pos} of "
                           f"{len(raw_arguments)}")
            return None, f"arguments are not valid JSON: {detail}"
    elif isinstance(raw_arguments, dict):
        arguments = raw_arguments
    else:
        return None, "arguments must be a JSON object"
    if not isinstance(arguments, dict):
        return None, "arguments must be a JSON object"
    try:
        normalized = json.dumps(
            arguments, ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError, RecursionError) as exc:
        return None, f"arguments are not valid JSON: {exc}"
    if len(normalized) > 262144:
        return None, "arguments exceed the 262144-character safety limit"
    parameters = (
        tool_definition.get("function", {}).get("parameters", {})
        if isinstance(tool_definition, dict)
        else {}
    )
    error = _validate_schema_value(arguments, parameters)
    return (None, error) if error else (arguments, None)


def _tool_batch_fingerprint(tool_calls: List[dict]) -> str:
    items = []
    for tool_call in tool_calls:
        fn = tool_call.get("function", {})
        raw = fn.get("arguments", "{}")
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
            raw = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
        except (json.JSONDecodeError, TypeError, ValueError):
            raw = str(raw)
        items.append((str(fn.get("name") or ""), raw))
    return json.dumps(items, ensure_ascii=False)


def _sync_anthropic_tool_call_ids(response: dict, tool_calls: List[dict]) -> None:
    blocks = response.get("_anthropic_content")
    if not isinstance(blocks, list):
        blocks = []
        if response.get("content"):
            blocks.append({"type": "text", "text": response["content"]})
        for tool_call in tool_calls:
            fn = tool_call.get("function", {})
            try:
                arguments = json.loads(fn.get("arguments", "{}"))
            except (json.JSONDecodeError, TypeError):
                arguments = {}
            blocks.append(
                {
                    "type": "tool_use",
                    "id": tool_call["id"],
                    "name": fn.get("name", ""),
                    "input": arguments,
                }
            )
    call_index = 0
    synced = []
    for block in blocks:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            if call_index >= len(tool_calls):
                continue
            block = dict(block)
            block["id"] = tool_calls[call_index]["id"]
            call_index += 1
        synced.append(block)
    response["_anthropic_content"] = synced


# Anthropic stop_reasons conch acts on normally: a finished turn, a hit token
# cap handled elsewhere, a stop sequence, or a (separately dispatched) tool
# call. Anything else (refusal, pause_turn, future reasons) with no reply is a
# signal conch must surface rather than drop.
_BENIGN_STOP_REASONS = frozenset({None, "end_turn", "stop_sequence", "tool_use"})


def response_has_undispatchable_signal(response: dict) -> bool:
    """True when an empty-reply, no-tool-call response still carried a concrete
    signal worth surfacing loudly: content blocks conch can't dispatch, a
    truncated tool call, or an unhandled stop_reason (e.g. refusal). A bare
    empty turn (end_turn / no blocks) returns False so it keeps its "nothing
    happened" meaning for callers that depend on it — e.g. the fleet plane,
    which treats an empty reply as a transient failure to retry. (Deliberately
    NOT keyed on output_tokens: a model can spend tokens and still legitimately
    render empty, and provider stubs stamp a nonzero count onto empty replies —
    the stop_reason / block metadata is the reliable discriminator.)"""
    if response.get("_unknown_blocks") or response.get("_tool_input_error"):
        return True
    stop_reason = response.get("_stop_reason")
    return stop_reason is not None and stop_reason not in _BENIGN_STOP_REASONS


def diagnose_undispatchable_response(
    response: dict, provider: str, model: str
) -> tuple:
    """Explain a model turn that produced neither displayable text nor a
    dispatchable tool call.

    Returns ``(one_line, shape)``: a single credential-free sentence naming
    the model and the reason (a ``stop_reason`` conch doesn't act on, content
    blocks it can't dispatch, or a truncated tool call), plus a compact dict
    of the raw response shape for debug logging. Conch's house rule is
    fail-loud: this is what replaces a silent ``[no response]`` whenever the
    model actually returned something conch couldn't turn into a reply.
    """
    model = model or response.get("_model") or "the model"
    stop_reason = response.get("_stop_reason")
    stop_details = response.get("_stop_details") or {}
    unknown = [b for b in (response.get("_unknown_blocks") or []) if b]
    tool_errs = response.get("_tool_input_error") or []
    usage = response.get("_usage") or {}
    out_tokens = usage.get("output_tokens", 0)

    shape = {
        "provider": provider,
        "model": model,
        "stop_reason": stop_reason,
        "stop_details": stop_details,
        "unknown_blocks": unknown,
        "tool_input_errors": tool_errs,
        "output_tokens": out_tokens,
    }

    # Priority order: the most specific, actionable reason wins, and the
    # chosen ``kind`` is what callers record (total_usage["undispatchable"]).
    if stop_reason == "refusal":
        kind = "refusal"
        category = (stop_details or {}).get("category")
        explanation = ((stop_details or {}).get("explanation") or "").strip()
        # Keep the first sentence; the API appends integrator boilerplate.
        explanation = explanation.split(". ", 1)[0].strip()
        cat = f" ({category})" if category else ""
        why = f": {explanation}" if explanation else ""
        line = (
            f"{model} refused this request{cat}{why} — it returned no text or "
            f"tool call (stop_reason=refusal)."
        )
    elif unknown:
        kind = "unknown_block"
        kinds = ", ".join(sorted(set(unknown)))
        line = (
            f"{model} returned content blocks conch cannot dispatch ({kinds}); "
            f"nothing was executed (stop_reason={stop_reason or 'unknown'})."
        )
    elif tool_errs:
        kind = "truncated_tool"
        names = ", ".join(
            sorted({e.get("name", "") for e in tool_errs if e.get("name")})
        ) or "a tool call"
        line = (
            f"{model} sent a tool call ({names}) whose arguments conch could "
            f"not parse — likely truncated (stop_reason="
            f"{stop_reason or 'unknown'}); raise max_tokens and retry."
        )
    elif stop_reason == "max_tokens":
        kind = "max_tokens"
        line = (
            f"{model} hit the output-token limit before producing a reply "
            f"(stop_reason=max_tokens); raise max_tokens and retry."
        )
    else:
        kind = "empty"
        line = (
            f"{model} returned an empty response with no text or tool call "
            f"(stop_reason={stop_reason or 'unknown'}, "
            f"{out_tokens} output tokens)."
        )
    shape["kind"] = kind
    return line, shape


def _add_cache_usage(total_usage: dict, usage: dict) -> None:
    """Carry prompt-cache counters (Anthropic) into the turn totals so cost
    can price cached input at its discounted rate. ``input_tokens`` already
    includes them: it stays the full prompt size for gauges/calibration."""
    for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
        value = usage.get(key)
        if value:
            total_usage[key] = total_usage.get(key, 0) + value


def _after_tool_use(name: str, arguments: dict, result_text: str,
                    config: Optional[dict], changed_path: Optional[str] = None,
                    cwd: Optional[str] = None, *,
                    changed_paths: Optional[List[str]] = None,
                    after_edit=None) -> str:
    """The tool result the model sees, after the edit -> diagnostics loop.

    A successful edit runs the configured ``post_edit_check`` for each
    changed file and appends each exit status and capped output.
    Then the ``post_tool_use`` hook runs (with that result) and its
    output, capped, is appended too, labelled, so a hook can feed the
    model diagnostics. Both are user-configured; neither asks."""
    from .filetools import cap_check_output, run_post_edit_check
    from .policy import evaluate_required_policy
    from .tooling import run_hook

    for path in changed_paths or ((changed_path,) if changed_path else ()):
        checkpoint()
        check = run_post_edit_check(config, path, cwd)
        if check:
            result_text += "\n\n" + check
        if after_edit is not None:
            # An automatic diagnostic is still a tool access. A hook may
            # veto it, but cannot redirect this check to an unrelated file.
            payload = {"tool": "code_intel",
                       "arguments": {"action": "diagnostics", "path": str(path)}}
            if not evaluate_required_policy("pre_tool_use", payload).allowed:
                continue
            allowed, rewrite = run_hook("pre_tool_use", payload, config)
            if allowed and not rewrite:
                checkpoint()
                findings = after_edit(path)
                if findings:
                    result_text += "\n\n" + cap_check_output(findings)
    ok, hook_out = run_hook(
        "post_tool_use",
        {"tool": name, "arguments": arguments, "result": result_text},
        config,
    )
    hook_out = cap_check_output(str(hook_out or ""))
    if hook_out:
        status = "" if ok else " (hook exited non-zero)"
        result_text += f"\n\n[post_tool_use hook output{status}]\n{hook_out}"
    return result_text


@contextlib.contextmanager
def serialized_agent_execution():
    """Serialize inference/agent state that is still process-global."""
    with serialized_execution():
        yield


def _serialized_agent_turn(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        # Policy, cwd, and tool clients are session-scoped now (see
        # conch.session.AgentSession), but inference and the terminal are
        # still shared process resources — one local model server's KV cache,
        # one stdout/stderr for streaming output. Serialize turns until the
        # mission kernel introduces real concurrency on top of sessions.
        # RLock permits same-thread delegation.
        with serialized_agent_execution():
            return fn(*args, **kwargs)

    return wrapped


@_serialized_agent_turn
def chat_turn(
    config: dict,
    provider: str,
    raw_fn,
    messages: List[dict],
    tools: Optional[List[dict]],
    tool_map: Dict[str, Any],
    builtin_clients: Dict[str, Any],
    max_tool_rounds: int = 0,
    chat_state=None,
    on_token=None,
    input_fn=None,
    steering_fn=None,
    evaluation=None,
    route=None,
) -> tuple:
    """Returns (reply_text, usage_info) where usage_info is a dict with
    input_tokens, output_tokens, and model. Failed requests report network_error
    and whether any tools_executed (including dispatches that raised).

    ``max_tool_rounds=0`` continues until completion, cancellation or another
    safety limit. Positive values impose an explicit round cap. Context is
    compacted independently of the number of tool rounds.

    When *on_token* is a callable, the reply is streamed token-by-token
    through that callback instead of blocking behind a spinner.

    ``steering_fn() -> list[str]`` atomically consumes pending user guidance.
    Poll only at safe boundaries; finish an active request or tool, then
    replace unexecuted tool calls with explicit results before adding guidance.
    """
    from .providers import STREAM_FNS, PROVIDER_TOOL_LIMITS
    from .plugins import extension, is_plugin_id

    plugin_provider = is_plugin_id(provider)

    if evaluation is not None:
        config = evaluation.configure(config, provider)
        if chat_state is not None or steering_fn is not None or on_token is not None:
            raise EvaluationError("harness", "Evaluation requires fresh state and nonstreaming requests")
        if raw_fn is None:
            raise EvaluationError("unsupported", "Evaluation provider has no request adapter")
        # Both maps contain caller-supplied fixture clients, never MCP bootstrap.
        builtin_clients = dict(tool_map, **(builtin_clients or {}))
        tool_map = {}

    stream_printer = getattr(on_token, "__self__", None)
    ui_stream = (
        stream_printer
        if isinstance(stream_printer, StreamPrinter) and stream_printer._ui is not None
        else None
    )
    total_usage = {"input_tokens": 0, "output_tokens": 0, "model": ""}
    # Optional per-turn token budget, independent of the round limit.
    try:
        token_budget = int(config.get("turn_token_budget", 0) or 0)
    except (TypeError, ValueError):
        token_budget = 0
    try:
        max_identical_batches = max(
            2, int(config.get("max_identical_tool_batches", 3) or 3)
        )
    except (TypeError, ValueError):
        max_identical_batches = 3
    try:
        max_parallel_tool_calls = max(
            1, int(config.get("max_parallel_tool_calls", 16) or 16)
        )
    except (TypeError, ValueError):
        max_parallel_tool_calls = 16
    previous_batch = ""
    identical_batches = 0
    # Skills can raise a finite round budget, but must not turn an unlimited
    # foreground session into a bounded one.
    round_budget = int(max_tool_rounds)
    _round = -1

    # Tool relevance follows the whole turn: the request that started it plus
    # any guidance. Terse guidance alone ("shorter") must not swap the toolset.
    relevance = [_latest_user_text(messages)]
    costs = _TurnCosts()
    # Replay encrypted reasoning only on this turn's original OpenAI route.
    # Never attach it to durable history, summaries or another provider.
    response_items = {}
    verification = None
    if evaluation is None and config.get("auto_verify") == "docker":
        from .verification import Verification

        verification = Verification(config)

    def take_steering() -> List[dict]:
        # Blank guidance carries no instruction and providers reject it.
        guidance = [
            {"role": "user", "content": text}
            for text in (steering_fn() if steering_fn is not None else [])
            if isinstance(text, str) and text.strip()
        ]
        relevance.extend(message["content"] for message in guidance)
        return guidance

    while True:
        checkpoint()
        _round += 1
        wanted = int(getattr(chat_state, "requested_tool_rounds", 0) or 0)
        if 0 < round_budget < wanted:
            print(
                f"  \033[2m(tool round budget raised to {wanted} for this "
                f"turn by a skill's declared rounds)\033[0m",
                file=sys.stderr,
            )
            round_budget = wanted
        if round_budget and _round >= round_budget:
            if evaluation is not None:
                raise EvaluationError("limit", "Evaluation turn round budget exhausted")
            break
        if (
            token_budget
            and _round
            and total_usage["input_tokens"] + total_usage["output_tokens"] >= token_budget
        ):
            if evaluation is not None:
                raise EvaluationError("limit", "Evaluation turn token budget exhausted")
            print(
                f"  \033[33m⚠ Turn token budget ({token_budget:,}) exhausted — "
                f"summarizing progress\033[0m",
                file=sys.stderr,
            )
            return (
                _graceful_exhaustion(config, provider, raw_fn, messages,
                                     total_usage, "token budget"),
                total_usage,
            )
        messages.extend(take_steering())
        if provider == "anthropic":
            sanitize_anthropic_messages(messages)
        if chat_state and getattr(chat_state, "needs_tool_refresh", False):
            tools = chat_state.tools
            chat_state.needs_tool_refresh = False
        send_tools = tools
        if evaluation is None:
            costs.next_round()
            send_tools = select_request_tools(
                tools, provider, messages, PROVIDER_TOOL_LIMITS,
                getattr(chat_state, "pinned_tools", None),
                query="\n".join(relevance), config=config, _costs=costs,
            )
            # Both compaction gates inspect the same history. Re-measure
            # only if the summarizer actually replaced it.
            limit = get_context_limit(provider, config)
            key = calibration_key(provider, config)
            estimate = costs.estimate(messages, key)
            if raw_fn is not None and estimate >= limit * AUTO_COMPACT_THRESHOLD:
                try:
                    compacted = auto_compact(
                        messages, send_tools, provider, config, raw_fn, force=True, route=route
                    )
                except Exception:
                    compacted = False
                if compacted:
                    print("  \033[2m(older history auto-compacted)\033[0m", file=sys.stderr)
                    estimate = costs.estimate(messages, key)
            if estimate > limit:
                messages[:] = compress_context(
                    messages, send_tools, provider, config, _over_budget=costs
                )
                if provider == "anthropic":
                    sanitize_anthropic_messages(messages)
        send_messages = normalize_messages_for_provider(messages, provider)
        if (route is not None and route.system_prompt and send_messages
                and send_messages[0].get("role") == "system"):
            send_messages[0] = dict(send_messages[0], content=route.system_prompt)

        # Keep model-facing self-knowledge accurate after fallback and after a
        # local server reports its loaded context. This is request-scoped so
        # persisted history remains portable.
        from .prompts import build_self_description

        active_model = config.get(
            "chat_model", config.get("model", "")
        )
        if response_items and provider == "openai":
            for message in send_messages:
                calls = message.get("tool_calls")
                if calls:
                    items = response_items.get((active_model, calls[0].get("id")))
                    if items:
                        message["_responses_items"] = items
        if evaluation is None:
            _append_leading_system_context(
                send_messages,
                "[Current runtime state] "
                + build_self_description(
                    provider, active_model, config
                ),
            )

        # Few-shot tool-call anchor + corrective reminder for local models
        # (transient: added to the request only, never persisted).
        available_tool_names = {
            _tool_name(tool) for tool in (send_tools or []) if _tool_name(tool)
        }
        send_messages = apply_tool_call_scaffolding(
            send_messages,
            provider,
            config,
            chat_state,
            available_tool_names,
        )

        # Re-inject the plan scratchpad every round (plan 2.5) — it lives
        # outside compactable history so it survives auto-compaction.
        todo_client = (builtin_clients or {}).get("todo_list") if evaluation is None else None
        todo_block = todo_client.render() if hasattr(todo_client, "render") else ""
        if todo_block:
            _append_leading_system_context(send_messages, todo_block)

        from .guidance import append_recall, current_turn, request_guidance
        audit = current_turn(messages) if evaluation is None else None
        preferences = request_guidance(messages) if audit else ""
        if audit and audit.memory:
            append_recall(send_messages, audit.memory)
        if preferences:
            _append_leading_system_context(send_messages, preferences)

        stream_fn = STREAM_FNS.get(provider) if on_token else None
        guidance = take_steering()
        messages.extend(guidance)
        send_messages.extend(guidance)
        checkpoint()
        if evaluation is not None:
            evaluation.begin_call(config, provider)
        _call_started = time.monotonic()
        if stream_fn:
            response = stream_fn(config, send_messages, send_tools if send_tools else None, on_token)
        else:
            with Spinner("Thinking"):
                response = raw_fn(config, send_messages, send_tools if send_tools else None)

        if evaluation is not None:
            evaluation.observe(response)
            evaluation.record_attempts(response.get("_evaluation_attempts", response.get("tool_calls")))
            evaluation.check_deadline()
            if response.get("_unknown_blocks"):
                raise EvaluationError("unsupported", "Evaluation provider returned unsupported native content")
            if is_error_response(response):
                evaluation.provider_error(error_detail(response))
        usage = response.get("_usage", {})
        _add_cache_usage(total_usage, usage)
        total_usage["input_tokens"] += usage.get("input_tokens", 0)
        total_usage["output_tokens"] += usage.get("output_tokens", 0)
        total_usage["model"] = response.get("_model", total_usage["model"])
        record_call_timing(total_usage, usage, time.monotonic() - _call_started)
        # Calibrate char->token estimates against the provider's real prompt
        # token count (Ollama reports prompt_eval_count on every response).
        if evaluation is None and usage.get("input_tokens"):
            record_token_calibration(
                costs.calibration_chars(send_messages),
                usage["input_tokens"],
                calibration_key(provider, config),
            )
        if is_error_response(response) and on_token is not None:
            sp = getattr(on_token, "__self__", None)
            if isinstance(sp, StreamPrinter):
                sp.end_waiting()
                if ui_stream is not None:
                    ui_stream.reset()
        if is_error_response(response):
            # Retry once on same provider with 1s backoff (transient errors:
            # rate limits, 5xx, connection refused/timeout, missing model)
            if is_transient_error(error_detail(response)):
                print(
                    "  \033[33m\u26a0 Transient error, retrying in "
                    "1s...\033[0m",
                    file=sys.stderr,
                )
                time.sleep(1)
                guidance = take_steering()
                messages.extend(guidance)
                send_messages.extend(guidance)
                checkpoint()
                _call_started = time.monotonic()
                if stream_fn:
                    response = stream_fn(
                        config, send_messages, send_tools, on_token
                    )
                else:
                    with Spinner("Retrying"):
                        response = raw_fn(config, send_messages, send_tools)
                usage = response.get("_usage", {})
                _add_cache_usage(total_usage, usage)
                total_usage["input_tokens"] += usage.get("input_tokens", 0)
                total_usage["output_tokens"] += usage.get("output_tokens", 0)
                total_usage["model"] = response.get(
                    "_model", total_usage["model"]
                )
                record_call_timing(
                    total_usage, usage, time.monotonic() - _call_started
                )
                if is_error_response(response) and ui_stream is not None:
                    ui_stream.reset()
            if is_error_response(response) and retry_after_key_reload(
                provider, config, error_detail(response)
            ):
                # A rotated key landed in the env file after this session
                # started (conch keys set / rotate): one retry with it.
                from .providers import api_key_env_for
                print(
                    f"  \033[33m\u26a0 {api_key_env_for(provider, config)} changed"
                    " in the conch env file — retrying with the new key\033[0m",
                    file=sys.stderr,
                )
                guidance = take_steering()
                messages.extend(guidance)
                send_messages.extend(guidance)
                checkpoint()
                _call_started = time.monotonic()
                if stream_fn:
                    response = stream_fn(config, send_messages, send_tools, on_token)
                else:
                    with Spinner("Retrying with the new key"):
                        response = raw_fn(config, send_messages, send_tools)
                usage = response.get("_usage", {})
                _add_cache_usage(total_usage, usage)
                total_usage["input_tokens"] += usage.get("input_tokens", 0)
                total_usage["output_tokens"] += usage.get("output_tokens", 0)
                total_usage["model"] = response.get("_model", total_usage["model"])
                record_call_timing(total_usage, usage, time.monotonic() - _call_started)
                if is_error_response(response) and ui_stream is not None:
                    ui_stream.reset()
            if is_error_response(response):
                err_detail = error_detail(response)
                from .providers import RAW_FNS, DEFAULT_API_KEY_ENVS, get_fallback_chain
                # Structural errors (invalid request shape, auth) won't be fixed
                # by switching to another model on the same provider.
                _structural = is_structural_error(err_detail)
                current_model = config.get("chat_model", config.get("model", ""))
                # Routed turns have a closed set of authorized endpoints. Never
                # escape it or change model halfway through a tool transaction.
                pinned = route is not None or config.get("_mission_isolated") is True
                fallback_chain = [] if pinned else get_fallback_chain(provider, current_model, config)
                if _structural:
                    fallback_chain = [
                        (p, m, s) for p, m, s in fallback_chain if p != provider
                    ]
                if fallback_chain:
                    # With nothing to fall back to, the final failure line
                    # below already carries this detail; do not print it twice.
                    print(f"  \033[33m⚠ {err_detail}\033[0m", file=sys.stderr)
                if is_auth_error(err_detail):
                    print(
                        "  \033[2m(in this session: /keys set <NAME> saves and"
                        " verifies a new key without restarting)\033[0m",
                        file=sys.stderr,
                    )
                failed_provider = provider
                failed_model = current_model
                for fb_provider, fb_model, needs_ctx_switch in fallback_chain:
                    fb_fn = RAW_FNS.get(fb_provider)
                    if not fb_fn:
                        continue
                    # Registry-sourced candidates carry a namespaced name
                    # (llamaidx/provider/model); resolve flavor + base_url
                    # + verbatim model id and route through the existing
                    # adapter via config overrides. No new inference code.
                    fb_overrides = None
                    if fb_model.startswith("llamaidx/"):
                        from .llamaidx import (
                            llamaidx_selection_overrides,
                            resolve_llamaidx_model,
                        )

                        registry_entry = resolve_llamaidx_model(fb_model, config)
                        if registry_entry is None or registry_entry.get("degraded"):
                            continue
                        fb_overrides = llamaidx_selection_overrides(registry_entry)
                    if needs_ctx_switch and sys.stdin.isatty():
                        print(
                            f"  \033[1;33m⚠ {failed_provider}/{failed_model} failed.\033[0m",
                            file=sys.stderr,
                        )
                        _input = input_fn or input
                        try:
                            answer = _input(
                                f"  \033[1;33mSwitch to {fb_provider}/{fb_model}? [y/N]\033[0m "
                            ).strip().lower()
                        except (EOFError, KeyboardInterrupt):
                            answer = ""
                        if answer not in ("y", "yes"):
                            continue
                    else:
                        print(
                            f"  \033[33m⚠ {failed_provider}/{failed_model} failed, trying {fb_provider}/{fb_model}\033[0m",
                            file=sys.stderr,
                        )
                    fb_config = dict(config)
                    fb_config["provider"] = fb_provider
                    fb_config["api_key_env"] = DEFAULT_API_KEY_ENVS.get(fb_provider, "")
                    fb_config["chat_model"] = fb_model
                    fb_config["model"] = fb_model
                    if fb_overrides:
                        fb_config.update(fb_overrides)
                    messages.extend(take_steering())
                    if needs_ctx_switch:
                        normalize_messages_on_switch(messages, fb_provider)
                    fb_messages = normalize_messages_for_provider(messages, fb_provider)
                    fb_tools = select_request_tools(
                        tools, fb_provider, messages, PROVIDER_TOOL_LIMITS,
                        getattr(chat_state, "pinned_tools", None),
                        query="\n".join(relevance),
                        config=fb_config, _costs=costs,
                    )
                    fb_tool_names = {
                        _tool_name(tool)
                        for tool in (fb_tools or [])
                        if _tool_name(tool)
                    }
                    _append_leading_system_context(
                        fb_messages,
                        "[Current runtime state] "
                        + build_self_description(
                            fb_provider, fb_model, fb_config
                        ),
                    )
                    fb_messages = apply_tool_call_scaffolding(
                        fb_messages,
                        fb_provider,
                        fb_config,
                        chat_state,
                        fb_tool_names,
                    )
                    if todo_block:
                        _append_leading_system_context(
                            fb_messages, todo_block
                        )
                    if preferences:
                        _append_leading_system_context(fb_messages, preferences)
                    if audit and audit.memory:
                        append_recall(fb_messages, audit.memory)
                    checkpoint()
                    _call_started = time.monotonic()
                    with Spinner(f"Retrying with {fb_provider}/{fb_model}"):
                        response = fb_fn(fb_config, fb_messages, fb_tools)
                    if not is_error_response(response):
                        provider = fb_provider
                        config["provider"] = fb_provider
                        config["api_key_env"] = DEFAULT_API_KEY_ENVS.get(fb_provider, "")
                        config["chat_model"] = fb_model
                        config["model"] = fb_model
                        if fb_overrides:
                            config.update(fb_overrides)
                        # This is the COMMIT point: the mutated config now
                        # serves every subsequent turn (failed candidates
                        # only ever touched the fb_config copy), so record
                        # the switch boundary in the persisted history.
                        append_model_switch_note(
                            messages,
                            provider=fb_provider,
                            model=config.get("chat_model", fb_model),
                            config=config,
                            registry_name=(
                                fb_model
                                if fb_model.startswith("llamaidx/")
                                else ""
                            ),
                            cause=f"{failed_provider}/{failed_model} failed",
                        )
                        stream_fn = STREAM_FNS.get(provider) if on_token else None
                        raw_fn = RAW_FNS.get(provider)
                        send_messages = fb_messages
                        send_tools = fb_tools
                        usage = response.get("_usage", {})
                        _add_cache_usage(total_usage, usage)
                        total_usage["input_tokens"] += usage.get(
                            "input_tokens", 0
                        )
                        total_usage["output_tokens"] += usage.get(
                            "output_tokens", 0
                        )
                        total_usage["model"] = response.get(
                            "_model", total_usage["model"]
                        )
                        record_call_timing(
                            total_usage, usage,
                            time.monotonic() - _call_started,
                        )
                        if usage.get("input_tokens"):
                            record_token_calibration(
                                costs.calibration_chars(send_messages),
                                usage["input_tokens"],
                                calibration_key(provider, config),
                            )
                        break
                    failed_provider, failed_model = fb_provider, fb_model
            if is_error_response(response):
                # Retry and every fallback failed. Never persist the error
                # text: report it and keep the session alive for a retry.
                final_detail = error_detail(response)
                if provider == "ollama" and is_connection_error(final_detail):
                    from .providers import get_ollama_base_url
                    print(
                        f"  \033[31m✗ Ollama server unreachable at "
                        f"{get_ollama_base_url(config)} — check the server, then "
                        f"send your message again\033[0m",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"  \033[31m✗ {provider} request failed: {final_detail}\033[0m\n"
                        f"  \033[2m(nothing saved — send your message again to retry)\033[0m",
                        file=sys.stderr,
                    )
                # Let the caller know the turn failed so it can preflight the
                # backend before the next one (plan 3.3).
                total_usage["error"] = final_detail
                total_usage["network_error"] = response.get("network_error") is True
                total_usage.setdefault("tools_executed", False)
                return "", total_usage
        if ui_stream is not None and not ui_stream._full_text:
            # A raw fallback answered without streaming. Put its prose on the
            # live surface before guidance is taken, so the transcript shows
            # the reply above the guidance that followed it.
            unstreamed = response.get("content") or ""
            if unstreamed and not looks_like_textual_tool_call(unstreamed):
                ui_stream.feed(unstreamed)
        guidance = take_steering()
        raw_tool_calls = response.get("tool_calls")
        if (raw_tool_calls and config.get("_mission_isolated") is True and token_budget
                and total_usage["input_tokens"] + total_usage["output_tokens"] >= token_budget):
            # Once the provider reports exhaustion no proposed mutation or
            # extra summary request may escape the work reservation.
            total_usage["error"] = "Mission token budget exhausted before tool dispatch"
            return "", total_usage
        too_many_tool_calls = (
            isinstance(raw_tool_calls, list)
            and len(raw_tool_calls) > max_parallel_tool_calls
        )
        if too_many_tool_calls:
            raw_tool_calls = raw_tool_calls[:max_parallel_tool_calls]
            total_usage["tool_protocol_error"] = (
                f"more than {max_parallel_tool_calls} parallel tool calls"
            )
        tool_calls = canonicalize_tool_calls(raw_tool_calls, messages)
        if tool_calls:
            response["tool_calls"] = tool_calls
            if provider == "anthropic":
                _sync_anthropic_tool_call_ids(response, tool_calls)
            elif provider == "openai" and response.get("_responses_items"):
                model = config.get("chat_model", config.get("model", ""))
                response_items[model, tool_calls[0]["id"]] = response["_responses_items"]
        if on_token is not None:
            sp = getattr(on_token, "__self__", None)
            if hasattr(sp, "end_waiting"):
                sp.end_waiting()
        if not tool_calls:
            reply = response.get("content") or ""
            textual = looks_like_textual_tool_call(reply)
            if textual:
                if evaluation is not None:
                    attempted = extract_textual_tool_use_blocks(reply, None)
                    evaluation.record_attempts(attempted or [{"name": "[malformed textual tool call]", "arguments": reply}])
                    raise EvaluationError("limit", "Evaluation model emitted a non-native tool request")
                note_textual_tool_call(chat_state)
                total_usage["tool_protocol_error"] = (
                    "model emitted a textual tool call"
                )
                print(
                    "  \033[33m⚠ rejected textual tool call; nothing "
                    "executed\033[0m",
                    file=sys.stderr,
                )
                reply = (
                    "The model emitted a textual tool call, so Conch did not "
                    "execute it. Use a verified native tool-calling model and "
                    "check the inference server's chat template."
                )
            elif not reply.strip() and response_has_undispatchable_signal(response):
                # Fail loud: the model actually returned something conch
                # couldn't turn into a reply or a tool call — a refusal or
                # other unhandled stop_reason, an unknown content block, or
                # a truncated tool call. Name it instead of a silent
                # [no response] (the failure the user hit with
                # claude-opus-5-5's refusal stop_reason). A genuinely empty
                # turn (end_turn / no stop metadata, no blocks) still returns
                # "" so callers that treat that as "nothing happened" — e.g.
                # the fleet plane's transient-failure retry — keep working.
                detail, shape = diagnose_undispatchable_response(
                    response, provider,
                    total_usage.get("model") or response.get("_model") or "",
                )
                logger.debug(
                    "undispatchable model response: %s",
                    json.dumps(shape, default=str),
                )
                print(f"  \033[33m⚠ {detail}\033[0m", file=sys.stderr)
                if not guidance:
                    total_usage["undispatchable"] = shape.get("kind", "empty")
                    reply = detail
            if guidance:
                # The caller persists only the eventual final reply. Retain a
                # real completed answer as intermediate context; an empty or
                # rejected one must not enter history (providers refuse empty
                # assistant turns, and textual calls teach the model drift).
                if not textual and reply.strip():
                    messages.append({"role": "assistant", "content": reply})
                messages.extend(guidance)
                if ui_stream is not None:
                    ui_stream.reset()
                continue
            from .tooling import run_hook

            if verification and verification.status in ("failed", "unverified"):
                reply = f"[Automatic verification: {verification.status}]\n{reply}"
            if evaluation is None:
                run_hook("on_turn_end", {"reply": reply}, config)
            return reply, total_usage

        if ui_stream is not None:
            # Commit this round before approvals and tool output.
            ui_stream.reset()

        fingerprint = _tool_batch_fingerprint(tool_calls)
        if fingerprint == previous_batch:
            identical_batches += 1
        else:
            previous_batch = fingerprint
            identical_batches = 1

        tool_definitions = {
            _tool_name(tool): tool
            for tool in (send_tools or [])
            if _tool_name(tool)
        }
        allowed_tool_names = set(tool_definitions)
        round_result_budget = 32768 if evaluation is not None else max(
            256,
            int(
                get_context_limit(provider, config)
                * get_chars_per_token(calibration_key(provider, config))
                * TOOL_RESULT_BUDGET_FRACTION
            ),
        )
        store = ((builtin_clients or {}).get("read_result")
                 if evaluation is None and "read_result" in allowed_tool_names else None)
        capture = round_result_budget
        if store is not None:
            from .result_store import CAPTURE_CHARS
            capture = max(capture, CAPTURE_CHARS)
        for key, client in (builtin_clients or {}).items():
            if hasattr(client, "set_result_budget"):
                if client is store:
                    client.set_result_budget(max(1, round_result_budget // len(tool_calls)))
                elif key in ("read_file", "edit_file", "write_file", "grep", "glob"):
                    client.set_result_budget(capture)
                elif key == "local_shell" and hasattr(client, "set_capture_budget"):
                    client.set_result_budget(round_result_budget)
                    client.set_capture_budget(capture)
                else:
                    client.set_result_budget(round_result_budget)
        remaining_result_budget = round_result_budget
        remaining_result_count = len(tool_calls)
        results = []
        round_paths = []
        edit_result = None

        def add_result(tool_call: dict, result_text: Any) -> None:
            nonlocal remaining_result_budget, remaining_result_count
            share = max(
                1,
                remaining_result_budget // max(1, remaining_result_count),
            )
            tool_name = tool_call.get("function", {}).get("name", "")
            if store is not None and tool_name != "read_result":
                bounded = store.bound(tool_name, str(result_text), share)
            else:
                bounded = truncate_middle(str(result_text), share)
            results.append(
                {"id": tool_call["id"], "content": bounded}
            )
            remaining_result_budget = max(
                0, remaining_result_budget - len(bounded)
            )
            remaining_result_count = max(0, remaining_result_count - 1)

        if identical_batches >= max_identical_batches and not guidance:
            reason = (
                "Rejected repeated identical tool-call batch; inspect the "
                "previous results and choose a different next action."
            )
            for tool_call in tool_calls:
                add_result(tool_call, reason)
            if provider == "anthropic":
                append_results_anthropic(messages, response, results)
            else:
                append_results_openai(messages, response, results)
            if identical_batches > max_identical_batches:
                return (
                    "Stopped this turn because the model repeatedly requested "
                    "the same tool calls without making progress.",
                    total_usage,
                )
            continue

        if too_many_tool_calls and not guidance:
            reason = (
                f"Rejected tool batch: the model exceeded the "
                f"{max_parallel_tool_calls}-call per-round safety limit."
            )
            for tool_call in tool_calls:
                add_result(tool_call, reason)
            if provider == "anthropic":
                append_results_anthropic(messages, response, results)
            else:
                append_results_openai(messages, response, results)
            continue

        from concurrent.futures import ThreadPoolExecutor
        from contextvars import copy_context

        from .filetools import FileToolsClient
        from .policy import REQUIRED_POLICY, evaluate_required_policy
        from .tooling import get_hook_command, run_hook

        def execute(tool_call, name, arguments, activity, future=None):
            """Only the file I/O may run off-thread; settle everything in order."""
            nonlocal edit_result
            result_text = "Tool execution interrupted."
            is_error = True
            try:
                tool_failed = False
                changed_path = changed_paths = None
                if future is None:
                    checkpoint()
                try:
                    if name in builtin_clients:
                        from .plugins import active_plugin, plugin_owner

                        owner = plugin_owner("session_tool", name) or plugin_owner("mission_tool", name)
                        if owner and not active_plugin(owner):
                            raise PermissionError(f"Plugin {owner} is no longer enabled")
                        total_usage["tools_executed"] = True
                        raw_result = (
                            future.result() if future is not None
                            else builtin_clients[name].call_tool(name, arguments)
                        )
                        tool_failed = bool(raw_result.get("isError"))
                        changed_path = raw_result.get("changed_path")
                        if name in ("code_intel", "edit_file"):
                            changed_paths = raw_result.get("changed_paths")
                        if verification and name in ("code_intel", "edit_file", "write_file"):
                            if changed_paths or (changed_path and not tool_failed):
                                round_paths.extend(changed_paths or [changed_path])
                                edit_result = len(results)
                        content_blocks = raw_result.get("content", [])
                        if isinstance(content_blocks, list):
                            result_text = "\n".join(
                                str(
                                    block.get("text", block.get("content", ""))
                                    if isinstance(block, dict)
                                    else block
                                )
                                for block in content_blocks
                            ).strip()
                        else:
                            result_text = str(content_blocks)
                    elif name in tool_map:
                        if evaluation is not None:
                            raise EvaluationError("harness", "Evaluation tools must be explicit fixture clients")
                        total_usage["tools_executed"] = True
                        if audit and audit.gates:
                            execution = mcp_mod.execute_tool_result(tool_map, name, arguments)
                            result_text = execution.content
                            tool_failed = not execution.ok or bool((execution.raw or {}).get("isError"))
                        elif activity is not None:
                            result_text = mcp_mod.execute_tool(tool_map, name, arguments)
                        else:
                            with Spinner(f"Running {name}"):
                                result_text = mcp_mod.execute_tool(tool_map, name, arguments)
                    else:
                        result_text = (
                            f"Error: {name} is no longer connected. Refresh tools "
                            "and try again."
                        )
                except EvaluationError:
                    raise
                except AgentsCancelled:
                    raise
                except KeyboardInterrupt:
                    tool_failed = True
                    result_text = "Tool execution cancelled by user."
                    if activity is None:
                        print(f"  \033[33m⚠ {name} cancelled\033[0m", file=sys.stderr)
                    if current_controller() is not None:
                        raise
                except Exception as exc:
                    tool_failed = True
                    result_text = f"Error executing {name}: {exc}"
                    if activity is None:
                        print(
                            f"  \033[31m✗ {name} failed: {exc}\033[0m",
                            file=sys.stderr,
                        )
                result_text = str(result_text or "(no output)")
                if evaluation is None:
                    result_text = _after_tool_use(
                        name, arguments, result_text, config,
                        changed_path=None if tool_failed else changed_path,
                        changed_paths=changed_paths,
                        cwd=getattr(builtin_clients.get(name), "cwd", None),
                        after_edit=(
                            getattr(builtin_clients.get("code_intel"), "after_edit", None)
                            if (changed_path or changed_paths) and "code_intel" in allowed_tool_names
                            else None
                        ),
                    )
                if activity is None:
                    is_error = result_text.startswith("Error") or "error" in result_text[:50].lower()
                    _print_tool_result(result_text, verbose=_verbose_tools, error=is_error)
                else:
                    # A read of a source line containing "error" is not a failure.
                    is_error = (
                        tool_failed
                        or result_text.startswith(("Error:", "Error executing ", "Error reading "))
                        or result_text.startswith((
                            "User declined", "User did not approve", "Refused:",
                            "Command interrupted", "Background tasks cannot prompt",
                        ))
                        or "was interrupted by the user" in result_text[:100]
                    )
                if audit and audit.gates:
                    success = not (tool_failed or is_error or result_text.startswith((
                        "User declined", "User did not approve", "Refused:", "Command interrupted",
                        "Background tasks cannot prompt", "Sandbox unavailable:", "Command failed:",
                    )))
                    audit.actions.append((name, success))
                add_result(tool_call, result_text)
            except KeyboardInterrupt:
                result_text = "Tool execution cancelled by user."
                is_error = True
                raise
            except BaseException:
                is_error = True
                raise
            finally:
                if activity is not None:
                    _print_tool_result(
                        result_text, verbose=_verbose_tools, error=is_error, activity=activity,
                        name=name, arguments=arguments,
                    )

        # A window is admitted as a unit, never a backlog of future work.
        # Keep the cap small: each search may itself launch a subprocess.
        read_limit = min(4, max_parallel_tool_calls, len(tool_calls))
        reads = []
        superseded = (
            "Not executed: superseded by new user guidance. "
            "Reconsider the next action using the guidance below."
        )

        def flush_reads():
            if not reads:
                return
            checkpoint()
            guidance.extend(take_steering())
            if guidance:
                while reads:
                    queued, _, _, activity = reads.pop(0)
                    if activity is not None:
                        _print_tool_result(superseded, verbose=_verbose_tools, activity=activity)
                    add_result(queued, superseded)
                return
            if len(reads) == 1:
                execute(*reads.pop())
                return
            with ThreadPoolExecutor(max_workers=len(reads)) as pool:
                futures = [
                    pool.submit(copy_context().run, builtin_clients[name].parallel_read,
                                name, arguments)
                    for _, name, arguments, _ in reads
                ]
                for future in futures:
                    execute(*reads.pop(0), future=future)

        def admit(tool_call):
            checkpoint()
            if evaluation is not None:
                evaluation.check_deadline()
            fn = tool_call.get("function", {})
            name = str(fn.get("name") or "")
            arguments = argument_error = None
            if name in allowed_tool_names:
                arguments, argument_error = parse_and_validate_tool_arguments(
                    tool_call, tool_definitions[name]
                )
            # Never infer safety from a name or an MCP annotation. Hooks can
            # rewrite arguments or change the filesystem between two reads.
            client = (builtin_clients or {}).get(name)
            parallel = (
                read_limit > 1 and evaluation is None and not guidance
                and not (audit and audit.gates)
                and arguments is not None and type(client) is FileToolsClient
                and not REQUIRED_POLICY.names()
                and not get_hook_command("pre_tool_use", config)
                and not get_hook_command("post_tool_use", config)
                and client.can_parallel_read(name, arguments)
            )
            if reads and not parallel:
                flush_reads()
                checkpoint()
            guidance.extend(take_steering())
            if guidance:
                flush_reads()
                add_result(tool_call, superseded)
                return
            if name not in allowed_tool_names:
                result_text = (
                    f"Rejected tool call: {name or '(missing name)'} was not "
                    "offered to the model for this request."
                )
                print(
                    f"  \033[33m⚠ blocked unoffered tool "
                    f"{name or '(missing name)'}\033[0m",
                    file=sys.stderr,
                )
                add_result(tool_call, result_text)
                return
            if argument_error:
                result_text = f"Rejected tool arguments for {name}: {argument_error}"
                print(
                    f"  \033[33m⚠ invalid arguments for {name}: "
                    f"{argument_error}\033[0m",
                    file=sys.stderr,
                )
                add_result(tool_call, result_text)
                return
            activity = _print_tool_preview(name, arguments, verbose=_verbose_tools)
            result_text = "Tool execution interrupted."
            try:
                if audit and audit.gates:
                    refusal = audit.deny(name)
                    if refusal:
                        result_text = refusal
                        add_result(tool_call, refusal)
                        return
                decision = evaluate_required_policy(
                    "pre_tool_use", {"tool": name, "arguments": arguments}
                )
                if not decision.allowed:
                    flush_reads()
                    result_text = (
                        "Denied by required policy: "
                        f"{decision.reason or decision.check or 'no reason given'}"
                    )
                    if activity is None:
                        print(
                            f"  \033[33m⚠ {name} denied by required policy\033[0m",
                            file=sys.stderr,
                        )
                    add_result(tool_call, result_text)
                    return
                allowed, hook_out = (True, "") if evaluation is not None else run_hook(
                    "pre_tool_use", {"tool": name, "arguments": arguments}, config
                )
                if not allowed or hook_out:
                    flush_reads()
                    parallel = False
                if not allowed:
                    reason = hook_out or "blocked by pre_tool_use hook"
                    result_text = f"Blocked by pre_tool_use hook: {reason}"
                    if activity is None:
                        print(f"  \033[33m⚠ {name} blocked by hook\033[0m", file=sys.stderr)
                    add_result(tool_call, result_text)
                    return
                if hook_out:
                    try:
                        rewritten = json.loads(hook_out)
                    except json.JSONDecodeError:
                        rewritten = None
                    if not isinstance(rewritten, dict):
                        result_text = (
                            f"Rejected tool call {name}: pre_tool_use hook returned "
                            "invalid replacement arguments."
                        )
                        add_result(tool_call, result_text)
                        return
                    rewrite_error = _validate_schema_value(
                        rewritten,
                        tool_definitions[name]
                        .get("function", {})
                        .get("parameters", {}),
                    )
                    if rewrite_error:
                        result_text = (
                            f"Rejected rewritten arguments for {name}: "
                            f"{rewrite_error}"
                        )
                        add_result(tool_call, result_text)
                        return
                    if rewritten != arguments:
                        decision = evaluate_required_policy(
                            "pre_tool_use", {"tool": name, "arguments": rewritten}
                        )
                        if not decision.allowed:
                            result_text = ("Denied by required policy after rewrite: "
                                           f"{decision.reason or decision.check or 'no reason given'}")
                            add_result(tool_call, result_text)
                            return
                    arguments = rewritten
                    print("  \033[2m(arguments rewritten by pre_tool_use hook)\033[0m",
                          file=sys.stderr)
                if name == "edit_file" and "patch" in arguments and "write_file" not in allowed_tool_names:
                    from .filetools import patch_requires_write

                    if patch_requires_write(arguments["patch"]):
                        result_text = "Refused: creating files in a patch requires write_file."
                        add_result(tool_call, result_text)
                        return
                if name == "code_intel" and (
                        "read_file" not in allowed_tool_names or
                        (arguments.get("apply") and "edit_file" not in allowed_tool_names)):
                    result_text = "Refused: code navigation requires read_file; applying changes also requires edit_file."
                    add_result(tool_call, result_text)
                    return
                # An operator may revoke a native provider while its request
                # waits for policy or approval. Do not start a new tool for it.
                if plugin_provider and extension("provider", provider) is not raw_fn:
                    add_result(tool_call, "Not executed: plugin provider revoked.")
                    return
                admitted = (tool_call, name, arguments, activity)
                activity = None  # execute now owns the terminal row
                if parallel:
                    reads.append(admitted)
                else:
                    execute(*admitted)
            finally:
                if activity is not None:
                    _print_tool_result(
                        result_text, verbose=_verbose_tools, error=True, activity=activity,
                        name=name, arguments=arguments,
                    )

        try:
            for tool_call in tool_calls:
                admit(tool_call)
                if len(reads) == read_limit:
                    flush_reads()
            flush_reads()
        finally:
            # An interrupted window must not strand rows on the live surface.
            for _, _, _, activity in reads:
                if activity is not None:
                    _print_tool_result(
                        "Tool execution interrupted.", verbose=_verbose_tools,
                        error=True, activity=activity,
                    )
        if edit_result is not None:
            summary_args = {"files": len(set(round_paths))}
            activity = _print_tool_preview("verify", summary_args, verbose=_verbose_tools)
            try:
                evidence = verification.check(round_paths, builtin_clients, allowed_tool_names, checkpoint)
            finally:
                _print_tool_result(verification.summary, verbose=_verbose_tools, activity=activity,
                                   name="verify", arguments=summary_args,
                                   error=verification.status != "passed")
            total_usage["verification"] = verification.status
            # Keep the outcome visible even if a large diff used up its share.
            item = results[edit_result]
            header, _, details = evidence.partition("] ")
            item["content"] = truncate_middle(
                f"{header}]\n{item['content']}\n\n{details}", len(item["content"]) + remaining_result_budget,
            )
        if provider == "anthropic":
            append_results_anthropic(messages, response, results)
        else:
            append_results_openai(messages, response, results)
        guidance.extend(take_steering())
        messages.extend(guidance)
        if verification and verification.exhausted and not guidance:
            return ("Stopped at the automatic repair limit.\n" + verification.summary, total_usage)
        if guidance:
            # A superseded proposal is not a repeated execution attempt.
            previous_batch = ""
            identical_batches = 0
    if evaluation is not None:
        raise EvaluationError("limit", "Evaluation turn round budget exhausted")
    # Round budget exhausted: summarize progress instead of a bare marker
    # (plan 2.6).
    print(
        f"  \033[33m⚠ Tool round budget ({round_budget}) exhausted — "
        f"summarizing progress\033[0m",
        file=sys.stderr,
    )
    return (
        _graceful_exhaustion(config, provider, raw_fn, messages, total_usage,
                             "tool round budget"),
        total_usage,
    )

