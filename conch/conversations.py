"""Conversation persistence with structured messages and full-text search."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple


SCHEMA_VERSION = 2


def _state_dir() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "conch" / "conversations"


def _index_path() -> Path:
    return _state_dir() / "index.json"


def _atomic_write_text(path: Path, text: str):
    """Crash-safe file replacement: write to a unique tmp file in the same
    directory, fsync it, then ``os.replace`` over the target.

    The old ``.tmp`` + ``Path.replace`` pattern had two failure modes that
    both produced the 2db46ee5 incident shape (valid JSON prefix followed
    by stale bytes): the tmp name was shared, so a second writer (shell +
    edge daemon) could tear a write in progress, and the data was never
    fsynced, so a power cut could publish the rename before the content
    reached disk. The unique name plus fsync-before-replace closes both;
    the target file is either the complete old content or the complete new
    content, never a mix. Files are written 0600 (transcripts can contain
    anything the model or a tool said), which also tightens pre-existing
    0644 files on their next save.
    """
    _ensure_private_dir(path.parent)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            tmp.chmod(PRIVATE_FILE_MODE)  # the umask may have widened it
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
REDACTION_MARKER = "[credential redacted]"


def _ensure_private_dir(directory: Path) -> None:
    """Transcripts are private to the user: the directory is created
    0700, and an existing one is tightened to 0700 (best effort)."""
    directory.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    try:
        if directory.stat().st_mode & 0o077:
            directory.chmod(PRIVATE_DIR_MODE)
    except OSError:
        pass


def _scrub_text(text: str) -> str:
    from .secretguard import redact_credentials

    scrubbed, _labels = redact_credentials(text, REDACTION_MARKER)
    return scrubbed


def scrub_messages_for_storage(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Copy of *messages* with credential-shaped spans in model and tool
    output replaced by ``REDACTION_MARKER``: assistant text, assistant
    tool-call arguments (a `curl -H 'Authorization: …'` the model
    composed), and tool results (the `cat .env` case). The in-memory
    conversation is left intact for the running session; only what is
    persisted or indexed is scrubbed."""
    scrubbed: List[Dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            scrubbed.append(message)
            continue
        role = message.get("role")
        if role in ("assistant", "tool"):
            copy = dict(message)
            copy["content"] = _scrub_content(copy.get("content"))
            tool_calls = copy.get("tool_calls")
            if isinstance(tool_calls, (list, tuple)):
                copy["tool_calls"] = [_scrub_tool_call(call) for call in tool_calls]
            scrubbed.append(copy)
        elif role == "user" and isinstance(message.get("content"), (list, tuple)):
            # Anthropic wire shape: tool results ride in a user turn as
            # tool_result blocks. Those are tool output; the user's own
            # text blocks are left alone.
            copy = dict(message)
            copy["content"] = [
                _scrub_content([block])[0]
                if isinstance(block, dict) and block.get("type") == "tool_result"
                else block
                for block in message["content"]
            ]
            scrubbed.append(copy)
        else:
            scrubbed.append(message)
    return scrubbed


def _scrub_content(content: Any) -> Any:
    if isinstance(content, str):
        return _scrub_text(content)
    if isinstance(content, (list, tuple)):
        # Tuples are scrubbed like lists: both serialize as a JSON array,
        # and the per-message storage cache keys on that serialization.
        blocks = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "image":
                # Base64 payloads are never redaction input: a credential-
                # shaped run inside image bytes would corrupt the image.
                blocks.append(block)
                continue
            if isinstance(block, dict):
                block = dict(block)
                for key in ("text", "content"):
                    if isinstance(block.get(key), str):
                        block[key] = _scrub_text(block[key])
                    elif isinstance(block.get(key), (list, tuple)):
                        block[key] = _scrub_content(block[key])
                if "input" in block:
                    block["input"] = _scrub_json_value(block["input"])
                blocks.append(block)
            elif isinstance(block, str):
                blocks.append(_scrub_text(block))
            else:
                blocks.append(block)
        return blocks
    return content


def _scrub_json_value(value: Any) -> Any:
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, dict):
        return {key: _scrub_json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_json_value(item) for item in value]
    return value


def _scrub_tool_call(call: Any) -> Any:
    if not isinstance(call, dict):
        return call
    call = dict(call)
    function = call.get("function")
    if isinstance(function, dict):
        function = dict(function)
        if isinstance(function.get("arguments"), str):
            function["arguments"] = _scrub_text(function["arguments"])
        elif isinstance(function.get("arguments"), (dict, list, tuple)):
            function["arguments"] = _scrub_json_value(function["arguments"])
        call["function"] = function
    return call



class _StoredMessage(NamedTuple):
    """One message as it is persisted: its scrubbed JSON (already indented
    for its place in the conversation file) and its search-index row
    (``text`` is None when the message is not indexed)."""
    fragment: str
    role: str
    text: Optional[str]


# Scrubbing a long conversation dominated every save (each turn re-ran the
# credential scanner over every message, twice). Results are cached per
# message keyed on a digest of the message's own JSON serialization, so
# the key changes whenever the content does -- an in-place edit, a
# compaction that rebuilds the list, a reorder -- and the cached value is
# exactly what scrubbing that content produces: the scrubber is a pure
# function of the JSON-visible content (tuples are scrubbed like lists, so
# two values that serialize alike are scrubbed alike). Values are immutable
# strings, so nothing a caller does can poison an entry.
_STORE_CACHE_MAX_BYTES = 64 * 1024 * 1024
_store_cache: "OrderedDict[bytes, _StoredMessage]" = OrderedDict()
_store_cache_bytes = 0
_store_cache_lock = threading.Lock()


def _message_digest(message: Any) -> bytes:
    raw = json.dumps(message).encode("ascii")  # ensure_ascii: pure ASCII
    return hashlib.blake2b(raw, digest_size=20).digest()


def _search_entry(message: Any) -> Tuple[str, Optional[str]]:
    """``(role, text)`` for the search index; text is None when the
    message is not indexed (system prompts, empty or unreadable ones)."""
    if not isinstance(message, dict):
        return "", None
    role = message.get("role", "")
    if role == "system":
        return role, None
    try:
        text = _extract_searchable_text(message)
    except Exception:
        return role, None
    return role, (text if text.strip() else None)


