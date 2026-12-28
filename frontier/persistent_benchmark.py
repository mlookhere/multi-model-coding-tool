"""Matched cold-start persistent-plan experiments; independent clone per arm."""
from pathlib import Path
import re
import time
from uuid import uuid4

from .agents import AgentRegistry
from .baseline_benchmark import baseline_settings, run_frontier_task, observe_frontier
from .assignment_context import _pins
from .completion import read_verified, settings_digest
from .config import Blocked
from .context import encoded
from .parallel import overlaps, select_batch
from .task_graph import new_plan, amend_plan
from .engine import write_json
from .knowledge import KnowledgeStore, shared_state_dir
from .legacy_benchmark import LEGACY_COMMIT, LegacyRuntime, validate_legacy_source
from .benchmark_overhead import capture_overhead, net_observation
from .plan_store import PlanStore
from .repository import digest, git, head, status
from .scheduling import preview_schedule, evaluate_pairs, ROLES
from .supervisor import run_plan
from .usage import UsageLedger
from .wave import run_wave
from .wave_integration import review_wave, accept_wave

ARMS = ("sequential", "wave")


def _initial(root, settings, branch, required):
    if settings.max_tokens is not None or UsageLedger(root).budget() is not None:
        raise Blocked("Benchmark cannot bypass an enabled token budget")
    shared = shared_state_dir(root)
    plan = PlanStore(shared).get()
    if not 2 <= len(plan["tasks"]) <= 16 or plan["revision"] != 1:
        raise Blocked("Cold benchmark requires a fresh plan with 2–16 independent tasks")
    width = len(plan["tasks"])
    preview = preview_schedule(root, settings, target_branch=branch, required=required,
                               limit=width, provider_limit=width)
    if set(preview["candidate_tasks"]) != set(plan["tasks"]):
        raise Blocked("Cold benchmark requires all tasks ready and independent")
    definitions, pins = {}, dict(required)
    for key, task in plan["tasks"].items():
        if task["revision"] != 1 or task.get("historical_knowledge"):
            raise Blocked("Cold benchmark cannot reconstruct historical task context")
        definitions[key] = {k: v for k, v in task.items() if k != "revision"}
        for pin, revision in task["knowledge"].items():
            if pin in pins and pins[pin] != revision:
                raise Blocked("Conflicting benchmark knowledge pins")
            pins[pin] = revision
    if any(rev != 1 for rev in pins.values()):
        raise Blocked("Cold benchmark supports only initial knowledge revisions")
    store = KnowledgeStore(root)
    records = [store.get(key, revision=rev) for key, rev in sorted(pins.items())]
    return preview, plan["goal"], definitions, records


def _seed(root, project, preview, goal, definitions, records, settings, branch, required):
    git(root, "clone", "--no-local", "--no-checkout", "--", str(root), str(project))
    git(project, "checkout", "-B", branch, preview["base"])
    git(project, "config", "user.name", "Frontier benchmark")
    git(project, "config", "user.email", "benchmark@example.invalid")
    if head(project) != preview["base"] or status(project):
        raise Blocked("Benchmark clone differs from source")
    shared = shared_state_dir(project)
    PlanStore(shared).create(goal, definitions)
    store = KnowledgeStore(project)
    for record in records:
        store.put(record["id"], record["text"], sources=record["sources"])
    width = len(definitions)
    seeded = preview_schedule(project, settings, target_branch=branch, required=required,
                              limit=width, provider_limit=width)
    if seeded["workload_sha256"] != preview["workload_sha256"]:
        raise Blocked("Benchmark clone workload differs from reviewed source")


def _observe(project, settings, branch, required, mode, selected):
    shared = shared_state_dir(project)
    with AgentRegistry(shared)._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        plan = PlanStore._read(db)
        accepted = sorted(read_verified(db, project, plan, branch, settings, required))
    usage = UsageLedger(project).summary(settings)
    cohorts = usage["accepted_work"]
    matching = [row for row in cohorts["cohorts"] if row["mode"] == mode
                and row["settings_sha256"] == settings_digest(settings)]
    row = matching[0] if len(matching) == 1 else {}
    complete = (usage["complete_telemetry"] and not cohorts["unclassified_calls"]
                and not cohorts["untracked_acceptances"] and len(cohorts["cohorts"]) == 1
                and row.get("calls") == usage["calls"]
                and row.get("accepted_assignments") == len(selected)
                and accepted == sorted(selected))
    totals = {role: sum(g["reported_tokens"] for g in usage["groups"] if g["role"] == role)
              for role in ROLES}
    return {"accepted": accepted, "complete_accounting": bool(complete),
            "unknown_calls": usage["unknown_calls"], "role_tokens": totals,
            "reported_total": usage["reported_total"], "calls": usage["calls"],
            "usage": usage, "tree": git(project, "rev-parse", "HEAD^{tree}").decode().strip()}


