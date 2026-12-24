"""Workspace-local navigation and guarded refactoring for the coding tools.

Only an operator-selected language server may supply edits. The structural
index is deliberately labelled as candidates: matching two syntax nodes by
name does not prove they refer to the same binding.
"""
from __future__ import annotations

import ast
import io
import keyword
import os
import re
import threading
import time
import tokenize
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from .filetools import (FileToolsClient, WALK_SKIP_DIRS, _redact, _sensitive_context,
                        _visible, sensitive_path_reason)
from .lsp import LanguageServer, _LANG, _MAX_RESULTS, _Refused, _at, _position
from .policy import evaluate_required_policy
from .repomap import _DECLARATIONS, syntax_tree

_REFACTOR = ("rename", "code_actions", "organize_imports")
_SEMANTIC = ("type_definition", "implementation", "hover")
_ACTIONS = ("definition", "references", "callers", "callees", "diagnostics", "affected_tests",
            *_SEMANTIC, *_REFACTOR)
CODE_INTEL_TOOL = {
    "type": "function",
    "function": {
        "name": "code_intel",
        "description": (
            "Navigate Python/JS/TS code in the session directory. Use path + symbol, "
            "adding 1-based line/column for ambiguous names. Diagnostics and affected_tests "
            "need just path. Structural results are candidates. Semantic actions require "
            "a trusted language server. List code_actions (optionally at a line/symbol, "
            "including import fixes) or organize_imports, then preview with query. "
            "Preview rename with new_name. To apply a preview, read_file each affected "
            "file and repeat with apply=true. All edits require edit_file approval."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(_ACTIONS)},
                "path": {"type": "string"},
                "symbol": {"type": "string", "description": "Identifier, not a qualified name"},
                "line": {"type": "integer", "minimum": 1},
                "column": {"type": "integer", "minimum": 1},
                "new_name": {"type": "string"},
                "query": {"type": "string", "description": "Listed action number or exact title to preview/apply"},
                "apply": {"type": "boolean"},
            },
            "required": ["action", "path"], "additionalProperties": False,
        },
    },
}

_SERVER = {
    "PYTHON": {"pyright-langserver": "--stdio", "basedpyright-langserver": "--stdio", "ruff": "server"},
    "TYPESCRIPT": {"typescript-language-server": "--stdio"},
}
_MAX_SOURCE = 1 << 20
_MAX_FILES = 2000
_MAX_BYTES = 16 << 20
_MAX_SITES = 150_000
_IDENTIFIER = re.compile(r"(?:[^\W\d]|\$)[\w$]*")
_JS_RESERVED = frozenset("""
    await break case catch class const continue debugger default delete do else enum
    export extends false finally for function if implements import in instanceof
    interface let new null package private protected public return static super switch
    this throw true try typeof var void while with yield
""".split())


def _family(path):
    return "PYTHON" if path.suffix in (".py", ".pyi") else "TYPESCRIPT"


def _checked(root, path, context=None):
    path = root / path
    if (not path.is_relative_to(root) or path.resolve() != path or path.suffix not in _LANG
            or any(part.lower() == ".git" for part in path.parts)
            or sensitive_path_reason(str(path), context) or not path.is_file()):
        raise _Refused("Expected a non-sensitive, regular Python/JS/TS file inside cwd (no symlinks).")
    return path


def _authorize(path):
    payload = {"tool": "read_file", "arguments": {"path": str(path)}}
    if not evaluate_required_policy("pre_tool_use", payload).allowed:
        raise _Refused("Read denied by required policy.")


def _read(path):
    _authorize(path)
    with path.open("rb") as f:
        data = f.read(_MAX_SOURCE + 1)
    if len(data) > _MAX_SOURCE or b"\x00" in data:
        raise _Refused("Cannot index binary files or files over 1 MiB.")
    return data.decode("utf-8")


def _server(root, family):
    key = "CONCH_LSP_" + family
    raw = os.environ.get(key)
    if not raw:
        return None
    path = Path(raw)
    arg = _SERVER[family].get(path.name)
    if (not arg or not path.is_absolute() or path.is_relative_to(root)
            or path.resolve().is_relative_to(root) or not path.is_file() or not os.access(path, os.X_OK)):
        raise _Refused(f"{key} must name a trusted absolute executable outside cwd: "
                       + ", ".join(_SERVER[family]))
    return [str(path), arg]


