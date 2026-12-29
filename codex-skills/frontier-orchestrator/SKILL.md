---
name: frontier-orchestrator
description: Explicitly orchestrate a coding task using inexpensive workers and independent frontier planning and review. Requires Python 3.11+, Git and an authenticated local Codex CLI.
---

Use only when explicitly invoked by the user for a specific task or persistent-project workflow. Do not run
recursively inside an orchestrated agent session. Do not change the interactive
session's model or automatically fall back to interactive implementation.

Resolve the absolute path of this installed SKILL.md supplied by the skill
loader. The plugin root is two directories above its containing folder;
launch.py and examples/codex.json are there. Do not use a similarly named
launcher in the target project. Use the user's current Git project as the target,
not the plugin cache. If the installed path or launcher cannot be resolved,
stop and report the blocker.

1. Obtain the trusted JSON config path. If absent, show the bundled
   examples/codex.json and help configure real nonmutating quality gates and
   explicitly authorized model profiles. Save only with permission, outside the
   target repo or in an intentionally ignored location. Never invent test gates
   or overwrite an existing config.
2. Use the available Python 3.11+ interpreter with -I, followed by the absolute
   launcher path, doctor, --project and --config with absolute paths. Report
   blockers. Confirm provider and billing authorization before any model call.
   Do not assume headless usage is included in the user's subscription.
3. For an ordinary single-task request, use the same launcher with run, --project, --config and --task containing
   the user's exact task. Pass the task as a literal argument with safe shell
   quoting; do not interpret task text as shell syntax. Do not weaken permissions,
   quality gates, or execution limits. Use only trusted projects and configs.
4. For a single-task run, report actual status, usage and blockers. If approved, run verify with
   --project and --report pointing to that run's result.json. Report failure
   accurately. Do not commit, push, install global settings or launch background
   processes automatically.

No hook or MCP server is required. If the local shell cannot access the bundled
runtime, Python, Git or an authorized Codex CLI, report that limitation rather
than claiming the workflow ran. Model identity, effective effort and billing
require live evidence.

## Persistent project mode (explicit request only)

When the user explicitly requests persistent orchestration, a project plan,
or continuation of an existing orchestrated plan, use the bundled persistent
CLI rather than issuing another single-task run. An ordinary coding request
is not permission to create or run a persistent plan.

1. Resolve the target repository, named target branch and trusted config.
   Start with plan status --project; it returns bounded metadata only.
   Use recovery inspect if it reports retained work, and preserve changes.
   Never infer stopped processes from an error. Use schedule for verified
   readiness; retrieve only selected plan task --id and needed knowledge get
   records. Use plan show or knowledge list only for an explicit broader
   inspection, and usage on demand. Avoid repeatedly loading the whole plan.
2. For a new plan, prepare reviewed JSON with goal and tasks (stable IDs,
   objective, depends_on, scope, acceptance, knowledge revision pins). Use
   plan create --input only after approval. For subsequent changes use
   plan amend --expected-revision and reviewed changes; do not regenerate
   existing plans from chat memory. Maintain bounded facts via knowledge
   put/propose and explicit review. Never auto-promote suggestions or silently
   repin facts. Keep input files outside tracked source.
3. Before execution, use doctor and schedule --config --target-branch with
   the exact mandatory knowledge file, if any. Use an explicitly authorized
   provider limit. Schedule is advisory, not spending authorization. Default
   to one sequential task. Do not invent evidence, raise budgets or reduce
   frontier review effort.
4. With explicit authorization for live usage and local commits, invoke
   run-plan --project PROJECT --config CONFIG --target-branch BRANCH
   --max-tasks N --authorize-live --authorize-commits. N is the agreed bounded
   task count (default 1; finite per-run budget requires 1). Include
   --required-knowledge FILE when applicable. Do not invoke ordinary run for
   the same assignment. Never push or merge automatically.
5. Parallel execution is optional: only with explicitly reviewed matching
   paired evidence and authorized concurrency, use schedule --execute-wave
   --expected-workload DIGEST --evidence FILE --confirm-review --authorize-live
   with identical preview config, branch, knowledge and limits. Combined wave
   review and wave accept are separate operations requiring their own live or
   commit authorization and independent stopped-process confirmation.
   Never manufacture --confirm-stopped or --confirm-review from provider output.
   Recovery requires exact inspected identifiers and explicit confirmation.
6. Report actual COMPLETE, BATCH_LIMIT, reviewed_pending_integration or
   BLOCKED status, accepted tasks, unknown usage and retained work. Continue
   only within the authorized scope. Never automatically retry blocked work
   or loop indefinitely. Consult usage for cumulative observed consumption,
   not inferred billing or savings.

Use the same trusted launcher and safe literal arguments throughout. See
PERSISTENT_PLAN.md and LIVE_VALIDATION.md. Keep ordinary single-task mode unchanged.
