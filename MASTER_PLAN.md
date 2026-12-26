# Frontier Orchestrator — master plan

Version: 0.1.0 planning baseline | 2026-12-26

## Product objective
Maximize independently verified engineering output per unit of real provider usage. Codex and Claude Code should work with the cheapest reliable execution mechanism; reserve the strongest available model at maximum supported effort for architecture, critical decisions and independent acceptance. Do not confuse raw token counts, API prices and subscription credits. No claimed savings without controlled measurements.

## Initial build strategy
Owner requested a complete initial build before granular issue creation. Seed only the missing plan on main; create dev and a single initial integration branch. Open an initial build PR into dev; no merges with absent, pending, failed or skipped required checks. After implementation and live evaluation, create the control issue and scoped improvement issues, then follow issue/work/<number>-slug/PR discipline. Main remains production until release gates pass.

## Scope and milestones
1. Foundation: Python 3.11+ standard library-first CLI, portable on Windows/macOS/Linux; minimal public interface, strict configuration, explicit project path, safe Git state handling, documented install/upgrade. No service, database server or extra API key required by default.
2. Routing: provider-specific explicit model+effort profiles, no silent fallback, validate capabilities against installed CLI, override candidates when model access changes. Default Codex Luna low, Sol escalation, Astra 6.3 max; Claude Haiku worker, Sonnet escalation, strongest accessible frontier at max (Fable where authorized; Opus otherwise). Access and billing must be confirmed; do not automatically authorize premium credits. Frontier is read-only, workers implement. Never use deprecated advisor as a dependency.
3. Deterministic work: reuse installed tools first, Git/RG/AST/native parsers, test runners, formatters. Compare expected total automation cost (setup + debugging + maintenance + execution + verification) against direct model cost; automate only if beneficial with uncertainty margin. Never generate speculative infrastructure.
4. Context and telemetry: Git-aware evidence, bounded log excerpts, raw logs local/ignored, structured handoffs, content hashes, deduplication, on-demand context, no repeated full-repo scans; track actual exposed usage and cache data separately from estimates. Do not publish prompts, secrets or logs; never represent missing usage as zero.
5. Orchestration: separate CLI sessions; frontier plan -> bounded worker instructions -> configured deterministic gates -> independent frontier review -> repair/escalation with finite attempts -> approval bound to current Git tree/commit and gate evidence. No self-approval, no silent model substitution, no unverified success. Review must see original requirements, actual changes, relevant code and raw evidence when needed. Fail closed on missing/invalid response, gate errors, unknown review, changed snapshot or unavailable model. No auto-commit/push/merge from workers. Preserve changes on failure.
6. Native skills: installable Codex and Claude skills, explicit invocation, compact policy and optional native agent definitions. Prefer external deterministic orchestrator for enforceable sequencing; native skill guidance alone is not enforcement. Avoid globally changing user's default model/settings; no overwriting existing files without consent.
7. Verification: deterministic unit tests, fake-provider integration tests covering valid flow and failures (model mismatch, missing usage, gate failure, stale approval, retries, timeout, malformed output, tool error), portable CI matrix, install smoke tests; no bypass flags in production. Real CLI/account smoke tests on authorized machine; explicit subscription vs API/credits checks.
8. Efficiency evaluation: paired baseline vs routed runs on identical clean fixtures (small edits, refactoring, bug fixes, cross-module feature, security regression); measure accepted-task usage, cache, retries, tool calls, elapsed time and objective quality. Report raw vs weighted usage separately, failures included, no synthetic savings claims. Tune defaults only with evidence.
9. Release and audit: documentation, sample configuration, security limitations, supported CLI versions, reproducible tests, full independent code review, human validation if credentials/CLIs unavailable, then release. Create improvement issues after initial complete pass.

