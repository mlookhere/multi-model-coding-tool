"""Construct an exact combined candidate without touching the target index/ref."""
from dataclasses import asdict
import json
import os
from pathlib import Path
import tempfile
import time
from unicodedata import normalize
from uuid import uuid4

from .agents import AgentRegistry
from .completion import read_verified, record_completed, settings_digest, target_head
from .config import Blocked
from .context import encoded, safe_path
from .dispatch import PreparedAssignment, revalidate
from .engine import Engine, check_protected, gate_context, gate_logs_valid, payload, verify, write_json
from .knowledge import shared_state_dir
from .parallel import overlaps
from .plan_store import PlanStore
from .providers import REVIEW, read_json
from .receipts import local_review, record_local_review
from .repository import digest, evidence, exclusive_run, file_digest, git, head, root_of, state_dir
from .supervisor import supervisor_state
from .task_graph import ready_tasks
from .tools import run_command
from .usage import UsageLedger, report_coverage
from .worktrees import _table


def _changes(root, base, tree):
    raw = git(root, "diff", "--raw", "--no-abbrev", "--no-renames", "-z", base, tree, "--")
    if not raw:
        return {}
    fields = raw.rstrip(b"\0").split(b"\0")
    if len(fields) % 2:
        raise Blocked("Malformed Git tree changes")
    changes = {}
    for meta, name in zip(fields[::2], fields[1::2]):
        path = os.fsdecode(name)
        modes = meta.split()[:2]
        if (not safe_path(path) or path == "." or len(modes) != 2
                or modes[0].lstrip(b":") not in (b"000000", b"100644", b"100755")
                or modes[1] not in (b"000000", b"100644", b"100755")):
            raise Blocked("Unsupported combined change path or file mode")
        changes[path] = meta
    return changes


def _stage_wave_tree(root, base, tree):
    """Populate a clean index without clobbering ignored local files.

    Git's clean status excludes ignored files, and even a two-tree read-tree
    may overwrite them. Check all untracked paths without ignore filtering,
    conservatively matching case and Unicode aliases and ancestor paths.
    As with other integration checks, external writers must be stopped.
    """
    changed = [normalize("NFC", path) for path in _changes(root, base, tree)]
    untracked = git(root, "ls-files", "--others", "-z").split(b"\0")
    for name in untracked:
        if not name:
            continue
        path = normalize("NFC", os.fsdecode(name).rstrip("/"))
        if any(overlaps(path, candidate) for candidate in changed):
            raise Blocked("Combined tree conflicts with an untracked or ignored local path: " + path)
    # Unlike --reset, this also asks Git to check tracked/index conflicts.
    git(root, "read-tree", "-m", "-u", base, tree)


def combine_trees(root, base, candidates, *, max_bytes):
    """Compose only disjoint reviewed tree changes, then verify the exact union.

    Each candidate is a (tree, declared_scope) pair; no provider output is
    trusted as a tree identifier by the supervisor. No checkout or ref update.
    """
    if not 1 <= len(candidates) <= 16:
        raise Blocked("Combined candidate count must be 1–16")
    expected = {}
    with tempfile.TemporaryDirectory(dir=state_dir(root)) as temp:
        index = Path(temp) / "index"
        git(root, "read-tree", base, index=index)
        tree = git(root, "write-tree", index=index).decode().strip()
        for candidate, scope in candidates:
            changes = _changes(root, base, candidate)
            for path in changes:
                if not any(path == p or path.startswith(p + "/") for p in scope):
                    raise Blocked("Combined change outside assignment scope")
                if any(overlaps(path, other) for other in expected):
                    raise Blocked("Conflicting actual changes in reviewed wave")
            expected.update(changes)
            # Index-only merging must not consult the unchanged target worktree.
            git(root, "read-tree", "-i", "-m", base, tree, candidate, index=index)
            tree = git(root, "write-tree", index=index).decode().strip()
        if _changes(root, base, tree) != expected:
            raise Blocked("Combined tree differs from exact reviewed change union")
    patch = git(root, "diff", "--binary", "--no-ext-diff", "--no-textconv",
                "--no-renames", base, tree, "--")
    if len(patch) > max_bytes or b"GIT binary patch" in patch:
        raise Blocked("Combined evidence too large or binary; split wave")
    try:
        patch.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Blocked("Combined evidence is not UTF-8") from exc
    return tree


