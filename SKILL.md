---
name: run
description: Explicitly invoke the bundled Frontier Orchestrator for token-efficient coding with independent frontier planning and review. Requires local Python 3.11+, Git and an authenticated Claude Code CLI.
disable-model-invocation: true
argument-hint: "[task]"
---

Use only for the explicit task supplied by the user: $ARGUMENTS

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
3. Run the same launcher with run, --project, --config and --task containing
   the user's exact task. Pass task text as a literal argument using safe shell
   quoting; never evaluate task text as shell syntax. Use the platform's
   available Python 3.11+ interpreter with the -I flag. Do not invoke another model or use
   interactive implementation as a fallback.
4. Report the actual result, usage and blockers. If approved, run verify with
   --project and --report pointing to that run's result.json. Do not commit or
   push automatically. If verification fails, report it.
5. Do not run this skill recursively from an orchestrated agent session.

This skill does not change default Claude models or bypass permissions. No hooks,
background services, automatic model calls or global configuration changes are
installed. The independent runtime executes configured gates directly, so use
only trusted projects and configs. Live model identity, effort and billing must
be verified on the user's machine.
