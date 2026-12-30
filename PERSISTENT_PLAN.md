# Persistent orchestration upgrade

The published v0.1.6 preview remains unchanged. Build the upgrade on dev, retaining the existing single-task path and independent frontier review. Optimize total observed usage per accepted task, not agent count. No savings claim without measured evidence.

## Roadmap

1. Shared project knowledge: stable IDs, revision-checked updates, source invalidation, bounded deterministic retrieval, cross-worktree persistence.
2. Versioned task graph: validate IDs, dependencies, cycles, contracts, scopes and acceptance; update changed tasks without regenerating the whole plan.
3. Dynamic agent identities and task leases: no fixed pool size, identity separate from model, reassignment with fencing tokens and bounded recovery.
4. Deterministic dispatcher/context assembly: assign ready tasks, include only mandatory rules, exact task and relevant pinned knowledge; explicit requests for extra context; no AI scheduling calls.
5. Knowledge lifecycle: reviewed proposals, invalidation on source/contract changes, authoritative user requirements vs source-bound advisory facts, versioned amendments and recovery.
6. Isolated concurrent worktrees: conservative conflict detection; parallelize independent work only, integrate in dependency order and re-run independent review and gates on combined evidence.
7. Recovery: persisted assignments, bounded retries and crash recovery without accepting stale agent results; no duplicate active writers.
8. Usage-aware batching and concurrency: account for duplicated context, cache, repairs, provider limits and setup/maintenance; start conservatively, tune only from evidence.
9. Multi-task benchmark: compare ordinary single-session, v0.1.6 and persistent routing, fresh and warm projects; identical acceptance criteria and quality review. Include failed work, setup and maintenance usage; separately report raw tokens, weighted usage, billing and elapsed time.

## M1: knowledge commands

The standard-library SQLite store lives in the Git common directory at frontier-orchestrator/knowledge.sqlite3. Linked worktrees of the same local clone share it. Separate clones and machines do not automatically synchronize it. It is not committed, a network service, or a security boundary against untrusted processes with the same OS privileges. Do not store credentials or secrets. Back up using SQLite's backup facilities, not copying a live database indiscriminately.

Stable lowercase IDs such as requirements.login or architecture.api support explicit lookup. A put without sources is operator-declared, not source-verified. A source-bound put requires a clean worktree and fingerprints up to eight tracked regular files using the existing Git-aware context code. A get from a worktree whose referenced files differ refuses stale content. Fingerprints do not prove a statement is semantically true or that all dependencies were declared. Agent-generated content must be reviewed before an operator promotes it.

Examples (run from the target project; text files may be outside it):

    frontier knowledge put --id requirements.login --text-file requirements.md
    frontier knowledge put --id architecture.api --text-file api-note.md --source src/api.py
    frontier knowledge list --prefix architecture. --limit 20
    frontier knowledge get --id architecture.api --revision 1
    frontier knowledge put --id architecture.api --text-file updated-note.md --source src/api.py --expected-revision 1

Put defaults to create-only (expected revision 0). Updates require the current revision and are transactional. Get can require an exact revision. List returns metadata only, with next_after cursor for pagination; it does not inject full knowledge bodies into context. Text is bounded to 8192 UTF-8 bytes per entry. No model calls occur.

M1 supplies a CLI and library foundation, not an automatic memory writer, agent scheduler or token reduction measurement. Existing model execution continues unchanged until M4 integrates selective context. The database is local and mutable, not a signed audit log or immutable revision history.

## M2: versioned master plan

The plan is stored in plan.sqlite3 alongside the shared knowledge database in the Git common state directory. It is a single active plan per local clone, with stable task IDs and explicit plan/task revisions. Creating a plan is create-only. Amendments are transactional upserts guarded by an expected plan revision. Changed tasks and transitive dependents receive new task revisions; unrelated tasks retain their revisions. Changing the goal invalidates every existing task. Cycles, missing dependencies, duplicate JSON keys and oversized input are rejected.

Example initial plan.json (outside the worktree if desired):

    {
      "goal": "Build the application",
      "tasks": {
        "api": {
          "objective": "Implement the API",
          "depends_on": [],
          "scope": ["src/api"],
          "acceptance": ["Existing tests and API acceptance tests pass"],
          "knowledge": {"architecture.api": 1}
        }
      }
    }

Commands:

    frontier plan create --input plan.json
    frontier plan list
    frontier plan task --id api
    frontier plan amend --input changes.json --expected-revision 1
    frontier plan show

An amendment document has a changes object mapping task IDs to complete task definitions (without revisions), and optionally a goal string. Create/amend return compact revision and task-count metadata. List returns only task IDs, revisions and dependencies. Task returns a single definition; show explicitly returns the whole plan. No model calls occur. The graph is limited to 1,000 tasks and serialized plan storage to 8 MB. These are plan-size guards, not a fixed agent-pool size.

Scopes and acceptance criteria are declarations at this stage, not a sandbox or executable approval gate. Knowledge references are pinned IDs/revisions, not automatically loaded yet. No CLI command marks tasks verified: only a trusted verification/integration path may issue completion receipts in later milestones. The ready-task library function assumes its supplied revision map comes from that trusted path. Task deletion, automatic agent execution and scheduling are not implemented in M2. Runtime token savings are not measured.

## M3: agent identities and task reservations

The registry uses the same Git-common plan.sqlite3 database as the master plan so task revision checks and assignment writes share one transaction. Agent identities are generated on demand and reusable; they are independent of provider, model, or task. A task and an agent can each have at most one active reservation. A reservation contains the task revision, unique fencing token and expiry.

The trusted supervisor uses AgentRegistry.register(), claim(), current(), renew(), inspect(), release() and list(). Claim, current and renew reject nonexistent or stale task revisions. An unrelated amendment does not invalidate a reservation; changing its task, a transitive prerequisite or the global goal does. Inspect retrieves the reservation for supervisor recovery, even if its revision or lease is stale. Release requires explicit confirmation that the old writer is stopped; expired or invalidated leases remain reserved until release. List exposes compact metadata, not fencing tokens.

