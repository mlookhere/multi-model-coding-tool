"""Explicitly advance selected plan pins to reviewed, current knowledge."""
from .config import Blocked
from .knowledge import KnowledgeStore, shared_state_dir
from .plan_store import PlanStore
from .task_graph import MAX_REVISION


def repin(root, key, *, from_revision, to_revision, expected_plan_revision):
    """Advance every exact matching pin using the existing plan CAS.

    Knowledge promotion and plan amendment are separate operations. If another
    promotion wins during this operation, the resulting stale pin fails closed
    at context assembly; never silently follow a moving latest revision.
    """
    if (type(from_revision) is not int or type(to_revision) is not int
            or not 1 <= from_revision < to_revision <= MAX_REVISION):
        raise Blocked("Repin requires increasing positive knowledge revisions")
    store = KnowledgeStore(root)
    store.get(key, revision=to_revision)
    plans = PlanStore(shared_state_dir(root))
    plan = plans.get()
    if type(expected_plan_revision) is not int or plan["revision"] != expected_plan_revision:
        raise Blocked("Plan revision conflict")
    changes = {}
    for task_id, task in plan["tasks"].items():
        if task["knowledge"].get(key) == from_revision:
            definition = {k: v for k, v in task.items() if k != "revision"}
            definition["knowledge"] = {**task["knowledge"], key: to_revision}
            changes[task_id] = definition
    if not changes:
        raise Blocked("No tasks pin the requested knowledge revision")
    # Recheck before the compare-and-swap. Cross-store atomicity is not claimed.
    store.get(key, revision=to_revision)
    updated = plans.amend(expected_plan_revision, changes)
    return {"revision": updated["revision"], "repinned": sorted(changes),
            "invalidated": sorted(task_id for task_id, task in updated["tasks"].items()
                                  if task["revision"] != plan["tasks"][task_id]["revision"])}
