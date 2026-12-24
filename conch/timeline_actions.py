"""Inert transcript references and operator-only editor/clipboard actions."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from itertools import islice
from pathlib import Path

from .secretguard import redact_credentials

REDACTED = "[credential redacted]"
OMITTED = "[too large to capture]"
MAX_TEXT = 512 * 1024
# Strip control sequences as units before redaction: e.g. ANSI inside an API key.
_ESCAPE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c|$)"
                     r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff\ufeff]")
# The shared detector deliberately exempts quoted values. Tool output can be
# JSON, shell assignments or headers; withhold those lines in their entirety.
_AUTH = re.compile(
    r'''(?ix)(?:token|pass(?:wd|word|phrase)|api[_ -]?key|secret|credential|authorization|cookie|private[_ -]?key)'''
    r'''[\w-]{0,48}["']?[ \t]*[:=]|\bbearer[ \t]+\S|://[^/\s]*@|(?:^|\s)(?:-u|--user|-p|--password|--token)(?:[ =]|$)''')


def clean(text: str) -> str:
    """Redact before clipping or indexing. Never retain a partial PEM body."""
    if len(text) > MAX_TEXT:
        return OMITTED
    text = _CONTROL.sub("", _ESCAPE.sub("", text.replace("\r\n", "\n")))
    if "PRIVATE KEY-----" in text or "private_key_block" in text:
        return REDACTED
    text, _ = redact_credentials(text, REDACTED)
    if not _AUTH.search(text):
        return text
    lines = text.split("\n")
    for i, line in enumerate(lines):
        match = _AUTH.search(line)
        if match:
            # A value starting on a later line cannot be safely delimited.
            if not line[match.end():].strip() and match.group().endswith((":", "=")):
                return REDACTED
            lines[i] = REDACTED
    return "\n".join(lines)


def clip(text: str, limit: int = 96) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _assistant_text(message):
    """Only visible assistant prose, not thinking, images, user or tool text."""
    if message.get("role") != "assistant":
        return ""
    content = message.get("content")
    if isinstance(content, list):
        content = "\n".join(block["text"] for block in content
                            if isinstance(block, dict) and block.get("type") == "text"
                            and isinstance(block.get("text"), str))
    return content if isinstance(content, str) and len(content) <= MAX_TEXT else ""


def answers(messages):
    for message in reversed(messages):
        text = _assistant_text(message)
        if text:
            yield text


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def code_blocks(text):
    """Complete fences only. A triple backtick can occur inside a longer fence."""
    fence = ""
    body = []
    for line in text.replace("\r\n", "\n").split("\n"):
        match = _FENCE.match(line)
        if not fence:
            if match:
                fence = match[1]
        elif match and match[1].startswith(fence) and not match[2].strip():
            snippet = "\n".join(body)
            if snippet.strip():
                yield snippet
            fence = ""
            body.clear()
        else:
            body.append(line)


def transcript_commands(messages):
    """Recover commands from resumed conversations, for both provider shapes."""
    for message in reversed(messages):
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, str):
            # ! output is arbitrary text, not a source of further commands.
            start = content.find("\n\nShell command: ")
            if content.startswith("Shell command: ") or start >= 0:
                first = 0 if content.startswith("Shell command: ") else start + 2
                end = content.find("\nOutput:\n", first)
                if end >= 0:
                    yield content[first + len("Shell command: "):end]
        if message.get("role") != "assistant":
            continue
        for call in reversed(message.get("tool_calls") or []):
            function = call.get("function") or {}
            if function.get("name") != "local_shell":
                continue
            args = function.get("arguments")
            if isinstance(args, str) and len(args) <= MAX_TEXT:
                try:
                    args = json.loads(args)
                except (ValueError, RecursionError):
                    continue
            if isinstance(args, dict) and "interpreter" not in args and isinstance(args.get("command"), str):
                yield args["command"]
        if isinstance(content, list):
            for block in reversed(content):
                if (isinstance(block, dict) and block.get("type") == "tool_use"
                        and block.get("name") == "local_shell" and isinstance(block.get("input"), dict)
                        and "interpreter" not in block["input"] and isinstance(block["input"].get("command"), str)):
                    yield block["input"]["command"]


# Explicit references only, never a terminal-provided OSC hyperlink or URL.
# The first alternative also handles paths with spaces in Markdown backticks.
_REFERENCE = re.compile(
    r'''`([^`\r\n:]{1,512})(?::|#L)([1-9][0-9]{0,8})(?::[0-9]+)?`'''
    r'''|(?<![\w./:@~+-])([\w./@+-]{1,512})(?::|#L)([1-9][0-9]{0,8})(?!\w)'''
    r'''|\bFile "([^"\r\n]{1,512})", line ([1-9][0-9]{0,8})\b''')
_LOCATION = re.compile(r"([^:\n]+?)(?:(?::|#L)([1-9][0-9]{0,8})(?::[1-9][0-9]{0,8})?)?")


def references(text):
    for match in _REFERENCE.finditer(text):
        path = match[1] or match[3] or match[5]
        if not path.isdigit():
            yield f"{path}:{match[2] or match[4] or match[6]}"


def resolve(cwd: Path, value: str):
    """Resolve both direct input and model-produced references at action time."""
    from .filetools import sensitive_path_reason

    if not value.isprintable() or len(value) > 4096 or clean(value) != value:
        raise ValueError("Unsafe file reference.")
    match = _LOCATION.fullmatch(value)
    if not match:
        raise ValueError("Use /open path[:line] with a positive line number.")
    raw = cwd / match[1]
    try:
        path = raw.resolve(strict=True)
        relative = path.relative_to(cwd)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Choose an existing file inside this workspace.") from None
    if (not path.is_file() or not str(path).isprintable() or ":" in str(relative)
            or clean(str(path)) != str(path) or sensitive_path_reason(str(raw))):
        raise ValueError("Cannot open a sensitive path, directory or special file.")
    return path, match[2]


def valid_links(cwd, candidates, limit=20):
    """Bound filesystem lookups even when tool output contains thousands of hits."""
    found = []
    for value in islice(candidates, 96):
        try:
            path, line = resolve(cwd, value)
        except ValueError:
            continue
        link = str(path.relative_to(cwd)) + (f":{line}" if line else "")
        if link not in found:
            found.append(link)
            if len(found) == limit:
                break
    return found


def open_editor(config, terminal, path, line):
    from .config import resolve_editor

    try:
        argv = shlex.split(resolve_editor(config))
    except ValueError:
        return "Invalid editor setting: check quoting."
    if not argv or not all(arg.isprintable() and clean(arg) == arg for arg in argv):
        return "Invalid editor setting."
    editor = Path(argv[0]).name.lower()
    target = str(path)
    if line:
        if editor in {"code", "code-insiders", "codium", "cursor", "windsurf"}:
            if not any(flag in argv for flag in ("-g", "--goto")):
                argv.append("--goto")
            target += ":" + line
        elif editor in {"subl", "sublime_text", "zed", "hx", "helix"}:
            target += ":" + line
        elif editor in {"idea", "pycharm", "webstorm", "goland", "clion", "rustrover"}:
            argv.extend(["--line", line])
        else:  # vi, vim, nvim, nano, emacs, and compatible editor wrappers
            argv.append("+" + line)
    argv.append(target)  # Absolute operand; no shell, option parsing or interpolation.
    result, _ = terminal.run_argv(argv, description=f"Open with {shlex.join(argv)}?",
                                  timeout=0, noun="Editor")
    if result.error:
        return "Editor failed: " + clip(clean(result.error))
    if not result.approved:
        return "Editor cancelled."
    if result.interrupted or result.timed_out:
        return "Editor interrupted."
    if result.returncode:
        return f"Editor exited with status {result.returncode}."
    return f"Opened {path}" + (f":{line}" if line else "")


def copy_text(text, label):
    """Never copy partial commands, hidden terminal controls or redactions."""
    if (not text.strip() or clean(text) != text or REDACTED in text or OMITTED in text
            or "[redacted]" in text):
        return "Not copied: empty, unsafe, redacted or oversized text."
    if sys.platform == "darwin":
        programs = [["/usr/bin/pbcopy"]]
    elif sys.platform.startswith("linux"):
        programs = []
        if os.environ.get("WAYLAND_DISPLAY"):
            programs.append(["wl-copy"])
        programs.extend([["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]])
        if not os.environ.get("WAYLAND_DISPLAY"):
            programs.append(["wl-copy"])
    else:
        return "No supported system clipboard on this platform."
    for name, *args in programs:
        # Don't run a workspace-local lookalike through an inherited PATH.
        executable = shutil.which(name, path="/usr/local/bin" + os.pathsep + os.defpath)
        if not executable or not os.path.isabs(executable):
            continue
        try:
            subprocess.run([executable, *args], input=text.encode("utf-8"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return f"Could not copy with {name}; check your desktop clipboard."
        return f"Copied {label}."
    return "Clipboard unavailable. Install wl-clipboard (Wayland), xclip or xsel (X11)."
