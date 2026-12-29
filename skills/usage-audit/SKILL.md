---
name: usage-audit
description: Manually export aggregate Claude usage for the last 48 hours across local projects.
disable-model-invocation: true
---

Only run when explicitly selected by the user in a local Code session.
This scans all locally retained Claude project logs and saves aggregate
counts in a new JSON file in the user's home directory.

Use the available Python 3.11+ interpreter with the normal shell permission:

```sh
python -I "${CLAUDE_PLUGIN_ROOT}/benchmarks/native_usage_audit.py" --all-projects --summary-only --save-report
```

Run once; report the returned local file path or actual error. Do not read the report
into the conversation, inspect raw transcripts, upload anything, invoke another
agent, change settings, or run the orchestrator. Ask the user to review the
JSON before sharing it. If Python or local logs are unavailable, report the
blocker. Do not retry automatically.
