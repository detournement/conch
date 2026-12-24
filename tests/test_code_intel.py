"""Real source trees and, when installed, real stdio language servers."""
import ast
import contextlib
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from conch.code_intel import CodeIntelClient, _actions, _changes, _Refused
from conch.filetools import FileToolsClient
from conch.lsp import _delta
from conch.policy import PolicyRegistry
from conch.repomap import syntax_tree
from conch.tooling import LocalShellPolicy, PermissionState


class CodeIntelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, {"CONCH_LSP_PYTHON": "", "CONCH_LSP_TYPESCRIPT": ""})
        env.start()
        self.addCleanup(env.stop)
        self.files = FileToolsClient(permissions=PermissionState(permission_mode="yolo"))
        self.files.set_cwd(self.root)
        self.client = CodeIntelClient(self.files)
        self.addCleanup(self.client.close)
        self.lib = self.put("lib.py", "def greet(value: str):\n    return value.upper()\n")
        self.app = self.put("app.py", 'from lib import greet\n\ndef show():\n    return "𝄞" + greet("world")\n')
        self.put("tests/test_ui.py", "from app import show\n\ndef test_message():\n    assert show()\n")
        self.put("tests/test_other.py", '# greet()\ntext = "greet()"\n')

    def put(self, path, text):
        path = self.root / path
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
        return path

    def query(self, action, path="lib.py", *, error=False, **kwargs):
        result = self.client.call_tool("code_intel", {"action": action, "path": path, **kwargs})
        msg = result["content"][0]["text"]
        self.assertEqual(error, bool(result.get("isError")), msg)
        return msg

    def test_navigation_and_call_hierarchy_ignore_strings_and_comments(self):
        self.assertIn("lib.py:1:5", self.query("definition", "app.py", symbol="greet"))
        refs = self.query("references", symbol="greet")
        self.assertIn("app.py:4:18", refs)
        self.assertIn("app.py:1:17", refs)
        self.assertNotIn("test_other", refs)
        self.assertNotIn("lib.py:", refs)
        self.assertIn("show -> greet", self.query("callers", symbol="greet"))
        self.assertIn("show -> greet", self.query("callees", "app.py", line=3, column=6))
        self.assertIn("greet -> upper", self.query("callees", symbol="greet"))
        self.assertIn("tests/test_ui.py", self.query("affected_tests"))
        self.assertNotIn("test_other", self.query("affected_tests"))

    def test_index_tracks_cwd_relative_imports_and_cycles(self):
        self.put("src/pkg/__init__.py", "")
        self.put("src/pkg/core.py", "from .web import handler\ndef greet(): pass\n")
        self.put("src/pkg/web.py", "from . import core\ndef handler(): return core.greet()\n")
        self.put("tests/test_web.py", "from pkg.web import handler\n")
        self.assertIn("tests/test_web.py", self.query("affected_tests", "src/pkg/core.py"))
        self.files.set_cwd(self.root / "src/pkg")
        definitions = self.query("definition", "web.py", symbol="greet")
        self.assertIn("core.py:2:5", definitions)
        self.assertNotIn("lib.py", definitions)

    def test_incremental_index_refreshes_changed_files_and_rechecks_policy(self):
        self.assertEqual(self.client.affected_tests(self.lib), (["tests/test_ui.py"], False))
        with patch("conch.code_intel.ast.parse", wraps=ast.parse) as parse:
            self.assertIn("lib.py:1:5", self.query("definition", symbol="greet"))
            self.assertEqual(parse.call_count, 0)
            original = self.app.stat()
            self.app.write_text(self.app.read_text().replace("lib", "foo"))
            os.utime(self.app, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertEqual(self.client.affected_tests(self.lib), ([], False))
            self.assertEqual(parse.call_count, 1)
        self.put("tests/test_new.py", "from lib import greet\n")
        self.assertEqual(self.client.affected_tests("lib.py"), (["tests/test_new.py"], False))
        registry = PolicyRegistry()
        registry.register("no test reads", lambda _, p: not p["arguments"]["path"].endswith("test_new.py"))
        with patch("conch.policy.REQUIRED_POLICY", registry):
            self.assertEqual(self.client.affected_tests(self.lib), ([], True))
        (self.root / "tests/test_new.py").unlink()
        self.assertEqual(self.client.affected_tests(self.lib), ([], False))
        self.assertEqual(self.client.affected_tests(".env"), ([], True))

    def test_incremental_utf16_ranges_do_not_split_crlf(self):
        self.assertEqual(_delta("𝄞a\r\nnext", "𝄞b\r\nnext"), {
            "range": {"start": {"line": 0, "character": 2}, "end": {"line": 0, "character": 3}},
            "text": "b"})
        self.assertEqual(_delta("x\r\n", "x\n"), {
            "range": {"start": {"line": 0, "character": 1}, "end": {"line": 1, "character": 0}},
            "text": "\n"})

    def test_syntax_after_edit_and_invalid_position(self):
        self.assertEqual(self.client.after_edit(self.lib), "")
        self.lib.write_text("def bad(:\n")
        self.assertIn("lib.py:1:", self.client.after_edit(self.lib))
        self.assertIn("lib.py:1:", self.query("diagnostics"))
        self.query("definition", "app.py", line=9999, column=1, error=True)

    def test_guards_sensitive_links_and_untrusted_server_paths(self):
        self.put(".env.py", "def greet(): pass\n")
        (self.root / "linked.py").symlink_to(self.lib)
        for path in (".env.py", "linked.py", __file__):
            self.query("diagnostics", path, error=True)
        refs = self.query("definition", symbol="greet")
        self.assertNotIn(".env", refs)
        self.assertNotIn("linked", refs)
        exe = self.put("pyright-langserver", "#!/bin/sh\nexit 1\n")
        exe.chmod(0o700)
        with patch("conch.lsp.subprocess.Popen") as launch:
            self.files.configure({"CONCH_LSP_PYTHON": str(exe)})
            self.query("diagnostics", server=str(exe))
            for value in (str(exe), "pyright-langserver", "/bin/sh"):
                os.environ["CONCH_LSP_PYTHON"] = value
                self.query("diagnostics", error=True)
            launch.assert_not_called()

    def test_structural_matches_never_authorize_writes(self):
        self.query("rename", symbol="greet", new_name="hello", apply=True, error=True)
        self.assertIn("def greet", self.lib.read_text())
        self.assertIn("greet(", self.app.read_text())

    def test_rejects_unsafe_workspace_edits(self):
        start, end = {"line": 0, "character": 4}, {"line": 0, "character": 9}
        edit = {"range": {"start": start, "end": end}, "newText": "hello"}
        uri = self.lib.as_uri()
        for result in (
            {"changes": {uri: [edit], Path(__file__).as_uri(): [edit]}},
            {"changes": {uri: [edit], self.put(".env.py", self.lib.read_text()).as_uri(): [edit]}},
            {"changes": {uri: [edit, edit]}},
            {"changes": {uri: [{**edit, "newText": "hello(); run_command()"}]}},
            {"documentChanges": [{"kind": "delete", "uri": uri}]},
        ):
            with self.assertRaises(_Refused):
                _changes(self.root, result, "greet", "hello", self.lib, start)

    def test_rejects_commands_stale_versions_and_nonlocal_code_actions(self):
        start = {"line": 0, "character": 0}
        edit = {"range": {"start": start, "end": start}, "newText": "import os\n"}
        uri = self.lib.as_uri()
        changes = {"changes": {uri: [edit]}}
        action = {"title": "Add import", "kind": "quickfix", "edit": changes}
        server = type("Server", (), {"caps": {}})
        choices = _actions(server, [action, {**action, "command": {"command": "run"}},
                                    {**action, "disabled": {"reason": "not available"}}], False)
        self.assertEqual(choices, [action])
        for result in ({"documentChanges": [{"textDocument": {"uri": uri, "version": 9}, "edits": [edit]}]},
                       {"changes": {uri: [edit, edit]}},
                       {"changes": {self.put("cross.ts", "").as_uri(): [edit]}},
                       {"changes": {Path(__file__).as_uri(): [edit]}},
                       {"changes": {uri: [{**edit, "newText": "def wrong(:"}]}},
                       {**changes, "command": "execute"}):
            with self.assertRaises(_Refused):
                _changes(self.root, result, None, None, self.lib, None)

    def test_required_policy_and_atomic_approval(self):
        def document(path, positions):
            return {"textDocument": {"uri": path.as_uri()}, "edits": [
                {"newText": "hello", "range": {
                    "start": {"line": row, "character": col},
                    "end": {"line": row, "character": col + 5},
                }} for row, col in positions
            ]}

        plan = _changes(self.root, {"documentChanges": [
            document(self.lib, [(0, 4)]), document(self.app, [(0, 16), (3, 18)]),
        ]}, "greet", "hello", self.lib, {"line": 0, "character": 4})
        for file in (self.lib, self.app):
            self.files.call_tool("read_file", {"path": str(file)})
        registry = PolicyRegistry()
        registry.register("no app writes", lambda _, p: (
            p["tool"] != "edit_file" or p["arguments"]["path"] != str(self.app)
        ))
        with patch("conch.policy.REQUIRED_POLICY", registry):
            result = self.client._apply(self.root, plan)
            self.assertTrue(result["isError"])
            self.assertIn("policy", result["content"][0]["text"])
        self.assertIn("def greet", self.lib.read_text())
        answers = iter(["y", "n", ""])
        self.files.bind_permissions(PermissionState())
        self.files.set_policy(LocalShellPolicy(interactive=True, input_fn=lambda _: next(answers)))
        with contextlib.redirect_stdout(io.StringIO()):
            result = self.client._apply(self.root, plan)
        self.assertTrue(result["isError"])
        self.assertNotIn("changed_paths", result)
        self.assertIn("def greet", self.lib.read_text())
        self.assertIn("from lib import greet", self.app.read_text())

    def test_typescript_index(self):
        if syntax_tree(".ts", b"") is None:
            self.skipTest("optional Tree-sitter extra not installed")
        self.put("format.ts", "export function format() {}\n")
        self.put("label.ts", "import {format} from './format';\nexport const label = () => format();\n")
        self.put("label.spec.ts", "import {label} from './label';\n")
        self.assertIn("format.ts:1:17", self.query("definition", "label.ts", symbol="format"))
        self.assertIn("label -> format", self.query("callers", "format.ts", symbol="format"))
        self.assertIn("label.spec.ts", self.query("affected_tests", "format.ts"))
        self.put("label.ts", "export function label( {")
        self.assertIn("syntax error", self.query("diagnostics", "label.ts"))

    @unittest.skipUnless(shutil.which("ruff"), "Ruff not installed")
    def test_ruff_pull_diagnostics(self):
        os.environ["CONCH_LSP_PYTHON"] = shutil.which("ruff")
        self.lib.write_text("import os\n")
        self.assertIn("unused", self.query("diagnostics").lower())
        process = self.client._servers["PYTHON"].proc
        self.lib.write_text('import os\nprint(os.name)\n')
        self.assertEqual(self.client.after_edit(self.lib), "")
        self.lib.write_text("import sys\n")
        self.assertIn("unused", self.client.after_edit(self.lib).lower())
        self.assertIs(self.client._servers["PYTHON"].proc, process)
        self.files.set_cwd(self.root / "tests")
        self.query("diagnostics", "test_other.py")
        self.assertIsNotNone(process.poll())
        other = self.client._servers["PYTHON"].proc
        self.client.close()
        self.assertIsNotNone(other.poll())

    @unittest.skipUnless(shutil.which("ruff"), "Ruff not installed")
    def test_idle_server_reaps_and_restarts(self):
        os.environ["CONCH_LSP_PYTHON"] = shutil.which("ruff")
        with patch("conch.lsp._IDLE", 0.05):
            self.query("diagnostics")
        process = self.client._servers["PYTHON"].proc
        process.wait(timeout=2)
        self.lib.write_text("import os\n")
        self.assertIn("unused", self.query("diagnostics").lower())
        self.assertIsNot(process, self.client._servers["PYTHON"].proc)

    @unittest.skipUnless(shutil.which("ruff"), "Ruff not installed")
    def test_ruff_import_actions_are_previewed_and_guarded(self):
        os.environ["CONCH_LSP_PYTHON"] = shutil.which("ruff")
        self.lib.write_text("import sys\nimport os\n")
        self.assertIn("import", self.query("code_actions", line=1).lower())
        self.assertIn("import", self.query("organize_imports").lower())
        self.assertIn("lib.py", self.query("organize_imports", query="1"))
        self.assertEqual(self.lib.read_text(), "import sys\nimport os\n")
        self.assertIn("read_file", self.query("organize_imports", query="1", apply=True, error=True))
        self.files.call_tool("read_file", {"path": "lib.py"})
        self.query("code_actions", query="1", apply=True, error=True)
        self.lib.write_text("import sys\nimport os\nprint(sys.version)\n")
        self.assertIn("changed", self.query("organize_imports", query="1", apply=True, error=True))
        self.files.call_tool("read_file", {"path": "lib.py"})
        self.query("organize_imports", query="1")
        with contextlib.redirect_stdout(io.StringIO()):
            self.query("organize_imports", apply=True, query="1")
        self.assertEqual(self.lib.read_text(), "import os\nimport sys\n\nprint(sys.version)\n")
        self.query("organize_imports", apply=True, query="1", error=True)
        self.assertIn("import os", self.query("code_actions", line=1, query="1"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.query("code_actions", line=1, query="1", apply=True)
        self.assertEqual(self.lib.read_text(), "import sys\n\nprint(sys.version)\n")

    @unittest.skipUnless(shutil.which("typescript-language-server"), "TypeScript LSP not installed")
    def test_typescript_lsp(self):
        os.environ["CONCH_LSP_TYPESCRIPT"] = shutil.which("typescript-language-server")
        self.put("tsconfig.json", '{"include":["*.ts"]}')
        self.put("format.ts", "export function format() {}\n")
        self.put("label.ts", "import {format} from './format';\nexport const label = () => format();\n")
        self.assertIn("format.ts:1:17", self.query("definition", "label.ts", line=2, symbol="format"))
        self.assertIn("label.ts", self.query("rename", "format.ts", symbol="format", new_name="formatLabel"))
        self.put("bad.ts", 'const n: number = "wrong";\n')
        self.assertIn("bad.ts:1:7", self.query("diagnostics", "bad.ts"))
        self.put("bad.ts", "const n: number = 1;\n")
        self.assertIn("No diagnostics.", self.query("diagnostics", "bad.ts"))
        self.put("type.ts", "interface Face { show(): void }\nclass View implements Face { show() {} }\nconst ui = new View();\n")
        self.assertIn("type.ts:2:7", self.query("type_definition", "type.ts", symbol="ui"))
        self.assertIn("type.ts:2:7", self.query("implementation", "type.ts", symbol="Face", line=1))
        self.assertIn("View", self.query("hover", "type.ts", symbol="ui"))
        missing = self.put("missing.ts", "format();\n")
        self.assertIn("import", self.query("code_actions", "missing.ts", symbol="format").lower())
        self.assertIn("format", self.query("code_actions", "missing.ts", symbol="format", query="1"))
        self.files.call_tool("read_file", {"path": "missing.ts"})
        with contextlib.redirect_stdout(io.StringIO()):
            self.query("code_actions", "missing.ts", symbol="format", query="1", apply=True)
        self.assertIn("import", missing.read_text())
        self.assertIn("No diagnostics.", self.query("diagnostics", "missing.ts"))

    @unittest.skipUnless(shutil.which("pyright-langserver"), "Pyright not installed")
    def test_pyright_push_diagnostics_refresh_when_an_open_dependency_changes(self):
        os.environ["CONCH_LSP_PYTHON"] = shutil.which("pyright-langserver")
        self.query("diagnostics", "lib.py")
        self.assertIn("No diagnostics.", self.query("diagnostics", "app.py"))
        self.lib.write_text("def other(): pass\n")
        self.assertIn("greet", self.query("diagnostics", "app.py"))
        self.lib.write_text("def greet(value: str): return value\n")
        self.assertIn("No diagnostics.", self.query("diagnostics", "app.py"))

    @unittest.skipUnless(shutil.which("pyright-langserver"), "Pyright not installed")
    def test_pyright_cross_file_rename_and_guards(self):
        os.environ["CONCH_LSP_PYTHON"] = shutil.which("pyright-langserver")
        self.lib.write_bytes(self.lib.read_bytes().replace(b"\n", b"\r\n"))
        args = {"symbol": "greet", "new_name": "welcome"}
        self.assertIn("lib.py:1:5", self.query("definition", "app.py", symbol="greet", line=4))
        self.assertIn("app.py:4:18", self.query("references", symbol="greet"))
        self.assertIn("app.py:3:5 show", self.query("callers", symbol="greet"))
        self.assertIn("lib.py:1:5 greet", self.query("callees", "app.py", symbol="show"))
        self.assertIn("preview", self.query("rename", error=True, apply=True, **args).lower())
        preview = self.query("rename", **args)
        self.assertIn("app.py", preview)
        self.assertIn("lib.py", preview)
        self.assertIn("def greet", self.lib.read_text())
        self.files.call_tool("read_file", {"path": "lib.py"})
        self.assertIn("read_file", self.query("rename", apply=True, error=True, **args))
        self.assertIn("def greet", self.lib.read_text())
        self.app.write_text(self.app.read_text() + "# changed\n")
        self.files.call_tool("read_file", {"path": "app.py"})
        self.assertIn("changed", self.query("rename", apply=True, error=True, **args))
        self.assertIn("def greet", self.lib.read_text())
        self.query("rename", **args)
        self.files.bind_permissions(PermissionState())
        self.files.set_policy(LocalShellPolicy(interactive=False))
        with contextlib.redirect_stdout(io.StringIO()):
            self.query("rename", apply=True, error=True, **args)
        self.assertIn("def greet", self.lib.read_text())
        self.assertIn("from lib import greet", self.app.read_text())
        self.files.bind_permissions(PermissionState(permission_mode="yolo"))
        self.query("rename", **args)
        edits = []
        self.files.set_before_run(edits.append)
        with contextlib.redirect_stdout(io.StringIO()):
            result = self.client.call_tool("code_intel", {"action": "rename", "path": "lib.py", "apply": True, **args})
        self.assertEqual(set(result["changed_paths"]), {str(self.app), str(self.lib)})
        self.assertEqual(len(edits), 1)
        self.assertIn(b"def welcome(value: str):\r\n", self.lib.read_bytes())
        self.assertIn('"𝄞" + welcome("world")', self.app.read_text())
        self.assertIn("from lib import welcome", self.app.read_text())
        self.assertNotIn("welcome", (self.root / "tests/test_other.py").read_text())
