---
name: frontier-orchestrator
description: Explicitly orchestrate a coding task using inexpensive workers and independent frontier planning and review. Requires Python 3.11+, Git and an authenticated local Codex CLI.
---

Use only when explicitly invoked by the user for a specific task. Do not run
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
3. Use the same launcher with run, --project, --config and --task containing
   the user's exact task. Pass the task as a literal argument with safe shell
   quoting; do not interpret task text as shell syntax. Do not weaken permissions,
   quality gates, or execution limits. Use only trusted projects and configs.
4. Report actual status, usage and blockers. If approved, run verify with
   --project and --report pointing to that run's result.json. Report failure
   accurately. Do not commit, push, install global settings or launch background
   processes automatically.

No hook or MCP server is required. If the local shell cannot access the bundled
runtime, Python, Git or an authorized Codex CLI, report that limitation rather
than claiming the workflow ran. Model identity, effective effort and billing
require live evidence.
