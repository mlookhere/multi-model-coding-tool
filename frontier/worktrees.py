"""Lease-bound detached worktrees for trusted supervisors.

No process is launched here. Failed provisioning retains the lease and durable
path; a supervisor must inspect and recover rather than reuse a possible writer.
"""
from pathlib import Path
import time
from uuid import uuid4

from .agents import AgentRegistry
from .completion import target_head
from .config import Blocked
from .dispatch import PreparedAssignment
from .assignment_context import compile_assignment, DEFAULT_CONTEXT_BYTES
from .knowledge import shared_state_dir
from .repository import git, head, root_of, status


def _table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS assignment_worktrees (
        token TEXT PRIMARY KEY, agent TEXT NOT NULL, task TEXT NOT NULL,
        revision INTEGER NOT NULL, base TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL)""")


def provision(root, lease, *, target_branch, base, required=None,
              max_bytes=DEFAULT_CONTEXT_BYTES):
    """Create a fresh detached worktree and return its prepared assignment.

    Worktrees live outside the main checkout, in the Git common state directory.
    Paths use a separate random identifier, not the lease token or task text. Existing paths are
    never reused or deleted by this operation.
    """
    root = root.resolve()
    if target_head(root, target_branch) != base:
        raise Blocked("Target changed before worktree provisioning")
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    agent, token = lease["agent"], lease["token"]
    current = registry.current(agent, token)
    if current["task"] != lease["task"] or current["revision"] != lease["revision"]:
        raise Blocked("Worktree lease metadata changed")
    directory = shared / "worktrees"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise Blocked("Unsafe worktree directory")
    path = directory / uuid4().hex
    with registry._connect() as db:
        _table(db)
        db.execute("BEGIN IMMEDIATE")
        row = registry._owned(db, agent, token)
        registry._check_revision(db, row["task"], row["revision"])
        registry._wave_table(db)
        origin = db.execute("SELECT branch, base FROM wave_reservations WHERE token=?", (token,)).fetchone()
        if origin is None or origin["branch"] != target_branch or origin["base"] != base:
            raise Blocked("Worktree reservation target mismatch")
        if row["expires"] <= time.time():
            raise Blocked("Assignment expired before provisioning")
        if path.exists() or path.is_symlink() or db.execute(
                "SELECT 1 FROM assignment_worktrees WHERE token=?", (token,)).fetchone():
            raise Blocked("Worktree already reserved; recover rather than reuse")
        db.execute("INSERT INTO assignment_worktrees VALUES (?, ?, ?, ?, ?, ?, 'provisioning')",
                   (token, agent, current["task"], current["revision"], base, str(path)))
    git(root, "worktree", "add", "--detach", str(path), base)
    if (root_of(path) != path.resolve() or shared_state_dir(path) != shared
            or head(path) != base or status(path)):
        raise Blocked("Provisioned worktree identity or clean state mismatch")
    packet = compile_assignment(path, agent, token, required=required, max_bytes=max_bytes)
    registry.current(agent, token)
    if target_head(root, target_branch) != base:
        raise Blocked("Target changed during worktree provisioning")
    with registry._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = registry._owned(db, agent, token)
        registry._check_revision(db, row["task"], row["revision"])
        db.execute("UPDATE assignment_worktrees SET status='prepared' WHERE token=?", (token,))
    return path, PreparedAssignment(agent, current["task"], current["revision"], token, packet)


def inspect_worktree(root, agent, token):
    """Supervisor-only metadata; never infer that an abandoned writer stopped."""
    registry = AgentRegistry(shared_state_dir(root))
    with registry._connect() as db:
        _table(db)
        registry._owned(db, agent, token)
        row = db.execute("SELECT * FROM assignment_worktrees WHERE token=?", (token,)).fetchone()
        if row is None:
            raise Blocked("No recorded assignment worktree")
        return {k: row[k] for k in row.keys() if k != "token"}


def transition(root, path, prepared, *, base, expected, next_status):
    """Fence execution state changes to a particular physical worktree and lease."""
    if (expected, next_status) not in {
            ("prepared", "running"), ("running", "reviewed_pending_integration"),
            ("running", "blocked")}:
        raise Blocked("Invalid worktree execution transition")
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    if (path.is_symlink() or root_of(path) != path.resolve()
            or shared_state_dir(path) != shared or head(path) != base):
        raise Blocked("Assignment worktree identity changed")
    # symbolic-ref -q exits nonzero for detached HEAD; use branch --show-current.
    if git(path, "branch", "--show-current").strip():
        raise Blocked("Assignment worktree must remain detached")
    if expected == "prepared" and status(path):
        raise Blocked("Assignment worktree must start clean")
    with registry._connect() as db:
        _table(db)
        db.execute("BEGIN IMMEDIATE")
        lease = registry._owned(db, prepared.agent, prepared.token)
        registry._check_revision(db, lease["task"], lease["revision"])
        row = db.execute("SELECT * FROM assignment_worktrees WHERE token=?",
                         (prepared.token,)).fetchone()
        if (lease["expires"] <= time.time() or lease["task"] != prepared.task
                or lease["revision"] != prepared.revision or row is None
                or row["agent"] != prepared.agent or row["task"] != prepared.task
                or row["revision"] != prepared.revision or row["base"] != base
                or Path(row["path"]).resolve() != path.resolve()
                or row["status"] != expected):
            raise Blocked("Worktree ownership or execution state mismatch")
        db.execute("UPDATE assignment_worktrees SET status=? WHERE token=?",
                   (next_status, prepared.token))
