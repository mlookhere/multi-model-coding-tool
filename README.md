# Frontier Orchestrator

An initial Python CLI for deterministic, token-aware orchestration of Codex and Claude Code. The strongest selected model plans and independently reviews; lower-cost models implement, deterministic commands validate. No extra API key is required if your installed provider CLI is already authorized for headless execution; provider billing and model access are account-dependent.

**Status:** initial implementation, not yet production-validated. The [master plan](MASTER_PLAN.md) describes full acceptance and benchmarking requirements.

## Claude Code marketplace (native install)

In Claude Code, add this Git repository as a marketplace. After v0.1.6 is
promoted to the default branch, use the unqualified repository:

```
/plugin marketplace add mlookhere/multi-model-coding-tool
/plugin install frontier-orchestrator@multi-model-coding-tool
```

Invoke explicitly with `/frontier-orchestrator:run <task>`. This plugin includes
the Python runtime; its launcher works without pip installation. Python 3.11+,
Git, authenticated Claude Code CLI and a trusted project config are required.
The standalone runtime skill is manual-only, with no automatic hooks or background jobs.
The candidate also exposes a small native Claude Haiku implementation worker,
which Claude may select during ordinary conversation without invoking that skill.
It has bounded edit tools, no nested delegation or shell, and concise outputs.
The parent retains full reasoning, gates and review. This is an advisory native
routing improvement, not a global concurrency lock or a measured quota saving.
Use Claude Code 2.1.352 or newer (the CI-tested CLI version). CI validates the
manifest and exercises local marketplace registration, installation and discovery
in an isolated configuration, without authenticated model calls.
CI also runs doctor against real, pinned provider CLI versions. Claude may hide
its bounded `--max-turns` option in help; doctor requires a matching parser
missing-argument diagnostic before accepting it. The turn limit is always sent.
Model selection and billing still require live validation.

## Codex marketplace (native install)

After v0.1.6 is promoted to the default branch, register the marketplace:

```sh
codex plugin marketplace add mlookhere/multi-model-coding-tool
codex plugin marketplace list
codex plugin add frontier-orchestrator@multi-model-coding-tool
```

Use Codex CLI 0.180.0 (the pinned compatibility-test version). Invoke the
installed Frontier Orchestrator skill explicitly via the skill picker or
`$frontier-orchestrator` with your task. The skill uses the same bundled
Python launcher as Claude; automatic invocation is disabled in its metadata.
Registration alone does not install or execute the plugin. If your client
requires desktop installation, select the marketplace in the Plugins Directory.
Python 3.11+, Git, a trusted config and an authenticated local CLI are required.
Authenticated execution and efficiency remain separate validation gates.

## Testing the candidate before promotion

The published v0.1.6 release remains unchanged. The persistent upgrade is
developed on dev through milestone PRs. Test an exact reviewed candidate
checkout and its bundled launcher; the version string alone does not identify
the candidate commit. Draft branches are not releases. See LIVE_VALIDATION.md.

## Persistent project workflow (candidate)

Explicitly request persistent project mode through either native plugin entry
point, or use the bundled launcher directly. Ordinary single-task mode remains
available. Task definitions, knowledge revisions, identities, completion
evidence and usage live in the target clone's Git-common directory. Linked
worktrees share state; independent clones do not.

Inspect existing state first:

```sh
frontier plan status --project /path/to/project
frontier schedule --project /path/to/project --config /path/to/config.json --target-branch dev
```

The compact status is advisory, not verified readiness. If it reports retained
work, inspect recovery before scheduling. Fetch a selected task and required
knowledge by ID; use full plan, knowledge inventory and usage only on demand.

Create a new plan with plan create --input FILE only after reviewing a JSON
object containing goal and tasks. Each task has a stable ID, objective,
depends_on, scope, acceptance and knowledge revision pins. Amend existing
plans with --expected-revision and reviewed changes. Do not overwrite
interrupted assignments. Use the actual named branch instead of example dev.

