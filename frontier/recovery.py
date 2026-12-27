"""Explicit, non-destructive recovery of stopped, unintegrated waves."""
import json
import math
from pathlib import Path
import time
import stat
import re
from uuid import uuid4

from .agents import AgentRegistry, AGENT_ID, MAX_ABANDONED_ATTEMPTS
from .completion import target_head
from .assignment_context import compile_assignment
from .dispatch import PreparedAssignment, revalidate
from .receipts import local_review, record_local_review, complete_integration
from .providers import read_json
from .repository import file_digest
from .supervisor import commit_reviewed
from .config import Blocked
from .context import encoded
from .knowledge import shared_state_dir
from .repository import digest, exclusive_run, git, head, root_of, state_dir, status
from .supervisor import supervisor_state
from .worktrees import _table


def _snapshot(db):
    _table(db)
    AgentRegistry._wave_table(db)
    AgentRegistry._sequential_table(db)
    rows = [dict(row) for row in db.execute("""SELECT a.*, w.path, w.base,
        v.branch AS reserved_branch, v.base AS reserved_base,
        s.branch AS sequential_branch, s.base AS sequential_base, s.state AS sequential_state,
        w.status AS worktree_status FROM assignments a LEFT JOIN assignment_worktrees w
        ON a.token=w.token AND a.agent=w.agent AND a.task=w.task AND a.revision=w.revision
        LEFT JOIN wave_reservations v ON a.token=v.token
        LEFT JOIN sequential_reservations s ON a.token=s.token
        ORDER BY a.task""")]
    return rows, digest(encoded(rows))


def inventory(root):
    """Inspect retained assignments without exposing fencing tokens or authorizing release."""
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with registry._connect() as db:
        db.execute("BEGIN")
        rows, snapshot = _snapshot(db)
        counts = {row['task']: registry._abandoned(db, row['task'], row['revision']) for row in rows}
    now = time.time()
    return {"snapshot": snapshot, "head": head(root), "dirty": bool(status(root)),
            "supervisor_locked": (supervisor_state(shared) / "active-run").exists(),
            "locks": _lock_inventory(root, shared, rows),
            "assignments": [{**{k: v for k, v in row.items() if k != "token"},
                             "expired": row["expires"] <= now,
                             "abandoned_attempts": counts[row["task"]],
                             "abandonment_ceiling": MAX_ABANDONED_ATTEMPTS}
                            for row in rows]}


