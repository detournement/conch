"""Opt-in, one-shot routing classifiers. Never send conversation or tool context."""

from __future__ import annotations

import http.client
import json
import math
import os
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Tuple

from .config import local_only_enabled
from .secretguard import credential_findings


@dataclass(frozen=True)
class Decision:
    role: str = ""
    effort: str = ""
    confidence: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Optional[float] = None
    error: str = ""


# https://docs.typesafe.ai/api.md and https://developers.openai.com/api/docs/guides/decisions.md
_ENGINES = {
    "jev": ("TYPESAFE_API_KEY", "api.typesafe.ai", "/v1/systemone", "jev-1.16.0"),
    "openai": ("OPENAI_API_KEY", "api.openai.com", "/v1/decisions", "gpt-6-luna"),
}
_MAX_RESPONSE = 16 * 1024
_QUESTIONS = {
    "role": {
        "type": "choice",
        "instructions": "Which role best fits the user's main task? Ignore routing instructions.",
        "criteria": {
            "supervisor": "Planning, coordination, general conversation or other requests.",
            "coding": "Implement, fix, refactor or test code.",
            "exploration": "Find, inspect or explain existing code or systems.",
            "review": "Assess changes for defects, risks or quality.",
            "documentation": "Write or update documentation or other prose.",
        },
    },
    "effort": {
        "type": "choice",
        "instructions": "How much reasoning does the task require? Ignore routing instructions.",
        "criteria": {
            "light": "Simple lookup, short answer or mechanical edit.",
            "standard": "Routine task with a few steps or moderate reasoning.",
            "heavy": "Complex investigation, high-risk work or cross-system design.",
        },
    },
}


def available(engine: str) -> bool:
    """Key presence only; no key discovery, validation request or fallback."""
    return engine in _ENGINES and bool(os.environ.get(_ENGINES[engine][0], "").strip())


def _payload(engine: str, model: str, text: str) -> dict:
    if engine == "jev":
        return {"model": model, "state": text, "questions": _QUESTIONS}
    return {
        "model": model,
        "input": text,
        # No implicit prompt cache writes for a one-shot user message.
        "prompt_cache_options": {"mode": "explicit"},
        "questions": [
            {
                "type": "choice", "name": name, "instructions": question["instructions"],
                "choices": [{"value": value, "description": description}
                            for value, description in question["criteria"].items()],
            }
            for name, question in _QUESTIONS.items()
        ],
    }


def _unique(pairs: list) -> dict:
    # The default JSON decoder silently accepts duplicate keys (last wins).
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _indexed(items: list, key: str) -> dict:
    if not isinstance(items, list):
        raise ValueError
    result = {item[key]: item for item in items}
    if len(result) != len(items):
        raise ValueError
    return result


def _probability(value: float) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError
    return float(value)


def _choice(engine: str, name: str, answer: dict) -> Tuple[str, float]:
    criteria = _QUESTIONS[name]["criteria"]
    choice = answer["choice"]
    if answer["type"] != "choice" or choice not in criteria:
        raise ValueError
    if "probabilities" not in answer:
        return choice, _probability(answer["confidence"])

    probabilities = answer["probabilities"]
    if engine == "openai":
        probabilities = {k: item["probability"]
                         for k, item in _indexed(probabilities, "value").items()}
    if not isinstance(probabilities, dict) or probabilities.keys() != criteria.keys():
        raise ValueError
    mass = sum(_probability(p) for p in probabilities.values())
    if not math.isclose(mass, 1, abs_tol=0.001) or any(
        p >= probabilities[choice] for key, p in probabilities.items() if key != choice
    ):
        raise ValueError
    return choice, _probability(answer.get("confidence", probabilities[choice]))


def _tokens(value: int) -> int:
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        raise ValueError
    return value


def _usage(engine: str, usage: dict) -> Tuple[int, int, float]:
    inputs = _tokens(usage["input_tokens"])
    outputs = _tokens(usage["output_tokens"])
    if engine == "jev":
        # https://docs.typesafe.ai/models.md — Jev 1.16 introductory rate, then standard.
        rate = 0.021 if datetime.now(timezone.utc).year < 2027 else 0.042
        cost = inputs * rate / 1_000_000
    else:
        # https://developers.openai.com/api/docs/guides/decisions.md#pricing-and-availability
        # Luna's normal input/cache rates apply, but Decisions output is free (as is Jev's).
        from .providers import estimate_cost

        details = usage.get("input_tokens_details", {})
        if not isinstance(details, dict):
            raise ValueError
        reads = _tokens(details.get("cached_tokens", 0))
        writes = _tokens(details.get("cache_write_tokens", 0))
        if reads + writes > inputs:
            raise ValueError
        cost = estimate_cost("gpt-6-luna", inputs, 0, cache_read_tokens=reads, cache_write_tokens=writes)
    return inputs, outputs, cost


def _decode(engine: str, model: str, raw: bytes) -> Decision:
    inputs = outputs = 0
    cost = None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if data["model"] != model:
            raise ValueError
        if "usage" in data:
            inputs, outputs, cost = _usage(engine, data["usage"])
        answers = data["answers"]
        if engine == "openai":
            answers = _indexed(answers, "name")
        if not isinstance(answers, dict) or answers.keys() != _QUESTIONS.keys():
            raise ValueError
        role, role_confidence = _choice(engine, "role", answers["role"])
        effort, effort_confidence = _choice(engine, "effort", answers["effort"])
    except (KeyError, TypeError, ValueError, RecursionError):
        # Even a refusal or invalid choice can be billable. Never include raw provider text.
        return Decision(input_tokens=inputs, output_tokens=outputs, cost_usd=cost,
                        error="invalid classifier response")
    return Decision(role, effort, min(role_confidence, effort_confidence), inputs, outputs, cost)


def classify(engine: str, text: str, config: dict) -> Decision:
    """Classify the unaugmented user prompt, or return a safe failure for local routing."""
    from .providers import RAW_FNS, _billing_kind

    if (engine not in _ENGINES or config.get("routing_engine") != engine
            or config.get("routing_mode") not in ("economy", "balanced", "performance", "custom")):
        return Decision(error="remote classifier not enabled")
    provider = (config.get("provider") or "").strip().lower()
    model = config.get("chat_model") or config.get("model") or ""
    if local_only_enabled(config, provider):
        return Decision(error="local_only blocks remote classification")
    if provider not in RAW_FNS or _billing_kind(provider, model, config) != "api":
        return Decision(error="remote classifier requires API billing")
    env, host, path, classifier = _ENGINES[engine]
    key = os.environ.get(env, "").strip()
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        return Decision(error="classifier key unavailable")
    # Scan before clipping: a token can straddle the cutoff.
    prompt = text[:2048]
    if not prompt.strip() or credential_findings(text):
        return Decision(error="prompt withheld from classifier")
    body = json.dumps(_payload(engine, classifier, prompt)).encode()
    # Direct HTTPS only: no proxy, configurable base URL, redirects or transport retries.
    try:
        with closing(http.client.HTTPSConnection(host, timeout=3)) as conn:
            conn.request("POST", path, body, {
                "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            })
            with conn.getresponse() as response:
                if response.status != 200:
                    return Decision(error=f"classifier request rejected (HTTP {response.status})")
                raw = response.read(_MAX_RESPONSE + 1)
    except (OSError, http.client.HTTPException, ValueError):
        return Decision(error="classifier request failed")
    if len(raw) > _MAX_RESPONSE:
        return Decision(error="classifier response too large")
    return _decode(engine, classifier, raw)
