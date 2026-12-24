"""The optional release-specific Capitol docs endpoint and its prompt guidance."""

from __future__ import annotations

from typing import Optional

from ..plugins import register_extension


def _docs_url(config: dict) -> str:
    return str(config.get("capitol_docs_url") or "").strip()


def _server(config: dict) -> Optional[dict]:
    url = _docs_url(config)
    return {"type": "http", "url": url} if url else None


def _guidance(config: dict) -> str:
    if not _docs_url(config):
        return ""
    return (
        "Capitol platform docs are mounted (search_capitol_docs, how_do_i, "
        "explain_concept, get_doc, whats_new, list_capabilities): answer "
        "what-is / how-do-I questions about the Capitol platform (evals, "
        "guardrails, collections, workflows, agents, connections, artifacts, "
        "triggers, apps, admin, releases) from those tools, never from memory, "
        "and end the answer with the doc id(s) used and the corpus_version. "
        "Connecting Slack/Gmail/GitHub on Capitol is a platform question, not "
        "conch's /connect."
    )


register_extension("mcp_server", "capitol-docs", _server)
register_extension("prompt_guidance", "capitol-docs", _guidance)