def _build_stored_message(message: Any) -> _StoredMessage:
    scrubbed = scrub_messages_for_storage([message])[0]
    # Nested two levels deep (document -> "messages" array) at indent=2.
    # JSON strings never hold a raw newline, so every newline in the
    # encoding is structural and re-indenting it is exact.
    fragment = json.dumps(scrubbed, indent=2).replace("\n", "\n    ")
    role, text = _search_entry(scrubbed)
    return _StoredMessage(fragment, role, text)


def _stored_message(message: Any) -> _StoredMessage:
    global _store_cache_bytes
    key = _message_digest(message)
    with _store_cache_lock:
        hit = _store_cache.get(key)
        if hit is not None:
            _store_cache.move_to_end(key)
            return hit
    stored = _build_stored_message(message)
    size = len(stored.fragment) + len(stored.text or "")
    if size > _STORE_CACHE_MAX_BYTES // 4:
        return stored
    with _store_cache_lock:
        if key not in _store_cache:
            _store_cache[key] = stored
            _store_cache_bytes += size
        while _store_cache_bytes > _STORE_CACHE_MAX_BYTES and _store_cache:
            _old_key, old = _store_cache.popitem(last=False)
            _store_cache_bytes -= len(old.fragment) + len(old.text or "")
    return stored


def _clear_store_cache() -> None:
    global _store_cache_bytes
    with _store_cache_lock:
        _store_cache.clear()
        _store_cache_bytes = 0


def _storage_document(conv: "Conversation") -> Tuple[str, List[_StoredMessage]]:
    """The conversation file text -- byte-identical to
    ``json.dumps(conv.storage_copy().to_dict(), indent=2)`` -- and the
    per-message stored entries it was built from (reused for indexing)."""
    stored = [_stored_message(message) for message in conv.messages]
    token = f"conch-messages-{uuid.uuid4().hex}"
    doc = conv.to_dict()
    doc["messages"] = token
    doc["usage"] = dict(conv.usage)
    doc["previous_context"] = _scrub_text(conv.previous_context)
    head = json.dumps(doc, indent=2)
    placeholder = json.dumps(token)
    if head.count(placeholder) != 1:  # never in practice; stay correct
        return json.dumps(conv.storage_copy().to_dict(), indent=2), stored
    if stored:
        array = "[\n    " + ",\n    ".join(item.fragment for item in stored) + "\n  ]"
    else:
        array = "[]"
    before, after = head.split(placeholder)
    return before + array + after, stored


def _slugify_title(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text.replace("\n", " ")).strip()
    cleaned = cleaned[:60] if cleaned else "New conversation"
    return cleaned


def _extract_title(messages: List[Dict[str, Any]]) -> str:
    for msg in messages:
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            return _slugify_title(msg["content"])
    return "New conversation"


@dataclass
class Conversation:
    id: str
    title: str
    model: str
    provider: str
    messages: List[Dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())
    schema_version: int = SCHEMA_VERSION
    # Token and cost accounting recorded while this conversation was the
    # active one: the providers.record_session_usage shape (input_tokens,
    # output_tokens, cost, turns, <billing kind>_turns). Empty for
    # conversations saved before per-conversation accounting existed.
    usage: Dict[str, Any] = field(default_factory=dict)
    # Bounded file references from an explicit /new, not the old transcript.
    previous_context: str = ""
    parent_id: str = ""
    branch_turn: int = 0

    @property
    def path(self) -> Path:
        return _state_dir() / f"{self.id}.json"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "id": self.id,
            "title": self.title,
            "model": self.model,
            "provider": self.provider,
            "messages": self.messages,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "usage": self.usage,
            "previous_context": self.previous_context,
            "parent_id": self.parent_id,
            "branch_turn": self.branch_turn,
        }

    def storage_copy(self) -> "Conversation":
        """The conversation as it may be written to disk or indexed:
        same metadata, messages scrubbed of credential-shaped model and
        tool output."""
        return Conversation(
            id=self.id,
            title=self.title,
            model=self.model,
            provider=self.provider,
            messages=scrub_messages_for_storage(self.messages),
            created_at=self.created_at,
            updated_at=self.updated_at,
            schema_version=self.schema_version,
            usage=dict(self.usage),
            previous_context=_scrub_text(self.previous_context),
            parent_id=self.parent_id, branch_turn=self.branch_turn,
        )

    def save(self):
        self._persist()

    def _persist(self) -> List[_StoredMessage]:
        """Write the scrubbed conversation atomically; returns the stored
        per-message entries so the caller can index exactly what was
        written without scrubbing again."""
        self.updated_at = datetime.now().isoformat()
        self.title = self.title or _extract_title(self.messages)
        text, stored = _storage_document(self)
        _atomic_write_text(self.path, text)
        return stored

    @classmethod
    def load(cls, path: Path) -> "Conversation":
        data = json.loads(path.read_text())
        if isinstance(data, list):
            messages = data
            return cls(
                id=path.stem,
                title=_extract_title(messages),
                model="",
                provider="",
                messages=messages,
                created_at=datetime.now().isoformat(),
                updated_at=datetime.now().isoformat(),
                schema_version=1,
            )
        usage = data.get("usage")
        previous_context = data.get("previous_context", "")
        return cls(
            id=data["id"],
            title=data.get("title") or "New conversation",
            model=data.get("model", ""),
            provider=data.get("provider", ""),
            messages=data.get("messages", []),
            created_at=data.get("created_at", datetime.now().isoformat()),
            updated_at=data.get("updated_at", datetime.now().isoformat()),
            schema_version=data.get("schema_version", 1),
            usage=usage if isinstance(usage, dict) else {},
            previous_context=_scrub_text(previous_context)
            if isinstance(previous_context, str) else "",
            parent_id=data.get("parent_id", ""),
            branch_turn=data.get("branch_turn", 0),
        )


def _salvage_valid_prefix(text: str) -> Optional[Dict[str, Any]]:
    """Recover a conversation dict from the valid JSON prefix of a corrupt
    file (the power-outage shape: complete old JSON followed by stale
    trailing bytes). Returns the parsed dict only when the prefix decodes
    cleanly AND looks like a conversation (a dict carrying the schema's
    ``id`` and a ``messages`` list); anything else is not salvageable."""
    try:
        obj, _ = json.JSONDecoder().raw_decode(text.lstrip())
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    if not isinstance(obj.get("id"), str) or not obj["id"]:
        return None
    if not isinstance(obj.get("messages"), list):
        return None
    return obj


