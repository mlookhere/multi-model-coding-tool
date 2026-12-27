import unittest

from frontier.config import Blocked
from frontier.task_graph import amend_plan, assignment, new_plan, ready_tasks


def task(name, dependencies=()):
    return {"objective": name, "depends_on": list(dependencies), "scope": [f"src/{name}.py"],
            "acceptance": ["Tests pass"], "knowledge": {"architecture.api": 1}}


class TaskGraphTests(unittest.TestCase):
    def setUp(self):
        self.plan = new_plan("Build app", {"api": task("api"), "ui": task("ui", ["api"]),
                                          "test": task("test", ["ui"]), "docs": task("docs")})

    def test_dependency_order(self):
        self.assertEqual(ready_tasks(self.plan, {}), ["api", "docs"])
        self.assertEqual(ready_tasks(self.plan, {"api": 1, "docs": 1}), ["ui"])
        self.assertEqual(ready_tasks(self.plan, {"api": 1, "ui": 1}), ["docs", "test"])
        self.assertEqual(ready_tasks(self.plan, {"ui": 1}), ["api", "docs"])

    def test_amend_invalidates_transitive_dependents(self):
        updated = amend_plan(self.plan, 1, {"api": task("changed")})
        self.assertEqual(updated["revision"], 2)
        self.assertEqual({k: t["revision"] for k, t in updated["tasks"].items()},
                         {"api": 2, "ui": 2, "test": 2, "docs": 1})
        self.assertEqual(ready_tasks(updated, {"api": 2, "ui": 1, "test": 1, "docs": 1}), ["ui"])
        self.assertEqual(self.plan["tasks"]["api"]["objective"], "api")

    def test_incremental_add_and_noop(self):
        updated = amend_plan(self.plan, 1, {"deploy": task("deploy", ["test"])})
        self.assertEqual(updated["tasks"]["deploy"]["revision"], 1)
        self.assertEqual(updated["tasks"]["test"]["revision"], 1)
        self.assertEqual(amend_plan(updated, 2, {"deploy": task("deploy", ["test"])}), updated)
        with self.assertRaisesRegex(Blocked, "revision conflict"):
            amend_plan(updated, 1, {})

    def test_goal_change_invalidates_all(self):
        updated = amend_plan(self.plan, 1, {}, goal="New objective")
        self.assertTrue(all(t["revision"] == 2 for t in updated["tasks"].values()))

    def test_invalid_graph(self):
        for tasks in ({"a": task("a", ["missing"])}, {"a": task("a", ["a"])},
                      {"a": task("a", ["b"]), "b": task("b", ["a"])}):
            with self.subTest(tasks=tasks), self.assertRaises(Blocked):
                new_plan("Goal", tasks)
        with self.assertRaises(Blocked):
            amend_plan(self.plan, 1, {"api": task("api", ["test"])})

    def test_invalid_definition(self):
        for change in ({"scope": ["../escape"]}, {"scope": ["."]}, {"acceptance": []},
                       {"knowledge": {"architecture.api": True}}, {"objective": "é" * 4096},
                       {"depends_on": ["a", "a"]}, {"revision": 1}):
            with self.subTest(change=change), self.assertRaises(Blocked):
                new_plan("Goal", {"a": dict(task("a"), **change)})
        with self.assertRaises(Blocked):
            new_plan("Goal", {"../escape": task("a")})

    def test_assignment_isolated(self):
        selected = assignment(self.plan, "ui")
        self.assertEqual(selected["id"], "ui")
        self.assertNotIn("tasks", selected)
        self.assertNotIn("goal", selected)
        selected["scope"].append("mutated")
        self.assertEqual(self.plan["tasks"]["ui"]["scope"], ["src/ui.py"])
        with self.assertRaises(Blocked):
            assignment(self.plan, "missing")

    def test_long_chain_iterative(self):
        tasks = {f"t{i}": task(f"t{i}", [f"t{i-1}"] if i else []) for i in range(1000)}
        plan = new_plan("Long project", tasks)
        self.assertEqual(ready_tasks(plan, {}), ["t0"])
        updated = amend_plan(plan, 1, {"t0": task("changed")})
        self.assertEqual(updated["tasks"]["t999"]["revision"], 2)