def _follow_up(initial, changes):
    """Validate a bounded append-only second phase before any provider calls."""
    if changes is None:
        return None
    _, goal, definitions, records = initial
    if (not isinstance(changes, dict) or not 2 <= len(changes) <= 16
            or set(changes).intersection(definitions)):
        raise Blocked("Follow-up requires 2–16 new task IDs")
    old = new_plan(goal, definitions)
    updated = amend_plan(old, 1, changes)
    if set(select_batch(updated, dict.fromkeys(definitions, 1), limit=len(changes))) != set(changes):
        raise Blocked("Follow-up tasks must be ready and independent after the first phase")
    old_scopes = [path for task in definitions.values() for path in task["scope"]]
    pins = {record["id"]: record["revision"] for record in records}
    sources = [path for record in records for path in record["sources"]]
    for task in changes.values():
        if task.get("historical_knowledge") or any(pins.get(k) != v for k, v in task["knowledge"].items()):
            raise Blocked("Follow-up requires already seeded current knowledge")
        if any(overlaps(a, b) for a in task["scope"] for b in old_scopes + sources):
            raise Blocked("Follow-up cannot change previously accepted scopes or pinned sources")
    return updated


def _phase_metrics(observation, previous, *, seconds, maintenance_seconds):
    """Separate incremental usage from the cumulative retained ledger."""
    prior = previous or {}
    totals = {role: observation["role_tokens"][role] - prior.get("role_tokens", {}).get(role, 0)
              for role in ROLES}
    before = prior.get("usage", {}).get("groups", [])
    after = observation["usage"]["groups"]
    prompt_bytes = sum(g["prompt_bytes"] for g in after) - sum(g["prompt_bytes"] for g in before)
    return {"accepted": sorted(set(observation["accepted"]) - set(prior.get("accepted", []))),
            "tree": observation["tree"], "complete_accounting": observation["complete_accounting"],
            "role_tokens": totals, "reported_total": sum(totals.values()),
            "calls": observation["calls"] - prior.get("calls", 0),
            "prompt_bytes": prompt_bytes, "seconds": round(seconds, 3),
            "maintenance_seconds": maintenance_seconds}


def _expected_trees(root, base, expected, phase_count):
    if expected is None:
        return None
    if (not isinstance(expected, dict) or set(expected) != {"base", "trees"}
            or expected["base"] != base or not isinstance(expected["trees"], list)
            or len(expected["trees"]) != phase_count):
        raise Blocked("Expected trees must match the source base and number of phases")
    for tree in expected["trees"]:
        if (not isinstance(tree, str) or len(tree) != len(base)
                or not re.fullmatch(r"[0-9a-f]+", tree)
                or git(root, "cat-file", "-t", tree).decode().strip() != "tree"):
            raise Blocked("Expected tree must be an exact existing Git tree ID")
    return list(expected["trees"])


