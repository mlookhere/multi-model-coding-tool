# Live validation and release gates

This is a source-complete initial candidate, not a production release. The
offline tests use simulated CLI responses, not authenticated model calls.

## 1. Prepare on an authorized machine

Use Python 3.11+ and Git. Install the desired provider CLI by its official
instructions and authenticate it yourself. Verify whether headless runs use
subscription quota, separate credits or API billing. Do not enable premium
models unless you authorize their actual billing. Never paste credentials
into a config, report, issue or chat.

Check out the candidate PR branch locally and install:

    python -m pip install .
    python tests/run.py
    frontier --version

The full required CI matrix must also pass for the candidate commit.

## 2. Create a disposable smoke fixture

Windows PowerShell example (run once per provider, using new directories):

    frontier fixture --name bugfix --provider codex --output "$HOME/frontier-smoke-codex"
    $f = Get-Content "$HOME/frontier-smoke-codex/fixture.json" | ConvertFrom-Json
    frontier doctor --project $f.project --config $f.config

For Claude, substitute claude and a new output directory. Before proceeding,
edit the generated config to match model IDs and effort supported by your
account. Defaults are requested profiles, not guaranteed provider IDs.
For npm installations on Windows without a native executable, configure
provider_command as the absolute interpreter executable and the actual
installed CLI entry script. Do not invoke a .cmd/.bat wrapper.

Doctor should report installed version and required flags. It does not
verify model entitlement or billing. For an initial budget, set max_tokens
to an explicitly acceptable reported-token threshold; it is a soft cap,
not a hard subscription limit. Set require_exact_model only if explicit IDs
and provider telemetry support it.

## 3. Run a real routed task

Only after confirming billing and model access:

    frontier run --project $f.project --config $f.config --task $f.task

Inspect the local result.json and raw provider events. Confirm the plan
and review used the intended frontier profile, implementation used the
intended worker or justified specialist, and the external acceptance script
actually ran. Check requested/observed identity, available effort telemetry,
cache accounting and any unknown usage. If exact identity or effective effort
is not observable, record it as unverified, not proven.

Use the actual run path from the output:

    frontier verify --project $f.project --report <actual-result-json-path>

Verify an approved result is rejected after a code change. Keep all fixture
changes disposable. Do not reset or overwrite unrelated work.

## 4. Compare efficiency

Create a NEW clean fixture (the prior smoke run leaves edits):

    frontier fixture --name bugfix --provider codex --output "$HOME/frontier-pair-codex"
    $f = Get-Content "$HOME/frontier-pair-codex/fixture.json" | ConvertFrom-Json

Configure the authorized model profiles and budget in that config too.
Only when explicitly authorizing multiple live calls:

    frontier benchmark --project $f.project --config $f.config --task $f.task --output "$HOME/frontier-pair-codex-results" --repetitions 2 --authorize-live

Repeat for routine, refactor, feature and security fixtures with fresh output
paths, and for Claude. Compare accepted tasks, raw usage, separately configured
relative weights, cache fields in each run and provider quota/credit deltas if
available. Do not infer subscription savings from raw tokens alone. Preserve
failed/unknown arms; do not cherry-pick successful outcomes. The runner
compares cold-start orchestration, not warm-state memory or adaptive learning.

## 5. Report and release

Record the tested commit, OS, CLI version, requested models/effort, observed
identity/effort if exposed, permission behavior, billing mode, acceptance,
raw/weighted usage and known limitations. Share a redacted summary only;
raw logs may contain code and sensitive provider output.

Release requires all six current-commit CI jobs, authenticated validation
on Windows and at least one Unix platform, both provider adapters, meaningful
paired measurements, and resolution of audit findings. No claim of production
readiness or efficiency percentage before these gates. If an environment
cannot expose a required capability, document the blocker explicitly.