## Acceptance criteria
- Both provider adapters are implemented and CLI behavior documented against official sources; live authenticated execution is separately verified, not inferred from mocks.
- No costly model is used for mechanical tasks; frontier handles planning and review, with bounded retries. Worker changes cannot be accepted by worker testimony alone.
- A nonzero failing gate, missing required gate, reviewer rejection, stale snapshot, malformed output or unavailable model prevents acceptance.
- Budget limits are bounded and fail closed where telemetry is required; unknown telemetry is labeled explicitly. No claims of hard subscription caps when provider does not expose them.
- Automation estimator supports break-even with explicit uncertainty; existing deterministic tools are preferred.
- Logs/state stay local and ignored, sensitive inputs are not committed; no shell injection or permission bypass by default. Only trusted local project/config should be executed; CLI sandbox limitations are documented.
- CI passes on Windows/Linux/macOS and test suite exercises failures. Full authenticated end-to-end tests and efficiency comparisons are required before claiming production-ready or measured savings.

## Sources to recheck during implementation
- https://developers.openai.com/api/docs/models
- https://developers.openai.com/api/docs/guides/reasoning
- https://developers.openai.com/codex/
- https://developers.openai.com/blog/eval-skills
- https://code.claude.com/docs/en/cli-reference
- https://code.claude.com/docs/en/sub-agents
- https://code.claude.com/docs/en/advisor (deprecated; do not depend on it)

## State
Initial implementation remains in PR #1 into dev, on work/initial-build. The planned CLI, model routing, authorized automation, bounded context, adaptive repair routing, paired benchmarks, five fixtures, provider subprocess tests and native skill installation tests are implemented. Audit fixes cover local locks, hidden index entries, Gitlinks, complete gate evidence, protected files, duplicate rejected reviews, usage isolation and fail-closed example gates. Optional per-action economic estimates are now enforced by deterministic eligibility filtering before planning; unestimated existing actions remain explicitly preauthorized. A live-validation guide records the remaining human validation steps. Current-head CI must pass all six jobs before merging; no pending job counts as green. Live provider access, actual selected models/effort, billing and comparative savings remain unverified. No Codex or Claude CLI is installed in the execution environment used for this audit. Granular issues and control issue remain deferred per the owner's initial-build exception until the full pass and live evaluation; label creation is not exposed by current connectors.

Native Claude plugin and marketplace packaging correction: the previous RC1 ZIPs were Python source distributions, not Claude plugin uploads. The marketplace manifest, matching plugin manifest, explicit root skill, bundled launcher, structural tests and official CLI validation gate are now included. The initial integration PR remains open until the updated CI matrix passes.

Marketplace v0.1.2 adds a real Claude CLI local marketplace install/discovery/uninstall smoke gate in an isolated user profile, and uses the documented plugin-root launcher substitution. No provider model calls are required for this installation test. Remote marketplace and authenticated workflow validation remain distinct.

Runtime compatibility v0.1.3: real CLI probe found Claude 2.1.352 omits the documented --max-turns flag from help. Preserve the flag and fail closed unless an exact missing-argument parser diagnostic proves recognition. Add regressions for unsupported, ambiguous and zero-exit probes, plus pinned real Claude/Codex doctor to the existing required Linux job. No authenticated provider calls or paid usage in CI. Revalidate the entire matrix after this material bug fix.

Native marketplace v0.1.5: shared Claude and Codex runtime, separate explicit-invocation skills and native manifests; actual remote installation and installed-cache checks passed on Linux and Windows. The full exact-head PR matrix remains required.

Worker blockers v0.1.6: an independently reported live run ended BLOCKED after a correct edit because the plan asked shell-restricted Claude workers to run tests. The planner now receives configured gates and leaves commands to the engine; workers report only genuine implementation blockers. Existing permissions, deterministic gates and independent review remain mandatory. Regression exercises prompt policy, successful gate execution, review and approval verification. Preserve both native marketplaces. Authenticated execution and comparative efficiency still require live validation.