def _column(line, offset, encoding="utf-16-le"):
    """AST and Tree-sitter use byte offsets, LSP UTF-16, tools Unicode columns."""
    if line.isascii() and 0 <= offset <= len(line):
        return offset
    size = offset * (2 if encoding == "utf-16-le" else 1)
    data = line.encode(encoding)
    if not 0 <= size <= len(data):
        raise _Refused("Invalid source column.")
    return len(data[:size].decode(encoding))


def _identifier(text, args):
    name = args.get("symbol")
    row, col = args.get("line"), args.get("column")
    if any(v is not None and (type(v) is not int or v < 1) for v in (row, col)) or (col and not row):
        raise _Refused("Use 1-based line and column.")
    if not name and not (row and col):
        raise _Refused("Provide symbol or both line and column.")
    if name and (not isinstance(name, str) or not _IDENTIFIER.fullmatch(name)):
        raise _Refused("Expected a single identifier.")
    hits = []
    for i, line in enumerate(text.split("\n"), 1):
        if (row and row != i) or (name and name not in line):
            continue
        for match in _IDENTIFIER.finditer(line):
            if name and match.group() != name or col and not match.start() < col <= match.end():
                continue
            hits.append((match.group(), _position(i - 1, len(line[:match.start()].encode("utf-16-le")) // 2)))
            if len(hits) > 1:
                if row or args["action"] in _SEMANTIC + _REFACTOR:
                    raise _Refused("Ambiguous identifier. Specify line and column.")
                return name, None
    if not hits:
        if row or args["action"] in _SEMANTIC + _REFACTOR:
            raise _Refused("Identifier not found at that position.")
        return name, None
    return hits[0]


class _Site(NamedTuple):
    name: str
    line: int
    column: int
    kind: str
    owner: str = ""


_DEFS = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _module(path):
    name = path.with_suffix("")
    package = "__init__" if _family(path) == "PYTHON" else "index"
    return name.parent if name.name == package else name


def _python(path, text, imports):
    """Structural sites plus import edges, without importing the user's code."""
    text = text.lstrip("\ufeff")
    tree = ast.parse(text)
    lines = text.split("\n")

    def walk(node, owner="", call=False):
        name, kind = None, "reference"
        if isinstance(node, ast.Import):
            imports.update(Path(*a.name.split(".")) for a in node.names)
            return
        if isinstance(node, ast.ImportFrom):
            if node.level <= len(path.parents):
                base = path.parents[node.level - 1] if node.level else Path()
                if node.module:
                    base = base.joinpath(*node.module.split("."))
                    imports.add(base)
                imports.update(base / a.name for a in node.names)
            # ast.alias lacks positions on 3.9. Tokenize just this statement.
            segment = lines[node.lineno - 1:node.end_lineno]
            segment[-1] = segment[-1][:_column(segment[-1], node.end_col_offset, "utf-8")]
            first = _column(segment[0], node.col_offset, "utf-8")
            segment[0] = segment[0][first:]
            in_names = False
            for token in tokenize.generate_tokens(io.StringIO("\n".join(segment)).readline):
                if token.string == "import":
                    in_names = True
                elif in_names and token.type == tokenize.NAME and token.string != "as":
                    row, col = token.start
                    yield _Site(token.string, row + node.lineno - 1, col + 1 + (first if row == 1 else 0),
                                "import", owner)
            return
        if isinstance(node, _DEFS):
            name, kind = node.name, "definition"
        elif isinstance(node, ast.arg):
            name, kind = node.arg, "definition"
        elif isinstance(node, (ast.Name, ast.Attribute)):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if isinstance(node.ctx, ast.Store):
                kind = "definition"
            elif call:
                kind = "call"
        if name:
            row = node.lineno
            line = lines[row - 1]
            if isinstance(node, ast.Attribute):
                row = node.end_lineno
                col = _column(lines[row - 1], node.end_col_offset, "utf-8") - len(name)
            else:
                col = _column(line, node.col_offset, "utf-8")
                if isinstance(node, _DEFS):
                    token = "class" if isinstance(node, ast.ClassDef) else "def"
                    col = line.find(name, line.index(token, col) + len(token))
            yield _Site(name, row, col + 1, kind, owner)
        if isinstance(node, _DEFS):
            owner = node.name
        for child in ast.iter_child_nodes(node):
            yield from walk(child, owner, isinstance(node, ast.Call) and node.func is child)

    yield from walk(tree)


def _javascript(path, text, imports):
    tree = syntax_tree(path.suffix, text.encode())
    if tree is None:
        raise _Refused("Install conch-shell[intel] for JS/TS indexing or configure CONCH_LSP_TYPESCRIPT.")
    lines = text.split("\n")
    stack = [(tree, "")]
    while stack:
        node, owner = stack.pop()
        if node.type in ("import_statement", "export_statement"):
            source = node.child_by_field_name("source")
            if source:
                module = source.text.decode()[1:-1]
                if module.startswith("."):
                    target = Path(os.path.normpath(path.parent / module))
                    imports.add(_module(target) if target.suffix in _LANG else target)
        elif node.type in _DECLARATIONS:
            name = node.child_by_field_name("name")
            if name:
                owner = name.text.decode()
        elif node.type in ("identifier", "property_identifier", "type_identifier"):
            name = node.text.decode()
            parent = node.parent
            kind = "reference"
            if parent.type in _DECLARATIONS and parent.child_by_field_name("name") == node:
                kind = "definition"
            else:
                target = parent if parent.type == "member_expression" and parent.child_by_field_name("property") == node else node
                if target.parent.type == "call_expression" and target.parent.child_by_field_name("function") == target:
                    kind = "call"
            row, offset = node.start_point
            yield _Site(name, row + 1, _column(lines[row], offset, "utf-8") + 1, kind, owner)
        stack.extend((child, owner) for child in reversed(node.named_children))


def _tests(path, graph):
    """Reverse import closure, with matching test filenames as a second signal."""
    dependents = defaultdict(set)
    for source, modules in graph.items():
        for module in modules:
            dependents[module].add(source)
    seen, queue = {path}, deque([path])
    while queue:
        module = _module(queue.popleft())
        candidates = dependents[module]
        if module.parts and module.parts[0] == "src":
            candidates = candidates | dependents[Path(*module.parts[1:])]
        for dependent in candidates - seen:
            seen.add(dependent)
            queue.append(dependent)
    stem = path.stem
    for test in sorted(graph):
        if not re.search(r"^test(?:_|$)|_test$|\.(?:test|spec)$", test.stem) and "__tests__" not in test.parts:
            continue
        if test in seen:
            yield str(test), "import dependency or changed test"
        elif test.stem in (f"test_{stem}", f"{stem}_test", f"{stem}.test", f"{stem}.spec"):
            yield str(test), "filename match"


class _Entry(NamedTuple):
    stamp: tuple
    imports: set
    sites: list


def _index(root, path, action, symbol, cache):
    family = _family(path)
    deadline = time.monotonic() + 4
    context = _sensitive_context()
    graph, hits = {}, []
    skipped = total = site_count = 0
    limited = False
    previous = cache.get(family, {})
    current = {}

    def walk_error(_):
        nonlocal skipped
        skipped += 1
    # No project commands, imports or git hooks. Bound both traversal and parsing.
    for base, dirs, names in os.walk(root, onerror=walk_error):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in WALK_SKIP_DIRS
                         and d not in ("dist", "target", "build", "vendor"))
        for name in sorted(names):
            source = Path(base) / name
            if source.suffix not in _LANG or _family(source) != family:
                continue
            if (total >= _MAX_BYTES or len(graph) + skipped >= _MAX_FILES or site_count >= _MAX_SITES
                    or len(hits) >= _MAX_RESULTS or time.monotonic() >= deadline):
                limited = True
                break
            rel = source.relative_to(root)
            try:
                _checked(root, source, context)
                stat = source.stat()
                stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                entry = previous.get(rel)
                if entry and entry.stamp == stamp:
                    _authorize(source)  # A cached symbol is still a read.
                else:
                    text = _read(source)
                    imports, sites = set(), []
                    parser = _python if family == "PYTHON" else _javascript
                    for site in parser(rel, text, imports):
                        if len(sites) + site_count >= _MAX_SITES:
                            limited = True
                            break
                        sites.append(site)
                    entry = _Entry(stamp, imports, sites)
                total += stat.st_size
                site_count += len(entry.sites)
                graph[rel] = entry.imports
                if not limited:
                    current[rel] = entry
                if not symbol:
                    continue
                for site in entry.sites:
                    if action == "definition" and site.kind == "definition" and site.name == symbol:
                        detail = "definition"
                    elif action == "references" and site.kind != "definition" and site.name == symbol:
                        detail = site.kind
                    elif action == "callers" and site.kind == "call" and site.name == symbol:
                        detail = f"{site.owner or '<module>'} -> {site.name}"
                    elif action == "callees" and site.kind == "call" and site.owner == symbol:
                        detail = f"{site.owner} -> {site.name}"
                    else:
                        continue
                    hits.append(f"{rel}:{site.line}:{site.column} {detail}")
                    if len(hits) == _MAX_RESULTS:
                        break
            except _Refused:
                if source == path:
                    raise
                skipped += 1
            except (OSError, SyntaxError, ValueError, RuntimeError):
                skipped += 1
        if limited or time.monotonic() >= deadline:
            limited = True
            break
    cache[family] = current
    if action == "affected_tests":
        hits = list(_tests(path.relative_to(root), graph))
        limited |= path.relative_to(root) not in graph
    return hits, limited or bool(skipped), skipped


def _candidates(root, path, action, symbol, cache):
    hits, partial, skipped = _index(root, path, action, symbol, cache)
    if action == "affected_tests":
        hits = [f"{test} ({why})" for test, why in hits]
    backend = "Python AST" if _family(path) == "PYTHON" else "Tree-sitter"
    header = f"{backend} {action} candidates (structural, not binding-resolved)"
    if partial or len(hits) >= _MAX_RESULTS:
        header += f" [partial index/results; {skipped} skipped]"
    return "\n".join([header] + (hits[:_MAX_RESULTS] or ["No matches."]))


def _syntax(path, text):
    if _family(path) == "PYTHON":
        try:
            compile(text.lstrip("\ufeff"), str(path), "exec", dont_inherit=True)
        except SyntaxError as exc:
            return [f"{path}:{exc.lineno}:{exc.offset} {exc.msg}"]
        return []
    tree = syntax_tree(path.suffix, text.encode())
    if tree is None:
        raise _Refused("Install conch-shell[intel] or configure CONCH_LSP_TYPESCRIPT.")
    errors, stack = [], [tree]
    while stack and len(errors) < _MAX_RESULTS:
        node = stack.pop()
        if node.is_error or node.is_missing:
            row, col = node.start_point
            errors.append(f"{path}:{row + 1}:{col + 1} syntax error ({node.type})")
        elif node.has_error:
            stack.extend(reversed(node.children))
    return errors


def _uri_path(root, uri):
    parts = urlsplit(uri)
    if parts.scheme != "file" or parts.netloc or parts.query or parts.fragment or not parts.path.startswith("/"):
        raise _Refused("Language server returned a non-local URI.")
    return _checked(root, Path(unquote(parts.path)))


def _locations(root, result):
    hits = []
    if isinstance(result, dict):
        result = [result]
    previous = None
    for item in result or ():
        try:
            path = _uri_path(root, item.get("uri") or item["targetUri"])
            start = (item.get("selectionRange") or item.get("range") or item["targetSelectionRange"])["start"]
            if path != previous:
                lines = _read(path).split("\n")
                previous = path
            row = start["line"]
            col = _column(lines[row], start["character"])
        except (_Refused, OSError, UnicodeError):
            continue
        hits.append(f"{path.relative_to(root)}:{row + 1}:{col + 1} {item.get('name', '')}".rstrip())
        if len(hits) == _MAX_RESULTS:
            hits.append("[results truncated]")
            break
    return hits


def _edit_offset(lines, starts, pos):
    row, char = pos["line"], pos["character"]
    if type(row) is not int or type(char) is not int or not 0 <= row < len(lines):
        raise _Refused("Invalid workspace edit position.")
    line = lines[row].removesuffix("\r")
    try:
        col = _column(line, char)
    except UnicodeError:
        raise _Refused("Workspace edit splits a Unicode character.") from None
    return starts[row] + col, col


def _changes(root, result, old, new, origin, position, documents=None):
    """Only existing, in-scope text files. Validate the entire edit before preview."""
    if not isinstance(result, dict) or set(result) not in ({"changes"}, {"documentChanges"}):
        raise _Refused("Server returned no edit or an unsupported workspace edit.")
    docs = [(uri, None, edits) for uri, edits in result.get("changes", {}).items()]
    for change in result.get("documentChanges", []):
        if set(change) != {"textDocument", "edits"}:
            raise _Refused("File operations are not supported.")
        doc = change["textDocument"]
        docs.append((doc["uri"], doc.get("version"), change["edits"]))
    if not 0 < len(docs) <= 40:
        raise _Refused("Workspace edit must affect between 1 and 40 files.")
    plan = {}
    found = False
    total = 0
    for uri, version, edits in docs:
        path = _uri_path(root, uri)
        if (path in plan or _family(path) != _family(origin) or not isinstance(edits, list)
                or not 0 < len(edits) <= 2000):
            raise _Refused("Invalid or oversized workspace edit.")
        snapshot = documents.get(path) if documents is not None else None
        text = _read(path)
        if ((documents is not None and path == origin and not snapshot) or
                (snapshot and text != snapshot.text) or
                (version is not None and (type(version) is not int or not snapshot or version != snapshot.version))):
            raise _Refused("Files changed during the request; preview again.")
        if old and new in text and any(m.group() == new for m in _IDENTIFIER.finditer(text)):
            raise _Refused(f"Potential name collision in {path.relative_to(root)}; choose another name.")
        lines = text.split("\n")
        starts = [0]
        for line in lines:
            starts.append(starts[-1] + len(line) + 1)
        replacements = []
        for edit in edits:
            if set(edit) != {"range", "newText"} or set(edit["range"]) != {"start", "end"}:
                raise _Refused("Only plain text edits are supported.")
            start, end = edit["range"]["start"], edit["range"]["end"]
            left, col = _edit_offset(lines, starts, start)
            right, _ = _edit_offset(lines, starts, end)
            replacement = edit["newText"]
            if left > right or not isinstance(replacement, str) or "\x00" in replacement:
                raise _Refused("Invalid text edit.")
            if old:
                match = _IDENTIFIER.match(text, left)
                if (replacement != new or not match or match.group() != old or match.end() != right
                        or (left and _IDENTIFIER.fullmatch("a" + text[left - 1]))):
                    raise _Refused("Rename does not match the current identifier.")
                found |= path == origin and start == position
            replacements.append((left, right, replacement, start["line"] + 1, col + 1))
        pieces, details = [], []
        previous, cursor = -1, 0
        for left, right, replacement, row, col in sorted(replacements):
            if left < cursor or left == previous:
                raise _Refused("Workspace edit has overlapping edits.")
            pieces.extend((text[cursor:left], replacement))
            previous, cursor = left, right
            if len(details) < 10:
                detail = f"{row}:{col}"
                if not old:
                    detail += f" {_visible(text[left:right], 240)!r} -> {_visible(replacement, 240)!r}"
                details.append(detail)
        pieces.append(text[cursor:])
        updated = "".join(pieces)
        data = updated.encode()
        total += max(len(data), path.stat().st_size)
        if updated == text or len(data) > _MAX_SOURCE or total > _MAX_BYTES:
            raise _Refused("Empty or oversized workspace edit.")
        if _family(path) == "PYTHON":
            if _syntax(path, updated):
                raise _Refused("Workspace edit would leave invalid Python syntax.")
        else:
            tree = syntax_tree(path.suffix, data)
            if tree is not None and tree.has_error:
                raise _Refused("Workspace edit would leave invalid JavaScript/TypeScript syntax.")
        plan[path] = (text, updated, f"{len(edits)} edit(s) at " + (", " if old else "\n  ").join(details))
    if origin not in plan or (old and not found):
        raise _Refused("Workspace edit did not include the requested target.")
    return plan


def _action_range(text, args):
    if args.get("symbol"):
        symbol, start = _identifier(text, args)
        end = _position(start["line"], start["character"] + len(symbol.encode("utf-16-le")) // 2)
    elif "line" in args:
        row, col = args["line"], args.get("column")
        lines = text.split("\n")
        if type(row) is not int or not 1 <= row <= len(lines):
            raise _Refused("Invalid code action line.")
        line = lines[row - 1].removesuffix("\r")
        if col is not None and (type(col) is not int or not 1 <= col <= len(line) + 1):
            raise _Refused("Invalid code action column.")
        start = _position(row - 1, len(line[:col - 1].encode("utf-16-le")) // 2 if col else 0)
        end = start if col else _position(row - 1, len(line.encode("utf-16-le")) // 2)
    elif "column" in args:
        raise _Refused("Specify a line with column.")
    else:
        start, end = _position(0, 0), _at(text, len(text))
    return {"start": start, "end": end}


def _actions(server, items, organize):
    provider = server.caps.get("codeActionProvider")
    resolve = isinstance(provider, dict) and provider.get("resolveProvider")
    choices = []
    for item in items or ():
        if not isinstance(item, dict) or "command" in item or "disabled" in item:
            continue
        kind = item.get("kind", "")
        allowed = ("source.organizeImports",) if organize else (
            "quickfix", "refactor", "source.organizeImports", "source.addMissingImports", "source.fixAll")
        if not any(kind == k or kind.startswith(k + ".") for k in allowed):
            continue
        edit = item.get("edit")
        if edit is not None:
            if not isinstance(edit, dict) or set(edit) not in ({"changes"}, {"documentChanges"}):
                continue
            if not (edit.get("changes") or edit.get("documentChanges")):
                continue
            if any("kind" in change for change in edit.get("documentChanges", ())):
                continue
        elif not (resolve and "data" in item):
            continue
        choices.append(item)
        if len(choices) == _MAX_RESULTS:
            break
    return choices


def _hover(result):
    contents = (result or {}).get("contents", [])
    if not isinstance(contents, list):
        contents = [contents]
    return "\n".join(c if isinstance(c, str) else c["value"] for c in contents) or "No hover information."


_INVALID = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError, tokenize.TokenError)


class CodeIntelClient:
    name = "code_intel"

    def __init__(self, files: FileToolsClient):
        self.files = files
        self._preview = None
        self._active = None
        self._lock = threading.Lock()
        self._root = None
        self._servers = {}
        self._index = {}

    @property
    def cwd(self):
        return self.files.cwd

    def _reset(self):
        self._preview = None
        self._index.clear()
        for server in self._servers.values():
            server.close()
        self._servers.clear()

    def close(self):
        active = self._active
        if active is not None:
            active.close()
        with self._lock:
            self._reset()

    def _workspace(self):
        root = Path(self.cwd).resolve()
        if root != self._root:
            self._reset()
            self._root = root
        return root

    @contextmanager
    def _session(self, command, root, family):
        server = self._servers.get(family)
        if server is None or not server.arm():
            if server is not None:
                server.close()
            server = self._servers[family] = LanguageServer(command, root)
            if not server.arm():
                server.close()
                raise _Refused("Language server failed to start.")
        self._active = server
        try:
            yield server
        finally:
            self._active = None
            if server.caps is None or not server.arm(idle=True):
                self._servers.pop(family).close()

    def affected_tests(self, path):
        """Machine-readable post-edit test selection; uncertain results are partial."""
        with self._lock:
            try:
                root = self._workspace()
                source = _checked(root, Path(path))
                _authorize(source)
                hits, partial, _ = _index(root, source, "affected_tests", None, self._index)
                return [test for test, _ in hits], partial
            except _INVALID:
                return [], True

    def _result(self, text, error=False):
        text = self.files._cap(_redact(text)[0])
        return self.files._text("\n".join(_visible(line) for line in text.split("\n")), error=error)

    def call_tool(self, name, arguments):
        if name != self.name:
            return self._result("Error: unknown tool.", True)
        with self._lock:
            try:
                return self._run(arguments or {})
            except _Refused as exc:
                return self._result(f"Error: {exc}", True)
            except _INVALID:
                return self._result("Error: invalid source, arguments or language server response.", True)

    def after_edit(self, path):
        """Append only actual findings, not noise on every successful edit."""
        if Path(path).suffix not in _LANG:
            return ""
        result = self.call_tool(self.name, {"action": "diagnostics", "path": str(path)})
        text = result["content"][0]["text"]
        return "" if result.get("isError") or text.endswith("No diagnostics.") else text

    def _run(self, args):
        action = args.get("action")
        if action not in _ACTIONS or not args.get("path"):
            raise _Refused("Specify a supported action and path.")
        if type(args.get("apply", False)) is not bool or (args.get("apply") and action not in _REFACTOR):
            raise _Refused("Only a previewed refactoring can be applied.")
        root = self._workspace()
        path = _checked(root, Path(args["path"]))
        text = _read(path)
        if action == "affected_tests":
            return self._result(_candidates(root, path, action, None, self._index))
        family = _family(path)
        command = _server(root, family)
        previous = self._servers.get(family)
        if previous and previous.command != command:
            self._servers.pop(family).close()
            self._preview = None
        if command and command[1] == "server" and action not in ("diagnostics", "code_actions", "organize_imports"):
            command = None  # Ruff offers diagnostics and fixes, not binding resolution.
        if action in _SEMANTIC + _REFACTOR and not command:
            raise _Refused(f"{action} requires CONCH_LSP_{family} with {action} support.")
        position = symbol = new = None
        if action in ("code_actions", "organize_imports"):
            position = _action_range(text, args)
        elif action != "diagnostics":
            symbol, position = _identifier(text, args)
        if action == "rename":
            new = args.get("new_name")
            if (not new or len(new) > 128 or new == symbol or not _IDENTIFIER.fullmatch(new)
                    or family == "PYTHON" and (keyword.iskeyword(new) or not new.isidentifier())
                    or family == "TYPESCRIPT" and new in _JS_RESERVED):
                raise _Refused("Provide a distinct, valid new_name.")
        if action in _REFACTOR:
            # Bind user inputs, not a derived range (the latter moves when the
            # file changes, concealing the stale-preview explanation).
            key = (root, command, path, action, args.get("symbol"), args.get("line"),
                   args.get("column"), new, args.get("query"))
            if args.get("apply"):
                if not self._preview or self._preview[0] != key:
                    raise _Refused("Preview this exact refactoring before applying it.")
                return self._apply(root, self._preview[1])
            self._preview = None
        if not command or (position is None and action != "diagnostics"):
            if action == "diagnostics":
                errors = _syntax(path.relative_to(root), text)
                return self._result("Syntax only:\n" + ("\n".join(errors) or "No diagnostics."))
            return self._result(_candidates(root, path, action, symbol, self._index))
        with self._session(command, root, family) as server:
            result = server.query(path, text, action, position, new, lambda p: _read(_checked(root, p)))
            if action in _REFACTOR:
                if action == "rename":
                    title = f"{symbol} -> {new}"
                else:
                    choices = _actions(server, result, action == "organize_imports")
                    query = args.get("query")
                    if not query:
                        if not choices:
                            return self._result("No supported edit-only actions. Commands are never executed.")
                        rows = [f"{i}. {_visible(item['title'], 300)}" for i, item in enumerate(choices, 1)]
                        return self._result("Choose a query number or exact title to preview:\n" + "\n".join(rows))
                    selected = [item for i, item in enumerate(choices, 1)
                                if str(i) == query or item["title"] == query]
                    if len(selected) != 1:
                        raise _Refused("Select one listed action number or exact title.")
                    item = selected[0]
                    title = _visible(item["title"], 300)
                    if not item.get("edit"):
                        item = server.request("codeAction/resolve", **item)
                        if not _actions(server, [item], action == "organize_imports"):
                            raise _Refused("Unsupported code action; commands are never executed.")
                    result = item.get("edit")
                plan = _changes(root, result, symbol, new, path, position, server.documents)
                self._preview = (key, plan)
                summary = [f"Preview {title}. No files written. read_file each, then repeat with apply=true."]
                for target, (_, _, details) in plan.items():
                    summary.append(f"{target.relative_to(root)}: {details}")
                return self._result("\n".join(summary))
        if action == "diagnostics":
            lines = text.split("\n")
            diagnostics = []
            for item in result:
                start = item["range"]["start"]
                row = start["line"]
                col = _column(lines[row], start["character"])
                diagnostics.append(f"{path.relative_to(root)}:{row + 1}:{col + 1} {_visible(item['message'], 500)}")
            return self._result("LSP:\n" + ("\n".join(diagnostics) or "No diagnostics."))
        if action == "hover":
            return self._result("LSP hover:\n" + _hover(result))
        hits = _locations(root, result)
        return self._result("LSP " + action + ":\n" + ("\n".join(hits) or "No in-scope matches."))

    def _apply(self, root, plan):
        changes = []
        for path, (original, updated, _) in plan.items():
            _authorize(_checked(root, path))
            changes.append((path, original, updated))
        if root != Path(self.cwd).resolve():
            raise _Refused("Workspace changed; stopped.")
        # The shared transaction checks the exact preview bytes, read_file
        # history, required policy and approvals for every file before writing.
        result = self.files.apply_edits(changes)
        if not result.get("isError") or result.get("changed_paths"):
            self._preview = None
        for block in result["content"]:
            block["text"] = _redact(block["text"])[0]
        return result
