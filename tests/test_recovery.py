"""Recovery retains files and prevents stale lease reuse."""
from pathlib import Path
import json
import sys
import tempfile
import unittest

from frontier.agents import AgentRegistry
from frontier.config import Blocked, DEFAULTS, Settings
from frontier.knowledge import shared_state_dir
from frontier.plan_store import PlanStore
from frontier.recovery import inventory, abandon_wave, archive_lock, abandon_sequential, inspect_processes
from frontier.repository import git, head, state_dir, exclusive_run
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


    def archive(self, info, scope, stopped=True):
        lock = next(row for row in info["locks"] if row["scope"] == scope)
        return archive_lock(self.root, scope=scope, expected_fingerprint=lock["fingerprint"],
                            expected_snapshot=info["snapshot"], confirmed_stopped=stopped)

    def test_archive_legacy_lock_preserves_assignment_and_worktree(self):
        state = state_dir(self.path)
        (state / "active-run").mkdir()
        info = inventory(self.root)
        scope = self.lease["agent"]
        with self.assertRaisesRegex(Blocked, "confirmation"):
            self.archive(info, scope, False)
        event = self.archive(info, scope)
        self.assertFalse((state / "active-run").exists())
        self.assertTrue(Path(event["archive"]).is_dir())
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)
        with exclusive_run(state):
            self.assertTrue((state / "active-run").is_dir())
        with self.registry._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_lock_events").fetchone()[0], 1)

    def test_archive_rejects_replaced_lock_and_unknown_contents(self):
        state = state_dir(self.path)
        lock = state / "active-run"
        lock.mkdir()
        info = inventory(self.root)
        (lock / ("owner-" + "1" * 32)).touch()
        with self.assertRaisesRegex(Blocked, "lock changed"):
            self.archive(info, self.lease["agent"])
        (lock / "unexpected").touch()
        self.assertIn("error", next(row for row in inventory(self.root)["locks"]
                                   if row["scope"] == self.lease["agent"]))

    def test_old_owner_cannot_clear_successor_lock(self):
        state = state_dir(self.path)
        lock = state / "active-run"
        # Simulate a stale finally handler after explicit archival. This is a
        # fencing test, not authorization to recover a live worker.
        with self.assertRaisesRegex(Blocked, "ownership changed"):
            with exclusive_run(state):
                self.archive(inventory(self.root), self.lease["agent"])
                lock.mkdir()
                (lock / ("owner-" + "2" * 32)).touch()
        self.assertTrue(lock.is_dir())
        self.assertTrue((lock / ("owner-" + "2" * 32)).is_file())

    def test_archive_snapshot_conflict_preserves_lock(self):
        state = state_dir(self.path)
        (state / "active-run").mkdir()
        info = inventory(self.root)
        self.registry.renew(self.lease["agent"], self.lease["token"], seconds=100)
        with self.assertRaisesRegex(Blocked, "snapshot changed"):
            self.archive(info, self.lease["agent"])
        self.assertTrue((state / "active-run").is_dir())


    def test_recover_wave_reserved_before_worktree_creation(self):
        self.abandon(inventory(self.root)["snapshot"])
        lease = self.reserve()[0]
        info = inventory(self.root)
        self.assertIsNone(info["assignments"][0]["path"])
        self.assertEqual(info["assignments"][0]["reserved_base"], self.base)
        self.assertEqual(self.abandon(info["snapshot"])["status"], "abandoned")
        self.assertNotEqual(self.reserve()[0]["token"], lease["token"])

    def test_recover_interrupted_worktree_provisioning(self):
        self.abandon(inventory(self.root)["snapshot"])
        lease = self.reserve()[0]
        from unittest.mock import patch
        from frontier.worktrees import git as real_git
        def fail_create(root, *args, **kwargs):
            if args[:2] == ("worktree", "add"):
                raise Blocked("Simulated interruption before creation")
            return real_git(root, *args, **kwargs)
        with patch("frontier.worktrees.git", side_effect=fail_create):
            with self.assertRaisesRegex(Blocked, "Simulated interruption"):
                provision(self.root, lease, target_branch=self.branch, base=self.base)
        info = inventory(self.root)
        self.assertEqual(info["assignments"][0]["worktree_status"], "provisioning")
        self.assertFalse(Path(info["assignments"][0]["path"]).exists())
        self.assertEqual(self.abandon(info["snapshot"])["status"], "abandoned")
        self.assertEqual(inventory(self.root)["assignments"], [])
        self.assertTrue(self.path.exists())

    def test_unbound_sequential_reservation_not_abandoned_as_wave(self):
        self.abandon(inventory(self.root)["snapshot"])
        self.registry.reserve_verified(self.root, self.branch, self.settings, {})
        info = inventory(self.root)
        self.assertIsNone(info["assignments"][0]["reserved_base"])
        with self.assertRaisesRegex(Blocked, "no verified wave origin"):
            self.abandon(info["snapshot"])
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)


    def test_retry_ceiling_persists_across_registry_instances_and_modes(self):
        from frontier.agents import MAX_ABANDONED_ATTEMPTS
        for attempt in range(MAX_ABANDONED_ATTEMPTS):
            self.abandon(inventory(self.root)["snapshot"])
            self.registry = AgentRegistry(shared_state_dir(self.root))
            if attempt + 1 < MAX_ABANDONED_ATTEMPTS:
                self.reserve()
        with self.assertRaisesRegex(Blocked, "retry ceiling"):
            self.reserve()
        with self.assertRaisesRegex(Blocked, "retry ceiling"):
            self.registry.reserve_verified(self.root, self.branch, self.settings, {})
        self.assertEqual(inventory(self.root)["assignments"], [])
        plan = PlanStore(shared_state_dir(self.root))
        task = dict(plan.get()["tasks"]["api"])
        task.pop("revision")
        task["objective"] = "Reassess API after failed attempts"
        plan.amend(1, {"api": task})
        self.assertEqual(self.reserve()[0]["revision"], 2)

    def test_release_clean_sequential_reservation_without_review(self):
        self.abandon(inventory(self.root)["snapshot"])
        lease = self.registry.reserve_verified(self.root, self.branch, self.settings, {})
        info = inventory(self.root)
        self.assertEqual(info["assignments"][0]["abandoned_attempts"], 1)
        result = abandon_sequential(self.root, target_branch=self.branch, expected_head=self.base,
            expected_snapshot=info["snapshot"], confirmed_stopped=True)
        self.assertEqual(result["status"], "abandoned")
        self.assertNotEqual(self.reserve()[0]["token"], lease["token"])

    def test_release_sequential_refuses_dirty_work(self):
        self.abandon(inventory(self.root)["snapshot"])
        self.registry.reserve_verified(self.root, self.branch, self.settings, {})
        (self.root / "api.py").write_text("unfinished", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "clean target"):
            abandon_sequential(self.root, target_branch=self.branch, expected_head=self.base,
                expected_snapshot=inventory(self.root)["snapshot"], confirmed_stopped=True)
        self.assertEqual((self.root / "api.py").read_text(), "unfinished")
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)

    def test_provision_refuses_new_base_for_old_reservation(self):
        self.abandon(inventory(self.root)["snapshot"])
        lease = self.reserve()[0]
        git(self.root, "commit", "--allow-empty", "-m", "New base")
        with self.assertRaisesRegex(Blocked, "reservation target mismatch"):
            provision(self.root, lease, target_branch=self.branch, base=head(self.root))
        self.assertIsNone(inventory(self.root)["assignments"][0]["path"])


    def process_journals(self, state):
        run = state / ("1" * 32)
        run.mkdir()
        for index, phase in enumerate(("running", "interrupted", "exited")):
            (run / f"0{index}-worker.process.json").write_text(json.dumps({
                "status": phase, "platform": "posix", "pid": 123 + index,
                "started_at": 100, "containment": "posix-group",
                "unexpected": self.lease["token"]}), encoding="utf-8")
        return run

    def test_process_inspection_pages_and_redacts_unrecognized_fields(self):
        run = self.process_journals(state_dir(self.path))
        result = inspect_processes(self.root, scope=self.lease["agent"], run_id=run.name, limit=2)
        self.assertEqual([r["status"] for r in result["records"]], ["running", "interrupted"])
        self.assertEqual(result["liveness"], "unverified")
        self.assertTrue(result["requires_stopped_confirmation"])
        self.assertNotIn(self.lease["token"], str(result))
        tail = inspect_processes(self.root, scope=self.lease["agent"], run_id=run.name,
                                limit=2, after=result["next_after"])
        self.assertEqual([r["status"] for r in tail["records"]], ["exited"])
        self.assertIsNone(tail["next_after"])
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)

    def test_process_inspection_rejects_arbitrary_paths(self):
        for run_id in ("../outside", "/tmp/outside", "unknown"):
            with self.assertRaisesRegex(Blocked, "Invalid process run"):
                inspect_processes(self.root, run_id=run_id)
        with self.assertRaisesRegex(Blocked, "Unknown recovery lock scope"):
            inspect_processes(self.root, scope="../outside", run_id="1" * 32)

    def test_process_inspection_flags_invalid_journal(self):
        run = self.process_journals(state_dir(self.root))
        (run / "03-worker.process.json").write_text("invalid", encoding="utf-8")
        (run / "04-worker.process.json").write_text(" " * 4097, encoding="utf-8")
        result = inspect_processes(self.root, run_id=run.name)
        self.assertEqual([r["status"] for r in result["records"]][-2:], ["unreadable", "unreadable"])

    def test_process_inspection_wave_review_and_target_logs(self):
        review = shared_state_dir(self.root) / "wave-reviews" / ("2" * 32)
        review.mkdir(parents=True)
        target = review / ("target-" + "3" * 32)
        target.mkdir()
        data = {"status": "exited", "platform": "nt", "pid": 123, "containment": "best-effort"}
        for folder in (review, target):
            (folder / "gate-0.process.json").write_text(json.dumps(data), encoding="utf-8")
            result = inspect_processes(self.root, scope="wave:" + review.name, run_id=folder.name)
            self.assertEqual(result["records"][0]["status"], "exited")


    def test_process_inspection_excludes_nonjournal_filenames_and_rejects_cursor(self):
        run = self.process_journals(state_dir(self.root))
        (run / "04-workerXprocessXjson").write_text("invalid", encoding="utf-8")
        (run / "05-worker.process.json.tmp").write_text("invalid", encoding="utf-8")
        result = inspect_processes(self.root, run_id=run.name)
        self.assertEqual(len(result["records"]), 3)
        with self.assertRaisesRegex(Blocked, "Invalid process inspection cursor"):
            inspect_processes(self.root, run_id=run.name, after="04-workerXprocessXjson")
