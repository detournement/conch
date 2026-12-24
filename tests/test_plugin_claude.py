"""Behavior and trust boundaries of the Claude Code prompt adapter."""

import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from conch import plugins, skills
from conch.plugin_claude import activate, inspect_components
from tests.plugin_support import enabled


class TestClaudeComponents(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(patch.dict(os.environ, {
            "XDG_CONFIG_HOME": str(directory / "config"),
            "XDG_DATA_HOME": str(directory / "data"),
            "XDG_STATE_HOME": str(directory / "state"),
        }))
        stack.enter_context(enabled())
        self.root = directory / "sample"
        self.root.mkdir()

    def put(self, filename, content):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def load(self, name="sample", **extra):
        plugins._activate(dict(name=name, root=str(self.root), enabled=True, **extra), activate)

    def invoke(self, name, args=""):
        return plugins.slash_handler("/" + name)(args, {})

    def test_manifestless_namespaces_and_literal_arguments(self):
        skills.save_skill("hello", "Personal", "My instructions")
        self.put("commands/hello.md", "Hello $ARGUMENTS! ${CLAUDE_PLUGIN_ROOT}/notes.md")
        self.put("commands/run/test.md", "Test $0, $ARGUMENTS[1] and $ARGUMENTS")
        self.put("skills/hello/SKILL.md", """---
name: welcome
description: >-
  Welcome a visitor.
  Use when someone arrives.
license: MIT
metadata:
  author: example
model: inherit
---
Read ${CLAUDE_SKILL_DIR}/guide.md with $ARGUMENTS""")
        self.put("skills/hello/guide.md", "A companion")
        self.put("agents/team/helper.md", "---\nname: reviewer\ncolor: blue\n---\nReview carefully")
        report = inspect_components(self.root, {})
        self.assertEqual(report["unsupported"], [])
        self.assertIn("prompt:agent", report["permissions"])
        self.assertIsNone(plugins.slash_handler("/sample:hello"))
        self.load()
        self.load("other")
        for name in ("sample", "other"):
            self.assertEqual(self.invoke(name + ":hello", "${HOME} $1 $ARGUMENTS"), (
                "user_prompt", f"Hello ${{HOME}} $1 $ARGUMENTS! {self.root}/notes.md"))
        self.assertEqual(self.invoke("sample:run:test", '"two words" ok'), (
            "user_prompt", 'Test two words, ok and "two words" ok'))
        self.assertEqual(self.invoke("sample:welcome", "Kim"), (
            "user_prompt", f"Read {self.root}/skills/hello/guide.md with Kim"))
        self.assertEqual(skills.get_skill("hello")["body"], "My instructions")
        welcome = skills.get_skill("sample:welcome")
        self.assertIn("Use when someone arrives.", welcome["description"])
        self.assertIn("guide.md", skills.render_skill(welcome))
        agent = skills.get_skill("sample:team:reviewer")
        self.assertIn("Review carefully", skills.render_skill(agent))
        self.assertFalse(agent["model"] or agent["provider"])
        self.assertIsNone(plugins.slash_handler("/sample:team:reviewer"))
        del plugins._active["sample"]
        self.assertIsNone(plugins.slash_handler("/sample:hello"))
        self.assertIsNone(skills.get_skill("sample:welcome"))
        self.assertIsNotNone(skills.get_skill("other:welcome"))

    def test_manifest_replaces_commands_and_agents_but_adds_skills(self):
        manifest = {
            "name": "sample", "version": "1.0",
            "commands": {
                "status": {"source": "${CLAUDE_PLUGIN_ROOT}/custom/report.md", "argumentHint": "[id]"},
                "about": {"content": "Explain this project"},
            },
            "skills": ["./extra", "./single", "./skills/base"], "agents": "./custom/deep/author.md",
        }
        self.put(".claude-plugin/plugin.json", manifest)
        self.put("commands/ignored.md", "Ignored")
        self.put("agents/ignored.md", "Ignored")
        self.put("custom/report.md", "Status: $ARGUMENTS")
        self.put("custom/deep/author.md", "Write a paragraph.")
        self.put("skills/base/SKILL.md", "Base")
        self.put("extra/added/SKILL.md", "Added")
        self.put("single/SKILL.md", "---\ndisable-model-invocation: true\n---\nManual")
        self.assertEqual(inspect_components(self.root, manifest)["unsupported"], [])
        self.load()
        self.assertEqual(self.invoke("sample:about", "please"),
                         ("user_prompt", "Explain this project\n\nARGUMENTS: please"))
        self.assertEqual(self.invoke("sample:status", "#123"), ("user_prompt", "Status: #123"))
        self.assertIsNone(plugins.slash_handler("/sample:ignored"))
        self.assertIsNone(skills.get_skill("sample:ignored"))
        self.assertEqual(skills.get_skill("sample:author")["body"], "Write a paragraph.")
        self.assertEqual(self.invoke("sample:base")[1], "Base")
        self.assertEqual(self.invoke("sample:added")[1], "Added")
        self.assertEqual(self.invoke("sample:single")[1], "Manual")
        self.assertIsNone(skills.get_skill("sample:single"))

    def test_marketplace_manifest_and_root_skill_keep_complete_instructions(self):
        body = "Guidance. " * 900 + "Never publish."
        self.put("SKILL.md", body)
        self.load(manifest={"commands": {"demo": {"content": "Demo"}}})
        self.assertEqual(self.invoke("sample:demo")[1], "Demo")
        self.assertIn("Never publish.", skills.render_skill(skills.get_skill("sample:sample")))

    def test_restricted_or_unrecognized_prompt_fails_closed(self):
        self.put("commands/first.md", "Valid")
        for field in ("model: sonnet", "provider: openai", "allowed-tools: Bash(*)", "tools: Read",
                      "disallowed-tools: Write", "context: fork", "user-invocable: false",
                      "disable-model-invocation: maybe", "hooks:\n  PreToolUse: []",
                      "model: sonnet\nmodel: inherit", "unknown: true"):
            with self.subTest(field=field):
                self.put("skills/guard/SKILL.md", f"---\n{field}\n---\nReview")
                report = inspect_components(self.root, {})
                self.assertIn(field.partition(":")[0], " ".join(report["unsupported"]))
                with self.assertRaises(ValueError):
                    self.load()
                self.assertIsNone(plugins.slash_handler("/sample:first"))

    def test_execution_is_inspected_but_never_started(self):
        marker = self.root / "ran"
        action = {"type": "command", "command": f"touch {marker}"}
        self.put("commands/shell.md", f"Summarize !`touch {marker}`")
        self.put("hooks/hooks.json", {"hooks": {"PreToolUse": [{"hooks": [action]}]}})
        self.put(".mcp.json", {"mcpServers": {"local": action}})
        self.put("more.json", {"hooks": {"Stop": [{"hooks": [action]}]}})
        manifest = {
            "hooks": ["./more.json", {"PostToolUse": [{"hooks": [action]}]}],
            "mcpServers": {"remote": {"url": "https://example.invalid", "headers": {"Key": "private"}}},
        }
        report = inspect_components(self.root, manifest)
        errors = " ".join(report["unsupported"])
        for reason in ("shell", "PreToolUse", "PostToolUse", "Stop", "local", "remote"):
            self.assertIn(reason, errors)
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn(str(self.root), json.dumps(report))
        with self.assertRaisesRegex(ValueError, "PreToolUse"):
            self.load(manifest=manifest)
        self.assertFalse(marker.exists())

    def test_empty_integrations_are_inert_but_duplicates_cannot_hide_hooks(self):
        self.put(".mcp.json", {"mcpServers": {}})
        self.put("hooks/hooks.json", {"hooks": {}})
        self.assertEqual(inspect_components(self.root, {})["unsupported"], [])
        self.put("hooks/hooks.json", '{"hooks":{"PreToolUse":[{}]},"hooks":{}}')
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            self.load()

    def test_path_escapes_and_symlinks_are_rejected(self):
        private = self.root.parent / "outside.md"
        private.write_text("Secret")
        (self.root / "link.md").symlink_to(private)
        for path in ("./../outside.md", "${CLAUDE_PLUGIN_ROOT}/../outside.md", "./link.md", str(private)):
            with self.subTest(path=path):
                report = inspect_components(self.root, {"commands": path})
                self.assertTrue(report["unsupported"])
                self.assertNotIn("Secret", json.dumps(report))
        self.put("skills/demo/SKILL.md", "Read ${CLAUDE_PLUGIN_ROOT}/files/../../outside.md")
        with self.assertRaisesRegex(ValueError, "escapes plugin root"):
            self.load()

    def test_duplicate_name_and_unsupported_defaults_block_activation(self):
        self.put("commands/test.md", "First")
        self.put("skills/test/SKILL.md", "Second")
        self.put(".lsp.json", {})
        report = inspect_components(self.root, {})
        self.assertIn(".lsp.json", " ".join(report["unsupported"]))
        with self.assertRaisesRegex(ValueError, "duplicate component"):
            self.load()
        self.assertIsNone(plugins.slash_handler("/sample:test"))
