"""Regression guards for the split ai_workflows / planner_summaries facades."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import task_center.services.ai_workflows as ai_workflows
import task_center.services.planner_summaries as planner_summaries

SERVICES = Path(__file__).resolve().parents[2] / "src" / "task_center" / "services"

AI_WORKFLOW_API = {
    "DRAFT_STATUS_LABELS",
    "FEEDBACK_VERDICTS",
    "adopt_plan_suggestions",
    "classify_captures",
    "coach",
    "decide_capture_suggestion",
    "ensure_weekly_draft",
    "generate_rollup_draft",
    "ignore_suggestion",
    "list_feedback",
    "list_suggestions",
    "maintenance_scan",
    "prepare_review_draft",
    "prepare_weekly_review",
    "record_feedback",
    "suggest_plan",
}

PLANNER_SUMMARY_API = {
    "GENERATION_LABELS",
    "SOURCE_LABELS",
    "AI_STATUS_LABELS",
    "PARENT_SYSTEM_PROMPT",
    "APPEND_SYSTEM_PROMPT",
    "summary_dict",
    "get_summary",
    "create_standalone_summary",
    "owner_health_dir",
    "generate_weekly_summary",
    "verify_weekly_summary",
    "ensure_previous_week_summary",
    "summary_for_period",
    "list_root_summaries",
    "list_children",
    "summary_detail",
    "update_summary",
    "delete_summary",
    "default_parent_title",
    "parent_plan",
    "clean_ai_body",
    "build_parent_content",
    "create_parent_summary",
    "append_plan",
    "append_summary",
    "clean_run_markers",
    "append_health_section",
    "regenerate_summary",
    "build_suggestions",
}


def test_ai_workflows_facade_exposes_public_api() -> None:
    assert set(ai_workflows.__all__) >= AI_WORKFLOW_API
    for name in AI_WORKFLOW_API:
        assert hasattr(ai_workflows, name), name


def test_planner_summaries_facade_exposes_public_api() -> None:
    assert set(planner_summaries.__all__) >= PLANNER_SUMMARY_API
    for name in PLANNER_SUMMARY_API:
        assert hasattr(planner_summaries, name), name
    # Internal helpers still reachable through the legacy module path.
    for name in ("_get_meta", "_parent_prompt", "_period_conflict", "_bucket_match"):
        assert hasattr(planner_summaries, name), name


def test_legacy_top_level_modules_have_been_removed() -> None:
    for name in ("ai_workflows.py", "planner_summaries.py"):
        legacy = SERVICES / name
        assert not legacy.exists(), f"legacy module still present: {legacy}"
        assert not legacy.is_file(), f"legacy module still present: {legacy}"


def test_imports_resolve_to_package_facades() -> None:
    for package, module in (
        ("ai_workflows", ai_workflows),
        ("planner_summaries", planner_summaries),
    ):
        facade = SERVICES / package / "__init__.py"
        assert facade.is_file(), facade
        assert Path(module.__file__).resolve() == facade.resolve()
        assert hasattr(module, "__path__"), f"{package} must be a package"


def test_facades_are_packages_with_small_modules() -> None:
    assert (SERVICES / "ai_workflows" / "__init__.py").is_file()
    assert (SERVICES / "planner_summaries" / "__init__.py").is_file()
    for package, facade_limit in (("ai_workflows", 250), ("planner_summaries", 250)):
        modules = sorted((SERVICES / package).glob("*.py"))
        assert len(modules) >= 6
        facade_paths = [path for path in modules if path.name == "__init__.py"]
        assert facade_paths, f"missing __init__.py in {package}"
        for path in modules:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            limit = facade_limit if path.name == "__init__.py" else 500
            assert lines < limit, (path.name, lines)
        for facade_path in facade_paths:
            lines = len(facade_path.read_text(encoding="utf-8").splitlines())
            assert lines < facade_limit, (facade_path.name, lines)


def test_split_submodules_import_independently_without_cycles() -> None:
    modules = [
        "task_center.services.ai_workflows._common",
        "task_center.services.ai_workflows.weekly",
        "task_center.services.ai_workflows.coach",
        "task_center.services.ai_workflows.rollup_draft",
        "task_center.services.ai_workflows.capture",
        "task_center.services.ai_workflows.plan",
        "task_center.services.ai_workflows.maintenance",
        "task_center.services.planner_summaries._common",
        "task_center.services.planner_summaries.crud",
        "task_center.services.planner_summaries.render",
        "task_center.services.planner_summaries.weekly",
        "task_center.services.planner_summaries.parent",
        "task_center.services.planner_summaries.append",
        "task_center.services.planner_summaries.health",
        "task_center.services.planner_summaries.regenerate",
        "task_center.services.planner_summaries.suggestions",
    ]
    for module in modules:
        result = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, (module, result.stderr)
