"""Bounded concurrent assignment execution; reviewed work is not integrated."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .agents import AgentRegistry
from .completion import read_verified, target_head
from .config import Blocked
from .dispatch import revalidate
from .engine import Engine
from .knowledge import shared_state_dir
from .receipts import record_local_review
from .repository import exclusive_run
from .supervisor import supervisor_state
from .plan_store import PlanStore
from .worktrees import provision, transition
from .usage import UsageLedger


def _execute(root, path, prepared, base, settings, required, provider):
    item = {"task": prepared.task, "agent": prepared.agent,
            "revision": prepared.revision, "status": "BLOCKED",
            "worktree": str(path)}
    engine = None
    started = False
    try:
        revalidate(path, prepared, required=required)
        transition(root, path, prepared, base=base, expected="prepared", next_status="running")
        started = True
        engine = Engine(path, settings, provider)
        report = engine.run_assignment(prepared, required=required, usage_mode="wave")
        item["run"] = report["run"]
        if report["status"] != "APPROVED":
            raise Blocked(report.get("reason", "Assignment not approved"))
        receipt = record_local_review(path, prepared, Path(report["run"]) / "result.json",
                                      settings, required=required)
        transition(root, path, prepared, base=base, expected="running",
                   next_status="reviewed_pending_integration")
        item.update(status="reviewed_pending_integration", tree=receipt["tree"])
    except (Blocked, OSError, ValueError) as exc:
        item["reason"] = str(exc)
        if started:
            try:
                transition(root, path, prepared, base=base, expected="running", next_status="blocked")
            except (Blocked, OSError, ValueError):
                # Preserve running metadata when ownership cannot be established.
                pass
    finally:
        item["reported_total"] = engine.total if engine else 0
        item["unknown_calls"] = engine.unknown if engine else 0
    return item


def run_wave(root, settings, *, target_branch, limit=2, required=None,
             authorize_live=False, provider_factory=None, expected_workload=None):
    """Provision an entire wave before launching independent synchronous workers.

    This internal supervisor API intentionally never commits, releases leases,
    unlocks dependencies or modifies the target. It requires explicit usage
    authorization; a finite shared budget is not yet supported for parallel calls.
    """
    if authorize_live is not True:
        raise Blocked("Parallel execution requires live usage authorization")
    if type(limit) is not int or not 1 <= limit <= 16:
        raise Blocked("Parallel batch limit must be 1–16")
    if settings.max_tokens is not None and limit != 1:
        raise Blocked("A finite token budget requires limit=1")
    if not settings.gates:
        raise Blocked("Parallel execution requires configured gates")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with exclusive_run(supervisor_state(shared)):
        UsageLedger(root).check_available(wave=True)
        base = target_head(root, target_branch)
        leases = registry.reserve_batch(root, target_branch, settings, required,
                                        limit=limit, seconds=86400,
                                        expected_workload=expected_workload)
        if not leases:
            return {"status": "NO_READY_TASKS", "base": base, "tasks": [],
                    "reported_total": 0, "unknown_calls": 0}
        jobs = [provision(root, lease, target_branch=target_branch, base=base,
                          required=required) for lease in leases]
        if target_head(root, target_branch) != base:
            raise Blocked("Target changed before wave launch")
        # Construct distinct provider instances before launching any workers.
        providers = [provider_factory() if provider_factory else None for _ in jobs]
        if provider_factory and len({id(p) for p in providers}) != len(providers):
            raise Blocked("Each worker requires its own provider instance")
        if expected_workload is not None:
            from .scheduling import check_workload
            with registry._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                plan = PlanStore._read(db)
                verified = read_verified(db, root, plan, target_branch, settings, required)
                check_workload(root, plan, verified, [p.task for _, p in jobs],
                               base, target_branch, settings, required, expected_workload)
                for path, prepared in jobs:
                    revalidate(path, prepared, required=required)
                if target_head(root, target_branch) != base:
                    raise Blocked("Scheduled target changed before launch")
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = [pool.submit(_execute, root, path, prepared, base, settings, required, provider)
                       for (path, prepared), provider in zip(jobs, providers)]
            items = [future.result() for future in futures]
        unchanged = target_head(root, target_branch) == base
        approved = unchanged and all(item["status"] == "reviewed_pending_integration" for item in items)
        return {"status": "reviewed_pending_integration" if approved else "BLOCKED",
                "base": base, "target_unchanged": unchanged, "tasks": items,
                "reported_total": sum(item["reported_total"] for item in items),
                "unknown_calls": sum(item["unknown_calls"] for item in items)}
