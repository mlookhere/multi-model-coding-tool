"""Conservative, local evidence-based repair routing; no extra model calls."""
from dataclasses import asdict
import json
from pathlib import Path
import re

from .context import words
from .repository import digest

ROLES = ("worker", "specialist", "frontier")
MAX_RUNS = 64
MAX_REPORT_BYTES = 2_000_000
MIN_SAMPLES = 3


def profile_key(settings):
    # Never pool observations from different model profiles, gates or weights.
    data = {"provider": settings.provider, "models": {
        role: asdict(model) for role, model in settings.models.items()},
        "gates": settings.gates, "weights": settings.routing_weights,
        "provider_command": settings.provider_command,
        "protected_files": settings.protected_files,
        "require_exact_model": settings.require_exact_model,
        "require_usage": settings.require_usage, "max_turns": settings.max_turns,
        "timeout": settings.timeout, "version": 1}
    return digest(json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


def task_terms(task):
    return sorted(term for term in words(task) if len(term) <= 80)[:64]


def similar(left, right):
    a, b = set(left), set(right)
    return len(a & b) >= 2 and len(a & b) / len(a | b) >= 0.4


def attempt_usage(calls):
    """Include implementation and any frontier review in the attempt cost."""
    totals = dict.fromkeys(ROLES, 0)
    if not calls:
        return None
    for call in calls:
        usage, role = call.get("usage"), call.get("role")
        if not isinstance(usage, dict) or role not in totals:
            return None
        total = usage.get("total")
        if type(total) is not int or total < 0:
            return None
        totals[role] += total
    return totals


def recent_reports(state: Path):
    try:
        paths = []
        for folder in state.iterdir():
            if folder.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", folder.name):
                continue
            path = folder / "result.json"
            try:
                if not path.is_symlink() and path.is_file() and path.stat().st_size <= MAX_REPORT_BYTES:
                    paths.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
        for _, path in sorted(paths, reverse=True)[:MAX_RUNS]:
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(report, dict):
                    yield report
            except (OSError, ValueError, UnicodeError):
                continue
    except OSError:
        return


def choose_repair(state, settings, task):
    """Only change the first repair role, not planning, first implementation or review.

    Compare observed weighted cost per accepted repair for similar tasks.
    Historical repair stages are observational, not randomized; require a
    substantial advantage and sufficient samples before changing the default.
    """
    default = {"role": "worker", "reason": "fixed_default", "samples": {}}
    weights = settings.routing_weights
    if not weights:
        return default | {"reason": "weights_not_configured"}
    key, terms = profile_key(settings), task_terms(task)
    if len(terms) < 2:
        return default | {"reason": "insufficient_task_terms"}
    outcomes = {"worker": [], "specialist": []}
    for report in recent_reports(state):
        routing = report.get("routing")
        if not isinstance(routing, dict) or routing.get("profile") != key:
            continue
        other = routing.get("terms")
        if not isinstance(other, list) or not all(isinstance(t, str) for t in other) or not similar(terms, other):
            continue
        attempts = routing.get("attempts")
        if not isinstance(attempts, list) or len(attempts) > 4:
            continue
        # At most one repair observation per role per run: avoid overweighting loops.
        seen = set()
        for item in attempts:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            if role not in outcomes or role in seen or item.get("phase") != "repair":
                continue
            seen.add(role)
            outcome, usage = item.get("outcome"), item.get("usage")
            if (outcome not in ("approved", "worker_blockers", "gate_failed", "review_rejected")
                    or not isinstance(usage, dict) or set(usage) != set(ROLES)
                    or any(type(v) is not int or not 0 <= v <= 10**12 for v in usage.values())):
                outcomes[role].append(None)
                continue
            cost = sum(weights[r] * usage[r] for r in ROLES)
            outcomes[role].append((outcome == "approved", cost))
    stats = {}
    for role, values in outcomes.items():
        known = [v for v in values if v is not None]
        successes = sum(v[0] for v in known)
        total_cost = sum(v[1] for v in known)
        stats[role] = {"samples": len(values), "unknown": len(values) - len(known),
                       "approved": successes, "acceptance_rate": successes / len(known) if known else None,
                       "weighted_cost_per_approval": total_cost / successes if successes else None}
    default["samples"] = stats
    worker, specialist = stats["worker"], stats["specialist"]
    if any(v["samples"] < MIN_SAMPLES or v["unknown"] for v in stats.values()):
        return default | {"reason": "insufficient_complete_history"}
    wc, sc = worker["weighted_cost_per_approval"], specialist["weighted_cost_per_approval"]
    # A zero-success worker history has undefined cost per approval. Do not
    # claim savings from it; use ordinary escalation until costs are comparable.
    if (worker["acceptance_rate"] <= 0.5 and specialist["acceptance_rate"] >= 0.75
            and wc is not None and sc is not None and wc > 0 and sc < wc * 0.8):
        return {"role": "specialist", "reason": "observed_repair_advantage", "samples": stats}
    return default | {"reason": "no_clear_weighted_advantage"}
