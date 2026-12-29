"""Trusted completion ledger for the conservative linear integration path."""
from dataclasses import asdict
import json
from pathlib import Path

from .config import Blocked
from .context import encoded
from .knowledge import KnowledgeStore
from .repository import check_index_visibility, digest, file_digest, git, head, status
from .task_graph import ready_tasks


def settings_digest(settings):
    return digest(json.dumps(asdict(settings), sort_keys=True, separators=(",", ":")).encode("utf-8"))


def target_head(root, branch, *, staged_tree=None):
    if not isinstance(branch, str) or not branch or branch.startswith("-"):
        raise Blocked("Invalid completion target branch")
    if git(root, "symbolic-ref", "HEAD").decode().strip() != "refs/heads/" + branch:
        raise Blocked("Completion requires the named target branch")
    check_index_visibility(root)
    if staged_tree is None:
        if status(root):
            raise Blocked("Completion requires a clean target worktree")
    else:
        # Internal recovery only. An index tree is not approval; the caller
        # must independently reconstruct and validate its trusted receipt.
        if (git(root, "write-tree").decode().strip() != staged_tree
                or git(root, "diff", "--name-only", "--no-ext-diff", "--no-textconv", "-z", "--")
                or git(root, "ls-files", "--others", "--exclude-standard", "-z")):
            raise Blocked("Staged target differs from exact recovery tree")
    return head(root)


def ensure_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS completions (
        task TEXT PRIMARY KEY, body TEXT NOT NULL)""")


def _evidence_intact(receipt, settings):
    """Missing or changed integration gate logs cannot authorize dependencies."""
    gates = receipt.get("gates")
    if (not isinstance(gates, list) or not gates
            or [g.get("argv") for g in gates] != [list(g) for g in settings.gates]):
        return False
    try:
        for gate in gates:
            if type(gate["code"]) is not int or gate["code"] != 0:
                return False
            for stream in ("stdout", "stderr"):
                path = Path(gate[stream])
                if (not path.is_absolute() or path.is_symlink()
                        or file_digest(path) != gate[stream + "_sha256"]):
                    return False
        for filename, sha in receipt.get("wave_review", {}).items():
            path = Path(filename)
            if not path.is_absolute() or path.is_symlink() or file_digest(path) != sha:
                return False
        return True
    except (OSError, KeyError, TypeError, ValueError):
        return False


def read_verified(db, root, plan, branch, settings, required, *, staged_tree=None):
    """Recheck historical completions against the current clean target.

    The caller owns the plan transaction. Git and knowledge reads are snapshots,
    not a lock against external writers. Any uncertainty excludes the receipt.
    """
    from .engine import check_protected

    commit = target_head(root, branch, staged_tree=staged_tree)
    check_protected(settings.protected_files)
    ensure_table(db)
    config_hash = settings_digest(settings)
    store = KnowledgeStore(root)
    verified = {}
    for row in db.execute("SELECT body FROM completions"):
        receipt = json.loads(row[0])
        task = plan["tasks"].get(receipt["task"])
        if (task is None or task["revision"] != receipt["revision"]
                or receipt["branch"] != branch or receipt["settings_sha256"] != config_hash
                or receipt["required"] != (required or {})
                or not _evidence_intact(receipt, settings)):
            continue
        pins = dict(task["knowledge"])
        if any(key in pins and pins[key] != rev for key, rev in receipt["required"].items()):
            continue
        pins.update(receipt["required"])
        historical = task.get("historical_knowledge", {})
        if set(historical).intersection(pins) or pins != receipt["knowledge"]:
            continue
        try:
            git(root, "merge-base", "--is-ancestor", receipt["commit"], commit)
            if git(root, "--literal-pathspecs", "diff", "--name-only", "--no-renames", "-z",
                   receipt["commit"], staged_tree or commit, "--", *task["scope"]):
                continue
            for key, revision in pins.items():
                store.get(key, revision=revision)
            baseline_hashes = {key: digest(encoded(store.baseline(key, revision)))
                               for key, revision in historical.items()}
            if baseline_hashes != receipt.get("historical_knowledge_sha256", {}):
                continue
        except Blocked:
            continue
        verified[receipt["task"]] = receipt["revision"]
    if target_head(root, branch, staged_tree=staged_tree) != commit:
        raise Blocked("Target changed while checking completed tasks")
    return verified


def reject_stale_completions(db, plan, verified):
    """An invalidated receipt is not permission to pay for the same revision again.

    Keep verification strict. Only an explicitly reviewed task revision can
    authorize fresh implementation after a previously accepted revision becomes
    unverifiable. Called before new reservations, not during recovery/integration.
    """
    stale = []
    for row in db.execute("SELECT body FROM completions"):
        receipt = json.loads(row[0])
        key = receipt["task"]
        task = plan["tasks"].get(key)
        if (task is not None and receipt["revision"] == task["revision"]
                and verified.get(key) != task["revision"]):
            stale.append(key)
    if stale:
        names = ", ".join(sorted(stale)[:5])
        if len(stale) > 5:
            names += f" (+{len(stale) - 5} more)"
        raise Blocked("Previously accepted task evidence is stale: " + names
                      + "; inspect evidence and explicitly amend affected tasks before reimplementation")


def record_completed(db, root, plan, integrated, prepared, settings, required):
    """Called only inside the verified integration transaction."""
    packet = json.loads(prepared.context)
    verified = read_verified(db, root, plan, integrated["branch"], settings, required)
    if prepared.task not in ready_tasks(plan, verified):
        raise Blocked("Task is not eligible for verified completion")
    if target_head(root, integrated["branch"]) != integrated["commit"]:
        raise Blocked("Target changed before completion")
    record = {**integrated, "status": "completed",
              "settings_sha256": settings_digest(settings),
              "required": dict(required or {}),
              "knowledge": {item["id"]: item["revision"] for item in packet["knowledge"]},
              "historical_knowledge_sha256": {item["id"]: digest(encoded(item))
                  for item in packet.get("historical_knowledge", [])}}
    body = json.dumps(record, sort_keys=True, separators=(",", ":"))
    db.execute("""INSERT INTO completions VALUES (?, ?)
        ON CONFLICT(task) DO UPDATE SET body=excluded.body""", (prepared.task, body))
    # Same transaction as completion/release, never a separate usage-side acceptance.
    db.execute("""CREATE TABLE IF NOT EXISTS usage_acceptances (
        lease_sha256 TEXT PRIMARY KEY, body TEXT NOT NULL)""")
    attribution = {"task": prepared.task, "revision": prepared.revision,
                   "mode": "wave" if "wave_review" in integrated else "sequential",
                   "settings_sha256": record["settings_sha256"],
                   "runs": integrated.get("usage_runs", []),
                   "coverage": integrated.get("usage_coverage", {})}
    db.execute("INSERT INTO usage_acceptances VALUES (?, ?)",
               (integrated["lease_sha256"], json.dumps(attribution, sort_keys=True)))
    db.execute("DELETE FROM assignments WHERE agent=? AND token=?",
               (prepared.agent, prepared.token))
    return record
