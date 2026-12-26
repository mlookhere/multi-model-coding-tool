"""Separate provider sessions with explicit model and effort selections."""
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import os
import re
import subprocess

from .config import Blocked, Settings
from .tools import run_command


def schema(**properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING}
PLAN = schema(work_order=STRING, acceptance=STRINGS, risks=STRINGS, action=STRING,
              context_files=STRINGS, context_notes=STRINGS)
WORK = schema(summary=STRING, blockers=STRINGS)
REVIEW = schema(verdict={"type": "string", "enum": ["APPROVED", "REJECTED"]},
                findings=STRINGS)


def validate(data, spec):
    if not isinstance(data, dict) or set(data) != set(spec["required"]):
        raise Blocked("Invalid structured agent response")
    for key, kind in spec["properties"].items():
        value = data[key]
        if kind["type"] == "string":
            if not isinstance(value, str) or not value.strip():
                raise Blocked(f"Invalid response field {key}")
            if "enum" in kind and value not in kind["enum"]:
                raise Blocked(f"Invalid response field {key}")
        elif not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            raise Blocked(f"Invalid response field {key}")
    return data


@dataclass(frozen=True)
class Response:
    data: dict
    usage: dict | None
    observed_models: tuple[str, ...] = ()


def _count(usage, key):
    value = usage.get(key)
    return value if type(value) is int and value >= 0 else None


def normalize_usage(usage, provider):
    if not isinstance(usage, dict):
        return None
    inp, out = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    if inp is None or out is None:
        return None
    cached = _count(usage, "cached_input_tokens" if provider == "codex" else "cache_read_input_tokens")
    written = _count(usage, "cache_creation_input_tokens")
    cache_key = "cached_input_tokens" if provider == "codex" else "cache_read_input_tokens"
    if (cache_key in usage and cached is None
            or "cache_creation_input_tokens" in usage and written is None
            or provider == "codex" and cached is not None and cached > inp):
        return None
    # Codex input includes cached input; Anthropic input excludes cache reads/writes.
    total = inp + out + ((cached or 0) + (written or 0) if provider == "claude" else 0)
    return {"input": inp, "output": out, "cache_read": cached,
            "cache_write": written, "total": total, "provider": provider}


def read_json(path: Path, limit=16_000_000):
    if not path.exists() or path.stat().st_size > limit:
        raise Blocked("Missing or oversized provider response")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise Blocked("Malformed provider response") from exc


def parse_codex(events: Path, final: Path, spec: dict) -> Response:
    if events.stat().st_size > 32_000_000:
        raise Blocked("Provider event log exceeds parsing limit")
    usage, models, completed = None, set(), 0
    try:
        with events.open(encoding="utf-8") as stream:
            for line in stream:
                event = json.loads(line)
                if event.get("type") in ("error", "turn.failed"):
                    raise Blocked("Codex reported a failed turn")
                if isinstance(event.get("model"), str):
                    models.add(event["model"])
                if event.get("type") == "turn.completed":
                    completed += 1
                    usage = normalize_usage(event.get("usage"), "codex")
    except (ValueError, UnicodeError, AttributeError) as exc:
        raise Blocked("Invalid Codex event stream") from exc
    if completed != 1:
        raise Blocked("Expected one completed Codex turn")
    return Response(validate(read_json(final), spec), usage, tuple(sorted(models)))


def parse_claude(path: Path, spec: dict) -> Response:
    data = read_json(path)
    if not isinstance(data, dict) or data.get("is_error") is not False or data.get("subtype") != "success":
        raise Blocked("Claude did not report a successful result")
    models = data.get("modelUsage", {})
    if not isinstance(models, dict):
        raise Blocked("Invalid Claude model telemetry")
    return Response(validate(data.get("structured_output"), spec),
                    normalize_usage(data.get("usage"), "claude"), tuple(sorted(models)))


# Keep the compatibility check aligned with the flags actually passed below.
REQUIRED_FLAGS = {
    "codex": ("--json", "--ephemeral", "--sandbox", "--model", "--output-schema",
              "--output-last-message", "--config", "--ask-for-approval"),
    "claude": ("--print", "--output-format", "--json-schema", "--model", "--effort",
               "--max-turns", "--no-session-persistence", "--restricted", "--disallowedTools",
               "--tools", "--permission-mode", "--disable-slash-commands", "--strict-mcp-config"),
}


def help_check(provider, help_text):
    # Compare whole flag names; e.g. --model-settings is not --model.
    advertised = set(re.findall(r"(?<![\w-])--[a-zA-Z][a-zA-Z0-9-]*", help_text))
    return sorted(set(REQUIRED_FLAGS[provider]) - advertised)