def _arm(root, project, initial, settings, branch, required, mode, factory, follow_up=None, legacy=None,
         expected_trees=None):
    preview, goal, definitions, records = initial
    selected = preview["candidate_tasks"]
    started = time.monotonic()
    execution_settings = baseline_settings(settings) if mode == "frontier_baseline" else settings
    baseline = mode in ("frontier_baseline", "legacy_v016")
    item = {"project": str(project), "status": "BLOCKED", "stages": [],
            "accepted": [], "phases": [], "complete_accounting": False, "unknown_calls": None,
            "role_tokens": None}
    def persist():
        write_json(project.parent / (project.name + ".json"), item)
    persist()
    try:
        _seed(root, project, preview, goal, definitions, records, settings, branch, required)
        item["setup_seconds"] = round(time.monotonic() - started, 3)
        phases = [selected]
        if follow_up is not None:
            phases.append(sorted(set(follow_up["tasks"]) - set(selected)))
        previous = None
        accepted = []
        baseline_receipts = []
        for index, batch in enumerate(phases):
            maintenance_started = time.monotonic()
            if index:
                changes = {key: {k: v for k, v in follow_up["tasks"][key].items() if k != "revision"}
                           for key in batch}
                amended = PlanStore(shared_state_dir(project)).amend(1, changes)
                if amended != follow_up:
                    raise Blocked("Follow-up plan differs from validated amendment")
                if not baseline:
                    seeded = preview_schedule(project, settings, target_branch=branch, required=required,
                                              limit=len(batch), provider_limit=len(batch))
                    if set(seeded["candidate_tasks"]) != set(batch):
                        raise Blocked("Follow-up readiness changed")
            maintenance = round(time.monotonic() - maintenance_started, 3)
            phase_started = time.monotonic()
            width = len(batch)
            common = dict(target_branch=branch, required=required)
            if baseline:
                for key in batch:
                    definition = definitions[key] if index == 0 else follow_up["tasks"][key]
                    receipt = run_frontier_task(project, execution_settings, branch, goal,
                                                key, definition, required, factory,
                                                legacy=legacy if mode == "legacy_v016" else None)
                    baseline_receipts.append(receipt)
                    item["stages"].append(receipt)
                    persist()
            elif mode == "sequential":
                result = run_plan(project, settings, **common, max_tasks=width,
                                  authorize_live=True, authorize_commits=True,
                                  provider=factory(settings, mode) if factory else None)
                item["stages"].append(result)
                persist()
                if result["status"] != "COMPLETE":
                    raise Blocked("Sequential benchmark did not complete")
            else:
                result = run_wave(project, settings, **common, limit=width, authorize_live=True,
                                  provider_factory=(lambda: factory(settings, mode)) if factory else None)
                item["stages"].append(result)
                persist()
                if result["status"] != "reviewed_pending_integration":
                    raise Blocked("Wave benchmark member review did not complete")
                result = review_wave(project, settings, **common, confirmed_stopped=True,
                                     authorize_live=True, provider=factory(settings, "combined") if factory else None)
                item["stages"].append(result)
                persist()
                if result["status"] != "combined_reviewed_pending_commit":
                    raise Blocked("Wave benchmark combined review did not complete")
                result = accept_wave(project, settings, **common, review_id=result["review_id"],
                                     confirmed_stopped=True, authorize_commits=True)
                item["stages"].append(result)
                persist()
                if result["status"] != "completed":
                    raise Blocked("Wave benchmark integration did not complete")
            accepted.extend(batch)
            observation = (observe_frontier(project, execution_settings, branch, baseline_receipts, accepted)
                           if baseline else
                           _observe(project, settings, branch, required, mode, accepted))
            item.update(observation)
            if not observation["complete_accounting"]:
                raise Blocked("Benchmark acceptance or accounting incomplete")
            phase = _phase_metrics(observation, previous,
                seconds=time.monotonic() - phase_started, maintenance_seconds=maintenance)
            if expected_trees is not None:
                phase["expected_tree"] = expected_trees[index]
                phase["expected_tree_matches"] = observation["tree"] == expected_trees[index]
            item["phases"].append(phase)
            previous = observation
            persist()
            if expected_trees is not None and not phase["expected_tree_matches"]:
                raise Blocked("Independent expected tree mismatch")
        item["status"] = "COMPLETE"
    except (Blocked, OSError, ValueError) as exc:
        item["reason"] = str(exc)
        # Even a dirty or failed target can have incurred provider usage.
        if (project / ".git").is_dir():
            try:
                item["usage"] = UsageLedger(project).summary(settings)
                item["reported_total"] = item["usage"]["reported_total"]
                item["unknown_calls"] = item["usage"]["unknown_calls"]
            except (Blocked, OSError, ValueError) as usage_error:
                item["usage_error"] = str(usage_error)
    finally:
        item["seconds"] = round(time.monotonic() - started, 3)
        persist()
    return item