def _quarantine_path(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    candidate = path.with_name(f"{path.name}.corrupt-{stamp}")
    while candidate.exists():
        candidate = path.with_name(
            f"{path.name}.corrupt-{stamp}-{uuid.uuid4().hex[:4]}"
        )
    return candidate


def _fts_match_expression(query: str) -> str:
    """Build a safe FTS5 MATCH expression: each keyword becomes a quoted
    prefix phrase, OR-ed together (mirrors the old substring-ish scan)."""
    keywords = [kw for kw in query.lower().split() if kw]
    parts = []
    for kw in keywords:
        escaped = kw.replace('"', '""')
        parts.append(f'"{escaped}"*')
    return " OR ".join(parts)


def _row_digest(role: Any, text: str) -> str:
    raw = f"{role}\x00{text}".encode("utf-8", "surrogatepass")
    return hashlib.blake2b(raw, digest_size=16).hexdigest()


class SearchIndex:
    """SQLite FTS5 index over conversation messages (plan 2.8).

    Replaces the linear load-every-file scan in ConversationManager.search.
    Kept in sync on save/delete, with a lazy sync pass at search time for
    conversations written by other sessions. Titles are indexed as special
    rows (message_index -1) so title-only matches still surface.
    """

    def __init__(self):
        self._conn: Optional[sqlite3.Connection] = None
        self._ok: Optional[bool] = None
        # One explicit transaction at a time on the shared connection.
        self._write_lock = threading.Lock()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            _ensure_private_dir(_state_dir())
            db_path = _state_dir() / "search.db"
            conn = sqlite3.connect(str(db_path), check_same_thread=False)
            try:
                os.chmod(db_path, PRIVATE_FILE_MODE)  # indexed transcript text
            except OSError:
                pass
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
                "conv_id UNINDEXED, message_index UNINDEXED, role UNINDEXED, text)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS indexed_convs "
                "(conv_id TEXT PRIMARY KEY, updated_at TEXT)"
            )
            # Incremental indexing bookkeeping: which FTS row holds each
            # (conversation, message index) and a digest of its content,
            # plus the updated_at this bookkeeping was last written for.
            # A writer that predates it (an older conch on the same state
            # dir) rewrites indexed_convs without touching fts_state, which
            # is how a stale map is detected.
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fts_rows (conv_id TEXT NOT NULL, "
                "message_index INTEGER NOT NULL, digest TEXT NOT NULL, "
                "fts_rowid INTEGER NOT NULL, PRIMARY KEY (conv_id, message_index))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS fts_state "
                "(conv_id TEXT PRIMARY KEY, updated_at TEXT)"
            )
            conn.commit()
            self._conn = conn
        return self._conn

    def available(self) -> bool:
        if self._ok is None:
            try:
                self._connect()
                self._ok = True
            except sqlite3.Error:
                self._ok = False
        return self._ok

    def indexed_state(self) -> Dict[str, str]:
        conn = self._connect()
        return dict(conn.execute("SELECT conv_id, updated_at FROM indexed_convs"))

    def index_conversation(
        self,
        conv: "Conversation",
        entries: Optional[List[Tuple[str, Optional[str]]]] = None,
    ):
        """Bring *conv*'s FTS rows up to date, touching only the rows
        whose content changed: a normal turn inserts the new messages, a
        compaction or in-place edit replaces the rows it changed and drops
        rows past the new end. *entries* are the per-message ``(role,
        text)`` pairs when the caller already has them (the save path);
        otherwise they are derived from *conv*'s messages, which must
        already be the scrubbed storage form."""
        if entries is None:
            entries = [_search_entry(msg) for msg in conv.messages]
        desired: Dict[int, Tuple[str, str, str]] = {}
        if conv.title and conv.title != "New conversation":
            desired[-1] = ("title", conv.title, _row_digest("title", conv.title))
        for index, (role, text) in enumerate(entries):
            if text is not None:
                desired[index] = (role, text, _row_digest(role, text))
        with self._write_lock:
            self._apply_rows(conv, desired)

    def _apply_rows(self, conv: "Conversation",
                    desired: Dict[int, Tuple[str, str, str]]) -> None:
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            indexed_at = conn.execute(
                "SELECT updated_at FROM indexed_convs WHERE conv_id = ?", (conv.id,)
            ).fetchone()
            state_at = conn.execute(
                "SELECT updated_at FROM fts_state WHERE conv_id = ?", (conv.id,)
            ).fetchone()
            existing: Optional[Dict[int, Tuple[str, int]]] = {}
            if indexed_at is None and state_at is None:
                pass  # never indexed: there are no rows to reconcile
            elif indexed_at is not None and state_at is not None and indexed_at == state_at:
                existing = {
                    index: (digest, rowid)
                    for index, digest, rowid in conn.execute(
                        "SELECT message_index, digest, fts_rowid FROM fts_rows "
                        "WHERE conv_id = ?", (conv.id,)
                    )
                }
            else:
                existing = None  # rows out of step with the map: rebuild
            stale = [] if existing is None else [
                (index, rowid) for index, (digest, rowid) in existing.items()
                if desired.get(index, (None, None, None))[2] != digest
            ]
            if existing is not None and not all(
                conn.execute(
                    "SELECT conv_id, message_index FROM messages_fts WHERE rowid = ?",
                    (rowid,),
                ).fetchone() == (conv.id, index)
                for index, rowid in stale
            ):
                existing = None  # the map no longer matches the rows
            if existing is None:
                conn.execute("DELETE FROM messages_fts WHERE conv_id = ?", (conv.id,))
                conn.execute("DELETE FROM fts_rows WHERE conv_id = ?", (conv.id,))
                existing, stale = {}, []
            for index, rowid in stale:
                conn.execute("DELETE FROM messages_fts WHERE rowid = ?", (rowid,))
                conn.execute(
                    "DELETE FROM fts_rows WHERE conv_id = ? AND message_index = ?",
                    (conv.id, index),
                )
            for index, (role, text, digest) in desired.items():
                have = existing.get(index)
                if have is not None and have[0] == digest:
                    continue
                cursor = conn.execute(
                    "INSERT INTO messages_fts VALUES (?, ?, ?, ?)",
                    (conv.id, index, role, text),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO fts_rows VALUES (?, ?, ?, ?)",
                    (conv.id, index, digest, cursor.lastrowid),
                )
            conn.execute(
                "INSERT OR REPLACE INTO indexed_convs VALUES (?, ?)",
                (conv.id, conv.updated_at),
            )
            conn.execute(
                "INSERT OR REPLACE INTO fts_state VALUES (?, ?)",
                (conv.id, conv.updated_at),
            )
        except BaseException:
            conn.rollback()
            raise
        conn.commit()

    def remove_conversation(self, conv_id: str):
        conn = self._connect()
        with conn:
            conn.execute("DELETE FROM messages_fts WHERE conv_id = ?", (conv_id,))
            conn.execute("DELETE FROM indexed_convs WHERE conv_id = ?", (conv_id,))
            conn.execute("DELETE FROM fts_rows WHERE conv_id = ?", (conv_id,))
            conn.execute("DELETE FROM fts_state WHERE conv_id = ?", (conv_id,))

    def search_rows(self, query: str, limit: int = 400) -> List[tuple]:
        """Matching (conv_id, message_index, role, text) rows, best first."""
        match = _fts_match_expression(query)
        if not match:
            return []
        conn = self._connect()
        return conn.execute(
            "SELECT conv_id, message_index, role, text FROM messages_fts "
            "WHERE messages_fts MATCH ? ORDER BY bm25(messages_fts) LIMIT ?",
            (match, limit),
        ).fetchall()

    def conversation_hits(self, word: str) -> Dict[str, int]:
        """Every conversation whose title or messages contain *word* (as a
        token prefix) → its hit count, a title hit counting 5. Uncapped,
        unlike search_rows."""
        match = _fts_match_expression(word)
        if not match:
            return {}
        conn = self._connect()
        return dict(conn.execute(
            "SELECT conv_id, SUM(CASE WHEN message_index = -1 THEN 5 ELSE 1 END) "
            "FROM messages_fts WHERE messages_fts MATCH ? GROUP BY conv_id",
            (match,),
        ))

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def _read_index_file() -> Optional[Dict[str, Any]]:
    """The index on disk, normalized; None when missing or unreadable."""
    try:
        data = json.loads(_index_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if isinstance(data, list):
        return {"schema_version": 1, "conversations": data}
    if isinstance(data, dict):
        data.setdefault("schema_version", SCHEMA_VERSION)
        if not isinstance(data.get("conversations"), list):
            data["conversations"] = []
        data["conversations"] = [
            item for item in data["conversations"] if isinstance(item, dict)
        ]
        return data
    return None


@contextlib.contextmanager
def _index_lock(path: Path) -> Iterator[None]:
    """Exclusive advisory lock serializing index.json read-modify-write
    across processes (POSIX flock on a sidecar file; a no-op where fcntl
    is unavailable or the lock file cannot be opened)."""
    try:
        import fcntl
    except ImportError:
        yield
        return
    try:
        fd = os.open(
            str(path.with_name(path.name + ".lock")),
            os.O_RDWR | os.O_CREAT, PRIVATE_FILE_MODE,
        )
    except OSError:
        yield
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


def delete_workspace_state(conv_id: str, *, keep_empty_plan=False, clearing=False):
    """Remove companion files too, whether deleted from the shell or browser."""
    from .rewind import Rewind
    from .terminal_drafts import delete_drafts
    from .terminal_ui import get_active_ui
    from .tooling import TodoListClient

    ui = get_active_ui()
    try:
        if ui is not None:
            ui.delete_drafts(conv_id)
        else:
            delete_drafts(str(_state_dir().parent / "chat_history"), conv_id)
    except OSError as exc:
        print(f"Could not remove saved drafts: {exc}", file=sys.stderr)
    # An open plan keeps an empty revision so its next edit can still
    # detect a concurrent writer. Only deletion removes that revision.
    if not keep_empty_plan:
        try:
            TodoListClient.delete_saved(conv_id)
        except OSError as exc:
            print(f"Could not remove saved plan: {exc}", file=sys.stderr)
    if not Rewind.delete_saved(conv_id):
        print("Could not remove saved rewind associations.", file=sys.stderr)
    from .fanout import FanOutClient
    from .memory import MemoryStore

    try:
        FanOutClient.delete_saved(conv_id)
    except OSError:
        print("Could not remove saved team. Close any other active shell.", file=sys.stderr)
    try:
        MemoryStore().forget_session(conv_id, revoke=not clearing)
    except (ValueError, OSError):
        print("Could not remove session memories. Check memory storage.", file=sys.stderr)


class ConversationManager:
    def __init__(self):
        self._index = self._load_index()
        self._search_index = SearchIndex()

    def close(self):
        self._search_index.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _load_index(self) -> Dict[str, Any]:
        return _read_index_file() or {
            "schema_version": SCHEMA_VERSION, "conversations": [],
        }

    def _update_index(self, change: Callable[[Dict[str, Any]], bool]) -> None:
        """Apply *change* to the index under an exclusive lock, starting
        from the copy on disk rather than this process's memory: two
        shells each rewriting their own in-memory index used to clobber
        each other's entries. *change* mutates the index and returns
        whether anything changed (nothing is written otherwise). When the
        file is missing or unreadable, this process's copy is the base."""
        path = _index_path()
        _ensure_private_dir(path.parent)
        with _index_lock(path):
            index = _read_index_file()
            if index is None:
                index = copy.deepcopy(self._index)
            if change(index):
                _atomic_write_text(path, json.dumps(index, indent=2))
            self._index = index

    def _upsert_index_entry(self, conv: Conversation):
        entry = {
            "id": conv.id,
            "title": conv.title,
            "model": conv.model,
            "provider": conv.provider,
            "updated_at": conv.updated_at,
            "message_count": len(conv.messages),
            "usage": dict(conv.usage),
            "parent_id": conv.parent_id,
            "branch_turn": conv.branch_turn,
        }

        def change(index: Dict[str, Any]) -> bool:
            conversations = [
                item for item in index["conversations"] if item.get("id") != conv.id
            ]
            conversations.append(entry)
            conversations.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
            index["conversations"] = conversations
            return True

        self._update_index(change)

    def create(self, model: str, provider: str,
               previous: Optional[Conversation] = None) -> Conversation:
        conv = Conversation(
            id=uuid.uuid4().hex[:8],
            title="New conversation",
            model=model,
            provider=provider,
            previous_context=_recent_file_context(previous) if previous else "",
        )
        self.save(conv)
        return conv

    def save(self, conversation: Conversation):
        if conversation.messages and conversation.title == "New conversation":
            conversation.title = _extract_title(conversation.messages)
        stored = conversation._persist()
        self._upsert_index_entry(conversation)
        if self._search_index.available():
            try:
                # Index what was written (the scrubbed entries the file was
                # built from), never the unscrubbed original.
                self._search_index.index_conversation(
                    conversation, [(item.role, item.text) for item in stored]
                )
            except sqlite3.Error:
                pass

    def load(self, conv_id: str) -> Optional[Conversation]:
        if not re.fullmatch(r"[\w-]+", conv_id):
            return None
        path = _state_dir() / f"{conv_id}.json"
        if not path.exists():
            return None
        try:
            return Conversation.load(path)
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError):
            return self._recover_corrupt(conv_id, path)

    def _recover_corrupt(self, conv_id: str, path: Path) -> Optional[Conversation]:
        """A corrupt conversation file must never crash the shell.

        First try valid-prefix salvage (the power-outage shape: complete
        old JSON followed by stale trailing bytes). The original bytes are
        always kept at ``<name>.json.corrupt-<timestamp>``; on salvage the
        recovered content is written back atomically, otherwise the file
        is quarantined under that name, dropped from the index, and the
        caller falls through to the next conversation (or a fresh one).
        One warning line names the preserved file either way.
        """
        text = path.read_bytes().decode("utf-8", errors="replace")
        salvaged = _salvage_valid_prefix(text)
        backup = _quarantine_path(path)
        try:
            os.replace(path, backup)
        except OSError:
            return None  # someone else already moved it; nothing to load
        if salvaged is not None:
            try:
                _atomic_write_text(path, json.dumps(salvaged, indent=2))
                conv = Conversation.load(path)
            except (OSError, json.JSONDecodeError, KeyError, TypeError):
                salvaged = None  # fall through to quarantine
            else:
                print(
                    f"conch: conversation {conv_id} was corrupt; recovered "
                    f"{len(conv.messages)} messages from the valid prefix "
                    f"(original kept at {backup})",
                    file=sys.stderr,
                )
                return conv
        self._drop_index_entry(conv_id)
        print(
            f"conch: conversation {conv_id} is corrupt and could not be "
            f"recovered; quarantined to {backup}",
            file=sys.stderr,
        )
        return None

    def _remove_index_entry(self, conv_id: str) -> None:
        def change(index: Dict[str, Any]) -> bool:
            entries = [
                item for item in index["conversations"] if item.get("id") != conv_id
            ]
            if len(entries) == len(index["conversations"]):
                return False
            index["conversations"] = entries
            return True

        self._update_index(change)

    def _drop_index_entry(self, conv_id: str):
        self._remove_index_entry(conv_id)
        if self._search_index.available():
            try:
                self._search_index.remove_conversation(conv_id)
            except sqlite3.Error:
                pass

    def delete(self, conv_id: str) -> bool:
        if not re.fullmatch(r"[\w-]+", conv_id):
            return False
        path = _state_dir() / f"{conv_id}.json"
        if not path.exists():
            return False
        path.unlink()
        delete_workspace_state(conv_id)
        self._remove_index_entry(conv_id)
        if self._search_index.available():
            try:
                self._search_index.remove_conversation(conv_id)
            except sqlite3.Error:
                pass
        return True

    def rename(self, conversation: Any, title: str) -> Optional[Conversation]:
        """Retitle a conversation (object or id) and save it; the saved
        conversation, or None when the id is unknown. The title is
        normalized (one line, trimmed, capped); an empty one raises
        ValueError."""
        clean = normalize_title(title)
        if not clean:
            raise ValueError("a title needs at least one visible character")
        conv = conversation if isinstance(conversation, Conversation) else self.load(conversation)
        if conv is None:
            return None
        conv.title = clean
        self.save(conv)
        return conv

    def fork(self, source: Any, *, turn: Optional[int] = None) -> Optional[Conversation]:
        """A new saved conversation holding an independent copy of
        *source*'s messages (object or id; None when the id is unknown),
        titled ``<title> (fork)``. Usage starts empty: what was spent
        stays recorded on the original, which is left untouched."""
        original = source if isinstance(source, Conversation) else self.load(source)
        if original is None:
            return None
        starts = [i for i, m in enumerate(original.messages) if is_user_prompt(m)]
        if turn is not None and (type(turn) is not int or not 1 <= turn <= len(starts)):
            raise ValueError(f"Choose a turn from 1 to {len(starts)}.")
        end = starts[turn] if turn is not None and turn < len(starts) else len(original.messages)
        # Cut at real prompts, not tool results carried in user messages.
        forked = Conversation(id=uuid.uuid4().hex[:8], title="", model=original.model,
                              provider=original.provider, parent_id=original.id,
                              branch_turn=turn if turn is not None else len(starts),
                              messages=copy.deepcopy(original.messages[:end]),
                              previous_context=original.previous_context)
        base = normalize_title(original.title) or "New conversation"
        forked.title = f"{base[:TITLE_MAX_CHARS - 7].rstrip()} (fork)"
        forked.usage = {}
        self.save(forked)
        return forked

    def tree(self, current_id: str) -> List[str]:
        """Render branch ancestry without opening transcripts or following stale links."""
        entries = {e["id"]: e for e in self.list_all()}
        children = {}
        for key, entry in entries.items():
            parent = entry.get("parent_id")
            children.setdefault(parent if parent in entries else "", []).append(key)
        seen = set()
        lines = []
        for root in [*children.get("", ()), *entries]:
            pending = [(root, 0)]
            while pending:
                key, depth = pending.pop()
                if key in seen:
                    continue
                seen.add(key)
                item = entries[key]
                parent = item.get("parent_id")
                prefix = "  " * min(depth, 24) + ("└ " if depth else "")
                origin = f" (from {parent} at turn {item.get('branch_turn', 0)})" if parent else ""
                line = f"{prefix}{'*' if key == current_id else ' '} {key} {item['title']}{origin}"
                lines.append("".join(c for c in _scrub_text(line) if c.isprintable()))
                pending.extend((child, depth + 1) for child in reversed(children.get(key, ())))
        return lines

    def semantic_search(self, query: str, limit: int = 20) -> List[dict]:
        """Explicit local history search. Never include system prompts or recalled context."""
        from .semantic import semantic_rank

        candidates, passages = [], []
        for entry in self.list_all():
            conv = self.load(entry["id"])
            if not conv:
                continue
            title = _scrub_text(normalize_title(conv.title))
            for i, message in enumerate(conv.messages):
                if message.get("role") not in ("user", "assistant"):
                    continue
                text = _scrub_text(" ".join(prompt_text(message).split()))
                for offset in range(0, len(text), 4000):
                    clean = text[offset:offset + 4000]
                    candidates.append((conv.id, title, i, message["role"], clean, len(conv.messages)))
                    passages.append(clean)
        hits = {}
        for index, score in semantic_rank(query, passages, len(passages)):
            key, title, number, role, text, count = candidates[index]
            if key not in hits and len(hits) >= limit:
                continue
            hit = hits.setdefault(key, dict(id=key, title=title, message_count=count,
                                             score=round(score, 3), matches=[]))
            if len(hit["matches"]) < 3:
                snippet = _extract_snippet(text, query.lower().split())
                hit["matches"].append(dict(role=role, message_index=number,
                                           snippet="".join(c for c in snippet if c.isprintable())))
        return list(hits.values())

    def list_all(self) -> List[Dict[str, Any]]:
        return list(self._index.get("conversations", []))

    def get_most_recent(self) -> Optional[Conversation]:
        # A corrupt most-recent file loads as None (salvage failed →
        # quarantined); fall through to the next conversation so startup
        # always proceeds.
        for entry in self.list_all():
            conv = self.load(entry["id"])
            if conv is not None:
                return conv
        return None

    def search(
        self, query: str, *, max_results: int = 20, context_chars: int = 120
    ) -> List[Dict[str, Any]]:
        """Search all conversations for a query string. Returns matches with
        context snippets, sorted by relevance.

        Uses the SQLite FTS5 index (plan 2.8) when available, falling back
        to the linear per-file scan otherwise.
        """
        if not query.strip():
            return []
        if self._search_index.available():
            try:
                self._sync_search_index()
                return self._search_fts(query, max_results=max_results,
                                        context_chars=context_chars)
            except sqlite3.Error:
                pass
        return self._search_linear(query, max_results=max_results,
                                   context_chars=context_chars)

    def content_hits(self, words: List[str]) -> List[Dict[str, int]]:
        """Per word, every conversation containing it in its title or any
        message → hit count. Complete rather than best-first like search(),
        so a caller can require all words (the conversations page filter).
        Uses the FTS index (prefix match) when available, else a linear
        substring scan."""
        words = [word.casefold() for word in words if word.strip()]
        if not words:
            return []
        if self._search_index.available():
            try:
                self._sync_search_index()
                return [self._search_index.conversation_hits(word) for word in words]
            except sqlite3.Error:
                pass
        hits: List[Dict[str, int]] = [{} for _ in words]
        for entry in self.list_all():
            conv = self.load(entry["id"])
            if not conv:
                continue
            title = conv.title.casefold()
            texts = [
                _extract_searchable_text(msg).casefold()
                for msg in conv.messages if msg.get("role") != "system"
            ]
            for found, word in zip(hits, words):
                count = (5 if word in title else 0) + sum(word in text for text in texts)
                if count:
                    found[conv.id] = count
        return hits

    def _sync_search_index(self):
        """Index conversations that are new/stale (written by other sessions)
        and drop entries for deleted ones."""
        indexed = self._search_index.indexed_state()
        live_ids = set()
        for entry in self.list_all():
            conv_id = entry["id"]
            live_ids.add(conv_id)
            if indexed.get(conv_id) == entry.get("updated_at"):
                continue
            conv = self.load(conv_id)
            if conv:
                self._search_index.index_conversation(conv)
        for stale_id in set(indexed) - live_ids:
            self._search_index.remove_conversation(stale_id)

    def _search_fts(
        self, query: str, *, max_results: int, context_chars: int
    ) -> List[Dict[str, Any]]:
        keywords = query.lower().split()
        by_conv: Dict[str, Dict[str, Any]] = {}
        meta = {entry["id"]: entry for entry in self.list_all()}
        for conv_id, message_index, role, text in self._search_index.search_rows(query):
            entry = meta.get(conv_id)
            if entry is None:
                continue
            bucket = by_conv.setdefault(conv_id, {"score": 0, "matches": []})
            text_lower = text.lower()
            hit_count = sum(text_lower.count(kw) for kw in keywords) or 1
            if message_index == -1:  # title row
                bucket["score"] += 5
                continue
            bucket["score"] += hit_count
            if len(bucket["matches"]) < 8:
                bucket["matches"].append({
                    "role": role,
                    "message_index": message_index,
                    "snippet": _extract_snippet(text, keywords, context_chars),
                    "hits": hit_count,
                })
        results = []
        for conv_id, bucket in by_conv.items():
            entry = meta[conv_id]
            results.append({
                "id": conv_id,
                "title": entry.get("title", ""),
                "score": bucket["score"],
                "updated_at": entry.get("updated_at", ""),
                "message_count": entry.get("message_count", 0),
                "matches": bucket["matches"],
            })
        results.sort(key=lambda r: r["score"], reverse=True)
        return results[:max_results]

    def _search_linear(
        self, query: str, *, max_results: int = 20, context_chars: int = 120
    ) -> List[Dict[str, Any]]:
        """Fallback linear scan (used when SQLite/FTS5 is unavailable)."""
        keywords = query.lower().split()
        results: List[Tuple[int, Dict[str, Any]]] = []

        for entry in self.list_all():
            conv = self.load(entry["id"])
            if not conv:
                continue
            matches: List[Dict[str, Any]] = []
            score = 0

            if any(kw in conv.title.lower() for kw in keywords):
                score += 5

            for i, msg in enumerate(conv.messages):
                role = msg.get("role", "")
                if role == "system":
                    continue
                text = _extract_searchable_text(msg)
                if not text.strip():
                    continue
                text_lower = text.lower()
                hit_count = sum(text_lower.count(kw) for kw in keywords)
                if not hit_count:
                    continue
                score += hit_count
                snippet = _extract_snippet(text, keywords, context_chars)
                matches.append({
                    "role": role,
                    "message_index": i,
                    "snippet": snippet,
                    "hits": hit_count,
                })

            if score > 0:
                results.append((score, {
                    "id": conv.id,
                    "title": conv.title,
                    "score": score,
                    "updated_at": conv.updated_at,
                    "message_count": len(conv.messages),
                    "matches": matches[:8],
                }))

        results.sort(key=lambda x: x[0], reverse=True)
        return [r[1] for r in results[:max_results]]


