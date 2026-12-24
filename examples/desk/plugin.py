"""Install this directory with `conch plugin install PATH --trust`, restart,
then use /provider plugin:desk:words. This is a deterministic word counter,
not a language model. Try `show plan` to request the ordinary plan tool.
"""
from __future__ import annotations

import re
from collections import Counter

from conch.plugin_api import ContextSource, PluginAPI, ProviderReply, ProviderRequest, Theme, ToolCall


def register(api: PluginAPI) -> None:
    api.provider("words", complete, models={"word-report": 32768})
    api.theme("night", Theme(
        foreground="#f0f5fc", background="#102030", muted="#acc4db", rule="#7b93aa",
        accent="#94d6ff", highlight="#ffdf93", success="#98f8ba", error="#ff978e",
        warning="#ffb08a", status="#91e2f4",
    ), description="Cool blue with amber highlights")
    api.context_strategy("short-first", shortest_first)


def shortest_first(sources: tuple[ContextSource, ...]) -> tuple[int, ...]:
    """Fit more complete attachments before Conch clips to its shared budget."""
    return tuple(sorted(range(len(sources)), key=lambda i: len(sources[i].text)))


def complete(request: ProviderRequest) -> ProviderReply:
    # This provider consumes only the last text. Its tokenizer counts words;
    # the empty input and a structured tool call each count as one symbol.
    last = request.messages[-1]
    text = last.get("content") or ""
    if last["role"] == "user":
        text = text.partition("\n\n[context] Current date/time:")[0]
    words = Counter(re.findall(r"\w+", text.casefold()))
    count = sum(words.values())
    size = max(1, count)
    if last["role"] == "tool":
        answer = "Plan: " + text
    elif text.strip().casefold() == "show plan":
        if any(t["function"]["name"] == "todo_list" for t in request.tools):
            return ProviderReply(size, 1, calls=(ToolCall("todo_list", {"action": "list"}),))
        answer = "Plan unavailable: todo_list was not offered."
    else:
        top = ", ".join(f"{word} ({count})" for word, count in words.most_common(3))
        answer = f"Words: {count}; distinct: {len(words)}. Most frequent: {top or 'none'}."
    tokens = 0
    for tokens, match in enumerate(re.finditer(r"\w+", answer), 1):
        if tokens == request.max_output_tokens:
            answer = answer[:match.end()]
            break
    return ProviderReply(size, tokens, text=answer)
