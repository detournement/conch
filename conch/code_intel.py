"""Workspace-local navigation and guarded refactoring for the coding tools.

Only an operator-selected language server may supply edits. The structural
index is deliberately labelled as candidates: matching two syntax nodes by
name does not prove they refer to the same binding.
"""
from __future__ import annotations

import ast
import hashlib
import io
import json
import keyword
import os
import re
import subprocess
import threading
import time
import tokenize
from collections import defaultdict, deque
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from .filetools import (FileToolsClient, WALK_SKIP_DIRS, _kill_group, _redact,
                        _sensitive_context, _visible, sensitive_path_reason)
from .policy import evaluate_required_policy
from .repomap import _DECLARATIONS, syntax_tree

_ACTIONS = ("definition", "references", "callers", "callees", "diagnostics", "rename", "affected_tests")
CODE_INTEL_TOOL = {
    "type": "function",
    "function": {
        "name": "code_intel",
        "description": (
            "Navigate Python/JS/TS code in the session directory. Use path + symbol, "
            "adding 1-based line/column for ambiguous names. Diagnostics and affected_tests "
            "need just path. Uses a trusted language server if enabled; structural results "
            "are candidates. Rename needs a server: first preview with new_name, then "
            "read_file each affected file and repeat with apply=true. Each file goes "
            "through edit_file approval; stopping can leave a partial rename."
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
                "apply": {"type": "boolean"},
            },
            "required": ["action", "path"], "additionalProperties": False,
        },
    },
}

_LANG = {".py": "python", ".pyi": "python", ".js": "javascript", ".jsx": "javascriptreact",
         ".ts": "typescript", ".tsx": "typescriptreact"}
_SERVER = {
    "PYTHON": {"pyright-langserver": "--stdio", "basedpyright-langserver": "--stdio", "ruff": "server"},
    "TYPESCRIPT": {"typescript-language-server": "--stdio"},
}
_MAX_SOURCE = 1 << 20
_MAX_FILES = 2000
_MAX_BYTES = 16 << 20
_MAX_RESULTS = 150
_TIMEOUT = 10
_IDENTIFIER = re.compile(r"(?:[^\W\d]|\$)[\w$]*")
_JS_RESERVED = frozenset("""
    await break case catch class const continue debugger default delete do else enum
    export extends false finally for function if implements import in instanceof
    interface let new null package private protected public return static super switch
    this throw true try typeof var void while with yield
""".split())


class _Refused(ValueError):
    """Expected refusal with a safe message for the model."""


def _family(path):
    return "PYTHON" if path.suffix in (".py", ".pyi") else "TYPESCRIPT"


def _checked(root, path, context=None):
    path = root / path
    if (not path.is_relative_to(root) or path.resolve() != path or path.suffix not in _LANG
            or any(part.lower() == ".git" for part in path.parts)
            or sensitive_path_reason(str(path), context) or not path.is_file()):
        raise _Refused("Expected a non-sensitive, regular Python/JS/TS file inside cwd (no symlinks).")
    return path


def _read(path):
    payload = {"tool": "read_file", "arguments": {"path": str(path)}}
    if not evaluate_required_policy("pre_tool_use", payload).allowed:
        raise _Refused("Read denied by required policy.")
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


def _position(line, column):
    return {"line": line, "character": column}


def _column(line, offset, encoding="utf-16-le"):
    """AST and Tree-sitter use byte offsets, LSP UTF-16, tools Unicode columns."""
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
                if row or args["action"] == "rename":
                    raise _Refused("Ambiguous identifier. Specify line and column.")
                return name, None
    if not hits:
        if row or args["action"] == "rename":
            raise _Refused("Identifier not found at that position.")
        return name, None
    return hits[0]


