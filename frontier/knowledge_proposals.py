"""Reviewed source-fact proposals, isolated from active project knowledge."""
import json
import re
from uuid import uuid4

from .config import Blocked
from .knowledge import KnowledgeStore


class KnowledgeProposals:
    def __init__(self, root):
        self.store = KnowledgeStore(root)

    @staticmethod
    def _table(db):
        db.execute("""CREATE TABLE IF NOT EXISTS knowledge_proposals (
            id TEXT PRIMARY KEY, target TEXT NOT NULL, expected INTEGER NOT NULL,
            body TEXT NOT NULL, dependencies TEXT NOT NULL, status TEXT NOT NULL,
            promoted_revision INTEGER)""")

    @staticmethod
    def _advisory(key, previous):
        if not key.startswith(("architecture.", "facts.")):
            raise Blocked("Proposals may only target advisory architecture.* or facts.* IDs")
        if previous and not json.loads(previous[2]):
            raise Blocked("Proposals cannot replace declared operator knowledge")

    def propose(self, key, body, *, sources, expected_revision=0):
        self.store._key(key)
        self.store._validate(body, expected_revision)
        dependencies = self.store._capture(sources)
        if not dependencies:
            raise Blocked("Proposals require tracked source evidence")
        proposal = uuid4().hex
        with self.store._connect() as db:
            self._table(db)
            db.execute("BEGIN IMMEDIATE")
            previous = self.store._current(db, key, expected_revision)
            self._advisory(key, previous)
            if self.store._capture(sources) != dependencies:
                raise Blocked("Proposal sources changed before recording")
            db.execute("INSERT INTO knowledge_proposals VALUES (?, ?, ?, ?, ?, 'pending', NULL)",
                       (proposal, key, expected_revision, body, json.dumps(dependencies, sort_keys=True)))
        return {"id": proposal, "target": key, "status": "pending"}

    @staticmethod
    def _get(db, proposal):
        if not isinstance(proposal, str) or not re.fullmatch(r"[0-9a-f]{32}", proposal):
            raise Blocked("Invalid proposal ID")
        row = db.execute("SELECT * FROM knowledge_proposals WHERE id=?", (proposal,)).fetchone()
        if row is None:
            raise Blocked("Unknown knowledge proposal")
        return row

    def get(self, proposal):
        with self.store._connect() as db:
            self._table(db)
            key, target, expected, body, deps, state, revision = self._get(db, proposal)
        return {"id": key, "target": target, "expected_revision": expected,
                "text": body, "sources": list(json.loads(deps)), "status": state,
                "promoted_revision": revision}

    def decide(self, proposal, *, approve, confirmed_review=False):
        """Trusted operator/supervisor only. Approval is not model output."""
        if type(approve) is not bool or confirmed_review is not True:
            raise Blocked("Explicit reviewed proposal decision required")
        with self.store._connect() as db:
            self._table(db)
            db.execute("BEGIN IMMEDIATE")
            key, target, expected, body, raw, state, _ = self._get(db, proposal)
            if state != "pending":
                raise Blocked("Proposal already decided")
            revision = None
            if approve:
                previous = self.store._current(db, target, expected)
                self._advisory(target, previous)
                dependencies = json.loads(raw)
                if not dependencies or self.store._capture(list(dependencies)) != dependencies:
                    raise Blocked("Proposal source evidence is stale")
                revision = self.store._write(db, target, body, dependencies, expected)["revision"]
            state = "promoted" if approve else "rejected"
            db.execute("UPDATE knowledge_proposals SET status=?, promoted_revision=? WHERE id=?",
                       (state, revision, key))
            return {"id": key, "target": target, "status": state, "promoted_revision": revision}

    def list(self, *, after="", limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise Blocked("Proposal list limit must be 1–100")
        if not isinstance(after, str) or (after and not re.fullmatch(r"[0-9a-f]{32}", after)):
            raise Blocked("Invalid proposal cursor")
        with self.store._connect() as db:
            self._table(db)
            rows = db.execute("""SELECT id, target, expected, status, promoted_revision
                FROM knowledge_proposals WHERE id>? ORDER BY id LIMIT ?""",
                (after, limit + 1)).fetchall()
        items = [dict(id=key, target=target, expected_revision=expected, status=state,
                      promoted_revision=revision) for key, target, expected, state, revision in rows[:limit]]
        return {"items": items, "next_after": items[-1]["id"] if len(rows) > limit else None}
