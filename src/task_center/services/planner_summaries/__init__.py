"""Weekly summaries, parent summaries, and AI-assisted aggregation.

Import facade for the split ``planner_summaries`` package. Existing callers
keep importing ``task_center.services.planner_summaries`` and access the same
public functions/constants; internal helpers are re-exported for tests.
"""

from __future__ import annotations

from task_center.services.planner_summaries._common import (
    AI_STATUS_LABELS,
    APPEND_SYSTEM_PROMPT,
    GENERATION_LABELS,
    PARENT_SYSTEM_PROMPT,
    SOURCE_LABELS,
    get_summary,
    owner_health_dir,
    summary_dict,
)
from task_center.services.planner_summaries._common import (
    _get_meta as _get_meta,
)
from task_center.services.planner_summaries._common import (
    _health_weekly_dir as _health_weekly_dir,
)
from task_center.services.planner_summaries._common import (
    _period_conflict as _period_conflict,
)
from task_center.services.planner_summaries._common import (
    _set_meta as _set_meta,
)
from task_center.services.planner_summaries.append import (
    _append_majority_match as _append_majority_match,
)
from task_center.services.planner_summaries.append import (
    _append_prompt as _append_prompt,
)
from task_center.services.planner_summaries.append import (
    _duration as _duration,
)
from task_center.services.planner_summaries.append import (
    _periods_overlap as _periods_overlap,
)
from task_center.services.planner_summaries.append import (
    append_plan,
    append_summary,
)
from task_center.services.planner_summaries.crud import (
    _load_tree as _load_tree,
)
from task_center.services.planner_summaries.crud import (
    create_standalone_summary,
    delete_summary,
    list_children,
    list_root_summaries,
    summary_detail,
    summary_for_period,
    update_summary,
)
from task_center.services.planner_summaries.health import (
    append_health_section,
    clean_run_markers,
)
from task_center.services.planner_summaries.parent import (
    _bucket_match as _bucket_match,
)
from task_center.services.planner_summaries.parent import (
    _expand_run as _expand_run,
)
from task_center.services.planner_summaries.parent import (
    _parent_plan_session as _parent_plan_session,
)
from task_center.services.planner_summaries.parent import (
    _row_level as _row_level,
)
from task_center.services.planner_summaries.parent import (
    _topmost as _topmost,
)
from task_center.services.planner_summaries.parent import (
    _validate_range as _validate_range,
)
from task_center.services.planner_summaries.parent import (
    create_parent_summary,
    default_parent_title,
    parent_plan,
)
from task_center.services.planner_summaries.regenerate import regenerate_summary
from task_center.services.planner_summaries.render import (
    _compose as _compose,
)
from task_center.services.planner_summaries.render import (
    _extract_section as _extract_section,
)
from task_center.services.planner_summaries.render import (
    _parent_prompt as _parent_prompt,
)
from task_center.services.planner_summaries.render import (
    _truncate_input as _truncate_input,
)
from task_center.services.planner_summaries.render import (
    build_parent_content,
    clean_ai_body,
)
from task_center.services.planner_summaries.suggestions import (
    _bucket_label as _bucket_label,
)
from task_center.services.planner_summaries.suggestions import (
    _contiguous_runs as _contiguous_runs,
)
from task_center.services.planner_summaries.suggestions import (
    build_suggestions,
)
from task_center.services.planner_summaries.weekly import (
    _collect_review_section_lines as _collect_review_section_lines,
)
from task_center.services.planner_summaries.weekly import (
    _render_review_sections as _render_review_sections,
)
from task_center.services.planner_summaries.weekly import (
    ensure_previous_week_summary,
    generate_weekly_summary,
    verify_weekly_summary,
)

__all__ = [
    "AI_STATUS_LABELS",
    "APPEND_SYSTEM_PROMPT",
    "GENERATION_LABELS",
    "PARENT_SYSTEM_PROMPT",
    "SOURCE_LABELS",
    "append_health_section",
    "append_plan",
    "append_summary",
    "build_parent_content",
    "build_suggestions",
    "clean_ai_body",
    "clean_run_markers",
    "create_parent_summary",
    "create_standalone_summary",
    "default_parent_title",
    "delete_summary",
    "ensure_previous_week_summary",
    "generate_weekly_summary",
    "get_summary",
    "list_children",
    "list_root_summaries",
    "owner_health_dir",
    "parent_plan",
    "regenerate_summary",
    "summary_detail",
    "summary_dict",
    "summary_for_period",
    "update_summary",
    "verify_weekly_summary",
]