After doctor, and only with authorization for live usage and local commits:

```sh
frontier run-plan --project /path/to/project --config /path/to/config.json --target-branch dev --max-tasks 1 --authorize-live --authorize-commits
```

The runtime checks configured gates and independent frontier approval, commits
the exact reviewed tree and verifies integration. No push or merge. Parallel
execution requires reviewed comparable evidence and explicit provider limits,
with separately authorized combined review and acceptance. See
[PERSISTENT_PLAN.md](PERSISTENT_PLAN.md) for plan, knowledge, scheduling,
budgets and recovery semantics and [LIVE_VALIDATION.md](LIVE_VALIDATION.md)
for reproducible four-arm benchmarks. Actual savings remain unverified.

## Setup

- Python 3.11+, Git, and a recent authenticated `codex` or `claude` CLI on PATH. On Windows, prefer the native executable. If your installation only supplies a shell shim, set `provider_command` to a trusted absolute interpreter executable followed by the absolute installed CLI entry script (for example Node and the actual installed CLI JavaScript file). No shell command string or batch wrapper is accepted for provider launches.
- A trusted target repository with at least one commit and a clean working tree.
- An explicit, trusted config listing real, nonmutating quality gates. Prefer existing test scripts that fail when no tests run. Do not use placeholder commands as quality gates.
- Use a dedicated branch or worktree. Review changes before committing. The single-task run does not commit, push or merge.

Install from this repository:

```sh
python -m pip install .
```

Copy the appropriate `examples/*.json` to a local config outside the target repository, customize the gate commands to match that repository, then run. The examples use this project's `tests/run.py`, which fails when zero non-skipped tests execute; replace it with your target project's equivalent, not a placeholder:

```sh
frontier doctor --project /path/to/project --config /path/to/config.json
frontier run --project /path/to/project --config /path/to/config.json --task "Implement the requested change"
```

The run returns an APPROVED or BLOCKED result. Inspect the returned log path. Approval is local, bound to the original HEAD, current tracked and untracked change evidence, the complete configured gate list, gate outputs, request and independent review records; it is not a signed attestation or a substitute for human review. To check that the approval still matches the working tree:

```sh
frontier verify --project /path/to/project --report /path/to/run/result.json
```

The worktree must remain unchanged for the duration of a run. A Git-local atomic lock rejects simultaneous orchestrator runs in the same worktree. If a process crashes, confirm it and its subprocesses have stopped before manually removing the `active-run` directory. Git index entries marked assume-unchanged or skip-worktree are rejected because they can conceal edits. A blocked run retains edits and logs. Inspect them; commit or move changes to another worktree yourself before a new clean run. Large/binary changes and repositories containing Git submodules require splitting or manual review; recursive submodule evidence is not implemented. Ignored files and external state are not part of the Git evidence.

## Persistent plan preview (development branch)

The persistent orchestration upgrade adds shared revisioned knowledge, a master
task graph, reusable agent identities and a verified completion ledger. See
[PERSISTENT_PLAN.md](PERSISTENT_PLAN.md) for setup and limitations.

The development-only `run-plan` command uses a pre-created master plan and an
explicitly named local branch. It requires both `--authorize-live` and
`--authorize-commits`; unlike the single-task run, it creates reviewed local
commits. It never pushes, merges or resets. Native skill invocation remains
manual and continues to use the original single-task workflow. This preview is
not yet a released or authenticated-provider-validated feature.

## Model selection

| Provider | Worker | Specialist | Frontier |
|---|---|---|---|
| Codex | gpt-6-luna / low | gpt-6.2-sol / medium | gpt-6.3-astra / max |
| Claude | haiku / low | sonnet / medium | opus / max |

