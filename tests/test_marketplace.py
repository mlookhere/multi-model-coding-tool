"""Validate the repository's native Claude plugin package and bundled launcher."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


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
        self.assertEqual(manifest["version"], "0.1.3")

    def test_launcher_from_outside_plugin_without_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-I", str(ROOT / "launch.py"), "--version"],
                                    cwd=tmp, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "0.1.3")
