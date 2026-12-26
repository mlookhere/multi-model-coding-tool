"""Bounded, advisory project memory tied to unchanged tracked dependencies."""
import json
import os
from pathlib import Path, PurePosixPath
import re
import tempfile

from .config import Blocked
from .repository import file_digest, git

MAX_RECORDS = 32
MAX_CACHE_BYTES = 128_000
MAX_HINT_BYTES = 3_000
MAX_DEPENDENCIES = 8
MAX_NOTES_BYTES = 800


def words(text):
    return set(re.findall(r"[a-z0-9]{4,}", text.lower())) - {
        "update", "implement", "change", "code", "project", "file", "files",
        "make", "with", "from", "this", "that", "should", "using", "existing",
        "feature", "task", "test", "tests", "fixes", "needs",
    }


def safe_path(name):
    if not isinstance(name, str) or not name or len(name) > 240 or "\\" in name or "\0" in name:
        return False
    path = PurePosixPath(name)
    return (not path.is_absolute() and path.as_posix() == name
            and all(p not in (".", "..", ".git") and ":" not in p for p in path.parts))


def fingerprints(root, base, paths):
    """Use Git to prove membership; hash only declared small regular files."""
    if not 0 < len(paths) <= MAX_DEPENDENCIES or not all(map(safe_path, paths)):
        return None
    names = sorted(set(paths))
    data = git(root, "--literal-pathspecs", "ls-tree", "-r", "-z", base, "--", *names)
    entries = {}
    for entry in data.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        path = name.decode("utf-8")
        if path in names and mode in ("100644", "100755") and kind == "blob":
            entries[path] = oid
    if set(entries) != set(names):
        return None
    root = root.resolve()
    result = {}
    for name in names:
        path = root / name
        if (path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root)
                or path.stat().st_size > 2_000_000):
            return None
        result[name] = [entries[name], file_digest(path)]
    return result


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def valid_record(record):
    if not isinstance(record, dict) or set(record) != {"terms", "notes", "dependencies"}:
        return False
    terms, notes, deps = record["terms"], record["notes"], record["dependencies"]
    return (
        isinstance(terms, list) and 0 < len(terms) <= 64
        and all(isinstance(t, str) and re.fullmatch(r"[a-z0-9]{4,80}", t) for t in terms)
        and isinstance(notes, list) and 0 < len(notes) <= 4
        and all(isinstance(n, str) and n.strip() for n in notes)
        and len(encoded(notes)) <= MAX_NOTES_BYTES
        and isinstance(deps, dict) and 0 < len(deps) <= MAX_DEPENDENCIES
        and all(safe_path(p) and isinstance(v, list) and len(v) == 2
                and all(isinstance(h, str) and re.fullmatch(r"[0-9a-f]{40,64}", h) for h in v)
                for p, v in deps.items())
    )


class ProjectContext:
    def __init__(self, root: Path, state: Path):
        self.root = root.resolve()
        self.path = state / "context-index.json"

    def records(self):
        try:
            if self.path.stat().st_size > MAX_CACHE_BYTES:
                return []
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, list):
                return []
            return [r for r in value[:MAX_RECORDS] if valid_record(r)]
        except (OSError, ValueError, UnicodeError):
            return []

    def hints(self, base, task):
        terms = words(task)
        candidates = []
        for record in self.records():
            overlap = terms.intersection(record["terms"])
            path_terms = words(" ".join(record["dependencies"]))
            if len(overlap) >= 2 or overlap.intersection(path_terms):
                candidates.append((len(overlap), record))
        selected = []
        for _, record in sorted(candidates, key=lambda item: item[0], reverse=True):
            if len(selected) == 3:
                break
            try:
                current = fingerprints(self.root, base, list(record["dependencies"]))
            except (Blocked, OSError, ValueError, UnicodeError):
                continue
            if current != record["dependencies"]:
                continue
            hint = {"files": list(current), "notes": record["notes"]}
            if len(encoded(selected + [hint])) <= MAX_HINT_BYTES:
                selected.append(hint)
        return selected

    def capture(self, base, task, plan):
        """Snapshot only planner-declared facts with concrete tracked dependencies."""
        paths, notes = plan["context_files"], plan["context_notes"]
        if not paths or not notes or len(notes) > 4 or len(encoded(notes)) > MAX_NOTES_BYTES:
            return None
        terms = sorted(t for t in words(task + " " + " ".join(paths)) if len(t) <= 80)[:64]
        if not terms:
            return None
        try:
            deps = fingerprints(self.root, base, paths)
        except (Blocked, OSError, ValueError, UnicodeError):
            return None
        record = {"terms": terms, "notes": notes, "dependencies": deps}
        return record if valid_record(record) else None

    def store_if_unchanged(self, base, record):
        """Never store a blocked run or a fact whose declared inputs were modified."""
        if not record:
            return False
        temp = None
        try:
            if fingerprints(self.root, base, list(record["dependencies"])) != record["dependencies"]:
                return False
            records = [record] + [r for r in self.records() if r != record]
            records = records[:MAX_RECORDS]
            while len(encoded(records)) > MAX_CACHE_BYTES:
                records.pop()
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                temp = Path(stream.name)
                stream.write(encoded(records))
            os.replace(temp, self.path)
            return True
        except (Blocked, OSError, ValueError, UnicodeError):
            return False
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
