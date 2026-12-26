"""CI gate: explicitly reject an empty discovered suite."""
import sys
import unittest

suite = unittest.defaultTestLoader.discover("tests", pattern="test_*.py")
if suite.countTestCases() == 0:
    raise SystemExit("No tests discovered")
result = unittest.TextTestRunner(verbosity=2).run(suite)
sys.exit(0 if result.wasSuccessful() and result.testsRun else 1)
