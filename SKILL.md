---
name: run
description: Explicitly invoke the bundled Frontier Orchestrator for token-efficient coding with independent frontier planning and review. Requires local Python 3.11+, Git and an authenticated Claude Code CLI.
disable-model-invocation: true
argument-hint: "[task]"
---

Use only for the explicit task or persistent-project request supplied by the user: $ARGUMENTS

The installed plugin includes the orchestrator runtime. Run its bundled launcher
with the shell tool, not a nested interactive Claude session. The launcher path
is from the plugin installation directory: "${CLAUDE_PLUGIN_ROOT}/launch.py".
Use the current project root, never the plugin's installation directory as the
target. Python 3.11+ and Git must be present. No pip installation is necessary.

1. Obtain the user's trusted JSON configuration path. If none exists, show the
   bundled ${CLAUDE_PLUGIN_ROOT}/examples/claude.json and help configure a real nonmutating test
   command and the explicitly authorized model profiles. Save a new config
   outside the project or in an intentionally ignored location only with
   permission. Do not invent gates or overwrite an existing config. Do not
   assume the bundled default model aliases are entitled or that headless
   execution uses subscription quota.
2. Run the bundled launcher with doctor, --project <absolute project directory>
   and --config <absolute config path>. Report any blocker. Confirm provider
   and billing authorization before starting model calls.
3. For an ordinary single-task request, run the same launcher with run, --project, --config and --task containing
   the user's exact task. Pass task text as a literal argument using safe shell
   quoting; never evaluate task text as shell syntax. Use the platform's
   available Python 3.11+ interpreter with the -I flag. Do not invoke another model or use
   interactive implementation as a fallback.
4. For a single-task run, report the actual result, usage and blockers. If approved, run verify with
   --project and --report pointing to that run's result.json. Do not commit or
   push automatically. If verification fails, report it.
5. Do not run this skill recursively from an orchestrated agent session.

This skill does not change default Claude models or bypass permissions. No hooks,
background services, automatic model calls or global configuration changes are
installed. The independent runtime executes configured gates directly, so use
only trusted projects and configs. Live model identity, effort and billing must
be verified on the user's machine.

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
