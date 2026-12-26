"""Separate provider sessions with explicit model and effort selections."""
from dataclasses import dataclass
import json
from pathlib import Path
import shutil

from .config import Blocked, Settings
from .tools import run_command, excerpt


def schema(**properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


STRING = {"type": "string"}
STRINGS = {"type": "array", "items": STRING}
PLAN = schema(work_order=STRING, acceptance=STRINGS, risks=STRINGS, action=STRING)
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


class Provider:
    def __init__(self, settings: Settings):
        self.settings = settings
        executable = shutil.which(settings.provider)
        if not executable:
            raise Blocked(f"{settings.provider} CLI is not installed or on PATH")
        self.executable = executable

    def invoke(self, role: str, prompt: str, spec: dict, root: Path,
               logs: Path, call: str, readonly: bool) -> Response:
        model = self.settings.models[role]
        if self.settings.provider == "codex":
            schema_path, final = logs / f"{call}.schema.json", logs / f"{call}.final.json"
            schema_path.write_text(json.dumps(spec), encoding="utf-8")
            argv = [self.executable, "-a", "never", "exec", "--json", "--ephemeral",
                    "--sandbox", "read-only" if readonly else "workspace-write",
                    "--model", model.name, "-c", f'model_reasoning_effort="{model.effort}"',
                    "--output-schema", str(schema_path), "--output-last-message", str(final), "-"]
        else:
            argv = [self.executable, "-p", "--output-format", "json",
                    "--json-schema", json.dumps(spec, separators=(",", ":")),
                    "--model", model.name, "--effort", model.effort,
                    "--max-turns", str(self.settings.max_turns), "--no-session-persistence",
                    "--restricted", "--disallowedTools", "mcp__*",
                    "--tools", "Read,Glob,Grep" if readonly else "Read,Glob,Grep,Edit,Write",
                    "--permission-mode", "plan" if readonly else "acceptEdits"]
        result = run_command(argv, root, logs, call, self.settings.timeout, prompt)
        if result.code != 0:
            raise Blocked(f"{call} failed ({result.code}); see {result.stderr}")
        response = (parse_codex(result.stdout, final, spec) if self.settings.provider == "codex"
                    else parse_claude(result.stdout, spec))
        # Exact model IDs can be checked when the provider exposes model telemetry.
        # Claude family aliases and missing telemetry are not proof of exact identity.
        alias = model.name in ("haiku", "sonnet", "opus", "fable")
        if response.observed_models and not alias and any(
            actual != model.name for actual in response.observed_models
        ):
            raise Blocked(f"Unexpected reported model for {call}: {response.observed_models}")
        return response
