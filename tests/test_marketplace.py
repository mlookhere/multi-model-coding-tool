"""Validate both native plugin packages and their shared bundled launcher."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from frontier import __version__


ROOT = Path(__file__).resolve().parents[1]


class ClaudeMarketplaceTests(unittest.TestCase):
    def test_manifest_and_marketplace_agree(self):
        manifest = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        marketplace = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(marketplace["name"], "multi-model-coding-tool")
        self.assertEqual(marketplace["owner"]["name"], "mlookhere")
        self.assertEqual(len(marketplace["plugins"]), 1)
        entry = marketplace["plugins"][0]
        self.assertEqual(entry["name"], manifest["name"])
        self.assertEqual(entry["version"], manifest["version"])
        self.assertEqual((ROOT / entry["source"]).resolve(), ROOT)
        skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill.startswith("---\nname: run\n"))
        self.assertIn("disable-model-invocation: true", skill)
        self.assertIn("$ARGUMENTS", skill)
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/launch.py", skill)
        self.assertEqual(manifest["version"], __version__)

    def test_native_audit_skill_is_manual_and_preserves_existing_run_skill(self):
        manifest = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["skills"], ".")
        skill = (ROOT / "skills/usage-audit/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("disable-model-invocation: true", skill)
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/benchmarks/native_usage_audit.py", skill)
        self.assertIn("--all-projects --summary-only --save-report", skill)
        self.assertIn("Do not read the report", skill)
        self.assertNotIn("$ARGUMENTS", skill)
        self.assertNotIn("allowed-tools:", skill)
        self.assertNotIn("hooks", manifest)
        self.assertNotIn("mcpServers", manifest)
        self.assertTrue((ROOT / "benchmarks/native_usage_audit.py").is_file())

    def test_launcher_from_outside_plugin_without_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-I", str(ROOT / "launch.py"), "--version"],
                                    cwd=tmp, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), __version__)


class CodexMarketplaceTests(unittest.TestCase):
    def test_manifest_marketplace_and_manual_skill(self):
        manifest = json.loads((ROOT / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        market = json.loads((ROOT / ".agents/plugins/marketplace.json").read_text(encoding="utf-8"))
        self.assertEqual(market["name"], "multi-model-coding-tool")
        self.assertEqual(len(market["plugins"]), 1)
        entry = market["plugins"][0]
        self.assertEqual(entry["name"], manifest["name"])
        self.assertEqual(entry["source"]["source"], "local")
        self.assertEqual((ROOT / entry["source"]["path"]).resolve(), ROOT)
        self.assertEqual(manifest["version"], __version__)
        self.assertEqual(entry["policy"]["installation"], "AVAILABLE")
        skill = ROOT / manifest["skills"] / manifest["name"]
        self.assertTrue((skill / "SKILL.md").read_text(encoding="utf-8").startswith(
            "---\nname: frontier-orchestrator\n"))
        self.assertIn("allow_implicit_invocation: false",
                      (skill / "agents/openai.yaml").read_text(encoding="utf-8"))
        self.assertEqual(skill.parent.parent.resolve(), ROOT)
        self.assertTrue((ROOT / "launch.py").is_file())
        self.assertTrue((ROOT / "examples/codex.json").is_file())
        self.assertNotIn("hooks", manifest)
        self.assertNotIn("mcpServers", manifest)


class PersistentNativeWorkflowTests(unittest.TestCase):
    def test_manual_skills_route_persistent_requests_with_explicit_authorization(self):
        for path in ("SKILL.md", "codex-skills/frontier-orchestrator/SKILL.md"):
            with self.subTest(path=path):
                skill = (ROOT / path).read_text(encoding="utf-8")
                for text in ("Persistent project mode (explicit request only)", "plan status",
                             "recovery inspect", "knowledge get", "run-plan",
                             "--authorize-live", "--authorize-commits", "--expected-workload",
                             "Never manufacture --confirm-stopped", "ordinary single-task mode unchanged"):
                    self.assertIn(text.lower(), skill.lower())
        from frontier.__main__ import SKILL
        for text in ("plan status", "run-plan", "recovery inspect", "--authorize-live", "--authorize-commits"):
            self.assertIn(text, SKILL)

    def test_bundled_launcher_can_prepare_and_inspect_persistent_plan_without_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            def run(*args, expected=0):
                result = subprocess.run([sys.executable, "-I", str(ROOT / "launch.py"), *args],
                                        cwd=root, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                return json.loads(result.stdout) if expected == 0 else json.loads(result.stderr)
            fixture = run("fixture-plan", "--provider", "codex", "--output", str(root / "fixture"))
            project = ("--project", fixture["project"])
            common = (*project, "--config", fixture["config"], "--target-branch", fixture["branch"],
                      "--required-knowledge", fixture["required_knowledge"])
            summary = run("plan", "status", *project)
            self.assertEqual(summary["plan_revision"], 1)
            self.assertEqual(summary["task_count"], 2)
            self.assertEqual(summary["next_inspection"], "schedule")
            self.assertFalse(summary["readiness_verified"])
            self.assertLess(len(json.dumps(summary)), 600)
            self.assertEqual(run("plan", "show", *project)["revision"], 1)
            preview = run("schedule", *common, "--provider-limit", "2")
            self.assertEqual(preview["recommended_width"], 1)
            self.assertEqual(len(preview["candidate_tasks"]), 2)
            blocked = run("run-plan", *common, expected=1)
            self.assertIn("authorization", blocked["reason"])
            self.assertEqual(run("usage", *project)["calls"], 0)


class NativeDelegationTests(unittest.TestCase):
    def test_claude_worker_is_bounded_and_does_not_enable_headless_execution(self):
        worker = ROOT / "agents/implementation-worker.md"
        text = worker.read_text(encoding="utf-8")
        header, body = text.split("---", 2)[1:]
        fields = dict(line.split(": ", 1) for line in header.strip().splitlines())
        self.assertEqual(fields["name"], "implementation-worker")
        self.assertEqual(fields["model"], "haiku")
        self.assertEqual(set(fields["tools"].split(", ")), {"Read", "Glob", "Grep", "Edit", "Write"})
        self.assertLessEqual(len(fields["description"]), 240)
        self.assertLessEqual(len(text.encode("utf-8")), 1800)
        self.assertIn("one owner per coherent change", fields["description"])
        self.assertIn("no overlapping workers", fields["description"])
        self.assertIn("independent review", body)
        self.assertIn("never claim approval", body)
        self.assertNotIn("permissionMode", fields)
        self.assertNotIn("skills", fields)
        self.assertNotIn("hooks", fields)
        self.assertFalse((ROOT / "hooks").exists())
        self.assertIn("disable-model-invocation: true",
                      (ROOT / "SKILL.md").read_text(encoding="utf-8"))
