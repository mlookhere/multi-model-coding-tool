"""Transactional master plan persistence, independent of provider sessions."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

from .config import Blocked
from .task_graph import amend_plan, assignment, new_plan, ready_tasks

MAX_PLAN_BYTES = 8_000_000


def _encode(plan):
    data = json.dumps(plan, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if len(data.encode("utf-8")) > MAX_PLAN_BYTES:
        raise Blocked("Master plan exceeds the byte limit")
    return data


class PlanStore:
    def __init__(self, state: Path):
        self.path = state / "plan.sqlite3"

    @contextmanager
    def _connect(self):
        if self.path.is_symlink():
            raise Blocked("Plan database must not be a symlink")
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS master_plan (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1), body TEXT NOT NULL)""")
                yield db
        except sqlite3.Error as exc:
            raise Blocked(f"Plan database operation failed: {exc}") from exc

    @staticmethod
    def _read(db):
        row = db.execute("""SELECT length(CAST(body AS BLOB)),
            CASE WHEN length(CAST(body AS BLOB)) <= ? THEN body END
            FROM master_plan WHERE singleton=1""", (MAX_PLAN_BYTES,)).fetchone()
        if row is None:
            raise Blocked("No master plan exists")
        if row[1] is None:
            raise Blocked("Master plan exceeds the byte limit")
        try:
            plan = json.loads(row[1])
        except ValueError as exc:
            raise Blocked("Malformed stored master plan") from exc
        ready_tasks(plan, {})  # Validate stored definitions before use.
        return plan

    def create(self, goal, tasks):
        plan = new_plan(goal, tasks)
        body = _encode(plan)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM master_plan WHERE singleton=1").fetchone():
                raise Blocked("Master plan already exists")
            db.execute("INSERT INTO master_plan VALUES (1, ?)", (body,))
        return plan

    def get(self):
        with self._connect() as db:
            return self._read(db)

    def amend(self, expected_revision, changes, *, goal=None):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = self._read(db)
            updated = amend_plan(old, expected_revision, changes, goal=goal)
            if updated != old:
                db.execute("UPDATE master_plan SET body=? WHERE singleton=1", (_encode(updated),))
            return updated

    def task(self, key):
        return assignment(self.get(), key)

    def ready(self, verified):
        return ready_tasks(self.get(), verified)
