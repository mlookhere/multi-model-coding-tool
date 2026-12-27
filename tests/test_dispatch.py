from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from frontier.agents import AgentRegistry
from frontier.config import Blocked
from frontier.dispatch import prepare_next, revalidate
from frontier.knowledge import KnowledgeStore, shared_state_dir
from frontier.plan_store import PlanStore


def task(name, dependencies=(), pins=None):
    return {"objective": name, "depends_on": list(dependencies),
            "scope": [f"src/{name}"], "acceptance": ["Tests pass"],
            "knowledge": pins or {}}


class DispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        subprocess.run(["git", "-C", str(self.root), "init"], check=True,
                       capture_output=True, timeout=30)
        self.state = shared_state_dir(self.root)
        self.plan = PlanStore(self.state)
        self.registry = AgentRegistry(self.state)
        self.plan.create("Build app", {"api": task("api"), "docs": task("docs"),
                                       "ui": task("ui", ["api"])})

    def release(self, prepared):
        self.registry.release(prepared.agent, prepared.token, confirmed_stopped=True)

    def test_dependency_order_and_identity_reuse(self):
        first = prepare_next(self.root, {})
        second = prepare_next(self.root, {})
        self.assertEqual((first.task, second.task), ("api", "docs"))
        self.assertNotEqual(first.agent, second.agent)
        self.assertIsNone(prepare_next(self.root, {}))
        self.release(first)
        next_task = prepare_next(self.root, {"api": 1})
        self.assertEqual(next_task.task, "ui")
        self.assertEqual(next_task.agent, first.agent)
        self.assertNotEqual(next_task.token, first.token)
        self.assertNotIn(next_task.token, next_task.context)
        self.assertEqual(json.loads(next_task.context)["task"]["id"], "ui")

    def test_concurrent_reservation_no_duplicates(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: prepare_next(self.root, {}), range(8)))
        active = [x for x in results if x is not None]
        self.assertEqual(sorted(x.task for x in active), ["api", "docs"])
        self.assertEqual(len({x.agent for x in active}), 2)

    def test_stale_verified_revision_does_not_unlock_dependency(self):
        self.plan.amend(1, {"api": task("changed")})
        prepared = prepare_next(self.root, {"api": 1, "docs": 1})
        self.assertEqual((prepared.task, prepared.revision), ("api", 2))
        self.assertIsNone(prepare_next(self.root, {"api": 1, "docs": 1}))

    def test_context_failure_releases_unlaunched_reservation(self):
        with self.assertRaisesRegex(Blocked, "Unknown knowledge"):
            prepare_next(self.root, {}, required={"rules.missing": 1})
        self.assertEqual(self.registry.list()["items"][0]["status"], "available")
        self.assertEqual(prepare_next(self.root, {}).task, "api")

    def test_revalidate_rejects_changed_knowledge_and_task(self):
        knowledge = KnowledgeStore(self.root)
        knowledge.put("rules.testing", "Run gates")
        prepared = prepare_next(self.root, {}, required={"rules.testing": 1})
        revalidate(self.root, prepared, required={"rules.testing": 1})
        knowledge.put("rules.testing", "Updated rules", expected_revision=1)
        with self.assertRaisesRegex(Blocked, "revision changed"):
            revalidate(self.root, prepared, required={"rules.testing": 1})
        with self.assertRaisesRegex(Blocked, "context changed"):
            revalidate(self.root, prepared, required={"rules.testing": 2})
        self.plan.amend(1, {"api": task("changed")})
        with self.assertRaisesRegex(Blocked, "stale task revision"):
            revalidate(self.root, prepared, required={"rules.testing": 1})

    def test_expired_lease_remains_reserved(self):
        from unittest.mock import patch
        with patch("frontier.agents.time.time", return_value=100):
            first = prepare_next(self.root, {}, seconds=1)
        with patch("frontier.agents.time.time", return_value=102):
            second = prepare_next(self.root, {})
            self.assertEqual(second.task, "docs")
            self.assertIsNone(prepare_next(self.root, {}))
            self.release(first)
            self.assertEqual(prepare_next(self.root, {}).task, "api")
