"""Repo-map-style orientation context (plan 3.2).

When the working directory is inside a git repository, build a compact
structural overview — ranked file list plus top-level symbols — within a
~1k-token budget (the aider repo-map pattern).
Injected into the system prompt at session start.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple


REPO_MAP_BUDGET_CHARS = 4000  # ~1.1k tokens
MAX_SYMBOL_FILES = 40         # only read this many files for symbols
MAX_FILE_BYTES = 200_000      # skip huge files when extracting symbols
# Symbol text per file line: one module with many public names must not
# eat the room every later module needs to be named at all.
MAX_SYMBOL_LINE_CHARS = 100

# Extension weight: how interesting a file is for orientation.
_EXT_WEIGHTS = {
    ".py": 10, ".go": 10, ".rs": 10, ".ts": 9, ".tsx": 9, ".js": 9,
    ".jsx": 9, ".rb": 9, ".java": 8, ".kt": 8, ".c": 8, ".h": 8,
    ".cpp": 8, ".swift": 8, ".sh": 7, ".zsh": 7,
    ".md": 4, ".toml": 3, ".yaml": 3, ".yml": 3, ".json": 2, ".cfg": 2,
    ".ini": 2, ".txt": 1,
}

_SPECIAL_FILES = {
    "Makefile": 8, "Dockerfile": 8, "docker-compose.yml": 6,
    "pyproject.toml": 7, "package.json": 7, "go.mod": 7, "Cargo.toml": 7,
    "README.md": 8, "CONCH.md": 6, "AGENTS.md": 6,
}

_SKIP_NAME_RE = re.compile(
    r"(^\.)|(\.lock$)|(-lock\.(json|yaml)$)|(\.min\.(js|css)$)"
)

# Patterns for languages without an installed grammar.
_SYMBOL_PATTERNS: Dict[str, List[re.Pattern]] = {
    ".go": [re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)", re.MULTILINE),
            re.compile(r"^type\s+([A-Za-z_]\w*)", re.MULTILINE)],
    ".rs": [re.compile(r"^(?:pub\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_]\w*)", re.MULTILINE)],
    ".sh": [re.compile(r"^([A-Za-z_]\w*)\s*\(\)", re.MULTILINE)],
    ".rb": [re.compile(r"^\s*(?:class|module|def)\s+([A-Za-z_][\w.]*)", re.MULTILINE)],
}
_JS_PATTERNS = [
    re.compile(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$]\w*)", re.MULTILINE),
    re.compile(r"^(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$]\w*)", re.MULTILINE),
    re.compile(r"^export\s+const\s+([A-Za-z_$]\w*)", re.MULTILINE),
]
for _ext in (".js", ".jsx", ".ts", ".tsx"):
    _SYMBOL_PATTERNS[_ext] = _JS_PATTERNS


@lru_cache(maxsize=6)
def _grammar(ext: str):
    """Cache immutable languages, not mutable parsers shared between agents."""
    try:
        from tree_sitter import Language

        if ext in (".py", ".pyi"):
            import tree_sitter_python as py
            return Language(py.language())
        if ext in (".js", ".jsx"):
            import tree_sitter_javascript as js
            return Language(js.language())
        if ext in (".ts", ".tsx"):
            import tree_sitter_typescript as ts
            return Language(ts.language_tsx() if ext == ".tsx" else ts.language_typescript())
    except (ImportError, ValueError, TypeError, AttributeError):
        # Missing optional dependencies or incompatible grammar ABI.
        return None


def syntax_tree(ext: str, data: bytes):
    """Parse with a locally installed grammar. Never download grammars."""
    language = _grammar(ext)
    if language is not None:
        from tree_sitter import Parser
        return Parser(language).parse(data).root_node


_DECLARATIONS = frozenset({
    "function_definition", "class_definition", "function_declaration",
    "generator_function_declaration", "class_declaration", "variable_declarator",
    "interface_declaration", "type_alias_declaration", "enum_declaration",
    "abstract_class_declaration", "method_definition",
})


def _top_level(node):
    for child in node.named_children:
        if child.type in _DECLARATIONS:
            name = child.child_by_field_name("name")
            if name and name.type in ("identifier", "type_identifier"):
                yield name.text.decode("utf-8", errors="replace")
        elif child.type in ("export_statement", "decorated_definition",
                            "lexical_declaration", "variable_declaration"):
            yield from _top_level(child)


def _symbol_names(ext: str, data: bytes):
    tree = syntax_tree(ext, data)
    if tree is not None:
        yield from _top_level(tree)
    elif ext in (".py", ".pyi"):
        try:
            module = ast.parse(data.decode("utf-8-sig"))
        except (SyntaxError, ValueError, RecursionError):
            return
        for node in module.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                yield node.name
    else:
        text = data.decode("utf-8", errors="replace")
        for pattern in _SYMBOL_PATTERNS[ext]:
            for match in pattern.finditer(text):
                yield match.group(1)


def find_git_root(start_dir: str = "") -> Optional[Path]:
    current = Path(start_dir or os.getcwd()).resolve()
    while True:
        if (current / ".git").exists():
            return current
        if current.parent == current:
            return None
        current = current.parent


def _list_files(root: Path) -> List[str]:
    """Tracked files via git ls-files, falling back to a filtered walk."""
    try:
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=str(root), capture_output=True, timeout=10,
        )
        if proc.returncode == 0:
            return [
                line for line in proc.stdout.decode("utf-8", errors="replace").splitlines()
                if line.strip()
            ]
    except (OSError, subprocess.TimeoutExpired):
        pass
    skip_dirs = {".git", "node_modules", "venv", ".venv", "__pycache__",
                 "dist", "build", ".tox", ".mypy_cache", "target"}
    files: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
        for filename in filenames:
            rel = os.path.relpath(os.path.join(dirpath, filename), root)
            files.append(rel)
        if len(files) > 5000:
            break
    return files


def _rank(path: str) -> int:
    name = os.path.basename(path)
    if _SKIP_NAME_RE.search(name):
        return -1
    weight = _SPECIAL_FILES.get(name)
    if weight is None:
        weight = _EXT_WEIGHTS.get(os.path.splitext(name)[1].lower(), 0)
    if weight <= 0:
        return -1
    depth = path.count(os.sep)
    return weight * 10 - depth  # shallow files first within a weight class


def _symbols(root: Path, rel_path: str, limit: int = 12) -> List[str]:
    ext = os.path.splitext(rel_path)[1].lower()
    if ext not in (".py", ".pyi") and ext not in _SYMBOL_PATTERNS:
        return []
    from .filetools import sensitive_path_reason

    full = root / rel_path
    try:
        if (not full.is_file() or full.resolve() != root.resolve() / rel_path
                or sensitive_path_reason(str(full)) or full.stat().st_size > MAX_FILE_BYTES):
            return []
        data = full.read_bytes()
    except (OSError, RuntimeError):
        return []
    found: List[str] = []
    for symbol in _symbol_names(ext, data):
        if not symbol.startswith("_") and symbol not in found:
            found.append(symbol)
            if len(found) >= limit:
                break
    return found


def build_repo_map(start_dir: str = "", budget_chars: int = REPO_MAP_BUDGET_CHARS) -> str:
    """Structural overview of the enclosing git repo, or "" when not in one."""
    root = find_git_root(start_dir)
    if root is None:
        return ""
    return build_map_for_root(root, budget_chars)


def build_map_for_root(root: Path, budget_chars: int = REPO_MAP_BUDGET_CHARS) -> str:
    """Ranked file + symbol overview for an explicit *root* directory.

    Works for non-git roots too (installed packages): _list_files falls back
    to a filtered walk when git ls-files isn't available there.
    """
    root = Path(root)
    files = _list_files(root)
    if not files:
        return ""

    ranked: List[Tuple[int, str]] = []
    for path in files:
        score = _rank(path)
        if score >= 0:
            ranked.append((score, path))
    ranked.sort(key=lambda item: (-item[0], item[1]))

    lines = [f"Repository map ({root.name}, {len(files)} tracked files):"]
    used = len(lines[0])
    listed = set()
    for i, (_, path) in enumerate(ranked):
        symbols = _symbols(root, path) if i < MAX_SYMBOL_FILES else []
        shown: List[str] = []
        for name in symbols:
            if len(", ".join(shown + [name])) > MAX_SYMBOL_LINE_CHARS:
                break
            shown.append(name)
        more = f", +{len(symbols) - len(shown)}" if len(shown) < len(symbols) else ""
        line = f"  {path}: {', '.join(shown)}{more}" if shown else f"  {path}"
        if shown and used + len(line) + 1 > budget_chars:
            # Out of room for symbols: keep naming files rather than stop,
            # so a growing early module cannot hide every later one.
            line = f"  {path}"
        if used + len(line) + 1 > budget_chars:
            break
        lines.append(line)
        used += len(line) + 1
        listed.add(path)

    remaining = len([p for _, p in ranked if p not in listed])
    if remaining:
        lines.append(f"  ... and {remaining} more files")
    from .filetools import _redact

    return _redact("\n".join(lines))[0]


# Session cache: the map is built once per (cwd) and reused for prompt
# rebuilds (model switches re-run _build_system_prompt).
_map_cache: Dict[str, str] = {}


def get_repo_map(start_dir: str = "") -> str:
    key = str(Path(start_dir or os.getcwd()).resolve())
    if key not in _map_cache:
        _map_cache[key] = build_repo_map(start_dir)
    return _map_cache[key]
