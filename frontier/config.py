"""Strict configuration with explicit model routing and finite budgets."""
from dataclasses import dataclass, field
from pathlib import Path
import json
import math
import re


class Blocked(RuntimeError):
    """The current task cannot be safely accepted."""


@dataclass(frozen=True)
class Model:
    name: str
    effort: str


DEFAULTS = {
    "codex": {
        "worker": Model("gpt-6-luna", "low"),
        "specialist": Model("gpt-6.2-sol", "medium"),
        "frontier": Model("gpt-6.3-astra", "max"),
    },
    "claude": {
        "worker": Model("haiku", "low"),
        "specialist": Model("sonnet", "medium"),
        "frontier": Model("opus", "max"),
    },
}


@dataclass(frozen=True)
class Action:
    description: str
    argv: tuple[str, ...]
    economics: dict[str, int | float] | None = None


def parse_economics(value):
    if (not isinstance(value, dict)
            or not {"count", "direct", "setup", "per_run"} <= set(value)
            or set(value) - {"count", "direct", "setup", "per_run", "maintenance", "margin"}):
        raise Blocked("Action economics requires count, direct, setup and per_run estimates")
    count = value["count"]
    if type(count) is not int or not 1 <= count <= 1_000_000:
        raise Blocked("Invalid action economics count")
    for key, amount in value.items():
        if key != "count" and (type(amount) not in (int, float)
                or not 0 <= amount <= 1_000_000_000_000 or not math.isfinite(amount)):
            raise Blocked(f"Invalid action economics {key}")
    if value.get("margin", 0.2) >= 1:
        raise Blocked("Action economics margin must be below one")
    return value.copy()


def valid_argv(value):
    return isinstance(value, list) and bool(value) and all(
        isinstance(s, str) and bool(s.strip()) and "\0" not in s for s in value
    )


@dataclass(frozen=True)
class Settings:
    provider: str
    models: dict[str, Model]
    gates: tuple[tuple[str, ...], ...]
    max_repairs: int = 2
    timeout: int = 900
    max_tokens: int | None = None
    max_evidence_bytes: int = 160_000
    max_turns: int = 16
    require_usage: bool = True
    actions: dict[str, Action] = field(default_factory=dict)
    require_exact_model: bool = False
    context_cache: bool = True
    routing_weights: dict[str, float] = field(default_factory=dict)
    provider_command: tuple[str, ...] = ()
    protected_files: dict[str, str] = field(default_factory=dict)


def read_settings(path: Path) -> Settings:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Blocked(f"Invalid configuration: {exc}") from exc
    if not isinstance(raw, dict) or set(raw) - {
        "provider", "models", "gates", "max_repairs", "timeout",
        "max_tokens", "max_evidence_bytes", "max_turns", "require_usage", "actions", "require_exact_model", "context_cache", "routing_weights", "provider_command", "protected_files",
    }:
        raise Blocked("Unexpected configuration fields")
    provider = raw.get("provider")
    if not isinstance(provider, str) or provider not in DEFAULTS:
        raise Blocked("provider must be codex or claude")
    models = DEFAULTS[provider].copy()
    overrides = raw.get("models", {})
    if not isinstance(overrides, dict) or set(overrides) - set(models):
        raise Blocked("Invalid model roles")
    for role, value in overrides.items():
        if (not isinstance(value, dict) or set(value) != {"name", "effort"}
                or not isinstance(value["name"], str)
                or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,150}", value["name"])
                or value["effort"] not in ("low", "medium", "high", "xhigh", "max")):
            raise Blocked(f"Invalid model profile: {role}")
        models[role] = Model(**value)
    if models["frontier"].effort != "max" or len({m.name for m in models.values()}) != 3:
        raise Blocked("Require distinct worker, specialist and max-effort frontier profiles")
    gates = raw.get("gates")
    if not isinstance(gates, list) or not gates or not all(map(valid_argv, gates)):
        raise Blocked("At least one explicit nonempty gate argv is required")
    actions = {}
    raw_actions = raw.get("actions", {})
    if not isinstance(raw_actions, dict) or len(raw_actions) > 32:
        raise Blocked("actions must be a mapping of at most 32 trusted commands")
    for name, value in raw_actions.items():
        if (name == "none" or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
                or not isinstance(value, dict) or not {"description", "argv"} <= set(value)
                or set(value) - {"description", "argv", "economics"}
                or not isinstance(value["description"], str)
                or not 0 < len(value["description"].strip()) <= 400
                or not valid_argv(value["argv"])):
            raise Blocked(f"Invalid trusted action: {name}")
        estimate = parse_economics(value["economics"]) if "economics" in value else None
        actions[name] = Action(value["description"], tuple(value["argv"]), estimate)
    limits = {"max_repairs": (2, 0, 3), "timeout": (900, 1, 7200),
              "max_evidence_bytes": (160_000, 1024, 1_000_000),
              "max_turns": (16, 1, 100)}
    values = {}
    for key, (default, minimum, maximum) in limits.items():
        value = raw.get(key, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise Blocked(f"Invalid {key}")
        values[key] = value
    budget = raw.get("max_tokens")
    if budget is not None and (type(budget) is not int or budget <= 0):
        raise Blocked("max_tokens must be a positive integer")
    require_usage = raw.get("require_usage", True)
    if type(require_usage) is not bool or (budget is not None and not require_usage):
        raise Blocked("A token budget requires usage telemetry")
    exact = raw.get("require_exact_model", False)
    if type(exact) is not bool:
        raise Blocked("require_exact_model must be boolean")
    if exact and provider == "claude" and any(
            model.name in ("haiku", "sonnet", "opus", "fable") for model in models.values()):
        raise Blocked("Exact model verification requires explicit Claude model IDs")
    context_cache = raw.get("context_cache", True)
    if type(context_cache) is not bool:
        raise Blocked("context_cache must be boolean")
    weights = raw.get("routing_weights", {})
    if (not isinstance(weights, dict) or (weights and (
            set(weights) != set(models) or any(
                type(v) not in (int, float) or not 0 < v <= 1_000_000
                or not math.isfinite(v) for v in weights.values())))):
        raise Blocked("routing_weights must provide positive finite weights for all three roles")
    command = raw.get("provider_command")
    if command is not None and (not valid_argv(command) or not Path(command[0]).is_absolute()
                                or len(command) > 8):
        raise Blocked("provider_command must be an absolute executable and optional fixed arguments")
    protected = raw.get("protected_files", {})
    if (not isinstance(protected, dict) or len(protected) > 32
            or any(not Path(p).is_absolute() or not isinstance(h, str)
                   or not re.fullmatch(r"[0-9a-f]{64}", h) for p, h in protected.items())):
        raise Blocked("protected_files must map absolute paths to SHA-256 hashes")
    return Settings(provider, models, tuple(tuple(g) for g in gates),
                    max_tokens=budget, require_usage=require_usage, actions=actions,
                    require_exact_model=exact, context_cache=context_cache,
                    routing_weights=weights, provider_command=tuple(command or ()),
                    protected_files=protected, **values)