def _check_wave_origin(db, token, branch, base):
    """Require the original reservation, not merely a checkout at the same commit."""
    origin = db.execute("SELECT branch, base FROM wave_reservations WHERE token=?", (token,)).fetchone()
    if (origin is None or origin["branch"] != branch or origin["base"] != base
            or db.execute("SELECT 1 FROM sequential_reservations WHERE token=?", (token,)).fetchone()):
        raise Blocked("Wave reservation origin does not match the integration target")


def _members(registry, root, branch, settings, required, *, staged_tree=None):
    with registry._connect() as db:
        _table(db)
        registry._wave_table(db)
        registry._sequential_table(db)
        db.execute("BEGIN IMMEDIATE")
        plan = PlanStore._read(db)
        ready = set(ready_tasks(plan, read_verified(db, root, plan, branch, settings, required,
                                                   staged_tree=staged_tree)))
        rows = [dict(row) for row in db.execute("""SELECT a.*, w.path, w.base,
            w.status AS worktree_status FROM assignments a LEFT JOIN assignment_worktrees w
            ON a.token=w.token AND a.agent=w.agent AND a.task=w.task AND a.revision=w.revision
            ORDER BY a.task""")]
        if not 1 <= len(rows) <= 16 or any(
                row["worktree_status"] != "reviewed_pending_integration"
                or row["task"] not in ready for row in rows):
            raise Blocked("Entire reserved wave must be reviewed and dependency-ready")
        for row in rows:
            _check_wave_origin(db, row["token"], branch, row["base"])
            registry._check_revision(db, row["task"], row["revision"])
        return rows


def assemble_wave(root, settings, *, target_branch, required=None, confirmed_stopped=False):
    """Reconstruct the whole reviewed wave from durable records, not caller claims.

    The returned tree is a candidate only. Combined review, gates and an
    integration transaction must still authorize any task completion.
    """
    if confirmed_stopped is not True:
        raise Blocked("Confirm all wave processes have stopped before assembly")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with exclusive_run(supervisor_state(shared)):
        candidate, _ = _assemble(root, registry, shared, settings, target_branch, required)
        return candidate


def _assemble(root, registry, shared, settings, target_branch, required, *, recovery_base=None,
              staged_tree=None):
    target = target_head(root, target_branch, staged_tree=staged_tree)
    base = recovery_base if recovery_base is not None else target
    check_protected(settings.protected_files)
    members = _members(registry, root, target_branch, settings, required, staged_tree=staged_tree)
    candidates, records = [], []
    for row in members:
        path = Path(row["path"])
        if (row["base"] != base or path.is_symlink() or root_of(path) != path.resolve()
                or shared_state_dir(path) != shared or head(path) != base
                or git(path, "branch", "--show-current").strip()):
            raise Blocked("Reviewed wave worktree or base changed")
        receipt = local_review(root, digest(row["token"].encode("ascii")))
        report_path = Path(receipt["report_path"])
        if file_digest(report_path) != receipt["report_sha256"] or not verify(path, report_path):
            raise Blocked("Reviewed wave evidence changed")
        request = read_json(report_path.parent / "request.json")
        if request["settings"] != json.loads(json.dumps(asdict(settings))):
            raise Blocked("Reviewed wave settings changed")
        prepared = PreparedAssignment(row["agent"], row["task"], row["revision"],
                                      row["token"], encoded(request["assignment"]).decode("utf-8"))
        # Idempotent recording checks the exact context, lease, reviewed
        # worktree, gate/review evidence and the original tree again.
        receipt = record_local_review(path, prepared, report_path, settings, required=required)
        scope = request["assignment"]["task"]["scope"]
        candidates.append((receipt["tree"], scope))
        records.append((path, prepared, receipt))
    tree = combine_trees(root, base, candidates, max_bytes=settings.max_evidence_bytes)
    for path, prepared, receipt in records:
        revalidate(path, prepared, required=required)
        report_path = Path(receipt["report_path"])
        if file_digest(report_path) != receipt["report_sha256"] or not verify(path, report_path):
            raise Blocked("Reviewed evidence changed during assembly")
    if (target_head(root, target_branch, staged_tree=staged_tree) != target
            or _members(registry, root, target_branch, settings, required, staged_tree=staged_tree) != members):
        raise Blocked("Target or wave membership changed during assembly")
    check_protected(settings.protected_files)
    return {"status": "combined_pending_review", "base": base, "tree": tree,
            "tasks": [{"task": p.task, "agent": p.agent, "revision": p.revision,
                       "review_report_sha256": r["report_sha256"], "tree": r["tree"]}
                      for _, p, r in records]}, records