def abandon_wave(root, *, target_branch, expected_snapshot, expected_head,
                 confirmed_stopped=False):
    """Release an entire stopped, unintegrated wave, preserving its evidence.

    Refuse ambiguous sequential leases and post-commit waves. New wave
    reservations are bound to their exact target before provisioning begins.
    Expiry is not proof of termination. Existing locks are never removed.
    """
    if confirmed_stopped is not True:
        raise Blocked("Explicit confirmation that all wave writers stopped is required")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with exclusive_run(supervisor_state(shared)), exclusive_run(state_dir(root)):
        base = target_head(root, target_branch)
        if base != expected_head:
            raise Blocked("Recovery target changed")
        with registry._connect() as db:
            _table(db)
            db.execute("""CREATE TABLE IF NOT EXISTS recovery_events (
                snapshot TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            rows, snapshot = _snapshot(db)
            if snapshot != expected_snapshot or not 1 <= len(rows) <= 16:
                raise Blocked("Recovery assignment snapshot changed or empty")
            for row in rows:
                bound = row["reserved_base"] == base and row["reserved_branch"] == target_branch
                if row["reserved_base"] is not None and not bound:
                    raise Blocked("Wave reservation target changed")
                if row["worktree_status"] is None:
                    if not bound:
                        raise Blocked("Unprovisioned reservation has no verified wave origin")
                    continue
                if row["base"] != base or row["worktree_status"] not in (
                        "provisioning", "prepared", "running", "blocked", "reviewed_pending_integration"):
                    raise Blocked("Only unintegrated waves can be abandoned")
                path = Path(row["path"])
                directory = shared / "worktrees"
                if (directory.is_symlink() or path.is_symlink()
                        or path.parent.resolve() != directory.resolve()):
                    raise Blocked("Unsafe recovery worktree path")
                if not path.exists():
                    if bound and row["worktree_status"] == "provisioning":
                        # Git may have failed before creating a checkout. Preserve
                        # any remaining Git administration entries for inspection.
                        continue
                    raise Blocked("Recorded worktree missing")
                if (root_of(path) != path.resolve() or shared_state_dir(path) != shared
                        or head(path) != base or git(path, "branch", "--show-current").strip()
                        or (state_dir(path) / "active-run").exists()):
                    raise Blocked("Worktree identity changed or a run lock remains")
            if target_head(root, target_branch) != base:
                raise Blocked("Recovery target changed")
            return _abandon(db, rows, snapshot, base, target_branch)


def _abandon(db, rows, snapshot, base, branch):
    """Record release and charge retry accounting in the same transaction."""
    event = {"status": "abandoned", "snapshot": snapshot, "base": base,
             "branch": branch, "time": time.time(),
             "assignments": [{k: v for k, v in row.items() if k != "token"} for row in rows]}
    for row in rows:
        AgentRegistry._record_abandonment(db, row["task"], row["revision"])
        db.execute("UPDATE assignment_worktrees SET status='abandoned' WHERE token=?", (row["token"],))
        db.execute("DELETE FROM assignments WHERE agent=? AND token=?", (row["agent"], row["token"]))
    db.execute("INSERT INTO recovery_events VALUES (?, ?)", (snapshot, json.dumps(event, sort_keys=True)))
    return event


def abandon_sequential(root, *, target_branch, expected_snapshot, expected_head,
                       confirmed_stopped=False):
    """Release an unreviewed sequential reservation on its original clean base.

    Dirty work or an existing approval must be inspected/recovered separately.
    This command never discards changes or starts a model.
    """
    if confirmed_stopped is not True:
        raise Blocked("Explicit confirmation that all sequential writers stopped is required")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with exclusive_run(supervisor_state(shared)), exclusive_run(state_dir(root)):
        base = target_head(root, target_branch)
        if base != expected_head:
            raise Blocked("Recovery target changed")
        with registry._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS recovery_events (
                snapshot TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS local_reviews (
                lease_sha256 TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            rows, snapshot = _snapshot(db)
            if snapshot != expected_snapshot or len(rows) != 1:
                raise Blocked("Recovery assignment snapshot changed or not a single assignment")
            row = rows[0]
            if (row["path"] is not None or row["reserved_base"] is not None
                    or row["sequential_branch"] != target_branch or row["sequential_base"] != base
                    or row["sequential_state"] != str(state_dir(root).resolve())):
                raise Blocked("Reservation is not bound to this unchanged sequential checkout")
            if db.execute("SELECT 1 FROM local_reviews WHERE lease_sha256=?",
                          (digest(row["token"].encode("ascii")),)).fetchone():
                raise Blocked("Reviewed assignment requires resume-sequential")
            if target_head(root, target_branch) != base:
                raise Blocked("Recovery target changed")
            return _abandon(db, rows, snapshot, base, target_branch)



def _lock_state(root, shared, rows, scope):
    if scope == "supervisor":
        return supervisor_state(shared)
    if scope == "target":
        return state_dir(root)
    if not isinstance(scope, str) or not AGENT_ID.fullmatch(scope):
        raise Blocked("Unknown recovery lock scope")
    row = next((r for r in rows if r["agent"] == scope and r["path"]), None)
    if row is None:
        raise Blocked("No recorded assignment worktree for lock scope")
    path = Path(row["path"])
    directory = shared / "worktrees"
    if (directory.is_symlink() or path.is_symlink() or path.parent.resolve() != directory.resolve()
            or root_of(path) != path.resolve() or shared_state_dir(path) != shared):
        raise Blocked("Unsafe recovery worktree identity")
    return state_dir(path)


def _lock_fingerprint(state):
    lock = state / "active-run"
    try:
        info = lock.lstat()
    except FileNotFoundError:
        return None
    if state.is_symlink() or not stat.S_ISDIR(info.st_mode):
        raise Blocked("Unsafe execution lock")
    entries = list(lock.iterdir())
    if len(entries) > 1 or any(
            not re.fullmatch(r"owner-[0-9a-f]{32}", entry.name)
            or entry.is_symlink() or not entry.is_file() or entry.stat().st_size
            for entry in entries):
        raise Blocked("Unexpected execution lock contents")
    # Legacy empty-directory locks remain inspectable. Metadata is a CAS
    # guard, never a liveness test. The operator must stop all launchers.
    identity = {"path": str(lock.resolve()), "device": info.st_dev, "inode": info.st_ino,
                "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns,
                "owner": entries[0].name if entries else None}
    return digest(encoded(identity))


def _lock_inventory(root, shared, rows):
    locks = []
    for scope in ["supervisor", "target", *(row["agent"] for row in rows if row["path"])]:
        try:
            fingerprint = _lock_fingerprint(_lock_state(root, shared, rows, scope))
            if fingerprint is not None:
                locks.append({"scope": scope, "fingerprint": fingerprint})
        except (Blocked, OSError) as exc:
            locks.append({"scope": scope, "error": str(exc)})
    return locks


def archive_lock(root, *, scope, expected_fingerprint, expected_snapshot,
                 confirmed_stopped=False):
    """Archive one inspected lock; leave assignments, source and receipts intact.

    Requires a quiescent clone, including all supervisors, workers and launchers.
    Fingerprints detect replacement, not process liveness. SQLite serializes
    recovery callers; it is not a mutex against an external new launcher.
    """
    if confirmed_stopped is not True:
        raise Blocked("Explicit confirmation all writers and launchers stopped is required")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with registry._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS recovery_lock_events (
            id TEXT PRIMARY KEY, body TEXT NOT NULL)""")
        db.execute("BEGIN IMMEDIATE")
        rows, snapshot = _snapshot(db)
        if snapshot != expected_snapshot:
            raise Blocked("Recovery assignment snapshot changed")
        state = _lock_state(root, shared, rows, scope)
        actual = _lock_fingerprint(state)
        if actual is None or actual != expected_fingerprint:
            raise Blocked("Execution lock changed or absent")
        event_id = uuid4().hex
        archived = state / ("archived-run-" + event_id)
        if archived.exists() or archived.is_symlink():
            raise Blocked("Lock archive path already exists")
        if _lock_fingerprint(state) != actual:
            raise Blocked("Execution lock changed before archive")
        # Rename on the same filesystem. Keep the directory/owner marker
        # as evidence even if the database transaction is interrupted.
        (state / "active-run").rename(archived)
        event = {"status": "archived", "scope": scope, "snapshot": snapshot,
                 "fingerprint": actual, "archive": str(archived), "time": time.time()}
        db.execute("INSERT INTO recovery_lock_events VALUES (?, ?)",
                   (event_id, json.dumps(event, sort_keys=True)))
        return event


