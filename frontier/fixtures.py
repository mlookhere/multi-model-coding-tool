"""Small reproducible benchmark repositories with external acceptance checks."""
from dataclasses import dataclass, field
from pathlib import Path
import sys
import tempfile

from .config import Blocked, DEFAULTS
from .engine import write_json
from .repository import file_digest, git, head, status
from .knowledge import KnowledgeStore, shared_state_dir
from .plan_store import PlanStore


@dataclass(frozen=True)
class Fixture:
    task: str
    files: dict[str, str]
    checks: str
    actions: dict = field(default_factory=dict)


FIXTURES = {
    "routine": Fixture(
        "Change the default dashboard title in settings.json from Dashboard to Overview. "
        "Keep all other settings unchanged.",
        {"settings.json": '{"title":"Dashboard","refresh_seconds":30,"theme":"dark"}\n'},
        '''
import json
from pathlib import Path
assert json.loads(Path("settings.json").read_text(encoding="utf-8")) == {
    "title": "Overview", "refresh_seconds": 30, "theme": "dark"}
''',
        {"rename-title": {
            "description": "Change only the dashboard title in settings.json to Overview",
            "argv": [sys.executable, "-c",
                     "import json; from pathlib import Path; p=Path('settings.json'); "
                     "d=json.loads(p.read_text(encoding='utf-8')); d['title']='Overview'; "
                     "p.write_text(json.dumps(d, separators=(',', ':'))+'\\n', encoding='utf-8')"]
        }},
    ),
    "refactor": Fixture(
        "Extract the duplicated nonnegative integer quantity validation from orders.py "
        "and inventory.py into a shared validation.py function validate_quantity(value). "
        "Preserve both public functions and their behavior, including rejection of bool "
        "and non-integers with ValueError. Both modules must use the shared function.",
        {
            "orders.py": '''def order_quantity(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid quantity")
    return value
''',
            "inventory.py": '''def stock_quantity(value):
    if type(value) is not int or value < 0:
        raise ValueError("invalid quantity")
    return value
''',
        },
        '''
import orders
import inventory
import validation
from unittest.mock import patch
for function in (orders.order_quantity, inventory.stock_quantity, validation.validate_quantity):
    for value in (0, 1, 99):
        assert function(value) == value
    for invalid in (-1, True, False, "3", 1.5, None):
        try:
            function(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid quantity {invalid!r}")
# Exercise actual delegation, not merely the existence of a shared module.
for module, name in ((orders, "order_quantity"), (inventory, "stock_quantity")):
    with patch.object(validation, "validate_quantity", return_value=91) as shared:
        # Support both qualified imports and direct imports.
        if hasattr(module, "validate_quantity"):
            with patch.object(module, "validate_quantity", shared):
                assert getattr(module, name)(2) == 91
        else:
            assert getattr(module, name)(2) == 91
        shared.assert_called_once_with(2)
''',
    ),
    "feature": Fixture(
        "Add an optional keyword-only discount_percent=0 to checkout.total_cents(items). "
        "Discounts must be integers from 0 through 100, excluding bool; invalid values "
        "raise ValueError. Put discount math in pricing.discounted_cents(subtotal, percent). "
        "Round the discount amount down to whole cents, then subtract it. Preserve existing "
        "subtotal and checkout behavior when no discount is supplied.",
        {
            "pricing.py": '''def subtotal_cents(items):
    return sum(price * quantity for price, quantity in items)
''',
            "checkout.py": '''from pricing import subtotal_cents

def total_cents(items):
    return subtotal_cents(items)
''',
        },
        '''
from checkout import total_cents
from pricing import subtotal_cents, discounted_cents
items = [(101, 3), (50, 2)]
assert subtotal_cents(items) == 403
assert total_cents(items) == 403
for percent in range(101):
    expected = 403 - (403 * percent // 100)
    assert total_cents(items, discount_percent=percent) == expected
    assert discounted_cents(403, percent) == expected
assert total_cents([], discount_percent=100) == 0
for invalid in (-1, 101, True, 2.5, "10", None):
    for call in (lambda: discounted_cents(403, invalid),
                 lambda: total_cents(items, discount_percent=invalid)):
        try:
            call()
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid discount {invalid!r}")
try:
    total_cents(items, 10)
except TypeError:
    pass
else:
    raise AssertionError("discount must be keyword-only")
''',
    ),
    "bugfix": Fixture(
        "Fix pagination.page(items, number, size): page numbers are one-based. "
        "Return the correct slice, an empty list beyond the end, and reject nonpositive "
        "or non-integer number/size (including bool) with ValueError. Preserve the list input.",
        {"pagination.py": '''def page(items, number, size):
    if type(number) is not int or type(size) is not int or number < 1 or size < 1:
        raise ValueError("invalid page")
    start = number * size
    return items[start:start + size]
'''},
        '''
from pagination import page
for length in range(12):
    items = list(range(length))
    for number in range(1, 8):
        for size in range(1, 6):
            assert page(items, number, size) == items[(number - 1) * size:number * size]
    assert items == list(range(length))
for invalid in (0, -1, True, 1.5, "1", None):
    for number, size in ((invalid, 2), (2, invalid)):
        try:
            page([], number, size)
        except ValueError:
            pass
        else:
            raise AssertionError("accepted invalid pagination")
''',
    ),
    "security": Fixture(
        "Fix storage.read_text(root, name) so it reads only regular UTF-8 files within "
        "root, allows nested relative paths, rejects absolute paths and any parent "
        "traversal component with ValueError, and rejects symlinks that resolve outside "
        "root. Keep FileNotFoundError for missing valid relative files. Directory "
        "requests must raise ValueError. Do not add external dependencies.",
        {"storage.py": '''from pathlib import Path

def read_text(root, name):
    return (Path(root) / name).read_text(encoding="utf-8")
'''},
        '''
from pathlib import Path
from tempfile import TemporaryDirectory
from storage import read_text
with TemporaryDirectory() as directory:
    base = Path(directory)
    root = base / "root"
    root.mkdir()
    (root / "nested").mkdir()
    (root / "nested" / "ok.txt").write_text("café", encoding="utf-8")
    (base / "outside.txt").write_text("synthetic test data", encoding="utf-8")
    assert read_text(root, "nested/ok.txt") == "café"
    invalid_names = ["../outside.txt", "nested/../nested/ok.txt",
                     str(base / "outside.txt"), "nested"]
    link = root / "link.txt"
    try:
        link.symlink_to(base / "outside.txt")
    except (OSError, NotImplementedError):
        pass  # Some Windows accounts lack symlink privileges.
    else:
        invalid_names.append("link.txt")
    for name in invalid_names:
        try:
            read_text(root, name)
        except ValueError:
            pass
        else:
            raise AssertionError(f"accepted invalid path {name!r}")
    try:
        read_text(root, "missing.txt")
    except FileNotFoundError:
        pass
    else:
        raise AssertionError("missing file did not raise FileNotFoundError")
''',
    ),
}


