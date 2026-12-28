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
        self.assertIsNone(report["net_summary"])
        self.assertEqual(report["scheduling_reason"], "project_overhead_unmeasured")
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


    def baseline_factory(self, settings, mode, *, outside_scope=False):
        from frontier.providers import PLAN, WORK, REVIEW
        if mode != "frontier_baseline":
            return self.factory(settings, mode)
        class Baseline:
            def invoke(self, role, prompt, spec, root, logs, name, readonly):
                assert role == "frontier"
                if spec == PLAN:
                    data = {"work_order": "Implement exact requested task", "acceptance": ["Tests pass"],
                            "risks": [], "action": "none", "context_files": [], "context_notes": []}
                elif spec == WORK:
                    path = "docs.md" if "Update docs.md" in prompt else "api.py"
                    (root / path).write_text("updated\n", encoding="utf-8")
                    if outside_scope:
                        (root / "unexpected.txt").write_text("bad", encoding="utf-8")
                    data = {"summary": "Updated", "blockers": []}
                else:
                    assert spec == REVIEW
                    data = {"verdict": "APPROVED", "findings": []}
                return Response(data, {"input": 10, "output": 5, "total": 15,
                    "cache_read": 0, "cache_write": 0, "provider": "codex"},
                    (DEFAULTS["codex"][role].name,))
        return Baseline()

    def test_frontier_baseline_repeats_planning_and_preserves_comparable_quality(self):
        report = self.run_pairs(self.baseline_factory, include_frontier_baseline=True)
        self.assertEqual(report["frontier_comparable_pairs"], 1)
        arm = report["pairs"][0]["frontier_baseline"]
        self.assertEqual(arm["reported_total"], 90)
        self.assertEqual(arm["role_tokens"], {"worker": 0, "specialist": 0, "frontier": 90})
        self.assertEqual(arm["calls"], 6)
        self.assertTrue(arm["complete_accounting"])
        self.assertAlmostEqual(report["summary"]["comparisons"]["sequential_vs_frontier_baseline"]
                               ["reported_tokens_reduction"], 1/3)
        self.assertEqual(head(self.root), self.base)

    def test_frontier_baseline_scope_violation_retains_cost_and_suppresses_comparison(self):
        def factory(settings, mode):
            return self.baseline_factory(settings, mode, outside_scope=True)
        report = self.run_pairs(factory, include_frontier_baseline=True)
        arm = report["pairs"][0]["frontier_baseline"]
        self.assertEqual(arm["status"], "BLOCKED")
        self.assertIn("outside scope", arm["reason"])
        self.assertEqual(arm["reported_total"], 45)
        self.assertEqual(report["frontier_comparable_pairs"], 0)
        self.assertIsNone(report["summary"]["comparisons"]["sequential_vs_frontier_baseline"]
                          ["reported_tokens_reduction"])


    def test_exact_legacy_release_runs_with_external_accounting(self):
        from frontier.legacy_benchmark import LEGACY_COMMIT
        from frontier.providers import PLAN, WORK, REVIEW
        source = Path(__file__).resolve().parents[1]
        class LegacyProvider:
            def invoke(self, role, prompt, spec, root, logs, name, readonly):
                if spec == PLAN:
                    self.assert_role(role, "frontier")
                    data = {"work_order": "Implement requested task", "acceptance": ["Tests pass"],
                            "risks": [], "action": "none", "context_files": [], "context_notes": []}
                elif spec == WORK:
                    self.assert_role(role, "worker")
                    path = "docs.md" if "Update docs.md" in prompt else "api.py"
                    (root / path).write_text("updated\n", encoding="utf-8")
                    data = {"summary": "Updated", "blockers": []}
                else:
                    assert spec == REVIEW and readonly
                    self.assert_role(role, "frontier")
                    data = {"verdict": "APPROVED", "findings": []}
                return Response(data, {"input": 10, "output": 5, "total": 15,
                    "cache_read": 0, "cache_write": 0, "provider": "codex"},
                    (DEFAULTS["codex"][role].name,))

            @staticmethod
            def assert_role(actual, expected):
                if actual != expected:
                    raise AssertionError(f"Unexpected legacy role: {actual}")

        def factory(settings, mode):
            return LegacyProvider() if mode == "legacy_v016" else self.factory(settings, mode)
        report = self.run_pairs(factory, legacy_source=source)
        self.assertEqual(report["legacy_commit"], LEGACY_COMMIT)
        self.assertEqual(head(self.output / "runtime-v0.1.6"), LEGACY_COMMIT)
        self.assertEqual(report["legacy_comparable_pairs"], 1)
        arm = report["pairs"][0]["legacy_v016"]
        self.assertTrue(arm["complete_accounting"])
        self.assertEqual(arm["reported_total"], 90)
        self.assertEqual(arm["role_tokens"], {"worker": 30, "specialist": 0, "frontier": 60})
        self.assertEqual(arm["calls"], 6)
        self.assertEqual(head(self.root), self.base)

    def test_missing_legacy_revision_refuses_before_spending(self):
        with self.assertRaises(Blocked):
            self.run_pairs(self.factory, legacy_source=self.root)
        self.assertFalse(self.output.exists())
        self.assertEqual(UsageLedger(self.root).summary()["calls"], 0)


    def overhead_document(self, *, arms=("sequential", "wave")):
        from frontier.scheduling import preview_schedule
        from frontier.completion import settings_digest
        preview = preview_schedule(self.root, self.settings, target_branch=self.branch,
                                    required={"requirements.shared": 1}, provider_limit=2)
        def zero():
            return {"no_model_calls": True, "seconds": 1}
        return {"version": 1, "workload_sha256": preview["workload_sha256"],
                "settings_sha256": settings_digest(self.settings), "follow_up_plan_sha256": None,
                "repetitions": [{arm: {"setup": zero(), "maintenance": zero()} for arm in arms}]}

    def overhead_project(self, name, *, unknown=False):
        project = self.root.parent / name
        project.mkdir()
        git(project, "init")
        ledger = UsageLedger(project)
        call = ledger.begin(project, "01-author", "frontier", self.settings, 50)
        ledger.finish(call, None if unknown else {"provider": "codex", "input": 30,
            "output": 10, "total": 40, "cache_read": 0, "cache_write": 0})
        return project

    def test_measured_overhead_changes_net_comparison_without_changing_execution(self):
        doc = self.overhead_document()
        project = self.overhead_project("authoring")
        doc["repetitions"][0]["sequential"]["setup"] = {"project": str(project), "seconds": 5}
        report = self.run_pairs(self.factory, overhead=doc, confirmed_overhead_review=True)
        self.assertEqual(report["summary"]["arms"]["sequential"]["reported_tokens"], 60)
        self.assertEqual(report["net_summary"]["arms"]["sequential"]["reported_tokens"], 100)
        self.assertEqual(report["net_summary"]["arms"]["wave"]["reported_tokens"], 75)
        self.assertAlmostEqual(report["net_summary"]["comparisons"]["wave_vs_sequential"]
                               ["reported_tokens_reduction"], .25)
        self.assertEqual(report["overhead_evidence"][0]["sequential"]["setup"]["calls"], 1)
        self.assertEqual(UsageLedger(project).summary()["calls"], 1)
        self.assertEqual(UsageLedger(self.root).summary()["calls"], 0)

    def test_missing_and_unknown_overhead_never_claim_net_savings(self):
        doc = self.overhead_document()
        project = self.overhead_project("failed-authoring", unknown=True)
        doc["repetitions"][0]["wave"]["maintenance"] = {"project": str(project), "seconds": 5}
        report = self.run_pairs(self.factory, overhead=doc, confirmed_overhead_review=True)
        self.assertEqual(report["comparable_pairs"], 1)
        self.assertIsNone(report["net_summary"]["comparisons"]["wave_vs_sequential"]
                          ["reported_tokens_reduction"])
        self.assertFalse((self.output / "unreviewed-scheduling-evidence.json").exists())

    def test_overhead_requires_review_and_rejects_duplicate_ledger_before_calls(self):
        doc = self.overhead_document()
        with self.assertRaisesRegex(Blocked, "reviewed confirmation"):
            self.run_pairs(self.factory, overhead=doc)
        project = self.overhead_project("shared-authoring")
        for arm in ("sequential", "wave"):
            doc["repetitions"][0][arm]["setup"] = {"project": str(project), "seconds": 5}
        with self.assertRaisesRegex(Blocked, "must not share"):
            self.run_pairs(self.factory, overhead=doc, confirmed_overhead_review=True)
        self.assertFalse(self.output.exists())
        self.assertEqual(UsageLedger(self.root).summary()["calls"], 0)


    def test_identical_wrong_trees_fail_independent_acceptance(self):
        expected = {"base": self.base, "trees": [git(self.root, "rev-parse", "HEAD^{tree}").decode().strip()]}
        report = self.run_pairs(self.factory, expected_trees=expected)
        self.assertEqual(report["comparable_pairs"], 0)
        for arm in ("sequential", "wave"):
            item = report["pairs"][0][arm]
            self.assertEqual(item["status"], "BLOCKED")
            self.assertIn("Independent expected tree mismatch", item["reason"])
            self.assertFalse(item["phases"][0]["expected_tree_matches"])
            self.assertGreater(item["reported_total"], 0)

    def test_expected_trees_require_matching_base_and_phase_count(self):
        with self.assertRaisesRegex(Blocked, "Expected trees"):
            self.run_pairs(self.factory, expected_trees={"base": self.base, "trees": []})
        self.assertFalse(self.output.exists())
        self.assertEqual(UsageLedger(self.root).summary()["calls"], 0)

    def test_plan_fixture_has_known_trees_and_protected_gates(self):
        import json
        import subprocess
        from frontier.fixtures import prepare_plan_fixture
        from frontier.config import read_settings
        from frontier.repository import status, file_digest
        fixture = prepare_plan_fixture(self.root.parent / "plan-fixture", "codex")
        project = Path(fixture["project"])
        expected = json.loads(Path(fixture["expected_trees"]).read_text(encoding="utf-8"))
        settings = read_settings(Path(fixture["config"]))
        self.assertEqual(expected["base"], head(project))
        self.assertEqual(status(project), b"")
        self.assertEqual(UsageLedger(project).summary()["calls"], 0)
        self.assertEqual(git(project, "config", "--local", "user.name").decode().strip(), "Frontier Fixture")
        self.assertEqual(git(project, "config", "--local", "user.email").decode().strip(), "fixture@example.invalid")
        self.assertEqual(git(project, "config", "--local", "commit.gpgsign").decode().strip(), "false")
        self.assertEqual(git(project, "config", "--local", "core.hooksPath").decode().strip(),
                         str(project.parent / "no-hooks"))
        self.assertEqual(settings.protected_files[str(Path(fixture["acceptance"]))],
                         file_digest(Path(fixture["acceptance"])))
        for phase, changes in enumerate(({"dashboard": "Overview", "theme": "dark"},
                                        {"locale": "en-GB", "refresh": "60"})):
            for name, value in changes.items():
                (project / (name + ".txt")).write_bytes((value + "\n").encode("utf-8"))
            git(project, "add", "--", ".")
            self.assertEqual(git(project, "write-tree").decode().strip(), expected["trees"][phase])
            subprocess.run(settings.gates[0], cwd=project, check=True, capture_output=True)
            git(project, "commit", "-m", f"Fixture phase {phase + 1}")
            self.assertEqual(status(project), b"")
        (project / "theme.txt").write_text("unexpected", encoding="utf-8")
        self.assertNotEqual(subprocess.run(settings.gates[0], cwd=project, capture_output=True).returncode, 0)
