"""Weekly summary generation, verification, and auto-backfill."""

from __future__ import annotations

import secrets
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select

from task_center.config import Config
from task_center.review_sections import ReviewContext, ReviewSection, collect_review_sections
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import (
    build_weekly_content,
    list_week_entries,
    local_today,
)
from task_center.services.planner_metrics import (
    collect_week_metrics_from_manual,
    resolve_week_metrics,
    verify_metrics,
)
from task_center.services.planner_summaries._common import (
    _get_meta,
    _health_weekly_dir,
    _set_meta,
    summary_dict,
)
from task_center.services.planner_summaries.crud import summary_for_period
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import week_end, week_label, week_start


async def _collect_review_section_lines(
    db: Database,
    config: Config,
    *,
    owner_id: str,
    week: str,
    start: date,
    end: date,
    entries: list[Any] | None = None,
    metrics: dict[str, Any] | None = None,
) -> list[str]:
    data_dir = await _health_weekly_dir(db, config, owner_id)
    ctx = ReviewContext(
        week=week,
        start=start,
        end=end,
        config=config,
        data_dir=data_dir,
        payload=None,
        entries=tuple(entries or ()),
        metrics=metrics,
    )
    sections = await collect_review_sections(ctx)
    return _render_review_sections(sections)


def _render_review_sections(sections: list[ReviewSection]) -> list[str]:
    lines: list[str] = []
    for section in sections:
        for line in section.content.splitlines():
            lines.append(line)
    return lines


async def generate_weekly_summary(
    db: Database,
    config: Config,
    start: date,
    *,
    force: bool = False,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    end = week_end(start)
    title = f"{week_label(start)} 周总结"
    entries = await list_week_entries(db, start, actor=acting)
    metrics = await resolve_week_metrics(db, start, actor=acting)
    existing_for_verify = await summary_for_period(db, start, end, actor=acting)
    source_content = existing_for_verify.content if existing_for_verify is not None else ""
    review_section_lines = await _collect_review_section_lines(
        db,
        config,
        owner_id=acting.id,
        week=week_label(start),
        start=start,
        end=end,
        entries=entries,
        metrics=metrics,
    )
    content = build_weekly_content(
        title,
        start,
        end,
        entries,
        timezone=config.timezone,
        metrics=metrics,
        source_content=source_content,
        review_section_lines=review_section_lines,
    )
    now = now_iso()
    async with db.write_lock, db.session() as session:
        existing = await session.scalar(
            select(PlannerSummary).where(
                PlannerSummary.owner_id == acting.id,
                PlannerSummary.period_start == start.isoformat(),
                PlannerSummary.period_end == end.isoformat(),
            )
        )
        if existing is not None:
            if not force:
                return summary_dict(existing)
            existing.title = title
            existing.content = content
            existing.source = "cards"
            existing.actor_id = acting.id
            existing.meta = {"generation": "rules", "ai_status": "not_used"}
            existing.generated_at = now
            existing.edited_at = None
            existing.updated_at = now
            await session.commit()
            return summary_dict(existing)
        summary = PlannerSummary(
            id=f"ps_{secrets.token_hex(8)}",
            owner_id=acting.id,
            actor_id=acting.id,
            title=title,
            period_kind="week",
            period_start=start.isoformat(),
            period_end=end.isoformat(),
            parent_id=None,
            content=content,
            source="cards",
            meta={"generation": "rules", "ai_status": "not_used"},
            generated_at=now,
            edited_at=None,
            created_at=now,
            updated_at=now,
        )
        session.add(summary)
        await session.commit()
    return summary_dict(summary)


async def verify_weekly_summary(
    db: Database, start: date, *, actor: AuthUser | None = None
) -> dict[str, Any]:
    """Verify one week without generating or modifying a summary."""
    acting = await access.resolve_actor(db, actor)
    end = week_end(start)
    entries = await list_week_entries(db, start, actor=acting)
    metrics = await resolve_week_metrics(db, start, actor=acting)
    collected = collect_week_metrics_from_manual(entries, metrics)
    summary = await summary_for_period(db, start, end, actor=acting)
    content = summary.content if summary is not None else ""
    conflicts = verify_metrics(collected, content)
    return {
        "week": week_label(start),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "title": summary.title if summary is not None else f"{week_label(start)} 周总结",
        "has_summary": summary is not None,
        "metrics": collected,
        "conflicts": conflicts,
    }


async def ensure_previous_week_summary(
    db: Database,
    config: Config,
    *,
    now: datetime | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any] | None:
    acting = await access.resolve_actor(db, actor)
    today = local_today(config, now)
    previous_start = week_start(today) - timedelta(days=7)
    label = week_label(previous_start)
    if await _get_meta(db, "auto_week", actor=acting) == label:
        return None
    end = week_end(previous_start)
    async with db.session() as session:
        existing = await session.scalar(
            select(PlannerSummary).where(
                PlannerSummary.owner_id == acting.id,
                PlannerSummary.period_start == previous_start.isoformat(),
                PlannerSummary.period_end == end.isoformat(),
            )
        )
    if existing is not None:
        await _set_meta(db, "auto_week", label, actor=acting)
        return summary_dict(existing)
    entries = await list_week_entries(db, previous_start, actor=acting)
    if not entries:
        return None
    summary = await generate_weekly_summary(db, config, previous_start, force=False, actor=acting)
    await _set_meta(db, "auto_week", label, actor=acting)
    return summary
