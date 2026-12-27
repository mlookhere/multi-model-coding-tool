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
