"""Read-only snapshots of explicitly reviewed project preparation costs."""
from contextlib import closing
import json
import math
import os
from pathlib import Path
import re
import sqlite3

from .completion import settings_digest
from .config import Blocked
from .context import encoded
from .repository import digest, git, root_of
from .scheduling import ROLES
from .usage import _validated_usage

PHASES = ("setup", "maintenance")
MAX_CALLS = 10_000


def _common(root):
    return Path(os.fsdecode(git(root, "rev-parse", "--path-format=absolute",
                                "--git-common-dir").rstrip())).resolve()


def _phase(item, settings, output, seen_clones, seen_calls):
    if not isinstance(item, dict) or set(item) not in (
            {"project", "seconds"}, {"no_model_calls", "seconds"}):
        raise Blocked("Each overhead phase needs a dedicated ledger project or explicit no_model_calls")
    seconds = item["seconds"]
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 <= seconds <= 10**8:
        raise Blocked("Invalid overhead duration")
    totals = dict.fromkeys(ROLES, 0)
    result = {"role_tokens": totals, "reported_total": 0, "unknown_calls": 0,
              "calls": 0, "seconds": seconds, "duration_source": "operator_reviewed"}
    if "no_model_calls" in item:
        if item["no_model_calls"] is not True:
            raise Blocked("Zero-call overhead must be explicitly confirmed")
        return {**result, "complete_accounting": True, "source": "operator_attested_no_model_calls"}

    if not isinstance(item["project"], str) or not item["project"]:
        raise Blocked("Invalid overhead project path")
    project = Path(item["project"]).resolve()
    if root_of(project) != project or output.is_relative_to(project):
        raise Blocked("Overhead project must be a separate repository root")
    common = _common(project)
    if common in seen_clones:
        raise Blocked("Overhead ledgers must not share a clone or be reused")
    seen_clones.add(common)
    path = common / "frontier-orchestrator" / "usage.sqlite3"
    if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
        raise Blocked("Overhead usage ledger missing or unsafe")
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute("""SELECT id, provider, role, model, effort,
                outcome, usage, prompt_bytes FROM calls ORDER BY id LIMIT ?""", (MAX_CALLS + 1,))]
    except sqlite3.Error as exc:
        raise Blocked(f"Cannot read overhead usage ledger: {exc}") from exc
    if not rows or len(rows) + len(seen_calls) > MAX_CALLS:
        raise Blocked("Overhead ledger is empty or exceeds the total call limit")
    for row in rows:
        call_id, role = row["id"], row["role"]
        if (not isinstance(call_id, str) or not re.fullmatch(r"[0-9a-f]{32}", call_id)
                or call_id in seen_calls):
            raise Blocked("Invalid or duplicated overhead invocation")
        seen_calls.add(call_id)
        if (role not in ROLES or row["provider"] != settings.provider
                or row["model"] != settings.models[role].name
                or row["effort"] != settings.models[role].effort):
            raise Blocked("Overhead invocation model profile differs from experiment")
        if row["outcome"] not in ("pending", "failed", "reported", "unknown", "interrupted"):
            raise Blocked("Invalid overhead invocation outcome")
        try:
            usage = _validated_usage(json.loads(row["usage"]) if row["usage"] else None,
                                     row["provider"])
        except (TypeError, ValueError) as exc:
            raise Blocked("Malformed overhead usage") from exc
        if usage is None or row["outcome"] != "reported":
            result["unknown_calls"] += 1
        else:
            totals[role] += usage["total"]
    result.update(reported_total=sum(totals.values()), calls=len(rows),
                  complete_accounting=result["unknown_calls"] == 0,
                  source="recorded_ledger_snapshot", project=str(project),
                  snapshot_sha256=digest(encoded(rows)),
                  invocation_ids=[r["id"] for r in rows])
    return result


def capture_overhead(document, *, root, output, settings, workload, follow_up_digest,
                     arms, repetitions, confirmed_review=False):
    """Snapshot dedicated stopped ledgers before launching an experiment.

    Operator attests that all authoring, failures and maintenance are covered;
    neither the ledger nor the experiment proves completeness of external work.
    """
    if document is None:
        return None
    if confirmed_review is not True:
        raise Blocked("Overhead evidence requires explicit reviewed confirmation")
    if (not isinstance(document, dict) or set(document) != {
            "version", "workload_sha256", "settings_sha256", "follow_up_plan_sha256", "repetitions"}
            or type(document["version"]) is not int or document["version"] != 1
            or document["workload_sha256"] != workload
            or document["settings_sha256"] != settings_digest(settings)
            or document["follow_up_plan_sha256"] != follow_up_digest
            or not isinstance(document["repetitions"], list)
            or len(document["repetitions"]) != repetitions):
        raise Blocked("Overhead evidence does not match the exact experiment")
    seen_clones, seen_calls = {_common(root)}, set()
    result = []
    for pair in document["repetitions"]:
        if not isinstance(pair, dict) or set(pair) != set(arms):
            raise Blocked("Overhead evidence requires every experiment arm")
        captured = {}
        for arm in arms:
            phases = pair[arm]
            if not isinstance(phases, dict) or set(phases) != set(PHASES):
                raise Blocked("Overhead evidence requires setup and maintenance")
            captured[arm] = {phase: _phase(phases[phase], settings, output, seen_clones, seen_calls)
                             for phase in PHASES}
        result.append(captured)
    return result


def net_observation(item, overhead):
    """Add known overhead once, retaining uncertainty and execution evidence."""
    phases = list(overhead.values())
    roles = item.get("role_tokens")
    totals = ({role: roles[role] + sum(p["role_tokens"][role] for p in phases)
               for role in ROLES} if roles is not None else None)
    unknown = item.get("unknown_calls")
    reported = item.get("reported_total")
    return {**item, "role_tokens": totals,
            "reported_total": reported + sum(p["reported_total"] for p in phases)
                if reported is not None else None,
            "unknown_calls": unknown + sum(p["unknown_calls"] for p in phases)
                if unknown is not None else None,
            "seconds": item["seconds"] + sum(p["seconds"] for p in phases),
            "complete_accounting": item["complete_accounting"] and
                all(p["complete_accounting"] for p in phases)}
