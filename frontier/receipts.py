"""Durable local review receipts; never treat unintegrated code as completed work."""
from dataclasses import asdict
import json
from pathlib import Path
import time

from .agents import AgentRegistry
from .assignment_context import DEFAULT_CONTEXT_BYTES
from .config import Blocked
from .dispatch import revalidate
from .engine import check_scope, verify
from .knowledge import shared_state_dir
from .providers import read_json
from .repository import digest, exclusive_run, file_digest, state_dir


def record_local_review(root, prepared, report_path, settings, *, required=None,
                        max_bytes=DEFAULT_CONTEXT_BYTES):
    """Record verified local evidence under its exact lease and task revision.

    Called by a trusted supervisor with its own settings and prepared assignment.
    The receipt is intentionally not a completion signal: integration must verify
    the reviewed changes on the target branch before unlocking dependencies.
    """
    root = root.resolve()
    report_path = Path(report_path).absolute()
    registry = AgentRegistry(shared_state_dir(root))
    lease_hash = digest(prepared.token.encode("ascii"))
    packet = json.loads(prepared.context)
    expected_settings = json.loads(json.dumps(asdict(settings)))
    with exclusive_run(state_dir(root)):
        revalidate(root, prepared, required=required, max_bytes=max_bytes)
        if report_path.is_symlink() or not report_path.is_file():
            raise Blocked("Missing assignment report")
        before = file_digest(report_path)
        if not verify(root, report_path):
            raise Blocked("Assignment review evidence is not valid")
        report = read_json(report_path)
        request_path = report_path.parent / "request.json"
        request = read_json(request_path)
        if (report.get("mode") != "persistent_assignment"
                or request.get("assignment") != packet
                or request.get("assignment_lease_sha256") != lease_hash
                or request.get("settings") != expected_settings
                or request.get("task") != packet["task"]["objective"]
                or packet["agent"] != prepared.agent
                or packet["task"]["id"] != prepared.task
                or packet["task"]["revision"] != prepared.revision):
            raise Blocked("Report does not match the trusted assignment and settings")
        check_scope(root, report["base"], packet["task"]["scope"])
        revalidate(root, prepared, required=required, max_bytes=max_bytes)
        receipt = {"status": "reviewed_pending_integration", "agent": prepared.agent,
                   "task": prepared.task, "revision": prepared.revision,
                   "lease_sha256": lease_hash, "base": report["base"],
                   "snapshot": report["snapshot"], "report_sha256": before,
                   "report_path": str(report_path.resolve())}
        body = json.dumps(receipt, sort_keys=True, separators=(",", ":"))
        with registry._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS local_reviews (
                lease_sha256 TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            row = registry._owned(db, prepared.agent, prepared.token)
            if (row["expires"] <= time.time() or row["task"] != prepared.task
                    or row["revision"] != prepared.revision):
                raise Blocked("Assignment no longer owns the reviewed task")
            registry._check_revision(db, prepared.task, prepared.revision)
            if (file_digest(report_path) != before
                    or file_digest(request_path) != report["request_sha256"]
                    or not verify(root, report_path)):
                raise Blocked("Review evidence changed before receipt recording")
            previous = db.execute("SELECT body FROM local_reviews WHERE lease_sha256=?",
                                  (lease_hash,)).fetchone()
            if previous is not None:
                if previous["body"] != body:
                    raise Blocked("Conflicting review receipt for assignment")
            else:
                db.execute("INSERT INTO local_reviews VALUES (?, ?)", (lease_hash, body))
        return receipt


def local_review(root, lease_sha256):
    """Retrieve a historical receipt; does not establish current validity."""
    if (not isinstance(lease_sha256, str) or len(lease_sha256) != 64
            or any(c not in "0123456789abcdef" for c in lease_sha256)):
        raise Blocked("Invalid review receipt identifier")
    registry = AgentRegistry(shared_state_dir(root))
    with registry._connect() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS local_reviews (
            lease_sha256 TEXT PRIMARY KEY, body TEXT NOT NULL)""")
        row = db.execute("SELECT body FROM local_reviews WHERE lease_sha256=?",
                         (lease_sha256,)).fetchone()
    if row is None:
        raise Blocked("Unknown local review receipt")
    return json.loads(row["body"])
