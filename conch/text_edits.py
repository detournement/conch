"""Resolve file edits against the original UTF-8 bytes, never shifted offsets."""
from __future__ import annotations

import ast
import hashlib
import io
import os
import re
from pathlib import Path


# A digest of an undisplayed (e.g. redacted) line must not enable offline guesses.
_ANCHOR_KEY = os.urandom(16)
_BOM = b"\xef\xbb\xbf"


def hashline(number: int, line: bytes) -> str:
    digest = hashlib.blake2s(line, key=_ANCHOR_KEY, digest_size=6).hexdigest()
    return f"{number}:{digest}"


def _anchored(data, edits):
    wanted = {}
    for edit in edits:
        for key in ("anchor", "end_anchor"):
            if key not in edit:
                continue
            tag = edit[key]
            if not isinstance(tag, str) or not re.fullmatch(r"[1-9]\d{0,11}:[0-9a-f]{12}", tag):
                raise ValueError("Use a line:hash anchor from read_file with hashline=true.")
            number = int(tag.partition(":")[0])
            if wanted.setdefault(number, tag) != tag:
                raise ValueError("Conflicting anchors; read_file again with hashline=true.")
    if not wanted:
        return {}
    spans = {}
    handle = io.BytesIO(data)
    for number, line in enumerate(handle, 1):
        if number not in wanted:
            continue
        tag = wanted[number]
        if hashline(number, line) != tag:
            break
        end = handle.tell()
        start = end - len(line) + (3 if number == 1 and line.startswith(_BOM) else 0)
        eol = b"\r\n" if line.endswith(b"\r\n") else b"\n" if line.endswith(b"\n") else b""
        spans[tag] = (start, end, eol)
        if len(spans) == len(wanted):
            return spans
    raise ValueError("Stale anchor; read_file again with hashline=true.")


def _parse(ext, data, *, validate=False):
    if ext in (".py", ".pyi"):
        try:
            text = data.decode("utf-8-sig")
            if validate:
                # Compile without executing: also catch invalid control flow.
                return compile(text, "<edit>", "exec", dont_inherit=True)
            return ast.parse(text)
        except (SyntaxError, ValueError, RecursionError) as exc:
            raise ValueError(f"Invalid Python syntax at line {getattr(exc, 'lineno', '?')}.") from None

    from .repomap import syntax_tree

    root = syntax_tree(ext, data)
    if root is None:
        raise ValueError("Structural edits need Python or an installed JS/TS Tree-sitter grammar.")
    if root.has_error:
        raise ValueError("Invalid syntax; structural edit refused.")
    return root


def _declarations(ext, data):
    """Yield (name, line, start byte, end byte) for complete declarations."""
    root = _parse(ext, data)
    if isinstance(root, ast.Module):
        offsets = [3 if data.startswith(_BOM) else 0]
        offsets.extend(m.end() for m in re.finditer(rb"\r\n?|\n", data))
        for node in ast.walk(root):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                yield (node.name, node.lineno, offsets[node.lineno - 1] + node.col_offset,
                       offsets[node.end_lineno - 1] + node.end_col_offset)
        return

    from .repomap import _DECLARATIONS

    pending = [root]
    while pending:
        node = pending.pop()
        pending.extend(node.named_children)
        if node.type in _DECLARATIONS:
            name = node.child_by_field_name("name")
            if name is None:
                continue
            if node.type == "variable_declarator":
                parent = node.parent
                if sum(c.type == node.type for c in parent.named_children) != 1:
                    continue
                node = parent
            yield name.text.decode(), node.start_point[0] + 1, node.start_byte, node.end_byte


def _exact(data, old, new, replace_all, shown, marker):
    if not old:
        raise ValueError("old_string is empty; use write_file to create or replace a whole file.")
    if old == new:
        raise ValueError("old_string and new_string are identical; nothing to change.")
    count = data.count(old)
    if not count:
        hint = (" old_string contains a redaction marker: the file holds a credential there "
                "that you were never shown; edit around it." if marker.encode() in old else "")
        raise ValueError(f"old_string was not found in {shown}. Read the file with read_file "
                         f"and copy the exact text (including whitespace and indentation).{hint}")
    if count > 1 and not replace_all:
        raise ValueError(f"old_string matches {count} places in {shown}. Include more surrounding "
                         "context to make it unique, or set replace_all to true to change every occurrence.")
    return count


def edit_text(data: bytes, edits: list[dict], shown: str, marker: str) -> tuple[bytes, int]:
    crlf = b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")

    def encode(value):
        if not isinstance(value, str):
            raise ValueError("old_string and new_string must be strings.")
        if crlf:
            value = value.replace("\r\n", "\n").replace("\n", "\r\n")
        return value.encode()

    ext = Path(shown).suffix
    declarations = None
    anchors = _anchored(data, edits)
    spans = []
    for edit in edits:
        keys = edit.keys() - {"path", "new_string"}
        new = encode(edit.get("new_string"))
        if "old_string" in keys and keys <= {"old_string", "replace_all"}:
            old = encode(edit["old_string"])
            count = _exact(data, old, new, edit.get("replace_all") is True, shown, marker)
            if len(edits) == 1:
                return data.replace(old, new), count
            pos = 0
            for _ in range(count):
                start = data.index(old, pos)
                pos = start + len(old)
                spans.append((start, pos, new))
        elif "anchor" in keys and keys <= {"anchor", "end_anchor"}:
            start = anchors[edit["anchor"]][0]
            end_start, end, eol = anchors[edit.get("end_anchor", edit["anchor"])]
            if end_start < start:
                raise ValueError("end_anchor precedes anchor.")
            if new and not new.endswith(b"\n"):
                new += eol
            spans.append((start, end, new))
        elif "symbol" in keys and keys <= {"symbol", "line"}:
            if declarations is None:
                declarations = list(_declarations(ext, data))
            matches = [(start, end) for name, line, start, end in declarations
                       if name == edit["symbol"] and line == edit.get("line", line)]
            if len(matches) != 1:
                raise ValueError(f"Expected one declaration in {shown}, found {len(matches)}; "
                                 "use symbol and its 1-based declaration line.")
            spans.append((*matches[0], new))
        else:
            raise ValueError("Specify exactly one of old_string, anchor or symbol with new_string.")

    result = bytearray()
    cursor = 0
    spans.sort()
    source = memoryview(data)
    for start, end, new in spans:
        if start < cursor:
            raise ValueError("Overlapping edits; all edits must target the original file.")
        result.extend(source[cursor:start])
        result.extend(new)
        cursor = end
    result.extend(source[cursor:])
    updated = bytes(result)
    if declarations is not None:
        # Parse the complete output, including any exact or anchored edits in the batch.
        _parse(ext, updated, validate=True)
    return updated, len(spans)
