"""Durable accounting tests with real Git, SQLite and fake providers."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from frontier.config import Blocked, DEFAULTS, Settings
from frontier.engine import Engine
from frontier.providers import Response, WORK
from frontier.repository import git, state_dir
from frontier.usage import UsageLedger


def usage(provider="codex"):
    return {"provider": provider, "input": 10, "output": 5, "cache_read": 3,
            "cache_write": None, "total": 15 if provider == "codex" else 18}


class UsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "commit", "--allow-empty", "-m", "Initial")
        self.settings = Settings(provider="codex", models=DEFAULTS["codex"], gates=(("test",),))
        self.ledger = UsageLedger(self.root)

    def test_pending_failed_and_reported_across_restart(self):
        a = self.ledger.begin(self.root, "first", "worker", self.settings, 100)
        b = self.ledger.begin(self.root, "second", "worker", self.settings, 100)
        self.ledger.begin(self.root, "third", "worker", self.settings, 100)
        self.ledger.finish(a, usage())
        self.ledger.finish(b, None, failed=True)
        result = UsageLedger(self.root).summary()
        self.assertEqual((result["calls"], result["reported_total"], result["unknown_calls"], result["pending_calls"]),
                         (3, 15, 2, 1))
        self.assertEqual(result["groups"][0]["failed_calls"], 1)
        self.assertFalse(result["complete_telemetry"])
        with self.assertRaises(Blocked):
            self.ledger.finish(a, usage())
        with self.assertRaises(Blocked):
            self.ledger.begin(self.root, "first", "worker", self.settings, 100)

    def test_cross_worktree_concurrent_invocations(self):
        other = self.root.parent / "other"
        git(self.root, "worktree", "add", "--detach", str(other), "HEAD")
        def invoke(path):
            ledger = UsageLedger(path)
            call = ledger.begin(path, "first", "worker", self.settings, 20)
            ledger.finish(call, usage())
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(invoke, [self.root, other]))
        result = self.ledger.summary()
        self.assertEqual(result["reported_total"], 30)
        self.assertEqual(result["calls"], 2)
        self.assertTrue(result["complete_telemetry"])
        self.assertEqual(UsageLedger(other).summary(), result)

    def test_engine_records_before_invocation_and_preserves_unknown(self):
        ledger = self.ledger
        class Provider:
            def invoke(self, *args):
                if ledger.summary()["pending_calls"] != 1:
                    raise AssertionError("Call not durably recorded before invocation")
                raise Blocked("Provider failed")
        engine = Engine(self.root, self.settings, Provider())
        engine.logs = state_dir(self.root) / "test-run"
        engine.logs.mkdir()
        with self.assertRaisesRegex(Blocked, "Provider failed"):
            engine._call("worker", "implement", "task", WORK, False)
        result = ledger.summary()
        self.assertEqual((result["calls"], result["unknown_calls"], result["pending_calls"]), (1, 1, 0))
        self.assertEqual(engine.unknown, 1)

    def test_invalid_telemetry_and_provider_cache_semantics(self):
        claude = Settings(provider="claude", models=DEFAULTS["claude"], gates=(("test",),))
        a = self.ledger.begin(self.root, "a", "frontier", claude, 10)
        self.ledger.finish(a, usage("claude"))
        b = self.ledger.begin(self.root, "b", "frontier", self.settings, 10)
        self.ledger.finish(b, usage() | {"total": 999})
        result = self.ledger.summary()
        self.assertEqual(result["reported_total"], 18)
        self.assertEqual(result["unknown_calls"], 1)
        self.assertEqual(result["groups"][0]["cache_write_unknown"], 1)


    def test_clone_budget_counts_prior_calls_and_blocks_at_exact_ceiling(self):
        from frontier.usage import UsageLedger
        call = self.ledger.begin(self.root, "prior", "worker", self.settings, 10)
        self.ledger.finish(call, usage())
        self.ledger.change_budget(30, confirmed=True)
        other = UsageLedger(self.root)
        call = other.begin(self.root, "next", "worker", self.settings, 10)
        self.assertIsNone(other.finish(call, usage()))
        with self.assertRaisesRegex(Blocked, "budget exhausted"):
            other.begin(self.root, "blocked", "worker", self.settings, 10)
        self.assertEqual(other.budget()["remaining"], 0)
        self.assertEqual(other.summary()["calls"], 2)

    def test_clone_budget_pending_and_unknown_cost_block_additional_calls(self):
        self.ledger.change_budget(100, confirmed=True)
        call = self.ledger.begin(self.root, "pending", "worker", self.settings, 10)
        with self.assertRaisesRegex(Blocked, "unknown or pending"):
            self.ledger.begin(self.root, "second", "worker", self.settings, 10)
        with self.assertRaisesRegex(Blocked, "pending"):
            self.ledger.change_budget(None, confirmed=True)
        self.ledger.finish(call, None, failed=True)
        self.assertIsNone(self.ledger.budget()["remaining"])
        with self.assertRaisesRegex(Blocked, "unknown or pending"):
            self.ledger.begin(self.root, "third", "worker", self.settings, 10)
        self.ledger.change_budget(None, confirmed=True)
        self.assertEqual(self.ledger.summary()["unknown_calls"], 1)

    def test_clone_budget_cross_worktree_race_allows_only_one_pending_call(self):
        other = self.root.parent / "other"
        git(self.root, "worktree", "add", "--detach", str(other), "HEAD")
        self.ledger.change_budget(100, confirmed=True)
        def begin(path):
            try:
                return UsageLedger(path).begin(path, "race", "worker", self.settings, 10)
            except Blocked:
                return None
        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(begin, [self.root, other]))
        self.assertEqual(sum(x is not None for x in ids), 1)
        self.assertEqual(self.ledger.budget()["pending_calls"], 1)

    def test_clone_budget_overshoot_is_retained_and_blocks_engine(self):
        self.ledger.change_budget(10, confirmed=True)
        class Provider:
            def invoke(self, *args):
                return Response({"summary": "done", "blockers": []}, usage(), ())
        engine = Engine(self.root, self.settings, Provider())
        engine.logs = state_dir(self.root) / "budget-run"
        engine.logs.mkdir()
        with self.assertRaisesRegex(Blocked, "budget exceeded"):
            engine._call("worker", "implement", "task", WORK, False)
        self.assertEqual(self.ledger.budget()["reported_total"], 15)
        self.assertEqual(engine.total, 15)
        with self.assertRaisesRegex(Blocked, "budget exhausted"):
            engine._call("worker", "implement", "task", WORK, False)

    def test_budget_requires_confirmation_and_refuses_wave(self):
        with self.assertRaisesRegex(Blocked, "confirmation"):
            self.ledger.change_budget(100)
        self.ledger.change_budget(100, confirmed=True)
        with self.assertRaisesRegex(Blocked, "sequential"):
            self.ledger.begin(self.root, "wave", "worker", self.settings, 10, mode="wave")
        self.assertEqual(self.ledger.summary()["calls"], 0)


    def test_reconcile_stopped_pending_preserves_unknown_cost(self):
        self.ledger.change_budget(100, confirmed=True)
        call = self.ledger.begin(self.root, "crash", "worker", self.settings, 10)
        with self.assertRaisesRegex(Blocked, "stopped confirmation"):
            self.ledger.reconcile_interrupted(call)
        self.assertEqual(self.ledger.pending()["items"][0]["id"], call)
        result = self.ledger.reconcile_interrupted(call, confirmed_stopped=True)
        self.assertIsNone(result["usage"])
        self.assertEqual(result["outcome"], "interrupted")
        self.assertEqual(self.ledger.pending()["items"], [])
        self.assertEqual(self.ledger.budget()["unknown_calls"], 1)
        with self.assertRaisesRegex(Blocked, "unknown or pending"):
            self.ledger.check_available()
        with self.assertRaisesRegex(Blocked, "not pending"):
            self.ledger.finish(call, usage())
        with self.assertRaisesRegex(Blocked, "not pending"):
            self.ledger.reconcile_interrupted(call, confirmed_stopped=True)
        self.ledger.change_budget(None, confirmed=True)
        summary = self.ledger.summary()
        self.assertEqual(summary["unknown_calls"], 1)
        self.assertEqual(summary["groups"][0]["interrupted_calls"], 1)
        with self.ledger._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM usage_reconciliations").fetchone()[0], 1)

    def test_pending_listing_is_bounded_and_does_not_show_terminal_calls(self):
        ids = [self.ledger.begin(self.root, str(i), "worker", self.settings, 10) for i in range(4)]
        self.ledger.finish(ids[0], usage())
        first = self.ledger.pending(limit=2)
        self.assertEqual([r["id"] for r in first["items"]], sorted(ids[1:])[:2])
        tail = self.ledger.pending(limit=2, after=first["next_after"])
        self.assertEqual([r["id"] for r in tail["items"]], sorted(ids[1:])[2:])
        self.assertIsNone(tail["next_after"])
        self.assertEqual(first["liveness"], "unverified")
        with self.assertRaises(Blocked):
            self.ledger.pending(after="../outside")
        with self.assertRaises(Blocked):
            self.ledger.pending(limit=True)

    def test_reconciliation_never_changes_terminal_telemetry(self):
        call = self.ledger.begin(self.root, "done", "worker", self.settings, 10)
        self.ledger.finish(call, usage())
        with self.assertRaisesRegex(Blocked, "not pending"):
            self.ledger.reconcile_interrupted(call, confirmed_stopped=True)
        self.assertEqual(self.ledger.summary()["reported_total"], 15)