def _summarize(pairs, arms, settings):
    weights = settings.routing_weights or dict.fromkeys(ROLES, 1)
    totals = {}
    for arm in arms:
        items = [pair[arm] for pair in pairs]
        complete = all(item["complete_accounting"] and item["status"] == "COMPLETE" for item in items)
        known = all(item.get("unknown_calls") == 0 and item.get("reported_total") is not None for item in items)
        totals[arm] = {"attempts": len(items), "complete": sum(item["status"] == "COMPLETE" for item in items),
                       "reported_tokens": sum(item["reported_total"] for item in items) if known else None,
                       "weighted_usage": (sum(weights[role] * item["role_tokens"][role]
                                              for item in items for role in ROLES) if complete else None),
                       "seconds": round(sum(item["seconds"] for item in items), 3)}
    comparisons = {}
    for baseline, flag in (("sequential", "comparable"), ("frontier_baseline", "frontier_comparable"),
                           ("legacy_v016", "legacy_comparable")):
        if baseline not in totals:
            continue
        for arm in arms:
            if arm not in ARMS or arm == baseline:
                continue
            key = arm + "_vs_" + baseline
            comparisons[key] = {}
            for metric in ("reported_tokens", "weighted_usage"):
                a, b = totals[arm][metric], totals[baseline][metric]
                comparisons[key][metric + "_reduction"] = (
                    1 - a / b if all(pair[flag] for pair in pairs) and a is not None
                    and b is not None and b > 0 else None)
    return {"arms": totals, "comparisons": comparisons, "billing": "unverified"}


