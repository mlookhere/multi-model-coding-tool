"""Explicit, non-destructive recovery of stopped, unintegrated waves."""
import json
from pathlib import Path
import time

from .agents import AgentRegistry
from .completion import target_head
from .config import Blocked
from .context import encoded
from .knowledge import shared_state_dir
from .repository import digest, exclusive_run, git, head, root_of, state_dir, status
from .supervisor import supervisor_state
from .worktrees import _table


def _snapshot(db):
    _table(db)
    rows = [dict(row) for row in db.execute("""SELECT a.*, w.path, w.base,
        w.status AS worktree_status FROM assignments a LEFT JOIN assignment_worktrees w
        ON a.token=w.token AND a.agent=w.agent AND a.task=w.task AND a.revision=w.revision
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
            "assignments": [{**{k: v for k, v in row.items() if k != "token"},
                             "expired": row["expires"] <= now}
                            for row in rows]}


def abandon_wave(root, *, target_branch, expected_snapshot, expected_head,
                 confirmed_stopped=False):
    """Release an entire stopped, unintegrated wave, preserving its evidence.

    Refuse sequential or partially provisioned leases and post-commit waves.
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
                if row["base"] != base or row["worktree_status"] not in (
                        "prepared", "running", "blocked", "reviewed_pending_integration"):
                    raise Blocked("Only fully provisioned unintegrated waves can be abandoned")
                path = Path(row["path"])
                directory = shared / "worktrees"
                if (directory.is_symlink() or path.is_symlink()
                        or path.parent.resolve() != directory.resolve()
                        or root_of(path) != path.resolve() or shared_state_dir(path) != shared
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
