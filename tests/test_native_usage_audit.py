import importlib.util
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / "benchmarks" / "native_usage_audit.py"
spec = importlib.util.spec_from_file_location("native_usage_audit", path)
audit_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit_module)


class NativeUsageAuditTests(unittest.TestCase):
    def test_deduplicates_streams_and_flags_overlap_without_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agents = root / "session" / "subagents"
            agents.mkdir(parents=True)
            def tool(identifier, name, data):
                return {"type": "tool_use", "id": identifier, "name": name, "input": data}
            def row(identifier, model, count, blocks):
                return {"type": "assistant", "timestamp": "2026-12-28T12:10:00+00:00",
                        "message": {"id": identifier, "model": model,
                            "usage": {"input_tokens": 5, "output_tokens": count,
                                      "cache_creation_input_tokens": 10, "cache_read_input_tokens": 20},
                            "content": blocks}}
            def write(file, rows):
                file.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            dispatch = [tool("t1", "Agent", {"prompt": "private task"}),
                        tool("t2", "Agent", {"prompt": "private task"})]
            write(root / "session.jsonl", [row("m1", "claude-opus", 1, dispatch),
                                           row("m1", "claude-opus", 4, dispatch)])
            write(agents / "agent-1.jsonl", [row("m2", "claude-haiku", 6,
                   [tool("e1", "Edit", {"file_path": "secret.py"})])])
            write(agents / "agent-2.jsonl", [row("m3", "claude-haiku", 8,
                   [tool("e2", "Write", {"file_path": "secret.py"})])])
            result = audit_module.audit(root, audit_module.timestamp("2026-12-28T12:00:00+00:00"),
                                        audit_module.timestamp("2026-12-28T13:00:00+00:00"))
            bucket = next(iter(result["hours"].values()))
            self.assertEqual(bucket["models"]["main/claude-opus"]["messages"], 1)
            self.assertEqual(bucket["models"]["main/claude-opus"]["output_tokens"], 4)
            self.assertEqual(bucket["models"]["agent/claude-haiku"]["output_tokens"], 14)
            self.assertEqual(bucket["agent_dispatches"], 2)
            self.assertEqual(bucket["repeated_exact_prompts"], 1)
            self.assertEqual(bucket["shared_agent_edit_paths"], 1)
            self.assertNotIn("secret.py", json.dumps(result))
            self.assertNotIn("private task", json.dumps(result))

    def test_unknown_usage_and_missing_identity_are_not_invented(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            row = {"type": "assistant", "timestamp": "2026-12-28T12:00:00+00:00",
                   "message": {"id": "m", "model": "claude-opus", "usage": {"input_tokens": 10}}}
            anonymous = {**row, "message": {"model": "claude-opus"}}
            (root / "session.jsonl").write_text(json.dumps(row) + "\n" + json.dumps(anonymous)
                                                + "\ninvalid", encoding="utf-8")
            result = audit_module.audit(root, audit_module.timestamp("2026-12-28T12:00:00+00:00"),
                                         audit_module.timestamp("2026-12-28T13:00:00+00:00"))
            self.assertEqual(next(iter(result["hours"].values()))["unknown_usage_messages"], 1)
            self.assertEqual(result["coverage"]["missing_message_ids_in_window"], 1)
            self.assertEqual(result["coverage"]["malformed_lines"], 1)


    def test_context_sizes_and_explicit_reuse_signals_do_not_infer_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def tool(identifier, name, data):
                return {"type": "tool_use", "id": identifier, "name": name, "input": data}
            row = {"type": "assistant", "timestamp": "2026-12-28T12:10:00+00:00",
                   "message": {"id": "m", "model": "claude-opus",
                       "usage": {"input_tokens": 100, "output_tokens": 200,
                                 "cache_read_input_tokens": 100000,
                                 "cache_creation_input_tokens": 300},
                       "content": [
                           tool("a", "Agent", {"prompt": "private", "fork_context": True}),
                           tool("b", "Task", {"resume": "secret-agent-id", "prompt": "delta"}),
                           tool("c", "Agent", {}),
                           tool("d", "SendMessage", {"to": "secret-agent-id", "message": "fix"}),
                       ]}}
            (root / "session.jsonl").write_text(json.dumps(row) + "\n" + json.dumps(row),
                                               encoding="utf-8")
            result = audit_module.audit(root, audit_module.timestamp("2026-12-28T12:00:00+00:00"),
                                        audit_module.timestamp("2026-12-28T13:00:00+00:00"))
            bucket = next(iter(result["hours"].values()))
            self.assertEqual(result["format"], 2)
            self.assertEqual(bucket["agent_dispatches"], 3)
            self.assertEqual(bucket["explicit_resume_dispatches"], 1)
            self.assertEqual(bucket["explicit_fork_dispatches"], 1)
            self.assertEqual(bucket["dispatches_without_prompt"], 1)
            self.assertEqual(bucket["agent_prompt_bytes"], 12)
            self.assertEqual(bucket["agent_messages"], 1)
            self.assertEqual(bucket["message_bytes"], 3)
            group = bucket["models"]["main/claude-opus"]
            self.assertEqual(group["max_recorded_input_tokens"], 100400)
            self.assertEqual(group["requests_at_least_100k_input"], 1)
            for secret in ("secret-agent-id", "private", "delta"):
                self.assertNotIn(secret, json.dumps(result))


    def test_summary_aggregates_without_double_counting_peak_or_unknowns(self):
        start = audit_module.timestamp("2026-12-28T12:00:00+00:00")
        end = audit_module.timestamp("2026-12-28T14:00:00+00:00")
        first, second = audit_module.new_bucket(), audit_module.new_bucket()
        for bucket, peak in ((first, 100000), (second, 200000)):
            bucket["agent_dispatches"] = 1
            bucket["unknown_usage_messages"] = 1
            bucket["models"]["agent/haiku"] = {
                "messages": 2, "known_usage_messages": 1,
                "input_tokens": 100, "output_tokens": 25,
                "cache_read_input_tokens": peak - 100,
                "cache_creation_input_tokens": 0,
                "max_recorded_input_tokens": peak,
                "requests_at_least_100k_input": 1}
        result = audit_module.summarize(
            {"format": 2, "hours": {"first": first, "second": second},
             "coverage": {"malformed_lines": 1}}, start, end)
        observed = result["observed"]
        group = observed["models"]["agent/haiku"]
        self.assertEqual(observed["agent_dispatches"], 2)
        self.assertEqual(observed["unknown_usage_messages"], 2)
        self.assertEqual(group["messages"], 4)
        self.assertEqual(group["known_usage_messages"], 2)
        self.assertEqual(group["max_recorded_input_tokens"], 200000)
        self.assertEqual(group["mean_recorded_input_tokens"], 150000)
        self.assertEqual(group["output_tokens"], 50)
        self.assertEqual(result["window"]["duration_seconds"], 7200)
        self.assertEqual(result["coverage"]["malformed_lines"], 1)
        self.assertNotIn("hours", result)
        empty = audit_module.summarize({"hours": {}}, start, end)
        self.assertEqual(empty["observed"]["models"], {})


    def test_all_projects_keeps_session_overlap_separate_and_deduplicates_replays(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def row(identifier, tool_id):
                return {"type": "assistant", "timestamp": "2026-12-28T12:10:00+00:00",
                        "message": {"id": identifier, "model": "claude-haiku",
                            "usage": dict.fromkeys(audit_module.TOKEN_FIELDS, 10),
                            "content": [{"type": "tool_use", "id": tool_id, "name": "Edit",
                                         "input": {"file_path": "secret.py"}}]}}
            for name, identifier in (("private-project-a", "a"), ("private-project-b", "b")):
                project = root / name
                agents = project / "same-session-name" / "subagents"
                agents.mkdir(parents=True)
                (project / "same-session-name.jsonl").write_text(json.dumps(row("shared", "shared-tool")),
                                                                 encoding="utf-8")
                (agents / "agent-1.jsonl").write_text(json.dumps(row(identifier, identifier)),
                                                       encoding="utf-8")
            start = audit_module.timestamp("2026-12-28T12:00:00+00:00")
            end = audit_module.timestamp("2026-12-28T13:00:00+00:00")
            result = audit_module.audit(root, start, end, all_projects=True)
            summary = audit_module.summarize(result, start, end)
            self.assertEqual(result["project_directories_scanned"], 2)
            self.assertEqual(result["files"], {"main": 2, "agent": 2})
            self.assertEqual(summary["observed"]["models"]["main/claude-haiku"]["messages"], 1)
            self.assertEqual(summary["observed"]["models"]["agent/claude-haiku"]["messages"], 2)
            self.assertEqual(summary["observed"]["shared_agent_edit_paths"], 0)
            self.assertNotIn("private-project", json.dumps(summary))
            self.assertNotIn("secret.py", json.dumps(summary))
            single = audit_module.audit(root / "private-project-a", start, end)
            self.assertEqual(single["project_directories_scanned"], 1)
            self.assertEqual(single["files"], {"main": 1, "agent": 1})


    def test_save_report_prints_only_local_path_and_preserves_previous_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects = root / "projects"
            projects.mkdir()
            argv = ["native_usage_audit.py", str(projects), "--all-projects",
                    "--summary-only", "--save-report", "--since",
                    "2026-12-28T12:00:00Z", "--until", "2026-12-28T13:00:00Z"]
            saved = []
            for _ in range(2):
                stdout = io.StringIO()
                with patch.object(audit_module.Path, "home", return_value=root), \
                        patch("sys.argv", argv), redirect_stdout(stdout):
                    audit_module.main()
                response = json.loads(stdout.getvalue())
                self.assertEqual(set(response), {"status", "report"})
                self.assertEqual(response["status"], "saved")
                report = Path(response["report"])
                self.assertEqual(report.parent, root)
                self.assertTrue(report.name.startswith("frontier-usage-"))
                self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["observed"]["models"], {})
                saved.append(report)
            self.assertNotEqual(*saved)
            self.assertTrue(all(report.is_file() for report in saved))
