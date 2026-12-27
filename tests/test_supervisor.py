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
