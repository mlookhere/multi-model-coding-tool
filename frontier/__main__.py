"""Command-line entry point."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from . import __version__
from .config import Blocked, read_settings
from .benchmark import run_pair
from .persistent_benchmark import run_persistent_pairs
from .fixtures import FIXTURES, prepare_fixture, prepare_plan_fixture
from .engine import Engine, verify
from .knowledge import KnowledgeStore, MAX_TEXT_BYTES, shared_state_dir
from .plan_store import PlanStore, MAX_PLAN_BYTES
from .knowledge_proposals import KnowledgeProposals
from .knowledge_lifecycle import repin
from .providers import Provider
from .repository import root_of
from .tools import automation_cost
from .usage import UsageLedger
from .scheduling import preview_schedule, execute_scheduled_wave
from .supervisor import run_plan
from .wave import run_wave
from .wave_integration import review_wave, accept_wave, resume_wave, resume_staged_wave
from .recovery import inventory, abandon_wave, archive_lock, resume_sequential, abandon_sequential, inspect_processes

SKILL = """---
name: frontier-orchestrator
description: Route coding work through a deterministic low-cost worker and independent frontier planning and review.
disable-model-invocation: true
---

Use only when explicitly requested. Run the installed frontier CLI in the target
repository with a trusted config and the user's exact task. Do not start this
skill recursively from inside an orchestrator agent session. Prefer existing
scripts and deterministic tools to model calls. Run doctor before first use.
Do not substitute model aliases, bypass failed gates, or approve based on worker
claims. Report only the result, relevant blockers and usage observed by the CLI.
Example: python -m frontier run --config /absolute/path/config.json --task "..."

