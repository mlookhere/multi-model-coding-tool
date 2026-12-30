"""Conservative, read-only scheduling advice from explicitly reviewed paired evidence."""
import math
import re

from .agents import AgentRegistry, MAX_ABANDONED_ATTEMPTS
from .assignment_context import _pins
from .completion import read_verified, reject_stale_completions, settings_digest, target_head
from .config import Blocked
from .context import encoded
from .knowledge import KnowledgeStore, shared_state_dir
from .parallel import reject_overlapping_scopes, select_batch
from .plan_store import PlanStore
from .repository import digest
from .task_graph import ready_tasks
from .usage import UsageLedger

ROLES = ("worker", "specialist", "frontier")
MIN_PAIRS = 3
MAX_PAIRS = 10


def _cap(value):
    if type(value) is not int or not 1 <= value <= 16:
        raise Blocked("Concurrency limits must be integers from 1 to 16")
    return value


def _workload(root, plan, verified, selected, base, branch, settings, required):
    store = KnowledgeStore(root)
    knowledge = {}
    for key in selected:
        task = plan["tasks"][key]
        pins = task["knowledge"].copy()
        for pin, revision in required.items():
            if pin in pins and pins[pin] != revision:
                raise Blocked("Conflicting required knowledge revision")
            pins[pin] = revision
        historical = task.get("historical_knowledge", {})
        if set(historical).intersection(pins):
            raise Blocked("Conflicting historical knowledge")
        knowledge[key] = {
            "current": [store.get(pin, revision=rev) for pin, rev in sorted(pins.items())],
            "historical": [store.baseline(pin, rev) for pin, rev in sorted(historical.items())]}
    return digest(encoded({"version": 1, "base": base, "branch": branch,
                           "plan": plan, "verified": verified, "tasks": selected,
                           "settings_sha256": settings_digest(settings),
                           "required": required, "knowledge": knowledge}))


def _cost(arm, selected, weights):
    if (not isinstance(arm, dict) or arm.get("complete_accounting") is not True
            or type(arm.get("unknown_calls")) is not int or arm["unknown_calls"] != 0
            or not isinstance(arm.get("accepted"), list)
            or not all(isinstance(k, str) for k in arm["accepted"])
            or sorted(arm["accepted"]) != sorted(selected)):
        return None
    totals = arm.get("role_tokens")
    if (not isinstance(totals, dict) or set(totals) != set(ROLES)
            or any(type(v) is not int or not 0 <= v <= 10**12 for v in totals.values())
            or totals["frontier"] == 0):
        return None
    raw = sum(totals.values())
    weighted = sum(weights[role] * totals[role] for role in ROLES)
    return raw, weighted


def evaluate_pairs(evidence, *, workload, selected, weights):
    """Evaluate operator-reviewed paired observations, not a proof of their origin."""
    if (not isinstance(evidence, dict) or evidence.get("version") != 1
            or evidence.get("workload_sha256") != workload
            or type(evidence.get("width")) is not int or evidence["width"] != len(selected)):
        return "evidence_workload_mismatch", 0
    pairs = evidence.get("pairs")
    if not isinstance(pairs, list) or not MIN_PAIRS <= len(pairs) <= MAX_PAIRS:
        return "insufficient_paired_evidence", 0
    seen = set()
    for pair in pairs:
        if not isinstance(pair, dict):
            return "invalid_pair", len(seen)
        key = pair.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key) or key in seen:
            return "invalid_or_duplicate_pair", len(seen)
        seen.add(key)
        sequential = _cost(pair.get("sequential"), selected, weights)
        wave = _cost(pair.get("wave"), selected, weights)
        if sequential is None or wave is None:
            return "incomplete_paired_accounting", len(seen)
        # Every pair must meet the margin; avoid a mean driven by one outlier.
        if wave[0] > sequential[0] or wave[1] > sequential[1] * 0.8:
            return "no_consistent_usage_advantage", len(seen)
    return "reviewed_paired_usage_advantage", len(seen)


