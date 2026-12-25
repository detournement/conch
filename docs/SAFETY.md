# Execution and safety

[Conch](../README.md) · [All guides](../README.md#guides)

## Autonomous missions

`/mission auto` does not inherit interactive shell permissions. It offers
mission control, explicitly scoped workspace files and, only when granted,
trusted fleet delegation. No MCP, host shell, CLI model, implicit fallback,
project callbacks or unrestricted subagents. A configured pre-tool shell
veto prevents the session from running. Use a dedicated workspace: readable
files can be sent to the configured model. Hidden files, sensitive paths,
links and non-regular files are refused. Existing files must be read before
replacement; the size limit is 256 KiB per UTF-8 file.

Dry runs still use inference and persist mission state, but cannot edit
files, submit workers or run commands. Live missions may change files
without another prompt. Operator-defined command checks see a filtered,
read-only snapshot inside Docker without network access, never a host
fallback. Choose trusted images and tests. Review is for **completion**,
not a grant to run commands. Pausing or aborting prevents further work at
safe boundaries; neither undoes a committed edit nor recalls an already
submitted job. See [recovery and review](AUTOMATION.md#autonomous-goals-and-reconnects).

## Approval modes

`permission_mode` controls whether a proposed shell command runs:

- `prompt_all` — default; every command asks;
- `safe_auto` — read-only commands auto-run, mutating commands ask;
- `accept_edits` — `safe_auto`, plus `edit_file`/`write_file` changes inside
  the repository (the git root, or the working directory outside a repo)
  apply without asking; the diff is still shown. Edits outside it, through a
  symlink that resolves outside it, under `.git/`, and to credential or
  system paths (`.env`, `.conchrc`, keys, `/etc`, ...) still ask, and the
  read-before-edit rule still applies. Non-read-only shell commands ask;
- `yolo` — commands auto-run, also toggled for a session with `/agent` or
  `/yolo`.

`/permissions` shows the session's mode; `/permissions <mode>` switches it
for the session (and turns agent mode off), and the status bar names it.
`permission_mode` in your user config sets the default; a project `.conchrc`
cannot set it.

Destructive commands still require confirmation in agent/yolo mode and are
refused in non-interactive runs: `rm`, `dd`, `mkfs`, `find … -delete`,
`curl|sh` / `wget|sh`, `git push --force` / `+refspec` / `--delete`,
`git reset --hard`, `git branch -D`, `git stash drop`, `rsync --delete`,
`docker … prune`, `kubectl delete`, `terraform destroy`, `crontab -r`,
`DELETE FROM` / `TRUNCATE` / `DROP`, `chmod 000`, `shutil.rmtree(`, and
`> file` when `file` already exists with content (`>>`, `> /dev/null`,
`2>&1`, and redirects into new files are ordinary). The list is a
heuristic, not a sandbox.

At the prompt, Enter or `y` approves once, `n` declines with optional
feedback, `e` edits a command, `p` previews the full redacted file diff,
and `?` shows the choices. When offered,
`t` allows that exact command in that directory or edits to that file for
the current task. A new foreground turn clears task grants. `r` (`a` for
shell commands also works) allows a constrained family such as `git status`
in this repository for the session. For file edits, `d` grants a directory
and `a` grants ordinary repository edits for this session. These answers
do not write grants to disk. Ctrl+C or closed stdin declines.

File edits, `web_fetch`, risky `conch_config` changes, and `fan_out` have their
own approval rules, described with the [tools](SHELL.md#tools-and-integrations), the
[self-settings](SHELL.md#conversations-memory-and-context), and [fan-out](TEAMS.md#fan-out). A
session that cannot ask refuses anything that needs a yes.

## Non-interactive runs

A session that cannot answer an approval prompt never gets one. Pass
`conch --non-interactive …`, or let conch detect it: when stdin is not a
terminal (a pipe, a redirect, `< /dev/null`, cron) the session is
non-interactive automatically. The two signals are OR'd — either one makes
the session non-interactive, and there is no flag to force prompting back on.
In that mode commands that would need a y/n answer are refused (the model
sees "cannot prompt" / "Refused: destructive commands require interactive
confirmation") and the first-run wizard is skipped. Commands that need no
approval — agent mode, `allow_prefixes`, `safe_auto` read-only commands —
still run; destructive commands are refused regardless.

The startup model check follows the same rule: a non-interactive run never
asks which model to use. If the configured model fails its probe, the
pre-approved `fallback_models` list is tried in order (the entry in use is
announced on stderr); with no list, or no working entry, the run fails closed
with exit status 69 and a message naming the problem and the alternatives that
answered. This applies to `conch-ask` too. `conch-edge` never prompts or
exits on a failed probe: it records the error and parks the session.
[Autonomous missions](#autonomous-missions) never switch providers on failure.

Before the probe, chat startup checks that an API-key provider's key is set; a
missing key exits with status 2 without trying `fallback_models`.

## Sandboxed execution

```text
/sandbox docker
/sandbox docker python:3.13-slim
/sandbox e2b
/sandbox off
```

- **Docker** creates one ephemeral local container per session. The current
  directory is mounted at `/workspace` with `rw` access by default; set
  `sandbox_docker_mount=ro` or `none` for a stricter boundary. The default
  image is `python:3.12-slim`.
- **E2B** creates a clean cloud sandbox. It requires an API key in the
  environment variable named by `e2b_api_key_env` (default `E2B_API_KEY`).
  It does not receive local files; clone or upload what it needs inside the
  sandbox.
- **Off** returns command execution to the local machine.

The host environment is not forwarded to either backend. Approval rules,
allowlists, destructive-command checks, and lifecycle hooks still decide
*whether* a command runs; the backend decides only *where* it runs.

Set a startup default with `exec_backend=local`, `docker`, or `e2b`.

The backend applies to `local_shell` only. File tools and terminal handoffs
still act on the host; a sandbox does not isolate them.

For local interactive work, `local_shell` accepts `interpreter="python"` or
`"javascript"` and source in `command`. Variables persist between cells in
the same conversation. Each cell requires explicit confirmation, including
in agent mode. These are **full host access**, not sandboxes. A configured
sandbox, remote channel, background job or delegated agent cannot run them.
Use `reset=true` with an empty `command` to clear state. Timeouts (default
60 seconds, maximum 300), directory changes and conversation switches discard
the affected state. JavaScript requires Node. Cells in one workspace serialize;
independent workspaces can run concurrently.

## Automatic Git checkpoints

Inside a Git repository, checkpoints are on by default. A turn that runs a
shell command, a terminal handoff, or an approved file edit or write snapshots
the worktree twice through a temporary index under `refs/conch/checkpoints/*`:
a `before` snapshot right before its first change, and an `after` snapshot at the end of the
turn when the worktree changed. Neither alters your branch, real index,
stash, or history.

Checkpoints are best-effort: Git or temporary-index failures, including a full
disk, skip the snapshot rather than end the chat.

```text
/checkpoint list
/checkpoint diff <number>
/checkpoint restore <number>
/undo
/checkpoint off
```

`/undo` reverts the last turn that ran commands: it restores that turn's
`before` snapshot (after confirmation, and after checkpointing the current
state so nothing is lost). Running it again reports that there is nothing
further to undo; use `/checkpoint list` and `/checkpoint restore <number>`
to go further back or to return to an `after` state. Turns whose only
changes came through MCP tools get an `after` snapshot but no `before`
one, so for those use `/checkpoint restore`.
A restore overwrites the files recorded in the snapshot; files created after it
(including by the turn being undone) are left in place.

New gitignored files and secret-shaped paths such as `.env`, private keys, and
credential files are not added to snapshots, but files already committed in
`HEAD` stay in them: checkpoints do not remove committed secrets. The default retention is 20 snapshots
(`git_checkpoint_limit`) — about ten command-running turns, since each
records a before/after pair.

## Background processes

For dev servers, file watchers, and builds or test runs longer than about a
minute, the model calls `local_shell` with `background: true`. The command goes
through the same approval as a foreground run (prompts, permission modes,
allowlists, the destructive-command check), then starts detached in its own
process group and returns at once with an id (`p1`, `p2`, ...) and its first
second or so of output. Three tools follow it up:

- `process_output(id, since?, wait?)` returns output since the last read, with
  the same terminal-control stripping and result budget as foreground output
  plus credential redaction, and the status (running, or exit code) and
  elapsed time. `wait` blocks up to that many seconds for the process to exit.
- `process_kill(id)` sends SIGTERM to the whole process group, then SIGKILL
  after a three-second grace period.
- `process_list` lists the session's background processes.

Each process keeps its latest ~1M characters of output; older output is dropped
and reported as such. At most 8 run at once per session. All of them are stopped
when the session ends (and at interpreter exit). `/ps` lists them, `/ps kill
<id|all>` stops them, and `/status` shows a count. Once one starts, the three
process tools are pinned for the session, so local models with a small tool
budget keep them.

Delegated subagents share the parent session's processes. Fan-out workers,
remote channel sessions, and sessions using a `docker` or `e2b` sandbox backend
refuse background runs, because nobody could watch or stop what they leave
running.

## Credentials and terminal handoff

`local_shell` captures stdout/stderr; the live editor shows its result after
completion. It is not a screen for animations or full-screen programs, and
`/verbose on` only expands the captured result.

Use `interactive_terminal` (the model tool) or `/terminal <command>` for
animations, cursor-updating displays, editors/TUIs, and programs needing `sudo`,
`getpass`, SSH key passphrases, or other private input:

```text
/terminal sudo -k systemctl status my-service
/terminal python3 animation.py
```

After local confirmation, the child owns the real terminal. Conch does not
read, capture, log, or return the handoff's input or output. Never place a
credential in a chat message, command argument, slash command, or insecure
forwarder such as `sudo -S` or `sshpass`.

The live editor is suspended before a credential handoff. Conch discards any
queued messages and unfinished draft, with a notice, so previously typed input
cannot become credentials or leak into the conversation after the program exits.

During a handoff the composer and steering shortcuts are suspended: keyboard
input belongs to the child program. Finish it or press Ctrl+C to return to
Conch. A successful exit reports that the process finished, not proof of what
was displayed on screen.
