# Using the shell

[Conch](../README.md) · [All guides](../README.md#guides)

Slash commands run inside a `conch` session. Run `conch-ask` and `conch` at your normal shell prompt.

## Ask mode

`conch-ask` returns one structured shell command and does not execute it:

```bash
conch-ask "compress this folder but skip node_modules"
# tar --exclude=node_modules -czf archive.tgz .
```

To use just `conch-ask` with [uv](https://docs.astral.sh/uv/), run the
release wheel in an isolated environment. This downloads the Conch package
without adding its launchers to your `PATH` or editing your shell startup files:

```bash
uvx --from https://github.com/detournement/conch/releases/download/v1.6.0/conch_shell-1.6.0-py3-none-any.whl conch-ask "find files larger than 100 MB"
```

For a separate, standard-library-only install, [conchshell](https://github.com/detournement/conchshell#install)
provides `ask --command` and editable command suggestions. It has its own
provider setup. Avoid loading both projects' `ask` shell functions at once.

`conch-ask` reads the same provider authentication as `conch` — Claude/ChatGPT seats,
API providers, Ollama, and custom OpenAI-compatible endpoints (llama.cpp, vLLM,
LM Studio) — runs the same startup model check, and never prompts: a model
that fails its probe is replaced only by a pre-approved `fallback_models`
entry, otherwise the run exits 69 (see [Non-interactive runs](SAFETY.md#non-interactive-runs)).

## Chat

```bash
conch
```

The shell resumes the most recent conversation. Use `conch --new` for a fresh
one, or send a single prompt without entering the interactive shell:

```bash
conch "explain the failing tests in this repository"
```

Options (`--new`, `--repos`, `--non-interactive`, `--help`, `--version`) are recognised
only before the prompt, so words inside a prompt are never read as options;
put `--` before a prompt whose first word starts with a dash. Unknown options
are rejected with a usage error.

Submitted prompts appear in distinct **You** blocks, with separators above
and below, including queued guidance and multiline input.

## Conversations page

```bash
conch convos
```

A full-screen page over every saved conversation: when it was last used, its
size, its recorded cost, and (on wide terminals) a preview of the latest
exchange. The header totals messages, tokens, and estimated cost across all
conversations; while searching, a second line totals just the matches. Enter
resumes the selected conversation in the shell. `/convos` (or `/switch` with no
id) opens the same page from inside the shell, where Enter switches to it.

| Key | Action |
| --- | --- |
| `/` | Search titles, ids, models, and full message text; every word must match. Enter keeps the filter, Esc clears it |
| Enter | Resume the selected conversation |
| `v`, → | Read the transcript (↑↓, PgUp/PgDn, `g`/`G` scroll; Esc goes back) |
| `s` | Sort by recent, cost, or message count (relevance while searching) |
| `d` | Delete after a `y` confirmation; the conversation you are in cannot be deleted |
| `r` | Rename (Enter saves, Esc cancels) |
| `e` | Export as Markdown into the current directory |
| `f` | Fork: copy the conversation and select the copy |
| `q`, Esc | Quit |

Cost is recorded per conversation as turns run, fan-out workers included, using
the same estimates as `/cost`: API spend in dollars, subscription seats and local
models labelled as such. Conversations saved before this tracking existed show
`—`.

## Interactive terminal

Conch keeps the conversation in normal terminal scrollback, with a live
multiline composer. The status line shows the permission mode, pending
messages, session cost, the repository and branch (`🐙 owner/repo ⎇ branch` on
GitHub; see [repository awareness](#conversations-memory-and-context)), the
provider/model, the conversation, and active/total tools, as space allows.
The info bar keeps the latest reply's token counts, cost, speed, context use, and
model visible above the composer. `/infobar` selects detailed stats (the default)
or a context-progress ruler.
You can keep editing while a response streams. Activity shows what is
running and elapsed time, not fabricated completion percentages or reasoning.

Startup shows a colorful rotating shell and traveling wave, with the actual
phase and elapsed time while models and tools load. Narrow terminals omit the
wave; `NO_COLOR` keeps it monochrome and ASCII-only terminals get plain glyphs.
It clears before setup questions, sign-in, or the chat prompt. Animation is
disabled for non-TTY output and `TERM=dumb`. Once loaded, a large
ASCII conch heads the banner when the terminal has room for it (at least 40
columns by 31 rows); pipes and smaller windows skip it.

| Key or command | Action |
| --- | --- |
| Enter | Send; while busy, steer the active turn at its next safe boundary |
| `!command` or `! command` | Run a shell command immediately; Enter again sends the result, Ctrl+C discards it |
| Option+Q (Mac) / Alt+Q | Queue a follow-up for after the current turn |
| Ctrl+Q | View pending guidance/follow-ups; Enter edits, Delete or Backspace removes |
| Option+R / Alt+R | Hide/show provider reasoning and generation progress |
| Option+U / Alt+U | When an update is available, save, update, and restart into this conversation |
| Option+Enter / Alt+Enter | Insert a newline |
| `/`, Ctrl+P | Open the inline command browser; type to filter names and descriptions |
| Up/Down, Page Up/Down | Select and scroll commands without changing the draft |
| Tab / Enter in the browser | Fill the selected command / run it |
| Escape in the browser | Dismiss; Ctrl+P restores the previous draft |
| `/help [query]` | Search the same command palette by name or description |
| Option+A / D / P | Open workers, patch review or task plan (Alt on Linux) |
| Option+C / T / O | Inspect context, tool activity or staged shell results |
| Option+L / K | Cycle layouts or toggle quiet mode |
| `@` then Tab | Complete a source; arrows select, Esc dismisses, Enter sends |
| `/shortcuts` | Open a searchable keyboard reference, grouped by where each key works |
| `/notifications [on\|off]` | Open the desktop alerts menu, or set and save On/Off directly |
| `/colorscheme [name]` | Pick and save colors for the composer and panels |
| `/infobar [detail\|progress]` | Pick and save detailed stats or a context-progress bar |
| `/ebrake [on\|off\|status]` | Pause all session agents; `off` resumes, `status` reports |
| `/model`, `/models` | Open the [model picker](MODELS.md#model-picker): every model, roles, add your own |
| `/eval [provider/model] [--suite code]`, `/eval results`, `/eval share <run-id>` | Run the [lightweight model evaluations](MODELS.md#model-evaluations), browse private results, or preview optional public sharing |
| `/provider` | Choose a provider |
| `/fanout` | Show or set the model [fan-out](TEAMS.md#fan-out) workers use |
| `/agents`, `/subagents` | Open the [subagent panel](TEAMS.md#subagent-panel): worker and subagent settings, skills, live activity |
| `/convos`, `/switch` | Open the [conversations page](#conversations-page): search, read, resume, and see cost |
| `/retry`, `/fork`, `/compact` | Re-run your last message; continue in a copy; summarize older history now |
| `/rename`, `/export` | Retitle the conversation; write it as Markdown with credentials redacted |
| `/image [path\|clear]` | Attach the clipboard image (or a file) to your next message; dragging an image file in works too |
| Ctrl+C | Stop active work and return pending messages to the composer; when idle, clear/cancel input (twice to exit) |
| Ctrl+D | Exit with an empty composer |

On macOS the modifier is **Option**; on Linux it is **Alt**. Both send the
terminal's Escape prefix. If Option types `œ` or `®`, enable **Use Option as
Meta key** in Terminal → Settings → Profiles → Keyboard (iTerm2: set an Option
key to **Esc+**). Without changing settings, press Esc, then `q`, `r`, `u`, or Enter.

Tool activity is compact by default; `/verbose on` shows full returned results.
Approval prompts use a separate input buffer: queued chat and unfinished drafts
cannot approve a command. `/queue off` keeps the draft editable but disables
chat submission during a turn. Multiline paste stays one message and Enter sends it.

Type `! git status --short` to run a single shell command yourself, even during
a turn or with `/queue off`. It uses the current execution backend without a
model request or an approval prompt. Output appears in the terminal and stays
out of chat until your next message. Press Enter on an empty prompt to send
just the command and output, or type a question first. Multiple `!` results
are sent together. Ctrl+C discards them. Normal steering and queue settings
apply to the message, not the command. Use `/terminal` for interactive programs;
`!` has no stdin and uses the shell tool's 60-second timeout and output limit.
Multiline input and piped text never run as `!` commands.

The command browser closes when you start entering arguments; multiline messages
remain literal. `/colorscheme` offers `default`, `dark`, `light`, `dracula`,
`solarized`, and `monochrome`. Hovering a row or moving with Up/Down previews
its colors without saving. Click or Enter applies and saves it; Escape restores
the configured scheme. Mouse tracking is enabled only while this picker is open.
`NO_COLOR` and `TERM=dumb` override colors.

`/ebrake` (or `/ebrake on`) pauses this session's foreground agent, delegated
subagents, fan-out workers, in-process scheduled tasks, and shell-hosted remote
turns before their next request or tool. Already-running requests/tools may
finish; pending work is retained, not cancelled. `/ebrake off` resumes it,
including while a turn is paused; Ctrl+C still interrupts. Paused time does not
consume fan-out deadlines. Independent Conch sessions, external edge/fleet jobs,
and work already submitted to remote services are not suspended.

Steering takes effect after the current model request or running tool finishes.
Unstarted tools from the old proposal are skipped, with explicit results kept in
history, and the model replans using your guidance. A running command is never
silently interrupted or rolled back. Slash commands and exit requests wait until
the turn ends; they are not injected into the model as guidance. Existing turn
and token budgets still apply.

Panels open right away during a turn instead of waiting: `/plan`, `/diff`
(read-only during the turn), `/activity`, `/context`, `/layout`, `/quiet`, `/models`, `/provider`,
`/help`, `/shortcuts`, `/notifications`, `/convos` (and `/switch` with no id), `/agents`, plus the read-only reports
`/status`, `/cost`, `/tools`, `/profiles`, `/skills`, `/facts`, `/memories`,
`/tasks`, and `/ps`. The turn keeps running behind a full-screen panel and its output appears
when the panel closes. A pick that changes the session (a chat model, provider,
or conversation) is queued and runs as soon as the turn ends; the conversations
page holds back rename, fork, and delete until then. Model roles chosen in the
picker apply at once.

In the pending-message editor, Enter saves, Option+Enter (Alt+Enter on Linux) inserts a newline, and
Escape restores the original. Your composer draft is preserved. A message being
edited is reserved against delivery; messages already delivered cannot be edited.
Approval prompts remain separate and can supersede the queue editor safely.

### Workspace and review

`/layout auto` adapts to the work in progress. Choose `focus` for a minimal
composer, `code` for the plan and changed files, or `swarm` for workers and
dependencies. An explicit choice stays in effect until changed. `/quiet`
hides routine activity without hiding errors, approvals or verified proposals.
The main conversation stays in ordinary scrollback.

- **Plan:** `/plan` opens the same steps the agent sees. Add with `a`, edit
  pending steps with Enter, reorder with `K`/`J`, remove with Delete. Use
  `p`/`r`/`b`/`c` for pending, running, blocked or completed. `w` links
  an existing worker; it doesn't start a job or mark the step verified.
  Changes during a turn steer at the next safe boundary. Steps are saved
  per conversation; old worker IDs don't link to a new session's jobs.
- **Feedback:** `/feedback wrong @step:2 Check inventory before drafting`
  saves a private note, not a new prompt. `/feedback targets` lists replies,
  tool results, plan steps and workers. `/activity`, `/plan` and plugin job
  details show the next safe action and which target to use. Missing cost
  data is **unknown**, not zero. See [Correcting a runbook](#correcting-a-runbook).
- **Review:** `/diff` separates the last changed turn's checkpoint delta,
  pre-existing edits and isolated worker proposals. Concurrent manual edits
  can be in the turn delta. Without a checkpoint pair, working-tree changes
  are for inspection only. Select a file with the arrows and a hunk with
  `[`/`]`; `f` switches to file scope. `a`/`r` mark accept/reject, Enter
  previews the decision and `y` confirms. Accepted local changes stay put;
  rejecting local hunks reverts only that selection. Use `m` for worker
  feedback and `i` to integrate a verified proposal. Selected worker changes
  are rechecked against committed HEAD, **not** unrelated uncommitted edits.
  Applying a subset consumes the proposal. Integration leaves changes unstaged.
- **Activity:** `/activity [query]` searches this conversation's recent
  tool calls. Enter expands groups, `/` filters, `f` shows failures, `o`
  opens a location, `c` copies. `/open list` lists file references;
  `/open 1` or `/open path:line` opens the editor. `/copy list` previews
  available blocks and commands. `/copy code 2` copies the second newest
  block, `/copy command` the latest command. Clipboard support depends on
  a local clipboard utility.
- **Context:** type `@src/auth.py`, `@"two words.txt"`, `@src/` (listing),
  `@authenticate()` or `@src/auth.py:authenticate()`. `@git` adds recent
  commits, `@diff` the tracked diff against HEAD, `@j2` worker findings,
  `@last` the latest tool result and `@errors` the latest failure.
  Escape a literal with `\@`. Check the estimated token cost before sending.
  Attachments are bounded and sensitive paths excluded. `/context` shows
  usage and sources. Enter inspects, `p` pins a snapshot, `s` summarizes
  locally, `r` reloads, and `x` removes. Changes update the attached blocks
  in saved history at a safe boundary; they cannot retract earlier requests.
  Pins are scoped to the open conversation, not kept across restarts.
- **Shell attachments:** Option+O selects among staged `!` results. Use
  Up/Down, PgUp/PgDn and Delete to review, remove or cancel just one.
  Shell output never expands `@` references. Only Enter sends it.
- **Recovery:** `/rewind` selects a retained prompt. Choose conversation,
  code, both, branch or retry with a different model. Inspect the preview
  and confirm with `y`. A branch preserves the original; a retry replaces
  the selected turn and later chat without restoring files. Code restore
  needs matching, retained checkpoints. `/handoff` creates a local recap
  of decisions, changes, checks, blockers and next steps without inference.
- **Continuity:** ordinary unsent text is recovered per checkout and
  conversation. Approval answers, `!` commands and results, and detected
  credentials stay out of draft recovery. `conch --repos` or `/repos`
  opens recent repositories; type to filter or enter a Git directory.
  Switching starts a fresh chat in the selected checkout. `/preset` saves
  a private model and permission preference for future interactive launches;
  wider permissions and `yolo` require consent at startup.

`/shortcuts` shows the active bindings. Customize the primary keys in your
user config with `keybindings=palette:Ctrl+P,diff:F6,agents:F7`. Use
Alt/Option plus a letter, digit or Enter, Ctrl plus an unreserved letter,
or F1–F12. Invalid or conflicting maps fall back to the default bindings.

Provider-supplied reasoning and generation progress are visible by default in a
bounded panel, separate from final answers and tool results. Option+R (Alt+R on Linux) hides the
panel without discarding its text; it can be shown again, including after the
turn ends. A new turn clears the previous details. Conch displays only what the
provider exposes, never decrypts opaque reasoning, and does not enable extra
thinking budgets. Providers without such events retain the activity indicator.
Subscription CLIs publish available progress/reasoning while running; their
schema-constrained final answers appear only after validation. Native tool
arguments and credential output are not shown as generation details.

**Desktop alerts.** By default a turn taking at least 30 seconds posts the
conversation name and first line of the reply. Open `/notifications` to turn
alerts off or on, including during a turn. The choice is saved; switching off
keeps your `notify_after_seconds` delay. A delay of `0` or `off` still disables
alerts; explicitly switching back on from that setting restores 30 seconds.
Piped and `--non-interactive` sessions never notify.

- **Apple Terminal:** install `terminal-notifier` (`brew install terminal-notifier`)
  for clickable banners. On click, Conch selects the originating tab and raises its
  window, even if you have since switched tabs. Allow notifications and, if macOS
  asks, allow the click handler to control Terminal. Without the helper, the tab
  rings its bell instead. Conch does not post Script Editor banners.
- **iTerm2, Ghostty, kitty and WezTerm:** the terminal posts its own alert for
  the originating terminal session. Its notification settings control delivery
  and click behavior.
- **Other Linux desktop terminals:** Conch uses `notify-send` (e.g. `libnotify-bin`
  on Debian/Ubuntu) and the desktop notification service. Click-to-focus isn't
  portable across desktops. Conch skips native terminal sequences inside tmux
  or screen and doesn't post remote SSH conversations on the host's desktop.

The editor uses `prompt_toolkit` on a real terminal. Pipes, one-shot commands,
`--non-interactive`, and `TERM=dumb` retain the plain input/output path.
Existing readline history is imported once into `chat_history.composer` beside
the original history file under `$XDG_STATE_HOME/conch` (default
`~/.local/state/conch`). Approval answers and external-program input are not
written to composer history.

## Edit code with a sandbox and undo

Start `conch` from a Git repository, then:

```text
/sandbox docker
Refactor the authentication module and run its focused tests.
/checkpoint list
/undo
```

Docker changes where approved shell commands run; it does not bypass Conch's
permission checks, and file tools still act on the host. Conch automatically
records each turn that runs commands or edits files on
`refs/conch/checkpoints/*` — a `before` snapshot just before the turn's first
change and an `after` snapshot when it changed the worktree — without adding
commits to your branch. `/undo` restores the `before` state of the last such
turn, as uncommitted work, after confirmation; files the turn created stay.

## Navigate and verify code

`code_intel` finds definitions, references, callers, callees and affected tests.
It reuses a per-workspace index, refreshing changed files. Configured language
servers stay alive between requests, synchronize changed documents and stop
after two idle minutes or on session reset. Server capabilities determine
whether hover, type definitions, implementations and code actions are available.
Python works with the built-in AST. Install `conch-shell[intel]` for additional
Tree-sitter indexing, including JavaScript and TypeScript. Structural matches
and test suggestions are candidates, not proof. Supported edits report diagnostics.

For semantic rename, set `CONCH_LSP_PYTHON` to the absolute path of
`pyright-langserver` or `basedpyright-langserver` (Ruff supports diagnostics),
or `CONCH_LSP_TYPESCRIPT` to `typescript-language-server` installed alongside
`typescript`. Use trusted workspaces only: servers run locally and must be
installed outside the project. For `rename`, preview with `new_name`. For
`code_actions` or `organize_imports`, list the choices, then preview one by
`query` (number or title). Read every affected file and repeat with
`apply=true`. Only text edits are accepted, never server commands. All files
must pass approval and freshness checks before the first write.

For **automatic affected tests**, enable `auto_verify=docker` in trusted
user config and install a local image with your project's test dependencies.
For example, for a standard-library Python project:

```ini
auto_verify=docker
verify_image=python:3.12-slim
verify_repairs=1
```

After a batch of file edits in an interactive session, Conch follows imports
and test filenames. It runs Python `unittest` (or pytest when configured)
and Node `--test` in separate offline containers. Use `verify_python=pytest`
or `unittest` to override detection. The image must support the chosen tests;
TypeScript needs a compatible Node version. The snapshot includes regular
Python/JS/TS sources and selected project manifests, not local dependencies,
dotfiles, symlinks or arbitrary fixtures. Limits: 40 changed files,
32 test files, 4,000
snapshot files, 32 MiB and 30 seconds per runner. There is no image pull or
unsandboxed fallback. This requires `read_file`, `code_intel` and `local_shell`;
E2B and Docker with mounts disabled do not participate.

Failures go back to the model with the command and diagnostics; edits recheck
earlier targets too. `verify_repairs` limits failure retries to 0–3 per turn.
No matching tests, missing tooling, timeouts and incomplete selection are
reported as **unverified**, not passes. This does not replace independent
acceptance tests or change the host commands in `post_edit_check`.

Conch overlaps up to four adjacent safe file reads and searches. Writes,
approval prompts and configured tool hooks preserve serial order. Repeated
file results and large outputs can return a `read_result` ID. Retrieve pages
by character offset and limit (up to 16,384); follow `next` until `end`.
The in-memory cache holds 64 outputs or 8 MiB, whichever comes first. Only
captured output is available (up to 512 Ki characters per snapshot); rerun a
narrower query for expired IDs or output already cut off by the source tool.

## Correcting a runbook

`/feedback` works without a plugin or model call. Start with `helpful`,
`wrong` or `blocked`, or just type the correction. The default target is the
last assistant reply, or this workspace if there isn't one. Use `@reply:2`,
`@tool:4`, `@worker:j1`, `@step:2`, `@plugin:name` or `@job:ID` to be precise.
`/feedback list` and `/feedback show ID` work after restart in the same
working directory. Replace `ID` and `CODE` below with the values printed
by Conch.

```text
/feedback wrong @step:2 Check inventory before drafting
/feedback plan ID
/feedback propose ID
/feedback apply ID CODE
```

- **This task only:** recording a note changes nothing. `plan ID` explicitly
  replaces the selected pending step with the correction; use `plan ID #3`
  for a different pending step. The agent sees the revised plan, not the
  feedback record. No step runs and completed work stays put.
- **Find the instruction:** `propose ID` ranks relevant steps in the active
  skill, attached or recently read documents, project instructions and
  workspace runbooks. Review the actual diff, including a proposed swap of
  reversed steps. If ambiguous, choose a candidate. `/feedback sources FILE`
  shows line numbers; `/feedback propose ID docs/sales.md:7 NEW WORDING`
  revises the proposal. `dismiss ID` declines it.
- **Check the fix:** Conch recognizes simple “A before B” and “avoid X”
  corrections. Before proposing, you can set `/feedback check ID order A before B`,
  `contains TEXT`, `excludes TEXT` or `tools inventory_lookup before draft_listing`.
  The preview compares the old and proposed instructions without running
  them. Applying uses normal file permissions and verifies the resulting
  bytes. `/feedback verify ID` compares available original and latest evidence.
  A text check measures wording, **not** execution. An approved `tools` rule
  blocks the named second tool until the first reports success in that
  matching foreground turn. It cannot see actions inside a tool or tell
  whether a real-world operation achieved its intended effect.
- **Use it next time:** the preview shows which words must match and what
  goes to the selected chat model. Conch automatically supplies the revised
  step while that file is unchanged and readable. `/feedback stats` separates
  repeat corrections, passes, regressions, prevented attempts, missing evidence
  and manual retests. An applied change alone isn't a successful reuse.
- **Keep a preference instead:** `/feedback prefer ID project draft listing`
  previews a separate rule for this directory. Use `personal` across projects,
  or `plugin:NAME` for commands and skills of that enabled plugin revision.
  Confirm the **new** ID and code; the original note stays private. A more
  specific scope wins for identical match words. No plugin snapshot is edited.
- **Undo:** `/feedback undo ID` previews the reversal; `undo ID CODE` confirms.
  For unrelated file edits Conch requires one unambiguous match. If a write
  was interrupted, use `show ID` to reconcile it before retrying.
- **Report a bug:** `/feedback report ID [minimal reproduction]` previews the
  exact JSON and destination. It excludes the note and conversation. Review
  any example yourself for private data; repeat to edit. `/feedback export ID
  CODE` writes a local report, never uploads. `/feedback outcome ID fixed`
  or `regressed` records a manual retest. `/feedback stats` is local.
- **Privacy:** records live under `$XDG_STATE_HOME/conch/feedback` (default
  `~/.local/state/conch/feedback`) by working directory, outside chat memory.
  `/feedback forget ID` deletes the note and its local export, not applied
  edits. Undo first if needed. `conch feedback help` also works before
  provider setup. Use the slash command for private text; your operating
  system may retain command-line arguments in process listings or history.

## Shell capabilities

### Tools and integrations

- **Shell and SSH:** approval-gated local commands, direct terminal handoff,
  and validated OpenSSH ControlMaster sessions.
- **Files:** `read_file`, `edit_file` and
  `write_file`. Reads run without a prompt and return numbered lines with
  credentials redacted; credential-looking paths (`.env`, `~/.ssh`, private
  keys, Conch's own env file) need confirmation even in agent mode. Edits and
  writes show a colored diff and ask `Apply? [y/n/a/A/?]` (`a` applies file
  edits for the rest of the session); agent mode applies them while still
  printing the diff; credential and system paths still ask. Changes are atomic
  and keep the file mode; `edit_file` also keeps CRLF line endings. Inside a Git
  repository with checkpoints on, `/undo` covers them. Remote channel sessions
  can read but not edit.
  Host file tools accept absolute, `~`, and relative paths, including paths
  outside the working directory. `write_file` creates missing parent
  directories. A filesystem MCP server's `list_allowed_directories` describes
  that server only; it is not a global Conch workspace restriction. OS access
  failures and Conch's guarded-path approvals still apply.
- **Edit formats:** Exact `old_string`/`new_string` still works. For line
  edits, `read_file(hashline=true)` returns `N:hash` anchors; use `anchor`
  and optionally `end_anchor` to replace inclusive lines. Stale anchors
  fail. Use `symbol` and optional `line` to replace a complete declaration
  with syntax checking (Python, or JS/TS with the `intel` extra).
  `edit_file(edits=[...])` groups non-overlapping changes against the same
  starting contents. Alternatively, pass `patch` alone with a unified diff
  or `*** Begin Patch` text. Updates and additions are supported; additions
  require `write_file`. Batches and patches use cwd-relative paths without
  symlinks, moves or deletes. A declined file cancels the batch. A write
  failure rolls back prior writes unless a file changed externally; inspect
  any reported rollback conflict. This is not crash-atomic across files.
- **Read before edit:** `edit_file`, and `write_file` replacing an existing
  file, refuse a file the session has not read with `read_file` (partial reads
  count) or one that changed on disk since it was last read or written by the
  tool; the model is told to read it (again) first. Creating files is free.
  Subagents keep their own record. Turn off with
  `require_read_before_edit=false`.
- **Search:** `grep` (regex over file contents; `files_with_matches`,
  `content` with context lines, or `count`; `glob` filter, case-insensitive
  flag, `head_limit`) and `glob` (file name patterns such as `**/*.py`, newest
  first) are read-only and never ask in any permission mode. `grep` uses
  ripgrep when it is installed and otherwise a built-in search; both skip
  `.gitignore`d files inside a Git repository and binary files, cap long lines
  and result counts (saying when they cut), redact credential-shaped values
  like `read_file`, and withhold matches inside credential files.
- **Edit checks:** `post_edit_check` runs your linter or type checker after
  each successful `edit_file`/`write_file` and appends its exit status and
  output (first 4000 chars) to the result the model sees:

  ```ini
  post_edit_check.py=ruff check --quiet {path}
  post_edit_check.ts=npx --no-install eslint {path}
  post_edit_check_timeout=30
  ```

  A plain `post_edit_check=...` is the default for every other extension
  (unset: no check).

  `{path}` is the shell-quoted changed file, relative to the working
  directory when inside it; the command runs there without an approval prompt
  because you configured it. A `post_edit_check.<ext>` entry beats the default,
  and an empty one turns the check off for that extension.
- **Web:** `web_fetch` reads an http(s) page as text (HTML stripped to
  headings, paragraphs, and links; JSON pretty-printed; binary types refused),
  capped at 2 MB downloaded. `prompt_all` asks per URL (`a` allows the host
  for the session); `safe_auto`, `accept_edits` and agent mode fetch without asking;
  `web_fetch_allow_domains` lists hosts that never ask. URLs carrying
  credentials are refused.
- **MCP:** stdio and HTTP Model Context Protocol servers from
  `~/.config/conch/mcp.json`. Discovery is parallel and bounded per
  server: an HTTP server gets `connect_timeout` (default 5s) to answer
  `initialize` and `timeout` (default 30s) per request; a stdio server
  gets `timeout` (default 60s) per reply — all optional keys on the
  server block. The shell never waits for MCP servers before its prompt:
  each server's tool schemas are cached
  (`~/.local/state/conch/tool_cache.json`, keyed on a hash of the server's
  mcp.json block; `env`/`headers` values are never part of the key), so its
  tools are offered at once while it connects in the background, and a call
  made before it has connected waits for it (up to 30s). A tool the server
  no longer offers returns a clear tool error and leaves the list at the
  next refresh. A server with no cached tools yet (first run, or a changed
  entry) gets about 1.5s before the prompt, then is named as still loading
  and attaches when ready. One-shots, scheduled tasks and ordinary missions
  use the cache without starting or listing any server until a tool is called.
  [Autonomous goals](AUTOMATION.md#autonomous-goals-and-reconnects) do not
  expose MCP tools. An unreachable server is reported once with the reason (`/tools`
  shows per-server status, `/reload` retries and waits for fresh lists).
- **Executable tools:** an executable in `~/.config/conch/tools/` becomes a
  tool when `<name> --schema` returns its JSON schema; calls receive JSON on
  stdin.
- **Composio:** `/connect <app>` starts OAuth for services such as Gmail,
  GitHub, and Slack.
- **Profiles:** `/profile minimal`, `dev`, `comms`, or `full`; custom
  `profile_<name>` entries can select tool groups.

Built-in tools are `local_shell` (with `process_output`, `process_kill`, and
`process_list` for its background runs), `interactive_terminal`, `ssh_remote`,
`read_file`, `edit_file`, `write_file`, `grep`, `glob`, `web_fetch`, `manage_tools`,
`save_memory`, `search_conversations`, `todo_list`, `personal_items`,
`delegate_task`, `fan_out`, `code_intel`, `read_result`, `skill_manage`, `conch_config`,
`conch_introspect`, and `public_api`; configured components add `api_layer`,
`llamaidx_registry`, `fleet_delegate`, and `capitol_control`. Ollama and custom
endpoints are offered at most 22 tools per request: 18 pinned ones (shell, SSH,
file and search tools, `web_fetch`, `delegate_task`, `conch_config`, ...) plus four picked
by relevance. On every provider, tool schemas are also held to about 35% of
the context budget: when the enabled tools would take more, a request carries
the pinned tools plus the most relevant others that fit, so a large MCP
catalog cannot crowd the conversation out of the context window.

Tool calls are canonicalized and schema-validated before hooks or execution.
Only native tool calls are executable; repeated identical call batches stop.

### Conversations, memory, and context

- Conversations persist across launches. `/new`, `/convos`, `/switch`,
  `/delete`, `/clear`, and `/search` manage them; `conch convos` and `/convos`
  open the [conversations page](#conversations-page), with tokens and
  estimated cost recorded per conversation. `/rename <title>` retitles the
  current one; `/export [path]` writes it as Markdown (credentials redacted,
  mode 0600; an existing file is never overwritten unless you add `--force`);
  `/retry` drops the last reply and sends your last message again, images
  included. `/fork` copies the current history; `/fork 3` branches after
  the third user prompt and its full tool exchanges. Neither changes the
  original or copies its spend or session memories. `/tree` shows ancestry;
  `/switch ID` resumes a branch. `/search --semantic QUERY` ranks visible
  conversation text locally, without system prompts or raw tool results.
  `/compact [focus]` summarizes older history
  now instead of waiting for the context to fill. Transcript files are
  owner-only (0600 in a 0700 directory), and credential-shaped spans in
  model and tool output are replaced with `[credential redacted]` before
  a transcript is written or indexed — the running session keeps the
  original; what the user typed is stored as typed.
- During a running chat, autosave errors (such as a full disk) warn instead of
  exiting. Unsaved messages stay in memory, and Conch tries saving again after
  the next turn. Keep the session open, fix the storage error, then send another
  message before quitting. `/new`, `/fork`, switching conversations, and
  installing an update require the current conversation to save successfully.
  Exiting with unsaved changes warns explicitly; those messages may be lost.
- Foreground chat and `conch "..."` tool turns have no default round limit.
  Conch automatically summarizes history from before your current request as
  it reaches roughly 70% of the context budget; the request and its tool
  exchanges stay verbatim. When a request still exceeds the budget, fallback
  compression caps and then drops the oldest material first (earlier turns,
  then the current turn's earliest tool exchanges) and never drops your
  latest message.
  `/rounds N` sets an explicit limit, and `/rounds 0` restores unlimited rounds.
  Cancellation, repeated-call protection, and optional token budgets still
  apply. Scheduled, remote, delegated, and evaluation work keeps its own
  finite budgets. Compression bounds context, not total API spend.
- `/new` also saves up to five recent file-tool references for the next
  conversation's first turn, synchronously and independently of summaries.
  This keeps generated files discoverable without retaining the old transcript
  or file contents. Conch is instructed to read those files before guessing
  about them. References are paths as supplied to the file tools, not proof
  that a write succeeded; relative paths still use the working directory.
  `/clear` removes this handoff as well as the current chat history.
- Images: drag a PNG, JPEG, GIF, or WebP into the terminal (or type its path)
  and it is attached to that message; `/image` attaches the clipboard image
  (`/image <path>` a file, `/image clear` drops pending ones) to your next
  message. Images over 3.75 MB or 8000 px are downscaled with `sips` on macOS
  and refused elsewhere. Images reach every API provider in its own format;
  subscription seats take text only, and an Ollama model without vision gets
  the text alone, with a warning either way.
- `/remember` immediately saves a personal memory. `save_memory` and session
  summaries stay with the conversation and directory. `/clear` or deletion
  removes that session's facts. `/fact` appends bounded, always-loaded facts
  to `~/.config/conch/facts.md`.
- `/memory add project test runner: pytest` previews a fact. Scopes are
  `session`, `project` (this directory), `personal` and `operational`
  (separate from chat recall). `/memory correct ID TEXT` and
  `/memory expire ID 7d` also require `/memory apply ID CODE`.
  Use `/memory review`, `/memory dismiss ID` or `/memory undo ID [CODE]`.
  `/memory list` shows sources, conflicts and expiry. `/memory list legacy`
  exposes unscoped old model notes for inspection only. `/memory search QUERY`
  is local; `/memory export [SCOPE]` prints JSON; `/memory delete ID` removes
  the fact and its review history.
- Automatic recall filters by scope and expiry before ranking, withholding
  conflicting `key: value` facts. It combines keyword matching with sparse
  embeddings learned from nearby words in the eligible text, without a
  model download or remote embedding service. Relevant facts go to the chat
  provider for that request, not into the saved prompt. A reply may quote them.
- On `/new` and exit, a `[Session summary]` memory is written only when the
  session had substance: at least `session_summary_min_turns` user turns
  (default 3) or any tool use. A summary near-identical to one already
  stored is not written again. `session_summary_min_turns=0` turns
  session summaries off.
- Searchable-memory writes and recall pass deterministic credential detection.
  Secret-bearing entries are rejected whole; legacy matches are withheld from
  recall. Standing facts (`/fact`) are not credential-scanned.
- Starting in a Git repository injects a bounded repository map unless
  `repo_map=false`, plus short coding guidance (search before changing, read
  before editing, minimal diffs, run the project's own tests and linters,
  report what was not verified, commit/push/PR only when asked).
- Project instructions are collected from every directory between the git
  root (or the current directory outside a repository) and the current
  directory, root first. In each directory the order is `CONCH.md`,
  `AGENTS.md`, `CLAUDE.md`, `.claude/CLAUDE.md`,
  `.github/copilot-instructions.md`, `.cursorrules`, then
  `.cursor/rules/*.mdc` rules marked `alwaysApply: true` (or without
  frontmatter). Symlinks and identical copies load once. The total is capped
  at 6,000 characters for small context windows, rising to 24,000 for
  200k-token models, with a note where text was cut. Files are read once per
  session so the prompt prefix stays cacheable; `/status` lists the loaded
  files. The nearest project `.conchrc` supplies configuration overrides.
- Inside a git checkout the status bar shows where you are: `🐙 owner/repo ⎇ branch`
  for a GitHub repository (with the branch's open PR number and `✓`/`✗`/`●` for its
  checks), `name ⎇ branch` otherwise; the startup banner repeats it. For GitHub,
  one background `gh api graphql` call at startup loads the description, default
  branch, latest release, the branch's pull request and checks (failing ones named),
  and the most recently updated open pull requests and issues. The snapshot
  joins the model's context before the first turn that finds it ready (it
  usually lands while you type); one-shot runs wait up to two seconds for it.
  It needs the `gh` CLI signed in (`gh auth login`); without it the banner says
  why and the model is told to use `gh`. `github_context = false` turns the
  fetch off.
- `conch_introspect` reports live capabilities, redacted effective config, and
  bounded views of Conch's own source; `docs <topic>` returns the README and
  `docs/` sections that explain a feature, and `settings` lists what Conch can
  change about itself.
- Ask Conch to change a setting and it does so through `conch_config`
  (`list_settings`, `set_setting`, `reset_setting`): token stats, notifications,
  git checkpoints, session summaries, fan-out and subagent models and limits, the
  side-task model, and more. Values are validated, saved to the config file, and
  applied to the running session where possible. Changes that let more run
  unattended (`permission_mode`, `local_only`, `allow_prefixes`,
  `web_fetch_allow_domains`, `detect_location`) and turning agent mode on show you
  a confirmation first; a session that cannot ask refuses them.

Conversation files use atomic writes. Corrupt files are salvaged when
possible, otherwise quarantined without blocking startup.

### Input and scheduling

- Multiline paste is one message, not one command per line.
- `/paste` reads literally until `.` or Ctrl+D.
- `/edit` composes in the configured editor.
- In the live composer, Alt+Enter inserts newlines; Enter sends the whole draft,
  or steers a running turn (see [Interactive terminal](#interactive-terminal)).
  Plain input retains fenced-block and backslash continuation handling.
- `/queue on` and `/queue off` control submission while the model is working.
- `/schedule 10m check disk usage`, `/tasks`, and `/cancel` manage recurring
  prompts.

### Hooks

`hook_pre_tool_use`, `hook_post_tool_use`, and `hook_on_turn_end` name scripts
that receive JSON on stdin. A nonzero pre-hook blocks the call; JSON output
from a pre-hook can rewrite arguments, which are schema-validated again. A
post-hook's output (first 4000 chars) is appended to the tool result the model
sees, labelled `[post_tool_use hook output]`, so a hook can report diagnostics. A hook
that crashes or times out is reported and the call proceeds, so treat hooks as
a convenience gate, not a security boundary.
