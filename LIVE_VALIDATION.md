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

## 6. Persistent orchestration comparison (candidate M9)

Use a full checkout containing the pinned v0.1.6 tag commit and the final
candidate, not an older installed launcher. The following PowerShell commands
prepare a fresh two-phase fixture without any model invocation:

    $runtime = (Get-Location).Path
    $launcher = Join-Path $runtime "launch.py"
    $fixtureDir = Join-Path $HOME "frontier-plan-codex"
    python -I $launcher fixture-plan --provider codex --output $fixtureDir
    $f = Get-Content (Join-Path $fixtureDir "fixture.json") | ConvertFrom-Json
    python -I $launcher doctor --project $f.project --config $f.config

Review the generated config and authorized model IDs, reasoning effort, CLI
version and actual billing. Keep all gates and the protected acceptance file
unchanged. Do not run the next command unless you authorize all model calls and
commits in the disposable benchmark clones. This benchmark refuses enabled
token budgets rather than bypassing them; use the smaller single-task smoke
first if you need a soft cap. There is no guaranteed hard cost limit.

    python -I $launcher benchmark-plan --project $f.project --config $f.config --target-branch $f.branch --required-knowledge $f.required_knowledge --follow-up $f.follow_up --expected-trees $f.expected_trees --include-frontier-baseline --legacy-source $runtime --output (Join-Path $HOME "frontier-plan-codex-results") --repetitions 3 --authorize-live --authorize-commits

Repeat with fresh directories for Claude. The four arms use identical task
requirements and protected gates, compare independently precomputed phase
trees, and retain every run including unsuccessful ones. Review
persistent-benchmark.json, per-arm receipts and provider logs locally. A failed
or missing phase is not a success; fixture-provider runs are not live evidence.
The benchmark checks exact output, not the only possible valid solution for
arbitrary software projects.

Execution-only usage is not a net project savings claim. To include externally
incurred plan/knowledge setup and maintenance, inspect the schedule preview
with provider-limit 2, bind a reviewed overhead manifest to its workload and
settings digests, and to the follow_up_plan_sha256 in the benchmark manifest
(or null for single-phase). Supply distinct dedicated usage-ledger repositories
for every charged phase/arm/repetition, or explicitly attest that no model calls
were used, plus reviewed durations. See PERSISTENT_PLAN.md for the format.
Run a new experiment with --overhead FILE --confirm-overhead-review. Do not
substitute invented zero costs. Missing or unknown overhead suppresses net
reductions. Multi-phase runs never export single-wave scheduling evidence.
Even with exact outputs, compare actual provider quota/credit deltas separately
and report any unverified effort, cache, billing or external usage.

## Native Claude quota regression (no model calls)

From a normal terminal, not inside Claude, run:

    python benchmarks/native_usage_audit.py "PATH_TO_CLAUDE_PROJECT_LOG_DIRECTORY" > native-usage.json

Choose the relevant directory beneath ~/.claude/projects (Windows: $HOME/.claude/projects), containing the project's session JSONL files and session subfolders. The default interval is the last 48 hours; --since and --until accept ISO timestamps with explicit UTC offsets. Output groups hourly native main/subagent observations, separates cached and uncached token fields, counts dispatches/messages and warns about repeated exact assignments or common edit paths. Only counts and model IDs are printed; no code, prompts, project paths or transcript identifiers are emitted. Local transcript coverage and format are best-effort; unknown usage remains explicitly unknown. Stop Claude or use a completed interval for stable logs. This is not a quota export, and independent overlapping edits can be valid. Compare the same accepted work, quota window and effective model/effort before changing native routing. User target is 30–50% lower total quota, not just faster wall time or lower worker tokens.

### Native Claude efficiency acceptance (candidate)

