from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from frontier.__main__ import main


def task(name, dependencies=()):
    return {"objective": name, "depends_on": list(dependencies), "scope": ["src/" + name],
            "acceptance": ["Tests pass"], "knowledge": {}}


class PlanCLITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.root = self.directory / "repo"
        self.root.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-m", "Initial")
        self.input = self.directory / "input.json"
        self.input.write_text(json.dumps({"goal": "Goal", "tasks": {
            "api": task("api"), "ui": task("ui", ["api"]), "docs": task("docs")}}), encoding="utf-8")
        # These commands must not initialize a provider or model engine.
        for target in ("Provider", "Engine"):
            guard = patch("frontier.__main__." + target, side_effect=AssertionError("Model call"))
            guard.start()
            self.addCleanup(guard.stop)

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True,
                       capture_output=True, timeout=30)

    def invoke(self, *args, project=None, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = main(["plan", *args, "--project", str(project or self.root)])
        self.assertEqual(result, expected, err.getvalue())
        return json.loads(out.getvalue() if expected == 0 else err.getvalue())

    def seed(self):
        self.assertEqual(self.invoke("create", "--input", str(self.input)),
                         {"revision": 1, "task_count": 3})

    def test_selective_retrieval_and_shared_worktree(self):
        self.seed()
        linked = self.directory / "linked"
        self.git("worktree", "add", "--detach", str(linked), "HEAD")
        selected = self.invoke("task", "--id", "ui", project=linked)
        self.assertEqual(selected, dict(task("ui", ["api"]), id="ui", revision=1))
        listing = self.invoke("list", project=linked)
        self.assertEqual(listing["revision"], 1)
        self.assertEqual([t["id"] for t in listing["tasks"]], ["api", "docs", "ui"])
        self.assertTrue(all(set(t) == {"id", "revision", "depends_on"} for t in listing["tasks"]))
        self.assertEqual(self.invoke("show")["goal"], "Goal")

    def test_amendment_and_stale_revision(self):
        self.seed()
        self.input.write_text(json.dumps({"changes": {"api": task("new-api")}}), encoding="utf-8")
        args = ("amend", "--input", str(self.input), "--expected-revision", "1")
        self.assertEqual(self.invoke(*args), {"revision": 2, "task_count": 3})
        self.assertEqual(self.invoke("task", "--id", "ui")["revision"], 2)
        self.assertEqual(self.invoke("task", "--id", "docs")["revision"], 1)
        self.assertIn("revision conflict", self.invoke(*args, expected=1)["reason"])
        self.assertEqual(self.invoke("show")["revision"], 2)

    def test_reject_bad_input_without_overwriting(self):
        self.seed()
        args = ("amend", "--input", str(self.input), "--expected-revision", "1")
        for bad in ('{"changes": {}, "changes": {}}', '{"changes": {}, "goal": null}', '[]', '{'):
            with self.subTest(bad=bad):
                self.input.write_text(bad, encoding="utf-8")
                self.assertEqual(self.invoke(*args, expected=1)["status"], "BLOCKED")
        self.input.write_text('{"changes": {}}', encoding="utf-8")
        with patch("frontier.__main__.MAX_PLAN_BYTES", 1):
            self.assertIn("byte limit", self.invoke(*args, expected=1)["reason"])
        self.assertEqual(self.invoke("show")["revision"], 1)
        self.assertEqual(self.invoke("task", "--id", "missing", expected=1)["status"], "BLOCKED")
