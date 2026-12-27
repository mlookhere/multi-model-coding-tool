"""Clone-wide invocation accounting, including interrupted and unknown calls."""
from contextlib import closing, contextmanager
import json
import sqlite3
import time
from uuid import uuid4

from .config import Blocked
from .completion import settings_digest
from .agents import AgentRegistry
from .knowledge import shared_state_dir
from .routing import profile_key


class UsageLedger:
    def __init__(self, root):
        self.shared = shared_state_dir(root)
        self.path = self.shared / "usage.sqlite3"

    @contextmanager
    def _connect(self):
        if self.path.is_symlink():
            raise Blocked("Usage database must not be a symlink")
        try:
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("""CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY, run TEXT NOT NULL, label TEXT NOT NULL,
                    role TEXT NOT NULL, provider TEXT NOT NULL, profile TEXT NOT NULL,
                    model TEXT NOT NULL, effort TEXT NOT NULL, prompt_bytes INTEGER NOT NULL,
                    started REAL NOT NULL, finished REAL, outcome TEXT NOT NULL,
                    usage TEXT, UNIQUE(run, label))""")
                db.execute("""CREATE TABLE IF NOT EXISTS call_cohorts (
                    id TEXT PRIMARY KEY, mode TEXT NOT NULL, config TEXT NOT NULL)""")
                yield db
        except sqlite3.Error as exc:
            raise Blocked(f"Usage database operation failed: {exc}") from exc

    def begin(self, run, label, role, settings, prompt_bytes, *, mode="unclassified"):
        """Commit a pending record BEFORE invoking a provider; never retry an ID."""
        call_id = uuid4().hex
        model = settings.models[role]
        with self._connect() as db:
            db.execute("""INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'pending', NULL)""",
                       (call_id, str(run.resolve()), label, role, settings.provider,
                        profile_key(settings), model.name, model.effort, prompt_bytes, time.time()))
            db.execute("INSERT INTO call_cohorts VALUES (?, ?, ?)",
                       (call_id, mode, settings_digest(settings)))
        return call_id

    def finish(self, call_id, usage, *, failed=False):
        """Only the original pending invocation can transition to its terminal state."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT provider, outcome FROM calls WHERE id=?", (call_id,)).fetchone()
            if row is None or row["outcome"] != "pending":
                raise Blocked("Usage invocation is not pending")
            normalized = _validated_usage(usage, row["provider"])
            outcome = "failed" if failed else "reported" if normalized is not None else "unknown"
            db.execute("UPDATE calls SET finished=?, outcome=?, usage=? WHERE id=?",
                       (time.time(), outcome, json.dumps(normalized) if normalized is not None else None, call_id))

    def summary(self):
        """All tracked calls, not just successful or approved work."""
        totals = {}
        with self._connect() as db:
            for row in db.execute("SELECT provider, role, model, effort, outcome, usage, prompt_bytes FROM calls"):
                key = (row["provider"], row["role"], row["model"], row["effort"])
                group = totals.setdefault(key, {"provider": key[0], "role": key[1],
                    "model": key[2], "effort": key[3], "calls": 0, "unknown_calls": 0,
                    "pending_calls": 0, "failed_calls": 0, "reported_tokens": 0,
                    "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                    "cache_write_tokens": 0, "cache_read_unknown": 0,
                    "cache_write_unknown": 0, "prompt_bytes": 0})
                group["calls"] += 1
                group["prompt_bytes"] += row["prompt_bytes"]
                group["pending_calls"] += row["outcome"] == "pending"
                group["failed_calls"] += row["outcome"] == "failed"
                usage = _validated_usage(json.loads(row["usage"]) if row["usage"] else None, row["provider"])
                if usage is None:
                    group["unknown_calls"] += 1
                    continue
                group["reported_tokens"] += usage["total"]
                for key in ("input", "output", "cache_read", "cache_write"):
                    value = usage[key]
                    if value is None:
                        group[key + "_unknown"] += 1
                    else:
                        group[key + "_tokens"] += value
        groups = list(totals.values())
        return {"scope": "recorded_clone_invocations", "groups": groups,
                "calls": sum(g["calls"] for g in groups),
                "reported_total": sum(g["reported_tokens"] for g in groups),
                "unknown_calls": sum(g["unknown_calls"] for g in groups),
                "pending_calls": sum(g["pending_calls"] for g in groups),
                "complete_telemetry": bool(groups) and not any(g["unknown_calls"] for g in groups),
                "billing": "unverified", "historical_coverage": "since_accounting_enabled",
                "accepted_work": self.accepted_work()}


    def accepted_work(self):
        """Historical verified integration events and all observed cohort costs.

        Not a current readiness check, causal comparison or billing estimate.
        Earlier unclassified calls and untracked completions are disclosed.
        """
        with AgentRegistry(self.shared)._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS usage_acceptances (
                lease_sha256 TEXT PRIMARY KEY, body TEXT NOT NULL)""")
            accepted = [json.loads(row[0]) for row in db.execute("SELECT body FROM usage_acceptances")]
        groups, runs = {}, {}
        unclassified = 0
        with self._connect() as db:
            for row in db.execute("""SELECT c.run, c.provider, c.usage, k.mode, k.config
                    FROM calls c LEFT JOIN call_cohorts k ON c.id=k.id"""):
                if row["mode"] not in ("sequential", "wave"):
                    unclassified += 1
                    continue
                key = (row["mode"], row["config"])
                group = groups.setdefault(key, {"mode": key[0], "settings_sha256": key[1],
                    "calls": 0, "unknown_calls": 0, "reported_tokens": 0,
                    "accepted_assignments": 0, "untracked_acceptances": 0})
                group["calls"] += 1
                runs.setdefault(row["run"], set()).add(key)
                usage = _validated_usage(json.loads(row["usage"]) if row["usage"] else None, row["provider"])
                if usage is None:
                    group["unknown_calls"] += 1
                else:
                    group["reported_tokens"] += usage["total"]
        untracked = 0
        for item in accepted:
            key = (item["mode"], item["settings_sha256"])
            if not item["runs"] or any(runs.get(run) != {key} for run in item["runs"]):
                untracked += 1
                if key in groups:
                    groups[key]["untracked_acceptances"] += 1
                continue
            groups[key]["accepted_assignments"] += 1
        for group in groups.values():
            count = group["accepted_assignments"]
            group["tokens_per_accepted_assignment"] = (
                group["reported_tokens"] / count if count and not group["unknown_calls"]
                and not group["untracked_acceptances"] else None)
        return {"cohorts": [groups[key] for key in sorted(groups)],
                "unclassified_calls": unclassified, "untracked_acceptances": untracked,
                "scope": "historical_integrations_since_attribution_enabled",
                "comparable": False}


def _validated_usage(usage, provider):
    if not isinstance(usage, dict) or usage.get("provider") != provider:
        return None
    keys = ("input", "output", "total", "cache_read", "cache_write")
    values = {key: usage.get(key) for key in keys}
    for key, value in values.items():
        if key.startswith("cache_") and value is None:
            continue
        if type(value) is not int or not 0 <= value <= 10**12:
            return None
    expected = values["input"] + values["output"]
    if provider == "claude":
        expected += (values["cache_read"] or 0) + (values["cache_write"] or 0)
    elif (values["cache_read"] or 0) > values["input"]:
        return None
    if expected != values["total"]:
        return None
    return {"provider": provider, **values}
