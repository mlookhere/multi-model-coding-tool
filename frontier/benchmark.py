"""Paired cold-start experiments, with identical code and validation in each arm."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import time

from .config import Blocked, Settings
from .engine import Engine, verify, write_json
from .repository import git, head, status
from .routing import attempt_usage

ARMS = ("routed", "frontier_baseline")


def metrics(report, weights):
    usage = report.get("usage", {})
    calls = usage.get("calls", [])
    totals = attempt_usage(calls) if isinstance(calls, list) else None
    complete = totals is not None and usage.get("unknown_calls") == 0
    if not complete:
        totals = None
    return {
        "calls": len(calls) if isinstance(calls, list) else None,
        "tokens_by_role": totals,
        "raw_tokens": sum(totals.values()) if totals is not None else None,
        "weighted_units": (sum(totals[r] * weights[r] for r in totals)
                           if totals is not None and weights else None),
        "unknown_calls": usage.get("unknown_calls"),
        "repairs": max(0, len(report.get("routing", {}).get("attempts", [])) - 1),
    }


def summarize(pairs):
    """Count all attempts; do not compute comparative savings from failed/unknown pairs."""
    result = {}
    for arm in ARMS:
        runs = [pair[arm] for pair in pairs]
        approved = sum(run["accepted"] for run in runs)
        result[arm] = {"attempted": len(runs), "accepted": approved,
                       "failed": len(runs) - approved,
                       "seconds": round(sum(run["seconds"] for run in runs), 3)}
        for key in ("raw_tokens", "weighted_units"):
            values = [run["metrics"][key] for run in runs]
            result[arm][key] = sum(values) if values and all(v is not None for v in values) else None
    comparison = {}
    for key in ("raw_tokens", "weighted_units"):
        routed, baseline = (result[arm][key] for arm in ARMS)
        fully_accepted = all(result[arm]["accepted"] == len(pairs) for arm in ARMS)
        comparison[key + "_reduction"] = (
            1 - routed / baseline if pairs and fully_accepted and routed is not None
            and baseline is not None and baseline > 0 else None)
    return {"arms": result, "comparison": comparison,
            "comparable_pairs": sum(all(pair[arm]["accepted"] for arm in ARMS) for pair in pairs)}


def run_pair(root: Path, settings: Settings, task: str, output: Path, repetitions=1,
             *, provider_factory=None):
    """Preserve fresh local clones and all results for independent inspection.

    This explicitly spends real model usage unless an internal test factory is
    supplied. The CLI requires separate live-run authorization.
    """
    root, output = root.resolve(), output.resolve()
    if not task.strip() or status(root):
        raise Blocked("Benchmark requires a nonempty task and clean committed source")
    if type(repetitions) is not int or not 1 <= repetitions <= 10:
        raise Blocked("Benchmark repetitions must be 1–10")
    if output.is_relative_to(root):
        raise Blocked("Benchmark output must be outside source repository")
    base = head(root)
    output.mkdir(parents=True, exist_ok=False)
    # Cold-start comparison: no persistent context or adaptive history.
    common = replace(settings, context_cache=False, routing_weights={})
    pairs = []
    manifest = {"version": 1, "source": str(root), "base": base, "task": task,
                "settings": asdict(settings), "repetitions": repetitions,
                "status": "INCOMPLETE", "pairs": pairs}
    destination = output / "benchmark.json"
    write_json(destination, manifest)
    for index in range(repetitions):
        pair = {}
        order = ARMS if index % 2 == 0 else ARMS[::-1]
        for arm in order:
            started = time.monotonic()
            project = output / f"{index + 1:02d}-{arm}"
            report = {}
            reason = None
            accepted = False
            try:
                if head(root) != base or status(root):
                    raise Blocked("Source changed during benchmark")
                # Never share mutable Git objects or a worktree with the other arm.
                git(root, "clone", "--no-local", "--no-checkout", "--", str(root), str(project))
                git(project, "checkout", "--detach", base)
                if head(project) != base or status(project):
                    raise Blocked("Benchmark clone is not at the expected clean revision")
                arm_settings = replace(common, actions={}) if arm == "frontier_baseline" else common
                provider = provider_factory(arm_settings, arm) if provider_factory else None
                report = Engine(project, arm_settings, provider,
                                benchmark_baseline=arm == "frontier_baseline").run(task)
                report_path = Path(report["run"]) / "result.json"
                accepted = report.get("status") == "APPROVED" and verify(
                    project, report_path, arm_settings.max_evidence_bytes)
                if not accepted:
                    reason = report.get("reason", "Approval or current evidence did not verify")
            except (Blocked, OSError, ValueError) as exc:
                reason = str(exc)
            pair[arm] = {"accepted": accepted, "reason": reason,
                         "project": str(project), "run": report.get("run"),
                         "seconds": round(time.monotonic() - started, 3),
                         "metrics": metrics(report, settings.routing_weights)}
            # Write progress after each arm, including failures, for interrupted runs.
            manifest["partial_pair"] = pair
            write_json(destination, manifest)
        pairs.append(pair)
        manifest.pop("partial_pair", None)
        write_json(destination, manifest)
    manifest["summary"] = summarize(pairs)
    manifest["status"] = "FINISHED"
    write_json(destination, manifest)
    return manifest
