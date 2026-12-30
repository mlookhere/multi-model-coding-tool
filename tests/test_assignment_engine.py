import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from frontier.agents import AgentRegistry
from frontier.config import Blocked, DEFAULTS, Settings
from frontier.dispatch import prepare_next, prepare_verified_next
from frontier.engine import Engine, verify
from frontier.knowledge import KnowledgeStore, shared_state_dir
from frontier.plan_store import PlanStore
from frontier.providers import Response
from frontier.receipts import complete_integration, local_review, record_local_review, validate_integration
from frontier.repository import digest, git


class AssignmentProvider:
    def __init__(self, *, approve=True, outside=False, amend=None):
        self.calls = []
        self.approve = approve
        self.outside = outside
        self.amend = amend

    def invoke(self, role, prompt, spec, root, logs, name, readonly):
        self.calls.append((role, prompt, readonly))
        if role == "worker":
            (root / "api.py").write_text("value = 2\n", encoding="utf-8")
            if self.outside:
                (root / "outside.txt").write_text("unexpected", encoding="utf-8")
            if self.amend:
                self.amend()
            data = {"summary": "Updated API", "blockers": []}
        elif role == "frontier" and readonly and "Independent read-only review" in prompt:
            data = ({"verdict": "APPROVED", "findings": []} if self.approve else
                    {"verdict": "REJECTED", "findings": ["Independent rejection"]})
        else:
            raise AssertionError("Unexpected planning or model call")
        return Response(data, {"input": 10, "output": 5, "total": 15,
                              "cache_read": 0, "cache_write": 0, "provider": "codex"},
                        (DEFAULTS["codex"][role].name,))


def definition(name, scope):
    return {"objective": name, "depends_on": [], "scope": scope,
            "acceptance": ["api.py contains value = 2"], "knowledge": {}}


class AssignmentEngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("value = 1\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.state = shared_state_dir(self.root)
        self.plan = PlanStore(self.state)
        self.plan.create("Build application", {
            "api": definition("Update API", ["api.py"]),
            "docs": definition("UNRELATED_TASK_BODY", ["docs.md"])})
        self.knowledge = KnowledgeStore(self.root)
        self.knowledge.put("rules.testing", "Use independent gates")
        self.required = {"rules.testing": 1}
        self.prepared = prepare_next(self.root, {}, required=self.required)
        self.settings = Settings(provider="codex", models=DEFAULTS["codex"],
            gates=((sys.executable, "-c",
                    "from pathlib import Path; assert Path('api.py').read_text().strip() == 'value = 2'"),),
            max_repairs=0)

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True,
                       capture_output=True, timeout=30)

    def execute(self, provider, settings=None):
        return Engine(self.root, settings or self.settings, provider).run_assignment(
            self.prepared, required=self.required)

    def test_skips_plan_but_keeps_real_gate_and_frontier_review(self):
        provider = AssignmentProvider()
        report = self.execute(provider)
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual(report["mode"], "persistent_assignment")
        self.assertEqual([(r, ro) for r, _, ro in provider.calls],
                         [("worker", False), ("frontier", True)])
        self.assertEqual(report["usage"]["reported_total"], 30)
        for _, prompt, _ in provider.calls:
            self.assertIn(self.prepared.agent, prompt)
            self.assertIn("Use independent gates", prompt)
            self.assertNotIn(self.prepared.token, prompt)
            self.assertNotIn("UNRELATED_TASK_BODY", prompt)
        run = Path(report["run"])
        self.assertEqual(json.loads((run / "request.json").read_text(encoding="utf-8"))["assignment"],
                         json.loads(self.prepared.context))
        self.assertTrue(verify(self.root, run / "result.json"))
        self.assertEqual(AgentRegistry(self.state).current(
            self.prepared.agent, self.prepared.token)["task"], "api")

    def test_failed_gate_cannot_trigger_approval(self):
        provider = AssignmentProvider()
        settings = Settings(provider="codex", models=DEFAULTS["codex"],
                            gates=((sys.executable, "-c", "raise SystemExit(1)"),),
                            max_repairs=0)
        report = self.execute(provider, settings)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual([r for r, _, _ in provider.calls], ["worker"])
        self.assertFalse(verify(self.root, Path(report["run"]) / "result.json"))

    def test_independent_rejection_is_not_approval(self):
        provider = AssignmentProvider(approve=False)
        report = self.execute(provider)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual([r for r, _, _ in provider.calls], ["worker", "frontier"])

    def test_scope_violation_blocks_review(self):
        provider = AssignmentProvider(outside=True)
        report = self.execute(provider)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("outside scope", report["reason"])
        self.assertEqual([r for r, _, _ in provider.calls], ["worker"])

    def test_amendment_during_execution_blocks_review(self):
        provider = AssignmentProvider(amend=lambda: self.plan.amend(
            1, {"api": definition("Changed API", ["api.py"])}))
        report = self.execute(provider)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("stale task revision", report["reason"])
        self.assertEqual([r for r, _, _ in provider.calls], ["worker"])

    def record(self, report, settings=None):
        return record_local_review(self.root, self.prepared,
            Path(report["run"]) / "result.json", settings or self.settings,
            required=self.required)

    def test_receipt_persists_but_does_not_complete_task(self):
        report = self.execute(AssignmentProvider())
        receipt = self.record(report)
        self.assertEqual(receipt["status"], "reviewed_pending_integration")
        self.assertEqual(receipt["lease_sha256"], digest(self.prepared.token.encode("ascii")))
        self.assertEqual(local_review(self.root, receipt["lease_sha256"]), receipt)
        self.assertEqual(self.record(report), receipt)
        self.assertNotIn(self.prepared.token, json.dumps(receipt))
        self.assertEqual(AgentRegistry(self.state).current(
            self.prepared.agent, self.prepared.token)["task"], "api")

    def test_receipt_rejects_stale_evidence_and_wrong_settings(self):
        report = self.execute(AssignmentProvider())
        settings = Settings(provider="codex", models=DEFAULTS["codex"],
                            gates=((sys.executable, "-c", "pass"),), max_repairs=0)
        with self.assertRaisesRegex(Blocked, "trusted assignment and settings"):
            self.record(report, settings)
        (self.root / "api.py").write_text("value = 3\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "evidence is not valid"):
            self.record(report)

    def test_receipt_rejects_recycled_reservation(self):
        report = self.execute(AssignmentProvider())
        registry = AgentRegistry(self.state)
        registry.release(self.prepared.agent, self.prepared.token, confirmed_stopped=True)
        self.prepared = prepare_next(self.root, {}, required=self.required)
        with self.assertRaisesRegex(Blocked, "trusted assignment and settings"):
            self.record(report)

    def test_receipt_rejects_independent_review_failure(self):
        report = self.execute(AssignmentProvider(approve=False))
        with self.assertRaisesRegex(Blocked, "evidence is not valid"):
            self.record(report)

    def test_receipt_rejects_invalidated_task(self):
        report = self.execute(AssignmentProvider())
        self.plan.amend(1, {"api": definition("New requirement", ["api.py"])})
        with self.assertRaisesRegex(Blocked, "stale task revision"):
            self.record(report)

    def commit_reviewed(self):
        self.git("add", ".")
        self.git("commit", "-m", "Integrated reviewed change")
        return git(self.root, "symbolic-ref", "--short", "HEAD").decode().strip()

    def integrate(self, branch, **kwargs):
        return validate_integration(self.root, self.prepared, self.settings,
            target_branch=branch, confirmed_stopped=True, required=self.required, **kwargs)

    def test_exact_integration_reruns_gates_without_releasing_agent(self):
        report = self.execute(AssignmentProvider())
        receipt = self.record(report)
        self.assertEqual(git(self.root, "diff", "--cached", "--name-only"), b"")
        branch = self.commit_reviewed()
        result = self.integrate(branch)
        self.assertEqual(result["status"], "integration_verified_pending_completion")
        self.assertEqual(result["tree"], receipt["tree"])
        self.assertEqual(result["commit"], git(self.root, "rev-parse", "HEAD").decode().strip())
        self.assertEqual([g["code"] for g in result["gates"]], [0])
        self.assertEqual(AgentRegistry(self.state).current(
            self.prepared.agent, self.prepared.token)["task"], "api")

    def test_integration_rejects_modified_tree(self):
        report = self.execute(AssignmentProvider())
        self.record(report)
        (self.root / "api.py").write_text("value = 3\n", encoding="utf-8")
        branch = self.commit_reviewed()
        with self.assertRaisesRegex(Blocked, "Integrated tree differs"):
            self.integrate(branch)

    def test_integration_rejects_wrong_branch_and_unconfirmed_stop(self):
        report = self.execute(AssignmentProvider())
        self.record(report)
        branch = self.commit_reviewed()
        with self.assertRaisesRegex(Blocked, "named local target"):
            self.integrate(branch + "-wrong")
        with self.assertRaisesRegex(Blocked, "process has stopped"):
            validate_integration(self.root, self.prepared, self.settings,
                                 target_branch=branch, required=self.required)

    def test_integration_gate_failure_blocks_receipt(self):
        marker = self.root.parent / "gate-ok"
        marker.write_text("yes", encoding="utf-8")
        self.settings = Settings(provider="codex", models=DEFAULTS["codex"],
            gates=((sys.executable, "-c",
                    "from pathlib import Path; import sys; assert Path(sys.argv[1]).is_file()",
                    str(marker)),), max_repairs=0)
        report = self.execute(AssignmentProvider())
        self.assertEqual(report["status"], "APPROVED")
        self.record(report)
        branch = self.commit_reviewed()
        marker.unlink()
        with self.assertRaisesRegex(Blocked, "Integration gate 0 failed"):
            self.integrate(branch)

    def complete(self, branch):
        return complete_integration(self.root, self.prepared, self.settings,
            target_branch=branch, confirmed_stopped=True, required=self.required)

    def next_verified(self, branch):
        return prepare_verified_next(self.root, self.settings,
                                     target_branch=branch, required=self.required)

    def test_completion_unlocks_dependent_and_reuses_agent(self):
        dependent = definition("Dependent docs", ["docs.md"])
        dependent["depends_on"] = ["api"]
        self.plan.amend(1, {"docs": dependent})
        self.record(self.execute(AssignmentProvider()))
        branch = self.commit_reviewed()
        self.integrate(branch)
        self.assertIsNone(self.next_verified(branch))
        completed = self.complete(branch)
        self.assertEqual(completed["status"], "completed")
        prepared = self.next_verified(branch)
        self.assertEqual(prepared.task, "docs")
        self.assertEqual(prepared.agent, self.prepared.agent)
        self.assertNotEqual(prepared.token, self.prepared.token)

    def test_completion_invalidated_by_scope_change(self):
        self.record(self.execute(AssignmentProvider()))
        branch = self.commit_reviewed()
        self.complete(branch)
        (self.root / "api.py").write_text("value = 3\n", encoding="utf-8")
        self.commit_reviewed()
        with self.assertRaisesRegex(Blocked, "Previously accepted task evidence is stale: api"):
            self.next_verified(branch)
        # Explicitly changed task contract permits a new reviewed revision.
        self.plan.amend(self.plan.get()["revision"], {"api": definition("Reassess changed API", ["api.py"])})
        self.assertEqual(self.next_verified(branch).task, "api")

    def test_completion_invalidated_by_knowledge_revision(self):
        self.record(self.execute(AssignmentProvider()))
        branch = self.commit_reviewed()
        self.complete(branch)
        self.knowledge.put("rules.testing", "Revised instructions", expected_revision=1)
        with self.assertRaisesRegex(Blocked, "Previously accepted task evidence is stale"):
            prepare_verified_next(self.root, self.settings,
                        target_branch=branch, required={"rules.testing": 2})

    def test_completion_refuses_unsatisfied_dependencies(self):
        self.record(self.execute(AssignmentProvider()))
        branch = self.commit_reviewed()
        self.plan.amend(1, {"api": dict(definition("Update API", ["api.py"]),
                                        depends_on=["docs"])})
        with self.assertRaisesRegex(Blocked, "stale task revision"):
            self.complete(branch)

    def test_completion_missing_gate_log_blocks_dependency(self):
        self.record(self.execute(AssignmentProvider()))
        branch = self.commit_reviewed()
        completed = self.complete(branch)
        Path(completed["gates"][0]["stdout"]).unlink()
        with self.assertRaisesRegex(Blocked, "Previously accepted task evidence is stale"):
            self.next_verified(branch)

    def test_intentional_source_change_with_historical_context(self):
        self.knowledge.put("architecture.api", "Original API", sources=["api.py"])
        registry = AgentRegistry(self.state)
        registry.release(self.prepared.agent, self.prepared.token, confirmed_stopped=True)
        api = definition("Update API", ["api.py"])
        api["historical_knowledge"] = {"architecture.api": 1}
        docs = definition("Document updated API", ["docs.md"])
        docs["depends_on"] = ["api"]
        docs["knowledge"] = {"architecture.api": 1}
        self.plan.amend(1, {"api": api, "docs": docs})
        self.prepared = prepare_next(self.root, {}, required=self.required)
        provider = AssignmentProvider()
        report = self.execute(provider)
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual([r for r, _, _ in provider.calls], ["worker", "frontier"])
        self.assertIn("Historical knowledge is baseline reference only", provider.calls[0][1])
        with self.assertRaisesRegex(Blocked, "Stale knowledge"):
            self.knowledge.get("architecture.api", revision=1)
        self.record(report)
        branch = self.commit_reviewed()
        completed = self.complete(branch)
        self.assertEqual(completed["status"], "completed")
        self.assertIn("architecture.api", completed["historical_knowledge_sha256"])
        with self.assertRaisesRegex(Blocked, "Stale knowledge"):
            self.next_verified(branch)
        from frontier.knowledge_proposals import KnowledgeProposals
        from frontier.knowledge_lifecycle import repin
        proposals = KnowledgeProposals(self.root)
        proposal = proposals.propose("architecture.api", "Updated API",
                    sources=["api.py"], expected_revision=1)
        proposals.decide(proposal["id"], approve=True, confirmed_review=True)
        self.assertEqual(repin(self.root, "architecture.api", from_revision=1,
                         to_revision=2, expected_plan_revision=2)["invalidated"], ["docs"])
        next_task = self.next_verified(branch)
        self.assertEqual(next_task.task, "docs")
        self.assertEqual(self.plan.task("api")["revision"], 2)
        self.assertIn("Updated API", next_task.context)

    def test_active_source_pin_still_blocks_intentional_change(self):
        self.knowledge.put("architecture.api", "Current API", sources=["api.py"])
        registry = AgentRegistry(self.state)
        registry.release(self.prepared.agent, self.prepared.token, confirmed_stopped=True)
        api = definition("Update API", ["api.py"])
        api["knowledge"] = {"architecture.api": 1}
        self.plan.amend(1, {"api": api})
        self.prepared = prepare_next(self.root, {}, required=self.required)
        provider = AssignmentProvider()
        report = self.execute(provider)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("Stale knowledge", report["reason"])
        self.assertEqual([r for r, _, _ in provider.calls], ["worker"])
