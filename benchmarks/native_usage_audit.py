"""Offline, content-free summary of recorded Claude Code native session usage.

Local transcript format is best-effort, not an official quota export. No model
calls, network, settings edits or transcript content in the resulting report.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens")
MODEL = re.compile(r"^[a-zA-Z0-9_.:\[\]-]{1,100}$")


def timestamp(value):
    try:
        result = datetime.fromisoformat(value)
        return result.astimezone(timezone.utc) if result.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def hour(value):
    return value.replace(minute=0, second=0, microsecond=0).astimezone().isoformat()


def new_bucket():
    return {"models": {}, "agent_dispatches": 0, "repeated_exact_prompts": 0,
            "agent_messages": 0, "shared_agent_edit_paths": 0,
            "unknown_usage_messages": 0, "explicit_resume_dispatches": 0,
            "explicit_fork_dispatches": 0, "agent_prompt_bytes": 0,
            "dispatches_without_prompt": 0, "message_bytes": 0}


def _linked(path):
    info = path.lstat()
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0)
                    & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)))


def audit(directory, since, until, *, all_projects=False):
    if not directory.is_dir() or _linked(directory) or not since < until:
        raise ValueError("Choose a local Claude transcript directory and a valid time range")
    projects = ([path for path in sorted(directory.iterdir())
                 if path.is_dir() and not _linked(path)] if all_projects else [directory])
    messages = {}
    tools = {}
    malformed = missing_id = bad_time = conflicts = 0
    files = [(path, "main", path.with_suffix("")) for project in projects
             for path in sorted(project.glob("*.jsonl"))
             if path.is_file() and not _linked(path)]
    for path, _, session in list(files):
        subagents = path.with_suffix("") / "subagents"
        if (not subagents.parent.is_dir() or _linked(subagents.parent)
                or not subagents.is_dir() or _linked(subagents)):
            continue
        files.extend((child, "agent", session) for child in sorted(subagents.glob("agent-*.jsonl"))
                     if child.is_file() and not _linked(child))
    for path, kind, session in files:
        with path.open("r", encoding="utf-8-sig", errors="replace") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if not isinstance(row, dict) or row.get("type") != "assistant":
                    continue
                stamp = timestamp(row.get("timestamp"))
                if stamp is None:
                    bad_time += 1
                    continue
                message = row.get("message")
                if not isinstance(message, dict):
                    continue
                message_id = message.get("id")
                if not isinstance(message_id, str) or not message_id:
                    if since <= stamp < until:
                        missing_id += 1
                    continue
                model = message.get("model")
                model = model if isinstance(model, str) and MODEL.fullmatch(model) else "unknown"
                usage = message.get("usage")
                # Claude reports uncached input separately from cache reads/writes.
                tokens = None
                if isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] >= 0
                                                   for k in TOKEN_FIELDS):
                    tokens = tuple(usage[k] for k in TOKEN_FIELDS)
                # Repeated streamed rows and replayed message IDs are not new requests.
                previous = messages.get(message_id)
                if previous is None:
                    messages[message_id] = (stamp, kind, model, tokens, stamp)
                else:
                    first, original_kind, original_model, old_tokens, last = previous
                    if model != original_model or kind != original_kind:
                        conflicts += 1
                    if tokens is not None and (old_tokens is None or stamp >= last):
                        old_tokens, last = tokens, stamp
                    messages[message_id] = (min(first, stamp), original_kind, original_model,
                                            old_tokens, last)
                content = message.get("content")
                if not isinstance(content, list):
                    continue
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    tool_id = block.get("id")
                    name, data = block.get("name"), block.get("input")
                    if not isinstance(tool_id, str) or not isinstance(data, dict) or tool_id in tools:
                        continue
                    if name in ("Agent", "Task"):
                        prompt = data.get("prompt")
                        fingerprint = (hashlib.sha256(" ".join(prompt.split()).encode()).digest()
                                       if isinstance(prompt, str) and prompt.strip() else None)
                        # Explicit fields only; a message to an agent can resume it,
                        # but the transcript does not prove the recipient was stopped.
                        resume = isinstance(data.get("resume"), str) and bool(data["resume"].strip())
                        fork = data.get("fork_context") is True
                        size = len(prompt.encode("utf-8")) if isinstance(prompt, str) else 0
                        tools[tool_id] = (stamp, session, kind, path, "dispatch",
                                          (fingerprint, resume, fork, size))
                    elif name == "SendMessage":
                        body = data.get("message", data.get("content"))
                        size = len(body.encode("utf-8")) if isinstance(body, str) else 0
                        tools[tool_id] = (stamp, session, kind, path, "message", size)
                    elif kind == "agent" and name in ("Edit", "Write", "MultiEdit"):
                        target = data.get("file_path")
                        if isinstance(target, str) and target:
                            target = os.path.normcase(os.path.normpath(target))
                            tools[tool_id] = (stamp, session, kind, path, "edit", target)
    buckets = defaultdict(new_bucket)
    for stamp, kind, model, tokens, _ in messages.values():
        if not since <= stamp < until:
            continue
        bucket = buckets[hour(stamp)]
        group = bucket["models"].setdefault(kind + "/" + model,
                    {"messages": 0, "known_usage_messages": 0,
                     "max_recorded_input_tokens": 0, "requests_at_least_100k_input": 0,
                     **dict.fromkeys(TOKEN_FIELDS, 0)})
        group["messages"] += 1
        if tokens is None:
            bucket["unknown_usage_messages"] += 1
        else:
            group["known_usage_messages"] += 1
            input_total = tokens[0] + tokens[2] + tokens[3]
            group["max_recorded_input_tokens"] = max(group["max_recorded_input_tokens"], input_total)
            group["requests_at_least_100k_input"] += input_total >= 100_000
            for key, count in zip(TOKEN_FIELDS, tokens):
                group[key] += count
    prompts = set()
    edits = defaultdict(set)
    for stamp, session, kind, path, event, value in sorted(tools.values(), key=lambda item: item[0]):
        if not since <= stamp < until:
            continue
        period = hour(stamp)
        bucket = buckets[period]
        if event == "dispatch":
            bucket["agent_dispatches"] += 1
            fingerprint, resume, fork, size = value
            bucket["explicit_resume_dispatches"] += resume
            bucket["explicit_fork_dispatches"] += fork
            bucket["agent_prompt_bytes"] += size
            bucket["dispatches_without_prompt"] += fingerprint is None
            key = (period, session, fingerprint)
            if fingerprint is not None and key in prompts:
                bucket["repeated_exact_prompts"] += 1
            if fingerprint is not None:
                prompts.add(key)
        elif event == "message":
            bucket["agent_messages"] += 1
            bucket["message_bytes"] += value
        else:
            edits[(period, session, value)].add(path)
    for (period, _, _), agents in edits.items():
        if len(agents) > 1:
            buckets[period]["shared_agent_edit_paths"] += 1
    return {"format": 2, "scope": "local_native_transcript_observations",
            "files": dict(Counter(kind for _, kind, _ in files)),
            "selection": "all_local_project_directories" if all_projects else "single_project_directory",
            "project_directories_scanned": len(projects),
            "coverage": {"malformed_lines": malformed, "missing_message_ids_in_window": missing_id,
                         "undated_assistant_rows": bad_time, "replayed_identity_conflicts": conflicts},
            "hours": dict(sorted(buckets.items())),
            "limitations": ["Observed token fields are not subscription quota or billing",
                            "Incomplete logs, headless sessions and unrecognized tool formats may be missing",
                            "Same-hour exact prompts or shared edit paths are warning signs, not proof of wasted work",
                            "Edit attempts include failed edits; shell edits and path aliases are not resolved",
                            "Time buckets use first recorded message timestamps and the latest available usage snapshot",
                            "Explicit resume/fork flags describe observed tool arguments only; SendMessage may resume an agent, not all host variants expose flags",
                            "Input size includes cached and uncached input; threshold is descriptive, not a waste or quota estimate"]}


def summarize(report, since, until):
    """Collapse hourly observations, preserving maxima and unknown coverage."""
    total = new_bucket()
    for bucket in report["hours"].values():
        for key, value in bucket.items():
            if key != "models":
                total[key] += value
                continue
            for model, group in value.items():
                accumulated = total["models"].setdefault(model, dict.fromkeys(group, 0))
                for field, count in group.items():
                    if field == "max_recorded_input_tokens":
                        accumulated[field] = max(accumulated[field], count)
                    else:
                        accumulated[field] += count
    for group in total["models"].values():
        known = group["known_usage_messages"]
        input_total = sum(group[key] for key in TOKEN_FIELDS if key != "output_tokens")
        group["mean_recorded_input_tokens"] = round(input_total / known, 1) if known else None
    return {**{key: value for key, value in report.items() if key != "hours"},
            "window": {"since": since.isoformat(), "until": until.isoformat(),
                       "duration_seconds": (until - since).total_seconds()},
            "observed": total}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?",
                        help="One project transcript directory, or projects root with --all-projects")
    parser.add_argument("--all-projects", action="store_true",
                        help="Explicitly scan all immediate local project directories (aggregate counts only)")
    parser.add_argument("--since", help="Offset-aware ISO timestamp; defaults to last 48 hours")
    parser.add_argument("--until", help="Offset-aware ISO timestamp; defaults to now")
    parser.add_argument("--save-report", action="store_true",
                        help="Save a new report in the local home directory; print only its path")
    parser.add_argument("--summary-only", action="store_true",
                        help="Report bounded-by-model totals instead of hourly detail")
    parser.add_argument("--baseline-since", help="Optional earlier interval start")
    parser.add_argument("--baseline-until", help="Optional earlier interval end")
    args = parser.parse_args()
    if args.directory is None:
        if not args.all_projects:
            parser.error("Choose one project directory or explicitly request --all-projects")
        args.directory = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    until = timestamp(args.until) if args.until else datetime.now(timezone.utc)
    since = timestamp(args.since) if args.since else (until - timedelta(hours=48) if until else None)
    if since is None or until is None:
        parser.error("Timestamps require an explicit UTC offset")
    baseline = None
    if args.baseline_since is not None or args.baseline_until is not None:
        start, end = timestamp(args.baseline_since), timestamp(args.baseline_until)
        if start is None or end is None or not start < end <= since:
            parser.error("Baseline requires two offset-aware timestamps in a non-overlapping earlier interval")
        baseline = (start, end)
    try:
        report = audit(args.directory, since, until, all_projects=args.all_projects)
        if baseline is not None:
            start, end = baseline
            result = {"baseline": summarize(audit(args.directory, start, end, all_projects=args.all_projects), start, end),
                      "current": summarize(report, since, until),
                      "comparison": "observed intervals only; not matched-work or subscription quota evidence"}
        elif args.summary_only:
            result = summarize(report, since, until)
        else:
            result = report
        if args.save_report:
            report_path = Path.home() / ("frontier-usage-" + uuid4().hex + ".json")
            # Exclusive creation avoids overwriting existing reports or following a link.
            with report_path.open("x", encoding="utf-8") as stream:
                json.dump(result, stream, indent=2)
                stream.write("\n")
            print(json.dumps({"status": "saved", "report": str(report_path)}))
        else:
            print(json.dumps(result, indent=2))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Audit failed: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
