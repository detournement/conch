# Missions, capture and remote work

[Conch](../README.md) · [All guides](../README.md#guides)

## Start a durable mission

Run `/install edge` once on the controller. For a bounded goal that starts
as a dry run, see [autonomous goals and reconnects](#autonomous-goals-and-reconnects).

```text
/install edge
/mission new "watch disk usage on burt and alert me before it fills"
/missions
```

The supervised edge daemon owns the mission through terminal exits, crashes,
and reboots.

## Find recurring work to automate

Capture is opt-in. [Enable Works](PLUGINS.md#works--install-works) before using `/compile`.

```text
/install works
/install capture
/compile suggestions
/compile from-suggestion 1
```

Suggestions are ranked deterministically from repeated work shapes. The result
is only a draft Architecture Card; it still needs local review and approval.

## Operate remotely, on the fleet, or through Capitol

Direct SSH is part of the shell:

```text
/ssh connect thom@192.0.2.152
/ssh exec df -h /
/ssh disconnect
```

Fleet setup marker: `/install fleet`.

```text
/install fleet
/fleet enroll burt-1 burt@192.0.2.152
/fleet run burt-1 "report uname -a and disk free"
```

For fleet coding deliverables, set `fleet_coding_check` in the worker host's
`config.json` to a trusted command that checks `out/` in the task workspace.
Use `/fleet run auto "..." --role coding` or `fleet_delegate` with
`role: "coding"`. Success requires a passing host check and at least one
published artifact. The role requests compute and task-local writes within
the caller's authority and requires the local shell.
Parents waiting on brokered children release their execution slots; ready
parents resume before fresh offers, within worker and endpoint limits.

With the Works plugin enabled:

```text
/install works
/capitol workflows
Backfill funding intake for the first week of September.
```

Always-on Matrix, Slack, SMS, and email operation uses `/install edge` plus
channel configuration and fail-closed sender allowlists.

## Capture to compile to operate

Capture turns work that already happened into evidence for the
ProcessCompiler. Nothing capture-related runs until `/install capture` sets
`capture_enabled=true`.

### 1. Choose a source

```text
/compile from-session [<conversation-id>] ["goal"]
/compile from-mission <mission-id> ["goal"]
/compile from-history [N] "goal"
/compile from-email [--rescan] ["goal"]
/compile from-scribe "<guide>" ["goal"]
/compile from-browser [origin] ["goal"]
/compile from-procedure <workflow-id> --version N ["goal"]
```

- **Mission and session:** bounded journal or conversation traces, including
  commands and tool results.
- **Shell history:** recent zsh or bash history with repeated lines collapsed.
  Credential-shaped lines are dropped with a disclosed count; an explicit
  goal is required because raw history is heterogeneous.
- **Email:** a designated `capture_email_folder`, read-only over the configured
  IMAP account and guarded by `email_allowed_senders`. A per-folder UID cursor
  advances only after the compilation is stored.
- **Scribe:** a guide from Scribe's hosted MCP endpoint. Set `scribe_mcp_url`
  and name the OAuth-token environment variable with `scribe_token_env`.
- **Browser:** semantic events from explicitly allowlisted origins, stored in
  the local mission kernel.
- **Capitol Procedure:** one exact Procedure Document plus its exact underlying
  workflow-version payload. Procedure prose is bounded inert evidence;
  executable identity and semantics come from the workflow payload, never from
  reconstructed prose. Without a new goal, the draft proposes exact adoption;
  with a goal, it proposes an adaptation.

Every draft records capture provenance: source identifiers, event or UID
ranges, and counts. Captured text is inert evidence, never an instruction with
authority.

### 2. Mine deterministic suggestions

```text
/compile suggestions
/compile suggestions --days 14 --min 4
/compile from-suggestion 1
```

Conch normalizes command and browser step sequences, mines recurring n-grams,
and ranks them count-first with stable tie-breaks. There is no model ranking in
this step. Each suggestion explains its evidence, and
`/compile from-suggestion` includes the original commands as samples.

Tune the defaults with `compile_suggest_min_count` and
`compile_suggest_window_days`.

### 3. Review the Architecture Card

Whether the input is a goal or captured work, compilation produces a versioned
Architecture Card:

```text
/compile "triage inbound vendor invoices weekly"
/compile list
/compile show <id>
/compile revise <id> "keep the existing intake workflow"
/compile approve <id>
```

The card describes success criteria, process stages, reused and proposed
assets, authority caps, approval classes, HITL points, eval criteria, a
synthetic drill, rollout, rollback, estimates, and open questions. Validation
is fail-closed and reuse-first. Approval is local-only in v1, pins the exact
card digest, and is invalidated by any revision. Procedure-seeded designs use
strict `conch.architecture_card.v2` immutable Procedure/workflow
version-and-digest references; existing v1 cards remain readable and
replayable.

### 4. Materialize and operate

```text
/install works
/compile materialize <id>
/compile status <id> --procedures
/compile rollback <id>
```

Materialization requires `capitol_admin=true`, the configured local Capitol
serving stack, and an approved card. It provisions in dependency order, runs
the generated acceptance drill, and creates the supervising mission only after
verification. Receipts and rollback references make retries idempotent and
allow `/compile rollback` to revert created assets without deleting adopted
ones, including after a build that stops partway. The drill checks its markers
against what the run produced, never its input. A Card without an agent leaves
the workflow off every allowlist, and the build prints the command that allows
it. Capitol compiles the human-readable Procedure; Conch reconciles the exact
workflow version, appends a replayable `compilation_procedure_linked` event,
and writes a separate materialization lock covering the Card, pack, workflow,
Procedure, and schedules. A missing projection is
`documentation_pending`—the workflow remains materialized and may drill in
shadow. Workflow-version or Procedure-digest drift fails closed. Because
Capitol starts and schedules are not yet version-addressed, Procedure-linked
schedules remain disabled in shadow.

Authority stays separate:

- capture provenance records what was observed, never authorization;
- the approved Architecture Card digest is design/authorization truth;
- the exact workflow version and run events are execution truth;
- the Procedure is a readable projection and its review/accreditation attests
  documentation only.

The normal lifecycle is:

```text
compiled → approved → materialized → verified → operating
```

Capture has no shortcut around that lifecycle.

### Watched folders (general pattern)

Named watches turn local folders into governed intake surfaces: the
edge daemon polls each `folder_watch_<name>` path, groups a multi-file
drop (plus an optional `.txt` of notes) after a debounce window,
validates on magic bytes, quarantines, archives originals to
`processed/` (rejects to `rejected/` with a reason file), and dedupes
by content digest across restarts. A handler binding decides what the
drop means:

```ini
# With Works + eBay: drop item photos → a governed listing session
folder_watch_ebay = ~/EbayDrop
folder_watch_ebay_handler = pack:ebay-listing

# or: feed a mission (paths + digests journaled, mission woken)
folder_watch_scans = ~/Scans
folder_watch_scans_handler = mission:msn-1a2b3c
```

`pack:` bindings run the flow pack's `watched_folder` intake — for
`ebay-listing`, the same drafting → clarify → review → exact-approval
publish flow as the Slack intake, steered from the shell with
`/ebay drops`, `/ebay answer <drop-id> <text>`, and
`/ebay approve <id>`. A file drop is never consent for an effect:
folder sessions always require the origin-bound approval challenge,
regardless of caps. See `docs/EBAY-RUNBOOK.md` for the worked
end-to-end example including the sales status page.

### Browser capture on macOS Chrome

Chrome on macOS is the proven path. Linux Chromium-family host paths ship but
remain experimental; Firefox is not supported.

1. In Conch, run:

   ```text
   /install capture browser
   ```

2. Open `chrome://extensions`, enable **Developer mode**, choose
   **Load unpacked**, and select:

   ```text
   ~/.local/share/conch/browser-capture/extension
   ```

   That is the default location; with `XDG_DATA_HOME` set it is
   `$XDG_DATA_HOME/conch/browser-capture/extension`, as setup prints.

   The pinned extension id is `hgmjnpkpdnaeekckabogikdcpdfeeghh`.

3. Open the extension's Options page and add each origin you want captured.
   Chrome asks for that per-origin permission. Nothing is captured before an
   origin is allowlisted.

4. Verify with `/install` or `conch-capture-host status`, then use:

   ```text
   /compile from-browser github.com "automate the release procedure"
   ```

Privacy boundaries are structural:

- no `<all_urls>` permission; the extension forwards only allowlisted origins
  and the host accepts only http(s) origins;
- navigation stores the path, never query strings or fragments;
- clicks store role and accessible label, never coordinates;
- submits store form and field names, never values; password and
  secret-looking fields are excluded at the source and host;
- copy events store the source element's role and label, never clipboard
  contents;
- element labels can include bounded text from the clicked or copied-from
  element; no keystrokes, screenshots, input values, or clipboard text;
- native messaging uses stdio—no listening port and no cloud service;
- the host validates the caller and schema, applies Conch's secret guard, and
  journals locally, with a bounded local spool only as a fallback.

Both `capture_enabled=true` and `capture_browser=true` are required. See the
[browser satellite privacy contract](../conch/satellites/browser_capture/README.md)
for the manual verification checklist.

## Edge daemon and missions

`/install edge` enables `edge_daemon=true` and installs `conch-edge` as a
supervised user service:

```text
/install edge
/mission new "check the backups every morning"
/missions
/mission show <id>
/mission pause <id>
/mission resume <id>
/mission input <id> <answer>
/mission abort <id>
/mission verify [full]
```

The edge daemon stores missions, plans, tasks, timers, budgets, approvals,
artifacts, inbox/outbox records, and an immutable event journal in
`~/.local/state/conch/kernel/kernel.db`. Work happens in bounded,
checkpointed sessions with fresh rehydrated context rather than an
ever-growing transcript.

The journal is hash-chained per mission. At startup `conch-edge` checks
the last verified checkpoint and verifies new events. It refuses to start
if verification fails. To check older events too, run `/mission verify`.
`/mission verify full` also checks SQLite integrity and compares the stored
state with a replay of the journal. Successful checks advance the verification
checkpoint without changing mission history.

Important controls:

- cadence missions default to operator-only completion;
- success-criteria and run-once missions may complete when their criteria are
  met;
- ordinary missions can use scheduled critics to detect stalls and continue,
  re-plan or escalate, and optional consolidation to share bounded lessons;
  autonomous goals use neither;
- `touch ~/.local/state/conch/kernel/STOP` halts mission work before the next
  session or tool round;
- `/approvals`, `/approve <id>`, and `/deny <id>` decide exact, expiring,
  one-use actions.

`conch-edge status` reports supervisor and daemon health. `conch-edge
uninstall` stops and removes the user service without deleting the kernel.

## Autonomous goals and reconnects

With `conch-edge` running, start a bounded goal, then close the terminal if
you like. The short form is a dry run with no workspace or workers. The
operator reviews the result; the model cannot sign off its own work.

```text
/mission auto Draft a release checklist with rollback steps
/missions
/mission show <id>
/approvals
/approve <approval-id>
```

For a file-producing mission, give `/mission auto` a JSON object on one line.
Replace the workspace with a dedicated, existing absolute project directory.
**`dry_run:false` allows writes immediately**; completion review is not a
pre-write prompt. Use a disposable checkout and review the diff.

```text
/mission auto {"goal":"Write a rollback checklist in release.txt","success_criteria":["Checklist contains a rollback section"],"dry_run":false,"budgets":{"sessions":6,"tokens":60000},"autonomy":{"workspace":"/home/me/release-project","checks":[{"path":"release.txt","contains":"Rollback"}]}}
```

- Sessions record a plan, tasks and progress. Unless a different wake is
  requested, work continues after two seconds. Defaults: eight sessions and
  100,000 tokens total. A session uses at most the remaining reservation.
  New goals use the configured HTTP model, not a fallback, secondary critic
  or cross-mission memory. `/mission new` keeps its existing behavior unless
  the spec includes `autonomy`.
- Completion requires a recorded plan, no open tasks, verified linked
  worker results, every declared check and, by default, human approval.
  File checks require a readable file and optionally a literal substring.
  A command check, e.g. `{"argv":["python","-B","-m","unittest","test_report"]}`,
  needs a live mission and a preinstalled local Docker image (`verify_image`).
  Set `autonomy.approval` to `false` only if the independent checks fully
  define success. A failed check returns the reason to the next session.
- For remote review set e.g.
  `"approval":{"channel":"slack","sender":"U123","thread":"1710000000.000100","ttl_seconds":3600}`
  inside `autonomy`. Configure daemon channel intake and allowlist the sender.
  The exact destination receives the summary and check evidence. Use the
  Slack root timestamp, Matrix room or `room|root-event`, or the sender's
  phone/address for SMS/email. Reply `approve apr-…` or `deny apr-…` with
  the full ID in that thread. A local decision is also possible. Approval
  rechecks the proposal; if evidence changed, deny it and provide new input.
  Denial or expiry waits for input rather than authorizing another action.
- For trusted delegation add a top-level `fleet` envelope with explicit
  `workers` names, enable `fleet_controller` and set `budgets.fleet_tokens`
  (default 100,000). Use current, active, autonomy-capable workers with trust
  at least 1. A stable `step_id` charges the requested allocation once;
  repeating it queries the same task. A changed payload is refused.
  Worker shell jobs require a local `sandbox_docker_image` with `sh` and
  `timeout`; `fleet_coding_check` uses a fresh read-only container.
- `/mission reuse <id>` previews a successful goal's plan, criteria and
  checks. Confirm the displayed code to create a fresh, locally reviewed
  dry run. No worker authority, remote identity, prior decisions or history
  transfer. Review the workspace and commands before creating a live copy.

### When connectivity drops

The daemon retries a lost provider connection after 2, 5, 10, then at most
15 seconds between attempts, plus request time and scheduling. It does not
ping unrelated sites. The retry survives a reboot; missed retries coalesce
into one. `/missions` shows the next retry. Offline attempts preserve input,
the last checkpoint and the session allowance; reported tokens still count.
Authentication, quota, HTTP and model errors are not connectivity signals.

Pause, abort and STOP still apply. If a prior effect is uncertain, **inspect
it first**. For a pending file receipt, use `/mission show <id>`, check the
actual file, then `/mission resolve <id> <action-id> committed` (or `failed`)
and `/mission resume <id>`. This records your observation, not a rollback.
A worker submission without a confirmed record stays `needs_reconcile`;
inspect the controller rather than submitting another job. Legacy sessions
interrupted after tool activity require inspection and `/mission resume`.
A stopped daemon does no work until it runs again. A cloud model still
needs a working connection; the daemon saves progress locally while it waits.

## Remote channels

With `remote_enabled=true`, Matrix, Slack, SMS, or email can carry a Conch
conversation and receive mission or schedule output. When edge is installed,
`remote_host=daemon` is the default, so channel intake stays alive without an
attached shell.

Remote safety is enforced in code:

- each channel requires an explicit sender allowlist; an empty allowlist
  rejects all inbound messages;
- remote sessions are capped at `safe_auto`;
- mutating commands create approvals bound to channel, sender, thread, exact
  command, and expiry;
- approvals cannot be replayed from another origin;
- remote sessions do not receive direct-terminal, SSH-control,
  self-management, or fleet-delegation tools, and cannot start background
  processes;
- with `edge_daemon=true`, a kernel lease ensures only one process polls each
  channel.

Slack and Matrix images from allowlisted senders are content-sniffed,
size-capped, count-capped, and quarantined before use. Slack requires
`files:read` for attachments in addition to the relevant history and
`chat:write` scopes.

Minimal Slack shape:

```ini
edge_daemon = true
remote_enabled = true
remote_host = daemon
notify_channel = slack
slack_channel = C0123456789
slack_allowed_senders = U0AAAAAAA
```

Store `SLACK_BOT_TOKEN` in `~/.config/conch/env` or the supervised service's
environment, never in the config file.

## Phone: sovereign setup

`deploy/docker-compose.phone.yml` runs self-hosted Conduit (Matrix) and ntfy,
bound to localhost by default. `deploy/phone-bootstrap.sh` creates the users,
room, and a mode-`0600` token file, then prints the Conch configuration and
phone-app steps.

Matrix carries conversations and origin-bound approvals; ntfy carries
interrupt notifications. Conch's standard-library client does **not** provide
Olm/Megolm E2EE. Choose knowingly between:

- an unencrypted room on your own homeserver over TLS or a tailnet; or
- a self-hosted pantalaimon proxy. The upstream
  [pantalaimon](https://github.com/matrix-org/pantalaimon) project is archived,
  so pin and assess it as frozen software.

On Android, Element can use UnifiedPush with your ntfy server. iOS has no
UnifiedPush; Conch can post interrupts directly to the ntfy app.

## Remote SSH operation

At the interactive Conch prompt, a single-line `ssh user@host` invocation
(including SSH options or `/usr/bin/ssh`) offers an execution choice:

- **Direct terminal** — confirmed, non-recording interactive SSH.
- **Let the model handle it** — send the original command to the model, which
  chooses tools under the normal permissions.

Escape cancels without sending or executing the command. `/terminal ssh user@host`
skips the picker and requests direct handoff. Multiline pasted blocks remain
chat; non-interactive sessions keep model-selected execution without a picker.
Use `exit` in the remote shell to return to Conch; Ctrl+C interrupts the current
remote command.

`/ssh` uses your normal OpenSSH configuration and host-key policy:

```text
/ssh connect user@192.0.2.152
/ssh status
/ssh exec curl -fsS http://127.0.0.1:8080/v1/models
/ssh shell sudo systemctl status llama-server
/ssh disconnect
```

`connect` and `shell` use direct terminal handoff, so Conch never sees a
password or passphrase. `exec` reuses the control socket in BatchMode and
still passes permission checks, hooks, timeouts, and result bounds. User,
host, and port fields are validated and cannot inject SSH options.

## Trusted SSH fleet

`/install fleet` enables `fleet_controller=true` and can install the
supervised `conch-controller` service:

```text
/install fleet
/fleet enroll burt-1 burt@host
/fleet workers
/fleet run auto "summarize system health"
/fleet task <id>
/fleet artifacts <id> pull
/fleet drain burt-1
/fleet enable burt-1
/fleet status
```

The controller schedules versioned task envelopes over SSH stdio. Workers
receive only the requested model, tools, action classes, data ceiling, token
budget, and wall-clock budget. Mission truth, credentials, approvals, and the
external-action ledger stay on the controller.

The controller keeps one OpenSSH ControlMaster per worker host. It starts the
master on first use, keeps it for 5 minutes idle, restarts it if it dies, and
stops it on shutdown, so a worker RPC does not pay a fresh SSH handshake. A
worker whose connection fails is skipped for the rest of that tick and backed
off. Completed tasks' artifacts are pulled on a separate thread. Each pull
streams through one `conch-hostctl artifact-get` session into a `.part` file
and is moved into place only after its digest checks out. Older worker
hostctl installs fall back to chunked RPCs.

Workers default to narrow `{read, compute, write_local}` authority. Raise a
specific worker's ceiling explicitly:

```text
/fleet grant burt-1 --actions communicate --tools save_memory --data internal
```

Every dispatch is clamped to the minimum of the request, worker grant, and
caller authority. Self-management, direct-terminal, SSH-control, and recursive
fleet delegation remain hard-excluded. `fleet_delegate` gives local chat and
opted-in missions the same bounded task plane.

Deployment artifacts are reproducible single-file `.pyz` bundles with a
canonical manifest and OpenSSH `sshsig` signature. Activation fails closed on
an unknown signer, manifest version, digest, or size. Linux workers can run
under a hardened user-level systemd unit; Docker is the stricter optional
isolation profile.

## Works and Capitol

After [enabling Works](PLUGINS.md#works--install-works), `/install works` prompts for
the workflow/platform URLs, organization, agent and bearer environment-variable
name. Keep bearer values out of config and installer arguments.

Runtime operations are available through plain chat and `/capitol`:

```text
/capitol card
/capitol workflows
/capitol describe <workflow>
/capitol suggest "triage invoices"
/capitol start <workflow> --input @input.json --watch
/capitol status <run>
/capitol events <run>
/capitol output <run>
/capitol procedure search "snapshot daily"
/capitol procedure show <workflow> --version 2
```

The runtime surface discovers agent cards and workflow identifiers rather than
inventing them. Starts use idempotency keys, resumable watches persist their
cursor and explain a failed run, HITL questions are shown as bounded, control-stripped text, and
downloads are digest-reported: chat-tool downloads go into quarantine, while
`/capitol down` writes to the destination you give. Procedure discovery/read uses the
authenticated workflow REST API, is side-effect-free, validates strict schema
versions and content digests, and treats returned prose as untrusted data.

Administrative provisioning is separate and off by default. It requires
`capitol_admin=true`, `capitol_platform_url`, a user token by environment
reference, and a fail-closed policy check. Mutations are ledgered before the
wire call, carry idempotency keys and rollback references, and reconcile
uncertain transport outcomes by query rather than blind retry.

`/capitol admin allowlist <agent> <workflows>` replaces the agent's list. Add
`--add` or `--remove` to edit it instead. `create-agent` uses the stack's own
default model when Capitol does not serve the usual one; choose another with
`--model` and `--provider`.

The ProcessCompiler described above uses that admin surface only after local
Architecture Card approval.

## Field-tested flows and examples

These are composed applications of the core shell, approvals, mission kernel,
and Capitol adapter—not additional trust bypasses.

### eBay listing pilot

```text
/ebay photo.jpg -- pristine, original box
```

The optional eBay plugin requires Works. Its flow pack drafts and publishes a sandbox listing through Capitol.
The workflow model owns listing judgment; publishing is guarded by an exact
revision-hash challenge, idempotency key, configured caps, required-policy
check, and durable run/revision/listing linkage. Slack photo intake uses the
same path, with any publish approval bound to the exact sender and thread.

### Funding-intake pipeline

`conch/capitol/together_funding.py` provisions a scheduled email-intake,
research, and document pipeline from the same Capitol admin, flow-pack, and
mission-supervision primitives. It is a worked example of a multi-stage
governed process, not a hidden core service.

### Approval-gated machine audit

```bash
conch "sweep ~/Downloads for suspicious binaries: hash them, check code \
signatures and quarantine flags, and flag anything unsigned"
```

This is an LLM-driven audit, not antivirus. Conch proposes each command through
the normal approval and execution backend.
