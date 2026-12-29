"""Exercise the sequential supervisor with real Git and fake providers."""
from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from frontier.__main__ import main
from frontier.engine import Engine

from frontier.agents import AgentRegistry
from frontier.config import Blocked, DEFAULTS, Settings
from frontier.knowledge import shared_state_dir
from frontier.plan_store import PlanStore
from frontier.providers import Response
from frontier.repository import git, head
from frontier.recovery import inventory, resume_sequential
from frontier.supervisor import run_plan


class SequentialProvider:
    def __init__(self, reject=False):
        self.calls = []
        self.reject = reject

    def invoke(self, role, prompt, spec, root, logs, name, readonly):
        self.calls.append((role, prompt))
        if role == "worker":
            if '"id":"api"' in prompt:
                (root / "api.py").write_text("value = 2\n", encoding="utf-8")
            elif '"id":"docs"' in prompt:
                (root / "docs.md").write_text("API documentation\n", encoding="utf-8")
            else:
                raise AssertionError("Unknown task")
            data = {"summary": "Implemented", "blockers": []}
        elif role == "frontier" and readonly:
            data = ({"verdict": "REJECTED", "findings": ["Needs changes"]} if self.reject
                    else {"verdict": "APPROVED", "findings": []})
        else:
            raise AssertionError("Unexpected provider call")
        return Response(data, {"input": 10, "output": 5, "total": 15,
                              "cache_read": 0, "cache_write": 0, "provider": "codex"},
                        (DEFAULTS["codex"][role].name,))


