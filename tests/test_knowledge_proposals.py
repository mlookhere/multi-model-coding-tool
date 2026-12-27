from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from frontier.config import Blocked
from frontier.knowledge import KnowledgeStore
from frontier.knowledge_proposals import KnowledgeProposals
from frontier.repository import git


class KnowledgeProposalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        git(self.root, "init")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "api.py").write_text("value = 1\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Initial")
        self.store = KnowledgeStore(self.root)
        self.proposals = KnowledgeProposals(self.root)

    def propose(self, key="architecture.api", expected=0):
        return self.proposals.propose(key, "API fact", sources=["api.py"],
                                      expected_revision=expected)["id"]

    def decide(self, key, approve=True):
        return self.proposals.decide(key, approve=approve, confirmed_review=True)

    def test_pending_isolated_and_reviewed_promotion(self):
        key = self.propose()
        with self.assertRaisesRegex(Blocked, "Unknown knowledge"):
            self.store.get("architecture.api")
        self.assertNotIn("text", self.proposals.list()["items"][0])
        self.assertEqual(self.proposals.get(key)["text"], "API fact")
        with self.assertRaisesRegex(Blocked, "Explicit"):
            self.proposals.decide(key, approve=True)
        self.assertEqual(self.decide(key)["promoted_revision"], 1)
        self.assertEqual(self.store.get("architecture.api")["text"], "API fact")
        with self.assertRaisesRegex(Blocked, "already decided"):
            self.decide(key)

    def test_authority_protected(self):
        with self.assertRaisesRegex(Blocked, "advisory"):
            self.propose("requirements.login")
        self.store.put("architecture.api", "Operator decision")
        with self.assertRaisesRegex(Blocked, "declared"):
            self.propose(expected=1)
        self.assertEqual(self.store.get("architecture.api")["text"], "Operator decision")

    def test_changed_sources_reject_promotion(self):
        key = self.propose()
        (self.root / "api.py").write_text("value = 2\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Changed")
        with self.assertRaisesRegex(Blocked, "stale"):
            self.decide(key)
        self.assertEqual(self.proposals.get(key)["status"], "pending")

    def test_rejection_and_revision_conflict(self):
        first, second = self.propose(), self.propose()
        self.decide(first)
        with self.assertRaisesRegex(Blocked, "revision conflict"):
            self.decide(second)
        self.assertEqual(self.decide(second, False)["status"], "rejected")
        self.assertEqual(self.store.get("architecture.api")["revision"], 1)

    def test_history_preserves_old_revisions_and_pages(self):
        self.store.put("architecture.api", "Original", sources=["api.py"])
        self.decide(self.propose(expected=1))
        self.store.put("architecture.api", "New", expected_revision=2)
        page = self.store.history("architecture.api", limit=2)
        self.assertEqual([r["revision"] for r in page["items"]], [3, 2])
        tail = self.store.history("architecture.api", before=page["next_before"])
        self.assertEqual([r["revision"] for r in tail["items"]], [1])
        self.assertEqual(tail["items"][0]["kind"], "source-bound")
        with self.assertRaisesRegex(Blocked, "revision changed"):
            self.store.get("architecture.api", revision=1)

    def test_concurrent_promotion_only_one_wins(self):
        ids = [self.propose() for _ in range(6)]
        def promote(key):
            try:
                self.decide(key)
                return True
            except Blocked as exc:
                if "revision conflict" not in str(exc):
                    raise
                return False
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(promote, ids)), 1)
        self.assertEqual(self.store.get("architecture.api")["revision"], 1)

    def test_restore_is_monotonic_and_requires_review(self):
        self.store.put("requirements.login", "Original")
        self.store.put("requirements.login", "Updated", expected_revision=1)
        old = self.store.inspect_revision("requirements.login", 1)
        self.assertTrue(old["historical"])
        self.assertEqual(old["text"], "Original")
        with self.assertRaisesRegex(Blocked, "Explicit"):
            self.store.restore("requirements.login", revision=1, expected_revision=2)
        with self.assertRaisesRegex(Blocked, "revision changed"):
            self.store.get("requirements.login", revision=1)
        result = self.store.restore("requirements.login", revision=1,
                                    expected_revision=2, confirmed_review=True)
        self.assertEqual(result["revision"], 3)
        self.assertEqual(self.store.get("requirements.login")["text"], "Original")
        self.assertEqual([r["revision"] for r in self.store.history("requirements.login")["items"]],
                         [3, 2, 1])
        with self.assertRaisesRegex(Blocked, "revision conflict"):
            self.store.restore("requirements.login", revision=1,
                               expected_revision=2, confirmed_review=True)

    def test_restore_source_requires_original_fingerprints(self):
        self.store.put("architecture.api", "Original", sources=["api.py"])
        self.store.put("architecture.api", "Updated", sources=["api.py"], expected_revision=1)
        (self.root / "api.py").write_text("value = 2\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Changed")
        self.assertEqual(self.store.inspect_revision("architecture.api", 1)["text"], "Original")
        with self.assertRaisesRegex(Blocked, "Historical source evidence is stale"):
            self.store.restore("architecture.api", revision=1, expected_revision=2,
                               confirmed_review=True)
        (self.root / "api.py").write_text("value = 1\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-m", "Restore source")
        self.assertEqual(self.store.restore("architecture.api", revision=1,
                         expected_revision=2, confirmed_review=True)["revision"], 3)
        self.assertEqual(self.store.get("architecture.api")["kind"], "source-bound")

    def test_missing_history_never_creates_revision(self):
        self.store.put("facts.api", "Current")
        with self.assertRaisesRegex(Blocked, "unavailable"):
            self.store.inspect_revision("facts.api", 99)
        self.assertEqual(self.store.get("facts.api")["revision"], 1)
