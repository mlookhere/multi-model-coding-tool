"""Command-line entry point."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from . import __version__
from .config import Blocked, read_settings
from .benchmark import run_pair
from .fixtures import FIXTURES, prepare_fixture
from .engine import Engine, verify
from .knowledge import KnowledgeStore, MAX_TEXT_BYTES
from .providers import Provider
from .repository import root_of
from .tools import automation_cost

SKILL = """---
name: frontier-orchestrator
description: Route coding work through a deterministic low-cost worker and independent frontier planning and review.
disable-model-invocation: true
---

Use only when explicitly requested. Run the installed frontier CLI in the target
repository with a trusted config and the user's exact task. Do not start this
skill recursively from inside an orchestrator agent session. Prefer existing
scripts and deterministic tools to model calls. Run doctor before first use.
Do not substitute model aliases, bypass failed gates, or approve based on worker
claims. Report only the result, relevant blockers and usage observed by the CLI.
Example: python -m frontier run --config /absolute/path/config.json --task "..."
"""


def main(argv=None):
    parser = argparse.ArgumentParser(prog="frontier")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "doctor", "verify", "install-skill", "benchmark"):
        command = sub.add_parser(name)
        command.add_argument("--project", type=Path, default=Path.cwd())
        if name in ("run", "doctor", "benchmark"):
            command.add_argument("--config", type=Path, required=True)
        if name in ("run", "benchmark"):
            command.add_argument("--task", required=True)
        if name == "benchmark":
            command.add_argument("--output", type=Path, required=True)
            command.add_argument("--repetitions", type=int, default=1)
            command.add_argument("--authorize-live", action="store_true",
                                 help="Authorize multiple real provider calls per benchmark pair")
        elif name == "verify":
            command.add_argument("--report", type=Path, required=True)
        elif name == "install-skill":
            command.add_argument("--provider", choices=("codex", "claude"), required=True)
    knowledge = sub.add_parser("knowledge", help="Manage shared, operator-authored project knowledge")
    operations = knowledge.add_subparsers(dest="operation", required=True)
    for operation in ("put", "get", "list"):
        command = operations.add_parser(operation)
        command.add_argument("--project", type=Path, default=Path.cwd())
        if operation != "list":
            command.add_argument("--id", required=True)
        if operation == "put":
            command.add_argument("--text-file", type=Path, required=True)
            command.add_argument("--source", action="append", default=[])
            command.add_argument("--expected-revision", type=int, default=0)
        elif operation == "get":
            command.add_argument("--revision", type=int)
        else:
            command.add_argument("--prefix", default="")
            command.add_argument("--after", default="")
            command.add_argument("--limit", type=int, default=20)
    fixture = sub.add_parser("fixture")
    fixture.add_argument("--name", choices=tuple(FIXTURES), required=True)
    fixture.add_argument("--provider", choices=("codex", "claude"), required=True)
    fixture.add_argument("--output", type=Path, required=True)
    estimate = sub.add_parser("estimate")
    estimate.add_argument("--count", type=int, required=True)
    for key in ("direct", "setup", "per-run"):
        estimate.add_argument("--" + key, type=float, required=True)
    estimate.add_argument("--maintenance", type=float, default=0)
    estimate.add_argument("--margin", type=float, default=0.2)
    args = parser.parse_args(argv)
    try:
        if args.command == "fixture":
            output = prepare_fixture(args.name, args.output, args.provider)
        elif args.command == "estimate":
            output = automation_cost(count=args.count, direct=args.direct, setup=args.setup,
                per_run=args.per_run, maintenance=args.maintenance, margin=args.margin)
        else:
            root = root_of(args.project.resolve())
            if args.command == "knowledge":
                store = KnowledgeStore(root)
                if args.operation == "put":
                    with args.text_file.open("rb") as stream:
                        body = stream.read(MAX_TEXT_BYTES + 1)
                    if len(body) > MAX_TEXT_BYTES:
                        raise Blocked("Knowledge text exceeds the byte limit")
                    output = store.put(args.id, body.decode("utf-8"), sources=args.source,
                                       expected_revision=args.expected_revision)
                elif args.operation == "get":
                    output = store.get(args.id, revision=args.revision)
                else:
                    output = store.list(prefix=args.prefix, after=args.after, limit=args.limit)
            elif args.command == "install-skill":
                directory = root / (".agents" if args.provider == "codex" else ".claude")
                path = directory / "skills" / "frontier-orchestrator" / "SKILL.md"
                if not path.resolve().is_relative_to(root):
                    raise Blocked("Skill path escapes project")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(SKILL)
                output = {"installed": str(path)}
            elif args.command == "verify":
                valid = verify(root, args.report.absolute())
                print(json.dumps({"valid": valid}))
                return 0 if valid else 1
            else:
                settings = read_settings(args.config.resolve())
                if args.command == "benchmark":
                    if not args.authorize_live:
                        raise Blocked("Benchmark requires --authorize-live; it consumes real provider usage")
                    output = run_pair(root, settings, args.task, args.output, args.repetitions)
                    print(json.dumps(output["summary"], indent=2))
                    return 0 if output["summary"]["comparable_pairs"] == args.repetitions else 1
                elif args.command == "doctor":
                    output = Provider(settings).preflight(root)
                    output["models"] = {k: {"name": v.name, "effort": v.effort}
                                        for k, v in settings.models.items()}
                    output["require_exact_model"] = settings.require_exact_model
                else:
                    output = Engine(root, settings).run(args.task)
                    print(json.dumps(output, indent=2, ensure_ascii=False))
                    return 0 if output["status"] == "APPROVED" else 1
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0
    except (Blocked, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "BLOCKED", "reason": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
