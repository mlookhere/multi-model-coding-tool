"""Clone-wide invocation accounting, including interrupted and unknown calls."""
from contextlib import closing, contextmanager
import json
import math
import re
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
                db.execute("""CREATE TABLE IF NOT EXISTS usage_budget (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    ceiling INTEGER NOT NULL CHECK(ceiling>0))""")
                db.execute("""CREATE TABLE IF NOT EXISTS budget_changes (
                    id TEXT PRIMARY KEY, changed REAL NOT NULL,
                    previous INTEGER, ceiling INTEGER)""")
                db.execute("""CREATE TABLE IF NOT EXISTS usage_reconciliations (
                    id TEXT PRIMARY KEY, reconciled REAL NOT NULL,
                    prior_outcome TEXT NOT NULL, outcome TEXT NOT NULL)""")
                yield db
        except sqlite3.Error as exc:
            raise Blocked(f"Usage database operation failed: {exc}") from exc

    @staticmethod
    def _ceiling(db):
        row = db.execute("SELECT ceiling FROM usage_budget WHERE singleton=1").fetchone()
        return row[0] if row else None

    @staticmethod
    def _budget_state(db, ceiling):
        total = unknown = pending = 0
        for row in db.execute("SELECT provider, outcome, usage FROM calls"):
            usage = _validated_usage(json.loads(row["usage"]) if row["usage"] else None, row["provider"])
            pending += row["outcome"] == "pending"
            if usage is None:
                unknown += 1
            else:
                total += usage["total"]
        return {"ceiling": ceiling, "reported_total": total, "unknown_calls": unknown,
                "pending_calls": pending,
                "remaining": max(0, ceiling - total) if ceiling is not None and not unknown else None,
                "enforcement": "reported_tokens_soft_ceiling",
                "coverage": "recorded_clone_invocations"}

    def budget(self):
        with self._connect() as db:
            db.execute("BEGIN")
            ceiling = self._ceiling(db)
            return self._budget_state(db, ceiling) if ceiling is not None else None

    def change_budget(self, ceiling, *, confirmed=False):
        """Explicitly change the clone-wide ceiling without erasing any usage."""
        if confirmed is not True:
            raise Blocked("Budget changes require explicit confirmation")
        if ceiling is not None and (type(ceiling) is not int or not 1 <= ceiling <= 10**15):
            raise Blocked("Clone budget must be an integer from 1 to 10^15")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self._ceiling(db)
            if db.execute("SELECT 1 FROM calls WHERE outcome='pending' LIMIT 1").fetchone():
                raise Blocked("Cannot change clone budget while invocations are pending")
            if ceiling is None:
                db.execute("DELETE FROM usage_budget WHERE singleton=1")
            else:
                db.execute("INSERT INTO usage_budget VALUES (1, ?) ON CONFLICT(singleton) DO UPDATE SET ceiling=excluded.ceiling", (ceiling,))
            db.execute("INSERT INTO budget_changes VALUES (?, ?, ?, ?)",
                       (uuid4().hex, time.time(), previous, ceiling))
            return self._budget_state(db, ceiling)

    @staticmethod
    def _check_budget(db, *, wave=False):
        ceiling = UsageLedger._ceiling(db)
        if ceiling is None:
            return
        if wave:
            raise Blocked("Clone budget requires sequential execution")
        state = UsageLedger._budget_state(db, ceiling)
        if state["unknown_calls"]:
            raise Blocked("Clone budget blocked by unknown or pending usage")
        if state["reported_total"] >= ceiling:
            raise Blocked("Clone reported-token budget exhausted")

    def check_available(self, *, wave=False):
        with self._connect() as db:
            db.execute("BEGIN")
            self._check_budget(db, wave=wave)

    def begin(self, run, label, role, settings, prompt_bytes, *, mode="unclassified"):
        """Commit a pending record BEFORE invoking a provider; never retry an ID."""
        call_id = uuid4().hex
        model = settings.models[role]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_budget(db, wave=(mode == "wave"))
            db.execute("""INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'pending', NULL)""",
                       (call_id, str(run.resolve()), label, role, settings.provider,
                        profile_key(settings), model.name, model.effort, prompt_bytes, time.time()))
            db.execute("INSERT INTO call_cohorts VALUES (?, ?, ?)",
                       (call_id, mode, settings_digest(settings)))
        return call_id

    def pending(self, *, limit=100, after=""):
        """Bounded diagnostic listing; recorded state is not process liveness."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise Blocked("Pending usage limit must be 1–100")
        if not isinstance(after, str) or (after and not re.fullmatch(r"[0-9a-f]{32}", after)):
            raise Blocked("Invalid pending usage cursor")
        with self._connect() as db:
            rows = db.execute("""SELECT id, run, label, provider, role, model, effort, started
                FROM calls WHERE outcome='pending' AND id>? ORDER BY id LIMIT ?""",
                (after, limit + 1)).fetchall()
        return {"items": [dict(row) for row in rows[:limit]],
                "next_after": rows[limit - 1]["id"] if len(rows) > limit else None,
                "liveness": "unverified"}

    def reconcile_interrupted(self, call_id, *, confirmed_stopped=False):
        """Record a stopped pending invocation as unknown, never zero or accepted."""
        if confirmed_stopped is not True:
            raise Blocked("Usage reconciliation requires stopped confirmation")
        if not isinstance(call_id, str) or not re.fullmatch(r"[0-9a-f]{32}", call_id):
            raise Blocked("Invalid usage invocation ID")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            updated = db.execute("""UPDATE calls SET outcome='interrupted', finished=?
                WHERE id=? AND outcome='pending' AND usage IS NULL AND finished IS NULL""",
                (now, call_id))
            if updated.rowcount != 1:
                raise Blocked("Usage invocation is not pending")
            db.execute("INSERT INTO usage_reconciliations VALUES (?, ?, 'pending', 'interrupted')",
                       (call_id, now))
        return {"id": call_id, "outcome": "interrupted", "usage": None,
                "liveness": "operator_confirmed_stopped"}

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
            ceiling = self._ceiling(db)
            if ceiling is not None:
                state = self._budget_state(db, ceiling)
                if state["unknown_calls"]:
                    return "Clone budget blocked by unknown or pending usage"
                if state["reported_total"] > ceiling:
                    return "Clone reported-token budget exceeded"
            return None

    def summary(self, settings=None):
        """All tracked calls, not just successful or approved work."""
        totals = {}
        with self._connect() as db:
            for row in db.execute("SELECT provider, role, model, effort, outcome, usage, prompt_bytes FROM calls"):
                key = (row["provider"], row["role"], row["model"], row["effort"])
                group = totals.setdefault(key, {"provider": key[0], "role": key[1],
                    "model": key[2], "effort": key[3], "calls": 0, "unknown_calls": 0,
                    "pending_calls": 0, "failed_calls": 0, "interrupted_calls": 0, "reported_tokens": 0,
                    "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                    "cache_write_tokens": 0, "cache_read_unknown": 0,
                    "cache_write_unknown": 0, "prompt_bytes": 0})
                group["calls"] += 1
                group["prompt_bytes"] += row["prompt_bytes"]
                group["pending_calls"] += row["outcome"] == "pending"
                group["failed_calls"] += row["outcome"] == "failed"
                group["interrupted_calls"] += row["outcome"] == "interrupted"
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
                "accepted_work": self.accepted_work(settings), "budget": self.budget()}


    def accepted_work(self, settings=None):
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
        weights = settings.routing_weights if settings else {}
        weighted_config = settings_digest(settings) if weights else None
        if weights and (set(weights) != {"worker", "specialist", "frontier"}
                        or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                               for v in weights.values())):
            raise Blocked("Invalid usage role weights")
        with self._connect() as db:
            for row in db.execute("""SELECT c.id, c.run, c.provider, c.role, c.usage, k.mode, k.config
                    FROM calls c LEFT JOIN call_cohorts k ON c.id=k.id"""):
                if row["mode"] not in ("sequential", "wave"):
                    unclassified += 1
                    continue
                key = (row["mode"], row["config"])
                group = groups.setdefault(key, {"mode": key[0], "settings_sha256": key[1],
                    "calls": 0, "unknown_calls": 0, "reported_tokens": 0,
                    "accepted_assignments": 0, "untracked_acceptances": 0,
                    "role_tokens": {"worker": 0, "specialist": 0, "frontier": 0}})
                group["calls"] += 1
                usage = _validated_usage(json.loads(row["usage"]) if row["usage"] else None, row["provider"])
                runs.setdefault(row["run"], {})[row["id"]] = (key, row["role"], usage)
                if usage is None:
                    group["unknown_calls"] += 1
                else:
                    group["reported_tokens"] += usage["total"]
                    group["role_tokens"][row["role"]] += usage["total"]
        untracked = 0
        for item in accepted:
            key = (item["mode"], item["settings_sha256"])
            coverage = item.get("coverage", {})
            if (not item["runs"] or set(coverage) != set(item["runs"])
                    or any(not _covered(runs.get(run, {}), coverage[run], key)
                           for run in item["runs"])):
                untracked += 1
                if key in groups:
                    groups[key]["untracked_acceptances"] += 1
                continue
            groups[key]["accepted_assignments"] += 1
        for group in groups.values():
            count = group["accepted_assignments"]
            complete = count and not group["unknown_calls"] and not group["untracked_acceptances"]
            group["tokens_per_accepted_assignment"] = group["reported_tokens"] / count if complete else None
            weighted = (sum(weights[role] * tokens for role, tokens in group["role_tokens"].items())
                        if group["settings_sha256"] == weighted_config else None)
            group["weighted_reported_usage"] = weighted
            group["weighted_usage_per_accepted_assignment"] = (
                weighted / count if complete and weighted is not None else None)
        return {"cohorts": [groups[key] for key in sorted(groups)],
                "unclassified_calls": unclassified, "untracked_acceptances": untracked,
                "scope": "historical_integrations_since_attribution_enabled",
                "comparable": False}


def report_coverage(report):
    """Expected call IDs and telemetry from already verified approval evidence."""
    calls = report.get("usage", {}).get("calls", [])
    if not isinstance(calls, list) or not calls:
        return None
    expected = {}
    for call in calls:
        if not isinstance(call, dict):
            return None
        key = call.get("invocation_id")
        if (not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key)
                or key in expected or call.get("role") not in ("worker", "specialist", "frontier")):
            return None
        usage = call.get("usage")
        expected[key] = {"role": call["role"],
                         "usage": _validated_usage(usage, usage.get("provider")) if isinstance(usage, dict) else None}
    return expected


def _covered(actual, expected, key):
    if not expected or set(actual) != set(expected):
        return False
    return all(actual[call_id] == (key, value["role"], value["usage"])
               for call_id, value in expected.items())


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
