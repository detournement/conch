# Developing Conch

[Conch](../README.md) · [All guides](../README.md#guides)

Start with a [source checkout](INSTALL.md#from-source).

```bash
.venv/bin/python -m unittest discover -s tests -t .
uvx ruff@0.15.12 check conch tests   # the version CI pins
docker compose config --quiet
docker compose build conch
```

Useful focused checks:

```bash
.venv/bin/python -m unittest tests.test_introspect tests.test_repomap
.venv/bin/python -m unittest tests.test_install_command tests.test_compile_capture
.venv/bin/python -m unittest tests.test_compile_browser tests.test_browser_packaging
.venv/bin/python -m unittest tests.test_connectivity tests.test_mission_autonomy
.venv/bin/python -m unittest tests.test_mission_workspace tests.test_fleet_mission tests.test_daemon_intake
```

Check for upstream IDs before releases. `--discover` only lists candidates;
it does not verify tools. Other modes send billable tool probes, one per
model plus a possible retry. Use `--model` to limit the scope.

```bash
.venv/bin/python tools/audit_models.py --discover
.venv/bin/python tools/audit_models.py --provider openrouter --model openai/gpt-6.3-astra
.venv/bin/python tools/audit_models.py
.venv/bin/python tools/audit_models.py --provider openai
.venv/bin/python tools/audit_models.py --prune-suggestions
```

Providers without an API key are reported as unverifiable rather than silently
accepted.

## Source layout

```text
conch/
├── app.py, commands.py, runtime.py   interactive shell and agent loop
├── terminal_ui.py, render.py         live composer, pickers, and scrollback rendering
├── config.py, settings_registry.py   config loading and validated live settings
├── model_catalog.py, model_picker.py model discovery, additions, and the picker
├── model_tuning.py                   per-model reasoning effort and context window
├── evals/, eval_policy.py            isolated model evaluations and opt-in public results
├── convo_browser.py, agents_panel.py conversations page and subagent panel
├── fanout.py, subagent_activity.py   parallel workers and their live activity
├── filetools.py, webfetch.py         approved file edits and page fetching
├── images.py, notify.py              image attachments and desktop notifications
├── github_context.py, repomap.py     repository awareness and the repo map
├── plugin_store.py, plugin_api.py    trusted snapshots and plugin API v1
├── editor.py, editor_workspace.py    ACP v1 over JSON-RPC on stdio
├── tooling.py, mcp.py, skills.py     tools, MCP, profiles, and skills
├── providers.py, llm.py              provider adapters and ask mode
├── connectivity.py                   transport failure classification
├── kernel/                           mission recovery, approval, workspace checks, capture
├── fleet/                            controller, workers, durable dispatch and isolated checks
├── capitol/, ebay/                   optional plugin sources, excluded from distributions
├── satellites/browser_capture/       Chrome extension package data
├── channels.py, remote.py            channels, allowlists, remote loop
└── conversations.py, memory.py       durable local context
```

Edge, Fleet and Capture are optional components of the distribution. Works
and eBay run only after explicit plugin activation. CI covers Python 3.9, 3.11, and 3.13,
wheel entry points, container builds, non-root execution, and the complete
unit/integration-fake suite.
