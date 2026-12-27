"""Reviewed knowledge changes update only explicitly pinned plan tasks."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from frontier.__main__ import main
from frontier.agents import AgentRegistry
from frontier.assignment_context import compile_assignment
from frontier.config import Blocked
from frontier.knowledge import KnowledgeStore, shared_state_dir
from frontier.knowledge_lifecycle import repin
from frontier.plan_store import PlanStore
from frontier.repository import git


def task(name, *, pins=None, dependencies=()):
    return {"objective": name, "scope": [name + ".py"], "acceptance": ["Tests pass"],
            "depends_on": list(dependencies), "knowledge": pins or {}}


class KnowledgeLifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()
        git(self.root, "init")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("initial\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Initial")
        self.state = shared_state_dir(self.root)
        self.store = KnowledgeStore(self.root)
        self.store.put("architecture.api", "Original", sources=["api.py"])
        self.plan = PlanStore(self.state)
        self.plan.create("Build app", {
            "api": task("api", pins={"architecture.api": 1}),
            "ui": task("ui", dependencies=["api"]),
            "docs": task("docs")})
        self.registry = AgentRegistry(self.state)
        self.body = Path(temp.name) / "note.md"
        self.body.write_text("Updated fact", encoding="utf-8")

    def advance(self, expected=1):
        return repin(self.root, "architecture.api", from_revision=1, to_revision=2,
                     expected_plan_revision=expected)

    def test_repin_invalidates_only_matching_tasks_and_dependents(self):
        api, docs = self.registry.register(), self.registry.register()
        first = self.registry.claim(api, "api", 1)
        other = self.registry.claim(docs, "docs", 1)
        self.store.put("architecture.api", "Updated", sources=["api.py"], expected_revision=1)
        with self.assertRaisesRegex(Blocked, "revision changed"):
            compile_assignment(self.root, api, first["token"])
        result = self.advance()
        self.assertEqual(result, {"revision": 2, "repinned": ["api"], "invalidated": ["api", "ui"]})
        self.assertEqual(self.plan.task("api")["knowledge"], {"architecture.api": 2})
        self.assertEqual(self.plan.task("ui")["revision"], 2)
        self.assertEqual(self.plan.task("docs")["revision"], 1)
        with self.assertRaisesRegex(Blocked, "stale task revision"):
            self.registry.current(api, first["token"])
        self.assertEqual(self.registry.current(docs, other["token"])["revision"], 1)
        self.registry.release(api, first["token"], confirmed_stopped=True)
        new = self.registry.claim(api, "api", 2)
        self.assertIn("Updated", compile_assignment(self.root, api, new["token"]))

    def test_repin_requires_current_fact_and_plan_revision(self):
        with self.assertRaises(Blocked):
            self.advance()
        self.store.put("architecture.api", "Updated", sources=["api.py"], expected_revision=1)
        with self.assertRaisesRegex(Blocked, "Plan revision conflict"):
            self.advance(expected=2)
        (self.root / "api.py").write_text("changed\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "Stale knowledge"):
            self.advance()
        self.assertEqual(self.plan.get()["revision"], 1)

    def test_repin_rejects_no_matching_pin(self):
        self.store.put("architecture.api", "Updated", expected_revision=1)
        self.advance()
        self.store.put("architecture.api", "Third", expected_revision=2)
        with self.assertRaisesRegex(Blocked, "No tasks pin"):
            repin(self.root, "architecture.api", from_revision=1, to_revision=3,
                  expected_plan_revision=2)
        self.assertEqual(self.plan.get()["revision"], 2)

    def invoke(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = main([*args, "--project", str(self.root)])
        self.assertEqual(result, expected, err.getvalue())
        return json.loads(out.getvalue() if expected == 0 else err.getvalue())

    def test_cli_review_and_repin_without_provider(self):
        with patch("frontier.__main__.Provider", side_effect=AssertionError("provider initialized")), \
             patch("frontier.__main__.Engine", side_effect=AssertionError("engine initialized")):
            proposed = self.invoke("knowledge", "propose", "--id", "architecture.api",
                                   "--source", "api.py", "--text-file", str(self.body),
                                   "--expected-revision", "1")
            pid = proposed["id"]
            self.assertEqual(self.invoke("knowledge", "proposal", "--id", pid)["status"], "pending")
            self.assertNotIn("text", self.invoke("knowledge", "proposals")["items"][0])
            self.assertEqual(self.invoke("knowledge", "approve", "--id", pid, expected=1)["status"],
                             "BLOCKED")
            self.assertEqual(self.invoke("knowledge", "approve", "--id", pid,
                                        "--confirm-review")["promoted_revision"], 2)
            self.assertEqual(self.invoke("plan", "repin", "--id", "architecture.api",
                                        "--from-revision", "1", "--to-revision", "2",
                                        "--expected-revision", "1")["invalidated"], ["api", "ui"])
            history = self.invoke("knowledge", "history", "--id", "architecture.api")
            self.assertEqual([r["revision"] for r in history["items"]], [2, 1])

    def test_cli_historical_recovery_is_explicit_and_monotonic(self):
        self.store.put("requirements.login", "Original")
        self.store.put("requirements.login", "Updated", expected_revision=1)
        old = self.invoke("knowledge", "inspect-revision", "--id", "requirements.login",
                          "--revision", "1")
        self.assertTrue(old["historical"])
        args = ("knowledge", "restore", "--id", "requirements.login",
                "--revision", "1", "--expected-revision", "2")
        self.assertEqual(self.invoke(*args, expected=1)["status"], "BLOCKED")
        self.assertEqual(self.invoke(*args, "--confirm-review")["revision"], 3)
        self.assertEqual(self.store.get("requirements.login")["text"], "Original")
