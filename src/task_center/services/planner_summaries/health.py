"""Weekly summary health-section append and Garmin run-marker cleanup."""

from __future__ import annotations

from typing import Any

from task_center.config import Config
from task_center.errors import NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import strip_garmin_run_marker_lines
from task_center.services.planner_summaries._common import (
    _health_weekly_dir,
    summary_dict,
)
from task_center.services.planner_summaries.crud import summary_for_period, update_summary
from task_center.storage.db import Database
from task_center.weekutil import parse_week_label, week_end, week_label


async def clean_run_markers(
    db: Database,
    week: str,
    *,
    dry_run: bool = False,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    """Remove standalone Garmin run marker lines from one generated weekly summary."""
    acting = await access.resolve_actor(db, actor)
    try:
        start = parse_week_label(week)
    except ValueError as exc:
        raise ValidationError(str(exc), code="invalid_week") from exc
    label = week_label(start)
    end = week_end(start)
    summary = await summary_for_period(db, start, end, actor=acting)
    if summary is None:
        raise NotFoundError(f"{label} 没有周总结", code="summary_not_found")
    cleaned, removed = strip_garmin_run_marker_lines(summary.content)
    if dry_run:
        return {
            "status": "dry_run",
            "week": label,
            "removed": removed,
            "summary": summary_dict(summary),
            "content": cleaned,
        }
    if removed == 0:
        return {
            "status": "noop",
            "week": label,
            "removed": 0,
            "summary": summary_dict(summary),
        }
    updated = await update_summary(
        db, summary.id, title=summary.title, content=cleaned, actor=acting
    )
    return {
        "status": "cleaned",
        "week": label,
        "removed": removed,
        "summary": updated,
    }


async def append_health_section(
    db: Database,
    config: Config,
    week: str,
    *,
    dry_run: bool = False,
    update: bool = False,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    """Append or replace the Garmin health section in one week's summary.

    This uses the same ``update_summary`` service as the summary edit page; it
    never writes SQL directly. Existing health sections are left untouched
    unless ``update`` is true, in which case only that H2 section is replaced.
    """
    acting = await access.resolve_actor(db, actor)
    try:
        start = parse_week_label(week)
    except ValueError as exc:
        raise ValidationError(str(exc), code="invalid_week") from exc
    label = week_label(start)
    end = week_end(start)
    summary = await summary_for_period(db, start, end, actor=acting)
    if summary is None:
        raise NotFoundError(f"{label} 没有周总结", code="summary_not_found")
    from task_center.services import review_health

    has_section = review_health.has_health_append_section(summary.content)
    if has_section and not update:
        return {
            "status": "exists",
            "week": label,
            "summary": summary_dict(summary),
            "section": "",
        }
    weekly_dir = await _health_weekly_dir(db, config, acting.id)
    payload = review_health.load_week_health(weekly_dir, label)
    section = review_health.render_append_section(payload)
    if dry_run:
        return {
            "status": "dry_run",
            "week": label,
            "summary": summary_dict(summary),
            "section": section,
            "replaced": has_section,
        }
    if has_section:
        content = review_health.replace_health_append_section(summary.content, section)
        updated = await update_summary(
            db, summary.id, title=summary.title, content=content, actor=acting
        )
        return {
            "status": "updated",
            "week": label,
            "summary": updated,
            "section": section,
        }
    existing = summary.content.rstrip()
    content = f"{existing}\n\n{section}" if existing else section
    updated = await update_summary(
        db, summary.id, title=summary.title, content=content, actor=acting
    )
    return {
        "status": "appended",
        "week": label,
        "summary": updated,
        "section": section,
    }
