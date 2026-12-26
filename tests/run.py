"""CI gate: explicitly reject an empty discovered suite."""
import sys
import unittest

suite = unittest.defaultTestLoader.discover("tests", pattern="test_*.py")
if suite.countTestCases() == 0:
    raise SystemExit("No tests discovered")
result = unittest.TextTestRunner(verbosity=2).run(suite)
executed = result.testsRun - len(result.skipped)
if executed <= 0:
    print("No non-skipped tests executed", file=sys.stderr)
sys.exit(0 if result.wasSuccessful() and executed > 0 else 1)
