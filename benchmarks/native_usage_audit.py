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
            "unknown_usage_messages": 0}


def audit(directory, since, until):
    if not directory.is_dir() or not since < until:
        raise ValueError("Choose a Claude project transcript directory and a valid time range")
    messages = {}
    tools = {}
    malformed = missing_id = bad_time = conflicts = 0
    files = [(path, "main", path.stem) for path in sorted(directory.glob("*.jsonl"))
             if path.is_file() and not path.is_symlink()]
    for path, _, session in list(files):
        subagents = path.with_suffix("") / "subagents"
        if subagents.is_symlink() or subagents.parent.is_symlink():
            continue
        files.extend((child, "agent", session) for child in sorted(subagents.glob("agent-*.jsonl"))
                     if child.is_file() and not child.is_symlink())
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
                        tools[tool_id] = (stamp, session, kind, path, "dispatch", fingerprint)
                    elif name == "SendMessage":
                        tools[tool_id] = (stamp, session, kind, path, "message", None)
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
                    {"messages": 0, "known_usage_messages": 0, **dict.fromkeys(TOKEN_FIELDS, 0)})
        group["messages"] += 1
        if tokens is None:
            bucket["unknown_usage_messages"] += 1
        else:
            group["known_usage_messages"] += 1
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
            key = (period, session, value)
            if value is not None and key in prompts:
                bucket["repeated_exact_prompts"] += 1
            if value is not None:
                prompts.add(key)
        elif event == "message":
            bucket["agent_messages"] += 1
        else:
            edits[(period, session, value)].add(path)
    for (period, _, _), agents in edits.items():
        if len(agents) > 1:
            buckets[period]["shared_agent_edit_paths"] += 1
    return {"format": 1, "scope": "local_native_transcript_observations",
            "files": dict(Counter(kind for _, kind, _ in files)),
            "coverage": {"malformed_lines": malformed, "missing_message_ids_in_window": missing_id,
                         "undated_assistant_rows": bad_time, "replayed_identity_conflicts": conflicts},
            "hours": dict(sorted(buckets.items())),
            "limitations": ["Observed token fields are not subscription quota or billing",
                            "Incomplete logs, headless sessions and unrecognized tool formats may be missing",
                            "Same-hour exact prompts or shared edit paths are warning signs, not proof of wasted work",
                            "Edit attempts include failed edits; shell edits and path aliases are not resolved",
                            "Time buckets use first recorded message timestamps and the latest available usage snapshot"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Claude project directory containing session JSONL files")
    parser.add_argument("--since", help="Offset-aware ISO timestamp; defaults to last 48 hours")
    parser.add_argument("--until", help="Offset-aware ISO timestamp; defaults to now")
    args = parser.parse_args()
    until = timestamp(args.until) if args.until else datetime.now(timezone.utc)
    since = timestamp(args.since) if args.since else (until - timedelta(hours=48) if until else None)
    if since is None or until is None:
        parser.error("Timestamps require an explicit UTC offset")
    try:
        print(json.dumps(audit(args.directory, since, until), indent=2))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Audit failed: {type(exc).__name__}\n")


if __name__ == "__main__":
    main()
