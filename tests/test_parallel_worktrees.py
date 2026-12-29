"""Deterministic independent waves and real detached worktree isolation."""
from pathlib import Path
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from unittest.mock import patch
from frontier.__main__ import main
import sys
from threading import Barrier
import tempfile
import unittest

from frontier.agents import AgentRegistry
from frontier.config import Blocked, DEFAULTS, Settings
from frontier.knowledge import shared_state_dir
from frontier.parallel import overlaps, select_batch
from frontier.plan_store import PlanStore
from frontier.repository import git, head
from frontier.worktrees import provision, inspect_worktree, transition
from frontier.wave import run_wave
from frontier.wave_integration import assemble_wave, combine_trees, review_wave, accept_wave, resume_wave, resume_staged_wave
from frontier.providers import Response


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

    def test_scope_preflight_detects_aliases_and_ancestors(self):
        from frontier.parallel import reject_overlapping_scopes
        for first, second in (("src/api", "SRC/API/child.py"),
                              ("api.py", "API.PY"),
                              ("caf\u00e9.py", "cafe\u0301.py")):
            plan = {"tasks": {"one": task(first), "two": task(second)}}
            with self.assertRaisesRegex(Blocked, "Overlapping task scopes"):
                reject_overlapping_scopes(plan)
        reject_overlapping_scopes({"tasks": {"one": task("src/api"),
                                             "two": task("src/api2")}})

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
        self.assertNotIn(first["token"], str(a))
        with self.assertRaisesRegex(Blocked, "already reserved"):
            provision(self.root, first, target_branch=self.branch, base=self.base)

    def test_changed_target_blocks_provisioning_and_retains_lease(self):
        first = self.reserve(1)[0]
        git(self.root, "commit", "--allow-empty", "-m", "New target")
        with self.assertRaisesRegex(Blocked, "Target changed"):
            provision(self.root, first, target_branch=self.branch, base=self.base)
        self.assertEqual(self.registry.current(first["agent"], first["token"])["task"], "api")


    def test_execution_ownership_rejects_other_worktree_and_duplicate_start(self):
        first, second = self.reserve()
        a, prepared = provision(self.root, first, target_branch=self.branch, base=self.base)
        b, _ = provision(self.root, second, target_branch=self.branch, base=self.base)
        with self.assertRaisesRegex(Blocked, "ownership"):
            transition(self.root, b, prepared, base=self.base,
                       expected="prepared", next_status="running")
        transition(self.root, a, prepared, base=self.base,
                   expected="prepared", next_status="running")
        with self.assertRaisesRegex(Blocked, "ownership"):
            transition(self.root, a, prepared, base=self.base,
                       expected="prepared", next_status="running")

    def test_two_workers_really_overlap_and_retain_reviewed_work(self):
        barrier = Barrier(2, timeout=20)
        result = run_wave(self.root, self.settings, target_branch=self.branch,
                          authorize_live=True, provider_factory=lambda: WaveProvider(barrier))
        self.assertEqual(result["status"], "reviewed_pending_integration")
        self.assertEqual(result["reported_total"], 60)
        self.assertEqual([item["task"] for item in result["tasks"]], ["api", "docs"])
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        for item in result["tasks"]:
            lease = self.registry.inspect(item["agent"])
            self.assertEqual(inspect_worktree(self.root, item["agent"], lease["token"])["status"],
                             "reviewed_pending_integration")
        with self.assertRaisesRegex(Blocked, "Existing assignments"):
            self.reserve()

    def test_rejected_worker_retains_all_reservations_and_blocks_wave(self):
        result = run_wave(self.root, self.settings, target_branch=self.branch,
                          authorize_live=True, provider_factory=lambda: WaveProvider(None, reject=True))
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(len(result["tasks"]), 2)
        # The default repair policy retries rejected work; identical rejected
        # evidence cannot receive another review, even after escalation.
        self.assertEqual(result["reported_total"], 90)
        for item in result["tasks"]:
            lease = self.registry.inspect(item["agent"])
            expected = "blocked" if item["task"] == "docs" else "reviewed_pending_integration"
            self.assertEqual(inspect_worktree(self.root, item["agent"], lease["token"])["status"],
                             expected)

    def test_wave_authorization_and_budget_before_reservation(self):
        from dataclasses import replace
        with self.assertRaisesRegex(Blocked, "authorization"):
            run_wave(self.root, self.settings, target_branch=self.branch)
        with self.assertRaisesRegex(Blocked, "finite token budget"):
            run_wave(self.root, replace(self.settings, max_tokens=100),
                     target_branch=self.branch, authorize_live=True)
        self.assertEqual(self.registry.list()["items"], [])

    def test_assemble_exact_union_without_target_changes(self):
        run_wave(self.root, self.settings, target_branch=self.branch,
                 authorize_live=True, provider_factory=lambda: WaveProvider(None))
        combined = assemble_wave(self.root, self.settings, target_branch=self.branch,
                                 confirmed_stopped=True)
        self.assertEqual(combined["status"], "combined_pending_review")
        self.assertEqual([x["task"] for x in combined["tasks"]], ["api", "docs"])
        self.assertEqual(git(self.root, "show", combined["tree"] + ":api.py").strip(), b"updated")
        self.assertEqual(git(self.root, "show", combined["tree"] + ":docs.md").strip(), b"updated")
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        self.assertEqual(git(self.root, "diff", "--cached"), b"")
        self.assertEqual(len(self.registry.list()["items"]), 2)

    def test_assembly_blocks_changed_reviewed_source(self):
        wave = run_wave(self.root, self.settings, target_branch=self.branch,
                        authorize_live=True, provider_factory=lambda: WaveProvider(None))
        (Path(wave["tasks"][0]["worktree"]) / "api.py").write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "evidence changed"):
            assemble_wave(self.root, self.settings, target_branch=self.branch, confirmed_stopped=True)
        self.assertEqual(head(self.root), self.base)

    def test_combination_rejects_overlap_and_outside_scope(self):
        wave = run_wave(self.root, self.settings, target_branch=self.branch,
                        authorize_live=True, provider_factory=lambda: WaveProvider(None))
        tree = wave["tasks"][0]["tree"]
        with self.assertRaisesRegex(Blocked, "Conflicting actual"):
            combine_trees(self.root, self.base, [(tree, ["api.py"]), (tree, ["api.py"])],
                          max_bytes=160000)
        with self.assertRaisesRegex(Blocked, "outside assignment scope"):
            combine_trees(self.root, self.base, [(tree, ["docs.md"])], max_bytes=160000)

    def test_assembly_requires_stopped_confirmation_and_all_reviews(self):
        with self.assertRaisesRegex(Blocked, "processes have stopped"):
            assemble_wave(self.root, self.settings, target_branch=self.branch)
        self.reserve()
        with self.assertRaisesRegex(Blocked, "Entire reserved wave"):
            assemble_wave(self.root, self.settings, target_branch=self.branch, confirmed_stopped=True)

    def reviewed_wave(self):
        return run_wave(self.root, self.settings, target_branch=self.branch,
                        authorize_live=True, provider_factory=lambda: WaveProvider(None))

    def combined_review(self, provider):
        return review_wave(self.root, self.settings, target_branch=self.branch,
                           confirmed_stopped=True, authorize_live=True, provider=provider)

    def test_combined_review_checks_real_combined_checkout(self):
        self.reviewed_wave()
        provider = CombinedReviewer()
        report = self.combined_review(provider)
        self.assertEqual(report["status"], "combined_reviewed_pending_commit")
        self.assertEqual(report["usage"]["reported_total"], 15)
        self.assertEqual(provider.calls, 1)
        self.assertEqual([g["code"] for g in report["gates"]], [0])
        self.assertTrue((Path(report["run"]) / "result.json").is_file())
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        self.assertTrue(all(r["status"] == "assigned" for r in self.registry.list()["items"]))

    def test_combined_gate_failure_blocks_review_even_after_local_pass(self):
        from dataclasses import replace
        # Each individual checkout changes one file; combined changes both.
        self.settings = replace(self.settings, gates=((sys.executable, "-c",
            "from pathlib import Path; assert not (Path('docs.md').exists() and "
            "Path('api.py').read_text().strip() == 'updated')"),))
        self.reviewed_wave()
        provider = CombinedReviewer()
        report = self.combined_review(provider)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(provider.calls, 0)
        self.assertIn("Combined gates failed", report["reason"])
        self.assertEqual(head(self.root), self.base)

    def test_combined_rejection_and_mutation_do_not_approve(self):
        self.reviewed_wave()
        for provider in (CombinedReviewer(reject=True), CombinedReviewer(mutate=True)):
            with self.subTest(provider=provider):
                report = self.combined_review(provider)
                self.assertEqual(report["status"], "BLOCKED")
                self.assertEqual(provider.calls, 1)
                self.assertEqual(head(self.root), self.base)

    def test_combined_review_requires_authorization_and_budget_support(self):
        from dataclasses import replace
        with self.assertRaisesRegex(Blocked, "authorization"):
            review_wave(self.root, self.settings, target_branch=self.branch)
        with self.assertRaisesRegex(Blocked, "finite budgets"):
            review_wave(self.root, replace(self.settings, max_tokens=100),
                        target_branch=self.branch, confirmed_stopped=True, authorize_live=True)

    def accept(self, report):
        return accept_wave(self.root, self.settings, target_branch=self.branch,
                           review_id=Path(report["run"]).name, confirmed_stopped=True,
                           authorize_commits=True)

    def test_wave_acceptance_completes_all_and_unlocks_dependent(self):
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        result = self.accept(report)
        self.assertEqual(result["status"], "completed")
        self.assertEqual([r["task"] for r in result["tasks"]], ["api", "docs"])
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"2")
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        self.assertEqual((self.root / "docs.md").read_text().strip(), "updated")
        self.assertTrue(all(r["status"] == "available" for r in self.registry.list()["items"]))
        self.assertEqual([r["task"] for r in self.reserve()], ["ui"])

    def test_wave_acceptance_rejects_tampered_approval(self):
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        (Path(report["run"]) / "review-0.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "approval evidence changed"):
            self.accept(report)
        self.assertEqual(head(self.root), self.base)
        self.assertTrue(all(r["status"] == "assigned" for r in self.registry.list()["items"]))

    def test_wave_acceptance_retains_leases_after_target_gate_failure(self):
        from dataclasses import replace
        marker = self.root.parent / "gate-marker"
        marker.touch()
        self.settings = replace(self.settings, gates=((sys.executable, "-c",
            "from pathlib import Path; assert Path(" + repr(str(marker)) + ").exists()"),))
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        marker.unlink()
        with self.assertRaisesRegex(Blocked, "target gate"):
            self.accept(report)
        self.assertNotEqual(head(self.root), self.base)
        self.assertTrue(all(r["status"] == "assigned" for r in self.registry.list()["items"]))
        with self.registry._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM completions").fetchone()[0], 0)

    def test_cli_wave_lifecycle_and_authorization(self):
        config = self.root.parent / "config.json"
        config.write_text(json.dumps({"provider": "codex", "gates": self.settings.gates}),
                          encoding="utf-8")
        def invoke(operation, *extra, expected=0):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = main(["wave", operation, "--project", str(self.root), "--config",
                    str(config), "--target-branch", self.branch, *extra])
            self.assertEqual(code, expected, err.getvalue())
            return json.loads(out.getvalue() or err.getvalue())
        from frontier.wave import run_wave as actual_run
        from frontier.wave_integration import review_wave as actual_review
        with patch("frontier.__main__.run_wave", side_effect=lambda *a, **kw:
                   actual_run(*a, **kw, provider_factory=lambda: WaveProvider(None))), \
             patch("frontier.__main__.review_wave", side_effect=lambda *a, **kw:
                   actual_review(*a, **kw, provider=CombinedReviewer())):
            self.assertEqual(invoke("run", expected=1)["status"], "BLOCKED")
            self.assertEqual(invoke("run", "--authorize-live")["status"], "reviewed_pending_integration")
            self.assertEqual(invoke("review", "--authorize-live", expected=1)["status"], "BLOCKED")
            approved = invoke("review", "--authorize-live", "--confirm-stopped")
            self.assertEqual(approved["status"], "combined_reviewed_pending_commit")
            args = ("--review-id", approved["review_id"], "--confirm-stopped")
            self.assertEqual(invoke("accept", *args, expected=1)["status"], "BLOCKED")
            self.assertEqual(invoke("accept", *args, "--authorize-commits")["status"], "completed")
        self.assertEqual([r["task"] for r in self.reserve()], ["ui"])

    def test_combined_gate_log_loss_invalidates_completed_wave(self):
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        self.accept(report)
        Path(report["gates"][0]["stdout"]).unlink()
        with self.assertRaisesRegex(Blocked, "Previously accepted task evidence is stale"):
            self.reserve()
        with self.registry._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM completions").fetchone()[0], 2)

    def interrupted_commit(self):
        from dataclasses import replace
        marker = self.root.parent / "resume-marker"
        marker.touch()
        self.settings = replace(self.settings, gates=((sys.executable, "-c",
            "from pathlib import Path; assert Path(" + repr(str(marker)) + ").exists()"),))
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        marker.unlink()
        with self.assertRaisesRegex(Blocked, "target gate"):
            self.accept(report)
        marker.touch()
        return report, head(self.root)

    def resume(self, report, commit, stopped=True):
        return resume_wave(self.root, self.settings, target_branch=self.branch,
                           review_id=report["review_id"], expected_commit=commit,
                           confirmed_stopped=stopped)

    def test_resume_committed_wave_without_new_commit_or_provider(self):
        report, commit = self.interrupted_commit()
        with patch("frontier.wave_integration.Engine", side_effect=AssertionError("No model calls")):
            result = self.resume(report, commit)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(head(self.root), commit)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"2")
        self.assertEqual([r["task"] for r in self.reserve()], ["ui"])

    def test_resume_rejects_wrong_commit_and_missing_confirmation(self):
        report, commit = self.interrupted_commit()
        with self.assertRaisesRegex(Blocked, "confirmation"):
            self.resume(report, commit, stopped=False)
        with self.assertRaisesRegex(Blocked, "target commit changed"):
            self.resume(report, self.base)
        self.assertEqual(head(self.root), commit)
        self.assertTrue(all(r["status"] == "assigned" for r in self.registry.list()["items"]))

    def test_resume_rejects_altered_combined_approval(self):
        report, commit = self.interrupted_commit()
        (Path(report["run"]) / "review-0.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "approval evidence changed"):
            self.resume(report, commit)
        self.assertEqual(head(self.root), commit)
        self.assertTrue(all(r["status"] == "assigned" for r in self.registry.list()["items"]))

    def interrupted_wave_staging(self):
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        from frontier.wave_integration import git as real_git
        def interrupt(root, *args, **kwargs):
            if args[0] == "commit":
                raise Blocked("Interrupted after wave staging")
            return real_git(root, *args, **kwargs)
        with patch("frontier.wave_integration.git", side_effect=interrupt):
            with self.assertRaisesRegex(Blocked, "Interrupted after wave staging"):
                self.accept(report)
        self.assertEqual(head(self.root), self.base)
        self.assertTrue(git(self.root, "diff", "--cached", "--name-only"))
        return report

    def resume_staged(self, report, **kwargs):
        return resume_staged_wave(self.root, self.settings, target_branch=self.branch,
            review_id=report["review_id"], expected_base=self.base, confirmed_stopped=True, **kwargs)

    def test_resume_exact_staged_wave_without_new_model_calls(self):
        report = self.interrupted_wave_staging()
        with self.assertRaisesRegex(Blocked, "authorization"):
            self.resume_staged(report)
        with patch("frontier.wave_integration.Engine", side_effect=AssertionError("No model calls")):
            result = self.resume_staged(report, authorize_commits=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"2")
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        self.assertEqual([r["task"] for r in self.reserve()], ["ui"])

    def test_resume_staged_wave_blocks_extra_changes(self):
        report = self.interrupted_wave_staging()
        (self.root / "api.py").write_text("unexpected", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "Staged target differs"):
            self.resume_staged(report, authorize_commits=True)
        git(self.root, "add", "api.py")
        with self.assertRaisesRegex(Blocked, "Staged target differs"):
            self.resume_staged(report, authorize_commits=True)
        self.assertEqual(head(self.root), self.base)
        self.assertTrue(all(r["status"] == "assigned" for r in self.registry.list()["items"]))

    def test_resume_staged_wave_blocks_missing_original_evidence(self):
        report = self.interrupted_wave_staging()
        (Path(report["run"]) / "review-0.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "approval evidence changed"):
            self.resume_staged(report, authorize_commits=True)
        self.assertEqual(head(self.root), self.base)

    def test_resume_staged_wave_blocks_hidden_index(self):
        report = self.interrupted_wave_staging()
        git(self.root, "update-index", "--assume-unchanged", "api.py")
        with self.assertRaisesRegex(Blocked, "Hidden index"):
            self.resume_staged(report, authorize_commits=True)
        self.assertEqual(head(self.root), self.base)

    def test_usage_counts_combined_review_once_per_wave(self):
        from frontier.usage import UsageLedger
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        self.assertEqual(self.accept(report)["status"], "completed")
        row = UsageLedger(self.root).accepted_work()["cohorts"][0]
        self.assertEqual(row["mode"], "wave")
        self.assertEqual(row["accepted_assignments"], 2)
        self.assertEqual(row["calls"], 5)
        self.assertEqual(row["reported_tokens"], 75)
        self.assertEqual(row["tokens_per_accepted_assignment"], 37.5)

    def test_usage_missing_combined_review_suppresses_entire_wave_ratio(self):
        from frontier.usage import UsageLedger
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        self.assertEqual(self.accept(report)["status"], "completed")
        ledger = UsageLedger(self.root)
        with ledger._connect() as db:
            db.execute("DELETE FROM calls WHERE run=?", (str(Path(report["run"]).resolve()),))
        row = ledger.accepted_work()["cohorts"][0]
        self.assertEqual(row["untracked_acceptances"], 2)
        self.assertIsNone(row["tokens_per_accepted_assignment"])

    def schedule_preview(self, **kwargs):
        from frontier.scheduling import preview_schedule
        return preview_schedule(self.root, self.settings, target_branch=self.branch, **kwargs)

    def paired_evidence(self):
        preview = self.schedule_preview(provider_limit=2)
        def arm(worker):
            return {"accepted": ["api", "docs"], "unknown_calls": 0,
                    "complete_accounting": True,
                    "role_tokens": {"worker": worker, "specialist": 0, "frontier": 20}}
        return {"version": 1, "width": 2, "workload_sha256": preview["workload_sha256"],
                "pairs": [{"id": f"{index:032x}", "sequential": arm(100), "wave": arm(60)}
                          for index in range(3)]}

    def test_schedule_defaults_to_one_without_reserving_agents(self):
        result = self.schedule_preview(provider_limit=16)
        self.assertEqual(result["candidate_tasks"], ["api", "docs"])
        self.assertEqual(result["recommended_width"], 1)
        self.assertEqual(self.registry.list()["items"], [])
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(self.schedule_preview()["concurrency_cap"], 1)

    def test_schedule_reviewed_pairs_recommend_only_exact_wave(self):
        evidence = self.paired_evidence()
        self.assertEqual(self.schedule_preview(provider_limit=2, evidence=evidence)["recommended_width"], 1)
        result = self.schedule_preview(provider_limit=2, evidence=evidence, confirmed_review=True)
        self.assertEqual(result["recommended_mode"], "wave")
        self.assertEqual(result["recommended_width"], 2)
        self.assertEqual(self.registry.list()["items"], [])
        self.assertEqual(self.schedule_preview(provider_limit=1, evidence=evidence,
                                              confirmed_review=True)["recommended_width"], 1)

    def test_schedule_incomplete_or_duplicate_evidence_stays_sequential(self):
        evidence = self.paired_evidence()
        evidence["pairs"][0]["wave"]["unknown_calls"] = 1
        result = self.schedule_preview(provider_limit=2, evidence=evidence, confirmed_review=True)
        self.assertEqual(result["reason"], "incomplete_paired_accounting")
        evidence = self.paired_evidence()
        evidence["pairs"][1]["id"] = evidence["pairs"][0]["id"]
        result = self.schedule_preview(provider_limit=2, evidence=evidence, confirmed_review=True)
        self.assertEqual(result["reason"], "invalid_or_duplicate_pair")

    def test_schedule_rejects_stale_workload_and_cost_outlier(self):
        evidence = self.paired_evidence()
        evidence["pairs"][1]["wave"]["role_tokens"]["worker"] = 100
        self.assertEqual(self.schedule_preview(provider_limit=2, evidence=evidence, confirmed_review=True)
                         ["reason"], "no_consistent_usage_advantage")
        evidence = self.paired_evidence()
        git(self.root, "commit", "--allow-empty", "-m", "Changed base")
        self.assertEqual(self.schedule_preview(provider_limit=2, evidence=evidence, confirmed_review=True)
                         ["reason"], "evidence_workload_mismatch")

    def test_schedule_finite_budget_and_existing_reservation(self):
        from dataclasses import replace
        self.settings = replace(self.settings, max_tokens=100)
        self.assertEqual(self.schedule_preview(provider_limit=2)["reason"], "finite_budget_requires_sequential")
        self.reserve(1)
        with self.assertRaisesRegex(Blocked, "Existing assignments"):
            self.schedule_preview(provider_limit=2)

    def execute_schedule(self, evidence, **kwargs):
        from frontier.scheduling import execute_scheduled_wave
        return execute_scheduled_wave(self.root, self.settings, target_branch=self.branch,
            provider_limit=2, evidence=evidence, expected_workload=evidence["workload_sha256"],
            confirmed_review=True, **kwargs)

    def test_execute_schedule_launches_exact_reviewed_wave(self):
        evidence = self.paired_evidence()
        barrier = Barrier(2, timeout=20)
        result = self.execute_schedule(evidence, authorize_live=True,
                                       provider_factory=lambda: WaveProvider(barrier))
        self.assertEqual(result["status"], "reviewed_pending_integration")
        self.assertEqual([r["task"] for r in result["tasks"]], ["api", "docs"])
        self.assertEqual(result["reported_total"], 60)
        self.assertEqual(head(self.root), self.base)

    def test_execute_schedule_refuses_missing_auth_or_stale_evidence(self):
        evidence = self.paired_evidence()
        with self.assertRaisesRegex(Blocked, "authorization"):
            self.execute_schedule(evidence)
        git(self.root, "commit", "--allow-empty", "-m", "Changed base")
        with self.assertRaisesRegex(Blocked, "no longer recommended"):
            self.execute_schedule(evidence, authorize_live=True)
        self.assertEqual(self.registry.list()["items"], [])

    def test_execute_schedule_rechecks_in_reservation_transaction(self):
        evidence = self.paired_evidence()
        from frontier.wave import run_wave as real_run
        def changed(*args, **kwargs):
            self.plan.amend(1, {"docs": task("changed.md")})
            return real_run(*args, **kwargs)
        with patch("frontier.wave.run_wave", side_effect=changed):
            with self.assertRaisesRegex(Blocked, "Scheduled workload changed"):
                self.execute_schedule(evidence, authorize_live=True)
        self.assertEqual(self.registry.list()["items"], [])

    def test_execute_schedule_rechecks_after_provisioning_before_provider_calls(self):
        evidence = self.paired_evidence()
        def changed():
            current = self.plan.get()
            self.plan.amend(current["revision"], {"ui": task("changed.py", deps=["api"])})
            return WaveProvider(None)
        with self.assertRaisesRegex(Blocked, "Scheduled workload changed"):
            self.execute_schedule(evidence, authorize_live=True, provider_factory=changed)
        self.assertEqual(len(self.registry.list()["items"]), 2)
        from frontier.usage import UsageLedger
        self.assertEqual(UsageLedger(self.root).summary()["calls"], 0)
        self.assertEqual(head(self.root), self.base)

    def test_clone_budget_blocks_combined_review_before_new_checkout(self):
        from frontier.usage import UsageLedger
        self.reviewed_wave()
        ledger = UsageLedger(self.root)
        ledger.change_budget(1000, confirmed=True)
        provider = CombinedReviewer()
        with self.assertRaisesRegex(Blocked, "sequential"):
            self.combined_review(provider)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(ledger.summary()["calls"], 4)
        self.assertEqual(len(self.registry.list()["items"]), 2)

    def test_accept_wave_preserves_ignored_file_and_directory_collisions(self):
        from frontier.repository import status
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        index_before = git(self.root, "write-tree")
        # The Git common info/exclude applies to every linked worktree and
        # would invalidate the original member evidence. Use local excludes.
        git(self.root, "config", "extensions.worktreeConfig", "true")
        excludes = self.root.parent / "target-excludes"
        excludes.write_text("docs.md\nlocal-cache.txt\n", encoding="utf-8")
        git(self.root, "config", "--worktree", "core.excludesFile", str(excludes))
        collision = self.root / "docs.md"
        cache = self.root / "local-cache.txt"
        cache.write_bytes(b"unrelated cache")
        collision.write_bytes(b"private ignored file")
        self.assertEqual(status(self.root), b"")
        with self.assertRaisesRegex(Blocked, "untracked or ignored local path"):
            self.accept(report)
        self.assertEqual(collision.read_bytes(), b"private ignored file")
        self.assertEqual(git(self.root, "write-tree"), index_before)
        collision.unlink()
        collision.mkdir()
        child = collision / "private.txt"
        child.write_bytes(b"private ignored directory data")
        self.assertEqual(status(self.root), b"")
        with self.assertRaisesRegex(Blocked, "untracked or ignored local path"):
            self.accept(report)
        self.assertEqual(child.read_bytes(), b"private ignored directory data")
        self.assertEqual(git(self.root, "write-tree"), index_before)
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(len(self.registry.list()["items"]), 2)
        child.unlink()
        collision.rmdir()
        self.assertEqual(self.accept(report)["status"], "completed")
        self.assertEqual(cache.read_bytes(), b"unrelated cache")

    def test_review_checkout_collision_blocks_before_frontier_call(self):
        self.reviewed_wave()
        git(self.root, "config", "extensions.worktreeConfig", "true")
        excludes = self.root.parent / "review-excludes"
        excludes.write_text("docs.md\n", encoding="utf-8")
        from frontier.wave_integration import git as real_git
        def checkout_with_local_file(root, *args, **kwargs):
            result = real_git(root, *args, **kwargs)
            if args[:3] == ("worktree", "add", "--detach"):
                checkout = Path(args[-2])
                real_git(checkout, "config", "--worktree", "core.excludesFile", str(excludes))
                (checkout / "docs.md").write_bytes(b"local checkout data")
                self.assertEqual(real_git(checkout, "status", "--porcelain"), b"")
            return result
        provider = CombinedReviewer()
        with patch("frontier.wave_integration.git", side_effect=checkout_with_local_file):
            report = self.combined_review(provider)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("untracked or ignored local path", report["reason"])
        self.assertEqual(provider.calls, 0)
        self.assertEqual((Path(report["run"]) / "checkout/docs.md").read_bytes(), b"local checkout data")
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(len(self.registry.list()["items"]), 2)

    def test_wave_review_refuses_different_branch_at_same_commit(self):
        self.reviewed_wave()
        other = "unreserved-target"
        git(self.root, "checkout", "-b", other)
        provider = CombinedReviewer()
        with self.assertRaisesRegex(Blocked, "reservation origin"):
            review_wave(self.root, self.settings, target_branch=other,
                        confirmed_stopped=True, authorize_live=True, provider=provider)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(len(self.registry.list()["items"]), 2)
        git(self.root, "checkout", self.branch)
        self.assertEqual(self.combined_review(provider)["status"], "combined_reviewed_pending_commit")

    def test_wave_accept_refuses_missing_reservation_origin(self):
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        with self.registry._connect() as db:
            db.execute("DELETE FROM wave_reservations WHERE token IN (SELECT token FROM assignments)")
        with self.assertRaisesRegex(Blocked, "reservation origin"):
            self.accept(report)
        self.assertEqual(head(self.root), self.base)
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        self.assertEqual(len(self.registry.list()["items"]), 2)

    def test_wave_completion_rechecks_origin_after_target_gate(self):
        self.reviewed_wave()
        report = self.combined_review(CombinedReviewer())
        from frontier.wave_integration import run_command as real_command
        def changed(*args, **kwargs):
            result = real_command(*args, **kwargs)
            with self.registry._connect() as db:
                db.execute("UPDATE wave_reservations SET branch='other-target' WHERE token IN (SELECT token FROM assignments)")
            return result
        with patch("frontier.wave_integration.run_command", side_effect=changed):
            with self.assertRaisesRegex(Blocked, "reservation origin"):
                self.accept(report)
        self.assertNotEqual(head(self.root), self.base)
        self.assertEqual(len(self.registry.list()["items"]), 2)
        with self.registry._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM completions").fetchone()[0], 0)


class CombinedReviewer:
    def __init__(self, reject=False, mutate=False):
        self.calls = 0
        self.reject, self.mutate = reject, mutate

    def invoke(self, role, prompt, spec, root, logs, name, readonly):
        self.calls += 1
        assert role == "frontier" and readonly
        assert (root / "api.py").read_text().strip() == "updated"
        assert (root / "docs.md").read_text().strip() == "updated"
        assert '"id":"api"' in prompt and '"id":"docs"' in prompt
        if self.mutate:
            (root / "api.py").write_text("unexpected", encoding="utf-8")
        data = ({"verdict": "REJECTED", "findings": ["Cross-task regression"]}
                if self.reject else {"verdict": "APPROVED", "findings": []})
        return Response(data, {"input": 10, "output": 5, "total": 15,
                              "cache_read": 0, "cache_write": 0, "provider": "codex"},
                        (DEFAULTS["codex"][role].name,))


class WaveProvider:
    def __init__(self, barrier, reject=False):
        self.barrier = barrier
        self.reject = reject

    def invoke(self, role, prompt, spec, root, logs, name, readonly):
        docs = '"id":"docs"' in prompt
        if role in ("worker", "specialist") and not readonly:
            if self.barrier:
                self.barrier.wait()
            path = root / ("docs.md" if docs else "api.py")
            path.write_text("updated\n", encoding="utf-8")
            data = {"summary": "Updated", "blockers": []}
        elif role == "frontier" and readonly:
            data = ({"verdict": "REJECTED", "findings": ["Rejected docs"]}
                    if docs and self.reject else {"verdict": "APPROVED", "findings": []})
        else:
            raise AssertionError("Unexpected model call")
        return Response(data, {"input": 10, "output": 5, "total": 15,
                              "cache_read": 0, "cache_write": 0, "provider": "codex"},
                        (DEFAULTS["codex"][role].name,))
