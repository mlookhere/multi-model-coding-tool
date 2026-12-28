"""Repeated all-frontier benchmark proxy, not the historical release runtime."""
from dataclasses import replace
import json
from pathlib import Path
from uuid import uuid4

from .completion import settings_digest, target_head
from .config import Blocked
from .context import encoded
from .engine import Engine, check_scope, verify, verify_review_manifest, write_json
from .knowledge import KnowledgeStore
from .repository import evidence, exclusive_run, file_digest, git, reviewed_tree, state_dir
from .scheduling import ROLES
from .tools import run_command
from .usage import UsageLedger, report_coverage, _covered, _validated_usage


def baseline_settings(settings):
    # Disable local adaptive hints/actions to represent independent task sessions.
    return replace(settings, context_cache=False, actions={}, routing_weights={})


def run_frontier_task(project, settings, branch, goal, key, definition, required, factory, legacy=None):
    """Run one independently planned/reviewed task in a disposable benchmark clone."""
    base = target_head(project, branch)
    pins = dict(definition["knowledge"])
    if any(k in pins and pins[k] != v for k, v in required.items()):
        raise Blocked("Conflicting baseline knowledge pins")
    pins.update(required)
    store = KnowledgeStore(project)

    def context():
        return encoded({"goal": goal, "task": {"id": key, **definition},
                        "knowledge": [store.get(k, revision=v) for k, v in sorted(pins.items())]}).decode("utf-8")

    objective = context()
    coverage = None
    if legacy is not None:
        report, coverage = legacy.run(project, settings, objective, factory)
    else:
        provider = factory(settings, "frontier_baseline") if factory else None
        report = Engine(project, settings, provider, benchmark_baseline=True).run(objective)
    run = Path(report["run"])
    report_path = run / "result.json"
    with exclusive_run(state_dir(project)):
        if report.get("status") != "APPROVED" or not verify(project, report_path):
            raise Blocked("Frontier baseline approval did not verify")
        check_scope(project, base, definition["scope"])
        if context() != objective:
            raise Blocked("Baseline knowledge changed")
        tree = reviewed_tree(project, base)
        report_hash = file_digest(report_path)
        if not verify(project, report_path):
            raise Blocked("Baseline review changed before staging")
        git(project, "add", "-A", "--", ".")
        if (target_head(project, branch, staged_tree=tree) != base
                or file_digest(report_path) != report_hash
                or not verify_review_manifest(project, report_path)):
            raise Blocked("Baseline staged evidence changed")
        git(project, "commit", "--allow-empty", "-m", "Benchmark baseline " + key)
        commit = target_head(project, branch)
        if (git(project, "rev-list", "--parents", "-n", "1", commit).decode().split() != [commit, base]
                or git(project, "rev-parse", "HEAD^{tree}").decode().strip() != tree):
            raise Blocked("Baseline committed tree differs from review")
        logs = state_dir(project) / ("integration-" + uuid4().hex)
        logs.mkdir()
        snapshot = evidence(project, commit, settings.max_evidence_bytes)[0]
        gates = []
        for index, argv in enumerate(settings.gates):
            result = run_command(list(argv), project, logs, f"gate-{index}", settings.timeout)
            gates.append({"argv": list(argv), "code": result.code,
                          "stdout": str(result.stdout), "stderr": str(result.stderr),
                          "stdout_sha256": file_digest(result.stdout),
                          "stderr_sha256": file_digest(result.stderr)})
            write_json(logs / "gates.json", gates)
            if (result.code != 0 or target_head(project, branch) != commit
                    or evidence(project, commit, settings.max_evidence_bytes)[0] != snapshot):
                raise Blocked("Baseline final integration gate failed or changed source")
        if (context() != objective or file_digest(report_path) != report_hash
                or not verify_review_manifest(project, report_path)):
            raise Blocked("Baseline final approval evidence changed")
    return {"task": key, "status": "completed", "commit": commit, "tree": tree,
            "scope": definition["scope"], "run": str(run), "report_sha256": report_hash,
            "gates": gates, "usage_coverage": coverage if legacy is not None else report_coverage(report)}


def observe_frontier(project, settings, branch, receipts, selected):
    """Verify every baseline report against every recorded invocation, including repairs."""
    commit = target_head(project, branch)
    ledger = UsageLedger(project)
    config = settings_digest(settings)
    expected = {}
    accepted = []
    for receipt in receipts:
        run = Path(receipt["run"]).resolve()
        path = run / "result.json"
        if (file_digest(path) != receipt["report_sha256"]
                or not verify_review_manifest(project, path)
                or git(project, "--literal-pathspecs", "diff", "--name-only", "--no-renames", "-z",
                       receipt["commit"], commit, "--", *receipt["scope"])):
            raise Blocked("Baseline historical approval or scope changed")
        git(project, "merge-base", "--is-ancestor", receipt["commit"], commit)
        for gate in receipt["gates"]:
            if gate["code"] != 0 or any(file_digest(Path(gate[k])) != gate[k + "_sha256"]
                                        for k in ("stdout", "stderr")):
                raise Blocked("Baseline final gate evidence changed")
        expected[str(run)] = receipt["usage_coverage"]
        accepted.append(receipt["task"])
    actual = {}
    with ledger._connect() as db:
        for row in db.execute("""SELECT c.id, c.run, c.role, c.provider, c.usage, k.mode, k.config
                FROM calls c LEFT JOIN call_cohorts k ON k.id=c.id"""):
            usage = _validated_usage(json.loads(row["usage"]) if row["usage"] else None, row["provider"])
            actual.setdefault(row["run"], {})[row["id"]] = ((row["mode"], row["config"]), row["role"], usage)
    usage = ledger.summary()
    complete = (usage["complete_telemetry"] and set(expected) == set(actual)
                and all(_covered(actual[run], calls, ("unclassified", config))
                        for run, calls in expected.items())
                and sorted(accepted) == sorted(selected))
    totals = {role: sum(g["reported_tokens"] for g in usage["groups"] if g["role"] == role)
              for role in ROLES}
    return {"accepted": sorted(accepted), "complete_accounting": bool(complete),
            "unknown_calls": usage["unknown_calls"], "role_tokens": totals,
            "reported_total": usage["reported_total"], "calls": usage["calls"], "usage": usage,
            "tree": git(project, "rev-parse", "HEAD^{tree}").decode().strip()}
