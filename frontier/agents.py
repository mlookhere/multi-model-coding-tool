"""Persistent logical agent identities and exclusive, fenced task assignments.

This registry coordinates trusted supervisors. A lease is not a process sandbox,
and expiry never proves that a worker has stopped.
"""
from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4

from .config import Blocked
from .plan_store import PlanStore
from .task_graph import ready_tasks

AGENT_ID = re.compile(r"a-[0-9a-f]{32}")
TASK_ID = re.compile(r"[a-z][a-z0-9._-]{0,95}")
TOKEN = re.compile(r"[0-9a-f]{32}")
MAX_REVISION = 2**63 - 1
MAX_ABANDONED_ATTEMPTS = 3


def _valid(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _duration(seconds):
    if type(seconds) is not int or not 1 <= seconds <= 86400:
        raise Blocked("Lease duration must be 1–86400 seconds")
    return seconds


class AgentRegistry:
    def __init__(self, state: Path):
        self.path = state / "plan.sqlite3"

    @contextmanager
    def _connect(self):
        if self.path.is_symlink():
            raise Blocked("Agent database must not be a symlink")
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("""CREATE TABLE IF NOT EXISTS agents (
                    id TEXT PRIMARY KEY)""")
                db.execute("""CREATE TABLE IF NOT EXISTS assignments (
                    agent TEXT PRIMARY KEY REFERENCES agents(id),
                    task TEXT NOT NULL UNIQUE, revision INTEGER NOT NULL,
                    token TEXT NOT NULL UNIQUE, expires REAL NOT NULL)""")
                yield db
        except sqlite3.Error as exc:
            raise Blocked(f"Agent database operation failed: {exc}") from exc

    def register(self):
        agent = "a-" + uuid4().hex
        with self._connect() as db:
            db.execute("INSERT INTO agents VALUES (?)", (agent,))
        return agent

    @staticmethod
    def _view(row, now):
        result = dict(row)
        result["status"] = "expired" if result["expires"] <= now else "assigned"
        return result

    @staticmethod
    def _check_revision(db, task, revision):
        # Use the same database transaction as reservation changes. Never trust
        # the revision supplied by a model or a stale assignment file.
        plan = PlanStore._read(db)
        current = plan["tasks"].get(task)
        if current is None or current["revision"] != revision:
            raise Blocked("Unknown task or stale task revision")

    @staticmethod
    def _reserve(db, agent, task, revision, duration):
        now = time.time()
        token = uuid4().hex
        db.execute("INSERT INTO assignments VALUES (?, ?, ?, ?, ?)",
                   (agent, task, revision, token, now + duration))
        return AgentRegistry._view(db.execute("SELECT * FROM assignments WHERE agent=?",
                                              (agent,)).fetchone(), now)

    def claim(self, agent, task, revision, *, seconds=900):
        if not _valid(agent, AGENT_ID) or not _valid(task, TASK_ID):
            raise Blocked("Invalid agent or task ID")
        if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
            raise Blocked("Invalid task revision")
        duration = _duration(seconds)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM agents WHERE id=?", (agent,)).fetchone() is None:
                raise Blocked("Unknown agent")
            self._check_revision(db, task, revision)
            if db.execute("SELECT 1 FROM assignments WHERE agent=? OR task=?",
                          (agent, task)).fetchone():
                raise Blocked("Agent or task already reserved; expired work requires recovery")
            return self._reserve(db, agent, task, revision, duration)

    def reserve_next(self, verified, *, seconds=900):
        """Select and reserve atomically; verified revisions must be supervisor-trusted.

        This does not create verification receipts or launch a worker. No CLI or
        model-provided verification map is accepted by the orchestration path.
        """
        duration = _duration(seconds)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            plan = PlanStore._read(db)
            return self._reserve_next(db, plan, verified, duration)

    def reserve_verified(self, root, branch, settings, required, *, seconds=900):
        """Derive readiness from durable completion evidence inside the plan transaction."""
        from .completion import read_verified, reject_stale_completions, target_head
        from .repository import state_dir
        from .parallel import reject_overlapping_scopes
        duration = _duration(seconds)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            plan = PlanStore._read(db)
            base = target_head(root, branch)
            verified = read_verified(db, root, plan, branch, settings, required)
            reject_stale_completions(db, plan, verified)
            reject_overlapping_scopes(plan)
            lease = self._reserve_next(db, plan, verified, duration)
            self._sequential_table(db)
            if lease is not None:
                db.execute("INSERT INTO sequential_reservations VALUES (?, ?, ?, ?)",
                           (lease["token"], branch, base, str(state_dir(root).resolve())))
            if target_head(root, branch) != base:
                raise Blocked("Target changed during sequential reservation")
            return lease

    @staticmethod
    def _sequential_table(db):
        db.execute("""CREATE TABLE IF NOT EXISTS sequential_reservations (
            token TEXT PRIMARY KEY, branch TEXT NOT NULL, base TEXT NOT NULL,
            state TEXT NOT NULL)""")

    @staticmethod
    def _wave_table(db):
        db.execute("""CREATE TABLE IF NOT EXISTS wave_reservations (
            token TEXT PRIMARY KEY, branch TEXT NOT NULL, base TEXT NOT NULL)""")

    def reserve_batch(self, root, branch, settings, required, *, limit, seconds=900,
                      expected_workload=None):
        """Reserve nonconflicting ready tasks in a single ledger transaction."""
        from .completion import read_verified, reject_stale_completions, target_head
        from .parallel import reject_overlapping_scopes, select_batch
        if type(limit) is not int or not 1 <= limit <= 16:
            raise Blocked("Parallel batch limit must be 1–16")
        duration = _duration(seconds)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            plan = PlanStore._read(db)
            # Do not mix existing reservations with a newly planned wave.
            if db.execute("SELECT 1 FROM assignments LIMIT 1").fetchone():
                raise Blocked("Existing assignments require recovery before a new wave")
            base = target_head(root, branch)
            verified = read_verified(db, root, plan, branch, settings, required)
            reject_stale_completions(db, plan, verified)
            reject_overlapping_scopes(plan)
            selected = select_batch(plan, verified, limit=limit)
            if expected_workload is not None:
                from .scheduling import check_workload
                check_workload(root, plan, verified, selected, base, branch, settings,
                               required, expected_workload)
            self._wave_table(db)
            leases = [self._reserve_task(db, plan, key, duration) for key in selected]
            db.executemany("INSERT INTO wave_reservations VALUES (?, ?, ?)",
                           [(lease["token"], branch, base) for lease in leases])
            if target_head(root, branch) != base:
                raise Blocked("Target changed during wave reservation")
            return leases

    def _reserve_next(self, db, plan, verified, duration):
        reserved = {row["task"] for row in db.execute("SELECT task FROM assignments")}
        task = next((key for key in ready_tasks(plan, verified) if key not in reserved), None)
        if task is None:
            return None
        return self._reserve_task(db, plan, task, duration)

    @staticmethod
    def _retry_table(db):
        db.execute("""CREATE TABLE IF NOT EXISTS recovery_retries (
            task TEXT NOT NULL, revision INTEGER NOT NULL, abandoned INTEGER NOT NULL,
            PRIMARY KEY(task, revision))""")

    @staticmethod
    def _abandoned(db, task, revision):
        AgentRegistry._retry_table(db)
        row = db.execute("SELECT abandoned FROM recovery_retries WHERE task=? AND revision=?",
                         (task, revision)).fetchone()
        return row[0] if row is not None else 0

    @staticmethod
    def _record_abandonment(db, task, revision):
        AgentRegistry._retry_table(db)
        db.execute("""INSERT INTO recovery_retries VALUES (?, ?, 1)
            ON CONFLICT(task, revision) DO UPDATE SET abandoned=abandoned+1""", (task, revision))

    def _reserve_task(self, db, plan, task, duration):
        if self._abandoned(db, task, plan["tasks"][task]["revision"]) >= MAX_ABANDONED_ATTEMPTS:
            raise Blocked(f"Recovery retry ceiling reached for {task}; review and amend its task definition")
        idle = db.execute("""SELECT agents.id FROM agents LEFT JOIN assignments
            ON agents.id=assignments.agent WHERE assignments.agent IS NULL
            ORDER BY agents.id LIMIT 1""").fetchone()
        if idle is None:
            agent = "a-" + uuid4().hex
            db.execute("INSERT INTO agents VALUES (?)", (agent,))
        else:
            agent = idle["id"]
        return self._reserve(db, agent, task, plan["tasks"][task]["revision"], duration)

    @staticmethod
    def _owned(db, agent, token):
        if not _valid(agent, AGENT_ID) or not _valid(token, TOKEN):
            raise Blocked("Invalid agent or fencing token")
        row = db.execute("SELECT * FROM assignments WHERE agent=? AND token=?",
                         (agent, token)).fetchone()
        if row is None:
            raise Blocked("Stale or unknown assignment token")
        return row

    def current(self, agent, token):
        with self._connect() as db:
            db.execute("BEGIN")
            row = self._owned(db, agent, token)
            now = time.time()
            if row["expires"] <= now:
                raise Blocked("Assignment expired")
            self._check_revision(db, row["task"], row["revision"])
            return self._view(row, now)

    def renew(self, agent, token, *, seconds=900):
        duration = _duration(seconds)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._owned(db, agent, token)
            now = time.time()
            if row["expires"] <= now:
                raise Blocked("Expired assignment requires recovery")
            self._check_revision(db, row["task"], row["revision"])
            db.execute("UPDATE assignments SET expires=? WHERE agent=? AND token=?",
                       (now + duration, agent, token))
            return self._view(db.execute("SELECT * FROM assignments WHERE agent=?",
                                         (agent,)).fetchone(), now)

    def inspect(self, agent):
        """Recover the current lease identity for a trusted supervisor after restart."""
        if not _valid(agent, AGENT_ID):
            raise Blocked("Invalid agent ID")
        with self._connect() as db:
            row = db.execute("SELECT * FROM assignments WHERE agent=?", (agent,)).fetchone()
            if row is None:
                raise Blocked("Agent has no assignment")
            return self._view(row, time.time())

    def release(self, agent, token, *, confirmed_stopped=False):
        """Supervisor must confirm the old writer is stopped, even after expiry."""
        if confirmed_stopped is not True:
            raise Blocked("Confirm the assigned process has stopped before release")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._owned(db, agent, token)
            db.execute("DELETE FROM assignments WHERE agent=? AND token=?", (agent, token))

    def list(self, *, after="", limit=50):
        if after and not _valid(after, AGENT_ID):
            raise Blocked("Invalid agent cursor")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise Blocked("Agent list limit must be 1–100")
        with self._connect() as db:
            rows = db.execute("""SELECT agents.id, assignments.task, assignments.revision,
                assignments.expires FROM agents LEFT JOIN assignments
                ON agents.id=assignments.agent WHERE agents.id>?
                ORDER BY agents.id LIMIT ?""", (after, limit + 1)).fetchall()
            now = time.time()
            items = []
            for row in rows[:limit]:
                item = dict(row)
                item["status"] = ("available" if item["task"] is None else
                                  "expired" if item["expires"] <= now else "assigned")
                items.append(item)
        return {"items": items, "next_after": items[-1]["id"] if len(rows) > limit else None}
