# Plugins and editor connections

[Conch](../README.md) · [All guides](../README.md#guides)

## Plugins

A checkout and a wheel start with the same shell. `/plan`, tasks, agents,
permissions, approvals and local capture need no plugin. Conch does not
automatically import plugins from the checkout, a marketplace, or installed
Python packages. Works and eBay are separate downloads for wheel users.

Use `conch plugin` before provider setup or `/plugin` in a running shell.
`conch plugin browse` (or `/plugin browse`) contacts the public
[Conch directory](https://github.com/detournement/conch-plugins) only on
request. It resolves `main` once and prints inspection commands pinned to
that commit. Try `conch plugin browse listings` to filter by name, category
or description. Use `--source PATH` for an offline marketplace or `--source`
with a full HTTPS Git pin for a different directory. `list` stays local.
[Submit a plugin by pull request](https://github.com/detournement/conch-plugins/blob/main/CONTRIBUTING.md);
a maintainer must review it before it appears in the default directory.

Inspect and install copy files without executing the plugin. Review the
**installed** digest and permissions before enabling it:

```sh
conch plugin inspect ./examples/word-report
conch plugin install ./examples/word-report
conch plugin inspect word-report
conch plugin enable word-report --trust
conch plugin list
```

Restart the shell and any running daemon to load new code. Try
`/word-report one two ONE`, then `/plugin pending`. Review the text and steps.
`/plugin approve ID` adds them to the current `/plan` and runs the first step.
After a restart, `conch plugin jobs ID` shows the checkpoint and
`conch plugin resume ID` finishes the report. Use `deny ID` to decline or
cancel. A failed or interrupted step is never retried automatically.

Sources: a local directory, `https://host/repo.git#FULL_COMMIT[:subdir]`
(40 hex characters), `name@SOURCE` for a Claude marketplace, or `python:NAME`
for a non-editable distribution already installed in Conch's environment
with a `conch.plugins` entry point. Marketplace sources must also be local
or pinned. No credentials in Git URLs. Example using an upstream plugin:

```sh
conch plugin install 'https://github.com/anthropics/claude-plugins-official.git#30202c767cfaf325212b3921ab484f83adaec850:plugins/frontend-design'
conch plugin inspect frontend-design
conch plugin enable frontend-design --trust
# In a new shell: /frontend-design:frontend-design Describe the interface
```

**Trust is per snapshot.** Prompts can influence the model and its tool
requests. Native Python runs with your account's full privileges, including
access to credentials. Its permission labels are disclosures, not a sandbox.
Only enable code you would run yourself. The loader and the validation
subprocess both call registration: register callbacks, never start work
at import time. The usual tool and provider settings still apply to prompts.

`update NAME` rereads the source; use `update SOURCE` for a new Git pin.
Inspect the new source first. Updating or rolling back an enabled plugin
requires fresh `--trust`. A failed activation leaves the previous selection
in place. `rollback NAME --trust` selects the previous snapshot. For installed
Python entry points, restore the matching distribution separately.
`disable NAME` revokes new dispatches; it cannot undo a running callback.
Finish or cancel jobs and remove dependents first. `uninstall NAME` removes
the snapshots, not your config, credentials or job history. State lives in
`$XDG_DATA_HOME/conch/plugins` and `$XDG_STATE_HOME/conch/plugin-jobs`
(defaults under `~/.local/share` and `~/.local/state`).

### Claude Code compatibility

| Component | Conch behavior |
| --- | --- |
| `.claude-plugin/plugin.json` | Optional. Uses conventional directories or declared paths inside the snapshot. Bare-name dependencies need an enabled plugin from the same marketplace. No version ranges. |
| `skills/*/SKILL.md`, `commands/*.md` | `/plugin-name:name`, literal `$ARGUMENTS`, `$0`, `$ARGUMENTS[1]`, `${CLAUDE_PLUGIN_ROOT}` and `${CLAUDE_SKILL_DIR}`. Manual-only skills stay slash-only. |
| `agents/*.md` | Delegatable skills, not a separate Claude runtime. Only inherited model selection; no automatic model substitution. |
| `tools`, `allowed-tools`, `disallowed-tools`, forked contexts, model overrides, shell interpolation | Activation refused rather than changing authority or billing. No Claude tool-name translation. |
| `hooks/hooks.json`, `.mcp.json` | Inspected, not executed. All hook events and plugin-supplied servers are refused without enforceable process, credential, filesystem and network limits. Standalone Conch hooks and MCP configuration remain separate. |

`inspect` lists incompatible fields and components. An unsupported required
component blocks the whole plugin. Collisions with built-in commands, user
commands or another enabled plugin fail activation.

### Author a native plugin

Copy [word-report](../examples/word-report) anywhere. Add a `conch-plugin.json`
at the plugin root, optionally beside the Claude layout:

```json
{"name":"word-report","version":"1.0.0","api":1,"native":"plugin.py"}
```

Define `register(api)` in `plugin.py`. `api.version` is 1, `api.name` the
installed name, `api.root` the read-only snapshot directory. Declare
`provides` and `requires` as lists such as `["reports@1"]`; exactly one
enabled provider must satisfy each requirement. `supervises` names kernel
binding kinds whose active jobs must finish before removal.

| Registration | Callback contract |
| --- | --- |
| `api.command("/name", fn, description="…")` | `fn(argument, config)` prints local output or returns `("user_prompt", text)`. Optional `spec` and `help_lines` describe usage. |
| `api.job(name, fn)` and `api.propose(name, steps, payload)` | Proposal returns an ID, not permission to run. `fn(step)` gets `id`, zero-based `index`, `text`, `payload`, `config`, `previous` and `progress(message)`. Return JSON without secrets for the next checkpoint. |
| `api.session_tool(name, provider)` | `build_session_client(config)` returns a client or `None`; `tool_def()` supplies its matching function schema. No implicit mission or remote grant. |
| `api.mission_spec(name, validate)` and `api.mission_tool(name, provider)` | Normalize a mission field. Implement `attach_mission_control` and `build_mission_tool` as in [Works](../conch/capitol/plugin.py); return `None` outside the approved envelope. |
| `api.capture(name, fn)`, `api.folder(kind, factory)` | Receive scrubbed browser events, or build a folder handler from `(target, store, config, log)` with `accepts()` and `handle_drop`. |
| `api.channel(name, fn)`, `api.remote_tool(name, factory)`, `api.approval(kind, fn)` | Intake and client factories receive a [RemoteContext](../conch/remote.py). `ctx.request(kind, description, payload)` requests an origin-bound decision. `fn(ctx, request_id, entry, verb)` handles it once; never interpret a denial as consent. |
| `api.daemon(factory)`, `api.credentials(provider)` | Build a service with `tick(stats)` from `(store, config, log=…, clock=…)`; `credentials(config)` returns inventory entries with optional verification and setup hints. |
| `api.component(name, title, summary, status, setup)`, `api.skill_directory(name, provider)` | Add an `/install` setup handler or a directory of Conch skills. |
| `api.provider(name, complete, models={model_id: context_tokens})` | `complete(ProviderRequest)` returns a `ProviderReply` with positive input/output token counts and text or `ToolCall` requests. Conch validates and dispatches only offered tools. |
| `api.theme(name, Theme(...), description="…")` | Supply six-digit hex colors for each semantic role in the example. |
| `api.context_strategy(name, rank)` | Return a permutation of indices for the authorized, cleaned `ContextSource` mentions, before budget clipping. No new sources. |

Import the typed v1 API from `conch.plugin_api`. The [desk example](../examples/desk/plugin.py)
counts words locally rather than calling a model. Inspect it before trusting
it, install with `conch plugin install ./examples/desk --trust`, then restart.
Select `/provider plugin:desk:words`, try `show plan` with `todo_list` enabled,
and use `/colorscheme plugin:desk:night`. Set
`context_strategy=plugin:desk:short-first` in **user** config to rank shorter
`@` sources first. Native plugins run as trusted Python, not in a sandbox.

Plugin providers require manual routing (`/routing off`), `local_only` off,
and an explicit model in user config when starting with a plugin. Their
catalogs are declarations, not live verification. Cost is unknown. Text
chat and one-shot prompts only: no images, streaming, automatic fallback,
worker routes or editor sessions. Disabling a plugin revokes its extensions.

## Editor connections

Launch `conch acp` or `conch rpc` from the workspace root. Both serve ACP v1
over stdio, one UTF-8 JSON-RPC 2.0 object per line (1 MiB maximum). Use a
built-in HTTP provider in user config. After `initialize`, send `session/new`
with an absolute `cwd` inside the launch root and `mcpServers: []`.
`session/prompt` accepts text or resource links; read `session/update` events,
answer `session/request_permission` with allow-once or reject, and send
`session/cancel` to interrupt. `session/list` and `session/close` manage
in-memory sessions. Only `read_file`, `edit_file` and `write_file` are offered.
Protected paths stay blocked; disconnects and permission timeouts deny.
No project `.conchrc`, shell, extra MCP servers, seats or provider fallback.

## Works — `/install works`

Works adds `/capitol` for runs and `/compile` for reviewed processes.
Run `conch plugin browse` to see current inspection commands. The following
example uses a fixed public revision. Review both the code and each installed
snapshot before granting native Python access.

```sh
directory=https://github.com/detournement/conch-plugins.git#b89bf0f68e1d83550d82c6754ea1264577582982
conch plugin inspect "works@$directory"
conch plugin install "works@$directory"
conch plugin inspect works
conch plugin enable works --trust
# Optional: use the SAME revision for eBay.
conch plugin inspect "ebay@$directory"
conch plugin install "ebay@$directory"
conch plugin inspect ebay
conch plugin enable ebay --trust
```

Restart, then run `/install works` to configure the gateway. Before activation
that shortcut only stages the local Works source when available. No private
package or package-manager injection is required. See the [Works settings](../conch/capitol/config.example)
and [eBay settings](../conch/ebay/config.example). Remove eBay before Works.
