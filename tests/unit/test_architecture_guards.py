"""Architecture guards for the P1 review-section SPI seam."""

from __future__ import annotations

import ast
import importlib
import subprocess
import sys
from pathlib import Path

from task_center import review_sections

SRC = Path(__file__).resolve().parents[2] / "src" / "task_center"


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            for alias in node.names:
                modules.add(f"{node.module}.{alias.name}")
    return modules


def test_planner_summaries_does_not_import_health_or_visuals() -> None:
    package = SRC / "services" / "planner_summaries"
    paths = [package / "__init__.py", *sorted(package.glob("*.py"))]
    forbidden = (
        "task_center.services.health",
        "task_center.services.visuals_scenes",
        "task_center.services.weekly_visuals",
    )
    for path in paths:
        modules = _imported_modules(path)
        for module in forbidden:
            assert module not in modules, (path.name, module)
            assert not any(item.startswith(f"{module}.") for item in modules), path.name
        # The health provider module itself is only used lazily in the health
        # append helper, never as a top-level dependency.
        tree = ast.parse(path.read_text(encoding="utf-8"))
        top_level = [node for node in tree.body if isinstance(node, ast.Import | ast.ImportFrom)]
        for node in top_level:
            names = (
                [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else [node.module or "", *(f"{node.module}.{a.name}" for a in node.names)]
            )
            assert "task_center.services.health" not in names
            assert "task_center.services.review_health" not in names


def test_review_sections_imports_without_cycles() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import task_center.review_sections"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert importlib.import_module("task_center.review_sections") is review_sections