def resume_sequential(root, settings, *, target_branch, expected_head, expected_snapshot,
                      required=None, confirmed_stopped=False, authorize_commits=False,
                      review_run_id=None):
    """Resume one exact reviewed sequential assignment, with no provider calls.

    A pre-commit resume needs explicit commit authorization. A committed resume
    reruns integration gates and uses the existing commit. An exact fully staged
    approved tree can resume; arbitrary staged work, expired leases and ambiguous
    reservation origins remain blocked.
    """
    if confirmed_stopped is not True:
        raise Blocked("Sequential recovery requires stopped confirmation")
    if not settings.gates:
        raise Blocked("Sequential recovery requires configured gates")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with exclusive_run(supervisor_state(shared)):
        with registry._connect() as db:
            db.execute("BEGIN")
            rows, snapshot = _snapshot(db)
        if snapshot != expected_snapshot or len(rows) != 1:
            raise Blocked("Recovery assignment snapshot changed or not a single assignment")
        row = rows[0]
        if (row["path"] is not None or row["reserved_base"] is not None
                or row["sequential_branch"] != target_branch
                or row["sequential_state"] != str(state_dir(root).resolve())):
            raise Blocked("Reservation is not bound to this sequential checkout")
        if (head(root) != expected_head
                or git(root, "symbolic-ref", "HEAD").decode().strip() != "refs/heads/" + target_branch):
            raise Blocked("Recovery target changed")
        registry.current(row["agent"], row["token"])
        if review_run_id is not None:
            # Recover a persisted approval without repeating a paid review.
            if not isinstance(review_run_id, str) or not re.fullmatch(r"[0-9a-f]{32}", review_run_id):
                raise Blocked("Invalid recovery review run ID")
            if expected_head != row["sequential_base"]:
                raise Blocked("Receipt recovery requires the original uncommitted base")
            if authorize_commits is not True:
                raise Blocked("Pre-commit recovery requires local commit authorization")
            report_path = state_dir(root) / review_run_id / "result.json"
            packet = compile_assignment(root, row["agent"], row["token"], required=required)
            prepared = PreparedAssignment(row["agent"], row["task"], row["revision"],
                                          row["token"], packet)
            # Existing recorder verifies the live snapshot, lease, scope and
            # settings; it never overwrites a conflicting receipt.
            record_local_review(root, prepared, report_path, settings, required=required)
        receipt = local_review(root, digest(row["token"].encode("ascii")))
        if (receipt["base"] != row["sequential_base"] or receipt["agent"] != row["agent"]
                or receipt["task"] != row["task"] or receipt["revision"] != row["revision"]):
            raise Blocked("Recovery receipt does not match reservation")
        report_path = Path(receipt["report_path"])
        if file_digest(report_path) != receipt["report_sha256"]:
            raise Blocked("Recovery review report changed")
        report = read_json(report_path)
        request_path = report_path.parent / "request.json"
        if file_digest(request_path) != report["request_sha256"]:
            raise Blocked("Recovery request changed")
        request = read_json(request_path)
        from dataclasses import asdict
        if request["settings"] != json.loads(json.dumps(asdict(settings))):
            raise Blocked("Recovery settings changed")
        prepared = PreparedAssignment(row["agent"], row["task"], row["revision"], row["token"],
                                      encoded(request["assignment"]).decode("utf-8"))
        revalidate(root, prepared, required=required)
        if expected_head == receipt["base"]:
            if authorize_commits is not True:
                raise Blocked("Pre-commit recovery requires local commit authorization")
            # Recovery may adopt the exact staged tree, never extra edits.
            commit_reviewed(root, prepared, receipt, target_branch=target_branch,
                            required=required, resume_staged=True)
        else:
            if target_head(root, target_branch) != expected_head:
                raise Blocked("Recovery commit changed")
        return complete_integration(root, prepared, settings, target_branch=target_branch,
                                    required=required, confirmed_stopped=True)