def review_wave(root, settings, *, target_branch, required=None,
                confirmed_stopped=False, authorize_live=False, provider=None):
    """Review the exact combined candidate in a separate detached checkout.

    This does not change target refs, release assignments or mint completions.
    The persisted report and original member receipts are required for a later
    acceptance transaction. Trusted synchronous providers only.
    """
    if confirmed_stopped is not True or authorize_live is not True:
        raise Blocked("Combined review requires stopped confirmation and live usage authorization")
    if settings.max_tokens is not None:
        raise Blocked("Combined review requires cumulative wave budget support for finite budgets")
    if not settings.gates:
        raise Blocked("Combined review requires configured gates")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with exclusive_run(supervisor_state(shared)):
        UsageLedger(root).check_available(wave=True)
        candidate, records = _assemble(root, registry, shared, settings, target_branch, required)
        base, tree = candidate["base"], candidate["tree"]
        directory = shared / "wave-reviews"
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise Blocked("Unsafe combined review directory")
        run = directory / uuid4().hex
        run.mkdir(mode=0o700)
        checkout = run / "checkout"
        request = {"candidate": candidate, "branch": target_branch,
                   "settings_sha256": settings_digest(settings), "required": required or {},
                   "assignments": [json.loads(p.context) for _, p, _ in records]}
        request_path = run / "request.json"
        write_json(request_path, request)
        request_hash = file_digest(request_path)
        report = {**candidate, "status": "BLOCKED", "run": str(run),
                  "request_sha256": request_hash}
        engine = None
        try:
            git(root, "worktree", "add", "--detach", str(checkout), base)
            # Only the new detached checkout is populated, never the target.
            _stage_wave_tree(checkout, base, tree)
            snapshot, diff = evidence(checkout, base, settings.max_evidence_bytes)

            def guard():
                if (checkout.is_symlink() or root_of(checkout) != checkout.resolve()
                        or shared_state_dir(checkout) != shared
                        or head(checkout) != base or git(checkout, "branch", "--show-current").strip()
                        or git(checkout, "write-tree").decode().strip() != tree
                        or git(checkout, "diff", "--name-only", "-z")
                        or git(checkout, "ls-files", "--others", "--exclude-standard", "-z")
                        or evidence(checkout, base, settings.max_evidence_bytes)[0] != snapshot
                        or target_head(root, target_branch) != base
                        or file_digest(request_path) != request_hash):
                    raise Blocked("Combined candidate or target changed")
                check_protected(settings.protected_files)
                for _, prepared, _ in records:
                    # A current fact changed by another wave member must block.
                    revalidate(checkout, prepared, required=required)

            guard()
            engine = Engine(checkout, settings, provider)
            engine.logs = run
            engine.usage_mode = "wave"
            gates = engine._gates(base, snapshot, 0)
            report["gates"] = gates
            if not gate_logs_valid(run, gates, 0):
                raise Blocked("Combined gates failed or evidence is incomplete")
            gate_path = run / "gates-0.json"
            write_json(gate_path, gates)
            gate_hash = file_digest(gate_path)
            guard()
            review = engine._call("frontier", "combined-review",
                "Independent read-only combined integration review. Check every assignment's "
                "acceptance criteria against the combined code, cross-task interactions, "
                "regressions, contracts and meaningful gate coverage. Individual approvals "
                "do not establish combined correctness. Reject any unresolved finding.\n"
                + payload({"assignments": request["assignments"], "diff": diff,
                           "gates": gate_context(gates)}), REVIEW, True)
            review_path = run / "review-0.json"
            write_json(review_path, review)
            review_hash = file_digest(review_path)
            report["review"] = review
            if review != {"verdict": "APPROVED", "findings": []}:
                raise Blocked("Combined frontier review did not approve")
            guard()
            fresh, _ = _assemble(root, registry, shared, settings, target_branch, required)
            if (fresh != candidate or file_digest(gate_path) != gate_hash
                    or file_digest(review_path) != review_hash
                    or not gate_logs_valid(run, gates, 0)):
                raise Blocked("Combined review evidence changed")
            guard()
            report.update(status="combined_reviewed_pending_commit", review_id=run.name, snapshot=snapshot,
                          gate_manifest_sha256=gate_hash, review_sha256=review_hash)
        except (Blocked, OSError, ValueError) as exc:
            report["reason"] = str(exc)
        finally:
            report["usage"] = {"reported_total": engine.total if engine else 0,
                               "unknown_calls": engine.unknown if engine else 0,
                               "calls": engine.calls if engine else []}
            write_json(run / "result.json", report)
        if report["status"] == "combined_reviewed_pending_commit":
            with registry._connect() as db:
                _review_table(db)
                db.execute("INSERT INTO wave_reviews VALUES (?, ?)",
                           (run.name, file_digest(run / "result.json")))
        return report


