# Skills, subagents and persistent teams

[Conch](../README.md) · [All guides](../README.md#guides)

## Subagent panel

`/agents` (or `/subagents`) shows how Conch delegates work and lets you tune it:

- **Settings:** the fan-out worker model (`fanout_model`, or `a` for auto), how many
  workers run at once (`fanout_concurrency`), the `delegate_task` model
  (`subagent_model`), each subagent's tool-round budget (`subagent_rounds`), and the
  side-task model. Enter edits a number or opens the model picker for a model; Del
  resets to the default. Changes are validated and saved like `set_setting`.
- **Skill subagents:** every skill a `delegate_task` call can scope to, with its
  model preference, tools, and rounds.
- **Jobs:** Tab to the worker list. Use `/agents j2` to go directly to a job.
  Enter shows live state, dependencies, ownership and checks; `J` toggles
  the raw receipt. Workers can have short names; IDs still identify jobs.
  `d` shows the diff,
  `m` sends guidance, `c` cancels one worker, `r` retries, `u` resumes with
  prior results and `x` stops all workers. Controls work between turns too.
- **Activity:** live delegation and the last 30 completed previews. Interactive
  sessions keep redacted previews in `$XDG_STATE_HOME/conch/agents/activity.json`
  (default `~/.local/state/conch/agents/activity.json`). The separate
  [team board](#persistent-teams) keeps recoverable job receipts,
  not running processes or permission grants.

It opens during a turn too, so you can watch workers run; setting changes apply to
the next subagent call.

## Skills, delegation, and custom commands

Skills are Markdown procedures provided by enabled plugins or
stored under `~/.config/conch/skills/`; a user skill overrides a shipped one of
the same name. Skills can scope tools, model, and round budget:

```text
/skills
/skill <name> [task]
```

A skill's `rounds:` budget can raise a finite round limit whether you load it
with `/skill` or the model loads it mid-turn (`skill_manage use`). The session
keeps that raised limit; an unlimited session stays unlimited. An explicit
`/rounds` change replaces the limit and clears the previous skill's request.

The model can delegate a bounded subtask into a fresh context with
`delegate_task`; recursive delegation and self-management tools are excluded.
`delegate_task` with `mode: "explore"` (and `fan_out` tasks with
`mode: "explore"`) runs a read-only explore agent for broad codebase
searches: it is offered only `read_file`, `grep`, `glob`, a read-only
`local_shell` (plain `ls`/`cat`/`rg`/`git log`-style commands; no pipes,
redirects, environment dumps, credential paths or home-wide searches) and
`web_fetch` under the session's own rule (a fetch that would ask is refused
instead), plus the repository map, and
returns a findings report. Writes and mutating commands are refused by the
tool set and wrapper clients whatever the model asks or the session's mode
is, so an explore agent never asks for approval, even in `prompt_all`.
Markdown files in `~/.config/conch/commands/` become custom slash commands,
with `$ARGUMENTS` interpolation.

`/agents` (or `/subagents`) opens the [subagent panel](#subagent-panel) for
these settings, the skill subagents, and live worker activity.

### Fan-out

With `fan_out` the model runs up to 8 independent subtasks in parallel, each in
a fresh worker process with a clean context, and gets one summary back per
task. It suits work that splits cleanly: searching several areas, reading
several files, comparing options.

`fan_out` waits by default. `action: "spawn"` returns job IDs immediately
and defaults to read-only `explore`. `depends_on` lists IDs from previous
calls: dependents receive summaries, not another job's unmerged edits.
Failed prerequisites block their dependents without occupying worker slots.
Use `list`, `status`, `inspect`, `diff`, `send`, `cancel`, `retry`, `resume`,
or `wait` (`ids`, optional `first` and timeout in seconds). Guidance is
queued for the next safe boundary; inspect `received` to check delivery.
Retry and resume create new IDs. A resume also carries prior guidance,
evidence and the previous unintegrated patch. Legacy `general` workers are
for synchronous calls and can share your checkout; use `coding` for edits.

For isolated implementation, start in a Git checkout, enable `accept_edits`
or agent mode, and configure a trusted `fanout_check` in your user config.
Example tool arguments:

```json
{"action":"spawn","mode":"coding","tasks":[
  {"task":"Fix parsing and add a regression","files":["parser.py","tests/test_parser.py"]},
  {"task":"Fix rendering","files":["render.py"]}
]}
```

Workers start from committed HEAD in separate disposable clones. They can
edit only their declared repository-relative files or directories; no worker
shell is offered in coding mode. The supervisor collects the actual diff,
changed paths, check output and exit status. No changes or missing checks
block verification. Inspect the receipts and diffs, then explicitly request
`{"action":"integrate","ids":["j1","j2"]}`. Conch rechecks the combined
patch on current HEAD and refuses conflicts, overlapping paths or dirty
targets. Application is unstaged and uses the normal edit and undo controls.
Unrelated local changes are **not** part of verification. Git isolation is
not a security sandbox: checks can execute generated code with your account's
authority. Coding jobs refuse to bypass a configured shell sandbox.

## Persistent teams

```text
/agents profile scout {"instructions":"Trace callers","result_schema":{"paths":"string[]"}}
/agents spawn {"task":"Find callers of parse_header","specialist":"scout"}
/agents send j1 Include tests
/agents pause j1
/agents resume j1
/agents inspect j1
```

Use `/agents help` for the full grammar. Profiles can set `mode` (`explore`
or `coding`), effort and required result fields (`string`, `integer`, `number`,
`boolean`, or arrays such as `string[]`). Inspect `data` for validated
results. Live peers can use `message_worker`; pause is cooperative.
`/agents reassign j1 NAME` restarts private work, discarding unverified edits.

Use `patch_from: ["j1"]` on a coding task to consume an explicit verified
patch instead of just a summary. `/agents review j1` starts an independent
read-only review. `/agents resolve j1,j2` proposes a separate verified
resolution, never an implicit merge. Inspect it and explicitly integrate
the replacement. For dependency chains include all prerequisites in
`/agents integrate j1,j2`. Dirty targets, rejected or obsolete inputs, and
failed checks block application.

Resume the same conversation in the same directory to recover profiles and
receipts from `$XDG_STATE_HOME/conch/teams` (one writer, up to 64 profiles
and 64 jobs). Oversized or credential-like jobs are withheld. Interrupted
work never silently restarts; resume or retry with current permissions.
General workers require a new approved fan-out. Clearing or deleting the
conversation removes its team state.

The session's model stays your default. `fanout_model` chooses what workers
use:

| `fanout_model` | Workers use |
| --- | --- |
| unset | `subagent_model`, or the session's model if that is unset |
| `default` | The session's model |
| `<model>` or `<provider>/<model>` | That model, checked before it is saved |
| `auto` | A model chosen per task from what is usable right now |

`/fanout` shows the current setting, the models available now with their tier,
and what `auto` would pick; `/fanout auto`, `/fanout default`, or
`/fanout <provider/model>` sets and saves it.

`auto` matches each task's effort (`light`, `standard`, `heavy`, set by the
model or inferred from the task) to a model tier, preferring the session's own
provider. Tiers come from seat aliases, the catalog's price bands, and the
parameter count in a local model's name. It only considers models that cost no
more to reach than the session's own: a local session stays local, a
subscription seat never moves work to API billing, and `local_only` keeps
everything local. Other providers appear only when already usable: a key in the
environment, a signed-in seat, a reachable local server. An explicit
`fanout_model` is your own choice and is not limited this way.

With `fanout_adaptive=true` (default), `auto` learns from at least three
outcomes per route, mode and effort. Within the selected tier it weighs
reliability, elapsed time and estimated cost. Only verified coding changes
count as successes. The local `worker-outcomes.sqlite3` in Conch's state
directory stores hashed model/endpoint identifiers and aggregate counters,
not task text. Explicit routes never move. `fanout_warm_workers=true` opts
into preloaded interpreters on supported Unix hosts; each task still runs in
a fresh child with its own process group. The default is a cold start.

A key that is set is treated as usable without being tested first. If an
auto-chosen model then fails, that task is retried once on the session's model
and its result says so (not after a timeout or cancellation, or when it already
ran on the session's model). An explicit `fanout_model` that is unusable before
dispatch falls back with a warning; once dispatched, its failures are reported,
never swapped.

Workers never exceed the session's authority and cannot ask you anything:

- In the default ask-first mode Conch asks once before a fan-out starts.
  Workers then run read-only commands (`ls`, `cat`, `grep`, ...) and the
  session's allowed command prefixes without asking, and refuse everything
  else, reporting what they could not do.
- In `safe_auto`, `accept_edits` and agent mode workers follow the same mode
  without a prompt. Destructive commands are always refused.
- A fan-out made only of explore tasks (`mode: "explore"` on the call or on
  every task) starts without the ask-first question: explore workers are
  read-only, so several can search in parallel safely.
- Workers get the session's active built-in tools, minus self-management,
  memory writes, recursion, the terminal handoff and SSH. MCP tools are not
  loaded in workers. A sandboxed session withholds the shell from workers.

Workers on a local model server run one at a time unless you set
`fanout_concurrency`. Ctrl+C stops every worker. Worker tokens are added to
the session's cost under the model that produced them.

For copyable endpoint, registry, and local-delegation examples, see
[Local models and optional subagents](LOCAL-SUBAGENTS.md). That guide
separates Conch's `delegate_task` skills from OMP's named coding-assistant agents;
their configuration files are not interchangeable.