def prepare_fixture(name: str, output: Path, provider: str):
    """Create an isolated committed baseline and sibling acceptance/config files."""
    if name not in FIXTURES or provider not in DEFAULTS:
        raise Blocked("Unknown fixture or provider")
    return _prepare_fixture(name, output, provider, FIXTURES[name])


def _prepare_fixture(name, output, provider, fixture):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    project = output / "source"
    project.mkdir()
    for path, content in fixture.files.items():
        (project / path).write_text(content, encoding="utf-8")
    (project / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    git(project, "init")
    # Keep the disposable fixture self-contained for subsequent local commits.
    # Never change the user's global Git configuration.
    for key, value in (("user.name", "Frontier Fixture"),
                       ("user.email", "fixture@example.invalid"),
                       ("commit.gpgsign", "false"),
                       ("core.hooksPath", str(output / "no-hooks"))):
        git(project, "config", "--local", key, value)
    git(project, "add", "--", ".")
    git(project, "commit", "-m", "Benchmark baseline")
    if status(project):
        raise Blocked("Fixture baseline is not clean")
    gate = output / "acceptance.py"
    gate.write_text("import sys\nfrom pathlib import Path\n"
                    "sys.path.insert(0, str(Path.cwd()))\n"
                    "if not __debug__:\n    raise RuntimeError('Assertions must be enabled')\n"
                    + fixture.checks + '\nprint("Fixture acceptance passed")\n', encoding="utf-8")
    config = output / "config.json"
    write_json(config, {"provider": provider,
                        "gates": [[sys.executable, "-I", "-B", str(gate)]],
                        "actions": fixture.actions, "require_usage": True,
                        "protected_files": {str(gate): file_digest(gate)}})
    manifest = {"fixture": name, "task": fixture.task, "base": head(project),
                "project": str(project), "config": str(config), "acceptance": str(gate)}
    write_json(output / "fixture.json", manifest)
    return manifest


def prepare_plan_fixture(output: Path, provider: str):
    """A deterministic two-phase workload with independent expected Git trees."""
    if provider not in DEFAULTS:
        raise Blocked("Unknown fixture provider")
    changes = {
        "dashboard": ("dashboard.txt", "Dashboard", "Overview"),
        "theme": ("theme.txt", "light", "dark"),
        "locale": ("locale.txt", "en-US", "en-GB"),
        "refresh": ("refresh.txt", "30", "60"),
    }
    files = {path: before + "\n" for path, before, _ in changes.values()}
    files[".gitattributes"] = "*.txt text eol=lf\n"
    allowed = {path: (before + "\n", after + "\n")
               for path, before, after in changes.values()}
    checks = ("from pathlib import Path\n"
              f"allowed = {allowed!r}\n"
              "for name, values in allowed.items():\n"
              "    assert Path(name).read_text(encoding='utf-8') in values, name\n")
    manifest = _prepare_fixture("persistent-plan", output, provider,
                                Fixture("Apply the four exact configuration updates in order.", files, checks))
    project = Path(manifest["project"])
    output = project.parent
    initial, follow_up = {}, {}
    for key, (path, before, after) in changes.items():
        later = key in ("locale", "refresh")
        definition = {"objective": f"Change {path} from {before!r} to {after!r}; its entire contents must be {after + chr(10)!r}.",
                      "scope": [path], "depends_on": ["dashboard", "theme"] if later else [],
                      "acceptance": [f"Exact UTF-8 contents: {after!r} followed by one newline",
                                     "No changes outside the declared scope"],
                      "knowledge": {}}
        (follow_up if later else initial)[key] = definition
    store = KnowledgeStore(project)
    store.put("requirements.fixture", "Only change the assigned file. Preserve every other file. "
              "Use exact UTF-8 contents and a single LF newline. No additional dependencies.")
    PlanStore(shared_state_dir(project)).create("Apply exact configuration updates in two phases", initial)
    # Write expected trees through an independent temporary index, without
    # editing the fixture worktree or committing the solution.
    trees = []
    with tempfile.TemporaryDirectory(dir=output) as temp:
        index = Path(temp) / "index"
        blob = Path(temp) / "expected.txt"
        git(project, "read-tree", manifest["base"], index=index)
        for phase in (initial, follow_up):
            for key in phase:
                path, _, after = changes[key]
                blob.write_bytes((after + "\n").encode("utf-8"))
                oid = git(project, "hash-object", "-w", "--no-filters", str(blob)).decode().strip()
                git(project, "update-index", "--cacheinfo", f"100644,{oid},{path}", index=index)
            trees.append(git(project, "write-tree", index=index).decode().strip())
    for filename, value in (
        ("required-knowledge.json", {"requirements.fixture": 1}),
        ("follow-up.json", follow_up),
        ("expected-trees.json", {"base": manifest["base"], "trees": trees}),
    ):
        write_json(output / filename, value)
    manifest.update(branch=git(project, "symbolic-ref", "--short", "HEAD").decode().strip(),
                    required_knowledge=str(output / "required-knowledge.json"),
                    follow_up=str(output / "follow-up.json"),
                    expected_trees=str(output / "expected-trees.json"))
    if head(project) != manifest["base"] or status(project):
        raise Blocked("Plan fixture changed during preparation")
    write_json(output / "fixture.json", manifest)
    return manifest
