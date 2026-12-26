import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class GateRunnerTests(unittest.TestCase):
    def test_empty_and_all_skipped_suites_fail(self):
        runner = Path(__file__).with_name("run.py").resolve()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tests = root / "tests"
            tests.mkdir()
            for source, expected in (
                ("", False),
                ("import unittest\nclass T(unittest.TestCase):\n"
                 "    @unittest.skip('not executed')\n    def test_skip(self): pass\n", False),
                ("import unittest\nclass T(unittest.TestCase):\n"
                 "    def test_pass(self): self.assertEqual(1, 1)\n", True),
            ):
                path = tests / "test_sample.py"
                path.write_text(source, encoding="utf-8")
                result = subprocess.run([sys.executable, "-B", str(runner)], cwd=root,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, expected, result.stderr)
