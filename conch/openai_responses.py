"""Stateless OpenAI Responses wire format. No server-side conversation IDs."""

from __future__ import annotations

import json

from .render import emit_generation_detail


def _content(content):
    """Convert already-wired Chat text/image parts to Responses input parts."""
    if not isinstance(content, list):
        return content or ""
    parts = []
    for part in content:
        if part["type"] == "image_url":
            image = part["image_url"]
            parts.append({"type": "input_image", "image_url": image["url"],
                          "detail": image.get("detail", "auto")})
        elif part["type"] == "text":
            parts.append({"type": "input_text", "text": part["text"]})
        else:
            raise ValueError("Unsupported OpenAI Responses input part")
    return parts


def _function_call(call, item=None):
    fn = call["function"]
    arguments = fn["arguments"]
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments)
    if item and (item["call_id"], item["name"], item["arguments"]) == (
        call["id"], fn["name"], arguments
    ):
        return item
    return {"type": "function_call", "call_id": call["id"],
            "name": fn["name"], "arguments": arguments}


def input_items(messages: list) -> list:
    items = []
    for message in messages:
        role = message["role"]
        if role == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                          "output": _content(message.get("content"))})
            continue
        replay = message.get("_responses_items") if role == "assistant" else None
        if not replay and not message.get("tool_calls"):
            items.append({"role": role, "content": _content(message.get("content"))})
            continue
        calls = iter(message.get("tool_calls") or ())
        if replay:
            # Replay in original order, including interleaved reasoning and
            # assistant phase. Runtime may cap calls or replace colliding IDs.
            for item in replay:
                if item["type"] == "function_call":
                    call = next(calls, None)
                    if call is not None:
                        items.append(_function_call(call, item))
                elif item["type"] == "reasoning" or (
                    item["type"] == "message" and item.get("role") == "assistant"
                ):
                    items.append(item)
        elif message.get("content"):
            items.append({"role": role, "content": _content(message.get("content"))})
        items.extend(_function_call(call) for call in calls)
    return items


def read_stream(events, on_token, feed_text) -> dict:
    """Only a terminal response can authorize dispatch, never argument deltas.

    response.completed carries the full ordered output, including function
    arguments, reasoning, item IDs and usage. Do not concatenate snapshots
    with deltas or treat a dropped connection as a completed turn.
    """
    streamed = False
    for event in events:
        kind = event.get("type", "")
        if kind == "error" or event.get("error"):
            return {"error": event.get("error") or event}
        if kind in ("response.failed", "response.incomplete", "response.cancelled",
                    "response.completed"):
            response = event.get("response") or {}
            status = kind.removeprefix("response.")
            if status != "completed":
                response["status"] = status
            elif not streamed and not response.get("error"):
                for item in response.get("output") or ():
                    if item.get("type") == "message":
                        for text in _message_text(item):
                            feed_text(text)
            return response
        if kind in ("response.output_text.delta", "response.refusal.delta"):
            feed_text(event["delta"])
            streamed = True
        elif kind == "response.reasoning_summary_text.delta":
            emit_generation_detail(on_token, "reasoning", event["delta"])
        elif kind == "response.output_item.added" and event["item"]["type"] == "function_call":
            emit_generation_detail(on_token, "progress", "Generating tool call")
    raise ValueError("OpenAI Responses stream ended without a terminal response")


def _message_text(item):
    for part in item["content"]:
        if part["type"] == "output_text":
            yield part["text"]
        elif part["type"] == "refusal":
            yield part["refusal"]
        else:
            raise ValueError("Unsupported OpenAI Responses message part")


def parse(data: dict) -> dict:
    """Translate one terminal response, rejecting incomplete tool batches."""
    error = data.get("error")
    if error:
        if isinstance(error, dict):
            error = error.get("message") or error.get("code") or "OpenAI Responses error"
        raise ValueError(str(error))
    status = data.get("status", "completed")
    if status != "completed":
        reason = (data.get("incomplete_details") or {}).get("reason")
        raise ValueError(f"OpenAI response {status}" + (f": {reason}" if reason else ""))
    text = []
    calls = []
    output = data.get("output") or []
    for item in output:
        if item.get("status") not in ("completed", None):
            raise ValueError("Incomplete OpenAI Responses output item")
        kind = item["type"]
        if kind == "message":
            text.extend(_message_text(item))
        elif kind == "function_call":
            if not all(isinstance(item.get(k), str) and item[k].strip()
                       for k in ("call_id", "name", "arguments")):
                raise ValueError("Malformed OpenAI Responses function call")
            calls.append({"id": item["call_id"], "type": "function", "function": {
                "name": item["name"], "arguments": item["arguments"],
            }})
        elif kind != "reasoning":
            raise ValueError(f"Unsupported OpenAI Responses output item: {kind}")
    if not calls and not any(text):
        raise ValueError("OpenAI Responses returned neither text nor function calls")
    return {"role": "assistant", "content": "".join(text), "tool_calls": calls or None,
            "_responses_items": output}


def usage(data: dict) -> dict:
    """Prompt and output totals already include cached and reasoning tokens."""
    counts = data.get("usage") or {}
    result = {}
    for key in ("input_tokens", "output_tokens"):
        value = counts.get(key)
        result[key] = value if type(value) is int and value > 0 else 0
    inputs = counts.get("input_tokens_details") or {}
    outputs = counts.get("output_tokens_details") or {}
    for key, value in (("cache_read_input_tokens", inputs.get("cached_tokens")),
                       ("cache_creation_input_tokens", inputs.get("cache_write_tokens")),
                       ("reasoning_tokens", outputs.get("reasoning_tokens"))):
        if type(value) is int and value > 0:
            result[key] = value
    return result
