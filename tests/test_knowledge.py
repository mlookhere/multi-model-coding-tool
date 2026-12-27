import concurrent.futures
import subprocess
import tempfile
import unittest
from pathlib import Path

from frontier.config import Blocked
from frontier.knowledge import KnowledgeStore, MAX_TEXT_BYTES


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "project"
        self.root.mkdir()
        self.git("init")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("initial\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.store = KnowledgeStore(self.root)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, timeout=30)

    def test_persistence_revision_and_metadata(self):
        self.assertEqual(self.store.put("requirements.login", "Use SSO")["revision"], 1)
        other = KnowledgeStore(self.root)
        self.assertEqual(other.get("requirements.login")["text"], "Use SSO")
        self.assertEqual(other.list()["items"], [{"id": "requirements.login", "revision": 1,
                                               "bytes": 7, "kind": "declared"}])
        with self.assertRaises(Blocked):
            other.put("requirements.login", "Conflict")
        self.assertEqual(other.put("requirements.login", "Use OIDC", expected_revision=1)["revision"], 2)
        with self.assertRaises(Blocked):
            self.store.get("requirements.login", revision=1)

    def test_shared_worktree_and_stale_source(self):
        self.store.put("architecture.api", "API contract", sources=["api.py"])
        linked = Path(self.temp.name) / "linked"
        self.git("worktree", "add", "--detach", str(linked), "HEAD")
        other = KnowledgeStore(linked)
        self.assertEqual(other.path.resolve(), self.store.path.resolve())
        self.assertEqual(other.get("architecture.api")["kind"], "source-bound")
        (linked / "api.py").write_text("changed\n", encoding="utf-8")
        with self.assertRaisesRegex(Blocked, "Stale knowledge"):
            other.get("architecture.api")
        self.assertEqual(self.store.get("architecture.api")["text"], "API contract")
        (self.root / "api.py").write_text("changed\n", encoding="utf-8")
        self.git("add", "api.py")
        self.git("commit", "-m", "change")
        with self.assertRaisesRegex(Blocked, "Stale knowledge"):
            self.store.get("architecture.api")

    def test_atomic_compare_and_swap(self):
        self.store.put("decision.api", "initial")

        def update(i):
            try:
                KnowledgeStore(self.root).put("decision.api", str(i), expected_revision=1)
                return True
            except Blocked:
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(update, range(8))), 1)
        self.assertEqual(self.store.get("decision.api")["revision"], 2)

    def test_bounds_and_pagination(self):
        for key in ("", "../escape", "UPPER", "x" * 97):
            with self.subTest(key=key), self.assertRaises(Blocked):
                self.store.put(key, "fact")
        for body in (" ", "é" * MAX_TEXT_BYTES):
            with self.assertRaises(Blocked):
                self.store.put("valid", body)
        with self.assertRaises(Blocked):
            self.store.put("bad.source", "fact", sources=["missing"])
        for key in ("api.one", "api.two", "other"):
            self.store.put(key, "fact")
        first = self.store.list(prefix="api.", limit=1)
        self.assertEqual(first["next_after"], "api.one")
        second = self.store.list(prefix="api.", limit=1, after=first["next_after"])
        self.assertEqual(second["items"][0]["id"], "api.two")
        self.assertIsNone(second["next_after"])
        with self.assertRaises(Blocked):
            self.store.list(limit=101)

    def test_source_capture_rejects_dirty_worktree(self):
        (self.root / "api.py").write_text("dirty\n", encoding="utf-8")
        with self.assertRaises(Blocked):
            self.store.put("architecture.api", "fact", sources=["api.py"])

    def test_cli_without_provider(self):
        from frontier.__main__ import main
        body = Path(self.temp.name) / "fact.md"
        body.write_text("A decision", encoding="utf-8")
        common = ["--project", str(self.root), "--id", "decision.ui"]
        self.assertEqual(main(["knowledge", "put", *common, "--text-file", str(body)]), 0)
        self.assertEqual(main(["knowledge", "get", *common, "--revision", "1"]), 0)
        self.assertEqual(main(["knowledge", "get", *common, "--revision", "2"]), 1)