def _extract_searchable_text(msg: Dict[str, Any]) -> str:
    """Extract all searchable text from a message regardless of format.

    Handles plain string content, Anthropic-style list content (text/tool_use/
    tool_result blocks), and OpenAI-style tool_calls arrays.
    """
    parts: List[str] = []
    content = msg.get("content", "")

    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type", "")
            if btype == "text":
                parts.append(block.get("text", ""))
            elif btype == "tool_use":
                parts.append(block.get("name", ""))
                tool_input = block.get("input")
                if isinstance(tool_input, dict):
                    parts.append(json.dumps(tool_input, ensure_ascii=False))
                elif isinstance(tool_input, str):
                    parts.append(tool_input)
            elif btype == "tool_result":
                rc = block.get("content", "")
                if isinstance(rc, str):
                    parts.append(rc)
                elif isinstance(rc, list):
                    for rb in rc:
                        if isinstance(rb, dict) and rb.get("type") == "text":
                            parts.append(rb.get("text", ""))

    for tc in msg.get("tool_calls", []):
        fn = tc.get("function", {})
        parts.append(fn.get("name", ""))
        args = fn.get("arguments", "")
        if isinstance(args, str):
            parts.append(args)
        elif isinstance(args, dict):
            parts.append(json.dumps(args, ensure_ascii=False))

    return "\n".join(p for p in parts if p)