For explicitly requested persistent work, inspect plan status first. Retrieve
only the selected plan task and required knowledge; use recovery inspect if
status indicates retained work, and usage on demand. Use reviewed plan
create/amend inputs with exact revisions; never recreate an existing plan.
Preview schedule with the
exact target branch, config and required knowledge. Default to sequential;
run-plan requires explicit --authorize-live and --authorize-commits and a
bounded --max-tasks. Never infer stopped/reviewed confirmation, invent
evidence, automatically retry blocked work, raise budgets, or push/merge.
Ordinary single-task requests still use run and verify.
"""


def read_plan_input(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise Blocked(f"Duplicate plan input key: {key}")
            result[key] = value
        return result

    with path.open("rb") as stream:
        data = stream.read(MAX_PLAN_BYTES + 1)
    if len(data) > MAX_PLAN_BYTES:
        raise Blocked("Plan input exceeds the byte limit")
    try:
        result = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError) as exc:
        raise Blocked("Invalid plan input JSON") from exc
    if not isinstance(result, dict):
        raise Blocked("Plan input must be a JSON object")
    return result


def compact_plan_status(root, store):
    """Bounded advisory state; never a substitute for scheduling verification."""
    try:
        plan = store.get()
    except Blocked as exc:
        if str(exc) != "No master plan exists":
            raise
        plan = None
    recovery = inventory(root)
    assignments = recovery["assignments"]
    locks = recovery["locks"]
    retained = bool(assignments or locks or recovery["supervisor_locked"])
    return {"status": "INSPECTED", "plan_exists": plan is not None,
            "plan_revision": plan["revision"] if plan else None,
            "task_count": len(plan["tasks"]) if plan else 0,
            "head": recovery["head"], "dirty": recovery["dirty"],
            "assignment_count": len(assignments), "lock_count": len(locks),
            "recovery_required": retained,
            "next_inspection": ("recovery inspect" if retained else
                "inspect local changes" if recovery["dirty"] else
                "schedule" if plan else "review new plan"),
            "advisory_only": True, "readiness_verified": False}


def plan_command(root, args):
    store = PlanStore(shared_state_dir(root))
    if args.operation == "repin":
        return repin(root, args.id, from_revision=args.from_revision,
                     to_revision=args.to_revision, expected_plan_revision=args.expected_revision)
    if args.operation == "task":
        return store.task(args.id)
    if args.operation == "status":
        return compact_plan_status(root, store)
    if args.operation == "show":
        return store.get()
    if args.operation == "list":
        plan = store.get()
        return {"revision": plan["revision"], "tasks": [
            {"id": key, "revision": task["revision"], "depends_on": task["depends_on"]}
            for key, task in sorted(plan["tasks"].items())]}
    data = read_plan_input(args.input)
    if args.operation == "create":
        if set(data) != {"goal", "tasks"}:
            raise Blocked("Plan creation requires goal and tasks")
        plan = store.create(data["goal"], data["tasks"])
    else:
        if "changes" not in data or set(data) - {"changes", "goal"}:
            raise Blocked("Plan amendment requires changes and optionally goal")
        if "goal" in data and not isinstance(data["goal"], str):
            raise Blocked("Plan amendment goal must be text")
        plan = store.amend(args.expected_revision, data["changes"], goal=data.get("goal"))
    return {"revision": plan["revision"], "task_count": len(plan["tasks"])}


def read_knowledge_text(path):
    with path.open("rb") as stream:
        body = stream.read(MAX_TEXT_BYTES + 1)
    if len(body) > MAX_TEXT_BYTES:
        raise Blocked("Knowledge text exceeds the byte limit")
    return body.decode("utf-8")


def knowledge_command(root, args):
    store = KnowledgeStore(root)
    operation = args.operation
    if operation in ("put", "propose"):
        writer = store.put if operation == "put" else KnowledgeProposals(root).propose
        return writer(args.id, read_knowledge_text(args.text_file), sources=args.source,
                      expected_revision=args.expected_revision)
    if operation == "get":
        return store.get(args.id, revision=args.revision)
    if operation == "history":
        return store.history(args.id, before=args.before, limit=args.limit)
    if operation == "inspect-revision":
        return store.inspect_revision(args.id, args.revision)
    if operation == "restore":
        return store.restore(args.id, revision=args.revision, expected_revision=args.expected_revision,
                             confirmed_review=args.confirm_review)
    if operation == "list":
        return store.list(prefix=args.prefix, after=args.after, limit=args.limit)
    proposals = KnowledgeProposals(root)
    if operation == "proposals":
        return proposals.list(after=args.after, limit=args.limit)
    if operation == "proposal":
        return proposals.get(args.id)
    return proposals.decide(args.id, approve=operation == "approve",
                            confirmed_review=args.confirm_review)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="frontier")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "doctor", "verify", "install-skill", "benchmark"):
        command = sub.add_parser(name)
        command.add_argument("--project", type=Path, default=Path.cwd())
        if name in ("run", "doctor", "benchmark"):
            command.add_argument("--config", type=Path, required=True)
        if name in ("run", "benchmark"):
            command.add_argument("--task", required=True)
        if name == "benchmark":
            command.add_argument("--output", type=Path, required=True)
            command.add_argument("--repetitions", type=int, default=1)
            command.add_argument("--authorize-live", action="store_true",
                                 help="Authorize multiple real provider calls per benchmark pair")
        elif name == "verify":
            command.add_argument("--report", type=Path, required=True)
        elif name == "install-skill":
            command.add_argument("--provider", choices=("codex", "claude"), required=True)
    usage = sub.add_parser("usage", help="Inspect recorded clone-wide provider usage")
    usage.add_argument("--project", type=Path, default=Path.cwd())
    usage.add_argument("--config", type=Path, help="Exact configuration for optional role-weighted estimates")
    budget = usage.add_mutually_exclusive_group()
    budget.add_argument("--set-budget", type=int)
    budget.add_argument("--clear-budget", action="store_true")
    budget.add_argument("--pending", action="store_true")
    budget.add_argument("--reconcile-interrupted")
    usage.add_argument("--confirm-budget-change", action="store_true")
    usage.add_argument("--confirm-stopped", action="store_true")
    usage.add_argument("--limit", type=int, default=100)
    usage.add_argument("--after", default="")
    persistent = sub.add_parser("benchmark-plan", help="Compare fresh sequential and wave execution")
    persistent.add_argument("--project", type=Path, default=Path.cwd())
    persistent.add_argument("--config", type=Path, required=True)
    persistent.add_argument("--target-branch", required=True)
    persistent.add_argument("--required-knowledge", type=Path)
    persistent.add_argument("--output", type=Path, required=True)
    persistent.add_argument("--repetitions", type=int, default=3)
    persistent.add_argument("--follow-up", type=Path, help="JSON mapping of new task IDs to definitions")
    persistent.add_argument("--include-frontier-baseline", action="store_true")
    persistent.add_argument("--legacy-source", type=Path, help="Local Git checkout containing the pinned v0.1.6 revision")
    persistent.add_argument("--overhead", type=Path, help="Reviewed per-arm setup and maintenance ledger manifest")
    persistent.add_argument("--confirm-overhead-review", action="store_true")
    persistent.add_argument("--expected-trees", type=Path, help="Independent expected Git trees for each phase")
    persistent.add_argument("--authorize-live", action="store_true")
    persistent.add_argument("--authorize-commits", action="store_true")
    schedule = sub.add_parser("schedule", help="Preview usage-aware assignment allocation")
    schedule.add_argument("--project", type=Path, default=Path.cwd())
    schedule.add_argument("--config", type=Path, required=True)
    schedule.add_argument("--target-branch", required=True)
    schedule.add_argument("--required-knowledge", type=Path)
    schedule.add_argument("--limit", type=int, default=16)
    schedule.add_argument("--provider-limit", type=int, default=1)
    schedule.add_argument("--evidence", type=Path)
    schedule.add_argument("--confirm-review", action="store_true")
    schedule.add_argument("--execute-wave", action="store_true")
    schedule.add_argument("--expected-workload")
    schedule.add_argument("--authorize-live", action="store_true")
    execute = sub.add_parser("run-plan", help="Execute a bounded persistent plan batch")
    execute.add_argument("--project", type=Path, default=Path.cwd())
    execute.add_argument("--config", type=Path, required=True)
    execute.add_argument("--target-branch", required=True)
    execute.add_argument("--max-tasks", type=int, default=1)
    execute.add_argument("--required-knowledge", type=Path,
                         help="JSON mapping of mandatory knowledge IDs to revisions")
    execute.add_argument("--authorize-live", action="store_true")
    execute.add_argument("--authorize-commits", action="store_true")
    wave = sub.add_parser("wave", help="Execute, review or accept an isolated task wave")
    operations = wave.add_subparsers(dest="operation", required=True)
    for operation in ("run", "review", "accept", "resume", "resume-staged"):
        command = operations.add_parser(operation)
        command.add_argument("--project", type=Path, default=Path.cwd())
        command.add_argument("--config", type=Path, required=True)
        command.add_argument("--target-branch", required=True)
        command.add_argument("--required-knowledge", type=Path)
        if operation in ("run", "review"):
            command.add_argument("--authorize-live", action="store_true")
        if operation == "run":
            command.add_argument("--limit", type=int, default=2)
        else:
            command.add_argument("--confirm-stopped", action="store_true")
        if operation in ("accept", "resume", "resume-staged"):
            command.add_argument("--review-id", required=True)
        if operation in ("accept", "resume-staged"):
            command.add_argument("--authorize-commits", action="store_true")
        if operation == "resume-staged":
            command.add_argument("--expected-base", required=True)
        if operation == "resume":
            command.add_argument("--expected-commit", required=True)
    recovery = sub.add_parser("recovery", help="Inspect stopped assignments and recover execution locks")
    operations = recovery.add_subparsers(dest="operation", required=True)
    for operation in ("inspect", "processes", "abandon-wave", "archive-lock", "resume-sequential", "abandon-sequential"):
        command = operations.add_parser(operation)
        command.add_argument("--project", type=Path, default=Path.cwd())
        if operation == "processes":
            command.add_argument("--scope", default="target")
            command.add_argument("--run-id", required=True)
            command.add_argument("--limit", type=int, default=100)
            command.add_argument("--after")
        if operation not in ("inspect", "processes"):
            command.add_argument("--expected-snapshot", required=True)
            command.add_argument("--confirm-stopped", action="store_true")
        if operation in ("abandon-wave", "resume-sequential", "abandon-sequential"):
            command.add_argument("--target-branch", required=True)
            command.add_argument("--expected-head", required=True)
        if operation == "resume-sequential":
            command.add_argument("--config", type=Path, required=True)
            command.add_argument("--required-knowledge", type=Path)
            command.add_argument("--authorize-commits", action="store_true")
            command.add_argument("--review-run-id", help="Recover a saved approved report before receipt recording")
        if operation == "archive-lock":
            command.add_argument("--scope", required=True)
            command.add_argument("--expected-fingerprint", required=True)
    knowledge = sub.add_parser("knowledge", help="Manage shared, operator-authored project knowledge")
    operations = knowledge.add_subparsers(dest="operation", required=True)
    for operation in ("put", "get", "list", "history", "propose", "proposals",
                      "proposal", "approve", "reject", "inspect-revision", "restore"):
        command = operations.add_parser(operation)
        command.add_argument("--project", type=Path, default=Path.cwd())
        if operation not in ("list", "proposals"):
            command.add_argument("--id", required=True)
        if operation in ("put", "propose"):
            command.add_argument("--text-file", type=Path, required=True)
            command.add_argument("--source", action="append", default=[], required=operation == "propose")
            command.add_argument("--expected-revision", type=int, default=0)
        elif operation == "get":
            command.add_argument("--revision", type=int)
        elif operation in ("inspect-revision", "restore"):
            command.add_argument("--revision", type=int, required=True)
            if operation == "restore":
                command.add_argument("--expected-revision", type=int, required=True)
                command.add_argument("--confirm-review", action="store_true")
        elif operation == "history":
            command.add_argument("--before", type=int)
            command.add_argument("--limit", type=int, default=20)
        elif operation in ("list", "proposals"):
            if operation == "list":
                command.add_argument("--prefix", default="")
            command.add_argument("--after", default="")
            command.add_argument("--limit", type=int, default=20)
        elif operation in ("approve", "reject"):
            command.add_argument("--confirm-review", action="store_true")
    plan = sub.add_parser("plan", help="Manage a versioned project master plan")
    operations = plan.add_subparsers(dest="operation", required=True)
    for operation in ("create", "amend", "status", "show", "list", "task", "repin"):
        command = operations.add_parser(operation)
        command.add_argument("--project", type=Path, default=Path.cwd())
        if operation in ("create", "amend"):
            command.add_argument("--input", type=Path, required=True)
        if operation in ("amend", "repin"):
            command.add_argument("--expected-revision", type=int, required=True)
        if operation in ("task", "repin"):
            command.add_argument("--id", required=True)
        if operation == "repin":
            command.add_argument("--from-revision", type=int, required=True)
            command.add_argument("--to-revision", type=int, required=True)
    fixture = sub.add_parser("fixture")
    fixture.add_argument("--name", choices=tuple(FIXTURES), required=True)
    fixture.add_argument("--provider", choices=("codex", "claude"), required=True)
    fixture.add_argument("--output", type=Path, required=True)
    plan_fixture = sub.add_parser("fixture-plan", help="Prepare a deterministic two-phase benchmark fixture")
    plan_fixture.add_argument("--provider", choices=("codex", "claude"), required=True)
    plan_fixture.add_argument("--output", type=Path, required=True)
    estimate = sub.add_parser("estimate")
    estimate.add_argument("--count", type=int, required=True)
    for key in ("direct", "setup", "per-run"):
        estimate.add_argument("--" + key, type=float, required=True)
    estimate.add_argument("--maintenance", type=float, default=0)
    estimate.add_argument("--margin", type=float, default=0.2)
    args = parser.parse_args(argv)
    try:
        if args.command == "fixture":
            output = prepare_fixture(args.name, args.output, args.provider)
        elif args.command == "fixture-plan":
            output = prepare_plan_fixture(args.output, args.provider)
        elif args.command == "estimate":
            output = automation_cost(count=args.count, direct=args.direct, setup=args.setup,
                per_run=args.per_run, maintenance=args.maintenance, margin=args.margin)
        else:
            root = root_of(args.project.resolve())
            if args.command == "usage":
                ledger = UsageLedger(root)
                settings = read_settings(args.config.resolve()) if args.config else None
                if args.pending:
                    output = ledger.pending(limit=args.limit, after=args.after)
                elif args.reconcile_interrupted is not None:
                    output = ledger.reconcile_interrupted(args.reconcile_interrupted,
                                                         confirmed_stopped=args.confirm_stopped)
                else:
                    if args.set_budget is not None or args.clear_budget:
                        ledger.change_budget(args.set_budget, confirmed=args.confirm_budget_change)
                    output = ledger.summary(settings)
            elif args.command == "schedule":
                required = read_plan_input(args.required_knowledge) if args.required_knowledge else {}
                evidence = read_plan_input(args.evidence) if args.evidence else None
                settings = read_settings(args.config.resolve())
                common = dict(target_branch=args.target_branch, required=required, limit=args.limit,
                              provider_limit=args.provider_limit, evidence=evidence,
                              confirmed_review=args.confirm_review)
                if args.execute_wave:
                    output = execute_scheduled_wave(root, settings, **common,
                        expected_workload=args.expected_workload, authorize_live=args.authorize_live)
                    print(json.dumps(output, indent=2, ensure_ascii=False))
                    return 0 if output["status"] == "reviewed_pending_integration" else 1
                output = preview_schedule(root, settings, **common)
            elif args.command == "plan":
                output = plan_command(root, args)
            elif args.command == "recovery":
                if args.operation == "inspect":
                    output = inventory(root)
                elif args.operation == "processes":
                    output = inspect_processes(root, scope=args.scope, run_id=args.run_id,
                        limit=args.limit, after=args.after)
                elif args.operation == "archive-lock":
                    output = archive_lock(root, scope=args.scope,
                        expected_fingerprint=args.expected_fingerprint,
                        expected_snapshot=args.expected_snapshot, confirmed_stopped=args.confirm_stopped)
                elif args.operation == "resume-sequential":
                    required = read_plan_input(args.required_knowledge) if args.required_knowledge else {}
                    output = resume_sequential(root, read_settings(args.config.resolve()),
                        target_branch=args.target_branch, expected_head=args.expected_head,
                        expected_snapshot=args.expected_snapshot, required=required,
                        confirmed_stopped=args.confirm_stopped, authorize_commits=args.authorize_commits,
                        review_run_id=args.review_run_id)
                else:
                    release = abandon_sequential if args.operation == "abandon-sequential" else abandon_wave
                    output = release(root, target_branch=args.target_branch,
                        expected_head=args.expected_head, expected_snapshot=args.expected_snapshot,
                        confirmed_stopped=args.confirm_stopped)
            elif args.command == "knowledge":
                output = knowledge_command(root, args)
            elif args.command == "install-skill":
                directory = root / (".agents" if args.provider == "codex" else ".claude")
                path = directory / "skills" / "frontier-orchestrator" / "SKILL.md"
                if not path.resolve().is_relative_to(root):
                    raise Blocked("Skill path escapes project")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(SKILL)
                output = {"installed": str(path)}
            elif args.command == "verify":
                valid = verify(root, args.report.absolute())
                print(json.dumps({"valid": valid}))
                return 0 if valid else 1
            else:
                settings = read_settings(args.config.resolve())
                if args.command == "benchmark-plan":
                    required = read_plan_input(args.required_knowledge) if args.required_knowledge else {}
                    output = run_persistent_pairs(root, settings, args.output,
                        target_branch=args.target_branch, required=required, repetitions=args.repetitions,
                        authorize_live=args.authorize_live, authorize_commits=args.authorize_commits,
                        follow_up=read_plan_input(args.follow_up) if args.follow_up else None,
                        include_frontier_baseline=args.include_frontier_baseline, legacy_source=args.legacy_source,
                        overhead=read_plan_input(args.overhead) if args.overhead else None,
                        confirmed_overhead_review=args.confirm_overhead_review,
                        expected_trees=read_plan_input(args.expected_trees) if args.expected_trees else None)
                    print(json.dumps({k: v for k, v in output.items() if k != "pairs"}, indent=2))
                    return 0 if output["comparable_pairs"] == args.repetitions and (
                        not args.include_frontier_baseline or
                        output["frontier_comparable_pairs"] == args.repetitions) and (
                        args.legacy_source is None or output["legacy_comparable_pairs"] == args.repetitions) else 1
                elif args.command == "benchmark":
                    if not args.authorize_live:
                        raise Blocked("Benchmark requires --authorize-live; it consumes real provider usage")
                    output = run_pair(root, settings, args.task, args.output, args.repetitions)
                    print(json.dumps(output["summary"], indent=2))
                    return 0 if output["summary"]["comparable_pairs"] == args.repetitions else 1
                elif args.command == "wave":
                    required = read_plan_input(args.required_knowledge) if args.required_knowledge else {}
                    common = dict(target_branch=args.target_branch, required=required)
                    if args.operation == "run":
                        # Do not start a public wave that cannot be reviewed within
                        # the currently supported cumulative budget policy.
                        if settings.max_tokens is not None:
                            raise Blocked("Finite budgets require sequential run-plan until wave accounting is supported")
                        output = run_wave(root, settings, **common, limit=args.limit,
                                          authorize_live=args.authorize_live)
                    elif args.operation == "review":
                        output = review_wave(root, settings, **common,
                            confirmed_stopped=args.confirm_stopped, authorize_live=args.authorize_live)
                    elif args.operation == "resume":
                        output = resume_wave(root, settings, **common, review_id=args.review_id,
                            expected_commit=args.expected_commit, confirmed_stopped=args.confirm_stopped)
                    elif args.operation == "resume-staged":
                        output = resume_staged_wave(root, settings, **common, review_id=args.review_id,
                            expected_base=args.expected_base, confirmed_stopped=args.confirm_stopped,
                            authorize_commits=args.authorize_commits)
                    else:
                        output = accept_wave(root, settings, **common, review_id=args.review_id,
                            confirmed_stopped=args.confirm_stopped, authorize_commits=args.authorize_commits)
                    print(json.dumps(output, indent=2, ensure_ascii=False))
                    return 0 if output["status"] in ("NO_READY_TASKS", "reviewed_pending_integration",
                        "combined_reviewed_pending_commit", "completed") else 1
                elif args.command == "run-plan":
                    required = read_plan_input(args.required_knowledge) if args.required_knowledge else {}
                    output = run_plan(root, settings, target_branch=args.target_branch,
                        max_tasks=args.max_tasks, required=required, authorize_live=args.authorize_live,
                        authorize_commits=args.authorize_commits)
                    print(json.dumps(output, indent=2, ensure_ascii=False))
                    return 0 if output["status"] in ("COMPLETE", "BATCH_LIMIT") else 1
                elif args.command == "doctor":
                    output = Provider(settings).preflight(root)
                    output["models"] = {k: {"name": v.name, "effort": v.effort}
                                        for k, v in settings.models.items()}
                    output["require_exact_model"] = settings.require_exact_model
                else:
                    output = Engine(root, settings).run(args.task)
                    print(json.dumps(output, indent=2, ensure_ascii=False))
                    return 0 if output["status"] == "APPROVED" else 1
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except (Blocked, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
