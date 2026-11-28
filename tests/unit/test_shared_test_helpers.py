"""A helper two test modules share lives in `tests/support/`, a package `fakes.py` or a
`conftest.py`, never in a `test_*.py` another module imports (R2.2, log D116)."""

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[1]
# The test modules the web channel, demo and ledger tests used to import from. Other hubs
# (`test_proposals`, `test_loop`, `test_model_port`, ...) are still imported: log D116.
DISSOLVED = {
    "test_conversations",
    "test_demo_drain",
    "test_demo_registry",
    "test_route_table",
    "test_demo_control",
    "test_spend_ledger",
}


def imported_from(path: Path) -> set[str]:
    """The `tests.*.test_*` modules `path` imports from, by their last name."""
    found = set[str]()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = ("tests." if node.level else "") + (node.module or "")
            modules = [base, *(f"{base}.{alias.name}" for alias in node.names)]
        else:
            continue
        found |= {m.rpartition(".")[2] for m in modules if m.startswith("tests.")}
    return {name for name in found if name.startswith("test_")}


@pytest.mark.parametrize(
    "source",
    [
        "from tests.unit.channels.web.test_conversations import HELLO",
        "from tests.unit.channels.web import test_conversations",
        "from tests.unit.channels.web import test_conversations as talks",
        "import tests.unit.channels.web.test_conversations",
        "import tests.unit.channels.web.test_conversations as talks",
        "from . import test_conversations",
        "from .test_conversations import HELLO",
    ],
)
def test_the_scan_catches_every_form_of_an_import_of_a_test_module(
    source: str, tmp_path: Path
) -> None:
    module = tmp_path / "test_x.py"
    module.write_text(source, encoding="utf-8")
    assert imported_from(module) == {"test_conversations"}


def test_no_module_imports_a_test_module_that_was_dissolved_into_shared_helpers() -> None:
    importers = {
        path.relative_to(TESTS).as_posix(): imported_from(path) & DISSOLVED
        for path in TESTS.rglob("test_*.py")
    }
    assert {path: names for path, names in importers.items() if names} == {}
