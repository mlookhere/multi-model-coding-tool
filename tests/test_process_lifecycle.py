"""Real subprocess lifecycle tests; no provider calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from frontier.config import Blocked
from frontier.tools import run_command


class ProcessLifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def run_code(self, code, timeout=10):
        return run_command([sys.executable, "-c", code], self.root, self.root, "test", timeout)

    def record(self):
        return json.loads((self.root / "test.process.json").read_text(encoding="utf-8"))

    def test_normal_exit_records_code_and_output(self):
        result = self.run_code("print('done'); raise SystemExit(7)")
        self.assertEqual(result.code, 7)
        self.assertEqual(result.stdout.read_text().strip(), "done")
        state = self.record()
        self.assertEqual(state["status"], "exited")
        self.assertEqual(state["code"], 7)
        self.assertIsInstance(state["pid"], int)
        self.assertNotIn("argv", state)
        self.assertNotIn("prompt", state)

    def test_timeout_retains_interrupted_journal(self):
        with self.assertRaisesRegex(Blocked, "timed out"):
            self.run_code("import time; time.sleep(30)", timeout=1)
        state = self.record()
        self.assertEqual(state["status"], "interrupted")
        self.assertIsInstance(state["pid"], int)

    @unittest.skipIf(os.name == "nt", "POSIX process-group check")
    def test_successful_parent_with_surviving_child_blocks(self):
        code = ("import subprocess, sys; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])")
        with self.assertRaisesRegex(Blocked, "surviving process-group"):
            self.run_code(code)
        self.assertEqual(self.record()["status"], "interrupted")

    def test_unexpected_communication_failure_cleans_up(self):
        with patch.object(subprocess.Popen, "communicate", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.run_code("import time; time.sleep(30)")
        self.assertEqual(self.record()["status"], "interrupted")
