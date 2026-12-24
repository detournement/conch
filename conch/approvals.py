"""Local approval display and eligibility. No grants are loaded from disk."""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from typing import Optional


def preview(text: str) -> str:
    """Single-line, unambiguous terminal text, except for marked credentials."""
    from .secretguard import redact_credentials

    text, _ = redact_credentials(text, "[credential redacted]")
    if text.isprintable() and "\\" not in text:
        return text
    return "".join(
        ch if ch.isprintable() and ch != "\\" else ch.encode("unicode_escape").decode("ascii")
        for ch in text
    )


def sensitive_operand(command: str, cwd: str) -> Optional[str]:
    """Catch explicit credential paths in automatically executed local shell
    requests. This is not a shell parser or a basis for granting permission."""
    from .filetools import _sensitive_context, sensitive_path_reason

    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    context = None
    try:
        for word in lexer:
            if not word or word[0] in ";&|<>()":
                continue
            if "=" in word:
                word = word.split("=", 1)[1]
            if not word or word.startswith("-") or ("/" not in word and "." not in word
                                                    and not os.path.lexists(os.path.join(cwd, word))):
                continue
            path = os.path.join(cwd, os.path.expanduser(word))
            if context is None:
                context = _sensitive_context()
            reason = sensitive_path_reason(path, context)
            if reason:
                return reason
    except ValueError:
        return "malformed shell syntax"
    return None


def in_scope(path: str, cwd: str, root: str) -> bool:
    """Match an ordinary path, not an alias, a private tree or a nested repo.

    Resolve the work directory itself first (e.g. macOS /var -> /private/var)
    without silently resolving symlinks inside a directory grant.
    """
    relative = os.path.relpath(path, cwd)
    literal = os.path.normpath(os.path.join(os.path.realpath(cwd), relative))
    if os.path.realpath(path) != literal or os.path.commonpath((literal, root)) != root:
        return False
    parts = os.path.relpath(literal, root).split(os.sep)
    if any(part.startswith(".") and part != "." for part in parts):
        return False
    parent = literal
    for _ in parts[:-1]:
        parent = os.path.dirname(parent)
        if os.path.lexists(os.path.join(parent, ".git")):
            return False
    try:
        return os.path.isdir(path) or os.stat(path).st_nlink == 1
    except FileNotFoundError:
        return True  # write_file may create this target
    except OSError:
        return False


@dataclass(frozen=True)
class CommandScope:
    root: str
    cwd: str
    family: str  # empty for exact task-only commands


# This is a positive grammar, deliberately smaller than safe_auto. No quoting,
# expansions, command separators, backslashes, pathspec magic or assignments.
_LITERAL = re.compile(r"[a-zA-Z0-9_./+ -]+")
_GIT_FLAGS = {
    "status": {"-s", "-b", "-sb", "-bs", "--short", "--branch", "--porcelain", "--show-stash"},
    "log": {"--oneline", "--graph", "--decorate", "--no-decorate", "--all", "--no-merges"},
    "diff": {"--stat", "--numstat", "--name-only", "--name-status", "--shortstat", "--cached", "--staged"},
}
_FILE_FLAGS = {
    "ls": re.compile(r"-[alhArtSd1]+"),
    "cat": re.compile(r"-[benstuv]+"),
    "head": re.compile(r"-\d+"),
    "tail": re.compile(r"-\d+"),
    "wc": re.compile(r"-[clmw]+"),
}
_TEST_RUNS = (("pytest",), ("python", "-m", "pytest"), ("python3", "-m", "pytest"),
              ("python", "-m", "unittest"), ("python3", "-m", "unittest"),
              ("npm", "test"), ("make", "test"), ("cargo", "test"), ("go", "test"))


def command_scope(command: str, cwd: str) -> Optional[CommandScope]:
    """Re-derive eligibility on every use, including after a symlink change."""
    from .filetools import edit_root, sensitive_path_reason, system_path_reason

    if not _LITERAL.fullmatch(command):
        return None
    tokens = command.split()
    if not tokens:
        return None
    exe, args = tokens[0], tokens[1:]
    family = exe
    paths = []
    if exe == "git" and args and args[0] in _GIT_FLAGS:
        sub, flags = args[0], args[1:]
        if not all(flag in _GIT_FLAGS[sub] or (sub == "log" and re.fullmatch(r"-\d+", flag))
                   for flag in flags):
            return None
        # File content, including a bare git diff, is not a metadata listing.
        if sub == "diff" and not set(flags).difference({"--cached", "--staged"}):
            return None
        family = f"git {sub}"
    elif exe in _FILE_FLAGS:
        for arg in args:
            if not arg.startswith("-"):
                paths.append(arg)
            elif not _FILE_FLAGS[exe].fullmatch(arg):
                return None
    elif exe == "echo" or (not args and exe in ("pwd", "date", "whoami", "uname", "id")):
        pass
    else:
        # Test runners execute project code. Only the exact invocation in
        # this cwd may repeat, never a prefix such as python, npm or make.
        for run in _TEST_RUNS:
            if tuple(tokens[:len(run)]) == run:
                family = ""
                paths = [arg for arg in tokens[len(run):] if arg not in ("-q", "-v", "-x")]
                break
        else:
            return None
    work = os.path.realpath(cwd)
    root = edit_root(work)
    if not in_scope(work, work, root) or sensitive_path_reason(work) or system_path_reason(work):
        return None
    for arg in paths:
        if arg.startswith("-") or os.path.isabs(arg) or ".." in arg.split(os.sep):
            return None
        path = os.path.join(work, arg)
        if not in_scope(path, work, root) or sensitive_path_reason(path) or system_path_reason(path):
            return None
        if family and exe != "ls" and not os.path.isfile(path):
            return None
    return CommandScope(root, work, family)