This is a local coordination API, not an agent launcher, authorization boundary, or completion gate. Lease expiration is based on wall-clock time and cannot establish process termination. A claim reserves an existing task revision but does not decide whether dependencies have passed; the dispatcher will do so with trusted verification receipts. Rechecking a lease is a snapshot, not proof that a later result is still current. Final acceptance must check the reservation and authoritative plan in the same transaction as any future receipt write. No model calls occur.

## M4: selective context and deterministic preparation

The compiler produces one compact JSON packet for an active agent: identity, project goal, exact task revision, scope, acceptance and pinned knowledge. Required knowledge supplied by a trusted supervisor is deduplicated with task pins. Missing, conflicting, stale or oversized context blocks preparation. The default budget is 24,000 UTF-8 bytes, configurable up to 64,000 bytes; neither value represents measured tokens.

The registry's reserve_next selects an unreserved ready task using the existing topological order, reuses an idle identity or creates one on demand, and reserves the task in the same plan transaction. Expired reservations are excluded from selection until a supervisor confirms the old process stopped. prepare_next compiles context and releases the reservation if preparation fails before launch. revalidate recompiles the packet immediately before launch; a changed packet is rejected.

These are supervisor-only library primitives, not a public command for marking work complete. The verified revision map must come from trusted verification, not an agent's assertion. Persistent trusted receipt issuance, provider execution, scope enforcement and independent review integration remain outstanding. Preparation is a snapshot, not a cross-store lock or acceptance gate. Never send the supervisor-only PreparedAssignment object to a model; send only its context field.

### Prepared assignment execution

Engine.run_assignment accepts a supervisor-prepared assignment and revalidates its context and lease before execution, before each attempt, before independent review, and before local approval. It reuses the existing bounded repair loop, configured gates, protected acceptance inputs, usage accounting, and max-effort frontier review. It skips the per-task frontier planning call and sends the compiled assignment rather than separate repeated task and plan payloads. The original single-task run path is retained. Automatic deterministic action selection and advisory context-cache hints are not applied to this path yet.

The engine rejects tracked, staged and nonignored untracked changes outside the declared assignment paths; this is a post-edit check, not a process sandbox. Source-bound knowledge that becomes stale during a task blocks approval conservatively, even when the change was intended. M5 will address controlled knowledge revision. A local APPROVED report does not issue a persistent completion receipt, release the reservation, integrate code, or unlock dependent tasks. The supervisor still owns lifecycle and trust decisions. No public CLI invocation is exposed for this path until receipt and lifecycle integration is ready.

### Durable local review receipts

The prepared execution request binds the exact reservation through its SHA-256 digest (not the raw fencing token). The trusted supervisor may record a local review receipt after the engine returns. The receipt recorder uses the existing evidence verifier, compares the original assignment and trusted settings, checks scope, revalidates knowledge, and checks the authoritative task revision and active lease inside the same plan transaction as receipt insertion. It refuses changed evidence or replay under a new reservation. Re-recording identical evidence is idempotent. Historical receipts can be retrieved by lease digest.

The status is reviewed_pending_integration, not completed. The reservation stays active, and no receipt is added to the dependency-ready map. Integration must establish that the reviewed code is present on the target branch and pass the required combined checks before completion is recorded. This is local trusted-supervisor evidence, not protection against malicious same-user modification of SQLite or logs. Knowledge validation remains a cross-store snapshot, not an atomic lock over all state. There is no public receipt-minting command.

### Exact linear integration validation

Local review receipts now capture a prospective Git tree through an isolated temporary index, without staging the real worktree or committing. Capture requires unstaged reviewed edits; normal Git clean filters apply and content-addressed objects may be written. The existing reviewed evidence is checked before and after capture.

The supervisor explicitly commits the reviewed work, then calls validate_integration with its trusted settings, named local target branch and confirmation the worker stopped. The target must be clean, the direct child of the reviewed base, and its full tree must equal the captured tree. Every configured gate runs again on that exact commit, with protected-input, source stability and lease checks. The integration receipt is persisted transactionally with the current task revision and reservation. No automatic commit, merge or push is performed.

This deliberately supports only exact linear integration, not concurrent merges or rebases. The status is integration_verified_pending_completion; no dependencies are unlocked until the completion ledger and target history validation are implemented. The local target branch and supervisor's stopped-process assertion are trusted inputs. This is not a sandbox or an adversarially tamper-proof log.

### Authoritative completion and dependency progression

The trusted supervisor calls complete_integration to rerun the exact linear integration checks and every configured gate, then atomically record completion and release the current reservation. Completion requires the task to be dependency-ready according to the durable ledger, not a model-provided revision map. prepare_verified_next derives its eligible task revisions from that ledger within the reservation transaction and compiles only the selected context.

Historical completions are eligible only on the named clean target branch, with matching task revisions, trusted settings and required knowledge pins, a reachable reviewed commit, unchanged declared scope since that commit, and currently valid knowledge. Changed scope or stale pins conservatively invalidate the earlier completion; this may require re-review. The low-level prepare_next remains a trusted-supervisor primitive for tests and isolated preparation, not an authoritative completion endpoint.

Git and knowledge checks are snapshots; this is not an atomic lock against external writers or a guarantee of semantic independence. Only a single local linear integration path is supported at this stage. Actual process lifecycle, automatic commit orchestration, parallel integration and user-facing multi-task launch remain outstanding. No provider calls are required for bookkeeping.

### Sequential supervisor and CLI

The bounded run-plan command connects the persisted master plan, ledger-derived reservation, selective context, existing assignment engine, local review receipt, exact-tree commit, and verified completion. It requires explicit authorization for real provider usage and local Git commits. The operator supplies the exact current local target branch and trusted configuration:

    frontier run-plan --config /absolute/path/config.json --target-branch feature --max-tasks 2 --authorize-live --authorize-commits

An optional --required-knowledge JSON file supplies mandatory ID/revision pins. The command never pushes, merges, resets or discards changes. It retains blocked assignments and stops before starting another task; interrupted work requires supervisor recovery. Existing active reservations prevent sequential launch. The supervisor supports trusted synchronous providers that leave no background writers; process containment and automatic interruption recovery are not implemented. Local commit hooks remain enabled and altered commit trees are rejected during integration. A failed post-commit gate retains the commit and reservation without marking completion.

