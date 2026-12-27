import concurrent.futures
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from frontier.config import Blocked
from frontier.plan_store import PlanStore


def task(name, dependencies=()):
    return {"objective": name, "depends_on": list(dependencies), "scope": ["src/" + name],
            "acceptance": ["Tests pass"], "knowledge": {}}


class PlanStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.store = PlanStore(self.state)

    def seed(self):
        return self.store.create("Project", {"api": task("api"), "ui": task("ui", ["api"])})

    def test_create_reopen_and_select(self):
        with self.assertRaisesRegex(Blocked, "No master plan"):
            self.store.get()
        initial = self.seed()
        other = PlanStore(self.state)
        self.assertEqual(other.get(), initial)
        self.assertEqual(other.task("ui")["id"], "ui")
        self.assertNotIn("tasks", other.task("ui"))
        self.assertEqual(other.ready({"api": 1}), ["ui"])
        with self.assertRaisesRegex(Blocked, "already exists"):
            other.create("Replacement", {"new": task("new")})
        self.assertEqual(other.get(), initial)

    def test_amend_persists_and_invalidates(self):
        self.seed()
        revised = self.store.amend(1, {"api": task("changed")})
        other = PlanStore(self.state)
        self.assertEqual(other.get(), revised)
        self.assertEqual(other.task("ui")["revision"], 2)
        self.assertEqual(other.ready({"api": 1, "ui": 1}), ["api"])
        self.assertEqual(other.amend(2, {}), revised)
        with self.assertRaisesRegex(Blocked, "revision conflict"):
            other.amend(1, {})

    def test_concurrent_amend_only_one_wins(self):
        self.seed()

        def update(i):
            try:
                PlanStore(self.state).amend(1, {"api": task(str(i))})
                return True
            except Blocked as exc:
                if "revision conflict" not in str(exc):
                    raise
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(update, range(8))), 1)
        self.assertEqual(self.store.get()["revision"], 2)

    def test_invalid_amend_rolls_back(self):
        initial = self.seed()
        with self.assertRaisesRegex(Blocked, "cycle"):
            self.store.amend(1, {"api": task("api", ["ui"])})
        self.assertEqual(self.store.get(), initial)
        with patch("frontier.plan_store.MAX_PLAN_BYTES", 10):
            with self.assertRaisesRegex(Blocked, "byte limit"):
                self.store.get()
        self.assertEqual(self.store.get(), initial)

    def test_invalid_stored_plan_fails_closed(self):
        self.seed()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("UPDATE master_plan SET body='{}'")
        with self.assertRaisesRegex(Blocked, "Invalid master plan"):
            self.store.get()
