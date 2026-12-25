# Installation, updates and provider setup

[Conch](../README.md) · [All guides](../README.md#guides)

## Install and first run

### Website installer

```bash
# Install or upgrade
curl -fsSL https://conch-site-gamma.vercel.app/install | sh

# Uninstall the programs; configuration is retained
curl -fsSL https://conch-site-gamma.vercel.app/install | sh -s -- --uninstall
```

The installer:

- requires Python 3.9 or newer;
- prefers `uv`, then `pipx`, then a private venv;
- places commands on the zsh, bash, or POSIX-shell path without `sudo`;
- keeps using the original managed install method on upgrades;
- shows an existing launcher and asks `[y/N]` on `/dev/tty` before downloads
  or installation changes;
- updates official checkouts tracking the selected `edge`/`main` upstream in
  place, including older versions without the `update` command;
- offers a separate, consented managed-install migration for experimental
  branches, forks, and different release lines; the checkout and local work
  stay untouched rather than merging unrelated branches;
- installs from the GitHub `edge` branch tarball by default;
- repairs recognized stale Conch aliases and PATH entries in zsh, bash, and
  fish startup files, including literal sourced files and `ZDOTDIR`, with
  private backups. Credentials, unrelated shell settings, and source helpers
  are preserved. Ambiguous functions, activated environments, and protected
  files are reported rather than silently called fixed;
- verifies the configured model, not just the presence of keys. Interactive
  failures reopen seat-first setup on the controlling terminal; headless
  installs report unverified access and tell you to run `conch setup`.

For a read-only launcher inventory, run the installer with `--check`.
Existing shells retain aliases and command hashes: use the printed absolute
launcher immediately, then open a new terminal for the repaired startup files.

`conch-shell` v1.6.0 is on [GitHub](https://github.com/detournement/conch/releases/tag/v1.6.0), not PyPI.
Releases include a source distribution, wheel, and SHA-256 sidecars. The
website installer follows `edge` by default. Pin stable on `sh`, not `curl`:

```sh
curl -fsSL https://conch-site-gamma.vercel.app/install | CONCH_INSTALL_REF=v1.6.0 sh
```

### Updating

After upgrading, verify `conch --version` and `conch-ask --version`. Restart
running Edge and Fleet services and upgrade workers before using
[autonomous missions](AUTOMATION.md#autonomous-goals-and-reconnects).
If rolling back to a version before 1.6, stop Edge first and do not run the
older daemon against active autonomous missions: it lacks their tool limits
and completion checks. Rolling back the program does not undo file edits.

The interactive composer checks for updates once at startup in the background,
without delaying input. An available update stays visible with **Option+U**
on macOS or **Alt+U** on Linux (or press Esc, then `u`).
The shortcut requires an idle session with no draft, pending messages, or
unsent image attachments. It saves the conversation, closes the session,
runs the existing updater, and restarts with the same Python installation
and the exact saved conversation. Failed updates do not restart; the saved
conversation remains available after fixing the reported problem.

Automatic checks follow a checkout's configured upstream or an installed Git
source's moving branch. Official `edge`/`main` downloads compare their published
version with the running version. Pinned, unsupported, and unreachable sources
stay quiet; no packages or checkout files change until you request an update.
One-shot commands and non-interactive sessions do not run the background check.

```bash
conch update --check     # inspect this install and access; look up upstream without fetching
conch update             # fast-forward, or merge divergent checkout history
conch update --rebase    # explicitly rebase local commits instead
conch update --rollback  # restore the previous installation without downloading
```

The updater targets the Conch installation you ran, not the repository in your
current directory. A source checkout follows its existing branch/upstream,
preserves staged, unstaged, and untracked work, and refreshes its editable
installation and dependencies. Detached HEAD, unfinished Git operations, and
unsafe file collisions are refused. Git integration runs in a temporary
worktree. A failed install rolls back the checkout; recovery stops rather
than overwriting later edits. No push is performed.

The checkout installer and self-updater stage a separate environment, check
dependencies, imports and both command versions, then swap it into place.
They require a user-owned virtual environment and a filesystem supporting
atomic directory exchange on macOS or Linux. Shared Python, `--user` and
custom-prefix installs need their original installer. Official `edge` and
`main` archives resolve to a commit; official release downloads require
the published SHA-256. The separate website bootstrap and commands run
directly through package managers do not provide these rollback guarantees.

**If the new command won't start**, run the absolute `python3 -I .../rollback.py`
command printed before activation. It uses only Python's standard library
and, for a checkout, Git. Use the environment rollback command for a paired
update; use the checkout-only command if interrupted before environment
activation. Keep the recovery directory until the new install is working.
Rerunning recovery is safe. Restart any running Conch processes afterward.

Inside chat, `/update` takes the same options. `/update --check` and
`/update --help` keep chat open; an actual update saves the conversation,
closes the session, and then runs the updater. Restart `conch` afterward;
other running Conch processes and services must also be restarted.

### From source

```bash
git clone https://github.com/detournement/conch.git
cd conch
./install.sh --check  # optional read-only preflight
./install.sh
```

The source installer creates or updates `.venv`, installs dependencies and
wires the shell integration. `bin/conch`, `bin/conch-ask` and `bin/conch-chat`
use that environment without adding its Python to your global PATH. The
installer lists credential sources without showing values, sourcing `.env`,
logging into providers or running inference. Missing access does not block
installation. Existing keys, endpoints and model selections are preserved.

### Provider setup and first launch

Run `conch setup` to verify or repair your primary provider, or
`conch setup --check` for a non-generating metadata check. Exit 0 means
the native login, model listing or local metadata check succeeded, not
that the model will accept a request. Exit 69 means the check failed or
was disabled. `conch setup --check --probe` explicitly requests a live
native tool call **which may incur charges**. Neither check chooses a fallback.

Interactive setup and an unconfigured interactive launch offer **Claude seats**
and **ChatGPT seats** before API-key providers, showing native sign-in state.
Enter defaults to a signed-in seat, then an installed seat, then Claude.
After verifying one subscription, you can connect the other and choose which
is primary. Tokens remain with the providers' official CLIs.

Setup has three steps: choose a provider, connect it (native sign-in or a
hidden API-key prompt), and verify a model. Ollama and custom endpoints offer
their available models. The successful verification is reused when chat opens,
so setup does not immediately repeat the same model check. The first chat screen
shows example requests, model/command discovery, and the active approval policy.

A choice that cannot be completed saves nothing and returns to the provider
menu: a missing CLI (with its install command), failed sign-in, rejected API
key, unreachable Ollama, or empty custom URL. Routing and new API keys are
staged until the chosen model verifies. Failed retries and Ctrl+C preserve
preexisting configuration and credentials; no broken session is started.
Existing settings do not count as proof of access: failed startup checks
offer setup again. Optional integration credentials are not requested.

With Node.js and npm available, install the official CLI and sign in:

| Subscription | Install official CLI | Sign in and select it | Verify native login |
| --- | --- | --- | --- |
| Claude | `npm install -g @anthropic-ai/claude-code` | `conch auth login claude-code` | `conch auth status claude-code` |
| ChatGPT | `npm install -g @openai/codex` | `conch auth login codex` | `conch auth status codex` |

Prefer a native installer? Follow the official
[Claude Code setup](https://code.claude.com/docs/en/setup) or
[Codex CLI setup](https://developers.openai.com/codex/cli).
Conch does not install either CLI automatically.

After sign-in, verify actual model access and ask-mode command generation:

```bash
conch "Reply with ready."
conch-ask "print the current directory"  # prints a command; does not execute it
```

The chat startup probe should pass and return an answer; ask mode should print
a command such as `pwd`. `conch auth status <provider>` checks login only, not
model entitlement. Plain `conch auth status` checks **both** providers and exits
nonzero if either is unavailable, so use the provider-specific form when you
have only one seat. `conch auth --help` repeats the installation steps.
`conch auth logout codex` (or `claude-code`) signs out of the official CLI
without deleting Conch's configuration.

Each successful login selects that provider as Conch's saved default. Existing
`.conchrc` or `CONCH_*` overrides still take precedence. Credentials and refresh
remain entirely with the provider's CLI: Conch does not collect, read, copy, or
store seat tokens. `claude-code` defaults to `sonnet`; `codex` keeps the native
CLI's default alias (`model = default`). Both the picker and textual `/models`
list also discover the signed-in Codex account's named models, including the
available Sol, Astra, Terra, and Luna versions. Discovery uses native `model/list`,
not the API-key catalog or Conch reading a credential/cache file. Selecting a
named model still runs the live tool-call probe, in the background after the
switch like every `/model` switch.

Chat, one-shots, and `conch-ask` use schema-constrained responses from the
unmodified native client. Conch dispatches requested tools through its existing
approval policy. Native user hooks, plugins, MCP configuration, command execution,
and search are disabled or isolated; Codex's residual patch tool is denied by
read-only/never-approval policy. Enterprise-managed Codex MCP configurations are
not supported by this isolation boundary. Final answers are buffered; published
reasoning and generation progress appear while the request runs.
That sandbox applies only to native CLI execution, not Conch's host tools.
The inference bridge explicitly separates those scopes: file actions still go
through Conch's approval policy and the current OS user's permissions.
Subscription limits still apply; token statistics label seat usage rather than
estimating API charges. Seat sessions do not automatically fall back to API-key
billing. An explicitly configured startup `fallback_models` list remains prior consent.

Sign-in runs through the provider's own flow, consistent with
[Anthropic's native-CLI credential rules](https://code.claude.com/docs/en/legal-and-compliance)
and [Codex authentication](https://developers.openai.com/codex/auth/).
Native CLIs must already be installed on each machine that runs Conch, including
headless workers; unattended runs never initiate browser login.

API-key providers (`anthropic`, `openai`, OpenRouter, and others) remain explicit
options. Their hidden-input wizard stores keys in `~/.config/conch/env` with mode
`0600`; Conch loads that file itself. [`conch keys`](#rotating-api-keys) manages
API and integration credentials, not subscription tokens.

Setup verifies the effective primary using the
[startup model check](MODELS.md#startup-model-check), without silently selecting a
fallback. `CONCH_NO_WIZARD=1` suppresses automatic recovery; non-interactive
contexts never launch browser sign-in. `model_check=off` skips normal startup
probes, but `conch setup --check` reports that route as unverified (exit 69).
Choosing a route interactively explicitly approves its verification.

#### Setup troubleshooting

- **CLI not installed / not on PATH:** install the matching official CLI above,
  open a new terminal, and retry login. Do not paste a token or API key into Conch.
- **Login succeeds but the model check fails:** sign-in and model execution are
  separate checks. Resolve the reported runtime/model error; repeating login
  does not fix a transport failure. Confirm model entitlement and remaining
  quota. Do not configure API fallback unless you intend separate API billing.
- **Codex reports that its Code Mode host is disabled:** this is a nonfatal
  native diagnostic, not a tool call or a failed login, and Conch records it
  only in debug logging. Conch intentionally disables native execution and
  retains its own approval gates; you do not need to enable the Code Mode host.
- **`zsh: no such file or directory: /models`:** slash commands run only inside
  a running Conch chat session. If startup exited, fix the reported error and
  run `conch` again before using `/models`, `/model`, or `/provider`.
- **Still using the old provider:** successful login saves the primary config,
  but `~/.conchrc`, a project `.conchrc`, or `CONCH_*` variables may override it.
  Review those overrides; `/status` shows the session's active provider.
- **Pipes, cron, or workers:** sign in interactively as the same OS user on
  each runner before launching unattended work. No browser login is initiated
  in a non-interactive run.


## Rotating API keys

### Your keys rotated? Do this

```sh
git pull
./bin/conch keys rotate      # or: conch keys rotate
```

That is the whole procedure, and it ends green or with the exact remaining
steps named. It works from any checkout with no PATH setup, from bash, zsh,
or fish, from a non-login shell, cron, or CI. Fallbacks when `conch` is not
the copy you just pulled: `python3 -m conch keys rotate` (zero assumptions)
or `~/.local/bin/conch keys rotate` (the website/uv install).

What `rotate` does, in order:

1. **doctor** — says which conch you are running (first line:
   `conch <version> (<commit>) from <path> — install: checkout|uv|pip-editable`),
   lists every other `conch` on PATH with its version, creates or fixes
   `~/.config/conch/env` (0600) with your confirmation, names stale
   `export NAME=…` lines in your shell profiles by `file:line`, flags inline
   secrets in `mcp.json`, and checks the edge daemon.
2. **check** — probes each supported service with its cheapest call (provider
   key → models list, Jira → `/myself`, Composio, E2B, Slack, each MCP server's
   own handshake, the Capitol agent card); services without a read probe get a
   format check and unknown names are skipped. The table shows a `shell`
   column and, when the edge daemon is enabled, a `daemon` column.
3. **rotate** — for each rejected or missing key, prompts for the new value
   (hidden, never echoed), verifies it, and saves it. Unattended forms:
   `--from-env` imports whatever the process environment provides
   (`op run -- ./bin/conch keys rotate --from-env`, direnv, CI),
   `--stdin` reads `NAME=value` lines, `--yes` answers the confirmations.
4. **reload + verify** — re-reads the file here, tells the running daemon to
   do the same over its socket, re-checks, and prints what still needs a
   human (a profile line to delete, `migrate-mcp --apply`, a daemon restart
   line, a Capitol registry bearer to re-bootstrap).

`conch keys required` prints the NAMEs the active config needs — what to ask
the key admin for. `conch keys check` exits nonzero when a required key is
missing or rejected, when a responding daemon disagrees with the shell, or when
the daemon speaks an obsolete control protocol; an unreachable service is a
warning, not a failure.

What the doctor warnings mean:

- *N conch binaries on PATH* — different copies; it says which one `conch`
  resolves to, which one the daemon runs, and which one you are. Remove or
  reorder the stale ones, or keep the checkout first deliberately.
- *installed copy … is older than this checkout* — reinstall with the
  website one-liner (or `uv tool install --force --reinstall <checkout>`).
- *key exists only as a shell export* — the daemon, cron, and launchd never
  see it: `conch keys import --all-configured`.
- *STALE export at file:line* — a profile still carries an older value; the
  note says whether it shadows the saved key (hand-added line) or is
  overridden (conch-managed key). Delete the line either way.
- *inline secret in mcp.json* — `conch keys migrate-mcp --apply` moves it
  into the env file and rewrites it as `${NAME}`.
- *daemon predates conch keys / runs older code* — restart it:
  `launchctl kickstart -k gui/$(id -u)/com.conch.edge` on macOS,
  `systemctl --user restart conch-edge` on Linux.

### The precedence rule and the single source of truth

`~/.config/conch/env` is the one place conch credentials live. Conch itself
loads it, so the interactive shell, `conch-ask`, the edge daemon under
launchd/systemd, workers, and MCP server launches all see the same keys
without any profile exports. A key saved through `conch keys` (or first-run
setup) is recorded as *conch-managed* in `env.manifest.json` next to it and
**wins over a shell export of the same name**: a lingering `export` is the
classic stale-key trap after a rotation (saving verifies the key unless you
skip it, as `conch keys set --no-verify` does). A line you add to the file by
hand keeps the older rule: the process environment wins. `conch keys list` always shows which source is
effective and fingerprints both when they differ; `conch keys set` never
leaves a saved key silently shadowed.

### Hot reload

Nothing needs a restart to pick up a rotated key: `/keys set NAME` in a
session takes effect on the next request; `/reload` re-reads the file and
restarts MCP servers with it; a provider's 401 makes the session re-read
the file and, if the key changed, retry once before reporting; the daemon re-reads the file
whenever it changes (every tick), on `SIGHUP`, and on the `keys.reload`
control op that `conch keys set/rotate` send it. Every auth failure names
the key and the fix — `NAME was rejected by <service> (401) — run:
conch keys set NAME` — including the daemon's parked-mission reason.

### `${NAME}` in mcp.json

`env`, `headers`, `url`, and `args` values may reference environment
variables as `${NAME}` (or `$NAME`); they are expanded from the loaded
environment when the server starts. A reference to an unset variable is a
per-server configuration error that names the server, the field, and the
variable — the server is reported as misconfigured, never started with a
blank header. `conch keys migrate-mcp` converts inline values to this form.

## Containers

The default Compose service runs as non-root, mounts only the selected
workspace, persists Conch config and state in named volumes, drops
capabilities, and uses a read-only root filesystem.

```bash
docker compose build
OLLAMA_HOST=http://host.docker.internal:11434 \
  CONCH_MODEL=qwen3.6:27b \
  docker compose run --rm conch
```

On Linux, Compose maps `host.docker.internal` through `host-gateway`. For a LAN
server, set `OLLAMA_HOST` to its URL. The `ollama-sidecar` and
`llamacpp-sidecar` profiles provide local sidecars; see
[`docker-compose.yml`](../docker-compose.yml) for their mounts and variables.

```bash
docker compose run --rm conch ask "list files"
docker compose run --rm conch shell
```

Set `CONCH_WORKSPACE` to mount a different project. Linux users whose UID/GID
is not 1000 can set `CONCH_UID` and `CONCH_GID` before building.
