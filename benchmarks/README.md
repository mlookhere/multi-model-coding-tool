# Paired efficiency evaluation

Do not publish estimated savings as measured results. For each fixture (routine edit, refactor, cross-module feature, bug fix and security regression), start two identical clean worktrees at the same commit. Use an identical task, acceptance criteria and external deterministic tests. Run a frontier-only baseline and the orchestrator independently, alternating order to reduce cache/order bias. Record exact requested/effective models when exposed, raw input/output/cache counts, provider billing/credits when available, elapsed time, failures, repairs, and independent quality result. Report every attempted task including failures and unknown usage. Repeat across both providers and multiple tasks. Never compare raw tokens to subscription credits as though they are interchangeable.

Before claiming a production release, verify authenticated headless CLI access, supported flags, exact model resolution and effort, billing authorization, permission behavior, and representative real runs on Windows and at least one Unix platform. Record provider versions and limitations. No actual baseline measurements exist yet.

## Reproducible local runner

Use a clean, committed fixture repository and a trusted config containing the same
meaningful nonmutating gates for both arms. Prefer external acceptance tests that
agents cannot change. The output directory must not exist and must be outside the
source repository.

```sh
frontier benchmark --project /path/to/fixture --config /path/to/config.json --task "Implement the specified change" --output /path/to/new-results --repetitions 2 --authorize-live
```

This explicitly consumes real provider usage. Each pair uses two separate fresh
local Git clones at the same revision, alternating order across repetitions.
Both arms use the same frontier planning and independent review, gates, repair
limit and token budget. The baseline uses the selected frontier model for every
implementation attempt, without deterministic action shortcuts. The routed arm
uses the usual inexpensive workers and trusted actions. Persistent context and
adaptive history are disabled in both arms for a cold-start comparison.

The runner preserves each clone and its complete local logs. It writes a manifest
after every attempted arm, including failures, with approval counts, reported
raw usage, optional user-weighted usage, elapsed seconds and run paths. A failed
or unknown-usage comparison has no reported savings ratio. The command returns
nonzero if any arm fails acceptance. This is a controlled comparison against the
same orchestration using only frontier models, not a comparison to arbitrary
interactive usage. Provider-side caches and nondeterminism may still affect results.
Use multiple fixtures and repetitions before drawing conclusions. No actual live
benchmark has been run by CI.

## Standard fixtures (no model usage to prepare)

```sh
frontier fixture --name bugfix --provider codex --output /path/to/new-fixture
```

The command creates a clean committed source repository, a sibling acceptance script,
a provider config, and a fixture manifest containing the exact task. Read fixture.json,
then pass its project, config and task to the benchmark command above. Use a different
output directory for each fixture and for the benchmark results.

Available scenarios: routine (JSON edit with an intentionally preauthorized deterministic
action), refactor (shared validation), feature (cross-module discount calculation),
bugfix (pagination), security (safe file access). The acceptance script is outside
both worktrees and identical across arms. Its original SHA-256 is pinned in the fixture config and checked during execution and approval verification. It is not a tamper-resistant sandbox:
use OS isolation for untrusted agents. Windows symlink tests run only where the
account can create symlinks. Baselines intentionally fail acceptance; CI verifies
both failing baselines and independently written passing reference implementations.
These small fixtures are reproducibility checks, not proof of large-project savings.
