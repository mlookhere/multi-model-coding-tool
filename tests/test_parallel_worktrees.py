"""Deterministic independent waves and real detached worktree isolation."""
from pathlib import Path
import sys
import tempfile
import unittest

from frontier.agents import AgentRegistry
from frontier.config import Blocked, DEFAULTS, Settings
from frontier.knowledge import shared_state_dir
from frontier.parallel import overlaps, select_batch
from frontier.plan_store import PlanStore
from frontier.repository import git, head
from frontier.worktrees import provision, inspect_worktree


def task(path, *, deps=(), pins=None):
    return {"objective": "Update " + path, "scope": [path],
            "depends_on": list(deps), "acceptance": ["Tests pass"],
            "knowledge": pins or {}}


class WaveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("original\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Initial")
        self.base = head(self.root)
        self.branch = git(self.root, "symbolic-ref", "--short", "HEAD").decode().strip()
        state = shared_state_dir(self.root)
        self.plan = PlanStore(state)
        self.plan.create("Build app", {"api": task("api.py"), "docs": task("docs.md"),
                                      "ui": task("ui.py", deps=["api"])})
        self.registry = AgentRegistry(state)
        self.settings = Settings(provider="codex", models=DEFAULTS["codex"],
                                 gates=((sys.executable, "-c", "pass"),))

    def reserve(self, limit=2):
        return self.registry.reserve_batch(self.root, self.branch, self.settings, {}, limit=limit)

    def test_conflict_selection_and_dependency_order(self):
        plan = self.plan.amend(1, {"api-conflict": task("API.PY"),
                                  "docs-child": task("docs.md/child")})
        self.assertEqual(select_batch(plan, {}, limit=16), ["api", "docs"])
        self.assertTrue(overlaps("src/api", "src/API/nested.py"))
        self.assertFalse(overlaps("src/api", "src/api2"))
        self.assertEqual(select_batch(plan, {}, limit=1), ["api"])
        with self.assertRaises(Blocked):
            select_batch(plan, {}, limit=True)

    def test_shared_knowledge_serializes_candidates(self):
        plan = self.plan.amend(1, {"api": task("api.py", pins={"architecture.api": 1}),
                                   "docs": task("docs.md", pins={"architecture.api": 1})})
        self.assertEqual(select_batch(plan, {}, limit=16), ["api"])

    def test_reservation_wave_excludes_existing_assignments(self):
        leases = self.reserve()
        self.assertEqual([r["task"] for r in leases], ["api", "docs"])
        self.assertEqual(len({r["agent"] for r in leases}), 2)
        with self.assertRaisesRegex(Blocked, "Existing assignments"):
            self.reserve()

    def test_real_worktrees_are_isolated_and_lease_bound(self):
        first, second = self.reserve()
        a, prepared = provision(self.root, first, target_branch=self.branch, base=self.base)
        b, other = provision(self.root, second, target_branch=self.branch, base=self.base)
        self.assertNotEqual(a, b)
        self.assertEqual(prepared.task, "api")
        self.assertEqual(other.task, "docs")
        self.assertEqual(head(a), self.base)
        (a / "api.py").write_text("modified\n", encoding="utf-8")
        self.assertEqual((b / "api.py").read_text(encoding="utf-8"), "original\n")
        self.assertEqual((self.root / "api.py").read_text(encoding="utf-8"), "original\n")
        metadata = inspect_worktree(self.root, first["agent"], first["token"])
        self.assertEqual(metadata["status"], "prepared")
        self.assertNotIn("token", metadata)
        with self.assertRaisesRegex(Blocked, "already reserved"):
            provision(self.root, first, target_branch=self.branch, base=self.base)

    def test_changed_target_blocks_provisioning_and_retains_lease(self):
        first = self.reserve(1)[0]
        git(self.root, "commit", "--allow-empty", "-m", "New target")
        with self.assertRaisesRegex(Blocked, "Target changed"):
            provision(self.root, first, target_branch=self.branch, base=self.base)
        self.assertEqual(self.registry.current(first["agent"], first["token"])["task"], "api")
