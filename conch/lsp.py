"""One persistent stdio language server per trusted executable and workspace.

The caller serializes operations. A reader keeps draining notifications even
between queries, and never gives the server authority to edit or run commands.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path
from typing import NamedTuple

from .filetools import _kill_group

_TIMEOUT = 10
_IDLE = 120
_MAX_OPEN = 12
_MAX_MESSAGE = 8 << 20
_MAX_RESULTS = 150
_LANG = {".py": "python", ".pyi": "python", ".js": "javascript", ".jsx": "javascriptreact",
         ".ts": "typescript", ".tsx": "typescriptreact"}


class _Refused(ValueError):
    """Expected refusal with a safe message for the model."""


def _position(line, column):
    return {"line": line, "character": column}


def _at(text, offset):
    row = text.count("\n", 0, offset)
    start = text.rfind("\n", 0, offset) + 1
    return _position(row, len(text[start:offset].encode("utf-16-le")) // 2)


def _delta(old, new):
    """A single replacement in old-document UTF-16 coordinates, never splitting CRLF."""
    start = 0
    limit = min(len(old), len(new))
    while start < limit and old[start] == new[start]:
        start += 1
    if start and old[start - 1] == "\r":
        start -= 1
    end, stop = len(old), len(new)
    while end > start and stop > start and old[end - 1] == new[stop - 1]:
        end -= 1
        stop -= 1
    if end < len(old) and old[end] == "\n" and (old[end - 1:end] == "\r" or new[stop - 1:stop] == "\r"):
        end += 1
        stop += 1
    return {"range": {"start": _at(old, start), "end": _at(old, end)}, "text": new[start:stop]}


class _Document(NamedTuple):
    version: int
    text: str


class LanguageServer:
    def __init__(self, command, root):
        self.root = root
        self.command = command
        self.caps = None
        self.documents = OrderedDict()
        self._version = self._serial = 0
        self._response = None
        self._diagnostics = {}
        self._dirty = set()
        self._condition = threading.Condition()
        self._write_lock = threading.Lock()
        self._dead = False
        self._timer = None
        # Do not forward model keys, NODE_OPTIONS, PYTHONPATH or project executables.
        env = {k: os.environ[k] for k in ("HOME", "LANG", "TMPDIR", "SystemRoot") if k in os.environ}
        env["PATH"] = os.pathsep.join(p for p in os.get_exec_path()
                                     if os.path.isabs(p) and not Path(p).resolve().is_relative_to(root))
        self.proc = subprocess.Popen(command, cwd=str(Path(command[0]).parent), env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self._reader = threading.Thread(target=self._listen, daemon=True, name="conch-lsp")
        self._reader.start()

    def arm(self, idle=False):
        """Bound a whole query (including blocked pipe writes), or reap an idle server."""
        with self._condition:
            if self._dead or self.proc.poll() is not None:
                return False
            if self._timer:
                self._timer.cancel()
            timer = threading.Timer(_IDLE if idle else _TIMEOUT, lambda: self.close(timer))
            timer.daemon = True
            self._timer = timer
            timer.start()
            return True

    def close(self, timer=None):
        with self._condition:
            if self._dead or (timer is not None and timer is not self._timer):
                return
            self._dead = True
            self.documents.clear()
            self._diagnostics.clear()
            self._dirty.clear()
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._condition.notify_all()
        _kill_group(self.proc)
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        self.proc.stdin.close()
        self.proc.stdout.close()
        if self._reader is not threading.current_thread():
            self._reader.join(timeout=1)

    def _send(self, **body):
        payload = json.dumps({"jsonrpc": "2.0", **body}, ensure_ascii=False).encode()
        with self._write_lock:
            self.proc.stdin.write(f"Content-Length: {len(payload)}\r\n\r\n".encode())
            self.proc.stdin.write(payload)
            self.proc.stdin.flush()

    def _receive(self):
        stream = self.proc.stdout
        length = 0
        for _ in range(32):
            header = stream.readline(4096)
            if not header:
                raise EOFError
            if header == b"\r\n":
                break
            key, _, value = header.partition(b":")
            if key.lower() == b"content-length":
                length = int(value)
        else:
            raise ValueError
        if not 0 < length <= _MAX_MESSAGE:
            raise ValueError
        return json.loads(stream.read(length))

    def _listen(self):
        try:
            while True:
                msg = self._receive()
                method = msg.get("method")
                if method and "id" in msg:
                    if method == "workspace/configuration":
                        self._send(id=msg["id"], result=[None] * len(msg["params"]["items"]))
                    else:
                        self._send(id=msg["id"], error={"code": -32601, "message": "Unsupported"})
                elif method == "textDocument/publishDiagnostics":
                    info = msg["params"]
                    uri = info["uri"]
                    with self._condition:
                        current = self._diagnostics.get(uri)
                        if current and info.get("version") in (None, current[0]):
                            self._diagnostics[uri] = (current[0], info["diagnostics"][:_MAX_RESULTS])
                            self._condition.notify_all()
                elif not method and msg.get("id") == self._serial:
                    with self._condition:
                        self._response = msg
                        self._condition.notify_all()
        except (EOFError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            self.close()

    def request(self, method, **params):
        self._serial += 1
        received = False
        try:
            self._send(id=self._serial, method=method, params=params)
            with self._condition:
                self._condition.wait_for(lambda: self._dead or self._response is not None)
                if self._dead:
                    raise _Refused("Language server disconnected or timed out.")
                msg, self._response = self._response, None
                received = True
        finally:
            # An interrupted request must not be mistaken for the next reply.
            if not received:
                self.close()
        if "error" in msg:
            raise _Refused(f"Language server refused {method}.")
        return msg["result"]

    def _initialize(self):
        options = {}
        if self.command[1] == "--stdio" and Path(self.command[0]).name == "typescript-language-server":
            # Never launch the project's node_modules/typescript/lib/tsserver.js.
            binary = Path(self.command[0]).resolve()
            tsserver = binary.parents[2] / "typescript" / "lib" / "tsserver.js"
            if not tsserver.is_file() or tsserver.resolve().is_relative_to(self.root):
                raise _Refused("Install TypeScript alongside the trusted typescript-language-server.")
            options = {"tsserver": {"path": str(tsserver), "useSyntaxServer": "never"},
                       "disableAutomaticTypingAcquisition": True}
        actions = {"codeActionLiteralSupport": {"codeActionKind": {"valueSet": [
            "quickfix", "refactor", "source.organizeImports", "source.addMissingImports", "source.fixAll"]}},
            "resolveSupport": {"properties": ["edit"]}, "dataSupport": True}
        caps = self.request("initialize", processId=os.getpid(), rootUri=self.root.as_uri(),
                            workspaceFolders=[{"name": self.root.name, "uri": self.root.as_uri()}],
                            initializationOptions=options,
                            capabilities={"textDocument": {
                                "diagnostic": {}, "callHierarchy": {}, "codeAction": actions,
                                "typeDefinition": {}, "implementation": {}, "hover": {"contentFormat": ["plaintext"]},
                                "publishDiagnostics": {"relatedInformation": True, "versionSupport": True}},
                                "general": {"positionEncodings": ["utf-16"]}})["capabilities"]
        if caps.get("positionEncoding", "utf-16") != "utf-16":
            raise _Refused("Language server does not use UTF-16 positions.")
        self._send(method="initialized", params={})
        self.caps = caps

    def _forget(self, path):
        self.documents.pop(path)
        self._dirty.discard(path)
        uri = path.as_uri()
        with self._condition:
            self._diagnostics.pop(uri, None)
        self._send(method="textDocument/didClose", params={"textDocument": {"uri": uri}})

    def _sync(self, path, text, *, refresh=False):
        previous = self.documents.get(path)
        unchanged = previous and previous.text == text
        if unchanged and not refresh:
            return
        if previous and not unchanged:
            self._dirty.update(self.documents)
        sync = self.caps.get("textDocumentSync", 1)
        if isinstance(sync, dict):
            sync = sync.get("change", 0)
        if previous and not sync:
            self._forget(path)
            previous = None
        elif not previous and len(self.documents) >= _MAX_OPEN:
            self._forget(next(iter(self.documents)))
        self._dirty.discard(path)
        self._version += 1
        self.documents[path] = _Document(self._version, text)
        doc = {"uri": path.as_uri(), "version": self._version}
        with self._condition:
            self._diagnostics[doc["uri"]] = (self._version, None)
        if previous:
            # A dependency changed while this buffer stayed byte-identical.
            # Ask push-only servers to republish a fresh version, not a cached
            # result from before the dependency change.
            if sync == 2 and unchanged:
                zero = _position(0, 0)
                change = {"range": {"start": zero, "end": zero}, "text": ""}
            else:
                change = _delta(previous.text, text) if sync == 2 else {"text": text}
            self._send(method="textDocument/didChange", params={"textDocument": doc, "contentChanges": [change]})
        else:
            self._send(method="textDocument/didOpen", params={"textDocument": {
                **doc, "languageId": _LANG[path.suffix], "text": text}})

    def _items(self, doc):
        if "diagnosticProvider" in self.caps:
            return self.request("textDocument/diagnostic", textDocument=doc)["items"][:_MAX_RESULTS]
        with self._condition:
            self._condition.wait_for(lambda: self._dead or self._diagnostics[doc["uri"]][1] is not None)
            if self._dead:
                raise _Refused("Language server disconnected or timed out waiting for diagnostics.")
            return self._diagnostics[doc["uri"]][1]

    def query(self, path, text, action, position, new_name, read):
        if self.caps is None:
            self._initialize()
        # An edit outside this tool can also affect references, imports and rename.
        for other in tuple(self.documents):
            if other != path:
                try:
                    current = read(other)
                except (OSError, ValueError, RuntimeError):
                    self._dirty.update(self.documents)
                    self._forget(other)
                else:
                    self._sync(other, current)
        refresh = (action in ("diagnostics", "code_actions", "organize_imports")
                   and "diagnosticProvider" not in self.caps and path in self._dirty)
        self._sync(path, text, refresh=refresh)
        self.documents.move_to_end(path)
        doc = {"uri": path.as_uri()}
        if action == "diagnostics":
            return self._items(doc)
        if action in ("code_actions", "organize_imports"):
            context = {"diagnostics": self._items(doc)}
            provider = self.caps.get("codeActionProvider")
            kinds = provider.get("codeActionKinds", []) if isinstance(provider, dict) else []
            if action == "organize_imports":
                context["only"] = [k for k in kinds if k.startswith("source.organizeImports.")] or [
                    "source.organizeImports"]
            else:
                # TS quick fixes are commands; its explicitly requested source
                # action provides the same imports as a versioned WorkspaceEdit.
                imports = [k for k in kinds if k.split(".")[:2] == ["source", "addMissingImports"]]
                if imports:
                    context["only"] = imports + ["quickfix", "refactor", "source.fixAll"]
            return self.request("textDocument/codeAction", textDocument=doc, range=position, context=context)
        if _LANG[path.suffix] == "python" and "diagnosticProvider" not in self.caps:
            # Pyright accepts requests before it has enumerated the workspace;
            # a rename at that point silently edits just the open document.
            self._items(doc)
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
        method = "typeDefinition" if action == "type_definition" else action
        return self.request("textDocument/" + method, **params)