A batch is bounded to 1–100 tasks (default 1). A finite configured token budget currently requires a single-task invocation; multi-task cumulative budgeting is deferred. BATCH_LIMIT means the bounded batch succeeded but work remains; COMPLETE means the current ledger covers the plan. No model calls are made to select or prepare assignments. The original single-task path remains available. This is a linear local workflow, not parallel execution, and authenticated provider validation remains outstanding.

## M5: reviewed knowledge lifecycle

Pending proposals capture source-bound advisory facts without publishing them into active context. Only architecture.* and facts.* IDs are eligible; proposals cannot replace source-free operator declarations. Promotion requires an explicit trusted review decision, the exact expected current knowledge revision and unchanged source fingerprints. Rejection is durable. Current and superseded revisions are retained from this migration forward; earlier overwritten revisions cannot be reconstructed.

Example (trusted operator/supervisor):

    frontier knowledge propose --id architecture.api --text-file note.md --source src/api.py --expected-revision 1
    frontier knowledge proposals
    frontier knowledge proposal --id PROPOSAL_ID
    frontier knowledge approve --id PROPOSAL_ID --confirm-review
    frontier knowledge history --id architecture.api
    frontier plan repin --id architecture.api --from-revision 1 --to-revision 2 --expected-revision 1

Use knowledge reject with --confirm-review instead to reject a proposal. Promotion changes the active revision, not the plan. Repin explicitly advances only matching old pins and invalidates dependent task revisions using the existing plan CAS. Unrelated task revisions and leases remain unchanged. Old pinned facts fail closed until amended; required-knowledge files must be updated explicitly by the trusted operator. Separate SQLite stores mean promotion and repinning are not atomic together; a concurrent new promotion can make a pin stale, but dispatch will refuse it rather than follow latest automatically. Historical metadata is not active knowledge. No model calls or automatic semantic approval are involved.

### Historical recovery

Use knowledge inspect-revision --id KEY --revision N to inspect a historical record without using it as active context. To restore an explicitly reviewed older record, use knowledge restore --id KEY --revision N --expected-revision CURRENT --confirm-review. Restoration creates CURRENT+1, not N: old leases and receipts cannot become valid merely because the text was restored. Source-bound historical facts require the original source fingerprints to match a clean worktree; otherwise submit a new reviewed proposal. Restore is an operator action, not an agent approval mechanism. Repin tasks separately using the new revision. Earlier revisions lost before the history migration cannot be recovered.

### Intentional changes to source-bound facts

A trusted plan author may add an optional historical_knowledge map of exact advisory source-fact IDs/revisions to a task that deliberately changes those sources. This map is separate from active knowledge and mandatory pins, and cannot overlap either. It accepts only source-bound architecture.* or facts.* revisions. Historical entries are labeled non-authoritative baseline context; the worker and independent reviewer must verify current source and meet the same acceptance criteria and real gates. Normal active knowledge remains strictly checked throughout execution. Existing task definitions without this optional field are unchanged.

For example, set historical_knowledge to {"architecture.api": 1} on the API migration task and keep a current knowledge pin on dependent tasks. The migration can complete only with the ordinary independent review and exact integration gates. Its completion binds historical record digests. After the source changes, dependent tasks using old active pins remain blocked until a trusted operator promotes a reviewed updated fact and repins those tasks. Historical pins are intentionally not advanced by repin. No automatic promotion, stale current-fact substitution or weakened gate is allowed.

## M6: isolated concurrent worktrees (foundation)

A deterministic wave selector chooses only dependency-ready tasks from the verified completion ledger. It serializes overlapping declared paths (including ancestor/descendant and case-insensitive matches) and shared explicit knowledge keys. A trusted supervisor sets a bounded limit of 1–16; this is a safety cap on a wave, not a fixed number of agents. It reserves the wave in a single plan transaction and refuses to start another while any existing reservation remains.

Each reserved assignment can be provisioned in a fresh detached Git worktree under the Git-common state directory, outside the target checkout. It is bound to its exact lease, base commit, path, and task revision. The provisioning record is persisted before Git creates the worktree. Failure retains the reservation and path for recovery; no automatic removal or reuse occurs. The original target branch is not changed. This is filesystem separation, not a sandbox against code with the same user privileges.

The first increment does not launch parallel providers or integrate a wave. Declared write scopes do not prove semantic independence; combined independent review and nonmutating gates on integrated evidence are required before dependency completion. Shared mandatory knowledge, actual changed paths, stale leases, and target movements require further combined integration checks. The sequential run-plan command remains unchanged.

### Concurrent execution (pre-integration)

The internal run_wave supervisor reserves and provisions the entire wave, acquires the same shared supervisor lock as sequential execution, and uses one synchronous provider instance per isolated worktree. A transaction fences each worktree's prepared-to-running transition by lease, task revision, exact path, base and detached state. Duplicate starts and cross-worktree substitution are rejected. Paths now use independent random IDs instead of exposing the lease token in provider-visible working directories.

Each worker executes the existing gates and independent review, then records verified local review evidence. Both approved and rejected work remain reserved and unintegrated. A reviewed wave is not a completed plan; no commits, dependency unlocks or cleanup occur here. A finite token budget permits only one worker until cumulative parallel budget accounting exists. Failures preserve worktree state for recovery, and exceptional termination is not inferred to prove a process has stopped. No public parallel CLI yet; combined integration review and final acceptance are still required.

### Exact combined candidate construction

The trusted supervisor explicitly confirms all wave processes stopped and reconstructs the entire active wave from durable assignment/worktree records and local review receipts. Each assignment must remain current and dependency-ready; original review evidence, trusted settings, exact base and detached worktree are revalidated. A temporary Git index combines disjoint reviewed trees using read-tree and write-tree. The resulting raw tree diff must equal the exact union of reviewed changes, including modes and blob identities; case/ancestor overlaps, out-of-scope paths, nonregular changes, binary or oversized evidence block assembly. The main checkout, index, branch and reservations are unchanged. The candidate is combined_pending_review, not integrated or completed. No model call is needed for this step. Combined independent review, gates and atomic final acceptance remain required.

### Combined frontier review

