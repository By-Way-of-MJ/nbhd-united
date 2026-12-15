"""Keep the unfiltered project-note accessors inside their write paths.

``project_notes_all`` / ``project_note_photos_all`` deliberately skip the
viewer's report filter. They are only safe for author/owner writes and
existence checks; a reader that calls them leaks reported notes.
"""

from __future__ import annotations

import ast
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
APPS_ROOT = REPO_ROOT / "apps"
ACCESSOR_NAMES = frozenset({"project_notes_all", "project_note_photos_all"})
SKIPPED_DIRS = frozenset({"migrations", "tests"})

# Only these (path relative to repo root, innermost enclosing function) pairs
# may touch the unfiltered accessors: author/owner writes and existence checks.
ALLOWED_SITES = frozenset(
    {
        ("apps/friends/access.py", "project_notes_visible"),
        ("apps/friends/access.py", "project_note_photos_all"),
        ("apps/friends/access.py", "notes_for_display"),
        ("apps/friends/access.py", "create_note"),
        ("apps/friends/project_notes.py", "edit"),
        ("apps/friends/project_notes.py", "delete"),
        ("apps/friends/circles.py", "report_content"),
    }
)

FAILURE_HINT = "unfiltered note accessor used outside the write paths — use project_notes_visible(goal, viewer)"


def _callee_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


class _AccessorVisitor(ast.NodeVisitor):
    """Collect accessor calls, imports, and bare references by enclosing function."""

    def __init__(self, relpath: str) -> None:
        self.relpath = relpath
        self.scopes: list[str] = []
        self.sites: list[tuple[str, str]] = []
        self._call_callees: set[int] = set()

    def _site(self) -> tuple[str, str]:
        return (self.relpath, self.scopes[-1] if self.scopes else "<module>")

    def visit_Call(self, node: ast.Call) -> None:
        if _callee_name(node.func) in ACCESSOR_NAMES:
            self.sites.append(self._site())
            # The callee itself is a call site, not a separate bare reference.
            self._call_callees.add(id(node.func))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if any(alias.name in ACCESSOR_NAMES for alias in node.names):
            self.sites.append(self._site())
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in ACCESSOR_NAMES and id(node) not in self._call_callees:
            self.sites.append(self._site())
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in ACCESSOR_NAMES and id(node) not in self._call_callees:
            self.sites.append(self._site())
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scopes.append(node.name)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)


def _skipped(path: Path) -> bool:
    relative = path.relative_to(APPS_ROOT)
    if any(part in SKIPPED_DIRS for part in relative.parts[:-1]):
        return True
    return relative.name.startswith("test_") or relative.name.endswith("_tests.py")


def _scan() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted(APPS_ROOT.rglob("*.py")):
        if _skipped(path):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        visitor = _AccessorVisitor(path.relative_to(REPO_ROOT).as_posix())
        visitor.visit(tree)
        found.update(visitor.sites)
    return found


class UnfilteredAccessorGuardTests(SimpleTestCase):
    def test_unfiltered_accessors_only_in_write_paths(self) -> None:
        found = _scan()
        missing = sorted(ALLOWED_SITES - found)
        offenders = sorted(found - ALLOWED_SITES)

        failures: list[str] = []
        if offenders:
            failures.append(
                FAILURE_HINT
                + "\nOffending sites:\n"
                + "\n".join(f"  {path}:{function}" for path, function in offenders)
            )
        if missing:
            failures.append(
                "AST guard did not find every allowlisted accessor site; "
                "the walker or allowlist is stale:\n" + "\n".join(f"  {path}:{function}" for path, function in missing)
            )
        if failures:
            self.fail("\n\n".join(failures))