def identity_status(requested, reported, provider):
    """Distinguish an exact identity from a family alias or absent telemetry."""
    if not reported:
        return "unverified"
    if all(model == requested for model in reported):
        return "exact"
    if provider == "claude" and requested in ("haiku", "sonnet", "opus", "fable"):
        # Do not accept a different model family under an alias.
        family = re.compile(r"^claude-" + requested + r"(?:[-.]|$)", re.IGNORECASE)
        if all(model == requested or family.match(model) for model in reported):
            return "family"
    return "mismatch"


class Provider:
    def __init__(self, settings: Settings):
        self.settings = settings
        if settings.provider_command:
            self.command = list(settings.provider_command)
        else:
            executable = shutil.which(settings.provider + ".exe") if os.name == "nt" else None
            executable = executable or shutil.which(settings.provider)
            if not executable:
                raise Blocked(f"{settings.provider} CLI is not installed or on PATH")
            self.command = [executable]
        if Path(self.command[0]).suffix.lower() in (".cmd", ".bat", ".ps1"):
            raise Blocked("Use a native provider executable or an absolute provider_command with a direct interpreter and entry script; shell shims are unsupported")

    def preflight(self, root: Path):
        """No model calls; inspect local CLI version and advertised capabilities."""
        try:
            version = subprocess.run([*self.command, "--version"], cwd=root,
                                     capture_output=True, text=True, errors="replace",
                                     timeout=20, check=True).stdout.strip()
            commands = [[*self.command, "--help"]]
            if self.settings.provider == "codex":
                commands.append([*self.command, "exec", "--help"])
            help_text = []
            for command in commands:
                result = subprocess.run(command, cwd=root, capture_output=True,
                                        text=True, errors="replace", timeout=20, check=True)
                help_text.extend((result.stdout, result.stderr))
        except (OSError, subprocess.SubprocessError) as exc:
            raise Blocked(f"Cannot inspect provider CLI: {exc}") from exc
        missing = help_check(self.settings.provider, "\n".join(help_text))
        if self.settings.provider == "claude" and missing == ["--max-turns"]:
            # Claude Code can hide this supported print-mode option from help.
            # A missing required argument must be rejected at parsing, before
            # execution; never supply a prompt, credentials, or a valid call here.
            try:
                probe = subprocess.run([*self.command, "--print", "--max-turns"],
                                       cwd=root, stdin=subprocess.DEVNULL,
                                       capture_output=True, text=True, errors="replace",
                                       timeout=20, check=False)
            except (OSError, subprocess.SubprocessError) as exc:
                raise Blocked(f"Cannot inspect Claude turn-limit support: {exc}") from exc
            diagnostic = (probe.stderr + "\n" + probe.stdout).strip()
            if probe.returncode != 0 and re.fullmatch(
                r"error: option ['\"]--max-turns <[^>\r\n]+>['\"] argument missing\.?",
                diagnostic, flags=re.IGNORECASE
            ):
                missing = []
        if missing:
            raise Blocked("Provider CLI lacks required flags: " + ", ".join(missing))
        return {"provider": self.settings.provider, "version": version,
                "required_flags": "present", "live_model_access": "unverified",
                "billing": "unverified"}

    def invoke(self, role: str, prompt: str, spec: dict, root: Path,
               logs: Path, call: str, readonly: bool) -> Response:
        model = self.settings.models[role]
        if self.settings.provider == "codex":
            schema_path, final = logs / f"{call}.schema.json", logs / f"{call}.final.json"
            schema_path.write_text(json.dumps(spec), encoding="utf-8")
            argv = [*self.command, "-a", "never", "exec", "--json", "--ephemeral",
                    "--sandbox", "read-only" if readonly else "workspace-write",
                    "--model", model.name, "-c", f'model_reasoning_effort="{model.effort}"',
                    "--output-schema", str(schema_path), "--output-last-message", str(final), "-"]
        else:
            argv = [*self.command, "-p", "--output-format", "json",
                    "--json-schema", json.dumps(spec, separators=(",", ":")),
                    "--model", model.name, "--effort", model.effort,
                    "--max-turns", str(self.settings.max_turns), "--no-session-persistence",
                    "--restricted", "--disable-slash-commands", "--strict-mcp-config",
                    "--disallowedTools", "mcp__*",
                    "--tools", "Read,Glob,Grep" if readonly else "Read,Glob,Grep,Edit,Write",
                    "--permission-mode", "plan" if readonly else "acceptEdits"]
        result = run_command(argv, root, logs, call, self.settings.timeout, prompt)
        if result.code != 0:
            raise Blocked(f"{call} failed ({result.code}); see {result.stderr}")
        response = (parse_codex(result.stdout, final, spec) if self.settings.provider == "codex"
                    else parse_claude(result.stdout, spec))
        # Exact model IDs can be checked when the provider exposes model telemetry.
        # Claude family aliases and missing telemetry are not proof of exact identity.
        identity = identity_status(model.name, response.observed_models, self.settings.provider)
        if identity == "mismatch" or (self.settings.require_exact_model and identity != "exact"):
            raise Blocked(f"Unexpected or unverifiable model for {call}: {response.observed_models}")
        return response