Use the same repository-only marketplace registration in separate clean test
profiles for the pre-update release and candidate, with the actual installed
revision recorded. Start fresh comparable sessions using the same main model,
effort, permissions and accepted tasks. Do not invoke the explicit run skill
for this native experiment. Verify that ordinary requests discover and select
the candidate's implementation-worker when appropriate, that Haiku actually
runs it, and that the parent retains full frontier reasoning and reviews the
result. Test a coherent overlapping-file task and independent work; look for
duplicate dispatches, unnecessary context forks, overlapping edit attempts and
repeat reviews. A single bounded worker is preferred unless additional workers
demonstrably reduce total consumption. Compare actual subscription quota deltas
over comparable windows, total host/agent usage, cache categories, failures and
accepted outputs. Use the content-free native transcript audit for historical
comparison. Do not promote based only on package discovery or synthetic tests.

### Distinguish context reuse from repeated startup

The native audit format 2 includes recorded peak input size (uncached input
plus cache reads and writes), count of recorded requests with at least 100k
input tokens, delegation prompt bytes, inter-agent message bytes, explicit
resume/fork argument counts and dispatches without prompts. These are
observations, not estimates of quota or proof of successful resume. Modern
Claude Code may resume by SendMessage to an existing agent ID; the message
alone does not establish whether the worker was already running. See
https://code.claude.com/docs/en/sub-agents#resume-subagents. Reuse a related
worker with a short delta when its retained context is useful; a large stale
history can cost more than a focused fresh worker. Do not copy the parent
conversation into workers by default. Compare the parent and agent context
sizes and calls per accepted workload; keep reasoning and verification fixed.

### Compact historical comparison

Run the audit from an ordinary terminal; no plugin invocation or model calls
are needed. For a smaller report, add --summary-only. To compare two known
intervals from the same project directory, supply --baseline-since and
--baseline-until alongside --since and --until (explicit UTC offsets).
The earlier interval must end at or before the later interval begins.
The output contains two separate aggregate observations, exact time windows,
per-model peak and mean recorded input, counts and unknown coverage. It does
not calculate a subscription quota ratio or infer matched work. Empty windows
contain no observed models and must not be interpreted as zero consumption.
Do not upload raw transcripts; share the aggregate JSON only after reviewing
it. The audit runs locally with Python 3.11+ and requires no model credentials.

### Windows: aggregate report without locating individual project folders

With Python 3.11+ installed, open ordinary PowerShell (outside Claude) in the
diagnostic script's directory and run:

    python -I .\native_usage_audit.py --all-projects --summary-only > "$HOME\native-usage.json"

This explicitly scans immediate local project directories under the
configured Claude directory (CLAUDE_CONFIG_DIR if set, otherwise
~/.claude/projects). A specific projects root can be supplied before
--all-projects if the desktop installation stores logs elsewhere.
The report exports aggregate counts, not project names or transcript paths.
Use a single project directory for a matched-project comparison. The
machine-wide scan is broader and cannot establish the workload was the same.
Directory and file links/reparse points are skipped; message IDs are
deduplicated across scanned logs, and same-named sessions in separate
projects remain distinct for edit-overlap analysis. Missing directories
fail explicitly; no observed records does not mean zero usage. Inspect the
JSON before sharing; no files are uploaded by the script.

### Collect the diagnostic from Claude Desktop or Claude Code

After the candidate is validated and released, the existing marketplace
plugin exposes /frontier-orchestrator:usage-audit. Select it explicitly in
a local Code session to scan the last 48 hours of retained local project logs
and save a new aggregate JSON report in your home directory. The command
runs the bundled Python audit with --all-projects --summary-only --save-report
and returns only the file path. It never reads the report into the model,
uploads data, changes settings, launches an agent, or starts the standalone
orchestrator. It requires Python 3.11+ and normal shell permission. The
interactive skill invocation itself may consume a small amount of Claude
usage; the Python calculation consumes no model calls. No background hooks
are installed. If Claude is at its usage limit, use the existing terminal
diagnostic instead. Desktop-specific behavior still requires local validation.