These are requested models, not proof of access or current billing. Set explicit overrides via `models` in JSON, for example `"frontier": {"name":"fable","effort":"max"}` only if available and you authorize any separate credit usage. The CLI never silently chooses a substitute itself. The provider can apply its own managed policy; exact effective model and effort are not guaranteed when telemetry is unavailable or aliases are used. Use full IDs for stronger identity checks. The doctor command and each real run check the installed CLI's advertised flags without model calls. They do not verify entitlement or billing. Claude aliases must match the requested family when model telemetry is present; explicit model IDs must match exactly. Set `require_exact_model:true` to block absent or non-exact identity telemetry (requires explicit Claude model IDs and may block Codex versions without identity telemetry). Effective effort is still not independently attested. Live runs are needed to verify compatibility. No deprecated advisor feature is required.

## Workflow

1. Read-only frontier model plans and specifies acceptance criteria.
2. Low-cost worker implements and reports blockers. After two unsuccessful attempts the specialist may take over.
3. Deterministic commands run directly, with bounded log excerpts; full logs remain local.
4. Frontier receives the original request, plan, actual diff and gate evidence. It must approve or reject with actionable findings.
5. Any unresolved gate failure, exhausted repair budget, invalid response, changed snapshot or missing required telemetry prevents approval. An identical previously rejected patch with identical gate output is not sent back for another frontier review; the existing findings are reused. Gates still execute on each implementation attempt.

Optionally pin external acceptance inputs using `protected_files`, a mapping from absolute file paths to their SHA-256 hashes. These are checked before model execution, around gates, after review and during verification. Generated benchmark fixtures automatically pin their external acceptance script. This detects persistent changes, not a transient rewrite restored between checks or malicious code executing with your privileges.

A cumulative optional `max_tokens` budget stops subsequent calls and blocks acceptance after an observed overshoot; it is **not** a hard provider-side cap. A single call can exceed it. Usage is raw reported token accounting, not subscription-credit accounting. Claude and Codex cache fields have different semantics. Failed provider invocations are counted as unknown usage, not free calls. Each record also reports UTF-8 prompt bytes (not a token estimate). Compact JSON, nonduplicated index evidence, and consecutive diagnostic-line compression reduce repeated context without deleting raw logs. Unknown usage is recorded separately and blocks by default; set `require_usage:false` only when no token budget is configured and missing telemetry is acceptable.

## Evidence-based repair routing

The first implementation always prefers the inexpensive worker (or an authorized
deterministic action). Ordinarily, two worker attempts precede specialist escalation.
To opt into adaptive first-repair routing, set positive relative usage weights for
all roles, for example `"routing_weights": {"worker": 1, "specialist": 4, "frontier": 20}`.
These example numbers are illustrative, not provider prices or measured subscription
multipliers. Supply weights appropriate to your measured resource constraints.

The engine compares recent local repair outcomes for similar task terms and the same
provider, model profiles, gate commands and usage weights. It includes any frontier
review in the weighted attempt cost, not just worker tokens. At least three complete
observations per role, a low worker acceptance rate, high specialist acceptance rate,
and a greater than 20% observed weighted cost-per-approval advantage are required
to escalate after one worker attempt. Unknown usage or insufficient history retains
the ordinary route. Reports expose the decision, samples, attempt outcomes and raw
usage by role. Historical comparisons are observational (repair stages differ), not
proof of causal savings. No quality gate or frontier review is skipped, and no new
model calls are needed to make the routing decision. Remove routing_weights to disable
adaptive escalation.

## Persistent project context

By default the planner may provide short reusable architecture notes with explicit tracked
file dependencies. Only approved runs store these notes, and only if the declared files
remain byte-identical to the planning snapshot. Future runs select at most three relevant
hints and verify both Git blob identity and current file contents before use. Notes
remain advisory: the planner must verify their accuracy, and neither review nor tests
are skipped. Unrelated or stale hints are omitted, and oversized, malformed or unsafe
records are ignored. This is a bounded local cache, not a full repository index or
a guarantee that unlisted dependencies have not changed.

Set `"context_cache": false` to disable reads and writes. Cached notes are stored in
the Git-local `frontier-orchestrator/context-index.json` state directory, not committed.
Run reports show how many hints were included and whether a new record was stored.
No additional model call is made to create or retrieve notes.

