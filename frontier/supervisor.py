"""Bounded, sequential supervisor for the verified linear assignment path."""
from pathlib import Path

from .agents import AgentRegistry
from .completion import read_verified, target_head
from .config import Blocked
from .dispatch import prepare_verified_next, revalidate
from .engine import Engine, verify, verify_review_manifest
from .knowledge import shared_state_dir
from .plan_store import PlanStore
from .receipts import record_local_review, complete_integration
from .repository import check_index_visibility, exclusive_run, file_digest, git, head, state_dir, reviewed_tree
from .task_graph import ready_tasks
from .usage import UsageLedger


def supervisor_state(shared):
    state = shared / "supervisor"
    state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink() or not state.is_dir():
        raise Blocked("Unsafe supervisor state")
    return state


def run_plan(root, settings, *, target_branch, max_tasks=1, required=None,
             authorize_live=False, authorize_commits=False, provider=None):
    """Run a bounded batch. Never reset, push, merge or discard blocked work.

    Both permissions are explicit. A failed or interrupted task retains its
    reservation; process termination is not inferred from an exception.
    Only trusted synchronous providers that do not leave background writers
    are supported. Returning successfully is not OS-level process containment.
    """
    if authorize_live is not True or authorize_commits is not True:
        raise Blocked("Plan execution requires live usage and local commit authorization")
    if type(max_tasks) is not int or not 1 <= max_tasks <= 100:
        raise Blocked("max_tasks must be 1–100")
    if settings.max_tokens is not None and max_tasks != 1:
        raise Blocked("A finite token budget requires max_tasks=1")
    if not settings.gates:
        raise Blocked("Plan execution requires configured gates")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    output = {"status": "BLOCKED", "tasks": [], "reported_total": 0, "unknown_calls": 0}
    # Separate supervisor lock: the engine and receipt recorder acquire the
    # ordinary per-worktree lock in their own operations.
    supervisor = supervisor_state(shared)
    with exclusive_run(supervisor):
        for _ in range(max_tasks):
            target_head(root, target_branch)
            with registry._connect() as db:
                if db.execute("SELECT 1 FROM assignments LIMIT 1").fetchone():
                    raise Blocked("Existing assignment requires supervisor recovery")
            if settings.max_tokens is not None and output["reported_total"] >= settings.max_tokens:
                output["reason"] = "Batch token budget exhausted"
                return output
            try:
                UsageLedger(root).check_available()
            except Blocked as exc:
                output["reason"] = str(exc)
                return output
            prepared = prepare_verified_next(root, settings, target_branch=target_branch,
                                             required=required, seconds=86400)
            if prepared is None:
                with registry._connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    plan = PlanStore._read(db)
                    verified = read_verified(db, root, plan, target_branch, settings, required)
                    pending = ready_tasks(plan, verified)
                output["status"] = "COMPLETE" if not pending else "BLOCKED"
                if pending:
                    output["reason"] = "No eligible unreserved assignment"
                return output
            item = {"task": prepared.task, "agent": prepared.agent, "revision": prepared.revision,
                    "status": "BLOCKED"}
            output["tasks"].append(item)
            try:
                report = Engine(root, settings, provider).run_assignment(prepared, required=required)
                item["run"] = report["run"]
                usage = report["usage"]
                output["reported_total"] += usage["reported_total"]
                output["unknown_calls"] += usage["unknown_calls"]
                if report["status"] != "APPROVED":
                    output["reason"] = report.get("reason", "Assignment not approved")
                    return output
                receipt = record_local_review(root, prepared, Path(report["run"]) / "result.json",
                                              settings, required=required)
                commit_reviewed(root, prepared, receipt, target_branch=target_branch, required=required)
                completed = complete_integration(root, prepared, settings,
                    target_branch=target_branch, confirmed_stopped=True, required=required)
                item.update(status="completed", commit=completed["commit"])
            except (Blocked, OSError, ValueError) as exc:
                output["reason"] = str(exc)
                return output
        with registry._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            plan = PlanStore._read(db)
            verified = read_verified(db, root, plan, target_branch, settings, required)
            output["status"] = "COMPLETE" if not ready_tasks(plan, verified) else "BATCH_LIMIT"
        return output


def commit_reviewed(root, prepared, receipt, *, target_branch, required=None,
                    resume_staged=False):
    """Commit exact reviewed evidence; only recovery may adopt an exact staged tree."""
    with exclusive_run(state_dir(root)):
        revalidate(root, prepared, required=required)
        report_path = Path(receipt["report_path"])
        if (head(root) != receipt["base"]
                or git(root, "symbolic-ref", "HEAD").decode().strip()
                != "refs/heads/" + target_branch
                or file_digest(report_path) != receipt["report_sha256"]):
            raise Blocked("Reviewed evidence or target changed before commit")
        check_index_visibility(root)
        staged = git(root, "diff", "--cached", "--name-only", "-z", receipt["base"], "--")
        if staged and resume_staged is True:
            # The original unstaged snapshot cannot match after staging. The
            # trusted receipt binds that review to the exact prospective tree.
            if not verify_review_manifest(root, report_path):
                raise Blocked("Original staged recovery review evidence changed")
        else:
            if (not verify(root, report_path)
                    or reviewed_tree(root, receipt["base"]) != receipt["tree"]):
                raise Blocked("Reviewed evidence or target changed before commit")
            git(root, "add", "-A", "--", ".")
        # Both routes require exactly the reviewed index and no additional edits.
        check_index_visibility(root)
        if (git(root, "write-tree").decode().strip() != receipt["tree"]
                or git(root, "diff", "--name-only", "--no-ext-diff", "--no-textconv", "-z", "--")
                or git(root, "ls-files", "--others", "--exclude-standard", "-z")):
            raise Blocked("Staged tree or working files differ from reviewed tree")
        revalidate(root, prepared, required=required)
        if (head(root) != receipt["base"]
                or git(root, "symbolic-ref", "HEAD").decode().strip()
                != "refs/heads/" + target_branch
                or file_digest(report_path) != receipt["report_sha256"]
                or not verify_review_manifest(root, report_path)):
            raise Blocked("Reviewed evidence or target changed before commit")
        git(root, "commit", "--allow-empty", "-m",
            f"Complete assignment {prepared.task} r{prepared.revision}")
