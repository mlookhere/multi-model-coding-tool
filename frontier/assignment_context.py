"""Compile a bounded, deterministic context packet for one current assignment.

This is a snapshot, not a lock or an acceptance receipt. A trusted dispatcher
must revalidate the lease and pins before launch and again before acceptance.
"""
from .agents import AgentRegistry
from .config import Blocked
from .context import encoded
from .knowledge import KEY, KnowledgeStore, shared_state_dir
from .plan_store import PlanStore
from .task_graph import MAX_REVISION, assignment

DEFAULT_CONTEXT_BYTES = 24_000
MAX_CONTEXT_BYTES = 64_000
MAX_KNOWLEDGE_REFS = 64


def _pins(required):
    if required is None:
        return {}
    if (not isinstance(required, dict) or len(required) > MAX_KNOWLEDGE_REFS
            or not all(isinstance(k, str) and KEY.fullmatch(k)
                       and type(v) is int and 1 <= v <= MAX_REVISION
                       for k, v in required.items())):
        raise Blocked("Invalid required knowledge pins")
    return dict(required)


def compile_assignment(root, agent, token, *, required=None,
                       max_bytes=DEFAULT_CONTEXT_BYTES):
    """Return compact UTF-8 JSON text; never disclose the supervisor's token.

    Required pins come from trusted supervisor configuration, not agent output.
    Oversized or unavailable context blocks dispatch; no silent truncation.
    """
    if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_CONTEXT_BYTES:
        raise Blocked("Invalid assignment context byte limit")
    mandatory = _pins(required)
    state = shared_state_dir(root)
    registry = AgentRegistry(state)
    lease = registry.current(agent, token)
    plan = PlanStore(state).get()
    task = assignment(plan, lease["task"])
    if task["revision"] != lease["revision"]:
        raise Blocked("Assignment revision changed during context assembly")
    pins = task.pop("knowledge")
    historical = task.pop("historical_knowledge", {})
    if set(historical).intersection(mandatory):
        raise Blocked("Historical knowledge conflicts with required knowledge")
    for key, revision in mandatory.items():
        if key in pins and pins[key] != revision:
            raise Blocked(f"Conflicting knowledge revision: {key}")
        pins[key] = revision
    if len(pins) + len(historical) > MAX_KNOWLEDGE_REFS:
        raise Blocked("Too many assignment knowledge references")

    packet = {"agent": agent, "goal": plan["goal"], "task": task, "knowledge": []}
    if len(encoded(packet)) > max_bytes:
        raise Blocked("Assignment context exceeds byte limit")
    store = KnowledgeStore(root)
    for key, revision in sorted(pins.items()):
        record = store.get(key, revision=revision)
        record["required"] = key in mandatory
        packet["knowledge"].append(record)
        if len(encoded(packet)) > max_bytes:
            raise Blocked("Assignment context exceeds byte limit")
    if historical:
        packet["historical_knowledge"] = []
        for key, revision in sorted(historical.items()):
            packet["historical_knowledge"].append(store.baseline(key, revision))
            if len(encoded(packet)) > max_bytes:
                raise Blocked("Assignment context exceeds byte limit")
    # A task or prerequisite may have changed during knowledge retrieval.
    registry.current(agent, token)
    return encoded(packet).decode("utf-8")
