import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from frontier.config import Action, Blocked, DEFAULTS, Settings, read_settings
from frontier.engine import Engine, payload, gate_context, verify
from frontier.providers import (PLAN, REVIEW, WORK, REQUIRED_FLAGS, Provider, Response,
                                help_check, identity_status, normalize_usage, parse_claude,
                                parse_codex, validate)
from frontier.repository import evidence, exclusive_run, file_digest, head, state_dir
from frontier.tools import automation_cost, compact_diagnostics, excerpt


def write_json(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True).stdout


def usage():
    return {"total": 10, "input": 8, "output": 2, "provider": "codex",
            "cache_read": 0, "cache_write": None}


class FakeProvider:
    def __init__(self, reject=0, blockers=0, missing_usage=False, mutate_review=False, action='none'):
        self.roles = []
        self.reject = reject
        self.blockers = blockers
        self.missing_usage = missing_usage
        self.mutate_review = mutate_review
        self.action = action
        self.prompts = []
        self.changing_repairs = True
        self.implementation_count = 0

    def invoke(self, role, prompt, spec, root, logs, call, readonly):
        self.roles.append(role)
        self.prompts.append(prompt)
        if spec == PLAN:
            assert readonly
            data = {"work_order": "Write correct value", "acceptance": ["Value equals good"], "risks": [], "action": self.action,
                    "context_files": [], "context_notes": []}
        elif spec == WORK:
            assert not readonly
            self.implementation_count += 1
            (root / "value.txt").write_text("good", encoding="utf-8")
            if self.changing_repairs and self.implementation_count > 1:
                (root / "repair.txt").write_text(str(self.implementation_count), encoding="utf-8")
            data = {"summary": "Updated", "blockers": ["needs repair"] if self.blockers else []}
            self.blockers = max(0, self.blockers - 1)
        elif spec == REVIEW:
            assert readonly and "good" in prompt
            if self.mutate_review:
                (root / "value.txt").write_text("bad", encoding="utf-8")
            data = {"verdict": "REJECTED" if self.reject else "APPROVED",
                    "findings": ["Fix coverage"] if self.reject else []}
            self.reject = max(0, self.reject - 1)
        else:
            raise AssertionError("Unexpected schema")
        return Response(validate(data, spec), None if self.missing_usage else usage())


class RepositoryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        git(self.root, "init")
        git(self.root, "config", "user.email", "test@example.invalid")
        git(self.root, "config", "user.name", "Test")
        (self.root / "value.txt").write_text("old", encoding="utf-8")
        git(self.root, "add", "value.txt")
        git(self.root, "commit", "-m", "baseline")

    def settings(self, code="assert open('value.txt').read() == 'good'", **kwargs):
        return Settings("codex", DEFAULTS["codex"], ((sys.executable, "-c", code),), **kwargs)

    def test_approved_and_stale(self):
        provider = FakeProvider()
        report = Engine(self.root, self.settings(), provider).run("Update value")
        path = Path(report["run"]) / "result.json"
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual(provider.roles, ["frontier", "worker", "frontier"])
        self.assertEqual(report["usage"]["reported_total"], 30)
        self.assertEqual(report["routing"]["attempts"], [{"phase": "initial", "role": "worker",
            "outcome": "approved", "usage": {"worker": 10, "specialist": 0, "frontier": 10}}])
        self.assertTrue(verify(self.root, path))
        (self.root / "value.txt").write_text("different", encoding="utf-8")
        self.assertFalse(verify(self.root, path))

    def test_context_is_stored_only_after_approval_and_reused(self):
        from frontier.repository import state_dir
        class ContextProvider(FakeProvider):
            def invoke(self, role, prompt, spec, root, logs, call, readonly):
                response = super().invoke(role, prompt, spec, root, logs, call, readonly)
                if spec == PLAN:
                    response.data.update(context_files=["architecture.txt"],
                                         context_notes=["Architecture uses a shared parser."])
                return response
        (self.root / "architecture.txt").write_text("shared parser", encoding="utf-8")
        git(self.root, "add", "architecture.txt")
        git(self.root, "commit", "-m", "architecture")
        first = Engine(self.root, self.settings(), ContextProvider()).run("Update architecture parser")
        self.assertEqual(first["status"], "APPROVED")
        self.assertTrue(first["context"]["stored"])
        self.assertTrue((state_dir(self.root) / "context-index.json").exists())
        git(self.root, "add", "value.txt")
        git(self.root, "commit", "-m", "unrelated change")
        provider = ContextProvider()
        second = Engine(self.root, self.settings(), provider).run("Improve architecture parser")
        self.assertEqual(second["context"]["hints_used"], 1)
        self.assertIn("Architecture uses a shared parser.", provider.prompts[0])
        (self.root / "architecture.txt").write_text("new parser", encoding="utf-8")
        git(self.root, "add", "architecture.txt")
        git(self.root, "commit", "-m", "changed dependency")
        provider = ContextProvider()
        third = Engine(self.root, self.settings(), provider).run("Improve architecture parser")
        self.assertEqual(third["context"]["hints_used"], 0)
        self.assertNotIn("Architecture uses a shared parser.", provider.prompts[0])

    def test_failed_run_never_stores_context(self):
        from frontier.repository import state_dir
        provider = FakeProvider()
        original = provider.invoke
        def invoke(role, prompt, spec, root, logs, call, readonly):
            result = original(role, prompt, spec, root, logs, call, readonly)
            if spec == PLAN:
                result.data.update(context_files=["value.txt"], context_notes=["Old value."])
            return result
        provider.invoke = invoke
        result = Engine(self.root, self.settings("raise SystemExit(1)"), provider).run("Value update")
        self.assertEqual(result["status"], "BLOCKED")
        self.assertFalse((state_dir(self.root) / "context-index.json").exists())

    def test_trusted_action_skips_worker_but_not_review(self):
        provider = FakeProvider(action="update")
        settings = self.settings(actions={"update": Action("Set value to good",
            (sys.executable, "-c", "open('value.txt','w').write('good')"))})
        report = Engine(self.root, settings, provider).run("Update value")
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual(provider.roles, ["frontier", "frontier"])
        self.assertEqual(report["actions"][0]["code"], 0)
        self.assertEqual(report["usage"]["reported_total"], 20)

    def test_action_failure_falls_back_to_worker(self):
        provider = FakeProvider(action="update")
        settings = self.settings(actions={"update": Action("Set value",
            (sys.executable, "-c", "raise SystemExit(2)"))})
        report = Engine(self.root, settings, provider).run("Update value")
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual(provider.roles, ["frontier", "worker", "frontier"])
        self.assertEqual(report["actions"][0]["code"], 2)

    def test_economic_filter_hides_unprofitable_action(self):
        from frontier.engine import eligible_actions
        costly = Action("Costly", ("never-run",), {"count": 1, "direct": 10, "setup": 20, "per_run": 1})
        cheap = Action("Cheap", ("allowed",), {"count": 20, "direct": 10, "setup": 20, "per_run": 1})
        available, estimates = eligible_actions({"costly": costly, "cheap": cheap})
        self.assertEqual(set(available), {"cheap"})
        self.assertEqual(estimates["costly"]["decision"], "direct")
        provider = FakeProvider()
        report = Engine(self.root, self.settings(actions={"costly": costly}), provider).run("Update")
        self.assertEqual(report["status"], "APPROVED")
        self.assertNotIn('"costly"', provider.prompts[0])
        self.assertEqual(report["action_economics"]["costly"]["decision"], "direct")

    def test_economically_excluded_action_cannot_be_selected(self):
        action = Action("Costly", ("never-run",), {"count": 1, "direct": 10, "setup": 20, "per_run": 1})
        provider = FakeProvider(action="costly")
        report = Engine(self.root, self.settings(actions={"costly": action}), provider).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(provider.roles, ["frontier"])

    def test_unknown_action_fails_closed(self):
        provider = FakeProvider(action="unregistered")
        report = Engine(self.root, self.settings(), provider).run("Update value")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(provider.roles, ["frontier"])
        self.assertIn("unauthorized", report["reason"])

    def test_failed_provider_call_is_counted_as_unknown(self):
        class FailingProvider:
            def invoke(self, *args):
                raise Blocked("provider failed after invocation")
        report = Engine(self.root, self.settings(), FailingProvider()).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["usage"]["unknown_calls"], 1)
        self.assertEqual(len(report["usage"]["calls"]), 1)
        self.assertGreater(report["usage"]["calls"][0]["prompt_bytes"], 0)

    def test_review_rejection_escalates(self):
        provider = FakeProvider(reject=2)
        report = Engine(self.root, self.settings(), provider).run("Update value")
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual(provider.roles, ["frontier", "worker", "frontier", "worker",
                                          "frontier", "specialist", "frontier"])

    def test_identical_rejected_patch_never_gets_second_review(self):
        provider = FakeProvider(reject=1)
        provider.changing_repairs = False
        report = Engine(self.root, self.settings(), provider).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(provider.roles, ["frontier", "worker", "frontier", "worker", "specialist"])
        self.assertTrue(report["routing"]["attempts"][1]["reused_rejection"])
        self.assertTrue(report["routing"]["attempts"][2]["reused_rejection"])

    def test_protected_file_changes_block_approval_and_verification(self):
        gate = Path(self.tmp.name).parent / ("protected-" + self.root.name + ".txt")
        gate.write_text("original", encoding="utf-8")
        self.addCleanup(gate.unlink, missing_ok=True)
        settings = self.settings(protected_files={str(gate.resolve()): file_digest(gate)})
        report = Engine(self.root, settings, FakeProvider()).run("Update")
        path = Path(report["run"]) / "result.json"
        self.assertTrue(verify(self.root, path))
        gate.write_text("changed", encoding="utf-8")
        self.assertFalse(verify(self.root, path))
        git(self.root, "add", "value.txt")
        git(self.root, "commit", "-m", "update")
        provider = FakeProvider()
        blocked = Engine(self.root, settings, provider).run("Update")
        self.assertEqual(blocked["status"], "BLOCKED")
        self.assertEqual(provider.roles, [])

    def test_protected_file_mutation_by_review_blocks(self):
        gate = Path(self.tmp.name).parent / ("protected-" + self.root.name + ".txt")
        gate.write_text("original", encoding="utf-8")
        self.addCleanup(gate.unlink, missing_ok=True)
        class TamperingProvider(FakeProvider):
            def invoke(self, role, prompt, spec, root, logs, call, readonly):
                response = super().invoke(role, prompt, spec, root, logs, call, readonly)
                if spec == REVIEW:
                    gate.write_text("changed", encoding="utf-8")
                return response
        settings = self.settings(protected_files={str(gate.resolve()): file_digest(gate)})
        report = Engine(self.root, settings, TamperingProvider()).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("Protected acceptance input", report["reason"])

    def test_failed_gate_blocks_review(self):
        provider = FakeProvider()
        report = Engine(self.root, self.settings("raise SystemExit(9)"), provider).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(provider.roles, ["frontier", "worker", "worker", "specialist"])

    def test_worker_blockers_escalate(self):
        provider = FakeProvider(blockers=2)
        report = Engine(self.root, self.settings(), provider).run("Update")
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual(provider.roles, ["frontier", "worker", "worker", "specialist", "frontier"])

    def test_work_order_leaves_commands_to_the_gates(self):
        # A Claude worker has no shell. Asked to run the tests, it reports a blocker
        # for a finished edit, and the gates that would prove the edit never run.
        gate = "assert open('value.txt').read() == 'good'"
        provider = FakeProvider()
        report = Engine(self.root, self.settings(gate), provider).run("Update")
        self.assertEqual(report["status"], "APPROVED")
        self.assertEqual(provider.roles, ["frontier", "worker", "frontier"])
        self.assertEqual(len(report["gates"]), 1)
        self.assertEqual(report["gates"][0]["code"], 0)
        self.assertTrue(verify(self.root, Path(report["run"]) / "result.json"))
        planner, worker = provider.prompts[:2]
        for prompt in (planner, worker):
            self.assertIn("The implementer may have no shell", prompt)
            self.assertIn("The engine runs every configured gate itself", prompt)
        self.assertIn("Never ask the implementer to run", planner)
        self.assertIn(gate, planner)
        self.assertIn("A command you could not run is not a blocker", worker)

    def test_unknown_usage_fails_closed(self):
        provider = FakeProvider(missing_usage=True)
        report = Engine(self.root, self.settings(), provider).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["usage"]["unknown_calls"], 1)
        self.assertEqual(provider.roles, ["frontier"])

    def test_budget_stops_new_invocations(self):
        provider = FakeProvider()
        report = Engine(self.root, self.settings(max_tokens=20), provider).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(provider.roles, ["frontier", "worker"])

    def test_review_mutation_blocks(self):
        report = Engine(self.root, self.settings(), FakeProvider(mutate_review=True)).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("changed during review", report["reason"])

    def test_gate_mutation_blocks(self):
        report = Engine(self.root, self.settings("open('value.txt','w').write('bad')"),
                        FakeProvider()).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("changed", report["reason"])

    def test_dirty_worktree_blocks(self):
        (self.root / "new.txt").write_text("existing", encoding="utf-8")
        with self.assertRaises(Blocked):
            Engine(self.root, self.settings(), FakeProvider()).run("Update")

    def test_untracked_content_and_stage_affect_snapshot(self):
        base = head(self.root)
        initial, _ = evidence(self.root, base, 10000)
        path = self.root / "new.txt"
        path.write_text("one", encoding="utf-8")
        changed, diff = evidence(self.root, base, 10000)
        self.assertNotEqual(initial, changed)
        self.assertIn("one", diff)
        path.write_text("two", encoding="utf-8")
        changed_again, _ = evidence(self.root, base, 10000)
        self.assertNotEqual(changed, changed_again)
        git(self.root, "add", "new.txt")
        self.assertNotEqual(changed_again, evidence(self.root, base, 10000)[0])

    def test_identical_index_diff_is_not_duplicated(self):
        base = head(self.root)
        (self.root / "value.txt").write_text("unique-new-value", encoding="utf-8")
        git(self.root, "add", "value.txt")
        _, diff = evidence(self.root, base, 10000)
        self.assertEqual(diff.count("+unique-new-value"), 1)
        self.assertIn("identical to worktree diff", diff)

    def test_noncanonical_root_preserves_containment(self):
        # Use an existing directory for a portable, noncanonical path.
        directory = self.root / 'nested'
        directory.mkdir()
        alias = directory / '..'
        (self.root / 'new.txt').write_text('safe', encoding='utf-8')
        self.assertEqual(evidence(self.root, head(self.root), 10000),
                         evidence(alias, head(self.root), 10000))

    def test_binary_and_limit_block(self):
        base = head(self.root)
        p = self.root / "new.txt"
        p.write_bytes(b"\0")
        with self.assertRaises(Blocked):
            evidence(self.root, base, 10000)
        p.write_bytes(b"a" * 2000)
        with self.assertRaises(Blocked):
            evidence(self.root, base, 1024)

    def test_exclusive_run_rejects_overlap_and_releases_on_failure(self):
        state = state_dir(self.root)
        provider = FakeProvider()
        with exclusive_run(state):
            with self.assertRaises(Blocked):
                Engine(self.root, self.settings(), provider).run("Update")
            self.assertEqual(provider.roles, [])
        with self.assertRaises(RuntimeError):
            with exclusive_run(state):
                raise RuntimeError("test")
        self.assertFalse((state / "active-run").exists())
        self.assertEqual(Engine(self.root, self.settings(), provider).run("Update")["status"], "APPROVED")

    def test_gitlinks_require_manual_review(self):
        base = head(self.root)
        git(self.root, "update-index", "--add", "--cacheinfo", "160000", base, "nested")
        with self.assertRaisesRegex(Blocked, "Submodule"):
            evidence(self.root, base, 10000)

    def test_hidden_git_entries_are_rejected(self):
        for flag, undo in (("--assume-unchanged", "--no-assume-unchanged"),
                           ("--skip-worktree", "--no-skip-worktree")):
            git(self.root, "update-index", flag, "value.txt")
            try:
                with self.assertRaises(Blocked):
                    evidence(self.root, head(self.root), 10000)
            finally:
                git(self.root, "update-index", undo, "value.txt")

    def test_missing_configured_gate_blocks_verify(self):
        settings = self.settings()
        from dataclasses import replace
        settings = replace(settings, gates=settings.gates + ((sys.executable, "-c", "assert True"),))
        report = Engine(self.root, settings, FakeProvider()).run("Update")
        path = Path(report["run"]) / "result.json"
        self.assertEqual(report["status"], "APPROVED")
        self.assertTrue(verify(self.root, path))
        report["gates"].pop()
        write_json(path, report)
        self.assertFalse(verify(self.root, path))

    def test_review_cannot_change_gate_log_before_approval(self):
        class TamperingProvider(FakeProvider):
            def invoke(self, role, prompt, spec, root, logs, call, readonly):
                result = super().invoke(role, prompt, spec, root, logs, call, readonly)
                if spec == REVIEW:
                    (logs / "gate-0-0.out").write_text("changed", encoding="utf-8")
                return result
        report = Engine(self.root, self.settings(), TamperingProvider()).run("Update")
        self.assertEqual(report["status"], "BLOCKED")
        self.assertIn("evidence changed", report["reason"])

    def test_engine_reuse_resets_per_run_usage(self):
        engine = Engine(self.root, self.settings(), FakeProvider())
        first = engine.run("Update")
        self.assertEqual(first["usage"]["reported_total"], 30)
        git(self.root, "add", "value.txt")
        git(self.root, "commit", "-m", "update")
        second = engine.run("Verify value")
        self.assertEqual(second["usage"]["reported_total"], 30)
        self.assertNotEqual(first["run"], second["run"])

    def test_gate_evidence_tampering_blocks_verify(self):
        report = Engine(self.root, self.settings(), FakeProvider()).run("Update")
        path = Path(report["run"]) / "result.json"
        Path(report["gates"][0]["stdout"]).write_text("changed", encoding="utf-8")
        self.assertFalse(verify(self.root, path))