def task(objective, scope, dependencies=()):
    return {"objective": objective, "scope": scope, "depends_on": list(dependencies),
            "acceptance": ["Configured gates pass"], "knowledge": {}}


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for args in (("init",), ("config", "user.name", "Test"),
                     ("config", "user.email", "test@example.invalid")):
            subprocess.run(["git", "-C", str(self.root), *args], check=True,
                           capture_output=True, timeout=30)
        (self.root / "api.py").write_text("value = 1\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Initial")
        self.branch = git(self.root, "symbolic-ref", "--short", "HEAD").decode().strip()
        self.state = shared_state_dir(self.root)
        PlanStore(self.state).create("Build API", {
            "api": task("Update API", ["api.py"]),
            "docs": task("Document API", ["docs.md"], ["api"])})
        self.settings = Settings(provider="codex", models=DEFAULTS["codex"],
            gates=((sys.executable, "-c",
                    "from pathlib import Path; assert Path('api.py').read_text().strip() == 'value = 2'"),),
            max_repairs=0)

    def run_batch(self, provider, **kwargs):
        return run_plan(self.root, self.settings, target_branch=self.branch,
                        authorize_live=True, authorize_commits=True,
                        provider=provider, **kwargs)

    def test_two_tasks_complete_without_replanning(self):
        provider = SequentialProvider()
        result = self.run_batch(provider, max_tasks=2)
        self.assertEqual(result["status"], "COMPLETE")
        self.assertEqual([x["task"] for x in result["tasks"]], ["api", "docs"])
        self.assertTrue(all(x["status"] == "completed" for x in result["tasks"]))
        self.assertEqual(result["tasks"][0]["agent"], result["tasks"][1]["agent"])
        self.assertEqual([x[0] for x in provider.calls],
                         ["worker", "frontier", "worker", "frontier"])
        self.assertEqual(result["reported_total"], 60)
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"3")
        self.assertEqual(self.run_batch(provider)["status"], "COMPLETE")
        self.assertEqual(len(provider.calls), 4)

    def test_bounded_batch_resumes(self):
        provider = SequentialProvider()
        self.assertEqual(self.run_batch(provider)["status"], "BATCH_LIMIT")
        second = self.run_batch(provider)
        self.assertEqual(second["status"], "COMPLETE")
        self.assertEqual(second["tasks"][0]["task"], "docs")

    def test_stale_completion_blocks_paid_replay_across_entrypoints(self):
        from frontier.scheduling import preview_schedule
        provider = SequentialProvider()
        self.assertEqual(self.run_batch(provider)["status"], "BATCH_LIMIT")
        (self.root / "api.py").write_text("value = 3\n", encoding="utf-8")
        git(self.root, "add", "--", "api.py")
        git(self.root, "commit", "-m", "External scope change")
        original = head(self.root)
        registry = AgentRegistry(self.state)
        with self.assertRaisesRegex(Blocked, "Previously accepted task evidence is stale"):
            self.run_batch(provider)
        with self.assertRaisesRegex(Blocked, "Previously accepted task evidence is stale"):
            preview_schedule(self.root, self.settings, target_branch=self.branch, provider_limit=2)
        with self.assertRaisesRegex(Blocked, "Previously accepted task evidence is stale"):
            registry.reserve_batch(self.root, self.branch, self.settings, None, limit=2)
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(head(self.root), original)
        self.assertTrue(all(item["status"] == "available" for item in registry.list()["items"]))
        with registry._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM completions").fetchone()[0], 1)
        plan = PlanStore(self.state)
        plan.amend(plan.get()["revision"], {"api": task("Reassess changed API", ["api.py"])})
        self.assertEqual(self.run_batch(provider)["tasks"][0]["status"], "completed")
        self.assertEqual(len(provider.calls), 4)

    def test_future_dependent_scope_overlap_blocks_before_first_call(self):
        from frontier.scheduling import preview_schedule
        plan = PlanStore(self.state)
        plan.amend(1, {"docs": task("Change API documentation", ["API.PY"], ["api"])})
        provider = SequentialProvider()
        original = head(self.root)
        with self.assertRaisesRegex(Blocked, "Overlapping task scopes"):
            self.run_batch(provider)
        with self.assertRaisesRegex(Blocked, "Overlapping task scopes"):
            preview_schedule(self.root, self.settings, target_branch=self.branch)
        registry = AgentRegistry(self.state)
        with self.assertRaisesRegex(Blocked, "Overlapping task scopes"):
            registry.reserve_batch(self.root, self.branch, self.settings, None, limit=2)
        self.assertFalse(provider.calls)
        self.assertEqual(head(self.root), original)
        self.assertFalse(registry.list()["items"])
        plan.amend(plan.get()["revision"], {"docs": task("Document API", ["docs.md"], ["api"])})
        self.assertEqual(self.run_batch(provider, max_tasks=2)["status"], "COMPLETE")
        self.assertEqual(len(provider.calls), 4)

    def test_compact_plan_status_omits_large_plan_and_reports_retained_assignment(self):
        from frontier.__main__ import compact_plan_status
        plan = PlanStore(self.state)
        # A large valid task definition should never enter the routine status.
        extra = task("private context " + "x" * 3900, ["large.txt"])
        plan.amend(1, {"large": extra})
        summary = compact_plan_status(self.root, plan)
        self.assertEqual(summary["task_count"], 3)
        self.assertEqual(summary["plan_revision"], 2)
        self.assertEqual(summary["next_inspection"], "schedule")
        self.assertNotIn("private context", json.dumps(summary))
        self.assertLess(len(json.dumps(summary)), 600)
        registry = AgentRegistry(self.state)
        registry.reserve_verified(self.root, self.branch, self.settings, None)
        summary = compact_plan_status(self.root, plan)
        self.assertTrue(summary["recovery_required"])
        self.assertEqual(summary["assignment_count"], 1)
        self.assertEqual(summary["next_inspection"], "recovery inspect")
        self.assertFalse(summary["readiness_verified"])
        self.assertNotIn("token", json.dumps(summary))
        self.assertLess(len(json.dumps(summary)), 600)

    def test_rejection_retains_work_and_reservation(self):
        provider = SequentialProvider(reject=True)
        result = self.run_batch(provider, max_tasks=2)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"1")
        self.assertTrue(git(self.root, "status", "--porcelain"))
        self.assertEqual(AgentRegistry(self.state).list()["items"][0]["status"], "assigned")
        with self.assertRaises(Blocked):
            self.run_batch(provider)
        self.assertEqual(len(provider.calls), 2)

    def test_requires_both_authorizations(self):
        provider = SequentialProvider()
        for live, commits in ((False, True), (True, False)):
            with self.assertRaisesRegex(Blocked, "authorization"):
                run_plan(self.root, self.settings, target_branch=self.branch,
                         authorize_live=live, authorize_commits=commits, provider=provider)
        self.assertFalse(provider.calls)

    def test_finite_budget_rejects_multi_task_batch(self):
        from dataclasses import replace
        self.settings = replace(self.settings, max_tokens=100)
        provider = SequentialProvider()
        with self.assertRaisesRegex(Blocked, "max_tasks=1"):
            self.run_batch(provider, max_tasks=2)
        self.assertFalse(provider.calls)

    def test_cli_authorization_and_actual_dispatch(self):
        config = self.root.parent / (self.root.name + "-config.json")
        self.addCleanup(config.unlink, missing_ok=True)
        config.write_text(json.dumps({"provider": "codex", "gates": self.settings.gates,
                                      "max_repairs": 0}), encoding="utf-8")
        args = ["run-plan", "--project", str(self.root), "--config", str(config),
                "--target-branch", self.branch, "--max-tasks", "2"]
        provider = SequentialProvider()
        with patch("frontier.supervisor.Engine", side_effect=lambda root, settings, ignored:
                   Engine(root, settings, provider)):
            err = io.StringIO()
            with redirect_stderr(err):
                self.assertEqual(main(args), 1)
            self.assertIn("authorization", json.loads(err.getvalue())["reason"])
            self.assertFalse(provider.calls)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(args + ["--authorize-live", "--authorize-commits"]), 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "COMPLETE")
        self.assertEqual([role for role, _ in provider.calls],
                         ["worker", "frontier", "worker", "frontier"])


    def recover(self, **kwargs):
        info = inventory(self.root)
        return resume_sequential(self.root, self.settings, target_branch=self.branch,
                                 expected_head=info["head"], expected_snapshot=info["snapshot"],
                                 confirmed_stopped=True, **kwargs)

    def test_resume_reviewed_sequential_before_commit(self):
        provider = SequentialProvider()
        with patch("frontier.supervisor.commit_reviewed", side_effect=Blocked("Interrupted before commit")):
            self.assertEqual(self.run_batch(provider)["status"], "BLOCKED")
        self.assertEqual(len(provider.calls), 2)
        with self.assertRaisesRegex(Blocked, "commit authorization"):
            self.recover()
        self.assertEqual(self.recover(authorize_commits=True)["status"], "completed")
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"2")
        self.assertEqual(self.run_batch(provider)["tasks"][0]["task"], "docs")

    def test_resume_reviewed_sequential_after_commit(self):
        provider = SequentialProvider()
        with patch("frontier.supervisor.complete_integration", side_effect=Blocked("Interrupted after commit")):
            self.assertEqual(self.run_batch(provider)["status"], "BLOCKED")
        commit = head(self.root)
        self.assertEqual(self.recover()["status"], "completed")
        self.assertEqual(head(self.root), commit)
        self.assertEqual(len(provider.calls), 2)

    def test_resume_rejects_changed_historical_gate_evidence(self):
        from frontier.receipts import local_review
        from frontier.repository import digest
        provider = SequentialProvider()
        with patch("frontier.supervisor.complete_integration", side_effect=Blocked("Interrupted after commit")):
            self.assertEqual(self.run_batch(provider)["status"], "BLOCKED")
        registry = AgentRegistry(self.state)
        lease = registry.inspect(registry.list()["items"][0]["id"])
        receipt = local_review(self.root, digest(lease["token"].encode("ascii")))
        report = json.loads(Path(receipt["report_path"]).read_text(encoding="utf-8"))
        (Path(receipt["report_path"]).parent / f'gates-{report["approval_attempt"]}.json').unlink()
        with self.assertRaisesRegex(Blocked, "review report or evidence changed"):
            self.recover()
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)


    def interrupted_staging(self):
        provider = SequentialProvider()
        from frontier.supervisor import git as real_git
        def interrupt(root, *args, **kwargs):
            if args[0] == "commit":
                raise Blocked("Interrupted after staging")
            return real_git(root, *args, **kwargs)
        with patch("frontier.supervisor.git", side_effect=interrupt):
            result = self.run_batch(provider)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("Interrupted after staging", result["reason"])
        self.assertTrue(git(self.root, "diff", "--cached", "--name-only"))
        self.assertEqual(len(provider.calls), 2)
        return provider

    def test_resume_exact_staged_sequential_without_model_calls(self):
        provider = self.interrupted_staging()
        with self.assertRaisesRegex(Blocked, "commit authorization"):
            self.recover()
        self.assertEqual(self.recover(authorize_commits=True)["status"], "completed")
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"2")
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")

    def test_resume_staged_refuses_extra_staged_or_unstaged_changes(self):
        self.interrupted_staging()
        base = head(self.root)
        (self.root / "api.py").write_text("value = 3\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "differ from reviewed tree"):
            self.recover(authorize_commits=True)
        git(self.root, "add", "api.py")
        with self.assertRaisesRegex(Blocked, "differ from reviewed tree"):
            self.recover(authorize_commits=True)
        self.assertEqual(head(self.root), base)
        self.assertEqual((self.root / "api.py").read_text().strip(), "value = 3")
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)

    def test_resume_staged_refuses_hidden_index_and_untracked_files(self):
        self.interrupted_staging()
        git(self.root, "update-index", "--assume-unchanged", "api.py")
        with self.assertRaisesRegex(Blocked, "Hidden index"):
            self.recover(authorize_commits=True)
        git(self.root, "update-index", "--no-assume-unchanged", "api.py")
        (self.root / "unexpected.txt").write_text("retain", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "differ from reviewed tree"):
            self.recover(authorize_commits=True)
        self.assertTrue((self.root / "unexpected.txt").exists())

    def test_resume_staged_refuses_missing_approval_manifest(self):
        self.interrupted_staging()
        from frontier.receipts import local_review
        from frontier.repository import digest
        registry = AgentRegistry(self.state)
        lease = registry.inspect(registry.list()["items"][0]["id"])
        receipt = local_review(self.root, digest(lease["token"].encode("ascii")))
        path = Path(receipt["report_path"])
        report = json.loads(path.read_text(encoding="utf-8"))
        (path.parent / f'review-{report["approval_attempt"]}.json').unlink()
        with self.assertRaisesRegex(Blocked, "review evidence changed"):
            self.recover(authorize_commits=True)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"1")


    def interrupted_receipt(self, provider=None):
        provider = provider or SequentialProvider()
        with patch("frontier.supervisor.record_local_review", side_effect=Blocked("Interrupted before receipt")):
            result = self.run_batch(provider)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("Interrupted before receipt", result["reason"])
        return provider, Path(result["tasks"][0]["run"]).name

    def test_resume_approved_report_before_receipt_without_model_calls(self):
        provider, run_id = self.interrupted_receipt()
        with self.assertRaisesRegex(Blocked, "Unknown local review receipt"):
            self.recover(authorize_commits=True)
        with self.assertRaisesRegex(Blocked, "commit authorization"):
            self.recover(review_run_id=run_id)
        with patch("frontier.supervisor.Engine", side_effect=AssertionError("No model calls")):
            result = self.recover(authorize_commits=True, review_run_id=run_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"2")

    def test_resume_approved_report_refuses_changed_work(self):
        _, run_id = self.interrupted_receipt()
        (self.root / "api.py").write_text("value = 3\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "review evidence is not valid"):
            self.recover(authorize_commits=True, review_run_id=run_id)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"1")
        self.assertEqual((self.root / "api.py").read_text().strip(), "value = 3")
        self.assertEqual(len(inventory(self.root)["assignments"]), 1)

    def test_resume_approved_report_refuses_wrong_lease(self):
        _, run_id = self.interrupted_receipt()
        from frontier.repository import state_dir, file_digest
        run = state_dir(self.root) / run_id
        request_path = run / "request.json"
        request = json.loads(request_path.read_text(encoding="utf-8"))
        request["assignment_lease_sha256"] = "0" * 64
        request_path.write_text(json.dumps(request), encoding="utf-8")
        report_path = run / "result.json"
        report = json.loads(report_path.read_text(encoding="utf-8"))
        report["request_sha256"] = file_digest(request_path)
        report_path.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "trusted assignment"):
            self.recover(authorize_commits=True, review_run_id=run_id)
        self.assertEqual(git(self.root, "rev-list", "--count", "HEAD").strip(), b"1")
        with self.assertRaisesRegex(Blocked, "Invalid recovery review run ID"):
            self.recover(authorize_commits=True, review_run_id="../outside")


    def test_usage_counts_verified_completion_and_abandoned_cost(self):
        from frontier.usage import UsageLedger
        from frontier.recovery import abandon_sequential
        # An approved report alone is not an accepted assignment.
        provider = SequentialProvider()
        with patch("frontier.supervisor.complete_integration", side_effect=Blocked("Interrupted")):
            self.assertEqual(self.run_batch(provider)["status"], "BLOCKED")
        before = UsageLedger(self.root).accepted_work()["cohorts"][0]
        self.assertEqual(before["accepted_assignments"], 0)
        self.assertIsNone(before["tokens_per_accepted_assignment"])
        self.assertEqual(self.recover()["status"], "completed")
        after = UsageLedger(self.root).accepted_work()["cohorts"][0]
        self.assertEqual(after["accepted_assignments"], 1)
        self.assertEqual(after["tokens_per_accepted_assignment"], 30)
        self.assertEqual(len(provider.calls), 2)

    def test_usage_includes_rejected_work_without_counting_acceptance(self):
        from frontier.usage import UsageLedger
        self.assertEqual(self.run_batch(SequentialProvider(reject=True))["status"], "BLOCKED")
        row = UsageLedger(self.root).accepted_work()["cohorts"][0]
        self.assertEqual(row["reported_tokens"], 30)
        self.assertEqual(row["accepted_assignments"], 0)
        self.assertIsNone(row["tokens_per_accepted_assignment"])


    def test_usage_missing_invocation_suppresses_ratio(self):
        from frontier.usage import UsageLedger
        self.assertEqual(self.run_batch(SequentialProvider())["status"], "BATCH_LIMIT")
        ledger = UsageLedger(self.root)
        self.assertEqual(ledger.accepted_work()["cohorts"][0]["accepted_assignments"], 1)
        with ledger._connect() as db:
            db.execute("DELETE FROM calls WHERE role='worker'")
        row = ledger.accepted_work()["cohorts"][0]
        self.assertEqual(row["untracked_acceptances"], 1)
        self.assertIsNone(row["tokens_per_accepted_assignment"])

    def test_usage_weights_require_exact_settings_and_keep_raw_tokens(self):
        from dataclasses import replace
        from frontier.usage import UsageLedger
        self.settings = replace(self.settings, routing_weights={"worker": 1, "specialist": 2, "frontier": 5})
        self.assertEqual(self.run_batch(SequentialProvider())["status"], "BATCH_LIMIT")
        ledger = UsageLedger(self.root)
        row = ledger.accepted_work(self.settings)["cohorts"][0]
        self.assertEqual(row["reported_tokens"], 30)
        self.assertEqual(row["weighted_usage_per_accepted_assignment"], 90)
        self.assertIsNone(ledger.accepted_work()["cohorts"][0]["weighted_reported_usage"])
        other = replace(self.settings, routing_weights={"worker": 1, "specialist": 2, "frontier": 3})
        self.assertIsNone(ledger.accepted_work(other)["cohorts"][0]["weighted_reported_usage"])

    def test_usage_changed_telemetry_suppresses_ratio(self):
        from frontier.usage import UsageLedger
        self.assertEqual(self.run_batch(SequentialProvider())["status"], "BATCH_LIMIT")
        ledger = UsageLedger(self.root)
        with ledger._connect() as db:
            db.execute("UPDATE calls SET usage=? WHERE role='worker'", (json.dumps({
                "input": 1, "output": 1, "total": 2, "cache_read": 0, "cache_write": 0,
                "provider": "codex"}),))
        row = ledger.accepted_work()["cohorts"][0]
        self.assertEqual(row["untracked_acceptances"], 1)
        self.assertIsNone(row["tokens_per_accepted_assignment"])


    def test_clone_budget_spans_sequential_batches_without_new_reservation(self):
        from frontier.usage import UsageLedger
        ledger = UsageLedger(self.root)
        ledger.change_budget(30, confirmed=True)
        provider = SequentialProvider()
        result = self.run_batch(provider, max_tasks=2)
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("budget exhausted", result["reason"])
        self.assertEqual([item["task"] for item in result["tasks"]], ["api"])
        self.assertEqual(result["tasks"][0]["status"], "completed")
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(inventory(self.root)["assignments"], [])
        self.assertEqual(ledger.budget()["reported_total"], 30)
