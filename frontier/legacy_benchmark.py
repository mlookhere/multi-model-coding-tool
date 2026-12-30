"""Execute the exact v0.1.6 source with an external invocation-accounting adapter."""
from dataclasses import asdict
import importlib
import importlib.util
from pathlib import Path
import sys
from uuid import uuid4

from .config import Blocked
from .repository import git, head, status
from .usage import UsageLedger, report_coverage, _validated_usage

# Verified GitHub release tag refs/tags/v0.1.6, not a moving branch.
LEGACY_COMMIT = "5f6848395206a8632150eada65315fe5bf0064ad"


def validate_legacy_source(source, output):
    source = Path(source).resolve()
    if output.is_relative_to(source):
        raise Blocked("Benchmark output must be outside the legacy source repository")
    if git(source, "rev-parse", "--verify", LEGACY_COMMIT + "^{commit}").decode().strip() != LEGACY_COMMIT:
        raise Blocked("Exact v0.1.6 revision unavailable")
    return source


class LegacyRuntime:
    def __init__(self, source, destination):
        git(source, "clone", "--no-local", "--no-checkout", "--", str(source), str(destination))
        git(destination, "checkout", "--detach", LEGACY_COMMIT)
        if head(destination) != LEGACY_COMMIT or status(destination):
            raise Blocked("Legacy runtime checkout is not the exact release revision")
        package = destination / "frontier"
        name = "_frontier_v016_" + uuid4().hex
        spec = importlib.util.spec_from_file_location(name, package / "__init__.py",
                                                       submodule_search_locations=[str(package)])
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        if module.__version__ != "0.1.6":
            raise Blocked("Unexpected legacy runtime version")
        self.config = importlib.import_module(name + ".config")
        self.engine = importlib.import_module(name + ".engine")
        self.providers = importlib.import_module(name + ".providers")

    def run(self, project, settings, objective, factory):
        data = asdict(settings)
        data["models"] = {k: self.config.Model(**v) for k, v in data["models"].items()}
        data["actions"] = {k: self.config.Action(**v) for k, v in data["actions"].items()}
        config = self.config.Settings(**data)
        ledger = UsageLedger(project)
        calls = []
        old_blocked = self.config.Blocked

        def record(invoke, role, prompt, spec, root, logs, name, readonly):
            try:
                call_id = ledger.begin(logs, name, role, settings, len(prompt.encode("utf-8")))
            except Blocked as exc:
                raise old_blocked(str(exc)) from exc
            try:
                result = invoke(role, prompt, spec, root, logs, name, readonly)
            except BaseException:
                ledger.finish(call_id, None, failed=True)
                raise
            blocked = ledger.finish(call_id, result.usage)
            calls.append((call_id, name, role, _validated_usage(result.usage, settings.provider)))
            if blocked:
                raise old_blocked(blocked)
            return result

        if factory:
            supplied = factory(settings, "legacy_v016")
            class Adapter:
                def invoke(self, *args):
                    return record(supplied.invoke, *args)
            provider = Adapter()
        else:
            class Adapter(self.providers.Provider):
                def invoke(self, *args):
                    return record(super().invoke, *args)
            provider = Adapter(config)
        try:
            report = self.engine.Engine(project, config, provider).run(objective)
        except old_blocked as exc:
            raise Blocked(str(exc)) from exc
        if report.get("status") != "APPROVED":
            return report, None
        if not self.engine.verify(project, Path(report["run"]) / "result.json"):
            raise Blocked("Original v0.1.6 review failed verification")
        # Bind the old immutable report to the externally recorded invocation
        # IDs. Do not inject newer metadata into the release's saved report.
        records = report.get("usage", {}).get("calls", [])
        if len(records) != len(calls):
            raise Blocked("Legacy invocation count differs from release report")
        augmented = []
        for index, (row, call) in enumerate(zip(records, calls), 1):
            call_id, label, role, usage = call
            if (row["role"] != role or label != f"{index:02d}-{row['label']}"
                    or _validated_usage(row["usage"], settings.provider) != usage):
                raise Blocked("Legacy invocation differs from release report")
            augmented.append({**row, "invocation_id": call_id})
        coverage = report_coverage({"usage": {"calls": augmented}})
        if not coverage:
            raise Blocked("Legacy invocation coverage unavailable")
        return report, coverage