class _Lsp:
    """A bounded, single-query stdio session. No stale buffers between edits."""

    def __init__(self, command, root):
        # In particular, do not forward model keys, NODE_OPTIONS or PYTHONPATH.
        env = {k: os.environ[k] for k in ("HOME", "LANG", "TMPDIR", "SystemRoot") if k in os.environ}
        env["PATH"] = os.pathsep.join(p for p in os.get_exec_path()
                                     if os.path.isabs(p) and not Path(p).resolve().is_relative_to(root))
        self.proc = subprocess.Popen(command, cwd=str(Path(command[0]).parent), env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self.timer = threading.Timer(_TIMEOUT, _kill_group, (self.proc,))
        self.timer.daemon = True
        self.timer.start()
        self.serial = 0
        self.diagnostics = None

    def close(self):
        self.timer.cancel()
        _kill_group(self.proc)
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()

    def send(self, **body):
        payload = json.dumps({"jsonrpc": "2.0", **body}).encode()
        self.proc.stdin.write(f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
        self.proc.stdin.flush()

    def receive(self):
        stream = self.proc.stdout
        length = 0
        for _ in range(32):
            header = stream.readline(4096)
            if not header:
                raise _Refused("Language server disconnected or timed out.")
            if header == b"\r\n":
                break
            key, _, value = header.partition(b":")
            if key.lower() == b"content-length":
                length = int(value)
        if not 0 < length <= 8 << 20:
            raise _Refused("Invalid or oversized language server message.")
        return json.loads(stream.read(length))

    def request(self, method=None, **params):
        if method:
            self.serial += 1
            self.send(id=self.serial, method=method, params=params)
        while method or self.diagnostics is None:
            msg = self.receive()
            op = msg.get("method")
            if op == "textDocument/publishDiagnostics":
                info = msg["params"]
                if info["uri"] == self.uri:
                    self.diagnostics = info["diagnostics"]
            elif op and "id" in msg:
                # Do not execute server requests (applyEdit, showDocument, etc.).
                if op == "workspace/configuration":
                    self.send(id=msg["id"], result=[None] * len(msg["params"]["items"]))
                else:
                    self.send(id=msg["id"], error={"code": -32601, "message": "Unsupported"})
            elif method and msg.get("id") == self.serial:
                if "error" in msg:
                    raise _Refused(f"Language server refused {method}.")
                return msg["result"]
        return self.diagnostics

    def query(self, root, path, text, action, position, new_name):
        self.uri = path.as_uri()
        options = {}
        if _family(path) == "TYPESCRIPT":
            # Without a pinned path typescript-language-server launches the
            # *project's* node_modules/typescript/lib/tsserver.js.
            binary = Path(self.proc.args[0]).resolve()
            tsserver = binary.parents[2] / "typescript" / "lib" / "tsserver.js"
            if not tsserver.is_file() or tsserver.resolve().is_relative_to(root):
                raise _Refused("Install TypeScript alongside the trusted typescript-language-server.")
            options = {"tsserver": {"path": str(tsserver), "useSyntaxServer": "never"},
                       "disableAutomaticTypingAcquisition": True}
        caps = self.request("initialize", processId=os.getpid(), rootUri=root.as_uri(),
                            workspaceFolders=[{"name": root.name, "uri": root.as_uri()}],
                            initializationOptions=options,
                            capabilities={"textDocument": {"diagnostic": {}, "callHierarchy": {},
                                                           "publishDiagnostics": {"relatedInformation": True}},
                                          "general": {"positionEncodings": ["utf-16"]}})["capabilities"]
        if caps.get("positionEncoding", "utf-16") != "utf-16":
            raise _Refused("Language server does not use UTF-16 positions.")
        self.send(method="initialized", params={})
        doc = {"uri": self.uri}
        self.send(method="textDocument/didOpen", params={"textDocument": {
            **doc, "languageId": _LANG[path.suffix], "version": 1, "text": text}})
        if action == "diagnostics" or _family(path) == "PYTHON":
            # Pyright accepts requests before it has enumerated the workspace;
            # a rename at that point silently edits just the open document.
            if "diagnosticProvider" in caps:
                items = self.request("textDocument/diagnostic", textDocument=doc)["items"]
            else:
                items = self.request()  # push diagnostics
            if action == "diagnostics":
                return items
        params = {"textDocument": doc, "position": position}
        if action in ("callers", "callees"):
            items = self.request("textDocument/prepareCallHierarchy", **params)
            if not items:
                return []
            incoming = action == "callers"
            result = self.request("callHierarchy/" + ("incomingCalls" if incoming else "outgoingCalls"),
                                  item=items[0])
            return [call["from" if incoming else "to"] for call in result or ()]
        if action == "references":
            params["context"] = {"includeDeclaration": False}
        elif action == "rename":
            params["newName"] = new_name
        return self.request("textDocument/" + action, **params)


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


def _python(path, text, imports, symbol):
    """Structural sites plus import edges, without importing the user's code."""
    text = text.lstrip("\ufeff")
    tree = ast.parse(text)
    if not symbol:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(Path(*a.name.split(".")) for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level <= len(path.parents):
                base = path.parents[node.level - 1] if node.level else Path()
                if node.module:
                    base = base.joinpath(*node.module.split("."))
                    imports.add(base)
                imports.update(base / a.name for a in node.names)
        return
    lines = text.split("\n")

    def walk(node, owner="", call=False):
        name, kind = None, "reference"
        if isinstance(node, ast.ImportFrom) and any(a.name == symbol for a in node.names):
            # ast.alias doesn't carry source positions until Python 3.10.
            segment = ast.get_source_segment(text, node)
            in_names = False
            for token in tokenize.generate_tokens(io.StringIO(segment).readline):
                if token.string == "import":
                    in_names = True
                elif in_names and token.string == symbol:
                    row, col = token.start
                    if row == 1:
                        col += _column(lines[node.lineno - 1], node.col_offset, "utf-8")
                    yield _Site(symbol, row + node.lineno - 1, col + 1, "import", owner)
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
        if name and (name == symbol or (call and owner == symbol)):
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


def _javascript(path, text, imports, symbol):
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
        elif symbol and node.type in _DECLARATIONS:
            name = node.child_by_field_name("name")
            if name:
                owner = name.text.decode()
        elif symbol and node.type in ("identifier", "property_identifier", "type_identifier"):
            name = node.text.decode()
            parent = node.parent
            kind = "reference"
            if parent.type in _DECLARATIONS and parent.child_by_field_name("name") == node:
                kind = "definition"
            else:
                target = parent if parent.type == "member_expression" and parent.child_by_field_name("property") == node else node
                if target.parent.type == "call_expression" and target.parent.child_by_field_name("function") == target:
                    kind = "call"
            if name == symbol or kind == "call" and owner == symbol:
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
            yield f"{test} (import dependency or changed test)"
        elif test.stem in (f"test_{stem}", f"{stem}_test", f"{stem}.test", f"{stem}.spec"):
            yield f"{test} (filename match)"


def _index(root, path, action, symbol):
    family = _family(path)
    deadline = time.monotonic() + 4
    context = _sensitive_context()
    graph, hits = {}, []
    skipped = total = 0
    limited = False
    # No project commands, imports or git hooks. Bound both traversal and parsing.
    for base, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in WALK_SKIP_DIRS
                         and d not in ("dist", "target", "build", "vendor"))
        for name in sorted(names):
            source = Path(base) / name
            if source.suffix not in _LANG or _family(source) != family:
                continue
            if (total >= _MAX_BYTES or len(graph) + skipped >= _MAX_FILES
                    or len(hits) >= _MAX_RESULTS or time.monotonic() >= deadline):
                limited = True
                break
            rel = source.relative_to(root)
            try:
                text = _read(_checked(root, source, context))
                total += len(text)
                if symbol and symbol not in text:
                    graph[rel] = ()
                    continue
                imports = set()
                parser = _python if family == "PYTHON" else _javascript
                for site in parser(rel, text, imports, symbol):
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
                graph[rel] = imports
            except _Refused:
                if source == path:
                    raise
                skipped += 1
            except (OSError, SyntaxError, ValueError, RuntimeError):
                skipped += 1
        if limited or time.monotonic() >= deadline:
            limited = True
            break
    if action == "affected_tests":
        hits = list(_tests(path.relative_to(root), graph))
    backend = "Python AST" if family == "PYTHON" else "Tree-sitter"
    header = f"{backend} {action} candidates (structural, not binding-resolved)"
    if limited or skipped or len(hits) >= _MAX_RESULTS:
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


def _changes(root, result, old, new, origin, position):
    """Validate every edit before offering a preview. No commands, resource
    operations, arbitrary replacement text, overlapping or out-of-range edits."""
    if not result or set(result) - {"changes", "documentChanges"}:
        raise _Refused("Server returned no rename or an unsupported workspace edit.")
    docs = list(result.get("changes", {}).items())
    for change in result.get("documentChanges", []):
        if "kind" in change:
            raise _Refused("File operations are not supported by rename.")
        docs.append((change["textDocument"]["uri"], change["edits"]))
    if not 0 < len(docs) <= 40:
        raise _Refused("Rename must affect between 1 and 40 files.")
    plan = {}
    found = False
    for uri, edits in docs:
        path = _uri_path(root, uri)
        if path in plan or _family(path) != _family(origin) or not 0 < len(edits) <= 2000:
            raise _Refused("Invalid or oversized rename.")
        text = _read(path)
        if new in text and any(m.group() == new for m in _IDENTIFIER.finditer(text)):
            raise _Refused(f"Potential name collision in {path.relative_to(root)}; choose another name.")
        lines = text.split("\n")
        offsets = []
        for edit in edits:
            start, end = edit["range"]["start"], edit["range"]["end"]
            row = start["line"]
            if (not 0 <= row < len(lines) or end["line"] != row or edit["newText"] != new
                    or end["character"] - start["character"] != len(old.encode("utf-16-le")) // 2):
                raise _Refused("Rename contains a non-identifier edit.")
            col = _column(lines[row], start["character"])
            match = _IDENTIFIER.match(lines[row], col)
            if not match or match.group() != old or (col and _IDENTIFIER.fullmatch("a" + lines[row][col - 1])):
                raise _Refused("Rename does not match the current source.")
            found |= path == origin and start == position
            offsets.append((row, col))
        if len(set(offsets)) != len(offsets):
            raise _Refused("Rename has overlapping edits.")
        plan[path] = (hashlib.sha256(text.encode()).digest(), sorted(offsets, reverse=True))
    if not found:
        raise _Refused("Rename did not include the requested identifier.")
    return plan


class CodeIntelClient:
    name = "code_intel"

    def __init__(self, files: FileToolsClient):
        self.files = files
        self._preview = None
        self._active = None
        self._lock = threading.Lock()

    @property
    def cwd(self):
        return self.files.cwd

    def close(self):
        active = self._active
        if active is not None:
            _kill_group(active.proc)
        with self._lock:
            self._preview = None

    def _query(self, command, *args):
        server = self._active = _Lsp(command, args[0])
        try:
            return server.query(*args)
        finally:
            self._active = None
            server.close()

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
            except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError):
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
        root = Path(self.cwd).resolve()
        path = _checked(root, Path(args["path"]))
        text = _read(path)
        if action == "affected_tests":
            return self._result(_index(root, path, action, None))
        family = _family(path)
        command = _server(root, family)
        if action == "diagnostics":
            rel = path.relative_to(root)
            if command:
                items = self._query(command, root, path, text, action, None, None)
                lines = text.split("\n")
                diagnostics = []
                for item in items[:_MAX_RESULTS]:
                    start = item["range"]["start"]
                    row = start["line"]
                    col = _column(lines[row], start["character"])
                    diagnostics.append(f"{rel}:{row + 1}:{col + 1} {_visible(item['message'], 500)}")
            else:
                diagnostics = _syntax(rel, text)
            backend = "LSP" if command else "Syntax only"
            return self._result(backend + ":\n" + ("\n".join(diagnostics) or "No diagnostics."))
        symbol, position = _identifier(text, args)
        if command and command[1] == "server":  # Ruff is diagnostics-only.
            command = None
        if action == "rename":
            new = args.get("new_name")
            if (not new or len(new) > 128 or new == symbol or not _IDENTIFIER.fullmatch(new)
                    or family == "PYTHON" and (keyword.iskeyword(new) or not new.isidentifier())
                    or family == "TYPESCRIPT" and new in _JS_RESERVED):
                raise _Refused("Provide a distinct, valid new_name.")
            if not command:
                raise _Refused(f"Safe rename requires CONCH_LSP_{family} with rename support.")
            key = (root, path, symbol, position, new)
            if args.get("apply") is True:
                if not self._preview or self._preview[0] != key:
                    raise _Refused("Preview this exact rename before applying it.")
                return self._apply(root, symbol, new, self._preview[1])
            self._preview = None
            result = self._query(command, root, path, text, action, position, new)
            plan = _changes(root, result, symbol, new, path, position)
            self._preview = (key, plan)
            summary = [f"Preview {symbol} -> {new}. No files written. read_file each, then repeat with apply=true."]
            for target, (_, sites) in plan.items():
                locations = ", ".join(f"{r + 1}:{c + 1}" for r, c in reversed(sites[-10:]))
                summary.append(f"{target.relative_to(root)}: {len(sites)} edit(s) at {locations}")
            return self._result("\n".join(summary))
        if command and position is not None:
            result = self._query(command, root, path, text, action, position, None)
            hits = _locations(root, result)
            return self._result("LSP " + action + ":\n" + ("\n".join(hits) or "No in-scope matches."))
        return self._result(_index(root, path, action, symbol))

    def _apply(self, root, old, new, plan):
        changes = []
        for path, (digest, sites) in plan.items():
            original = _read(_checked(root, path))
            data = original.encode()
            if hashlib.sha256(data).digest() != digest:
                raise _Refused("Files changed since preview; preview again.")
            refusal = self.files._unread_error(str(path), str(path.relative_to(root)), data, "rename")
            if refusal:
                raise _Refused(refusal)
            lines = original.split("\n")
            for row, col in sites:
                line = lines[row]
                lines[row] = line[:col] + new + line[col + len(old):]
            updated = "\n".join(lines)
            if _family(path) == "PYTHON" and _syntax(path, updated):
                raise _Refused("Rename would leave invalid Python syntax.")
            edit = {"path": str(path), "old_string": original, "new_string": updated}
            if not evaluate_required_policy("pre_tool_use", {"tool": "edit_file", "arguments": edit}).allowed:
                raise _Refused("Rename denied by required edit_file policy.")
            changes.append((path, original, updated))
        self._preview = None
        changed, messages = [], []
        for path, original, updated in changes:
            try:
                if root != Path(self.cwd).resolve() or _read(_checked(root, path)) != original:
                    messages.append("Workspace changed; stopped.")
                    break
            except (OSError, ValueError, RuntimeError):
                messages.append("File no longer accessible; stopped.")
                break
            result = self.files.call_tool("edit_file", {"path": str(path), "old_string": original,
                                                        "new_string": updated})
            messages.append(result["content"][0]["text"])
            if not result.get("changed_path"):
                break
            changed.append(result["changed_path"])
        partial = len(changed) != len(changes)
        messages.insert(0, f"Rename {'stopped' if partial else 'complete'}: {len(changed)}/{len(changes)} files edited.")
        result = self._result("\n".join(messages), partial)
        if changed:
            result["changed_paths"] = changed
            if len(changed) == 1:
                result["changed_path"] = changed[0]
        return result
