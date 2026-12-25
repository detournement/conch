# Configuration and slash commands

[Conch](../README.md) · [All guides](../README.md#guides)

## Configuration reference

Configuration files are applied in this order, with later values winning:

1. `~/.config/conch/config`
2. `~/.conchrc`
3. the nearest `.conchrc` between the current directory and Git root

A project `.conchrc` arrives with the repository, so Conch applies only
model choice, limits and display settings from it (provider and model
names, effort and context sizes, token budgets, `tool_profile`,
`git_checkpoints`, `show_token_stats` and the like). Keys that would run
commands, widen permissions or redirect traffic and credentials (hooks,
`post_edit_check`, `permission_mode`, `allow_prefixes`, any `*_base_url`,
`api_key_env`, sandbox and fallback settings) are ignored there, and
Conch names them once. Put them in your own config if you trust the
project.

Supported `CONCH_*` environment variables override files. Provider keys and
other secrets belong in `~/.config/conch/env` or another named environment
variable, never in `.conchrc`.

Example:

```ini
provider = claude-code
model = sonnet
chat_model = sonnet
api_key_env =
permission_mode = prompt_all
```

Local Ollama:

```ini
provider = ollama
ollama_base_url = http://192.0.2.247:11434
model = qwen3.6:27b
chat_model = qwen3.6:27b
local_only = true
```

`local_only` blocks public inference endpoints and cloud fallback; it is not a
network sandbox for tools you explicitly enable or approve.

### Core keys

<!-- markdownlint-disable MD013 -->

| Key | Default | Purpose |
| --- | --- | --- |
| `provider` | `claude-code` | `claude-code`/`codex` seats, or `anthropic`, `openai`, `cerebras`, `bedrock`, `openrouter`, `ollama`, `custom` |
| `model`, `chat_model` | provider default | Ask-mode and chat model |
| `api_key_env` | provider-specific | API-key variable name; ignored by seat providers |
| `seat_timeout` | `120` | Positive finite native-inference deadline in seconds; `CONCH_SEAT_TIMEOUT` overrides it |
| `agent_mode` | `false` | Auto-execute ordinary shell commands for the session |
| `permission_mode` | `prompt_all` | `prompt_all`, `safe_auto`, `accept_edits`, or `yolo` |
| `local_only` | `auto` | Prevent cloud fallback for local-provider sessions |
| `model_check` | `on` | Verify the configured model at start (a pass is remembered for 24h; the shell checks in the background); `off` skips it |
| `model_check_timeout` | `60` seats; `4` otherwise | Seconds per startup probe (0.5–60) |
| `fallback_models` | unset | Ordered `provider/model` alternatives for non-interactive startup; not used for `/mission auto` |
| `tool_profile` | automatic | Built-in or custom tool profile |
| `show_token_stats` | `true` | Show the info bar, or detailed per-reply stats in plain sessions |
| `infobar` | `detail` | Info bar style: `detail` for full turn metrics, `progress` for context utilization |
| `colorscheme` | `default` | Live composer/panel colors: `dark`, `light`, `dracula`, `solarized`, `monochrome`, or terminal-native `default` |
| `repo_map` | `true` | Inject a bounded structural map in Git repositories |
| `editor` | `$VISUAL`, `$EDITOR`, nano, vi | Editor for `/edit` and `/notes` |
| `turn_token_budget` | off | Per-turn cap; exhaustion produces a progress summary |
| `weak_model`, `weak_provider` | unset | Small model for summaries, compaction, and mission reviews |
| `routing_mode`, `routing_engine` | `off`, `local` | [Interactive routing](MODELS.md#intelligent-routing-opt-in); `CONCH_ROUTING_MODE`, `CONCH_ROUTING_ENGINE` |
| `routing_models`, `routing_roles` | unset | Allowed alternatives and role assignments; `CONCH_ROUTING_MODELS`, `CONCH_ROUTING_ROLES` |
| `session_summary_min_turns` | `3` | User turns before a session is summarized into memory (tool use also qualifies); `0` disables |
| `subagent_model`, `subagent_rounds` | parent, `10` | Defaults for delegated subtasks |
| `fanout_model` | `subagent_model`, else session model | Fan-out worker model: a model, `provider/model`, or `auto`; `/fanout default` clears it |
| `fanout_concurrency` | `4` | Workers running at once; workers on one local server run one at a time unless this key is set |
| `fanout_rounds`, `fanout_timeout` | `subagent_rounds`, `600` | Tool rounds and seconds allowed per fan-out task |
| `ssh_control_persist` | `600` | OpenSSH ControlMaster persistence in seconds |
| `notifications` | `on` | `/notifications on` or `off`; preserves the configured delay |
| `notify_after_seconds` | `30` | Desktop notification after an interactive turn this long; `0` disables |
| `github_context` | `true` | Load the GitHub repository's PRs, issues, and checks at startup |
| `extra_models` | unset | Comma-separated `provider/model` entries added in the model picker |
| `model_effort`, `model_context` | unset | Per-model effort and context window set in the model picker: `provider/model=value` lists |
| `web_fetch_allow_domains` | unset | Comma-separated hosts (subdomains included) `web_fetch` reads without asking |
| `allow_prefixes` | unset | Comma-separated eligible simple command families, not arbitrary shell prefixes |
| `layout`, `quiet` | `auto`, `off` | Workspace layout and suppression of routine activity |
| `keybindings` | defaults | Comma-separated `action:key` overrides for primary shortcuts |
| `startup_repos` | `false` | Open the repository picker on ordinary interactive launches |
| `detect_location` | `false` | Look up the city from the public IP at startup |
| `multiline_paste` | `true` | A multi-line paste is one message |
| `max_identical_tool_batches` | `3` | Repeated identical tool batches allowed in a turn; minimum `2` |
| `max_parallel_tool_calls` | `16` | Tool calls accepted in one batch; minimum `1` |
| `system_prompt`, `chat_system_prompt` | built-in | Override the ask-mode and chat system prompts |
| `send_cwd`, `send_os_shell` | `false`, `false` | Add the working directory (chat and ask) or OS/shell (ask) to context |
| `send_history_count` | `0` | Ask-mode shell-history lines taken from `CONCH_HISTORY` |

<!-- markdownlint-enable MD013 -->

### Execution and local inference keys

<!-- markdownlint-disable MD013 -->

| Key | Default | Purpose |
| --- | --- | --- |
| `exec_backend` | `local` | `local`, `docker`, or `e2b` |
| `auto_verify` | `off` | `docker` enables [automatic affected tests](SHELL.md#navigate-and-verify-code) |
| `verify_image`, `verify_python`, `verify_repairs` | Docker session image or `python:3.12-slim`, `auto`, `1` | Local verification image, Python runner and repair limit |
| `model_discovery` | `off` | `cloud` adds [cloud metadata to the picker](MODELS.md#model-picker) |
| `openai_api` | `auto` | Direct OpenAI transport: `auto`, `chat`, `responses` |
| `sandbox_docker_image` | `python:3.12-slim` | Docker sandbox image |
| `sandbox_docker_mount` | `rw` | Current-directory mount: `rw`, `ro`, or `none` |
| `e2b_api_key_env` | `E2B_API_KEY` | Name of the E2B key environment variable |
| `e2b_template`, `e2b_timeout_seconds` | `base`, `600` | E2B template and TTL |
| `git_checkpoints`, `git_checkpoint_limit` | `true`, `20` | Automatic turn snapshots and retention |
| `ollama_base_url` | `http://localhost:11434` | Ollama server; `OLLAMA_HOST` also works |
| `ollama_num_ctx` | server-managed | Optional explicit context override |
| `ollama_keep_alive` | `10m` | Model residency between turns |
| `custom_base_url`, `custom_model` | unset | OpenAI-compatible endpoint and model |
| `llamaidx_url`, `llamaidx_token_env` | unset | Registry URL and optional read-token env name |
| `ollama_context_window`, `custom_context_window` | discovered; `4096`, `32768` | Context size used when the server does not report one |
| `temperature` | `0.2` | Local-provider sampling temperature; `ollama_temperature`, `custom_temperature` override it |
| `max_output_tokens` | unset | Output-token cap for Ollama and custom endpoints; `ollama_num_predict`, `custom_max_tokens` override it |
| `ollama_think` | server default | Ollama reasoning toggle or level |
| `ollama_timeout`, `custom_timeout` | `120`, `120` | Inference request timeouts in seconds |
| `custom_parallel_tool_calls` | server default | Ask a custom endpoint for parallel tool calls |
| `local_tool_exemplar` | `true` | Show local models one example tool call |
| `bedrock_region` | AWS region env, else `us-east-1` | Bedrock endpoint region |
| `e2b_api_url` | `https://api.e2b.app` | E2B API endpoint |

<!-- markdownlint-enable MD013 -->

### Component and remote keys

<!-- markdownlint-disable MD013 -->

| Key | Default | Purpose |
| --- | --- | --- |
| `edge_daemon` | `false` | Enable durable missions and the edge kernel |
| `fleet_controller` | `false` | Enable `/fleet` and `fleet_delegate` |
| `capture_enabled`, `capture_browser` | `false`, `false` | Enable capture generally and browser capture separately |
| `capture_email_folder` | unset | Explicit read-only IMAP source folder |
| `compile_suggest_min_count` | `3` | Minimum repeated shape count |
| `compile_suggest_window_days` | `30` | Suggestion lookback |
| `remote_enabled` | `false` | Poll configured channels |
| `remote_host` | `daemon` | Channel poller when edge is enabled: `daemon` or `shell` |
| `remote_poll_interval`, `remote_rounds` | `60`, `8` | Poll interval and remote turn-round cap |
| `notify_channel` | unset | `matrix`, `slack`, `sms`, or `email` |
| `*_allowed_senders` | unset | Fail-closed inbound sender allowlist for each channel |
| `notify_push` | unset | `ntfy` routes push notifications independently of conversation channels |
| `remote_approval_ttl` | `600` | Seconds before a remote approval request expires |
| `capitol_base_url`, `capitol_org`, `capitol_agent` | unset | Capitol runtime identity |
| `capitol_bearer_env` | `CAPITOL_A2A_BEARER` | Runtime bearer environment-variable name |
| `capitol_admin` | `false` | Enable policy-gated provisioning |
| `capitol_platform_url` | unset | Capitol management API |
| `capitol_docs_url` | unset | Capitol docs MCP endpoint (release-true platform documentation; `capitol-docs` skill) |

<!-- markdownlint-enable MD013 -->

See [`config.example`](../config.example) for more commented settings, including
Matrix, ntfy, Slack, SMS, email, hooks, prompt overrides, compiler bounds, fleet
scheduling, and Capitol administration. Conch can also list and change its own
settings when you ask (see [Conversations, memory, and context](SHELL.md#conversations-memory-and-context)).

## Slash command reference

`/help` opens the command palette in the live editor and prints command help in
plain sessions. This table groups the shipped commands.

<!-- markdownlint-disable MD013 -->

| Commands | Purpose |
| --- | --- |
| `/help` | Search commands in the live editor; list commands in plain sessions |
| `/colorscheme [name]` | Pick, apply, and save the terminal color scheme |
| `/infobar [detail\|progress]` | Pick, apply, and save the info bar style |
| `/ebrake [on\|off\|status]` | Pause/resume all session agents at safe boundaries |
| `/models`, `/model <name> [--provider <name>]`, `/provider <name>` | Open the model picker, or switch the validated model/provider |
| `/fanout [auto\|default\|<provider/model>]` | Show or set the fan-out worker model |
| `/agents [job-id]`, `/subagents` | Subagent settings, skill subagents, and live worker activity |
| `/layout`, `/quiet`, `/shortcuts` | Change the workspace, hide routine activity, inspect keybindings |
| `/plan`, `/diff`, `/activity`, `/context` | Edit steps, review changes, search tools, manage attachments |
| `/open`, `/copy` | Visit file references or copy code and commands |
| `/rewind`, `/handoff` | Restore or branch from a turn; summarize work locally |
| `/repos`, `/preset` | Switch repository or save its startup preferences |
| `/registry [set <url>\|off]`, `/llamaidx` | Configure and inspect llama-idx |
| `/remember`, `/memories`, `/forget`, `/fact`, `/facts` | Persistent memory and always-loaded facts |
| `/skills`, `/skill <name> [task]` | List or run skills |
| `/search [--semantic] <query>`, `/tree` | Search conversations or browse branch ancestry |
| `/memory help` | Manage scoped facts, conflicts, expiry, export and undo |
| `/new`, `/convos`, `/switch`, `/delete`, `/clear` | Conversation lifecycle; `/convos` opens the conversations page |
| `/rename`, `/export`, `/retry`, `/fork`, `/compact` | Retitle, write Markdown, re-run the last message, branch, summarize now |
| `/image [path\|clear]` | Attach an image to your next message |
| `/agent`, `/yolo` | Toggle shell auto-execution |
| `/permissions [mode]` | Show or set the session's permission mode (`prompt_all`, `safe_auto`, `accept_edits`, `yolo`) |
| `/terminal <command>` | Direct, uncaptured terminal handoff |
| `/ssh connect\|status\|exec\|shell\|disconnect` | Validated OpenSSH control session |
| `/verbose` | Toggle tool arguments and results |
| `/tks [on\|off]` | Toggle the info bar / plain-session token stats |
| `/sandbox docker [image]`, `/sandbox e2b`, `/sandbox off` | Select execution backend |
| `/checkpoint [list\|diff\|restore\|on\|off]`, `/undo` | Manage automatic Git snapshots |
| `/schedule`, `/tasks`, `/cancel` | Scheduled prompts |
| `/install [component]` | List or configure components and enabled integrations |
| `/feedback [help]` | Record a private correction, edit pending work, review a runbook change or export a local report |
| `/plugin [action]` | Inspect, manage and approve plugins and their jobs |
| `/update [--check\|--merge\|--rebase]` | Update this installation; saves and closes chat before an actual update |
| `/keys [check\|set NAME\|rotate\|doctor\|import\|required\|reload\|migrate-mcp]` | See, verify, and rotate every credential; hot-reloads the session |
| `/missions`, `/mission ...` | List and manage durable missions |
| `/mission auto <goal or JSON>` | Start a [bounded autonomous goal](AUTOMATION.md#autonomous-goals-and-reconnects); dry run and local review by default |
| `/mission reuse <id> [review-code]` | Preview or confirm a dry-run copy of a verified workflow |
| `/mission resolve <id> <action-id> committed\|failed` | Record the inspected outcome of an uncertain action on a parked mission |
| `/approvals`, `/approve`, `/deny` | Decide pending mission actions |
| `/todo`, `/list <space>` | Local personal items and custom spaces |
| `/notes`, `/note` | Editor-backed local notes |
| `/tools`, `/enable`, `/disable` | Tool groups |
| `/profile`, `/profiles` | Tool profiles |
| `/connect`, `/apps` | Composio applications |
| `/reload`, `/resettools` | Reload integrations or reset textual tool-call drift |
| `/rounds <n>` | Set the turn's maximum tool rounds; `0` = unlimited (default) |
| `/queue on\|off`, `/paste`, `/edit` | Steering/follow-up submission and multiline composition |
| `/status`, `/cost` | Session and provider status |
| `/ps [kill <id\|all>]` | List or stop `local_shell` background processes |
| `/capitol ...` | Capitol runtime, artifacts, packs, and gated administration |
| `/compile ...` | Architecture Card design, capture, review, and operation |
| `/fleet ...` | Trusted-worker enrollment and task plane |
| `/ebay <photo...> [-- notes]` | Sandbox eBay listing flow over Capitol |
| `/<custom>` | A Markdown command from `~/.config/conch/commands/` |
| `/q`, `exit` | Leave Conch |

<!-- markdownlint-enable MD013 -->

Panels (`/models`, `/provider`, `/help`, `/convos`, `/agents`) and read-only
reports open during a running turn; picks that change the session wait for the
turn to end.
