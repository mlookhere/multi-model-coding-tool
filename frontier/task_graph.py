"""Versioned task definitions; scheduling and verification remain separate."""
from copy import deepcopy
import heapq
import re

from .config import Blocked
from .context import safe_path

ID = re.compile(r"[a-z][a-z0-9._-]{0,95}")
FIELDS = {"objective", "depends_on", "scope", "acceptance", "knowledge"}
MAX_TASKS = 1000
MAX_REVISION = 2**63 - 1


def _key(value):
    return isinstance(value, str) and ID.fullmatch(value) is not None


def _revision(value):
    return type(value) is int and 1 <= value <= MAX_REVISION


def _text(value, limit=4096):
    return isinstance(value, str) and bool(value.strip()) and len(value.encode("utf-8")) <= limit


def _items(values, check, minimum=0):
    return (isinstance(values, list) and minimum <= len(values) <= 64
            and all(check(value) for value in values) and len(set(values)) == len(values))


def _definition(task):
    if (not isinstance(task, dict) or set(task) not in (FIELDS, FIELDS | {"historical_knowledge"})
            or not _text(task["objective"])
            or not _items(task["depends_on"], _key)
            or not _items(task["scope"], lambda p: safe_path(p) and p != ".", 1)
            or not _items(task["acceptance"], _text, 1)
            or not isinstance(task["knowledge"], dict) or len(task["knowledge"]) > 64
            or not all(_key(k) and _revision(v) for k, v in task["knowledge"].items())):
        raise Blocked("Invalid task definition")
    historical = task.get("historical_knowledge", {})
    if (not isinstance(historical, dict) or len(historical) + len(task["knowledge"]) > 64
            or not all(_key(k) and k.startswith(("architecture.", "facts.")) and _revision(v)
                       for k, v in historical.items())
            or set(historical).intersection(task["knowledge"])):
        raise Blocked("Invalid historical knowledge pins")


def _order(plan):
    if (not isinstance(plan, dict) or set(plan) != {"revision", "goal", "tasks"}
            or not _revision(plan["revision"]) or not _text(plan["goal"], 8192)
            or not isinstance(plan["tasks"], dict) or not 1 <= len(plan["tasks"]) <= MAX_TASKS):
        raise Blocked("Invalid master plan")
    tasks = plan["tasks"]
    successors = {key: [] for key in tasks}
    degrees = {}
    for key, task in tasks.items():
        if not _key(key) or not isinstance(task, dict) or not _revision(task.get("revision")):
            raise Blocked("Invalid task ID or revision")
        _definition({k: v for k, v in task.items() if k != "revision"})
        degrees[key] = len(task["depends_on"])
        for dependency in task["depends_on"]:
            if dependency not in tasks:
                raise Blocked(f"Unknown task dependency: {dependency}")
            successors[dependency].append(key)
    ready = [key for key, degree in degrees.items() if degree == 0]
    heapq.heapify(ready)
    ordered = []
    while ready:
        key = heapq.heappop(ready)
        ordered.append(key)
        for child in successors[key]:
            degrees[child] -= 1
            if degrees[child] == 0:
                heapq.heappush(ready, child)
    if len(ordered) != len(tasks):
        raise Blocked("Task dependency cycle")
    return ordered


def new_plan(goal, tasks):
    if not isinstance(tasks, dict) or not 1 <= len(tasks) <= MAX_TASKS:
        raise Blocked("Invalid task collection")
    for definition in tasks.values():
        _definition(definition)
    plan = {"revision": 1, "goal": goal,
            "tasks": {key: dict(deepcopy(task), revision=1) for key, task in tasks.items()}}
    _order(plan)
    return plan


def amend_plan(plan, expected_revision, changes, *, goal=None):
    """Upsert definitions; invalidate changed tasks and their transitive dependents."""
    _order(plan)
    if not _revision(expected_revision) or expected_revision != plan["revision"]:
        raise Blocked("Plan revision conflict")
    if not isinstance(changes, dict) or len(changes) > MAX_TASKS:
        raise Blocked("Invalid task amendments")
    result = deepcopy(plan)
    if goal is not None:
        result["goal"] = goal
    invalidated = set()
    tasks = result["tasks"]
    for key, definition in changes.items():
        _definition(definition)
        previous = tasks.get(key)
        candidate = dict(deepcopy(definition), revision=previous["revision"] if previous else 1)
        if candidate != previous:
            invalidated.add(key)
            tasks[key] = candidate
    ordered = _order(result)
    if result["goal"] != plan["goal"]:
        invalidated.update(tasks)
    if not invalidated:
        return result
    for key in ordered:
        task = tasks[key]
        if key in invalidated or invalidated.intersection(task["depends_on"]):
            invalidated.add(key)
            if key in plan["tasks"]:
                task["revision"] += 1
    result["revision"] += 1
    _order(result)
    return result


def ready_tasks(plan, verified):
    """Receipts must come from a trusted verifier, never from agent claims."""
    ordered = _order(plan)
    if not isinstance(verified, dict) or len(verified) > MAX_TASKS or not all(
            _key(key) and _revision(revision) for key, revision in verified.items()):
        raise Blocked("Invalid verification revisions")
    complete = set()
    ready = []
    for key in ordered:
        task = plan["tasks"][key]
        if not complete.issuperset(task["depends_on"]):
            continue
        if verified.get(key) == task["revision"]:
            complete.add(key)
        else:
            ready.append(key)
    return ready


def assignment(plan, key):
    _order(plan)
    if not _key(key) or key not in plan["tasks"]:
        raise Blocked("Unknown task ID")
    return {"id": key, **deepcopy(plan["tasks"][key])}
