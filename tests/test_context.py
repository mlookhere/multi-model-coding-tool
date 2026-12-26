import json
from pathlib import Path
import tempfile
import unittest

from frontier.context import ProjectContext, safe_path
from frontier.repository import head, state_dir
from test_core import git


class ContextTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        git(self.root, "init")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "config", "user.name", "Test")
        (self.root / "parser.py").write_text("parser = 1", encoding="utf-8")
        git(self.root, "add", "parser.py")
        git(self.root, "commit", "-m", "baseline")
        self.base = head(self.root)
        self.cache = ProjectContext(self.root, state_dir(self.root))
        self.plan = {"context_files": ["parser.py"], "context_notes": ["Parser is shared."]}

    def test_relevance_and_changed_dependency(self):
        record = self.cache.capture(self.base, "Improve parser handling", self.plan)
        self.assertTrue(self.cache.store_if_unchanged(self.base, record))
        self.assertEqual(len(self.cache.hints(self.base, "Parser validation")), 1)
        self.assertEqual(self.cache.hints(self.base, "Image rendering"), [])
        (self.root / "parser.py").write_text("parser = 2", encoding="utf-8")
        self.assertEqual(self.cache.hints(self.base, "Parser validation"), [])
        self.assertFalse(self.cache.store_if_unchanged(self.base, record))

    def test_reject_untracked_and_unsafe_paths(self):
        for path in ("../secret", "/etc/passwd", "C:/secret", ".git/config", "missing.py"):
            self.assertIsNone(self.cache.capture(self.base, "Parser validation",
                {"context_files": [path], "context_notes": ["Unsafe"]}))
        self.assertFalse(safe_path("folder\\file.py"))
        self.assertFalse(safe_path("folder/../file.py"))

    def test_malformed_cache_is_not_used(self):
        self.cache.path.write_text(json.dumps([{"notes": "bad"}, None]), encoding="utf-8")
        self.assertEqual(self.cache.records(), [])
        self.assertEqual(self.cache.hints(self.base, "Parser validation"), [])

    def test_oversized_note_is_not_cached(self):
        self.assertIsNone(self.cache.capture(self.base, "Parser validation",
            {"context_files": ["parser.py"], "context_notes": ["x" * 900]}))


if __name__ == "__main__":
    unittest.main()