def preview_schedule(root, settings, *, target_branch, required=None, limit=16,
                     provider_limit=1, evidence=None, confirmed_review=False):
    """Preview a bounded batch, without reserving agents, calling models or committing.

    Evidence must be explicitly reviewed by the operator. A later benchmark
    producer must establish matched source, tasks, cache/setup conditions and
    complete accounting. This function cannot establish evidence provenance.
    """
    cap = min(_cap(limit), _cap(provider_limit))
    required = _pins(required)
    weights = settings.routing_weights or dict.fromkeys(ROLES, 1)
    if (set(weights) != set(ROLES) or any(type(v) not in (int, float)
            or not 0 < v <= 1_000_000 or not math.isfinite(v) for v in weights.values())):
        raise Blocked("Invalid scheduling role weights")
    if not settings.gates:
        raise Blocked("Scheduling requires configured gates")
    root = root.resolve()
    registry = AgentRegistry(shared_state_dir(root))
    with registry._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM assignments LIMIT 1").fetchone():
            raise Blocked("Existing assignments require recovery before scheduling")
        base = target_head(root, target_branch)
        plan = PlanStore._read(db)
        verified = read_verified(db, root, plan, target_branch, settings, required)
        reject_stale_completions(db, plan, verified)
        reject_overlapping_scopes(plan)
        ready = ready_tasks(plan, verified)
        candidates = select_batch(plan, verified, limit=cap)
        if isinstance(evidence, dict) and type(evidence.get("width")) is int:
            width = evidence["width"]
            if 2 <= width <= len(candidates):
                candidates = candidates[:width]
        for key in candidates:
            if registry._abandoned(db, key, plan["tasks"][key]["revision"]) >= MAX_ABANDONED_ATTEMPTS:
                raise Blocked("Recovery retry ceiling reached for " + key)
        workload = _workload(root, plan, verified, candidates, base, target_branch, settings, required)
        if target_head(root, target_branch) != base:
            raise Blocked("Scheduling target changed")
    result = {"status": "PREVIEW", "base": base, "plan_revision": plan["revision"],
              "ready_count": len(ready), "candidate_tasks": candidates,
              "workload_sha256": workload, "settings_sha256": settings_digest(settings),
              "concurrency_cap": cap, "recommended_width": 1 if ready else 0,
              "recommended_mode": "sequential" if ready else "none",
              "reason": "no_reviewed_paired_evidence", "pairs_checked": 0,
              "advisory_only": True, "billing": "unverified"}
    if not ready:
        result["reason"] = "no_ready_tasks"
    elif settings.max_tokens is not None or UsageLedger(root).budget() is not None:
        result["reason"] = "finite_budget_requires_sequential"
    elif len(candidates) < 2:
        result["reason"] = "fewer_than_two_eligible_independent_tasks"
    elif evidence is not None and confirmed_review is True:
        reason, count = evaluate_pairs(evidence, workload=workload,
                                       selected=candidates, weights=weights)
        result.update(reason=reason, pairs_checked=count)
        if reason == "reviewed_paired_usage_advantage":
            result.update(recommended_mode="wave", recommended_width=len(candidates))
    return result


def check_workload(root, plan, verified, selected, base, branch, settings, required, expected):
    """Shared reservation and pre-launch guard; no model calls."""
    if _workload(root, plan, verified, selected, base, branch, settings, _pins(required)) != expected:
        raise Blocked("Scheduled workload changed")


def execute_scheduled_wave(root, settings, *, target_branch, expected_workload,
                           required=None, limit=16, provider_limit=1, evidence=None,
                           confirmed_review=False, authorize_live=False, provider_factory=None):
    """Launch only the exact reviewed wave; never substitute paid sequential work.

    Combined review and acceptance remain separate authorized operations.
    """
    if authorize_live is not True or confirmed_review is not True:
        raise Blocked("Scheduled execution requires live usage authorization and reviewed evidence")
    if (not isinstance(expected_workload, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_workload)):
        raise Blocked("Scheduled execution requires an exact workload digest")
    preview = preview_schedule(root, settings, target_branch=target_branch, required=required,
                               limit=limit, provider_limit=provider_limit, evidence=evidence,
                               confirmed_review=confirmed_review)
    if preview["workload_sha256"] != expected_workload or preview["recommended_mode"] != "wave":
        raise Blocked("Scheduled wave is no longer recommended for this exact workload")
    from .wave import run_wave
    result = run_wave(root, settings, target_branch=target_branch, required=required,
                      limit=preview["recommended_width"], authorize_live=True,
                      provider_factory=provider_factory, expected_workload=expected_workload)
    return {**result, "schedule": preview}