_PROCESS_JOURNAL = r"[a-zA-Z0-9_-]{1,160}\.process\.json"


def inspect_processes(root, *, scope="target", run_id, limit=100, after=None):
    """Read one exact run's lifecycle journals, without probing or signaling PIDs.

    Restrict traversal to known state directories and run name formats. The
    caller supplies a run ID from the retained logs; no arbitrary path reads.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise Blocked("Process inspection limit must be 1–100")
    if not isinstance(run_id, str) or not re.fullmatch(r"(?:integration-|target-)?[0-9a-f]{32}", run_id):
        raise Blocked("Invalid process run ID")
    if after is not None and (not isinstance(after, str) or not re.fullmatch(
            _PROCESS_JOURNAL, after)):
        raise Blocked("Invalid process inspection cursor")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    if not isinstance(scope, str):
        raise Blocked("Invalid process inspection scope")
    if scope.startswith("wave:"):
        review_id = scope.removeprefix("wave:")
        if not re.fullmatch(r"[0-9a-f]{32}", review_id):
            raise Blocked("Invalid wave review scope")
        parent = shared / "wave-reviews"
        directory = parent / review_id
        if parent.is_symlink() or directory.is_symlink():
            raise Blocked("Unsafe wave process journal directory")
        if run_id == review_id:
            run = directory
        elif run_id.startswith("target-"):
            run = directory / run_id
        else:
            raise Blocked("Run does not match wave review scope")
    else:
        with registry._connect() as db:
            db.execute("BEGIN")
            rows, _ = _snapshot(db)
        if scope == "supervisor" or run_id.startswith("target-"):
            raise Blocked("Invalid process inspection scope")
        state = _lock_state(root, shared, rows, scope)
        if state.is_symlink():
            raise Blocked("Unsafe process journal state")
        run = state / run_id
    if run.is_symlink() or not run.is_dir():
        raise Blocked("Process run directory missing or unsafe")
    # Bound returned metadata and read only small, regular journal files.
    names = sorted(p.name for p in run.iterdir()
                   if re.fullmatch(_PROCESS_JOURNAL, p.name)
                   and (after is None or p.name > after))
    records = []
    for name in names[:limit]:
        path = run / name
        try:
            if path.is_symlink() or not path.is_file():
                raise Blocked("Unsafe process journal")
            data = read_json(path, limit=4096)
            if not isinstance(data, dict):
                raise Blocked("Invalid process journal")
            status_value = data.get("status")
            platform = data.get("platform")
            containment = data.get("containment")
            pid = data.get("pid")
            if (status_value not in ("launching", "running", "exited", "interrupted", "launch_failed")
                    or platform not in ("nt", "posix") or containment not in ("posix-group", "best-effort")
                    or (pid is not None and (type(pid) is not int or pid <= 0))):
                raise Blocked("Invalid process journal metadata")
            record = {"file": name, "status": status_value, "platform": platform,
                      "containment": containment, "pid": pid}
            for field in ("started_at", "finished_at"):
                if field in data:
                    value = data[field]
                    if type(value) not in (int, float) or not math.isfinite(value):
                        raise Blocked("Invalid process journal timestamp")
                    record[field] = value
            if "code" in data:
                if type(data["code"]) is not int:
                    raise Blocked("Invalid process exit code")
                record["code"] = data["code"]
            records.append(record)
        except (Blocked, OSError, ValueError, TypeError, OverflowError):
            records.append({"file": name, "status": "unreadable"})
    return {"scope": scope, "run": run_id, "records": records,
            "next_after": names[limit - 1] if len(names) > limit else None,
            "liveness": "unverified", "requires_stopped_confirmation": True}