The internal review_wave supervisor reconstructs the reviewed wave under the shared supervisor lock, creates a separate detached checkout populated with the exact combined tree, and runs every configured gate and one independent read-only frontier review. It verifies all current and historical context pins on the combined checkout, not only each individual worktree, and rechecks the original member receipts after review. The request, gate manifest, review result and usage are persisted under a unique Git-common wave-reviews directory. Code changes during gates or review, changed target, stale pins, failed gates or rejection block approval. A successful result is combined_reviewed_pending_commit; it does not update the target or release leases. Finite token budgets currently block combined review until shared wave accounting is implemented; sequential execution remains available. Atomic completion and final target validation follow.

### Final wave acceptance

The internal accept_wave API requires explicit stopped-process confirmation and local commit authorization. It reconstructs the whole wave, checks a supervisor-persisted combined approval digest and exact manifests, and commits only the reviewed tree on the clean named local branch. It reruns configured gates on the actual target, verifies the direct-child commit, rechecks member evidence and current context, then records every completion and releases all leases in one SQLite transaction. A missing or altered combined review manifest invalidates subsequent dependency eligibility. Git commits and SQLite transactions cannot be atomic together: if post-commit verification fails, the local commit and reservations are retained for explicit recovery. No automatic reset, push or worktree cleanup. Only newly recorded combined approvals are eligible; prior preview reports require fresh review. Trusted synchronous providers and nonmutating gates remain required.

### Public wave CLI (development preview)

Use a trusted configuration and clean named local branch. Execute one wave, review it separately, then accept the returned review_id:

    frontier wave run --config config.json --target-branch feature --limit 2 --authorize-live
    frontier wave review --config config.json --target-branch feature --authorize-live --confirm-stopped
    frontier wave accept --config config.json --target-branch feature --review-id REVIEW_ID --confirm-stopped --authorize-commits

All three operations support --project and --required-knowledge. The stopped confirmation is a trusted operator assertion, not process containment. Pending review is not task completion. Do not repeat run when reservations exist; reviewed waves can proceed to review or acceptance without reimplementing them. Failed or interrupted waves retain their files and reservations. The public wave run rejects finite token budgets before allocating work; use sequential run-plan instead until cumulative accounting is supported. Combined gate raw logs remain bound to completed task evidence. No automatic pushes, resets or cleanup.

## M7: interruption recovery (foundation)

Use frontier recovery inspect to inspect current reservations, expiry, worktree status, target HEAD, dirty state and the supervisor lock without exposing raw fencing tokens. The snapshot digest is a compare-and-swap guard, not evidence of stopped processes.

A trusted operator can explicitly abandon a fully provisioned, unintegrated wave using frontier recovery abandon-wave --target-branch BRANCH --expected-head HEAD --expected-snapshot SNAPSHOT --confirm-stopped. This requires a clean unchanged target, exact reservation snapshot, detached original worktrees and no existing run locks. All leases are released together and an audit event is recorded in the same transaction. Dirty isolated worktrees, local receipts and logs are preserved. A subsequent run uses new fencing tokens and fresh paths. This does not unlock dependencies, delete files or certify work. Sequential leases, partial provisioning, post-commit waves and stale locks remain blocked pending dedicated recovery procedures. The operator must actually confirm all processes stopped; expiry alone is insufficient.

### Resume a committed wave

If final target gates fail after the authorized integration commit, keep the exact commit and all reservations. After resolving an external gate failure without modifying the reviewed tree or trusted settings, use:

    frontier wave resume --config config.json --target-branch feature --review-id REVIEW_ID --expected-commit COMMIT_SHA --confirm-stopped

The current clean target must be exactly that direct-child commit. The supervisor reconstructs the original wave from its retained detached worktrees, verifies the combined approval and exact tree, and reruns target gates. It reuses the same transactional completion path as ordinary acceptance, without another commit, model call or checkout. Stale leases, changed task revisions, missing evidence, changed settings or changed target block recovery. No automatic lease renewal, lock removal or rollback is implied.

### Explicit stale-lock recovery

New execution locks have a unique owner marker, so an obsolete cleanup handler refuses to clear a replacement lock. Recovery inspection lists fingerprints of supervisor, target and known assignment worktree locks, including legacy empty locks. After independently confirming the entire clone is quiescent (all writers, supervisors and launchers stopped), an operator may run:

    frontier recovery archive-lock --scope SCOPE --expected-fingerprint FINGERPRINT --expected-snapshot SNAPSHOT --confirm-stopped

SCOPE is supervisor, target, or the exact assigned agent ID from inspection. Unknown paths, unexpected lock contents, changed fingerprints or reservation snapshots block recovery. The original directory is renamed to a unique archive in the same state directory and an audit event is recorded. This does not release any lease, rerun any model, change the target or prove process liveness. A crash between rename and database recording leaves the archive itself. Fingerprints and SQLite serialize recovery attempts but are not a cross-process liveness detector or protection against independently launched new writers; do not start other commands during recovery.

### Recover interrupted provisioning

New batch reservations atomically bind each fencing token to the named target branch and exact base before creating any worktree. Recovery inspection exposes that binding without revealing tokens. Explicit whole-wave abandonment can now release an unprovisioned reservation or a provisioning record whose checkout was never created, provided the recorded wave origin matches the clean unchanged target and the inspected reservation snapshot. Existing valid detached checkouts are preserved. Ambiguous legacy or sequential reservations without wave origin are not treated as unprovisioned waves. Unexpected or invalid existing checkout directories still block; no Git administrative entries are pruned automatically. No automatic retries or paid calls.

### Resume an approved sequential assignment

New verified sequential reservations bind their token to the exact named branch, base and Git-local checkout state. After stopping all writers and archiving any stale locks, inspect recovery state and use:

    frontier recovery resume-sequential --config config.json --target-branch feature --expected-head HEAD --expected-snapshot SNAPSHOT --confirm-stopped

If the approved work remains uncommitted, also provide --authorize-commits. Recovery uses the existing local review receipt and exact request; pre-commit recovery uses the ordinary verified commit path and requires unchanged unstaged reviewed evidence. Post-commit recovery accepts only the clean direct-child commit with the approved tree. The original approval manifest and raw gate logs must still verify, and all target gates run again before completion. No provider call or duplicate commit. Changed settings, ambiguous legacy reservations, expired leases, staged changes without matching original evidence, or missing review receipts remain blocked.