class UnitCase(unittest.TestCase):
    def test_compact_payload_is_lossless(self):
        original = {"feedback": {"findings": ["한글", "line\\n"]}, "diff": "code"}
        text = payload(original)
        self.assertEqual(json.loads(text), original)
        self.assertIn("한글", text)
        self.assertLess(len(text), len(json.dumps(original)))

    def test_gate_context_preserves_actual_evidence(self):
        gate = {"argv": ["test"], "code": 1, "stdout": "a", "stderr": "b",
                "diagnostics": "failure", "stdout_sha256": "hash", "stderr_sha256": "hash"}
        result = gate_context([gate])[0]
        self.assertEqual(result["diagnostics"], "failure")
        self.assertEqual(result["stderr"], "b")
        self.assertNotIn("stdout_sha256", result)

    def test_diagnostics_deduplicates_only_consecutive_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            original = "error A\nerror A\nerror B\nerror A\n"
            path.write_text(original, encoding="utf-8")
            result = compact_diagnostics(path)
            self.assertEqual(result.count("error A"), 2)
            self.assertIn("error B", result)
            self.assertIn("repeated 1 times", result)
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_cli_capability_check_requires_exact_flags(self):
        for provider, flags in REQUIRED_FLAGS.items():
            self.assertEqual(help_check(provider, " ".join(flags)), [])
            missing = "--model"
            fake = " ".join(f for f in flags if f != missing) + " --model-settings other--model"
            self.assertEqual(help_check(provider, fake), [missing])

    def test_provider_preflight_is_non_model_local_check(self):
        settings = Settings("codex", DEFAULTS["codex"], (("test",),))
        with patch("frontier.providers.shutil.which", return_value="codex"), \
             patch("frontier.providers.subprocess.run") as run:
            run.side_effect = [subprocess.CompletedProcess([], 0, "codex 1.0", ""),
                               subprocess.CompletedProcess([], 0, "--ask-for-approval", ""),
                               subprocess.CompletedProcess([], 0, " ".join(
                                   f for f in REQUIRED_FLAGS["codex"] if f != "--ask-for-approval"), "")]
            result = Provider(settings).preflight(Path.cwd())
            self.assertEqual(result["required_flags"], "present")
            self.assertEqual(result["live_model_access"], "unverified")
            self.assertEqual([c.args[0] for c in run.call_args_list],
                             [["codex", "--version"], ["codex", "--help"], ["codex", "exec", "--help"]])

    def test_model_identity(self):
        self.assertEqual(identity_status("opus", ("claude-opus-4-8",), "claude"), "family")
        self.assertEqual(identity_status("opus", ("claude-haiku-4-5",), "claude"), "mismatch")
        self.assertEqual(identity_status("opus", ("claude-opus-4-8", "claude-haiku-4-5"), "claude"), "mismatch")
        self.assertEqual(identity_status("model", ("model",), "codex"), "exact")
        self.assertEqual(identity_status("model", (), "codex"), "unverified")
        self.assertEqual(identity_status("model", ("other",), "codex"), "mismatch")

    def test_automation_break_even(self):
        self.assertEqual(automation_cost(count=1, direct=100, setup=200, per_run=10)["decision"], "direct")
        result = automation_cost(count=10, direct=100, setup=200, per_run=10)
        self.assertEqual(result["decision"], "automate")
        self.assertEqual(result["break_even"], 3)
        self.assertIsNone(automation_cost(count=10, direct=5, setup=0, per_run=5)["break_even"])
        with self.assertRaises(ValueError):
            automation_cost(count=1, direct=float("nan"), setup=0, per_run=0)

    def test_margin_prevents_marginal_automation(self):
        self.assertEqual(automation_cost(count=1, direct=100, setup=85, per_run=0)["decision"], "direct")

    def test_usage_semantics(self):
        self.assertEqual(normalize_usage({"input_tokens": 10, "output_tokens": 4,
                                         "cached_input_tokens": 7}, "codex")["total"], 14)
        self.assertEqual(normalize_usage({"input_tokens": 10, "output_tokens": 4,
                                         "cache_read_input_tokens": 7,
                                         "cache_creation_input_tokens": 3}, "claude")["total"], 24)
        self.assertIsNone(normalize_usage({}, "codex"))
        self.assertIsNone(normalize_usage({"input_tokens": True, "output_tokens": 4}, "codex"))
        self.assertIsNone(normalize_usage({"input_tokens": 2, "output_tokens": 1, "cached_input_tokens": 3}, "codex"))
        self.assertIsNone(normalize_usage({"input_tokens": 2, "output_tokens": 1, "cache_read_input_tokens": -1}, "claude"))

    def test_invalid_response(self):
        for payload in ({}, {"verdict": "MAYBE", "findings": []},
                        {"verdict": "APPROVED", "findings": [1]}):
            with self.assertRaises(Blocked):
                validate(payload, REVIEW)

    def test_provider_parsers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events, final = root / "events", root / "final"
            payload = {"verdict": "APPROVED", "findings": []}
            write_json(final, payload)
            events.write_text(json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 10, "output_tokens": 2}}) + "\n", encoding="utf-8")
            self.assertEqual(parse_codex(events, final, REVIEW).usage["total"], 12)
            write_json(events, {"subtype": "success", "is_error": False,
                "structured_output": payload, "usage": {"input_tokens": 10, "output_tokens": 2},
                "modelUsage": {"claude-opus-example": {}}})
            self.assertEqual(parse_claude(events, REVIEW).data, payload)
            self.assertEqual(parse_claude(events, REVIEW).observed_models, ("claude-opus-example",))
            events.write_text('{"type":"turn.failed"}\n', encoding="utf-8")
            with self.assertRaises(Blocked):
                parse_codex(events, final, REVIEW)
            with self.assertRaises(Blocked):
                parse_claude(events, REVIEW)

    def test_strict_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            valid = {"provider": "codex", "gates": [["python", "-V"]]}
            write_json(path, valid)
            self.assertEqual(read_settings(path).models["frontier"].effort, "max")
            write_json(path, valid | {"actions": {"fmt": {"description": "Format", "argv": ["ruff", "format"]}}})
            self.assertEqual(read_settings(path).actions["fmt"].argv, ("ruff", "format"))
            write_json(path, valid | {"actions": {"fmt": {"description": "Format", "argv": ["ruff"],
                "economics": {"count": 10, "direct": 100, "setup": 5, "per_run": 1}}}})
            self.assertEqual(read_settings(path).actions["fmt"].economics["count"], 10)
            for override in ({"gates": []}, {"gates": ["python -V"]}, {"max_repairs": 4},
                             {"actions": {"none": {"description": "Invalid", "argv": ["python"]}}},
                             {"actions": {"fmt": {"description": "Format", "argv": "ruff format"}}},
                             {"max_tokens": 10, "require_usage": False},
                             {"models": {"frontier": {"name": "x", "effort": "low"}}},
                             {"actions": {"fmt": {"description": "Format", "argv": ["ruff"], "economics": {"count": 0, "direct": 1, "setup": 0, "per_run": 1}}}},
                             {"provider_command": ["relative.exe"]}, {"provider_command": "codex"},
                             {"unexpected": 1}):
                write_json(path, valid | override)
                with self.assertRaises(Blocked):
                    read_settings(path)

    def test_log_excerpt_keeps_tail_and_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            path.write_bytes(b"FIRST" + b"x" * 10000 + b"LAST")
            result = excerpt(path, 100)
            self.assertIn("FIRST", result)
            self.assertIn("LAST", result)
            self.assertIn("truncated", result)
            self.assertLess(len(result), 200)


if __name__ == "__main__":
    unittest.main()
