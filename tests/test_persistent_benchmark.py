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
from frontier.providers import Response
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


    def test_follow_up_reuses_plan_and_measures_incremental_usage(self):
        changes = {"extra-api": task("extra-api.py", deps=["api"]),
                   "extra-docs": task("extra-docs.md", deps=["docs"])}
        class FollowUpProvider(WaveProvider):
            def invoke(self, role, prompt, spec, root, logs, name, readonly):
                if '"id":"extra-api"' in prompt or '"id":"extra-docs"' in prompt:
                    if not readonly:
                        path = "extra-api.py" if '"id":"extra-api"' in prompt else "extra-docs.md"
                        (root / path).write_text("updated\n", encoding="utf-8")
                        data = {"summary": "Updated", "blockers": []}
                    else:
                        data = {"verdict": "APPROVED", "findings": []}
                    return Response(data, {"input": 10, "output": 5, "total": 15,
                        "cache_read": 0, "cache_write": 0, "provider": "codex"},
                        (DEFAULTS["codex"][role].name,))
                return super().invoke(role, prompt, spec, root, logs, name, readonly)
        class FollowUpReviewer(CombinedReviewer):
            def invoke(self, role, prompt, spec, root, logs, name, readonly):
                if '"id":"extra-api"' not in prompt:
                    return super().invoke(role, prompt, spec, root, logs, name, readonly)
                assert role == "frontier" and readonly
                assert (root / "extra-api.py").read_text().strip() == "updated"
                assert (root / "extra-docs.md").read_text().strip() == "updated"
                return Response({"verdict": "APPROVED", "findings": []},
                    {"input": 10, "output": 5, "total": 15, "cache_read": 0,
                     "cache_write": 0, "provider": "codex"}, (DEFAULTS["codex"][role].name,))
        def factory(settings, mode):
            return FollowUpReviewer() if mode == "combined" else FollowUpProvider(None)
        report = self.run_pairs(factory, follow_up=changes)
        self.assertEqual(report["comparable_pairs"], 1)
        self.assertEqual(report["scheduling_reason"], "multi_phase_observation_not_single_wave_evidence")
        for mode, total in (("sequential", 60), ("wave", 75)):
            arm = report["pairs"][0][mode]
            self.assertEqual([p["reported_total"] for p in arm["phases"]], [total, total])
            self.assertEqual(arm["phases"][1]["accepted"], ["extra-api", "extra-docs"])
            self.assertEqual(arm["reported_total"], 2 * total)
            self.assertGreater(arm["phases"][1]["prompt_bytes"], 0)
            self.assertEqual(PlanStore(shared_state_dir(Path(arm["project"]))).get()["revision"], 2)
        self.assertEqual(self.plan.get()["revision"], 1)
        self.assertFalse((self.output / "unreviewed-scheduling-evidence.json").exists())

    def test_follow_up_rejects_scope_conflicts_before_spending(self):
        changes = {"extra": task("api.py"), "other": task("other.py")}
        with self.assertRaisesRegex(Blocked, "previously accepted scopes"):
            self.run_pairs(self.factory, follow_up=changes)
        self.assertFalse(self.output.exists())
        self.assertEqual(UsageLedger(self.root).summary()["calls"], 0)
