import json
from pathlib import Path
import tempfile
import unittest
from dataclasses import replace

from frontier.config import DEFAULTS, Settings
from frontier.routing import attempt_usage, choose_repair, profile_key, task_terms


class RoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.settings = Settings("codex", DEFAULTS["codex"], (("test",),),
                                 routing_weights={"worker": 1, "specialist": 2, "frontier": 10})
        self.task = "Improve parser validation handling"
        self.index = 0

    def add(self, role, outcome, usage, *, settings=None, task=None, phase="repair"):
        self.index += 1
        folder = self.state / f"{self.index:032x}"
        folder.mkdir()
        report = {"routing": {"profile": profile_key(settings or self.settings),
                  "terms": task_terms(task or self.task),
                  "attempts": [{"phase": phase, "role": role, "outcome": outcome,
                                "usage": usage}]}}
        (folder / "result.json").write_text(json.dumps(report), encoding="utf-8")

    def history(self, specialist_usage=10):
        for outcome in ("approved", "review_rejected", "review_rejected", "review_rejected"):
            self.add("worker", outcome, {"worker": 100, "specialist": 0, "frontier": 100})
        for _ in range(3):
            self.add("specialist", "approved", {"worker": 0, "specialist": specialist_usage,
                                               "frontier": 20})

    def test_conservative_adaptation(self):
        self.history()
        decision = choose_repair(self.state, self.settings, self.task)
        self.assertEqual(decision["role"], "specialist")
        self.assertEqual(decision["reason"], "observed_repair_advantage")
        self.assertEqual(decision["samples"]["worker"]["samples"], 4)

    def test_no_adaptation_when_more_expensive(self):
        self.history(specialist_usage=10_000)
        self.assertEqual(choose_repair(self.state, self.settings, self.task)["role"], "worker")

    def test_unknown_usage_blocks_adaptation(self):
        self.history()
        self.add("worker", "unknown", None)
        result = choose_repair(self.state, self.settings, self.task)
        self.assertEqual(result["role"], "worker")
        self.assertEqual(result["samples"]["worker"]["unknown"], 1)

    def test_other_tasks_or_profiles_not_reused(self):
        self.history()
        self.assertEqual(choose_repair(self.state, self.settings, "Render image textures")["role"], "worker")
        changed = replace(self.settings, gates=(("other-test",),))
        self.assertEqual(choose_repair(self.state, changed, self.task)["role"], "worker")
        disabled = replace(self.settings, routing_weights={})
        self.assertEqual(choose_repair(self.state, disabled, self.task)["reason"], "weights_not_configured")

    def test_initial_attempts_not_used_for_repair(self):
        for _ in range(4):
            self.add("worker", "review_rejected", {"worker": 100, "specialist": 0, "frontier": 100},
                     phase="initial")
        self.assertEqual(choose_repair(self.state, self.settings, self.task)["samples"]["worker"]["samples"], 0)

    def test_attempt_usage_counts_review_and_unknown(self):
        calls = [{"role": "worker", "usage": {"total": 5}},
                 {"role": "frontier", "usage": {"total": 9}}]
        self.assertEqual(attempt_usage(calls), {"worker": 5, "specialist": 0, "frontier": 9})
        self.assertIsNone(attempt_usage(calls + [{"role": "frontier", "usage": None}]))


if __name__ == "__main__":
    unittest.main()