### Bounded reallocation and clean sequential abandonment

Recovery abandonment is charged to a persistent task-revision counter in the same transaction that releases the reservation and records the audit event. After three abandoned attempts, the trusted scheduler refuses further reservation of that revision (sequential or wave). This intentionally counts pre-launch abandonment conservatively, not actual model invocations. A reviewed substantive task amendment creates a new revision; no automatic counter reset or paid retry occurs. Existing leases can still be released at the ceiling. Low-level trusted registry claim is not a public retry scheduler. Older abandonment events are not retroactively counted in this preview.

To release a stopped, unreviewed sequential reservation on its exact original clean checkout, use frontier recovery abandon-sequential --target-branch BRANCH --expected-head HEAD --expected-snapshot SNAPSHOT --confirm-stopped. Dirty work, an existing local review receipt, changed base and ambiguous origin block release. No reset, source deletion, or model call. New worktree provisioning also checks the reservation's persisted branch/base before writing any worktree record.

### Recover interrupted sequential staging

The existing recovery resume-sequential command with --authorize-commits can now finish a fully staged approved assignment. Recovery validates the original receipt/report digest, exact historical review and gate manifests, current task context, original HEAD and named branch. The real index must equal the exact approved tree, with no unstaged or untracked changes and no assume-unchanged/skip-worktree entries. Ordinary execution continues to require original live review evidence before staging. Both paths check the exact tree and revalidate context before commit, then rerun all integration gates on the committed target. Partial or changed staging, hidden index entries and missing original evidence remain blocked. No index reset or deletion is performed. Interrupted parallel staging remains unsupported.

### Recover interrupted parallel staging

The explicit frontier wave resume-staged --config config.json --target-branch BRANCH --review-id REVIEW_ID --expected-base BASE_SHA --confirm-stopped --authorize-commits command finishes an exactly staged approved wave. It reconstructs every original member receipt and combined approval, requires the exact named branch/base and a fully staged index matching the combined tree, and rejects hidden index entries, unstaged and untracked changes. Dependency readiness is checked against the actual staged tree, not merely the original HEAD. No staging, resetting or provider calls occur on this recovery path. The ordinary path still requires a clean target before staging. Final target gates and transactional completion are unchanged. Partial or modified staging remains blocked.

### Process lifecycle hardening

Each command invocation now persists a small process journal in its existing log directory before spawning, after launch, and on exit or interruption. It records PID, platform, lifecycle timestamps and exit code where available, but never command arguments, prompts or environment. A crash can leave a launching/running journal, which is diagnostic evidence, not permission to reuse a PID or infer process termination. On POSIX, a parent that exits while its dedicated process group still has members blocks acceptance and triggers best-effort termination; any exception after launch also triggers cleanup. The group boundary is not an OS sandbox: descendants that create a new session can escape, and Windows taskkill remains best-effort. Trusted synchronous commands and independent stopped-process confirmation remain required for recovery. No automatic PID-based recovery or task release.

### Inspect interrupted command journals

Use frontier recovery processes --scope target --run-id RUN_ID for sequential runs and integration logs, or --scope AGENT_ID for a currently recorded assignment worktree. For combined review and integration logs use --scope wave:REVIEW_ID --run-id REVIEW_ID (combined review) or the exact target-UUID directory name. The command returns bounded pages of lifecycle records with --limit and --after, validates run identifiers, refuses unsafe paths, flags unreadable journals and exposes only known lifecycle fields. It does not query or signal any PID. The returned liveness remains unverified even for an exited parent. Review the original logs and independently confirm all writers have stopped before using any recovery mutation. Retained abandoned worktrees remain on disk for manual inspection; this command does not discover arbitrary historical directories.

### Recover a saved approval before receipt recording

A sequential supervisor interruption after a successful report was persisted but before the local receipt was recorded no longer requires another model call. Supply the exact run directory ID as --review-run-id to recovery resume-sequential, together with its existing branch/base/snapshot, stopped confirmation and commit authorization. The existing receipt recorder independently validates the original live review snapshot, request, lease digest, settings, task scope and current context; conflicting receipts are never overwritten. This recovery is restricted to the original uncommitted base with unstaged approved evidence. Final gates and verified completion remain mandatory.

Unreviewed dirty sequential work is deliberately not automatically adopted, stashed, reset, committed or released. The operator must inspect the retained source and logs, resolve the work explicitly, and obtain fresh approval before any completion. If choosing to discard work, the operator must first preserve any needed changes independently; the clean-base abandonment path never does that destructively. For isolated waves, abandonment preserves the original detached checkout and charges the bounded retry counter. Full process containment is not guaranteed; no recovery relies on PID or lease expiry as termination proof.

## M8: usage accounting foundation

Every Engine provider invocation now reserves an immutable unique call ID in a clone-wide Git-common usage.sqlite3 database before the call starts. Sequential, detached worktree and combined-review runs use the same accounting path. Terminal telemetry is recorded once; a failed or interrupted call is not silently free. A crash before terminal recording leaves a pending unknown-cost record. No automatic replay, estimation of unknown usage, or model calls for accounting. Existing per-run usage logs remain available.

Run frontier usage to inspect totals grouped by provider, requested role/model and effort, with raw input/output/cache and reported token counts, unknown/pending/failed calls and prompt bytes. Cache counters are separate, not added twice to Codex input; Claude reported totals include cache reads/writes. Missing cache counts remain unknown. No billing, savings, accepted-work rate or provider quota inference is made. Historical runs before this change are not backfilled. The ledger stores no prompt, source, environment or raw fencing token; run paths are local diagnostic identifiers. No scheduling adaptation until accepted-work accounting and comparable evidence exist.

### Historical accepted-work economics

