"""Ephemeral, session-private snapshots of already executed tool results."""

from __future__ import annotations

import hashlib
import secrets
import sys
import threading
from collections import OrderedDict

from .secretguard import redact_credentials

CAPTURE_CHARS = 512 * 1024
_MAX_PAGE = 16384
_MARKER = "[credential redacted]"
# add_result also handles failures that never reached the read_file client.
_READ_FAILURES = (
    "Error", "Refused:", "Rejected ", "Denied ", "Blocked ", "Not executed:",
    "User declined", "User did not approve", "Tool execution ",
)

RESULT_TOOL = {
    "type": "function",
    "function": {
        "name": "read_result",
        "description": (
            "Read a saved tool result by id in this session. Offsets and limits "
            "count characters, not lines. Continue at the returned next offset. "
            "Snapshots may expire and never re-run the original tool."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Result id shown in the tool output"},
                "offset": {"type": "integer", "minimum": 0, "description": "Zero-based start (default 0)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_PAGE,
                          "description": "Characters to read (default 4096)"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
    },
}


def _text(text: str, *, error=False) -> dict:
    result = {"content": [{"type": "text", "text": text}]}
    if error:
        result["isError"] = True
    return result


class ResultStore:
    """Content-addressed LRU. Never open a path, retain arguments or write to disk."""

    name = "read_result"

    def __init__(self, *, max_items: int = 64, max_bytes: int = 8 << 20):
        self._max_items = max_items
        self._max_bytes = max_bytes
        self._bytes = 0
        self._items = OrderedDict()
        self._key = secrets.token_bytes(16)
        self._lock = threading.Lock()
        self._page_size = _MAX_PAGE

    def fork(self):
        return ResultStore(max_items=self._max_items, max_bytes=self._max_bytes)

    def remote_variant(self):
        return self.fork()

    def set_result_budget(self, budget_chars: int):
        # Leave room for the header and closing delimiter.
        self._page_size = max(1, min(_MAX_PAGE, budget_chars - 128))

    def reset(self):
        with self._lock:
            self._items.clear()
            self._bytes = 0
            self._key = secrets.token_bytes(16)

    def close(self):
        with self._lock:
            self._items.clear()
            self._bytes = 0
            self._key = None

    def bound(self, name: str, result: str, limit: int) -> str:
        """Bound the post-policy, post-hook result, never the underlying source."""
        from .runtime import truncate_middle

        file_read = name == "read_file" and not result.startswith(_READ_FAILURES)
        if (name == self.name or limit <= 0 or len(result) > CAPTURE_CHARS
                or (len(result) <= limit and (not file_read or len(result) < 80))):
            return truncate_middle(result, limit)

        with self._lock:
            if self._key is None:
                return truncate_middle(result, limit)
            # Keyed ids reveal neither a reusable cross-session fingerprint nor
            # whether a guessed credential occurs in another session's output.
            ref = hashlib.blake2b(result.encode("utf-8", "surrogatepass"),
                                  key=self._key, digest_size=12).hexdigest()
            item = self._items.get(ref)
            if item is not None:
                text, previous_read = item
                self._items.move_to_end(ref)
                if file_read and previous_read:
                    note = f"[Identical read_file output; read_result id={ref} ({len(text)} chars)]"
                    if len(note) <= limit and len(note) < len(text):
                        return note
            else:
                # Scrub before slicing: a page boundary must not split a token
                # into two individually unrecognizable, retrievable fragments.
                text, labels = redact_credentials(result, _MARKER)
                # The detector only matches a PEM header. File tools may have
                # already replaced it and left a label alongside the key body.
                if "private_key_block" in labels or (
                    _MARKER in text and ("private_key_block" in text or "PRIVATE KEY-----" in text)
                ):
                    return "[private key output withheld]"[:limit]
                previous_read = False

            prefix = f"[read_result id={ref} ({len(text)} chars)]\n"
            if len(text) > limit and len(prefix) >= limit:
                # Don't evict a usable snapshot for an unreportable id.
                return truncate_middle(text, limit)
            if item is None:
                size = sys.getsizeof(text)
                if self._max_items <= 0 or size > self._max_bytes:
                    return truncate_middle(text, limit)
                while len(self._items) >= self._max_items or self._bytes + size > self._max_bytes:
                    _, (old, _) = self._items.popitem(last=False)
                    self._bytes -= sys.getsizeof(old)
                self._bytes += size
            self._items[ref] = text, file_read or previous_read
            if len(text) <= limit:
                return text
            return prefix + truncate_middle(text, limit - len(prefix))

    def call_tool(self, name: str, arguments: dict) -> dict:
        if name != self.name:
            return _text("Error: unknown result tool.", error=True)
        ref = arguments.get("id")
        offset = arguments.get("offset", 0)
        limit = arguments.get("limit", 4096)
        if (not isinstance(ref, str) or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= _MAX_PAGE):
            return _text("Error: expected an id, offset >= 0 and limit from 1 to 16384.", error=True)
        with self._lock:
            item = self._items.get(ref)
            if item is None:
                return _text("Error: unknown or expired result in this session. Run the original tool again.", error=True)
            self._items.move_to_end(ref)
            text, _ = item
        if offset >= len(text):
            return _text(f"Error: offset past the end ({len(text)} characters).", error=True)
        end = min(len(text), offset + min(limit, self._page_size))
        more = f"next={end}" if end < len(text) else "end"
        # Delimit both ends so the tool loop's strip() cannot lose whitespace.
        return _text(f"[read_result id={ref} offset={offset} {more}]\n{text[offset:end]}\n[/read_result]")
