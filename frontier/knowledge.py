"""Shared, revisioned project knowledge. No model calls or implicit promotion."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3

from .config import Blocked
from .context import fingerprints
from .repository import check_index_visibility, git, head, status

MAX_TEXT_BYTES = 8192
KEY = re.compile(r"[a-z][a-z0-9._-]{0,95}")


def shared_state_dir(root: Path) -> Path:
    common = Path(os.fsdecode(git(root, "rev-parse", "--path-format=absolute",
                                 "--git-common-dir").rstrip()))
    state = common / "frontier-orchestrator"
    state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink():
        raise Blocked("Shared Git state must not be a symlink")
    return state


class KnowledgeStore:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.path = shared_state_dir(self.root) / "knowledge.sqlite3"

    @contextmanager
    def _connect(self):
        if self.path.is_symlink():
            raise Blocked("Knowledge database must not be a symlink")
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS knowledge (
                    id TEXT PRIMARY KEY, revision INTEGER NOT NULL,
                    body TEXT NOT NULL, dependencies TEXT NOT NULL)""")
                yield db
        except sqlite3.Error as exc:
            raise Blocked(f"Knowledge database operation failed: {exc}") from exc

    @staticmethod
    def _key(key):
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise Blocked("Invalid knowledge ID")

    def _sources(self, sources):
        check_index_visibility(self.root)
        base = head(self.root)
        result = fingerprints(self.root, base, sources)
        if result is None or head(self.root) != base:
            raise Blocked("Knowledge sources must be bounded tracked regular files")
        return result

    @staticmethod
    def _validate(body, expected_revision):
        if not isinstance(body, str) or not body.strip() or len(body.encode("utf-8")) > MAX_TEXT_BYTES:
            raise Blocked("Knowledge text must be nonempty and at most 8192 UTF-8 bytes")
        if type(expected_revision) is not int or not 0 <= expected_revision < 2**63 - 1:
            raise Blocked("Invalid expected revision")

    def _capture(self, sources):
        if not sources:
            return {}
        if status(self.root):
            raise Blocked("Source-bound knowledge requires a clean worktree")
        base = head(self.root)
        dependencies = self._sources(sources)
        if status(self.root) or head(self.root) != base:
            raise Blocked("Worktree changed while capturing knowledge")
        return dependencies

    @staticmethod
    def _current(db, key, expected_revision):
        row = db.execute("SELECT revision, body, dependencies FROM knowledge WHERE id=?", (key,)).fetchone()
        current = row[0] if row else 0
        if current != expected_revision:
            raise Blocked(f"Knowledge revision conflict: expected {expected_revision}, found {current}")
        return row

    @staticmethod
    def _history_table(db):
        db.execute("""CREATE TABLE IF NOT EXISTS knowledge_history (
            id TEXT NOT NULL, revision INTEGER NOT NULL, body TEXT NOT NULL,
            dependencies TEXT NOT NULL, PRIMARY KEY(id, revision))""")

    @staticmethod
    def _historical(db, key, revision):
        KnowledgeStore._history_table(db)
        row = db.execute("""SELECT body, dependencies FROM knowledge_history
            WHERE id=? AND revision=? UNION SELECT body, dependencies FROM knowledge
            WHERE id=? AND revision=?""", (key, revision, key, revision)).fetchall()
        if len(row) != 1:
            raise Blocked("Historical revision unavailable or inconsistent")
        return row[0]

    @staticmethod
    def _write(db, key, body, dependencies, expected_revision):
        previous = KnowledgeStore._current(db, key, expected_revision)
        KnowledgeStore._history_table(db)
        if previous:
            db.execute("INSERT OR IGNORE INTO knowledge_history VALUES (?, ?, ?, ?)",
                       (key, *previous))
        revision = expected_revision + 1
        raw = json.dumps(dependencies, sort_keys=True)
        db.execute("""INSERT INTO knowledge VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,
            body=excluded.body, dependencies=excluded.dependencies""",
            (key, revision, body, raw))
        db.execute("INSERT INTO knowledge_history VALUES (?, ?, ?, ?)",
                   (key, revision, body, raw))
        return {"id": key, "revision": revision, "kind": "source-bound" if dependencies else "declared"}

    def put(self, key, body, *, sources=(), expected_revision=0):
        self._key(key)
        self._validate(body, expected_revision)
        dependencies = self._capture(sources)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if dependencies and self._capture(sources) != dependencies:
                raise Blocked("Knowledge sources changed before write")
            return self._write(db, key, body, dependencies, expected_revision)

    def history(self, key, *, before=None, limit=20):
        """Historical metadata only; historical content is never active context."""
        self._key(key)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise Blocked("History limit must be 1–100")
        if before is not None and (type(before) is not int or not 1 <= before <= 2**63 - 1):
            raise Blocked("Invalid history cursor")
        with self._connect() as db:
            self._history_table(db)
            rows = db.execute("""SELECT revision, length(CAST(body AS BLOB)), dependencies != '{}'
                FROM (SELECT revision, body, dependencies FROM knowledge_history WHERE id=?
                      UNION SELECT revision, body, dependencies FROM knowledge WHERE id=?)
                WHERE (? IS NULL OR revision < ?) ORDER BY revision DESC LIMIT ?""",
                (key, key, before, before, limit + 1)).fetchall()
        items = [{"revision": rev, "bytes": size, "kind": "source-bound" if bound else "declared"}
                 for rev, size, bound in rows[:limit]]
        return {"id": key, "items": items, "next_before": items[-1]["revision"] if len(rows) > limit else None}

    def inspect_revision(self, key, revision):
        """Return one archived revision, explicitly labeled non-active."""
        self._key(key)
        if type(revision) is not int or not 1 <= revision <= 2**63 - 1:
            raise Blocked("Invalid historical revision")
        with self._connect() as db:
            body, raw = self._historical(db, key, revision)
        return {"id": key, "revision": revision, "text": body,
                "sources": list(json.loads(raw)), "historical": True}

    def baseline(self, key, revision):
        """A pinned historical source fact, never a current requirement."""
        record = self.inspect_revision(key, revision)
        if not key.startswith(("architecture.", "facts.")) or not record["sources"]:
            raise Blocked("Historical assignment context requires advisory source-bound knowledge")
        return record

    def restore(self, key, *, revision, expected_revision, confirmed_review=False):
        """Republish reviewed historical content as a fresh revision, never rewind."""
        self._key(key)
        if confirmed_review is not True:
            raise Blocked("Explicit historical review required")
        if (type(revision) is not int or type(expected_revision) is not int
                or not 1 <= revision < expected_revision < 2**63 - 1):
            raise Blocked("Restore requires an older revision and current expected revision")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._current(db, key, expected_revision)
            body, raw = self._historical(db, key, revision)
            self._validate(body, expected_revision)
            dependencies = json.loads(raw)
            if dependencies and self._capture(list(dependencies)) != dependencies:
                raise Blocked("Historical source evidence is stale; review a new proposal")
            return self._write(db, key, body, dependencies, expected_revision)

    def get(self, key, *, revision=None):
        self._key(key)
        if revision is not None and (type(revision) is not int or revision < 1):
            raise Blocked("Invalid requested revision")
        with self._connect() as db:
            row = db.execute("SELECT revision, body, dependencies FROM knowledge WHERE id=?", (key,)).fetchone()
        if row is None:
            raise Blocked(f"Unknown knowledge ID: {key}")
        current, body, raw = row
        if revision is not None and current != revision:
            raise Blocked(f"Knowledge revision changed: {key}")
        dependencies = json.loads(raw)
        if dependencies and self._sources(list(dependencies)) != dependencies:
            raise Blocked(f"Stale knowledge: {key}; revalidate before use")
        return {"id": key, "revision": current, "text": body, "sources": list(dependencies),
                "kind": "source-bound" if dependencies else "declared"}

    def list(self, *, prefix="", limit=20, after=""):
        if prefix:
            self._key(prefix)
        if after:
            self._key(after)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise Blocked("Knowledge list limit must be 1–100")
        with self._connect() as db:
            rows = db.execute("""SELECT id, revision, length(CAST(body AS BLOB)), dependencies != '{}'
                FROM knowledge WHERE substr(id, 1, length(?))=? AND id>?
                ORDER BY id LIMIT ?""", (prefix, prefix, after, limit + 1)).fetchall()
        items = [{"id": key, "revision": rev, "bytes": size,
                  "kind": "source-bound" if bound else "declared"}
                 for key, rev, size, bound in rows[:limit]]
        return {"items": items, "next_after": items[-1]["id"] if len(rows) > limit else None}
