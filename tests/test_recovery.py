"""Recovery retains files and prevents stale lease reuse."""
from pathlib import Path
import sys
import tempfile
import unittest

from frontier.agents import AgentRegistry
from frontier.config import Blocked, DEFAULTS, Settings
from frontier.knowledge import shared_state_dir
from frontier.plan_store import PlanStore
from frontier.recovery import inventory, abandon_wave
from frontier.repository import git, head, state_dir
from frontier.worktrees import provision


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("original", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Initial")
        self.base = head(self.root)
        self.branch = git(self.root, "symbolic-ref", "--short", "HEAD").decode().strip()
        self.registry = AgentRegistry(shared_state_dir(self.root))
        PlanStore(shared_state_dir(self.root)).create("Build", {
            "api": {"objective": "Update API", "scope": ["api.py"], "acceptance": ["Tests pass"],
                    "depends_on": [], "knowledge": {}}})
        self.settings = Settings(provider="codex", models=DEFAULTS["codex"],
                                 gates=((sys.executable, "-c", "pass"),))
        self.lease = self.reserve()[0]
        self.path, _ = provision(self.root, self.lease, target_branch=self.branch, base=self.base)

    def reserve(self):
        return self.registry.reserve_batch(self.root, self.branch, self.settings, {}, limit=1)

    def abandon(self, snapshot, confirmed=True):
        return abandon_wave(self.root, target_branch=self.branch, expected_head=self.base,
                            expected_snapshot=snapshot, confirmed_stopped=confirmed)

    def test_expired_wave_preserved_and_new_token_issued(self):
        (self.path / "api.py").write_text("retained", encoding="utf-8")
        with self.registry._connect() as db:
            db.execute("UPDATE assignments SET expires=0")
        info = inventory(self.root)
        self.assertTrue(info["assignments"][0]["expired"])
        self.assertNotIn(self.lease["token"], str(info))
        with self.assertRaisesRegex(Blocked, "confirmation"):
            self.abandon(info["snapshot"], False)
        event = self.abandon(info["snapshot"])
        self.assertEqual(event["status"], "abandoned")
        self.assertEqual((self.path / "api.py").read_text(), "retained")
        with self.assertRaises(Blocked):
            self.registry.current(self.lease["agent"], self.lease["token"])
        next_lease = self.reserve()[0]
        self.assertNotEqual(next_lease["token"], self.lease["token"])
        self.assertEqual(next_lease["agent"], self.lease["agent"])
        with self.registry._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_events").fetchone()[0], 1)

    def test_snapshot_change_blocks_recovery(self):
        before = inventory(self.root)
        self.registry.renew(self.lease["agent"], self.lease["token"], seconds=100)
        with self.assertRaisesRegex(Blocked, "snapshot changed"):
            self.abandon(before["snapshot"])
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)

    def test_existing_lock_blocks_recovery(self):
        lock = state_dir(self.path) / "active-run"
        lock.mkdir()
        with self.assertRaisesRegex(Blocked, "run lock"):
            self.abandon(inventory(self.root)["snapshot"])
        self.assertTrue(lock.is_dir())
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)

    def test_target_movement_blocks_recovery(self):
        git(self.root, "commit", "--allow-empty", "-m", "Moved")
        with self.assertRaisesRegex(Blocked, "target changed"):
            self.abandon(inventory(self.root)["snapshot"])
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)
