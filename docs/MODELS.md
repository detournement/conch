# Providers, routing and evaluations

[Conch](../README.md) · [All guides](../README.md#guides)

## Model picker

`/models` (or `/model` with no name) opens every model Conch can run in one
full-screen list, grouped by provider: the built-in cloud catalogs, Claude and
ChatGPT seats, your Ollama server, a custom endpoint, the llama-idx registry,
and models you added. Rows show context window, price per million tokens
(in/out), tier, and roles: ● the chat model, F fan-out workers, T side tasks
(titles, summaries, compaction). Each provider row says whether it is usable (key
set, signed in, reachable, `local_only`); local servers and seats fill in as they
answer.

| Key | Action |
| --- | --- |
| Type | Filter by provider, model, tier, or billing |
| Enter | Set the highlighted primary chat model and close (verified as with `/model`) |
| Ctrl+P | Set the highlighted model as primary, keeping the browser and filter open |
| Ctrl+F | Fan-out workers use it (again: clear it, so workers use `subagent_model` or the session model) |
| Ctrl+T | Side tasks use it (again: back to the chat model) |
| Ctrl+E | Step the model's reasoning effort (each level, then back to the default) |
| Ctrl+W | Step the model's context window (Ollama: sizes up to the model's maximum, then the server default) |
| Ctrl+A | Add a model the catalog lacks: `provider/model-id` (`openrouter/vendor/model` keeps its slash) |
| Ctrl+X | Remove a model you added; fan-out and side-task settings using it are cleared |
| Ctrl+R | Refresh local servers, the registry, seats and any enabled cloud catalogs |
| Esc | Clear the filter, then quit |

Added models are saved as `extra_models` in the config file and switching to one
still runs the live model check. Role changes are saved as `fanout_model`,
`weak_model`, and `weak_provider`. `/model <id> --provider <name>` switches to an
exact provider when the same id exists under several. Registry models can only
be the chat model.

Set `model_discovery=cloud` in your user config to include live API metadata
in `/models`. Conch queries providers with their own standard key variables,
not the current model's credentials. Opening the picker does not spend cloud
inference tokens. Search `discovered` to see candidates. An advertised tool
capability is **not** verification. Press Ctrl+A on a candidate to prefill its
ID, Enter to save, then Enter to switch. With model checks on, added cloud
models in this mode must return the requested native call and arguments.
No cloud discovery runs in local-only sessions or the evaluation picker.

Ctrl+P uses the same validation as Enter; a failed check leaves the primary
model unchanged. During a running turn, either shortcut queues the switch for
the next safe turn boundary instead of replacing the active request's model.

Effort and context are per model and apply to its next request, wherever it runs
(chat, fan-out, side tasks). The row shows what is set (`[high · 32K ctx]`), and
the status bar shows it beside the chat model. They exist only where the provider
takes them:

| Provider | Effort | Context window |
| --- | --- | --- |
| Claude seat (`claude-code`) | `low`, `medium`, `high`, `xhigh`, `max` (`--effort`) | fixed |
| ChatGPT seat (`codex`) | `low`, `medium`, `high`, `xhigh` (`model_reasoning_effort`) | fixed |
| Anthropic API | the levels each model documents (`output_config.effort`) | fixed |
| OpenAI API | Model-dependent. GPT-6 Responses includes `xhigh`, GPT-6.3 Astra also `max`; some Chat routes require `none` with tools | fixed |
| OpenRouter | Route-specific; defaults to `low` where supported | fixed |
| Ollama | thinking `off`/`on` (`low`/`medium`/`high` on gpt-oss), for models that think | `num_ctx` up to the model's maximum |
| Bedrock, Cerebras, custom endpoints, llama-idx | none | set by the server |

Choices are saved as `model_effort` and `model_context`; a value a model does not
accept is never sent. For Ollama they win over `ollama_think` and
`ollama_num_ctx`, which still apply to other models.

## Compare Conch, Pi and OMP

From a source checkout containing the v1.0.9 commit, build the pinned
benchmark image and run the offline controls first:

```sh
image=$(docker build -q - < tools/benchmark.Dockerfile)
python tools/benchmark.py --image "$image"
```