def run_persistent_pairs(root: Path, settings, output: Path, *, target_branch,
                         required=None, repetitions=3, authorize_live=False,
                         authorize_commits=False, provider_factory=None, follow_up=None,
                         include_frontier_baseline=False, legacy_source=None, overhead=None,
                         confirmed_overhead_review=False, expected_trees=None):
    """Run fresh paired clones with exact workload binding and retained evidence.

    Fixture providers validate mechanics only, never live savings. Setup is
    deterministic from an already authored plan. Optional append-only follow-up
    measures retained local state, not human authoring or remote provider caches.
    """
    if authorize_live is not True or authorize_commits is not True:
        raise Blocked("Persistent benchmark requires live usage and clone commit authorization")
    if type(repetitions) is not int or not 1 <= repetitions <= 10:
        raise Blocked("Benchmark repetitions must be 1–10")
    root, output = root.resolve(), output.resolve()
    if output.is_relative_to(root):
        raise Blocked("Benchmark output must be outside source repository")
    required = _pins(required)
    initial = _initial(root, settings, target_branch, required)
    preview = initial[0]
    follow_up = _follow_up(initial, follow_up)
    expected_trees = _expected_trees(root, preview["base"], expected_trees, 2 if follow_up else 1)
    arms = ARMS + ("frontier_baseline",) if include_frontier_baseline else ARMS
    if legacy_source is not None:
        legacy_source = validate_legacy_source(legacy_source, output)
        arms += ("legacy_v016",)
    follow_up_digest = digest(encoded(follow_up)) if follow_up is not None else None
    overhead = capture_overhead(overhead, root=root, output=output, settings=settings,
        workload=preview["workload_sha256"], follow_up_digest=follow_up_digest, arms=arms,
        repetitions=repetitions, confirmed_review=confirmed_overhead_review)
    output.mkdir(parents=True, exist_ok=False)
    legacy = LegacyRuntime(legacy_source, output / "runtime-v0.1.6") if legacy_source else None
    manifest = {"version": 1, "status": "INCOMPLETE", "source": str(root),
                "workload_sha256": preview["workload_sha256"],
                "base": preview["base"], "width": len(preview["candidate_tasks"]),
                "selected": preview["candidate_tasks"], "settings_sha256": settings_digest(settings),
                "repetitions": repetitions, "pairs": [],
                "experiment": "fresh_persistent_sequential_vs_wave",
                "provider_mode": "fixture" if provider_factory else "live",
                "limitations": ["Execution-only measurements exclude external authoring and maintenance",
                                "External provider cache and billing unverified",
                                "Ordinary interactive sessions not measured",
                                "Warm phase measures reuse, not an isolated memory effect"]}
    if follow_up is not None:
        manifest["experiment"] = "persistent_sequential_vs_wave_with_follow_up"
        manifest["follow_up_plan_sha256"] = digest(encoded(follow_up))
        manifest["follow_up_tasks"] = sorted(set(follow_up["tasks"]) - set(preview["candidate_tasks"]))
    manifest["arms"] = list(arms)
    manifest["expected_trees"] = expected_trees
    manifest["acceptance_scope"] = "expected_tree_and_gates" if expected_trees is not None else "cross_arm_equivalence_and_gates"
    manifest["overhead_evidence"] = overhead
    manifest["overhead_status"] = "operator_reviewed_snapshot" if overhead is not None else "unmeasured"
    manifest["limitations"].append("External overhead coverage and duration require operator review; not inferred")
    if legacy is not None:
        manifest["legacy_commit"] = LEGACY_COMMIT
        manifest["limitations"].append("Release engine with external accounting and current integration checks")
    else:
        manifest["limitations"].append("Actual v0.1.6 runtime not selected")
    if include_frontier_baseline:
        manifest["frontier_baseline_settings_sha256"] = settings_digest(baseline_settings(settings))
        manifest["limitations"].append("All-frontier baseline is a repeated-session proxy with independent review")
    destination = output / "persistent-benchmark.json"
    write_json(destination, manifest)
    for index in range(repetitions):
        pair = {"id": uuid4().hex}
        manifest["partial_pair"] = pair
        order = arms[index % len(arms):] + arms[:index % len(arms)]
        for arm in order:
            if _initial(root, settings, target_branch, required) != initial:
                raise Blocked("Source benchmark workload changed")
            pair[arm] = _arm(root, output / f"{index+1:02d}-{arm}", initial, settings,
                             target_branch, required, arm, provider_factory, follow_up, legacy, expected_trees)
            write_json(destination, manifest)
        # Require equivalent final trees for this narrow initial experiment.
        pair["comparable"] = (all(pair[arm]["status"] == "COMPLETE" for arm in ARMS)
                              and [p["tree"] for p in pair["sequential"]["phases"]]
                              == [p["tree"] for p in pair["wave"]["phases"]])
        if include_frontier_baseline:
            pair["frontier_comparable"] = (pair["comparable"]
                and pair["frontier_baseline"]["status"] == "COMPLETE"
                and [p["tree"] for p in pair["frontier_baseline"]["phases"]]
                == [p["tree"] for p in pair["sequential"]["phases"]])
        if legacy is not None:
            pair["legacy_comparable"] = (pair["comparable"]
                and pair["legacy_v016"]["status"] == "COMPLETE"
                and [p["tree"] for p in pair["legacy_v016"]["phases"]]
                == [p["tree"] for p in pair["sequential"]["phases"]])
        manifest["pairs"].append(pair)
        manifest.pop("partial_pair")
        write_json(destination, manifest)
    if _initial(root, settings, target_branch, required) != initial:
        raise Blocked("Source benchmark workload changed")
    comparable = sum(pair["comparable"] for pair in manifest["pairs"])
    manifest["comparable_pairs"] = comparable
    if include_frontier_baseline:
        manifest["frontier_comparable_pairs"] = sum(pair["frontier_comparable"] for pair in manifest["pairs"])
    if legacy is not None:
        manifest["legacy_comparable_pairs"] = sum(pair["legacy_comparable"] for pair in manifest["pairs"])
    manifest["summary"] = _summarize(manifest["pairs"], arms, settings)
    net_pairs = None
    if overhead is not None:
        net_pairs = [{**pair, **{arm: net_observation(pair[arm], costs[arm]) for arm in arms}}
                     for pair, costs in zip(manifest["pairs"], overhead)]
    manifest["net_summary"] = _summarize(net_pairs, arms, settings) if net_pairs is not None else None
    evidence = {"version": 1, "workload_sha256": manifest["workload_sha256"],
                "width": manifest["width"], "pairs": [
                    {"id": pair["id"], **{arm: {k: pair[arm][k] for k in
                        ("accepted", "complete_accounting", "unknown_calls", "role_tokens")}
                        for arm in ARMS}} for pair in (net_pairs if net_pairs is not None else manifest["pairs"])]}
    reason, count = ("incomplete_or_different_final_trees", 0)
    if follow_up is not None:
        reason = "multi_phase_observation_not_single_wave_evidence"
    elif net_pairs is None:
        reason = "project_overhead_unmeasured"
    elif expected_trees is None:
        reason = "independent_expected_tree_unmeasured"
    elif comparable == repetitions:
        reason, count = evaluate_pairs(evidence, workload=manifest["workload_sha256"],
                                       selected=manifest["selected"],
                                       weights=settings.routing_weights or dict.fromkeys(ROLES, 1))
    manifest.update(status="FINISHED", scheduling_reason=reason, pairs_checked=count)
    # Do not export fixture observations as live scheduling evidence.
    if (not provider_factory and net_pairs is not None and expected_trees is not None
            and reason == "reviewed_paired_usage_advantage"):
        write_json(output / "unreviewed-scheduling-evidence.json", evidence)
    write_json(destination, manifest)
    return manifest