New calls carry a cohort tag (sequential or wave) and the exact settings digest. Successful integration records an acceptance event in the same plan database transaction that completes a task and releases its lease. The record identifies the original member run and, for waves, the combined review run. The usage report groups all classified calls, including failed and interrupted ones, by exact settings and execution mode. Combined review costs appear once in the numerator, not once per member. Only integrations with recorded calls for every referenced run contribute to the denominator. Unknown usage or untracked acceptances suppress the ratio; earlier unclassified calls are disclosed separately. This is historical cost per accepted assignment, not proof of current readiness, matched task complexity, savings, or billing. No automatic scheduling decision uses this ratio yet.

### Exact accounting coverage and optional role weighting

Each historical acceptance now retains the exact provider invocation IDs, roles and normalized telemetry from its already verified approval report(s). Missing, extra or changed call rows suppress the accepted-work ratio; older acceptance events lacking exact coverage are conservatively untracked. This accounting is diagnostic, not an additional model-based acceptance decision. For a wave, every member references the same combined review coverage, but the ledger aggregates each invocation once. Use frontier usage --config CONFIG to compute role-weighted usage only for the exact matching settings digest and explicitly configured routing_weights. Raw reported tokens remain separate; weighted units are not dollars or subscription usage. Different configurations or incomplete telemetry must not be compared as evidence of savings. No automatic concurrency changes yet.

### Conservative concurrency preview

Run frontier schedule --config CONFIG --target-branch BRANCH --provider-limit N --limit N to inspect eligible independent work without reserving or launching agents. Provider concurrency defaults to one, with explicit limits capped at 16. The preview binds the exact source commit, branch, plan, verified dependency revisions, selected tasks, configuration and retrieved knowledge to a workload digest. A finite reported budget stays sequential. Existing reservations must recover first.

Optional --evidence FILE --confirm-review accepts an operator-reviewed version-1 paired observation document with workload_sha256, width and pairs. Every distinct pair has a unique lowercase 32-hex id and sequential/wave objects with accepted task IDs, unknown_calls, complete_accounting and role_tokens (worker/specialist/frontier). Evidence must include all failed attempts, setup, maintenance and review overhead, matched source/tasks/cache conditions and identical acceptance criteria. Three to ten complete pairs must each have no raw-token increase and at least 20 percent weighted usage reduction (raw if no weights are configured). Changed workload, duplicate/incomplete observations, insufficient evidence or lack of consistent advantage stays sequential. The preview is advisory, not an automatic launch or a guarantee that operator-supplied evidence is authentic. M9 must generate and independently validate actual paired experiments; no current savings claim.

### Guarded execution of a reviewed schedule

Use the same schedule options and evidence as the preview, adding --execute-wave --expected-workload WORKLOAD_SHA --authorize-live --confirm-review. Only an exact recommended wave is launched. There is no automatic fallback to paid sequential execution; use run-plan explicitly for sequential work. The workload digest is independently checked inside the reservation transaction and after provisioning, immediately before launching workers. Context and target checks still apply. A failed reservation check rolls back; a post-provisioning mismatch retains reservations and worktrees for normal recovery. Combined review and acceptance remain separate authorized steps, with all gates and frontier effort unchanged. This is not an OS lock against external writers. Finite budgets remain on the sequential path.

### Opt-in clone-wide reported-token ceiling

Use frontier usage --set-budget N --confirm-budget-change to enable a durable cumulative ceiling covering all recorded Engine invocations in the Git common directory, across runs and linked worktrees, including previous recorded usage. Use frontier usage to inspect remaining reported tokens and unknown/pending calls. Explicit --clear-budget --confirm-budget-change removes only the ceiling, never historical accounting. Changes are audited and blocked while an invocation remains pending. A pending crash journal deliberately requires external investigation; no automatic forgiveness or invented token estimate. Unknown terminal usage blocks budgeted calls; disabling the ceiling does not make unknown costs known.

The ledger atomically checks the budget and inserts the pending invocation before launch, permitting at most one in-flight invocation while enabled. Wave launch and scheduling stay sequential under a clone ceiling. Sequential supervisor checks the ceiling before new reservations. Terminal accounting is committed even when a provider exceeds the remaining allowance, and the engine blocks approval on an overshoot. This is a soft reported-token ceiling, not an advance provider token limit or billing quota: a single invocation can exceed it. Coverage excludes calls before accounting, external tools, other clones and unmanaged provider activity. Existing per-run max_tokens rules remain unchanged. No automatic budget increases or frontier effort reductions.

### Interrupted budget accounting recovery

Use frontier usage --pending (optional --limit and --after) to inspect pending invocation identifiers and diagnostic metadata. After independently confirming the provider and all relevant writers have stopped, frontier usage --reconcile-interrupted CALL_ID --confirm-stopped atomically changes only the exact pending row to interrupted and records an audit event. Its usage remains unknown, not zero; no approval, task release, PID action or replay is implied. A late finish or duplicate reconciliation is rejected. The enabled ceiling still blocks further calls until the operator explicitly changes policy; clearing the ceiling requires separate confirmation and retains the unknown cost. Combined wave review now also checks the clone ceiling before provisioning its review checkout, in addition to the per-invocation admission check.

## M9: controlled fresh persistent-plan comparison

Run frontier benchmark-plan --config CONFIG --target-branch BRANCH --output OUTSIDE_REPO --repetitions 3 --authorize-live --authorize-commits on a clean, fresh revision-1 plan containing 2–16 independent ready tasks. The initial harness reconstructs identical plan and initial pinned knowledge in separate non-shared Git clones for each sequential/wave arm, checks the exact workload digest before launch, alternates arm order, executes normal worker/frontier/gate/integration paths, and records partial results and complete ledger accounting. No source commits or usage occur in the source clone. Active source budgets block the experiment rather than being bypassed. Only equivalent final trees and verified complete accounting qualify for this initial comparison. The combined review is included once. Failure costs are retained even if a target is dirty. Fixture runs never export live scheduling evidence. Live experiments meeting the existing paired-evidence threshold may emit an unreviewed evidence file; independent operator review remains required.

This first experiment measures execution from an already authored plan, not the cost of authoring or maintaining knowledge, warm project history, actual v0.1.6, ordinary single-session execution, provider cache isolation or billing. Those comparisons and independent acceptance evidence remain M9 work. No actual token savings are claimed from fake-provider tests.

### Retained-state follow-up phase

