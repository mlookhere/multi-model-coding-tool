import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from frontier.fixtures import FIXTURES, prepare_fixture
from frontier.config import read_settings
from frontier.repository import status


SOLUTIONS = {
    "routine": {"settings.json": '{"title":"Overview","refresh_seconds":30,"theme":"dark"}\n'},
    "refactor": {
        "validation.py": '''def validate_quantity(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid quantity")
    return value
''',
        "orders.py": '''from validation import validate_quantity
def order_quantity(value):
    return validate_quantity(value)
''',
        "inventory.py": '''import validation
def stock_quantity(value):
    return validation.validate_quantity(value)
''',
    },
    "feature": {
        "pricing.py": '''def subtotal_cents(items):
    return sum(price * quantity for price, quantity in items)

def discounted_cents(subtotal, percent):
    if type(percent) is not int or not 0 <= percent <= 100:
        raise ValueError("invalid discount")
    return subtotal - subtotal * percent // 100
''',
        "checkout.py": '''from pricing import subtotal_cents, discounted_cents
def total_cents(items, *, discount_percent=0):
    return discounted_cents(subtotal_cents(items), discount_percent)
''',
    },
    "bugfix": {"pagination.py": '''def page(items, number, size):
    if type(number) is not int or type(size) is not int or number < 1 or size < 1:
        raise ValueError("invalid page")
    start = (number - 1) * size
    return items[start:start + size]
'''},
    "security": {"storage.py": '''from pathlib import Path

def read_text(root, name):
    root = Path(root).resolve()
    relative = Path(name)
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
        raise ValueError("invalid path")
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or (path.exists() and not path.is_file()):
        raise ValueError("invalid path")
    return path.read_text(encoding="utf-8")
'''},
}


class FixtureTests(unittest.TestCase):
    def test_all_baselines_fail_and_reference_solutions_pass(self):
        self.assertEqual(set(FIXTURES), set(SOLUTIONS))
        with tempfile.TemporaryDirectory() as tmp:
            for name, solution in SOLUTIONS.items():
                with self.subTest(fixture=name):
                    output = Path(tmp) / name
                    fixture = prepare_fixture(name, output, "codex")
                    project = Path(fixture["project"])
                    settings = read_settings(Path(fixture["config"]))
                    gate = settings.gates[0]
                    self.assertFalse(status(project))
                    self.assertFalse(Path(fixture["acceptance"]).is_relative_to(project))
                    original_gate = Path(fixture["acceptance"]).read_bytes()
                    before = subprocess.run(gate, cwd=project, capture_output=True)
                    self.assertNotEqual(before.returncode, 0, before.stdout)
                    self.assertFalse(status(project))
                    for path, content in solution.items():
                        (project / path).write_text(content, encoding="utf-8")
                    after = subprocess.run(gate, cwd=project, capture_output=True)
                    self.assertEqual(after.returncode, 0, after.stderr.decode(errors="replace"))
                    self.assertEqual(Path(fixture["acceptance"]).read_bytes(), original_gate)
                    self.assertEqual(json.loads((output / "fixture.json").read_text(encoding="utf-8")), fixture)

    def test_routine_authorized_action_passes_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = prepare_fixture("routine", Path(tmp) / "fixture", "claude")
            settings = read_settings(Path(fixture["config"]))
            project = Path(fixture["project"])
            result = subprocess.run(settings.actions["rename-title"].argv, cwd=project, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run(settings.gates[0], cwd=project, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_existing_output_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "existing"
            output.mkdir()
            sentinel = output / "keep"
            sentinel.write_text("keep", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                prepare_fixture("routine", output, "codex")
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