def _review_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS wave_reviews (
        id TEXT PRIMARY KEY, report_sha256 TEXT NOT NULL)""")


def _approved_review(registry, shared, review_id, candidate, records, settings, branch, required):
    from uuid import UUID
    try:
        if UUID(hex=review_id).hex != review_id:
            raise ValueError()
    except (ValueError, TypeError, AttributeError) as exc:
        raise Blocked("Invalid combined review ID") from exc
    run = shared / "wave-reviews" / review_id
    if run.is_symlink() or run.parent.is_symlink():
        raise Blocked("Unsafe combined review path")
    with registry._connect() as db:
        _review_table(db)
        row = db.execute("SELECT report_sha256 FROM wave_reviews WHERE id=?", (review_id,)).fetchone()
    if row is None:
        raise Blocked("No trusted combined approval")
    report_path = run / "result.json"
    report = read_json(report_path)
    request = read_json(run / "request.json")
    expected = {"candidate": candidate, "branch": branch,
                "settings_sha256": settings_digest(settings), "required": required or {},
                "assignments": [json.loads(p.context) for _, p, _ in records]}
    if (report["status"] != "combined_reviewed_pending_commit" or request != expected
            or report["review"] != {"verdict": "APPROVED", "findings": []}
            or report["tree"] != candidate["tree"] or report["base"] != candidate["base"]
            or report["tasks"] != candidate["tasks"]
            or [g["argv"] for g in report["gates"]] != [list(g) for g in settings.gates]):
        raise Blocked("Combined approval does not match current wave")
    manifest = {"result.json": row[0], "request.json": report["request_sha256"],
                "gates-0.json": report["gate_manifest_sha256"], "review-0.json": report["review_sha256"]}
    def check():
        for name, sha in manifest.items():
            path = run / name
            if path.is_symlink() or file_digest(path) != sha:
                raise Blocked("Combined approval evidence changed")
        if not gate_logs_valid(run, report["gates"], 0):
            raise Blocked("Combined approval gate evidence changed")
        checkout = run / "checkout"
        if (checkout.is_symlink() or root_of(checkout) != checkout.resolve()
                or shared_state_dir(checkout) != shared
                or git(checkout, "branch", "--show-current").strip()
                or git(checkout, "write-tree").decode().strip() != candidate["tree"]
                or evidence(checkout, candidate["base"], settings.max_evidence_bytes)[0] != report["snapshot"]):
            raise Blocked("Combined reviewed checkout changed")
    check()
    evidence_manifest = dict(manifest)
    for gate in report["gates"]:
        for key in ("stdout", "stderr"):
            name = Path(gate[key]).name
            evidence_manifest[name] = gate[key + "_sha256"]
    return run, evidence_manifest, check


def accept_wave(root, settings, *, target_branch, review_id, required=None,
                confirmed_stopped=False, authorize_commits=False, _resume_commit=None,
                _resume_staged_base=None):
    """Commit a verified combined tree, rerun target gates, then complete all leases.

    Git and SQLite cannot form one atomic transaction. A failed post-commit
    check leaves the local commit and every reservation intact for recovery.
    Never reset, force-update or push the target.
    """
    if confirmed_stopped is not True or authorize_commits is not True:
        raise Blocked("Wave acceptance requires stopped confirmation and local commit authorization")
    if not settings.gates:
        raise Blocked("Wave acceptance requires configured gates")
    root = root.resolve()
    shared = shared_state_dir(root)
    registry = AgentRegistry(shared)
    with exclusive_run(supervisor_state(shared)), exclusive_run(state_dir(root)):
        recovery_base = None
        staged_tree = None
        if _resume_staged_base is not None:
            staged_tree = git(root, "write-tree").decode().strip()
            if target_head(root, target_branch, staged_tree=staged_tree) != _resume_staged_base:
                raise Blocked("Staged recovery target base changed")
        if _resume_commit is not None:
            commit = target_head(root, target_branch)
            if commit != _resume_commit:
                raise Blocked("Recovery target commit changed")
            parents = git(root, "rev-list", "--parents", "-n", "1", commit).decode().split()
            if len(parents) != 2 or parents[0] != commit:
                raise Blocked("Recovery requires a direct-child integration commit")
            recovery_base = parents[1]
        candidate, records = _assemble(root, registry, shared, settings, target_branch, required,
                                       recovery_base=recovery_base, staged_tree=staged_tree)
        base, tree = candidate["base"], candidate["tree"]
        if staged_tree is not None and staged_tree != tree:
            raise Blocked("Staged target differs from combined approved tree")
        run, manifest, check_review = _approved_review(
            registry, shared, review_id, candidate, records, settings, target_branch, required)
        check_review()
        if _resume_commit is None:
            if target_head(root, target_branch, staged_tree=staged_tree) != base:
                raise Blocked("Target changed before wave commit")
            # Only the ordinary clean-target path populates the index. Recovery
            # must already match exactly; never overwrite a partially staged wave.
            if staged_tree is None:
                _stage_wave_tree(root, base, tree)
            if target_head(root, target_branch, staged_tree=tree) != base:
                raise Blocked("Target does not match combined reviewed tree")
            for _, prepared, _ in records:
                revalidate(root, prepared, required=required)
            check_protected(settings.protected_files)
            check_review()
            if target_head(root, target_branch, staged_tree=tree) != base:
                raise Blocked("Target changed before wave commit")
            git(root, "commit", "--allow-empty", "-m", "Complete verified assignment wave")
            commit = target_head(root, target_branch)
        else:
            # No new commit, staging, checkout or model call on recovery.
            if git(root, "rev-parse", "HEAD^{tree}").decode().strip() != tree:
                raise Blocked("Recovery commit differs from combined approval")
            for _, prepared, _ in records:
                revalidate(root, prepared, required=required)
        def check_target():
            if (target_head(root, target_branch) != commit
                    or git(root, "rev-list", "--parents", "-n", "1", commit).decode().split() != [commit, base]
                    or git(root, "rev-parse", "HEAD^{tree}").decode().strip() != tree):
                raise Blocked("Target commit differs from combined approval")
            check_protected(settings.protected_files)
        check_target()
        logs = run / ("target-" + uuid4().hex)
        logs.mkdir(mode=0o700)
        gates = []
        for i, argv in enumerate(settings.gates):
            result = run_command(list(argv), root, logs, f"gate-{i}", settings.timeout)
            gates.append({"argv": list(argv), "code": result.code,
                          "stdout": str(result.stdout), "stderr": str(result.stderr),
                          "stdout_sha256": file_digest(result.stdout),
                          "stderr_sha256": file_digest(result.stderr)})
            if result.code != 0:
                raise Blocked(f"Wave target gate {i} failed; commit and reservations retained")
            check_target()
        for path, prepared, receipt in records:
            revalidate(root, prepared, required=required)
            report_path = Path(receipt["report_path"])
            if file_digest(report_path) != receipt["report_sha256"] or not verify(path, report_path):
                raise Blocked("Original member evidence changed before completion")
        check_review()
        completed = []
        with registry._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            plan = PlanStore._read(db)
            ready = set(ready_tasks(plan, read_verified(db, root, plan, target_branch, settings, required)))
            if {r[0] for r in db.execute("SELECT token FROM assignments")} != {p.token for _, p, _ in records}:
                raise Blocked("Wave membership changed before completion")
            for path, p, receipt in records:
                row = registry._owned(db, p.agent, p.token)
                _check_wave_origin(db, p.token, target_branch, base)
                registry._check_revision(db, p.task, p.revision)
                state = db.execute("SELECT status, path, base, agent, task, revision FROM assignment_worktrees WHERE token=?",
                                   (p.token,)).fetchone()
                if (row["expires"] <= time.time() or row["task"] != p.task
                        or row["revision"] != p.revision or p.task not in ready
                        or state is None or state["status"] != "reviewed_pending_integration"
                        or state["agent"] != p.agent or state["task"] != p.task
                        or state["revision"] != p.revision
                        or Path(state["path"]).resolve() != path.resolve() or state["base"] != base):
                    raise Blocked("Wave ownership or readiness changed")
            check_target()
            check_review()
            if any(file_digest(Path(g[k])) != g[k + "_sha256"] for g in gates
                   for k in ("stdout", "stderr")):
                raise Blocked("Target gate evidence changed")
            for _, p, receipt in records:
                integrated = {"task": p.task, "agent": p.agent, "revision": p.revision,
                              "lease_sha256": receipt["lease_sha256"], "branch": target_branch,
                              "commit": commit, "tree": tree, "review_report_sha256": receipt["report_sha256"],
                              "usage_runs": [str(Path(receipt["report_path"]).parent.resolve()), str(run.resolve())],
                              "usage_coverage": {
                                  str(Path(receipt["report_path"]).parent.resolve()):
                                      report_coverage(read_json(Path(receipt["report_path"]))),
                                  str(run.resolve()): report_coverage(read_json(run / "result.json"))},
                              "gates": gates, "wave_review": {str(run / k): v for k, v in manifest.items()}}
                completed.append(record_completed(db, root, plan, integrated, p, settings, required))
                db.execute("UPDATE assignment_worktrees SET status='completed' WHERE token=?", (p.token,))
            check_target()
        return {"status": "completed", "commit": commit, "tree": tree, "tasks": completed}


def resume_wave(root, settings, *, target_branch, review_id, expected_commit,
                required=None, confirmed_stopped=False):
    """Finish a previously committed exact approved wave without another commit.

    The operator confirms writers have stopped and identifies the existing
    commit. Full member evidence, approval, current leases and target gates
    are checked again. No lease renewal or stale lock removal is implied.
    """
    if confirmed_stopped is not True:
        raise Blocked("Wave recovery requires stopped confirmation")
    if (not isinstance(expected_commit, str) or len(expected_commit) not in (40, 64)
            or any(ch not in "0123456789abcdef" for ch in expected_commit)):
        raise Blocked("Recovery requires an exact commit ID")
    return accept_wave(root, settings, target_branch=target_branch, review_id=review_id,
                       required=required, confirmed_stopped=True, authorize_commits=True,
                       _resume_commit=expected_commit)


def resume_staged_wave(root, settings, *, target_branch, review_id, expected_base,
                       required=None, confirmed_stopped=False, authorize_commits=False):
    """Finish an exactly staged approved wave without new model calls or staging."""
    if (not isinstance(expected_base, str) or len(expected_base) not in (40, 64)
            or any(ch not in "0123456789abcdef" for ch in expected_base)):
        raise Blocked("Recovery requires an exact base commit ID")
    return accept_wave(root, settings, target_branch=target_branch, review_id=review_id,
                       required=required, confirmed_stopped=confirmed_stopped,
                       authorize_commits=authorize_commits, _resume_staged_base=expected_base)