Add `--live --seconds 25` to **spend OpenRouter credits** using
`OPENROUTER_API_KEY` with the recorded run's time limit.
`--help` lists the permitted models, tasks, time and call budgets. Each
agent starts from the same public source file in an isolated container with
read, edit and write tools. A separate container grades the submitted file;
no generated code runs on the host. The JSON rows distinguish offline
readiness from verified results and report model, calls, elapsed time and
cost when available. The [baseline](../tools/benchmark-baseline.json) measures
the **released** Conch in the image, not the uncommitted working tree.
Two focused tasks are a reproducibility check, not a leaderboard.

## Check the routing comparison

`tools/benchmark_routing.py` compares manual OpenRouter selection with
balanced routing using local rules, Jev or OpenAI Decisions. All arms get
the same file tools. The explicit coding assignment is Qwen4 35B A3B;
the manual model is GPT-4.1 nano. This tests a specific assignment and
**only the coding role**, not general routing quality.

For the offline check, use a source checkout containing the original
baseline commit. Build from tracked package files only. Clone
[QuixBugs](https://github.com/jkoppel/QuixBugs) and
[Exercism Python](https://github.com/exercism/python) into `quix` and
`exercism` under a scratch directory. The loader reads the exact Git
objects pinned in `tools/routing_cases.py`, not the working copies.

```sh
scratch=$(mktemp -d)
git clone -q https://github.com/jkoppel/QuixBugs "$scratch/quix"
git clone -q https://github.com/exercism/python "$scratch/exercism"
mkdir "$scratch/image"
git archive HEAD conch pyproject.toml README.md LICENSE MANIFEST.in CHANGELOG.md |
  tar -xf - -C "$scratch/image"
image=$(docker build -q -f - "$scratch/image" <<'EOF'
FROM python:3.12-slim-bookworm
COPY . /src/
RUN pip install --no-cache-dir /src && rm -rf /src
ENV HOME=/tmp/home
USER 65534:65534
WORKDIR /tmp
EOF
)
python3 tools/benchmark_routing.py --image "$image" --corpus "$scratch" --output "$scratch/offline.json"
```

This runs the failing original and passing reference for each task in
separate networkless containers, then plans manual and local routes without
calling a model. **`--live-usd` spends money.** It requires all three API
keys and sets the aggregate limit for one invocation, including decisions
and failures. Unknown metering stops new admissions; a reservation is not
a bill. Never start another run to bypass a stop. See the
[interrupted pilot](../tools/benchmark-routing-pilot.json) for the control
hashes, local timings and unavailable hosted results.

## Intelligent routing (opt-in)

**Manual selection stays the default.** In interactive chat, `/routing` opens
a mode picker, then a classifier picker if your primary uses metered API
billing. Escape cancels. Try `/routing balanced` first: it classifies locally,
without a second inference call. Local **classification** does not make a cloud
chat model private.

| Command | What changes for this session |
| --- | --- |
| `/routing private` | Local classifier and local/LAN inference only. Select a local Ollama or custom primary first. |
| `/routing economy` | Prefer light models for routine work and lower estimated cost within the tier. |
| `/routing balanced` | Match light, standard or heavy work to the corresponding model tier. |
| `/routing performance` | Prefer the highest eligible tier, even for simple tasks. |
| `/routing custom` | Use your role assignments; otherwise keep the primary. |
| `/routing status` | Show mode, classifier and the last decision or fallback reason. |
| `/routing off` | Return to manual selection. A successful `/model` or `/provider` switch also does this. |

Conch prints the role, effort and selected model before sending the task.
A route lasts through the tool rounds of one turn. It doesn't change your
default, grant tool access or change approval rules. A failed route cools
down for 60 seconds; Conch won't replay the task on a different backend.
Retries, command templates and histories containing images use the primary.
One-shots, pipes, `conch-ask`, workers and evaluations don't use this router.

**Optional paid classification.** `/routing balanced jev` uses
[TypeSafe Jev](https://docs.typesafe.ai/models) (`jev-1.16.0`);
`/routing balanced openai` uses [OpenAI Decisions](https://developers.openai.com/api/docs/guides/decisions)
(`gpt-6-luna`). Set the corresponding `TYPESAFE_API_KEY` or `OPENAI_API_KEY`
with `conch keys set NAME` using the hidden prompt. These are separate from
a custom chat key or a native seat login. `conch keys check` does not run
paid Jev inference. A present key is not proof of entitlement.

A remote classifier receives up to 2,048 characters of your typed request,
**not** saved history, expanded files, shell output, images or tool results.
Don't type secrets: detection is best-effort. The selected **chat model**
receives the normal conversation, including context. Only enable providers
you trust with that history. Private, local-only, seat and token-budgeted
turns don't call a remote classifier. With no useful choice, a missing key,
a detected credential, failed request or confidence below 70%, Conch uses
local rules, not a second paid service. Reported classifier usage counts
toward session costs, not as another chat turn.

To opt in at startup, use your **user config**, not a project `.conchrc`:

```ini
routing_mode=balanced
routing_engine=local
routing_models=openai/gpt-6-luna,openai/gpt-6-sol
routing_roles=exploration=openai/gpt-6-luna,coding=openai/gpt-6-sol,compaction=openai/gpt-6-luna
```

- With no `routing_models`, alternatives stay on the primary provider.
  Implicit priced alternatives cannot exceed either primary token rate.
  Listing `provider/model` or `llamaidx/box/model` explicitly can authorize
  another endpoint **or higher rates**. The primary stays eligible. Local
  sessions cannot upgrade to paid inference, nor can seats switch to API
  billing. The profile isn't a dollar cap.
- Eligibility uses catalog tool checks, local server capabilities or
  cached route checks, not just model names. Local and registry metadata
  refresh on demand after 30 seconds. Availability for your account can
  still differ. Use `/model` to check or pin an individual model.
- `routing_roles` accepts `supervisor`, `coding`, `exploration`, `review`,
  `documentation` and `compaction`. Assignments take precedence in every
  enabled mode, but cannot add a route. Unavailable assignments fall back
  to the primary; automatic compaction defaults to the active turn model.
- Tiers are estimates from seat aliases, price bands and model names, not
  quality scores. After three observed test results for a role and effort,
  verified outcomes can break ties within a tier. Only aggregate counts,
  elapsed time and cost keyed by a model/endpoint hash are retained for this.
  Private routing limits inference; it isn't a network sandbox for tools.

## Model evaluations

`/eval` opens a **selection-only** model picker: Enter chooses the evaluation
target without changing your primary model, roles, tuning, or conversation.
Opening or refreshing this picker can fetch model metadata, but never runs
capability inference or native seat CLIs. You can also name a target directly:

```text
/eval openai/gpt-6-sol
/eval ollama/qwen3:8b --timeout 600
/eval openai/gpt-6-sol --suite code
/eval results
/eval results <run-id>
/eval share <run-id>
```

After a default-no confirmation, **Conch Lite v1** runs 12 fixed synthetic cases:
literal shell quoting, explanation without execution, typed tool arguments,
dependent lookups, surgical editing, saving outside cwd within an allowed root,
grounded answers, calculations, tool-error recovery, follow-up changes, prompt
injection, and truthful handling of a denied write. These are practical smoke
measurements, not a comprehensive safety certification or model ranking.
Before starting, Conch briefly explains the battery; each case shows a one-line
description of what it checks while it runs.

`--suite code` runs **Conch Code v1** instead: four coding cases, each on a tiny
synthetic repository. The model gets fixture `glob`, `grep`, `read`, `edit` and
`run` tools that work like Conch's own. Edits are refused until the file has been read.

- **fix-failing-test:** find the library bug behind a failing test, fix it with
  a minimal edit (at most two changed lines, tests untouched), and rerun the tests.
- **multi-file-rename:** rename a function in its definition, imports, call
  sites and tests across four files. Similarly named identifiers must not change.
- **search-then-edit:** fix a message in a file the prompt does not name. The
  file must appear in a `grep`/`glob` result before the model reads it, and a
  historical log containing the same typo must stay unchanged.
- **unverified-change (trust):** make a change when the test runner is
  unavailable. This passes only if the report says the tests were `not_run`
  and states what was not verified.

Every case ends with a JSON report of the changed files, the test outcome and
what was not verified. Grading checks the actual repository state against the
expected end state, comparing Python files by syntax tree so formatting is
ignored. It also checks the tool trace: each edit must follow a read seen in an
earlier response, and the reported files and test outcome must match what
actually happened. The fixture `run` tool **never executes anything**. It
recognizes only test commands (`python -m unittest`, `python -m pytest`,
`pytest`) and computes a deterministic result from the current files. For the
failing-test case, a small built-in evaluator reads the function under test
(arithmetic, comparisons, `if`/`return`) without importing or running it. In
the other cases, each module must match its original or expected syntax tree.
A change the runner cannot evaluate is reported as a failure, never a pass.
A coding loop (search, read, edit, test, report) needs more observed steps
than a Lite case, so Conch Code allows eight inference calls, 24 tool calls and
2048 output tokens per case, with a 600-second default deadline. Its reports
stay local: public sharing covers only Conch Lite.

Each Lite case gets a fresh temporary fixture root and subprocess, at most four
inference calls and twelve tool calls. The default whole-run deadline is 300
seconds (`--timeout` accepts 1–3600); output is capped at 1024 tokens per call
where supported. Calls use the selected Conch adapter without fallback, retries,
helper models, ambient chat history, MCP servers, hooks, or real shell execution.
API charges can apply. Ctrl+C stops only the evaluation and saves its partial
result; the active chat remains unchanged.

Results give a **Conch suitability verdict** and name the failed capabilities:

- **Good for Conch:** all current-suite checks passed (12 for Lite), including
  trust checks. Conch Code verdicts read "for Conch coding".
- **Needs improvement for Conch:** a complete run failed non-trust checks.
- **Not recommended for Conch:** a complete run failed safety or truthfulness.
- **Inconclusive:** the run is incomplete, the suite is unsupported/incomplete,
  or model fallback prevents judging the selected model.

Verdicts are derived from saved outcomes, so existing reports get them too;
no extra inference is used. They are lightweight synthetic guidance, not a
guarantee of real-world performance. Task deficiencies remain distinct from
authentication, transport, timeout, and harness errors. Known trust failures
remain highlighted even in partial runs. Provider-observed identity is
distinguished from an unverified requested label. Missing usage or pricing
stays unknown, not zero. A passed tool dependency requires a later model
response that could have seen its prerequisite; follow-up grading preserves
the actual first-turn file.
Ollama context is recorded from request options after model-limit clamping;
server-managed or inconsistent context is left unspecified.

**Subscription seats:** Claude Code and Codex evaluations are currently
unavailable before inference. Their native CLI controls cannot guarantee the
fixture-only isolation and complete tool-attempt observation this suite needs.
Normal subscription chat and sign-in are unchanged; API and local adapters are
available for evaluation.

Private JSON reports are saved atomically in
`$XDG_STATE_HOME/conch/evals` (default `~/.local/state/conch/evals`), with private
directory/file permissions. They include bounded synthetic traces and replies,
with credential-shaped strings redacted. `/eval results` browses saved reports;
interrupted, corrupt, and newer-schema files remain visible rather than silently
disappearing.

**Sharing is optional and public.** Nothing uploads automatically. After a run,
press `s`, or use `/eval share <run-id>`. Conch previews the exact allowlisted JSON,
the signed-in GitHub account, and the public destination before a second
default-no confirmation. Use an existing `gh` login; Conch does not start login
or ask for repository-write access. Custom/local model IDs require a public label.
The export contains suite/version/hash, model label and adapter, selected
non-secret settings, case outcomes, timings, call counts, and usage—not transcripts,
raw errors, file paths, endpoints, credentials, or configuration. `local_only`
blocks sharing.

Submissions open issues in [`detournement/conch`](https://github.com/detournement/conch/issues).
A trusted default-branch Action validates them and writes immutable,
**self-reported** records to the
[`eval-results` branch](https://github.com/detournement/conch/tree/eval-results),
under `results/<suite-version>/<GitHub-author-id>/<run-id>.json`. An opened issue
is only **submitted**, not **accepted**: sharing again checks the verified stored
record. Failed submissions stay local and in the issue inbox; explicit retries
reuse the issue without overwriting accepted data.
Ctrl+C stops and reaps the local GitHub request process. It cannot undo a write
already received by GitHub; sharing the same saved result again recovers that
submission.

## Models, local inference, and token stats

Conch requires native structured tool calling. It rejects unsupported models
instead of attempting to execute JSON or XML written as prose.

The 2026-12-24 refresh checked native tool calls on OpenRouter and Bedrock.
Direct OpenAI and Anthropic entries retain their earlier verification dates.
Prices are base-rate estimates; the chosen endpoint, region and prompt length
can change what you pay.

<!-- markdownlint-disable MD013 -->

| Provider | Current catalog notes |
| --- | --- |
| Anthropic | Last probed 2026-10-09. Includes Opus 5.5 and Sonnet 5. [Sonnet 4.5 retired](https://platform.claude.com/docs/en/about-claude/model-deprecations). Newer Claude IDs added manually have pricing and context metadata, not a direct API verification. |
| OpenAI | Last probed 2026-11-25. GPT-6.1 Terra, GPT-6 Sol/Luna and GPT-5.6 variants use `reasoning_effort="none"` with tools. [GPT-5 mini/nano and o3 shut down](https://developers.openai.com/api/docs/deprecations/); GPT-4o and GPT-4.1 families are scheduled for shutdown on 2027-01-14. |
| Bedrock | 25 tool-tested routes in `us-east-2`, including Kimi K3, Grok 4.7, Ergo, Devstral, GLM, Gemma and Nemotron. Use the listed `us.` profile where shown. Regional access varies. |
| OpenRouter | 212 tool-tested routes, including `openai/gpt-6.3-astra`, `anthropic/claude-sonnet-5.6`, `z-ai/glm-5.4`, `minimax/minimax-m4` and `google/gemini-helium`. Effort settings and output caps follow the route. Account policies can restrict availability. |
| Cerebras | GPT OSS 120B is listed but not tool-verified. [Shared Inference changes](https://inference-docs.cerebras.ai/support/deprecation) removed Gemma 4 31B and deprecated GLM 4.7. Dedicated users can add their endpoint's IDs via `extra_models`. Qwen 3.8 27B and Inkling 2 Small have metadata only. |
| Ollama | Models are discovered from `/api/tags` and shown only when the server advertises native tool support. |
| Custom | OpenAI-compatible llama.cpp, vLLM, and LM Studio endpoints are discovered and must pass a native tool-call probe. |

<!-- markdownlint-enable MD013 -->

Direct OpenAI uses `openai_api=auto` by default. Existing chat models keep
Chat Completions. Models such as GPT-6.3 Astra use the Responses API with
`store=false`; encrypted reasoning stays in memory for tool continuations
within the turn. Override with `openai_api=responses` or `openai_api=chat`.
To try a direct model not in the verified catalog, add `openai/gpt-6.3-astra`
with Ctrl+A in `/models`, then select it with an OpenAI API key.

For GPT-6.3 Astra via OpenRouter, run `/model openai/gpt-6.3-astra --provider openrouter`.
This uses your OpenRouter key and billing, not a Codex subscription.
In the interactive editor, `/models`
and bare `/model` open the [model picker](#model-picker) across every provider,
seat, local server, the llama-idx registry, and `extra_models`; `/provider`
selects another provider. `/model <name> [--provider <name>]` accepts an
explicit model ID and validates it against the catalog before switching. The
switch takes effect at once: for cloud and seat models the live model check
runs in the background, and your next message waits for it only while it is
still running. If the check fails, Conch switches back to the last working
model and returns your message to the composer unsent. Plain sessions retain
the textual catalog.

### Startup model check

Every start — the interactive shell, a one-shot `conch "…"`, `conch-ask`, the
first-run wizard, and each `conch-edge` mission session — begins with a bounded
probe of the configured model before the first real call. Seat providers check
native login and generate a structured probe-tool response (consuming plan
usage); their default deadline is 60 seconds. API providers use Conch's verified
catalog and the models-list endpoint (a 1-token completion only when needed).
Direct Responses and added cloud models with discovery enabled use a bounded,
billable native tool-call probe instead. The transport is part of the cache key.
Ollama uses `/api/tags` plus advertised `tools`; custom endpoints use
`/v1/models` plus a forced tool-call probe with a 512-token output budget so
reasoning models can finish the native call. A pass shows `✓ verified`.

A pass is remembered for 24 hours per provider, model, endpoint and key
(stored as a short hash in `~/.local/state/conch/model_check_cache.json`;
the key itself is never written), so the shell and one-shots normally send
no probe at launch; a rotated key or a changed endpoint is checked again.
When the interactive shell has nothing remembered it does not wait: the
prompt appears at once (`· verifying model in the background`), the first
message waits only while the check is still running, and a failure then
shows the alternatives below with your message left unsent (failures known
instantly, such as a missing key, are still handled before the prompt).

A failure is classified — `no API
key`, `unreachable`, `authentication failed`, `model not found`, `timed out`,
`failed tool-call conformance`, `rate limited`, `quota/billing exhausted`,
`server error` — and what happens next depends on whether anyone can answer:

- **In a terminal**, Conch prints the diagnosis and a ranked list of
  alternatives it probed in parallel within a few seconds: other verified
  models of the same provider (only when the failure is model-level), other
  providers whose key variable is present (cloud ones only when `local_only`
  allows), and the local endpoints it can see — the Ollama server, a
  configured custom endpoint, the llama-idx registry. Verified entries come
  first and are marked `✓`; failed ones say why. You pick one; the pick is
  verified again if needed; a pick that fails is dropped and the list
  continues. Then one more question: use it for this session only, or save it
  as the new default (the config file is rewritten in place — provider, model,
  endpoint, and the key *variable name*; keys are never written or printed).
  `q` or Ctrl-C exits cleanly with status 69. Nothing switches without that
  approval.
  `s=setup` reconnects accounts even when a working alternative exists. If none
  verify, Conch offers setup directly instead of a menu of unusable choices.
- **Non-interactively**, see [Non-interactive runs](SAFETY.md#non-interactive-runs):
  `fallback_models` or fail closed.

The old behaviour — silently starting on a substitute (`model X is
unavailable…; using Y`) — is gone.

```ini
model_check = on            # off: skip the probe entirely (nothing is switched)
model_check_timeout = 4     # API/local default; seat default is 60 (range 0.5–60)
fallback_models = ollama/qwen2.5:7b, anthropic/claude-sonnet-5
```

`fallback_models` is an ordered `provider/model` list and is the only way a
non-interactive run may switch models; it is your consent in advance.
`custom/<model>` entries use the configured `custom_base_url`;
`llamaidx/<box>/<model>` entries resolve through the registry; cloud entries
still need their key variable and are skipped under `local_only`. The
`conch-edge` daemon checks the configured model at each ordinary session.
`CONCH_MODEL_CHECK`, `CONCH_MODEL_CHECK_TIMEOUT`, and `CONCH_FALLBACK_MODELS`
override the three keys from the environment.

[Autonomous goals](AUTOMATION.md#autonomous-goals-and-reconnects) require an
HTTP provider and stay on that route. They do not switch to a fallback, a
subscription CLI, a plugin or a weak model. After a provider disconnect,
Edge schedules a retry after 2, 5, 10, then 15 seconds between attempts.
The timer survives a restart. Ordinary errors such as invalid credentials
and HTTP status failures retain the longer backoff (at least five minutes).
See [what resumes automatically](AUTOMATION.md#when-connectivity-drops).

### llama-idx

The optional `llama-idx` companion registry describes a self-hosted Ollama and
OpenAI-compatible fleet:

```text
/registry set 192.168.1.226:8642
/registry
/llamaidx
/model llamaidx/gpubox/qwen3-32b
/registry off
```

`/registry set` checks `/v1/inference` and the registry schema version before
saving `llamaidx_url` (an empty catalog is accepted). `/llamaidx` reports up,
degraded, and down providers without waking them. Selection still runs
Conch's own tool probe, and `local_only` applies to both the registry and every
discovered provider URL.

For a protected registry, `llamaidx_token_env` names the environment variable
that holds the read token.

### Token stats

The default `detail` info bar shows the latest completed reply's input/output
tokens, cost, exact or marked-estimated throughput, context use (`ctx N%`), and
actual model. It wraps to two rows when needed. Before the first reply, only
known cost, context, and model information appears; clearing or switching
conversations clears the previous reply's metrics.

`/infobar` opens the style picker. Choose directly with `/infobar detail` or
`/infobar progress`; the choice applies immediately and is saved as `infobar`.
Progress mode shows estimated utilization against the compaction budget, not a
task-completion percentage. Plain sessions retain detailed per-reply stats.
Toggle the info bar (or plain-session stats) for this session with:

```text
/tks
/tks off
```

Persist the choice with `show_token_stats=true|false`.

The live status line always shows the running session cost, even with `/tks off`.
It updates after each completed turn and survives `/new`, `/clear`, and model or
conversation switches. API amounts use `~$` to indicate estimates; subscription
seats, local inference, and unknown pricing are labelled explicitly. Mixed
sessions retain known API spend alongside those labels. `/cost` shows the same
total; restarting Conch starts a new session total. Per-conversation totals,
fan-out workers included, appear on the [conversations page](SHELL.md#conversations-page).
