"""Deterministic, conservative wave selection; no model calls."""
from unicodedata import normalize

from .config import Blocked
from .task_graph import ready_tasks


def _parts(path):
    # Conservative even on case-sensitive hosts; plans may move between OSes.
    return tuple(normalize("NFC", part).casefold() for part in path.split("/"))


def overlaps(first, second):
    a, b = _parts(first), _parts(second)
    n = min(len(a), len(b))
    return a[:n] == b[:n]


def reject_overlapping_scopes(plan):
    """Fail before spending on a plan whose task scopes invalidate each other.

    Completion evidence currently requires every earlier accepted scope to
    remain unchanged. Serialization alone cannot solve overlapping scopes.
    Sort paths and compare only their active ancestors, including exact aliases.
    """
    paths = sorted((_parts(path), key) for key, task in plan["tasks"].items()
                   for path in task["scope"])
    ancestors = []
    for parts, key in paths:
        while ancestors and parts[:len(ancestors[-1][0])] != ancestors[-1][0]:
            ancestors.pop()
        for _, owner in ancestors:
            if owner != key:
                raise Blocked("Overlapping task scopes: " + owner + " and " + key
                              + "; review task boundaries before dispatch")
        ancestors.append((parts, key))


def select_batch(plan, verified, *, limit):
    """Choose a bounded wave of ready tasks with disjoint declared write scopes.

    A path conflict or shared knowledge key is sufficient to serialize tasks;
    disjoint scopes alone cannot establish semantic independence. Combined
    integration review is still required.
    """
    if type(limit) is not int or not 1 <= limit <= 16:
        raise Blocked("Parallel batch limit must be 1–16")
    selected = []
    scopes = []
    pins = set()
    for key in ready_tasks(plan, verified):
        task = plan["tasks"][key]
        paths = task["scope"]
        refs = set(task["knowledge"]) | set(task.get("historical_knowledge", {}))
        if refs.intersection(pins) or any(overlaps(a, b) for a in paths for b in scopes):
            continue
        selected.append(key)
        scopes.extend(paths)
        pins.update(refs)
        if len(selected) == limit:
            break
    return selected
