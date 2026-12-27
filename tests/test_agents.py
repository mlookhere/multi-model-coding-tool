import concurrent.futures
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from frontier.agents import AgentRegistry
from frontier.config import Blocked
from frontier.plan_store import PlanStore


def task(name, dependencies=()):
    return {"objective": name, "depends_on": list(dependencies), "scope": ["src/" + name],
            "acceptance": ["Tests pass"], "knowledge": {}}


class AgentRegistryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.registry = AgentRegistry(self.state)
        self.plan = PlanStore(self.state)
        self.plan.create("Goal", {"api": task("api"), "docs": task("docs"),
                                  "other": task("other"), "ui": task("ui", ["api"])})

    def test_identity_reuse_and_restart(self):
        agent = self.registry.register()
        first = self.registry.claim(agent, "api", 1)
        other = AgentRegistry(self.state)
        self.assertEqual(other.current(agent, first["token"])["task"], "api")
        other.release(agent, first["token"], confirmed_stopped=True)
        self.plan.amend(1, {"docs": task("updated-docs")})
        second = other.claim(agent, "docs", 2)
        self.assertEqual(second["agent"], agent)
        self.assertNotEqual(first["token"], second["token"])
        self.assertEqual(second["revision"], 2)
        for operation in (other.current, other.renew, other.release):
            with self.subTest(operation=operation), self.assertRaises(Blocked):
                if operation == other.release:
                    operation(agent, first["token"], confirmed_stopped=True)
                else:
                    operation(agent, first["token"])

    def test_atomic_exclusive_task_claim(self):
        agents = [self.registry.register() for _ in range(12)]

        def claim(agent):
            try:
                return AgentRegistry(self.state).claim(agent, "api", 1)
            except Blocked as exc:
                if "already reserved" not in str(exc):
                    raise
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            claims = [result for result in pool.map(claim, agents) if result]
        self.assertEqual(len(claims), 1)
        with self.assertRaisesRegex(Blocked, "already reserved"):
            self.registry.claim(claims[0]["agent"], "other", 1)
        self.assertEqual(sum(a["status"] == "assigned" for a in self.registry.list()["items"]), 1)

    def test_expiry_never_reclaims_automatically(self):
        a, b = self.registry.register(), self.registry.register()
        with patch("frontier.agents.time.time", return_value=100):
            lease = self.registry.claim(a, "api", 1, seconds=10)
        with patch("frontier.agents.time.time", return_value=110):
            with self.assertRaisesRegex(Blocked, "expired"):
                self.registry.current(a, lease["token"])
            with self.assertRaises(Blocked):
                self.registry.renew(a, lease["token"])
            with self.assertRaisesRegex(Blocked, "already reserved"):
                self.registry.claim(b, "api", 1)
            with self.assertRaisesRegex(Blocked, "stopped"):
                self.registry.release(a, lease["token"])
            self.assertIn("expired", [x["status"] for x in self.registry.list()["items"]])
            self.registry.release(a, lease["token"], confirmed_stopped=True)
            self.assertEqual(self.registry.claim(b, "api", 2)["revision"], 2)

    def test_renew_and_list_without_tokens(self):
        agent = self.registry.register()
        with patch("frontier.agents.time.time", return_value=100):
            lease = self.registry.claim(agent, "api", 1, seconds=10)
        with patch("frontier.agents.time.time", return_value=105):
            renewed = self.registry.renew(agent, lease["token"], seconds=30)
            self.assertEqual(renewed["expires"], 135)
            self.assertEqual(renewed["token"], lease["token"])
            self.assertNotIn("token", self.registry.list()["items"][0])

    def test_dynamic_registry_and_pagination(self):
        agents = [self.registry.register() for _ in range(105)]
        self.assertEqual(len(set(agents)), 105)
        first = self.registry.list(limit=100)
        rest = self.registry.list(after=first["next_after"], limit=100)
        self.assertEqual([x["id"] for x in first["items"] + rest["items"]], sorted(agents))
        self.assertIsNone(rest["next_after"])
        self.assertTrue(all(x["status"] == "available" for x in rest["items"]))

    def test_validation(self):
        agent = self.registry.register()
        for task, rev, seconds in (("../escape", 1, 10), ("api", True, 10),
                                    ("api", 0, 10), ("api", 1, 0), ("api", 1, 86401)):
            with self.subTest(task=task, rev=rev, seconds=seconds), self.assertRaises(Blocked):
                self.registry.claim(agent, task, rev, seconds=seconds)
        with self.assertRaisesRegex(Blocked, "Unknown agent"):
            self.registry.claim("a-" + "0" * 32, "api", 1)
        with self.assertRaises(Blocked):
            self.registry.list(limit=0)
        self.assertEqual(self.registry.list()["items"][0]["status"], "available")

    def test_plan_amendment_fences_existing_lease(self):
        agent = self.registry.register()
        lease = self.registry.claim(agent, "ui", 1)
        self.plan.amend(1, {"docs": task("updated-docs")})
        self.assertEqual(self.registry.current(agent, lease["token"])["revision"], 1)
        self.plan.amend(2, {"api": task("updated-api")})
        for operation in (self.registry.current, self.registry.renew):
            with self.assertRaisesRegex(Blocked, "stale task revision"):
                operation(agent, lease["token"])
        supervisor = AgentRegistry(self.state)
        self.assertEqual(supervisor.inspect(agent)["token"], lease["token"])
        supervisor.release(agent, lease["token"], confirmed_stopped=True)
        with self.assertRaisesRegex(Blocked, "stale task revision"):
            supervisor.claim(agent, "ui", 1)
        self.assertEqual(supervisor.claim(agent, "ui", 2)["revision"], 2)

    def test_unknown_task_and_no_plan_fail_closed(self):
        agent = self.registry.register()
        with self.assertRaisesRegex(Blocked, "Unknown task"):
            self.registry.claim(agent, "missing", 1)
        with tempfile.TemporaryDirectory() as state:
            other = AgentRegistry(Path(state))
            identity = other.register()
            with self.assertRaises(Blocked):
                other.claim(identity, "api", 1)
            self.assertEqual(other.list()["items"][0]["status"], "available")
