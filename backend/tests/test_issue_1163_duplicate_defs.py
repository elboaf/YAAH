"""#1163: no test file may define the same top-level test function twice.

Python silently rebinds a duplicate ``def`` name, so the first definition is
dead code: it is never collected, never runs, and can rot without any CI
signal. The class of bug is invisible to the suite itself (see #1163, where
the #1139 squash-merge landed two tests twice in test_scheduler.py), so this
module scans the test tree structurally and fails on any duplicate.
"""

import ast
from pathlib import Path

TESTS_DIR = Path(__file__).parent


def _top_level_test_names(path: Path) -> dict[str, int]:
    """Return {test function name: line number} for top-level defs."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            names[node.name] = node.lineno
    return names


def test_no_duplicate_test_definitions():
    dupes = []
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        names = _top_level_test_names(path)
        seen: dict[str, int] = {}
        for name, lineno in names.items():
            if name in seen:
                dupes.append(f"{path.name}: {name!r} at lines {seen[name]} and {lineno}")
            else:
                seen[name] = lineno
    assert not dupes, "duplicate test definitions (first copy is dead code):\n" + "\n".join(dupes)