def _extract_snippet(text: str, keywords: List[str], context_chars: int = 120) -> str:
    """Find the best snippet around the first keyword match."""
    text_lower = text.lower()
    best_pos = len(text)
    for kw in keywords:
        pos = text_lower.find(kw)
        if pos != -1 and pos < best_pos:
            best_pos = pos

    if best_pos == len(text):
        return text[:context_chars].strip()

    start = max(0, best_pos - context_chars // 3)
    end = min(len(text), best_pos + context_chars)

    snippet = text[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."

    snippet = snippet.replace("\n", " ")
    snippet = re.sub(r"\s+", " ", snippet)
    return snippet


# --- transcript display and export ---------------------------------------------

# The shell appends per-turn context (timestamp, recalled memories) to each
# stored user message; readers want what the user actually typed.
TURN_CONTEXT = re.compile(r"\n\n\[context\] Current date/time: .*\Z", re.S)
TITLE_MAX_CHARS = 120
EXPORT_TOOL_OUTPUT_CHARS = 20000


def strip_turn_context(text: str) -> str:
    return TURN_CONTEXT.sub("", text)


def normalize_title(text: Any) -> str:
    """A conversation title as stored: one line, trimmed, at most
    TITLE_MAX_CHARS characters (empty when nothing printable is left)."""
    return " ".join(str(text or "").split())[:TITLE_MAX_CHARS].strip()


def call_label(name: Any, arguments: Any, limit: int = 200) -> str:
    """One-line ``name args`` label for a tool call, args cut at *limit*."""
    if isinstance(arguments, str):
        args = arguments
    elif arguments in (None, "", {}):
        args = ""
    else:
        args = json.dumps(arguments, ensure_ascii=False)
    args = " ".join(args.split())
    if len(args) > limit:
        args = args[:limit] + "…"
    return f"{name or 'tool'} {args}".rstrip()


def image_label(block: Dict[str, Any]) -> str:
    name = block.get("name")
    return f"[image: {name}]" if isinstance(name, str) and name.strip() else "[image]"


def result_text(content: Any) -> str:
    """Text of a tool result's content (string or text/image blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                parts.append(str(block.get("text", "")))
            elif block.get("type") == "image":
                parts.append(image_label(block))
        return "\n".join(parts)
    return ""


def display_blocks(message: Dict[str, Any],
                   call_chars: int = 200) -> List[Tuple[str, str]]:
    """(kind, text) blocks of one stored message: kind is ``text`` (what the
    user or model said; an attached image reads ``[image: name]``), ``call``
    (a tool call), or ``tool`` (tool output). System prompts and reasoning
    are not shown, and the shell's per-turn context is stripped from user
    text. One implementation for the conversations page and /export."""
    role = message.get("role")
    if role not in ("user", "assistant", "tool"):
        return []
    text_kind = "tool" if role == "tool" else "text"
    content = message.get("content")
    blocks: List[Tuple[str, str]] = []
    if isinstance(content, str):
        text = strip_turn_context(content) if role == "user" else content
        if text.strip():
            blocks.append((text_kind, text.strip("\n")))
    elif isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                text = str(block.get("text", ""))
                if role == "user":
                    text = strip_turn_context(text)
                if text.strip():
                    blocks.append((text_kind, text.strip("\n")))
            elif kind == "image":
                blocks.append((text_kind, image_label(block)))
            elif kind == "tool_use":
                blocks.append(("call", call_label(block.get("name"), block.get("input"),
                                                  call_chars)))
            elif kind == "tool_result":
                blocks.append(("tool", result_text(block.get("content"))))
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict):
            function = call.get("function") or {}
            blocks.append(("call", call_label(function.get("name"), function.get("arguments"),
                                              call_chars)))
    return blocks


def is_user_prompt(message: Any) -> bool:
    """Whether *message* is something the user typed (or attached), as
    opposed to the user-role carrier of Anthropic tool results."""
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, str):
        return True
    if not isinstance(content, list):
        return False
    kinds = {block.get("type") for block in content if isinstance(block, dict)}
    return "tool_result" not in kinds and bool(kinds & {"text", "image"})


def retry_point(messages: List[Dict[str, Any]]) -> Optional[int]:
    """Index of the last real user prompt in *messages*, or None.

    Truncating to ``messages[:index]`` drops that prompt together with the
    reply, tool calls, and tool results that followed it — whole protocol
    groups, since a prompt always starts a new one — so /retry can resend
    the prompt against a valid history."""
    for index in range(len(messages) - 1, -1, -1):
        if is_user_prompt(messages[index]):
            return index
    return None


def prompt_text(message: Dict[str, Any]) -> str:
    """What the user typed in a prompt message (turn context stripped;
    attached images as ``[image: name]``)."""
    return "\n".join(text for kind, text in display_blocks(message) if kind == "text")


def _recent_file_context(conversation: Conversation) -> str:
    """Carry file pointers across /new synchronously, without an LLM summary.

    References are not assertions that a write succeeded or a file still
    exists. Do not carry file contents, old instructions, or whole tool results.
    """
    paths: List[str] = []
    for message in reversed(conversation.messages):
        functions = [
            call.get("function") or {}
            for call in message.get("tool_calls") or []
            if isinstance(call, dict)
        ]
        content = message.get("content")
        if isinstance(content, list):
            functions.extend(
                {"name": block.get("name"), "arguments": block.get("input")}
                for block in content
                if isinstance(block, dict) and block.get("type") == "tool_use"
            )
        for function in reversed(functions):
            if function.get("name") not in ("read_file", "edit_file", "write_file"):
                continue
            arguments = function.get("arguments")
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    continue
            if not isinstance(arguments, dict):
                continue
            path = arguments.get("path")
            if not isinstance(path, str):
                continue
            path = path.strip()
            if (not path or len(path) > 512 or path in paths
                    or _scrub_text(path) != path):
                continue
            paths.append(path)
            if len(paths) == 5:
                break
        if len(paths) == 5:
            break
    if not paths:
        return ""
    return json.dumps(_scrub_json_value({
        "conversation_id": conversation.id,
        "title": normalize_title(conversation.title),
        "file_references": paths,
    }), ensure_ascii=False)


def _export_stamp(value: Any) -> str:
    try:
        return datetime.fromisoformat(str(value)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return str(value or "unknown")


def _export_number(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _tool_output_section(text: str) -> List[str]:
    if len(text) > EXPORT_TOOL_OUTPUT_CHARS:
        omitted = len(text) - EXPORT_TOOL_OUTPUT_CHARS
        text = (text[:EXPORT_TOOL_OUTPUT_CHARS]
                + f"\n… [{omitted:,} more characters not exported]")
    text = text.strip("\n") or "(no output)"
    # A fence longer than any backtick run inside keeps the block closed.
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return ["<details><summary>tool output</summary>", "", fence, text, fence, "",
            "</details>", ""]


def export_markdown(conv: Conversation) -> str:
    """The conversation as a Markdown document: title, metadata, then each
    turn as ``## You`` / ``## Assistant`` sections with tool calls quoted
    and tool output folded into <details> blocks. Built from the
    credential-scrubbed storage copy, and the finished document is
    scrubbed once more so a credential the user typed never leaves either.
    The system prompt and the shell's per-turn context are omitted."""
    from .providers import format_session_cost

    stored = conv.storage_copy()
    lines = [f"# {normalize_title(stored.title) or 'Untitled conversation'}", ""]
    model = "/".join(part for part in (stored.provider, stored.model) if part)
    lines += [
        f"- **ID:** `{stored.id}`",
        f"- **Model:** {model or 'unknown'}",
        f"- **Created:** {_export_stamp(stored.created_at)}",
        f"- **Updated:** {_export_stamp(stored.updated_at)}",
    ]
    usage = stored.usage if isinstance(stored.usage, dict) else {}
    tokens_in = _export_number(usage.get("input_tokens"))
    tokens_out = _export_number(usage.get("output_tokens"))
    turns = _export_number(usage.get("turns"))
    if tokens_in or tokens_out or turns:
        lines.append(f"- **Tokens:** {tokens_in:,} in / {tokens_out:,} out over "
                     f"{turns} turn{'' if turns == 1 else 's'}")
        lines.append(f"- **Cost:** {format_session_cost(usage)}")
    lines.append("")
    speaker = None
    for message in stored.messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        blocks = display_blocks(message, call_chars=2000)
        if role in ("user", "assistant") and role != speaker and any(
                kind != "tool" for kind, _ in blocks):
            # Tool output (a tool message, or a user-role tool_result
            # carrier) stays inside the assistant section that asked for it.
            lines += [f"## {'You' if role == 'user' else 'Assistant'}", ""]
            speaker = role
        for kind, text in blocks:
            if kind == "call":
                lines += [f"> → {text}", ""]
            elif kind == "tool":
                lines += _tool_output_section(text)
            else:
                lines += [text, ""]
    return _scrub_text("\n".join(lines).rstrip("\n") + "\n")


def _file_slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:50].strip("-")
    return slug or "conversation"


def _write_private(path: Path, text: str, exclusive: bool) -> None:
    """Write *text* to *path* as a 0600 file; with *exclusive*, raise
    FileExistsError rather than touch an existing file."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if exclusive else os.O_TRUNC)
    fd = os.open(path, flags, PRIVATE_FILE_MODE)
    try:
        os.fchmod(fd, PRIVATE_FILE_MODE)  # an overwritten file keeps its old mode
    except OSError:
        pass
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def export_conversation(conv: Conversation, path: Optional[str] = None, *,
                        force: bool = False, cwd: Optional[str] = None) -> Path:
    """Write ``export_markdown(conv)`` to a private (0600) file; its path.

    Without *path* (or with a directory) the file is
    ``<slugified-title>-<id>.md`` there, suffixed ``-1``, ``-2`` … rather
    than replace an existing file. An explicit file path gets its parent
    directories created and raises FileExistsError when it exists, unless
    *force*. Relative paths resolve against *cwd* (default: the process
    working directory)."""
    text = export_markdown(conv)
    directory = Path(cwd or os.getcwd())
    target: Optional[Path] = None
    if path:
        target = Path(os.path.expanduser(path))
        if not target.is_absolute():
            target = directory / target
        if target.is_dir():
            directory, target = target, None
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        _write_private(target, text, exclusive=not force)
        return target
    stem = f"{_file_slug(conv.title or '')}-{conv.id}"
    suffix = 0
    while True:
        candidate = directory / (f"{stem}.md" if suffix == 0 else f"{stem}-{suffix}.md")
        try:
            _write_private(candidate, text, exclusive=True)
        except FileExistsError:
            suffix += 1
            continue
        return candidate

