"""Real clone and integration tests with explicitly fake provider telemetry."""
from pathlib import Path
import tempfile
import sys
import unittest

from frontier.config import Blocked, DEFAULTS, Settings
from frontier.knowledge import KnowledgeStore, shared_state_dir
from frontier.persistent_benchmark import run_persistent_pairs
from frontier.plan_store import PlanStore
from frontier.repository import git, head
from frontier.usage import UsageLedger
from test_parallel_worktrees import task, WaveProvider, CombinedReviewer


class PersistentBenchmarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "source"
        self.root.mkdir()
        git(self.root, "init")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("original\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Initial")
        self.base = head(self.root)
        self.branch = git(self.root, "symbolic-ref", "--short", "HEAD").decode().strip()
        self.plan = PlanStore(shared_state_dir(self.root))
        self.plan.create("Build app", {"api": task("api.py"), "docs": task("docs.md")})
        KnowledgeStore(self.root).put("requirements.shared", "Keep tests green")
        self.settings = Settings("codex", DEFAULTS["codex"],
                                 ((sys.executable, "-c", "pass"),), max_repairs=0)
        self.output = self.root.parent / "results"

    def run_pairs(self, factory, **kwargs):
        return run_persistent_pairs(self.root, self.settings, self.output,
            target_branch=self.branch, required={"requirements.shared": 1},
            repetitions=1, authorize_live=True, authorize_commits=True,
            provider_factory=factory, **kwargs)

    def factory(self, settings, mode):
        return CombinedReviewer() if mode == "combined" else WaveProvider(None)

    def test_matched_clones_count_combined_review_and_leave_source_unchanged(self):
        report = self.run_pairs(self.factory)
        self.assertEqual(report["comparable_pairs"], 1)
        pair = report["pairs"][0]
        self.assertEqual(pair["sequential"]["reported_total"], 60)
        self.assertEqual(pair["wave"]["reported_total"], 75)
        self.assertEqual(pair["sequential"]["tree"], pair["wave"]["tree"])
        self.assertEqual(report["provider_mode"], "fixture")
        self.assertFalse((self.output / "unreviewed-scheduling-evidence.json").exists())
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(UsageLedger(self.root).summary()["calls"], 0)

    def test_rejected_wave_preserves_cost_without_claiming_comparability(self):
        def factory(settings, mode):
            return CombinedReviewer(reject=True) if mode == "combined" else WaveProvider(None)
        report = self.run_pairs(factory)
        self.assertEqual(report["comparable_pairs"], 0)
        self.assertEqual(report["pairs"][0]["wave"]["reported_total"], 75)
        self.assertFalse(report["pairs"][0]["wave"]["complete_accounting"])
        self.assertEqual(report["pairs"][0]["wave"]["status"], "BLOCKED")

    def test_requires_authorization_and_refuses_bypassing_clone_budget(self):
        with self.assertRaisesRegex(Blocked, "authorization"):
            run_persistent_pairs(self.root, self.settings, self.output, target_branch=self.branch)
        UsageLedger(self.root).change_budget(100, confirmed=True)
        with self.assertRaisesRegex(Blocked, "cannot bypass"):
            self.run_pairs(self.factory)
        self.assertFalse(self.output.exists())