Add --follow-up FILE to benchmark-plan with a JSON mapping of 2–16 new, independently ready task definitions. Tasks may depend on completed first-phase tasks and reuse existing initial knowledge, but cannot alter their accepted scopes or pinned sources. The append-only amendment is validated before any provider calls. Each arm retains its own plan, agent registry, knowledge and completion evidence between phases; the second phase does not create another clone. Per-phase reported tokens, prompt bytes, call counts, execution time and deterministic amendment time are measured as deltas of the same ledger. Both phase-boundary code trees must match for comparability. Multi-phase results never export single-wave scheduling evidence. This measures warm local-state execution, not an isolated memory benefit; new fact creation, human authoring, remote cache conditions and the ordinary/v0.1.6 baselines remain separate experiments.

### Repeated all-frontier baseline proxy

Add --include-frontier-baseline to benchmark-plan to run a third independent clone per repetition. The ordinary-workflow proxy starts a fresh Engine session per task, supplies the same task contract, goal and pinned facts, uses the configured frontier model for planning, implementation, repair and independent review, and disables advisory local context caching and deterministic action selection. It verifies the exact approved tree, scope and final integration gates before accepting each task; final historical approval and every invocation are checked against the ledger. The summary separates raw reported tokens, role-weighted units and wall time, suppressing reductions for failed or inequivalent pairs. The proxy is intentionally not the actual v0.1.6 runtime or a long interactive single-session conversation. It compares repeated all-frontier sessions with persistent dispatch under matched code and acceptance criteria. Fixture results establish mechanics only, not real usage savings. Human authoring and remote provider caching/billing remain unmeasured.

### Exact historical release arm

Add --legacy-source LOCAL_ORCHESTRATOR_CHECKOUT to benchmark-plan. The local checkout must contain the immutable v0.1.6 release commit 5f6848395206a8632150eada65315fe5bf0064ad, verified against the published Git tag. The harness makes a separate pinned checkout and loads that package under a distinct namespace; the original engine, provider protocol, context cache and routing settings remain in use. An external adapter journals each invocation before dispatch and binds IDs and telemetry to the unchanged release reports. The current benchmark wrapper applies the same scope, tree, final integration gate and historical coverage checks. Missing release source, failed accounting or inequivalent trees cannot yield a savings claim. CI fetches history and runs the actual tagged engine with fake provider responses; no real model calls. This is the release engine under controlled instrumentation, not an exact marketplace installation or ordinary interactive session. All live benchmark calls still require explicit authorization.

### Net project usage including setup and maintenance

Execution-only metrics remain available, but net project savings and exported scheduling evidence now require explicit --overhead FILE --confirm-overhead-review. The version-1 JSON manifest binds workload_sha256, settings_sha256, follow_up_plan_sha256 (null for a single phase), and repetitions (one object per experiment repetition, with every selected arm). Each arm contains setup and maintenance objects, each either {"project":"absolute path to a dedicated Git clone with its recorded usage ledger","seconds":123} or {"no_model_calls":true,"seconds":0}. Durations are operator-reviewed, not independently measured by the harness. Use a distinct ledger for each arm/phase/repetition; the operator confirms all associated calls, failed attempts, planning, authoring and maintenance are covered and stopped. The harness snapshots ledgers read-only before any paid calls, validates model profiles, detects duplicate clones or invocation IDs, retains snapshot digests and counts, and refuses empty ledgers rather than guessing zero. Unknown/pending consumption suppresses net reductions. Explicit zero-call phases are attested, not inferred. Net summaries add each external cost once, retaining separate execution metrics; missing overhead leaves net_summary null. No scheduling evidence is exported from execution-only observations. The harness cannot prove external coverage or actual billing; human authoring cost remains an operator-reviewed duration, not a token estimate.

### Independent expected outputs and reproducible fixture

The benchmark can require exact precomputed phase trees using --expected-trees FILE, bound to the initial Git base. Trees must exist in the source object database, and every phase must match its independent expected tree before advancing. Incorrect but identical outputs no longer qualify when this acceptance mode is selected. Without expected trees, the report explicitly labels acceptance as cross-arm equivalence plus configured gates; scheduling evidence is not exported. The no-model-call frontier fixture-plan command prepares a disposable two-phase workload, pinned knowledge, protected external gate, follow-up definitions and independently computed expected trees without modifying the baseline index or working files. The gate permits intermediate old/new states; exact phase output is independently enforced by the benchmark. See LIVE_VALIDATION.md for the controlled experiment.

### Native persistent workflow

Both existing manual-only native entry points distinguish explicitly requested persistent project operations from ordinary one-task execution. Inspect durable plan, knowledge, recovery and usage state; require reviewed inputs and exact revisions; preview scheduling; require explicit live/commit authorization and bounded batches; never fabricate review/stopped confirmation or retry blocked work automatically. The standalone install-skill template and README describe the same workflow. Offline launcher tests prepare and inspect a disposable plan and verify an unauthorized launch performs zero provider calls. Installed-cache and extracted-package CI checks exercise new CLI help without model calls. Actual interactive skill behavior remains a human validation gate.

### Final integration audit: protect ignored local data

Git clean status excludes ignored files; even a two-tree checkout can overwrite an ignored file at an incoming tracked path. Before populating either the combined review checkout or the acceptance target, the runtime now enumerates all untracked paths without ignore filtering and rejects case/Unicode-normalized exact or ancestor/descendant collisions with the reviewed change set. It uses a checked two-tree read-tree instead of --reset. Existing unrelated ignored files are preserved; a conflict retains the original index, target and assignments for operator resolution. Exact staged recovery still does not restage. This guard assumes trusted synchronous execution and stopped external writers; it is not an OS-level race-proof sandbox.

### Final integration audit: bind wave integration to its reserved branch

Review, acceptance and staged/committed recovery now require each member's persisted wave reservation to match the original target branch and base, not just the detached checkout's commit. A second branch pointing to the same commit is not an authorized target. Missing or ambiguous origins (including simultaneous sequential origin records) fail closed; legacy pre-origin waves must be inspected and abandoned through the existing non-destructive recovery path, not adopted automatically. The final completion transaction rechecks origin and exact member identity after target gates. If the origin changes after committing, the commit and every lease remain retained; no completion is recorded.

