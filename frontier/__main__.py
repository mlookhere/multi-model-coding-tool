"""Command-line entry point."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

from . import __version__
from .config import Blocked, read_settings
from .engine import Engine, verify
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
    for name in ("run", "doctor", "verify", "install-skill"):
        command = sub.add_parser(name)
        command.add_argument("--project", type=Path, default=Path.cwd())
        if name in ("run", "doctor"):
            command.add_argument("--config", type=Path, required=True)
        if name == "run":
            command.add_argument("--task", required=True)
        elif name == "verify":
            command.add_argument("--report", type=Path, required=True)
        elif name == "install-skill":
            command.add_argument("--provider", choices=("codex", "claude"), required=True)
    estimate = sub.add_parser("estimate")
    estimate.add_argument("--count", type=int, required=True)
    for key in ("direct", "setup", "per-run"):
        estimate.add_argument("--" + key, type=float, required=True)
    estimate.add_argument("--maintenance", type=float, default=0)
    estimate.add_argument("--margin", type=float, default=0.2)
    args = parser.parse_args(argv)
    try:
        if args.command == "estimate":
            output = automation_cost(count=args.count, direct=args.direct, setup=args.setup,
                per_run=args.per_run, maintenance=args.maintenance, margin=args.margin)
        else:
            root = root_of(args.project.resolve())
            if args.command == "install-skill":
                directory = root / (".agents" if args.provider == "codex" else ".claude")
                path = directory / "skills" / "frontier-orchestrator" / "SKILL.md"
                if not path.resolve().is_relative_to(root):
                    raise Blocked("Skill path escapes project")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(SKILL)
                output = {"installed": str(path)}
            elif args.command == "verify":
                valid = verify(root, args.report.resolve())
                print(json.dumps({"valid": valid}))
                return 0 if valid else 1
            else:
                settings = read_settings(args.config.resolve())
                if args.command == "doctor":
                    binary = shutil.which(settings.provider)
                    if not binary:
                        raise Blocked("Provider CLI is not on PATH")
                    result = subprocess.run([binary, "--version"], capture_output=True,
                                            text=True, timeout=20, check=True)
                    output = {"provider": settings.provider, "version": result.stdout.strip(),
                              "models": {k: v.name for k, v in settings.models.items()},
                              "live_model_access": "unverified", "billing": "unverified"}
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