## Trusted deterministic actions

Optionally configure exact existing commands that the frontier planner can select instead
of an implementation model, for example:

```json
{
  "actions": {
    "format-python": {
      "description": "Apply the project's existing Ruff formatter to Python sources",
      "argv": ["ruff", "format", "."]
    }
  }
}
```

Merge this field into your existing config. Only configure commands you authorize to run
against the target worktree. The planner sees action names and descriptions, not a shell
execution capability. The engine executes only the exact configured argv; it does not
accept model-generated commands or arguments. An action still requires the configured
gates and independent frontier approval. Failure or rejection consumes one repair attempt;
subsequent attempts use a worker, not the failed action again. No worker model is invoked
when a trusted action succeeds and passes review.

## Automation economics

```sh
frontier estimate --count 20 --direct 600 --setup 2000 --per-run 50 --maintenance 200
```

Use one consistent unit. Setup includes generation and debugging, per-run includes verification and output handling, maintenance includes anticipated upkeep. The default 20% margin rejects marginal gains. Prefer existing tools even when a new script would theoretically break even.

Each trusted action may optionally specify an `economics` object, for example `{"count": 10, "direct": 100, "setup": 200, "per_run": 10, "maintenance": 0, "margin": 0.2}`. When supplied, the deterministic estimator filters out actions that do not meet the margin before the frontier sees them. An excluded action cannot be selected. Existing preauthorized actions without estimates remain available for planner assessment; estimates are user-supplied, not measured provider usage. Reports record the estimator decision separately from actual token telemetry.

## Paired benchmarks

See [benchmarks/README.md](benchmarks/README.md) for the opt-in live comparison
runner. It preserves separate clean clones, runs identical validation and reports
all failures and unknown usage without claiming savings from incomplete pairs.

## Native skills

Install in the target repo without replacing existing files or modifying global settings:

```sh
frontier install-skill --provider codex --project /path/to/project
frontier install-skill --provider claude --project /path/to/project
```

After installing, commit the skill file on your own branch (or use a deliberately ignored local skill path) before starting a run: installation creates a new file and the orchestrator requires a clean working tree. Invoke explicitly (Codex: `$frontier-orchestrator`; Claude: `/frontier-orchestrator`). The skill delegates to the CLI; the surrounding interactive agent may still consume its own usage. For the least overhead, invoke the CLI directly.

## Trust boundary

Run only on projects and configs you trust. Model prompts, generated code and subprocesses can be malicious or incorrect. Codex uses read-only/workspace-write sandbox settings and no interactive approvals; Claude uses restricted tools, strict MCP configuration, disabled slash commands and no explicit MCP tools, with no Bash for workers. Managed provider policies and platform sandbox behavior differ. A configured gate executes local code directly and is not a sandbox. Use an isolated account/worktree/container with least privilege, no secrets in the workspace, and review any untrusted project before execution. No model output is used as a shell command. Timeouts and keyboard interrupts attempt to terminate the process tree (Unix process group, Windows taskkill); detached descendants can escape, so confirm no subprocesses remain before reusing a blocked worktree. Git-local logs may contain sensitive code or provider output; keep them private and delete when no longer needed. Approval reports are local integrity checks, not tamper-resistant signatures.

## Tests

```sh
python tests/run.py
```

CI runs on Linux, Windows and macOS. Fake-agent integration tests do not establish live provider behavior, actual effective model identity or measured savings. Those require authenticated smoke tests and paired baseline evaluations, described in the [live validation guide](LIVE_VALIDATION.md) and master plan.

## Provider references

- [Codex CLI reference](https://developers.openai.com/codex/cli/reference)
- [Codex skill evaluations](https://developers.openai.com/blog/eval-skills)
- [OpenAI models](https://developers.openai.com/api/docs/models)
- [Claude Code CLI](https://code.claude.com/docs/en/cli-reference)
- [Claude Code subagents](https://code.claude.com/docs/en/sub-agents)