### Package acceptance: fixture-local Git identity

An independently extracted candidate smoke test with simulated Codex and Claude subprocesses reached approval and staging but failed at the first local commit on a machine without a global Git author identity. The original fixture supplied author, signing and hooks settings only for its baseline commit. The disposable fixture now persists those settings in its own Git configuration, never in global config. Regression tests perform both phase commits using that local identity and retain exact tree and protected-gate checks. In the original interrupted test, setting the local author identity and explicitly resuming the staged assignments completed both integrations with the original two provider calls per clone and no unknown usage. These are synthetic telemetry and recovery observations, not authenticated provider results or measured savings.

## Critical native-delegation efficiency regression

User-observed Claude quota rate increased approximately threefold on comparable continuation work. Native Haiku subagents still appear but may be duplicating effort. Pre-update ordinary interaction without manual invocation is the reference workflow. Release target: 30–50% less total quota per equivalent accepted workload, including parent, children, repair, planning and review. No reduced frontier model/effort or weaker correctness. This is a target, not a measured improvement. Prefer one sufficient native worker and resume useful context; split only genuinely disjoint work with demonstrated net economics. No duplicate implementation, speculative parallel work, full-plan reloads or duplicate review of unchanged evidence. Native Claude delegation is distinct from the bundled explicit CLI; no automatic headless orchestration on ordinary requests. Do not claim that either existing plugin version controls native scheduling. First establish retained-session evidence. The standalone benchmarks/native_usage_audit.py reads local Claude transcript metadata, separates parent/agent token categories, deduplicates repeated message/tool IDs and flags exact repeated dispatch prompts and shared edit paths. It does not change scheduling, invoke a provider, send files or equate raw tokens with quota. Warnings require interpretation; sequential edits to the same file may be legitimate. See LIVE_VALIDATION.md.

### Native delegation efficiency correction (Claude candidate)

The ordinary Claude workflow must not require invoking the standalone CLI. The
plugin now supplies one lightweight native Haiku implementation-worker, using
Claude's documented agent discovery and automatic delegation mechanism. Its
short description prefers one owner for a coherent task, no overlapping work
or speculative fan-out, and useful context reuse. Its tool allowlist permits
bounded local edits, not shell commands, nested agents, or peer messaging.
Parent reasoning and independent acceptance remain unchanged; the parent runs
gates and escalates genuinely complex work as needed. The explicit runtime
skill remains manual-only, with its existing authorization and recovery checks.
No hooks, auto-spend loops, global setting changes, automatic commits, or
additional mandatory review session are introduced. Native routing descriptions
are advisory, not an enforceable global scheduler; the host may select other
agents. No guaranteed cost reduction or actual regression attribution is
claimed. Offline tests validate the bounded definition and installed plugin
discovery. Authenticated native A/B evaluation remains required before
marketplace promotion, using the pre-update workflow as the reference and
30–50% lower total quota per equivalent accepted work as the target. Codex's
current native entry point remains unchanged until its own native delegation
mechanism is validated.

### Prevent silent paid replay of invalidated completions

A previously accepted current-revision receipt can lose verification because of
later scope changes, missing evidence, changed knowledge, branch or settings.
That must not silently turn the task into a new implementation request.
Verified sequential reservation, wave reservation and schedule preview now
fail closed before a provider call or new lease if a current-revision receipt
is stale. The message lists affected task IDs (bounded to five). Inspect the
original receipt and changes first; if fresh implementation is justified,
explicitly amend the task contract (and thereby revise affected dependents).
No receipt is erased or accepted without verification. Existing integration
and recovery checks remain unchanged. This is conservative: it may require
operator review of legitimate changes and does not yet provide a no-model
revalidation workflow or solve overlapping scopes before the first integration.
It controls the standalone persistent runtime only, not Claude's native Agent
tool. No measured savings are claimed.

### Preflight incompatible task boundaries

The strict completion verifier cannot keep a prior receipt verified when later
tasks change its declared scope. Merely serializing overlapping tasks would
still risk wasted implementation and a blocked integration. Verified reservation
and schedule preview now detect overlapping declared scopes across the entire
plan, including not-yet-ready dependents, before a new lease or provider call.
Case/Unicode aliases and ancestor paths are included; disjoint siblings remain
eligible. Review and narrow task boundaries or prepare a coherent new workload
rather than silently splitting the same files among multiple tasks. This is a
conservative restriction of the current standalone runtime, not proof of
semantic independence, automatic task merging, or enforcement of native Claude
agent assignments. Legitimate overlapping-file evolution needs a separately
reviewed revalidation design. Existing pure batch selection and integration
acceptance remain unchanged. Updated the older missing-wave-log regression to
expect stale completion blocking with all receipts preserved and no new lease.

### Compact routine continuation

Use plan status as the first inspection for explicitly requested persistent
work. It returns constant-size plan revision/count, current HEAD, dirty flag,
retained assignment/lock counts and a suggested next inspection. It emits no
task objectives, knowledge bodies, fencing tokens, paths or raw logs. Missing
plans are distinguished from malformed state; retained assignments are not
hidden. This is advisory snapshot metadata, not verified readiness or a
reservation, and the existing schedule/dispatch/recovery gates still apply.
Detailed recovery, usage and individual task/knowledge queries are on demand.
Both manual native skills and the installed CLI skill template now instruct
the parent to avoid full plan and inventory reloads. The full plan show
command remains available. Regression coverage checks bounded output even
with a large task definition and retained assignment, without provider calls.
The savings are in tool-output context bytes; actual Claude subscription
quota impact is unverified, and ordinary native delegation does not use this
standalone plan status unless explicitly requested.

### Native context reuse evidence

Native worker discovery now explicitly favors short delta continuation by
agent identity when retained context is useful, and fresh focused context for
unrelated work. It must not restart discovery of unchanged dependencies on
resume. This is advisory; the host owns the actual worker lifecycle. The
offline audit records explicit resume/fork arguments and aggregate prompt and
message bytes, plus peak recorded input and 100k-input request counts per
model and parent/agent role. It does not claim every SendMessage resumes an
agent, infer hidden forks, or calculate subscription savings. No raw message,
agent identity, or path is exported. No new model calls or hooks.
