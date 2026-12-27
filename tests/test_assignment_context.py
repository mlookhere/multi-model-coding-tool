import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from frontier.agents import AgentRegistry
from frontier.assignment_context import compile_assignment
from frontier.config import Blocked
from frontier.knowledge import KnowledgeStore, shared_state_dir
from frontier.plan_store import PlanStore


def definition(objective, *, knowledge=None, depends_on=()):
    return {"objective": objective, "depends_on": list(depends_on),
            "scope": ["api.py"], "acceptance": ["Tests pass"],
            "knowledge": knowledge or {}}


class AssignmentContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.root = self.directory / "repo"
        self.root.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("initial\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.knowledge = KnowledgeStore(self.root)
        self.knowledge.put("architecture.api", "API contract", sources=["api.py"])
        self.knowledge.put("rules.testing", "Run real tests")
        self.knowledge.put("unrelated.secret", "Unrelated context")
        state = shared_state_dir(self.root)
        self.plan = PlanStore(state)
        self.plan.create("Build application", {
            "api": definition("Implement API", knowledge={"architecture.api": 1}),
            "docs": definition("UNRELATED TASK BODY")})
        self.registry = AgentRegistry(state)
        self.agent = self.registry.register()
        self.lease = self.registry.claim(self.agent, "api", 1)
        self.token = self.lease["token"]

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True,
                       capture_output=True, timeout=30)

    def compile(self, **kwargs):
        return compile_assignment(self.root, self.agent, self.token, **kwargs)

    def test_exact_context_and_deduplication(self):
        raw = self.compile(required={"rules.testing": 1, "architecture.api": 1})
        packet = json.loads(raw)
        self.assertEqual(packet["agent"], self.agent)
        self.assertEqual(packet["task"]["id"], "api")
        self.assertEqual(packet["task"]["revision"], 1)
        self.assertEqual(packet["goal"], "Build application")
        self.assertEqual([r["id"] for r in packet["knowledge"]],
                         ["architecture.api", "rules.testing"])
        self.assertTrue(all(r["required"] for r in packet["knowledge"]))
        for excluded in (self.token, "UNRELATED TASK BODY", "Unrelated context"):
            self.assertNotIn(excluded, raw)
        self.assertEqual(raw, self.compile(required={"architecture.api": 1, "rules.testing": 1}))

    def test_unrelated_amendment_keeps_packet_identical(self):
        raw = self.compile()
        self.plan.amend(1, {"docs": definition("New docs")})
        self.assertEqual(self.compile(), raw)

    def test_missing_conflicting_and_changed_knowledge(self):
        with self.assertRaisesRegex(Blocked, "Conflicting"):
            self.compile(required={"architecture.api": 2})
        with self.assertRaisesRegex(Blocked, "Unknown knowledge"):
            self.compile(required={"missing": 1})
        self.knowledge.put("rules.testing", "Updated rules", expected_revision=1)
        with self.assertRaisesRegex(Blocked, "revision changed"):
            self.compile(required={"rules.testing": 1})
        (self.root / "api.py").write_text("changed\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "Stale knowledge"):
            self.compile()

    def test_bounds_are_exact_utf8_bytes(self):
        self.knowledge.put("rules.unicode", "測試" * 100)
        args = {"required": {"rules.unicode": 1}}
        raw = self.compile(**args)
        size = len(raw.encode("utf-8"))
        self.assertEqual(self.compile(**args, max_bytes=size), raw)
        with self.assertRaisesRegex(Blocked, "byte limit"):
            self.compile(**args, max_bytes=size - 1)
        for invalid in (True, 0, 64001):
            with self.subTest(invalid=invalid), self.assertRaises(Blocked):
                self.compile(max_bytes=invalid)
        with self.assertRaises(Blocked):
            self.compile(required={"rules.testing": True})

    def test_invalidated_and_recycled_lease(self):
        self.plan.amend(1, {"api": definition("Changed task")})
        with self.assertRaisesRegex(Blocked, "stale task revision"):
            self.compile()
        self.registry.release(self.agent, self.token, confirmed_stopped=True)
        self.registry.claim(self.agent, "docs", 1)
        with self.assertRaisesRegex(Blocked, "Stale or unknown"):
            self.compile()

    def test_amendment_during_assembly_blocks_packet(self):
        get = KnowledgeStore.get

        def changing_get(store, key, **kwargs):
            value = get(store, key, **kwargs)
            self.plan.amend(1, {"api": definition("Changed while loading")})
            return value

        with patch.object(KnowledgeStore, "get", changing_get):
            with self.assertRaisesRegex(Blocked, "stale task revision"):
                self.compile()

    def test_linked_worktree_uses_same_identity_and_knowledge(self):
        linked = self.directory / "linked"
        self.git("worktree", "add", "--detach", str(linked), "HEAD")
        self.assertEqual(compile_assignment(linked, self.agent, self.token), self.compile())

    def test_historical_context_disjoint_from_current_and_required(self):
        with self.assertRaisesRegex(Blocked, "historical knowledge"):
            self.plan.amend(1, {"api": dict(definition("Change API", knowledge={"architecture.api": 1}),
                                          historical_knowledge={"architecture.api": 1})})
        with self.assertRaisesRegex(Blocked, "historical knowledge"):
            self.plan.amend(1, {"api": dict(definition("Change API"),
                                          historical_knowledge={"rules.testing": 1})})
        self.registry.release(self.agent, self.token, confirmed_stopped=True)
        self.plan.amend(1, {"api": dict(definition("Change API"),
                                      historical_knowledge={"architecture.api": 1})})
        self.token = self.registry.claim(self.agent, "api", 2)["token"]
        with self.assertRaisesRegex(Blocked, "conflicts with required"):
            self.compile(required={"architecture.api": 1})
        raw = self.compile()
        self.assertEqual(json.loads(raw)["knowledge"], [])
        self.assertTrue(json.loads(raw)["historical_knowledge"][0]["historical"])
        (self.root / "api.py").write_text("changed\n", encoding="utf-8")
        self.assertEqual(self.compile(), raw)
        with self.assertRaisesRegex(Blocked, "byte limit"):
            self.compile(max_bytes=len(raw.encode("utf-8")) - 1)

    def test_historical_context_rejects_declared_advisory_and_missing_revision(self):
        self.knowledge.put("architecture.declared", "Operator declaration")
        self.registry.release(self.agent, self.token, confirmed_stopped=True)
        for revision, key in ((2, "architecture.declared"), (3, "architecture.api")):
            self.plan.amend(revision - 1, {"api": dict(definition("Change API"),
                              historical_knowledge={key: 1 if revision == 2 else 99})})
            self.token = self.registry.claim(self.agent, "api", revision)["token"]
            with self.assertRaises(Blocked):
                self.compile()
            self.registry.release(self.agent, self.token, confirmed_stopped=True)
