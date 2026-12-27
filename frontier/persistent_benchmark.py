"""Matched cold-start persistent-plan experiments; independent clone per arm."""
from pathlib import Path
import time
from uuid import uuid4

from .agents import AgentRegistry
from .assignment_context import _pins
from .completion import read_verified, settings_digest
from .config import Blocked
from .engine import write_json
from .knowledge import KnowledgeStore, shared_state_dir
from .plan_store import PlanStore
from .repository import git, head, status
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


def _arm(root, project, initial, settings, branch, required, mode, factory):
    preview, goal, definitions, records = initial
    selected = preview["candidate_tasks"]
    width = len(selected)
    started = time.monotonic()
    item = {"project": str(project), "status": "BLOCKED", "stages": [],
            "accepted": [], "complete_accounting": False, "unknown_calls": None,
            "role_tokens": None}
    def persist():
        write_json(project.parent / (project.name + ".json"), item)
    persist()
    try:
        _seed(root, project, preview, goal, definitions, records, settings, branch, required)
        item["setup_seconds"] = round(time.monotonic() - started, 3)
        common = dict(target_branch=branch, required=required)
        if mode == "sequential":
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
        item.update(_observe(project, settings, branch, required, mode, selected))
        if not item["complete_accounting"]:
            raise Blocked("Benchmark acceptance or accounting incomplete")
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


def run_persistent_pairs(root: Path, settings, output: Path, *, target_branch,
                         required=None, repetitions=3, authorize_live=False,
                         authorize_commits=False, provider_factory=None):
    """Run fresh paired clones with exact workload binding and retained evidence.

    Fixture providers validate mechanics only, never live savings. Setup is
    deterministic from an already authored plan; human authoring, warm history
    and remote provider cache conditions are not measured by this experiment.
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
    output.mkdir(parents=True, exist_ok=False)
    manifest = {"version": 1, "status": "INCOMPLETE", "source": str(root),
                "workload_sha256": preview["workload_sha256"],
                "base": preview["base"], "width": len(preview["candidate_tasks"]),
                "selected": preview["candidate_tasks"], "settings_sha256": settings_digest(settings),
                "repetitions": repetitions, "pairs": [],
                "experiment": "fresh_persistent_sequential_vs_wave",
                "provider_mode": "fixture" if provider_factory else "live",
                "limitations": ["Human plan and knowledge authoring excluded",
                                "External provider cache and billing unverified",
                                "No warm-state or legacy baseline comparison"]}
    destination = output / "persistent-benchmark.json"
    write_json(destination, manifest)
    for index in range(repetitions):
        pair = {"id": uuid4().hex}
        manifest["partial_pair"] = pair
        order = ARMS if index % 2 == 0 else ARMS[::-1]
        for arm in order:
            if _initial(root, settings, target_branch, required) != initial:
                raise Blocked("Source benchmark workload changed")
            pair[arm] = _arm(root, output / f"{index+1:02d}-{arm}", initial, settings,
                             target_branch, required, arm, provider_factory)
            write_json(destination, manifest)
        # Require equivalent final trees for this narrow initial experiment.
        pair["comparable"] = (all(pair[arm]["status"] == "COMPLETE" for arm in ARMS)
                              and pair["sequential"]["tree"] == pair["wave"]["tree"])
        manifest["pairs"].append(pair)
        manifest.pop("partial_pair")
        write_json(destination, manifest)
    if _initial(root, settings, target_branch, required) != initial:
        raise Blocked("Source benchmark workload changed")
    comparable = sum(pair["comparable"] for pair in manifest["pairs"])
    manifest["comparable_pairs"] = comparable
    evidence = {"version": 1, "workload_sha256": manifest["workload_sha256"],
                "width": manifest["width"], "pairs": [
                    {"id": pair["id"], **{arm: {k: pair[arm][k] for k in
                        ("accepted", "complete_accounting", "unknown_calls", "role_tokens")}
                        for arm in ARMS}} for pair in manifest["pairs"]]}
    reason, count = ("incomplete_or_different_final_trees", 0)
    if comparable == repetitions:
        reason, count = evaluate_pairs(evidence, workload=manifest["workload_sha256"],
                                       selected=manifest["selected"],
                                       weights=settings.routing_weights or dict.fromkeys(ROLES, 1))
    manifest.update(status="FINISHED", scheduling_reason=reason, pairs_checked=count)
    # Do not export fixture observations as live scheduling evidence.
    if not provider_factory and reason == "reviewed_paired_usage_advantage":
        write_json(output / "unreviewed-scheduling-evidence.json", evidence)
    write_json(destination, manifest)
    return manifest
