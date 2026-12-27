"""Durable local review receipts; never treat unintegrated code as completed work."""
from dataclasses import asdict
import json
from pathlib import Path
from uuid import uuid4
import time

from .agents import AgentRegistry
from .assignment_context import DEFAULT_CONTEXT_BYTES
from .config import Blocked
from .completion import record_completed
from .plan_store import PlanStore
from .dispatch import revalidate
from .engine import check_protected, check_scope, verify, verify_review_manifest
from .knowledge import shared_state_dir
from .providers import read_json
from .repository import digest, evidence, exclusive_run, file_digest, git, head, reviewed_tree, state_dir, status
from .tools import run_command
from .usage import report_coverage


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
        tree = reviewed_tree(root, report["base"])
        receipt = {"status": "reviewed_pending_integration", "agent": prepared.agent,
                   "task": prepared.task, "revision": prepared.revision,
                   "lease_sha256": lease_hash, "base": report["base"],
                   "snapshot": report["snapshot"], "tree": tree, "report_sha256": before,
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


def validate_integration(root, prepared, settings, *, target_branch,
                         confirmed_stopped=False, required=None,
                         max_bytes=DEFAULT_CONTEXT_BYTES, _complete=False):
    """Record exact linear integration evidence; completion uses the trusted wrapper.

    The supervisor performs the commit outside this function. Only a clean
    direct-child commit on the named local branch is supported here. Concurrent
    integration and dependency unlocking require a separate acceptance step.
    """
    if confirmed_stopped is not True:
        raise Blocked("Confirm the assigned process has stopped before integration")
    if not settings.gates:
        raise Blocked("Integration requires at least one configured gate")
    if not isinstance(target_branch, str) or not target_branch or target_branch.startswith("-"):
        raise Blocked("Invalid integration target branch")
    root = root.resolve()
    registry = AgentRegistry(shared_state_dir(root))
    lease_hash = digest(prepared.token.encode("ascii"))
    state = state_dir(root)
    with exclusive_run(state):
        receipt = local_review(root, lease_hash)
        if (receipt["agent"] != prepared.agent or receipt["task"] != prepared.task
                or receipt["revision"] != prepared.revision or not receipt.get("tree")):
            raise Blocked("Local review does not match the active assignment")
        report_path = Path(receipt["report_path"])
        if file_digest(report_path) != receipt["report_sha256"] or not verify_review_manifest(root, report_path):
            raise Blocked("Local review report or evidence changed")
        report = read_json(report_path)
        request_path = report_path.parent / "request.json"
        if file_digest(request_path) != report["request_sha256"]:
            raise Blocked("Original assignment request changed")
        request = read_json(request_path)
        if (request.get("settings") != json.loads(json.dumps(asdict(settings)))
                or request.get("assignment") != json.loads(prepared.context)
                or request.get("assignment_lease_sha256") != lease_hash):
            raise Blocked("Integration settings or assignment changed")

        def check_target():
            if git(root, "symbolic-ref", "HEAD").decode().strip() != "refs/heads/" + target_branch:
                raise Blocked("Integration must use the named local target branch")
            if status(root):
                raise Blocked("Integration requires a clean worktree")
            commit = head(root)
            parents = git(root, "rev-list", "--parents", "-n", "1", commit).decode().split()
            if parents != [commit, receipt["base"]]:
                raise Blocked("Integration must be a direct child of the reviewed base")
            if git(root, "rev-parse", "HEAD^{tree}").decode().strip() != receipt["tree"]:
                raise Blocked("Integrated tree differs from reviewed tree")
            check_protected(settings.protected_files)
            return commit, evidence(root, commit, settings.max_evidence_bytes)[0]

        revalidate(root, prepared, required=required, max_bytes=max_bytes)
        commit, snapshot = check_target()
        logs = state / ("integration-" + uuid4().hex)
        logs.mkdir(mode=0o700)
        gates = []
        for i, argv in enumerate(settings.gates):
            result = run_command(list(argv), root, logs, f"gate-{i}", settings.timeout)
            gates.append({"argv": list(argv), "code": result.code,
                          "stdout": str(result.stdout), "stderr": str(result.stderr),
                          "stdout_sha256": file_digest(result.stdout),
                          "stderr_sha256": file_digest(result.stderr)})
            if result.code != 0:
                raise Blocked(f"Integration gate {i} failed; logs: {logs}")
            if check_target() != (commit, snapshot):
                raise Blocked("Integration source changed during gates")
        revalidate(root, prepared, required=required, max_bytes=max_bytes)
        integrated = {"status": "integration_verified_pending_completion",
                      "task": prepared.task, "revision": prepared.revision,
                      "agent": prepared.agent, "lease_sha256": lease_hash,
                      "branch": target_branch, "commit": commit,
                      "tree": receipt["tree"], "review_report_sha256": receipt["report_sha256"],
                      "usage_runs": [str(report_path.parent.resolve())],
                      "usage_coverage": {str(report_path.parent.resolve()): report_coverage(report)},
                      "gates": gates}
        body = json.dumps(integrated, sort_keys=True, separators=(",", ":"))
        with registry._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS integrated_reviews (
                lease_sha256 TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            db.execute("BEGIN IMMEDIATE")
            row = registry._owned(db, prepared.agent, prepared.token)
            if (row["expires"] <= time.time() or row["task"] != prepared.task
                    or row["revision"] != prepared.revision):
                raise Blocked("Assignment no longer owns the integrated task")
            registry._check_revision(db, prepared.task, prepared.revision)
            if check_target() != (commit, snapshot):
                raise Blocked("Integration source changed before recording")
            if (file_digest(report_path) != receipt["report_sha256"]
                    or not verify_review_manifest(root, report_path)
                    or file_digest(request_path) != report["request_sha256"]
                    or any(file_digest(Path(g["stdout"])) != g["stdout_sha256"]
                           or file_digest(Path(g["stderr"])) != g["stderr_sha256"] for g in gates)):
                raise Blocked("Integration evidence changed before recording")
            db.execute("""INSERT INTO integrated_reviews VALUES (?, ?)
                ON CONFLICT(lease_sha256) DO UPDATE SET body=excluded.body""", (lease_hash, body))
            if _complete:
                return record_completed(db, root, PlanStore._read(db), integrated,
                                        prepared, settings, required)
        return integrated


def complete_integration(root, prepared, settings, *, target_branch,
                         confirmed_stopped=False, required=None,
                         max_bytes=DEFAULT_CONTEXT_BYTES):
    """Rerun integration gates and atomically record completion and release."""
    return validate_integration(root, prepared, settings, target_branch=target_branch,
                                confirmed_stopped=confirmed_stopped, required=required,
                                max_bytes=max_bytes, _complete=True)
