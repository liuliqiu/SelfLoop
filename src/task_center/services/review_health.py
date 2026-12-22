"""Review section provider implementation for Garmin health and running dynamics.

The provider is registered by the bundled ``health-review`` plugin
(``plugins/health-review``) through the plugin runtime; core no longer installs
it directly.  The module keeps thin compatibility helpers used by the legacy
``task-center health append`` flow.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from task_center.review_sections import ReviewContext, ReviewSection
from task_center.services import health

HEALTH_SECTION_ID = "garmin.health"
HEALTH_SECTION_TITLE = "本周健康（Garmin）"
HEALTH_SECTION_ORDER = 1000


class HealthReviewSectionProvider:
    """Provide the weekly ``本周数据`` health and running-dynamics lines."""

    id = HEALTH_SECTION_ID
    order = HEALTH_SECTION_ORDER

    async def section(self, ctx: ReviewContext) -> ReviewSection:
        payload = _resolve_payload(ctx)
        lines = [
            *health.render_week_data_health_lines(payload),
            *health.render_week_data_run_lines(payload),
        ]
        return ReviewSection(
            id=HEALTH_SECTION_ID,
            title=HEALTH_SECTION_TITLE,
            content="\n".join(lines),
            order=HEALTH_SECTION_ORDER,
            source_refs=("garmin", "health"),
            allow_ai_rewrite=False,
        )

    def strip_managed_content(self, content: str) -> str:
        """Remove Garmin health blocks before parent rollups."""

        return health.strip_health_sections(content)


def _resolve_payload(ctx: ReviewContext) -> dict[str, Any] | None:
    if ctx.payload is not None:
        return ctx.payload
    if ctx.data_dir is None:
        return None
    return health.load_week_health(ctx.data_dir, ctx.week)


def has_health_append_section(content: str) -> bool:
    return health.has_health_append_section(content)


def load_week_health(weekly_dir: Path, week: str) -> dict[str, Any] | None:
    return health.load_week_health(weekly_dir, week)


def render_append_section(payload: dict[str, Any] | None) -> str:
    return health.render_append_section(payload)


def replace_health_append_section(content: str, section: str) -> str:
    return health.replace_health_append_section(content, section)
