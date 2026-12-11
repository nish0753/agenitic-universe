"""`solution/domain/` must have no I/O. Enforced mechanically, not by convention.

Allow-list, not deny-list: a domain module may import only these standard-library
modules and other domain modules. Adding anything else is a design decision that
should fail this test and be discussed.
"""
import ast
from pathlib import Path

import pytest

DOMAIN = Path(__file__).resolve().parents[1] / "domain"
ALLOWED = {"__future__", "dataclasses", "datetime", "enum", "typing"}


def _imports(path: Path) -> list[tuple[str, int]]:
    """(module, relative level) for every import in the file."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            found += [(alias.name, 0) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            found.append((node.module or "", node.level))
    return found


MODULES = sorted(DOMAIN.glob("*.py"))


def test_domain_modules_found():
    names = {p.stem for p in MODULES}
    assert {"models", "clock", "windows", "scheduling", "transitions", "gates"} <= names


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_domain_module_imports_nothing_with_io(path):
    bad = [
        module for module, level in _imports(path)
        if level == 0  # relative imports stay inside domain/
        and module.split(".")[0] not in ALLOWED
        and not module.startswith("solution.domain")
    ]
    assert not bad, f"{path.name} imports {bad}; domain/ must stay free of I/O"
