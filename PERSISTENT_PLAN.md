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
