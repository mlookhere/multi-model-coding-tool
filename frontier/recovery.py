"""Explicit, non-destructive recovery of stopped, unintegrated waves."""
import json
from pathlib import Path
import time
import stat
import re
from uuid import uuid4

from .agents import AgentRegistry, AGENT_ID
from .completion import target_head
from .config import Blocked
from .context import encoded
from .knowledge import shared_state_dir
from .repository import digest, exclusive_run, git, head, root_of, state_dir, status
from .supervisor import supervisor_state
from .worktrees import _table


def _snapshot(db):
    _table(db)
    AgentRegistry._wave_table(db)
    rows = [dict(row) for row in db.execute("""SELECT a.*, w.path, w.base,
        v.branch AS reserved_branch, v.base AS reserved_base,
        w.status AS worktree_status FROM assignments a LEFT JOIN assignment_worktrees w
        ON a.token=w.token AND a.agent=w.agent AND a.task=w.task AND a.revision=w.revision
        LEFT JOIN wave_reservations v ON a.token=v.token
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
    now = time.time()
    return {"snapshot": snapshot, "head": head(root), "dirty": bool(status(root)),
            "supervisor_locked": (supervisor_state(shared) / "active-run").exists(),
            "locks": _lock_inventory(root, shared, rows),
            "assignments": [{**{k: v for k, v in row.items() if k != "token"},
                             "expired": row["expires"] <= now}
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
            event = {"status": "abandoned", "snapshot": snapshot, "base": base,
                     "branch": target_branch, "time": time.time(),
                     "assignments": [{k: v for k, v in row.items() if k != "token"}
                                     for row in rows]}
            for row in rows:
                db.execute("UPDATE assignment_worktrees SET status='abandoned' WHERE token=?",
                           (row["token"],))
                db.execute("DELETE FROM assignments WHERE agent=? AND token=?",
                           (row["agent"], row["token"]))
            db.execute("INSERT INTO recovery_events VALUES (?, ?)",
                       (snapshot, json.dumps(event, sort_keys=True)))
            return event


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
