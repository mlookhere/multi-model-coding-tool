import json
from pathlib import Path
import sys
import tempfile
import unittest

from frontier.benchmark import metrics, run_pair, summarize
from frontier.config import DEFAULTS, Settings
from test_core import FakeProvider, git


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.source = self.base / "source"
        self.source.mkdir()
        git(self.source, "init")
        git(self.source, "config", "user.email", "test@example.invalid")
        git(self.source, "config", "user.name", "Test")
        (self.source / "value.txt").write_text("old", encoding="utf-8")
        git(self.source, "add", "value.txt")
        git(self.source, "commit", "-m", "baseline")
        self.settings = Settings("codex", DEFAULTS["codex"],
            ((sys.executable, "-c", "assert open('value.txt').read() == 'good'"),),
            routing_weights={"worker": 1, "specialist": 3, "frontier": 10})

    def test_paired_runs_and_alternating_order(self):
        order = []
        def factory(settings, arm):
            order.append(arm)
            self.assertFalse(settings.context_cache)
            self.assertEqual(settings.routing_weights, {})
            return FakeProvider()
        result = run_pair(self.source, self.settings, "Update value",
                          self.base / "results", 2, provider_factory=factory)
        self.assertEqual(order, ["routed", "frontier_baseline", "frontier_baseline", "routed"])
        self.assertEqual(result["status"], "FINISHED")
        self.assertEqual(result["summary"]["comparable_pairs"], 2)
        self.assertEqual(result["summary"]["comparison"]["raw_tokens_reduction"], 0)
        self.assertAlmostEqual(result["summary"]["comparison"]["weighted_units_reduction"], 0.3)
        self.assertEqual((self.source / "value.txt").read_text(), "old")
        for pair in result["pairs"]:
            for arm in ("routed", "frontier_baseline"):
                report = json.loads((Path(pair[arm]["run"]) / "result.json").read_text())
                self.assertEqual(report["mode"], arm)
                roles = [call["role"] for call in report["usage"]["calls"]]
                self.assertEqual(roles, ["frontier", "frontier" if arm == "frontier_baseline" else "worker", "frontier"])

    def test_failed_arm_not_comparable(self):
        def factory(settings, arm):
            return FakeProvider(reject=3 if arm == "frontier_baseline" else 0)
        result = run_pair(self.source, self.settings, "Update value",
                          self.base / "failed", provider_factory=factory)
        self.assertEqual(result["summary"]["arms"]["frontier_baseline"]["failed"], 1)
        self.assertEqual(result["summary"]["comparable_pairs"], 0)
        self.assertIsNone(result["summary"]["comparison"]["raw_tokens_reduction"])
        self.assertGreater(result["summary"]["arms"]["frontier_baseline"]["raw_tokens"], 0)

    def test_missing_usage_is_not_zero(self):
        self.assertIsNone(metrics({}, {})["raw_tokens"])
        self.assertIsNone(metrics({"usage": {"calls": [{"role": "worker", "usage": None}],
                                            "unknown_calls": 1}}, {})["raw_tokens"])


if __name__ == "__main__":
    unittest.main()
