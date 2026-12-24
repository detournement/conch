"""Inspect Claude Code components as data. Only the prompt subset can run.

Both inspection and activation build the same catalog. No hook, server,
shell expansion, model switch or tool pre-approval is emulated by a prompt.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import plugins


_METADATA = {
    "$schema", "name", "displayName", "version", "description", "author", "homepage",
    "repository", "license", "keywords", "metadata", "icon", "documentationUrl",
    "supportUrl", "privacyPolicyUrl", "termsOfServiceUrl", "defaultEnabled",
    "dependencies",  # resolved by plugin_store
}
_COMPONENTS = {"skills", "commands", "agents", "hooks", "mcpServers"}
_UNSUPPORTED_DEFAULTS = (
    ".lsp.json", "settings.json", "output-styles", "workflows", "themes",
    "monitors/monitors.json", "bin",
)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_ROOT = "${CLAUDE_PLUGIN_ROOT}"
_SKILL_DIR = "${CLAUDE_SKILL_DIR}"
_ARGUMENT = re.compile(r"(?P<escape>(?<!\\)\\)?\$(?:ARGUMENTS\[(\d+)\]|(\d+)|ARGUMENTS\b)")
_MAX_PROMPT = 65536


def _json(path: Path) -> dict:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _inside(root: Path, value: str) -> Path:
    from .plugin_store import _inside as _plugin_path

    if not isinstance(value, str) or not value.isprintable() or re.match(r"^[A-Za-z]:", value):
        raise ValueError("invalid plugin component path")
    if value == _ROOT or value.startswith(_ROOT + "/"):
        value = "." + value[len(_ROOT):]
    return _plugin_path(root, value)


def _frontmatter(text: str) -> tuple[dict, str]:
    """A strict subset, not a permissive YAML parser that can lose restrictions."""
    if not isinstance(text, str) or len(text) > _MAX_PROMPT:
        raise ValueError(f"expected Markdown of at most {_MAX_PROMPT} characters")
    text = text.strip()
    if re.search(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f-\x9f]", text):
        raise ValueError("control character in Markdown")
    meta = {}
    if re.match(r"^---[ \t]*(?:\r?\n|$)", text):
        lines = text.splitlines()
        key = None
        for index, line in enumerate(lines[1:], 1):
            if line.rstrip() == "---":
                text = "\n".join(lines[index + 1:]).strip()
                break
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if line[0].isspace():
                if key in ("description", "when_to_use", "metadata", "tools", "allowed-tools", "hooks"):
                    meta[key] += " " + line.strip()
                    continue
                raise ValueError(f"unsupported indentation in frontmatter after {key!r}")
            key, sep, value = line.partition(":")
            if not sep or not re.fullmatch(r"[\w-]+", key) or key in meta:
                raise ValueError(f"invalid or duplicate frontmatter key {key!r}")
            value = value.strip()
            if value and value[0] in "\"'" and value[-1] == value[0]:
                value = value[1:-1]
            if key in ("description", "when_to_use") and value in ("|", "|-", "|+", ">", ">-", ">+"):
                value = ""
            meta[key] = value
        else:
            raise ValueError("unterminated frontmatter")
    if not text:
        raise ValueError("empty prompt")
    return meta, text


def _expand_paths(body: str, root: Path, directory: Path) -> str:
    def expand(match):
        token, suffix = match.groups()
        if token not in (_ROOT, _SKILL_DIR):
            raise ValueError(f"unsupported substitution {token}")
        if "\\" in suffix or ".." in suffix.split("/") or suffix.startswith(".."):
            raise ValueError("prompt path escapes plugin root")
        return str(root if token == _ROOT else directory)

    expanded = re.sub(r"(\$\{(?:CLAUDE_[^}]+|user_config\.[^}]+)\})(?=([^\s`'\"<>$]*))",
                      expand, body)
    if len(expanded) > _MAX_PROMPT:
        raise ValueError("expanded prompt exceeds size limit")
    return expanded


def _arguments(body: str, args: str) -> str:
    """Substitute once: an argument is data, never a new template."""
    used = False
    words = None
    size = len(body)

    def replace(match):
        nonlocal used, words, size
        if match["escape"]:
            return match[0][1:]
        index = match[2] or match[3]
        value = args
        if index is not None:
            if words is None:
                words = shlex.split(args)
            if len(index) > 9 or int(index) >= len(words):
                return match[0]
            value = words[int(index)]
        used = True
        size += len(value) - len(match[0])
        if size > _MAX_PROMPT + len(args):
            raise ValueError("expanded arguments exceed size limit")
        return value

    prompt = _ARGUMENT.sub(replace, body)
    return prompt if used or not args else f"{prompt}\n\nARGUMENTS: {args}"


@dataclass
class _Prompt:
    kind: str
    name: str
    body: str
    description: str
    hint: str
    path: Optional[Path]
    manual: bool

    def run(self, arg, config):
        try:
            return "user_prompt", _arguments(self.body, arg)
        except ValueError as exc:
            print(f"/{self.name}: invalid arguments: {exc}")
            return None

    def register(self, plugin: str) -> None:
        if self.kind != "agent":
            command = "/" + self.name
            plugins.register_slash_command(plugins.SlashCommand(
                command, (command + " " + self.hint).rstrip(), self.description, self.run,
            ))
        if self.kind != "command" and not self.manual:
            skill = {
                "name": self.name, "description": self.description, "body": _arguments(self.body, ""),
                "path": str(self.path), "plugin": plugin, "builtin": True,
                "tools": None, "provider": "", "model": "", "rounds": 0,
            }
            if self.kind == "skill":
                skill["dir"] = str(self.path.parent)
            plugins.register_extension("skill", self.name, skill)


class _Catalog:
    def __init__(self, root: Path, manifest: dict):
        self.root = root.resolve()
        self.namespace = manifest.get("name", root.name)
        self.permissions = set()
        self.unsupported = []
        self.prompts = {}
        for key in sorted(manifest.keys() - _METADATA - _COMPONENTS):
            self.unsupported.append(f"unsupported manifest field {key!r}")
        for path in _UNSUPPORTED_DEFAULTS:
            if (root / path).exists():
                self.unsupported.append(f"unsupported plugin component {path}")
        for kind in ("skills", "commands", "agents", "hooks", "mcpServers"):
            default = {"hooks": "hooks/hooks.json", "mcpServers": ".mcp.json"}.get(kind, kind)
            declared = manifest.get(kind, [])
            entries = list(declared) if isinstance(declared, list) else [declared]
            if kind not in manifest or kind not in ("commands", "agents"):
                if (self.root / default).exists():
                    entries.insert(0, default)
                elif kind == "skills" and kind not in manifest and (root / "SKILL.md").exists():
                    entries.append(".")
            seen = set()
            for entry in entries:
                try:
                    if kind in ("hooks", "mcpServers"):
                        self.external(kind, entry)
                    elif kind == "commands" and isinstance(entry, dict):
                        self.command_map(entry)
                    else:
                        path = _inside(self.root, entry)
                        if path not in seen:
                            seen.add(path)
                            self.markdown(kind, path)
                except (ValueError, OSError, RuntimeError) as exc:
                    self.unsupported.append(f"{kind}: {exc}")

    def external(self, kind: str, entry) -> None:
        hook = kind == "hooks"
        label = "hook" if hook else "MCP server"
        if not isinstance(entry, dict):
            path = _inside(self.root, entry)
            if path.suffix != ".json" or not path.is_file():
                raise ValueError(f"unsupported or missing {label} file {entry!r}")
            entry = _json(path)
            if hook and "hooks" not in entry:
                raise ValueError("hook file missing hooks object")
        entries = entry.get(kind, entry)
        if not isinstance(entries, dict):
            raise ValueError(f"invalid {label} declarations")
        if kind in entry and entry.keys() - {kind, "description", "$schema"}:
            raise ValueError(f"unexpected fields beside {kind}")
        for name in entries:
            if not name.isprintable():
                raise ValueError(f"invalid {label} name")
            self.permissions.add(("hook:" if hook else "mcp:") + name)
            self.unsupported.append(
                f"{label} {name!r}: execution refused; scoped credentials and "
                "filesystem, network and process limits are unavailable"
            )

    def command_map(self, entries: dict) -> None:
        for name, spec in entries.items():
            if not isinstance(spec, dict) or ("content" in spec) == ("source" in spec):
                raise ValueError(f"command {name!r} needs exactly one of source or content")
            known = {"content", "source", "description", "argumentHint", "model", "allowedTools"}
            unknown = spec.keys() - known
            if unknown:
                raise ValueError(f"command {name!r}: unsupported fields {sorted(unknown)!r}")
            path = _inside(self.root, spec["source"]) if "source" in spec else None
            self.prompt("command", (name,), path, spec)

    def markdown(self, kind: str, path: Path) -> None:
        if kind == "skills" and path.is_dir():
            direct = path / "SKILL.md"
            files = [direct] if direct.is_file() else sorted(path.glob("*/SKILL.md"))
            for file in files:
                name = self.namespace if file.parent == self.root else file.parent.name
                self.prompt("skill", (name,), file)
        elif kind in ("commands", "agents"):
            directory = path if path.is_dir() else path.parent
            files = sorted(path.rglob("*.md")) if path.is_dir() else [path]
            for file in files:
                self.prompt(kind[:-1], file.relative_to(directory).with_suffix("").parts, file)
        else:
            raise ValueError(f"missing or invalid directory {str(path.relative_to(self.root))!r}")

    def prompt(self, kind: str, parts: tuple, path: Optional[Path], spec=None) -> None:
        source = str(path.relative_to(self.root)) if path else parts[-1]
        try:
            if path:
                path = _inside(self.root, source)
                if path.suffix != ".md" or not path.is_file():
                    raise ValueError("missing or invalid Markdown file")
                content = path.read_text(encoding="utf-8-sig")
            else:
                content = spec["content"]
            meta, body = _frontmatter(content)
            if spec:
                if "allowedTools" in spec:
                    self.permissions.add("tool pre-approval")
                    raise ValueError("unsupported allowedTools: cannot pre-approve session tools")
                for key, field in (("description", "description"), ("argumentHint", "argument-hint"),
                                   ("model", "model")):
                    if key in spec:
                        if field in meta or not isinstance(spec[key], str):
                            raise ValueError(f"unsupported or duplicate {key}")
                        meta[field] = spec[key]
            permitted = {"name", "description", "license", "metadata", "compatibility", "model"}
            if kind == "agent":
                permitted.add("color")
            else:
                permitted.update(("argument-hint", "when_to_use", "disable-model-invocation", "user-invocable"))
            unsupported = meta.keys() - permitted
            if unsupported:
                if "hooks" in unsupported:
                    self.permissions.add("prompt hooks")
                for key in unsupported & {"tools", "allowed-tools"}:
                    # Never copy an embedded command or credential into a report.
                    self.permissions.add("tool pre-approval" if key == "allowed-tools" else "agent tools")
                    for tool in re.findall(r"(?:^|[,\[\s])([A-Za-z][\w-]*)", meta[key].split("(", 1)[0]):
                        self.permissions.add("tool:" + tool)
                raise ValueError(f"unsupported frontmatter: {', '.join(sorted(unsupported))}")
            if meta.get("model", "inherit") != "inherit":
                raise ValueError(f"unsupported model {meta['model']!r}; only inherit is supported")
            if meta.get("user-invocable", "true") != "true":
                raise ValueError("cannot enforce user-invocable restriction")
            manual = meta.get("disable-model-invocation", "false")
            if manual not in ("true", "false"):
                raise ValueError("invalid disable-model-invocation")
            if "!`" in body or "```!" in body:
                self.permissions.add("shell")
                raise ValueError("shell expansion refused; no sandbox available")
            if kind != "command" and "name" in meta:
                leaf = meta["name"].removeprefix(self.namespace + ":")
                parts = (*parts[:-1], leaf)
            if not all(_NAME.fullmatch(part) for part in parts):
                raise ValueError("invalid component name")
            name = ":".join((self.namespace, *parts)).lower()
            prior = self.prompts.get(name)
            if prior:
                # A manifest may explicitly include a skill already found by
                # the mandatory skills/ scan. This isn't a second definition.
                if kind == prior.kind == "skill" and path == prior.path:
                    return
                raise ValueError(f"duplicate component {name!r}")
            body = _expand_paths(body, self.root, path.parent if path else self.root)
            description = meta.get("description") or body.split("\n", 1)[0]
            description = (description.strip() + " " + meta.get("when_to_use", "").strip()).strip()
            hint = meta.get("argument-hint", "")
            if any(not char.isprintable() for char in description + hint):
                raise ValueError("invalid description or argument hint")
            self.permissions.add("prompt:command" if manual == "true" else f"prompt:{kind}")
            self.prompts[name] = _Prompt(kind, name, body, description[:1536], hint, path, manual == "true")
        except (ValueError, OSError, RuntimeError) as exc:
            self.unsupported.append(f"{source!r}: {exc}")


def inspect_components(root: Path, manifest: dict) -> dict:
    """Report access and compatibility without executing or registering anything."""
    catalog = _Catalog(root, manifest)
    return {
        "permissions": sorted(catalog.permissions),
        "unsupported": catalog.unsupported,
        **{kind + "s": [p.name for p in catalog.prompts.values() if p.kind == kind]
           for kind in ("command", "skill", "agent")},
    }


def activate(record: dict) -> None:
    """Register a verified, enabled record only after checking every component."""
    if not record.get("enabled", True):
        raise ValueError("cannot activate a disabled plugin")
    root = Path(record["root"]).resolve()
    manifest = record.get("manifest")
    if manifest is None:
        path = _inside(root, ".claude-plugin/plugin.json")
        manifest = _json(path) if path.exists() else {}
    catalog = _Catalog(root, {**manifest, "name": record["name"]})
    if catalog.unsupported:
        raise ValueError("; ".join(catalog.unsupported))
    for prompt in catalog.prompts.values():
        prompt.register(record["name"])
