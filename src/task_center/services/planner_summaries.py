"""Weekly summaries, parent summaries, and AI-assisted aggregation."""

from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sqlalchemy import func, select, update

from task_center.ai import AiError, ParentSummaryAI
from task_center.config import Config
from task_center.errors import AppError, ConflictError, NotFoundError, ValidationError
from task_center.markdown import render_markdown
from task_center.review_sections import (
    ReviewContext,
    ReviewSection,
    collect_review_sections,
    strip_review_sections,
)
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import (
    KIND_LABELS,
    TOP_TAGS,
    build_weekly_content,
    demote_headings,
    list_week_entries,
    local_today,
    strip_garmin_run_marker_lines,
    summary_period_label,
)
from task_center.services.planner_metrics import (
    collect_week_metrics_from_manual,
    resolve_week_metrics,
    verify_metrics,
)
from task_center.storage.db import Database
from task_center.storage.models import PlannerMeta, PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import (
    days_between,
    detect_period_kind,
    format_period,
    level_key,
    majority_month,
    majority_quarter,
    majority_year,
    parse_date,
    parse_week_label,
    periods_touch_or_overlap,
    quarter_label,
    week_end,
    week_label,
    week_start,
)

GENERATION_LABELS = {"ai": "AI 汇总", "rules": "规则汇总", "manual": "手动"}
SOURCE_LABELS = {"cards": "周卡片", "children": "子总结", "manual": "手动"}
AI_STATUS_LABELS = {
    "ok": "AI 汇总",
    "failed": "AI 失败，规则汇总",
    "disabled": "AI 未启用，规则汇总",
    "not_used": "规则汇总",
}

PARENT_SYSTEM_PROMPT = "你是中文总结编辑。只输出 Markdown 正文，从 ## 开始，不要 H1，不要代码围栏。"
APPEND_SYSTEM_PROMPT = (
    "你是中文总结编辑。只输出合并后的 Markdown 正文，从 ## 开始，不要 H1，不要代码围栏。"
)
_H2_TAG_RE = re.compile(r"^##\s+(工作|生活)\s*$", re.MULTILINE)


def summary_dict(summary: PlannerSummary, *, child_count: int = 0) -> dict[str, Any]:
    meta = dict(summary.meta or {})
    default_generation = "manual" if summary.source == "manual" else "rules"
    generation = str(meta.get("generation") or default_generation)
    ai_status = str(meta.get("ai_status") or ("not_used" if summary.source == "cards" else ""))
    return {
        "id": summary.id,
        "owner_id": summary.owner_id,
        "actor_id": summary.actor_id,
        "title": summary.title,
        "period_kind": summary.period_kind,
        "period_kind_label": KIND_LABELS.get(summary.period_kind, summary.period_kind),
        "period_start": summary.period_start,
        "period_end": summary.period_end,
        "period_label": summary_period_label(
            parse_date(summary.period_start), parse_date(summary.period_end)
        ),
        "parent_id": summary.parent_id,
        "content": summary.content,
        "content_html": render_markdown(summary.content),
        "source": summary.source,
        "source_label": SOURCE_LABELS.get(summary.source, summary.source),
        "meta": meta,
        "generation": generation,
        "generation_label": GENERATION_LABELS.get(generation, generation),
        "ai_status": ai_status,
        "ai_status_label": AI_STATUS_LABELS.get(ai_status, ""),
        "ai_error": str(meta.get("ai_error") or ""),
        "generated_at": summary.generated_at,
        "edited_at": summary.edited_at,
        "created_at": summary.created_at,
        "updated_at": summary.updated_at,
        "child_count": child_count,
    }


async def get_summary(
    db: Database,
    summary_id: str,
    *,
    actor: AuthUser | None = None,
    for_write: bool = False,
) -> PlannerSummary:
    acting = await access.resolve_actor(db, actor)
    async with db.session() as session:
        summary = await session.get(PlannerSummary, summary_id)
    if summary is None:
        raise NotFoundError("总结不存在", code="summary_not_found")
    if for_write:
        await access.assert_can_write(db, acting, summary.owner_id)
    else:
        await access.assert_can_view(db, acting, summary.owner_id)
    return summary


async def _get_meta(
    db: Database, key: str, *, actor: AuthUser | None = None, owner_id: str | None = None
) -> str | None:
    if owner_id is None:
        acting = await access.resolve_actor(db, actor)
        owner_id = acting.id
    async with db.session() as session:
        row = await session.get(PlannerMeta, (owner_id, key))
    return row.value if row is not None else None


async def _set_meta(
    db: Database,
    key: str,
    value: str,
    *,
    actor: AuthUser | None = None,
) -> None:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        row = await session.get(PlannerMeta, (acting.id, key))
        if row is None:
            session.add(
                PlannerMeta(
                    owner_id=acting.id,
                    key=key,
                    actor_id=acting.id,
                    value=value,
                    updated_at=now_iso(),
                )
            )
        else:
            row.value = value
            row.actor_id = acting.id
            row.updated_at = now_iso()
        await session.commit()


async def _period_conflict(
    session: Any,
    start: date,
    end: date,
    *,
    owner_id: str,
    exclude_id: str | None = None,
) -> PlannerSummary | None:
    statement = select(PlannerSummary).where(
        PlannerSummary.owner_id == owner_id,
        PlannerSummary.period_start == start.isoformat(),
        PlannerSummary.period_end == end.isoformat(),
    )
    if exclude_id:
        statement = statement.where(PlannerSummary.id != exclude_id)
    return cast(PlannerSummary | None, await session.scalar(statement))


async def create_standalone_summary(
    db: Database,
    *,
    title: str,
    period_start: str,
    period_end: str,
    content: str,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    clean_title = title.strip()
    if not clean_title:
        raise ValidationError("总结标题不能为空", code="invalid_summary")
    if len(clean_title) > 200:
        raise ValidationError("总结标题不能超过 200 个字符", code="invalid_summary")
    try:
        start = parse_date(period_start)
        end = parse_date(period_end)
    except ValueError as exc:
        raise ValidationError(str(exc), code="invalid_summary") from exc
    if end < start:
        raise ValidationError("总结结束日期不能早于开始日期", code="invalid_summary")
    if days_between(start, end) < 7:
        raise ValidationError("总结周期至少为 7 天", code="invalid_summary")
    body = content.strip()
    if len(body) > 200000:
        raise ValidationError("总结内容过长", code="invalid_summary")
    now = now_iso()
    summary = PlannerSummary(
        id=f"ps_{secrets.token_hex(8)}",
        owner_id=acting.id,
        actor_id=acting.id,
        title=clean_title,
        period_kind=detect_period_kind(start, end),
        period_start=start.isoformat(),
        period_end=end.isoformat(),
        parent_id=None,
        content=body,
        source="manual",
        meta={"generation": "manual", "ai_status": "not_used"},
        generated_at=None,
        edited_at=now,
        created_at=now,
        updated_at=now,
    )
    async with db.write_lock, db.session() as session:
        if await _period_conflict(session, start, end, owner_id=acting.id) is not None:
            raise ConflictError("该周期已有总结", code="summary_period_conflict")
        session.add(summary)
        await session.commit()
    return summary_dict(summary)


def owner_health_dir(config: Config, owner_id: str) -> Path:
    """Owner-scoped health directory under the data dir (spaces - owner - health)."""
    return config.data_dir / "spaces" / owner_id / "health"


async def _health_weekly_dir(db: Database, config: Config, owner_id: str) -> Path:
    """Return the owner's health weekly dir, falling back to legacy global for admin."""
    owner_weekly = owner_health_dir(config, owner_id) / "weekly"
    if owner_weekly.is_dir():
        return owner_weekly
    default_admin = await access.ensure_default_admin(db)
    if owner_id == default_admin.id:
        return config.health.weekly_dir
    return owner_weekly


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


async def summary_for_period(
    db: Database,
    start: date,
    end: date,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> PlannerSummary | None:
    if owner_id is None:
        acting = await access.resolve_actor(db, actor)
        owner_id = acting.id
    async with db.session() as session:
        return await session.scalar(
            select(PlannerSummary).where(
                PlannerSummary.owner_id == owner_id,
                PlannerSummary.period_start == start.isoformat(),
                PlannerSummary.period_end == end.isoformat(),
            )
        )


async def list_root_summaries(
    db: Database, *, actor: AuthUser | None = None, owner_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id.in_(owner_ids))
            .where(PlannerSummary.parent_id.is_(None))
            .order_by(PlannerSummary.period_end.desc(), PlannerSummary.title)
        )
        roots = list(result.scalars())
        counts_result = await session.execute(
            select(PlannerSummary.parent_id, func.count())
            .where(PlannerSummary.owner_id.in_(owner_ids))
            .where(PlannerSummary.parent_id.is_not(None))
            .group_by(PlannerSummary.parent_id)
        )
        counts = {str(parent_id): int(count) for parent_id, count in counts_result.all()}
    return [summary_dict(root, child_count=counts.get(root.id, 0)) for root in roots]


async def list_children(
    db: Database,
    parent_id: str,
    *,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id.in_(owner_ids))
            .where(PlannerSummary.parent_id == parent_id)
            .order_by(PlannerSummary.period_start)
        )
        return [summary_dict(child) for child in result.scalars()]


async def _load_tree(
    db: Database,
    parent_id: str,
    seen: set[str],
    *,
    owner_ids: list[str],
) -> list[dict[str, Any]]:
    if parent_id in seen:
        return []
    seen.add(parent_id)
    children = await list_children(db, parent_id, owner_ids=owner_ids)
    for child in children:
        child["children"] = await _load_tree(db, str(child["id"]), seen, owner_ids=owner_ids)
    return children


async def summary_detail(
    db: Database,
    summary_id: str,
    config: Config,
    *,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    owners = await access.readable_owner_ids(db, acting)
    summary = await get_summary(db, summary_id, actor=acting)
    parent = None
    if summary.parent_id:
        parent = await get_summary(db, summary.parent_id, actor=acting)
    children = await list_children(db, summary.id, owner_ids=owners)
    data = summary_dict(summary, child_count=len(children))
    ended = parse_date(summary.period_end) < local_today(config)
    data["parent"] = summary_dict(parent) if parent is not None else None
    data["children"] = children
    data["tree"] = await _load_tree(db, summary.id, set(), owner_ids=owners)
    data["can_create_parent"] = ended
    data["can_append"] = summary.parent_id is None and ended
    data["ai_enabled"] = config.ai.enabled
    data["ai_warning"] = ""
    if data["generation"] == "rules" and data["ai_status"] in {"failed", "disabled"}:
        data["ai_warning"] = "AI 汇总不可用，已使用规则汇总。" + (
            f"原因：{data['ai_error']}" if data["ai_error"] else ""
        )
    if summary.source == "cards":
        data["week"] = week_label(parse_date(summary.period_start))
    return data


async def update_summary(
    db: Database,
    summary_id: str,
    *,
    title: str,
    content: str,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    clean_title = title.strip()
    if not clean_title:
        raise ValidationError("总结标题不能为空", code="invalid_summary")
    if len(clean_title) > 200:
        raise ValidationError("总结标题不能超过 200 个字符", code="invalid_summary")
    if len(content) > 200000:
        raise ValidationError("总结内容过长", code="invalid_summary")
    now = now_iso()
    async with db.write_lock, db.session() as session:
        summary = await session.get(PlannerSummary, summary_id)
        if summary is None:
            raise NotFoundError("总结不存在", code="summary_not_found")
        await access.assert_can_write(db, acting, summary.owner_id)
        summary.title = clean_title
        summary.content = content
        summary.actor_id = acting.id
        summary.edited_at = now
        summary.updated_at = now
        await session.commit()
    return summary_dict(summary)


async def delete_summary(
    db: Database, summary_id: str, *, actor: AuthUser | None = None
) -> str | None:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        summary = await session.get(PlannerSummary, summary_id)
        if summary is None:
            raise NotFoundError("总结不存在", code="summary_not_found")
        await access.assert_can_write(db, acting, summary.owner_id)
        parent_id = summary.parent_id
        await session.execute(
            update(PlannerSummary)
            .where(PlannerSummary.parent_id == summary_id)
            .values(parent_id=None)
        )
        await session.delete(summary)
        await session.commit()
    return parent_id


# ---------------------------------------------------------------------------
# Parent creation


def default_parent_title(kind: str, start: date, end: date) -> str:
    if kind == "week":
        return f"{week_label(start)} 周总结"
    if kind == "month":
        year, month = majority_month(start, end)
        return f"{year}年{month}月总结"
    if kind == "quarter":
        year, quarter = majority_quarter(start, end)
        return quarter_label(year, quarter) + "总结"
    if kind == "year":
        if start.year == end.year:
            return f"{start.year}年总结"
        return f"{start.year}年 ~ {end.year}年总结"
    if (
        start.month == 1
        and start.day == 1
        and end.month == 12
        and end.day == 31
        and end.year > start.year
    ):
        return f"{start.year}年 ~ {end.year}年总结"
    return f"{format_period(start, end)} 总结"


def _row_level(summary: PlannerSummary) -> tuple[str, int]:
    return level_key(
        summary.period_kind,
        parse_date(summary.period_start),
        parse_date(summary.period_end),
    )


def _topmost(summary: PlannerSummary, by_id: dict[str, PlannerSummary]) -> PlannerSummary:
    current = summary
    seen: set[str] = set()
    while current.parent_id and current.parent_id in by_id and current.id not in seen:
        seen.add(current.id)
        current = by_id[current.parent_id]
    return current


def _bucket_match(left: PlannerSummary, right: PlannerSummary) -> bool:
    left_start = parse_date(left.period_start)
    left_end = parse_date(left.period_end)
    right_start = parse_date(right.period_start)
    right_end = parse_date(right.period_end)
    if left.period_kind == "week" and right.period_kind == "week":
        return majority_month(left_start, left_end) == majority_month(right_start, right_end)
    if left.period_kind == "month" and right.period_kind == "month":
        return majority_quarter(left_start, left_end) == majority_quarter(right_start, right_end)
    if left.period_kind == "quarter" and right.period_kind == "quarter":
        return majority_year(left_start, left_end) == majority_year(right_start, right_end)
    return True


def _expand_run(
    all_level: list[PlannerSummary],
    target: PlannerSummary,
    root_ids: set[str],
    *,
    respect_bucket: bool,
) -> list[PlannerSummary]:
    index = next((i for i, item in enumerate(all_level) if item.id == target.id), None)
    if index is None or target.id not in root_ids:
        return []
    left = index
    right = index
    while left - 1 >= 0:
        candidate = all_level[left - 1]
        if candidate.id not in root_ids:
            break
        if respect_bucket and not _bucket_match(candidate, target):
            break
        left -= 1
    while right + 1 < len(all_level):
        candidate = all_level[right + 1]
        if candidate.id not in root_ids:
            break
        if respect_bucket and not _bucket_match(candidate, target):
            break
        right += 1
    return all_level[left : right + 1]


def _validate_range(
    all_level: list[PlannerSummary],
    topmost: PlannerSummary,
    start_id: str,
    end_id: str,
    today: date,
) -> dict[str, Any]:
    errors: list[str] = []
    ids = [item.id for item in all_level]
    if start_id not in ids:
        errors.append("起始总结不在同级列表中")
    if end_id not in ids:
        errors.append("结束总结不在同级列表中")
    if errors:
        return {"errors": errors, "children": [], "preview": None}
    start_index = ids.index(start_id)
    end_index = ids.index(end_id)
    if start_index > end_index:
        errors.append("起始总结必须早于或等于结束总结")
        return {"errors": errors, "children": [], "preview": None}
    children = all_level[start_index : end_index + 1]
    for index, child in enumerate(children):
        if child.parent_id is not None:
            errors.append(f"区间内 {child.title} 已有父总结，不能跨过")
        if parse_date(child.period_end) >= today:
            errors.append(f"区间内 {child.title} 尚未结束")
        if index and parse_date(child.period_start) <= parse_date(children[index - 1].period_end):
            errors.append(f"区间内 {child.title} 与上一个总结周期重叠")
    if topmost.id not in {child.id for child in children}:
        errors.append("区间必须包含当前总结")
    if len(children) < 2:
        errors.append("至少需要选择 2 个同级总结")
    if errors:
        return {"errors": errors, "children": [], "preview": None}
    start = min(parse_date(child.period_start) for child in children)
    end = max(parse_date(child.period_end) for child in children)
    kind = detect_period_kind(start, end)
    preview = {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "period_kind": kind,
        "period_kind_label": KIND_LABELS.get(kind, kind),
        "period_label": summary_period_label(start, end),
        "title": default_parent_title(kind, start, end),
        "child_count": len(children),
    }
    return {"errors": [], "children": children, "preview": preview}


async def parent_plan(
    db: Database,
    config: Config,
    summary_id: str,
    *,
    start_id: str | None = None,
    end_id: str | None = None,
    now: datetime | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    current = await get_summary(db, summary_id, actor=acting)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary).where(PlannerSummary.owner_id == acting.id)
        )
        all_rows = list(result.scalars())
    by_id = {item.id: item for item in all_rows}
    topmost = _topmost(current, by_id)
    today = local_today(config, now)
    level = _row_level(topmost)
    all_level = sorted(
        (item for item in all_rows if _row_level(item) == level),
        key=lambda item: (item.period_start, item.period_end),
    )
    roots_ended = [
        item for item in all_level if item.parent_id is None and parse_date(item.period_end) < today
    ]
    root_ids = {item.id for item in roots_ended}
    default_run = _expand_run(all_level, topmost, root_ids, respect_bucket=True)
    if len(default_run) < 2:
        default_run = _expand_run(all_level, topmost, root_ids, respect_bucket=False)
    default_start = default_run[0].id if default_run else topmost.id
    default_end = default_run[-1].id if default_run else topmost.id
    chosen_start = start_id or default_start
    chosen_end = end_id or default_end
    validation = _validate_range(all_level, topmost, chosen_start, chosen_end, today)
    errors = list(validation["errors"])
    target_ended = parse_date(topmost.period_end) < today
    if not target_ended and not errors:
        errors.append("当前总结尚未结束，不能建立父总结")
    candidates = [summary_dict(item, child_count=0) for item in roots_ended]
    selected = [summary_dict(item, child_count=0) for item in validation["children"]]
    parent_info = None
    if current.parent_id and current.parent_id in by_id:
        parent_info = summary_dict(by_id[current.parent_id])
    return {
        "current": summary_dict(current),
        "target": summary_dict(topmost),
        "topmost_is_current": topmost.id == current.id,
        "parent": parent_info,
        "candidates": candidates,
        "selected": selected,
        "start_id": chosen_start,
        "end_id": chosen_end,
        "default_start_id": default_start,
        "default_end_id": default_end,
        "preview": validation["preview"],
        "errors": errors,
        "has_candidates": len(roots_ended) >= 2,
        "target_ended": target_ended,
        "ai_enabled": config.ai.enabled,
        "level_label": KIND_LABELS.get(topmost.period_kind, topmost.period_kind),
    }


def clean_ai_body(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    lines = [line for line in text.splitlines() if not re.match(r"^#\s+", line)]
    text = "\n".join(lines).strip()
    if not text:
        raise AiError("AI 输出为空")
    if not _H2_TAG_RE.search(text):
        raise AiError("AI 输出缺少 ## 工作 或 ## 生活 标题")
    return text


def _compose(title: str, start: date, end: date, body: str) -> str:
    return f"# {title}\n\n> {format_period(start, end)}\n\n{body.strip()}\n"


def _truncate_input(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n\n[内容已截断]", True


def _extract_section(content: str, label: str) -> str:
    lines = content.splitlines()
    collecting = False
    collected: list[str] = []
    for line in lines:
        if line.startswith("## "):
            heading = line[3:].strip()
            if collecting:
                break
            if heading == label:
                collecting = True
            continue
        if collecting:
            collected.append(line)
    return "\n".join(collected).strip()


def build_parent_content(title: str, start: date, end: date, children: list[dict[str, Any]]) -> str:
    lines = [f"# {title}", "", f"> {format_period(start, end)}", ""]
    used: set[str] = set()
    for _top, label in TOP_TAGS.items():
        sections = []
        for child in children:
            body = _extract_section(strip_review_sections(str(child["content"])), label)
            if body:
                sections.append((child, body))
                used.add(str(child["id"]))
        if not sections:
            continue
        lines.append(f"## {label}")
        lines.append("")
        for child, body in sections:
            lines.append(f"### {child['title']}")
            lines.append("")
            lines.append(f"> {child['period_start']} ~ {child['period_end']}")
            lines.append("")
            lines.append(demote_headings(body, 2))
            lines.append("")
    unknown = [child for child in children if str(child["id"]) not in used]
    if unknown:
        if "## 工作" not in lines:
            lines.extend(["## 工作", ""])
        for child in unknown:
            lines.append(f"### {child['title']}")
            lines.append("")
            lines.append(f"> {child['period_start']} ~ {child['period_end']}")
            lines.append("")
            lines.append(demote_headings(strip_review_sections(str(child["content"])), 2))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parent_prompt(title: str, start: date, end: date, children: list[dict[str, Any]]) -> str:
    parts = [f"父总结标题：{title}", f"周期：{format_period(start, end)}", ""]
    for child in children:
        parts.append(f"## 子总结：{child['title']}")
        parts.append(f"周期：{child['period_start']} ~ {child['period_end']}")
        parts.append("")
        parts.append(strip_review_sections(str(child["content"])))
        parts.append("")
    parts.append("请按 tag 形成 ## 工作 / ## 生活 和必要的 ### 子标签，汇总以上子总结。")
    return "\n".join(parts)


async def create_parent_summary(
    db: Database,
    config: Config,
    summary_id: str,
    *,
    start_id: str,
    end_id: str,
    ai: ParentSummaryAI | None = None,
    now: datetime | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    plan = await parent_plan(
        db, config, summary_id, start_id=start_id, end_id=end_id, now=now, actor=acting
    )
    if plan["errors"]:
        raise ValidationError("；".join(plan["errors"]), code="invalid_parent_range")
    preview = plan["preview"]
    if preview is None:
        raise ValidationError("无法创建父总结", code="invalid_parent_range")
    children = plan["selected"]
    start = parse_date(preview["period_start"])
    end = parse_date(preview["period_end"])
    prompt = _parent_prompt(preview["title"], start, end, children)
    prompt, truncated = _truncate_input(prompt, config.ai.max_input_chars)
    generation = "rules"
    ai_status = "disabled"
    ai_error = ""
    ai_model = ""
    body = ""
    if ai is not None:
        try:
            body = clean_ai_body(await ai.summarize(system=PARENT_SYSTEM_PROMPT, prompt=prompt))
            generation = "ai"
            ai_status = "ok"
            ai_model = ai.model
        except AiError as exc:
            ai_status = "failed"
            ai_error = str(exc)[:500]
        except Exception as exc:
            ai_status = "failed"
            ai_error = f"{type(exc).__name__}: {exc}"[:500]
    pre_child_ids = {str(child["id"]) for child in children}
    generated_at = now_iso()
    meta: dict[str, Any] = {
        "generation": generation,
        "ai_status": ai_status,
        "ai_model": ai_model,
        "ai_prompt_version": config.ai.prompt_version,
        "ai_input_chars": len(prompt),
        "ai_input_truncated": truncated,
        "ai_generated_at": generated_at,
    }
    if ai_error:
        meta["ai_error"] = ai_error
    async with db.write_lock, db.session() as session:
        fresh = await _parent_plan_session(
            db, config, session, summary_id, start_id, end_id, now, owner_id=acting.id
        )
        if fresh["errors"]:
            raise ConflictError("；".join(fresh["errors"]), code="parent_plan_changed")
        fresh_preview = fresh["preview"]
        if fresh_preview is None:
            raise ValidationError("无法创建父总结", code="invalid_parent_range")
        fresh_child_ids = {child.id for child in fresh["selected"]}
        if fresh_child_ids != pre_child_ids:
            raise ConflictError("子总结在生成期间发生变化，请重试", code="parent_plan_changed")
        fresh_start = parse_date(fresh_preview["period_start"])
        fresh_end = parse_date(fresh_preview["period_end"])
        if await _period_conflict(session, fresh_start, fresh_end, owner_id=acting.id) is not None:
            raise ConflictError("该周期已有总结", code="summary_period_conflict")
        if generation == "ai" and body:
            fresh_content = _compose(fresh_preview["title"], fresh_start, fresh_end, body)
        else:
            fresh_selected = [summary_dict(child) for child in fresh["selected"]]
            fresh_content = build_parent_content(
                fresh_preview["title"], fresh_start, fresh_end, fresh_selected
            )
        parent = PlannerSummary(
            id=f"ps_{secrets.token_hex(8)}",
            owner_id=acting.id,
            actor_id=acting.id,
            title=fresh_preview["title"],
            period_kind=fresh_preview["period_kind"],
            period_start=fresh_start.isoformat(),
            period_end=fresh_end.isoformat(),
            parent_id=None,
            content=fresh_content,
            source="children",
            meta=meta,
            generated_at=generated_at,
            edited_at=None,
            created_at=generated_at,
            updated_at=generated_at,
        )
        session.add(parent)
        child_ids = [child.id for child in fresh["selected"]]
        await session.execute(
            update(PlannerSummary)
            .where(PlannerSummary.owner_id == acting.id)
            .where(PlannerSummary.id.in_(child_ids))
            .values(parent_id=parent.id, updated_at=generated_at)
        )
        await session.commit()
    return summary_dict(parent, child_count=len(child_ids))


async def _parent_plan_session(
    db: Database,
    config: Config,
    session: Any,
    summary_id: str,
    start_id: str,
    end_id: str,
    now: datetime | None,
    *,
    owner_id: str,
) -> dict[str, Any]:
    del db
    result = await session.execute(
        select(PlannerSummary).where(PlannerSummary.owner_id == owner_id)
    )
    all_rows = list(result.scalars())
    by_id = {item.id: item for item in all_rows}
    current = by_id.get(summary_id)
    if current is None:
        raise NotFoundError("总结不存在", code="summary_not_found")
    topmost = _topmost(current, by_id)
    today = local_today(config, now)
    level = _row_level(topmost)
    all_level = sorted(
        (item for item in all_rows if _row_level(item) == level),
        key=lambda item: (item.period_start, item.period_end),
    )
    validation = _validate_range(all_level, topmost, start_id, end_id, today)
    validation["selected"] = validation["children"]
    return validation


# ---------------------------------------------------------------------------
# Append


def _duration(summary: PlannerSummary) -> int:
    return days_between(parse_date(summary.period_start), parse_date(summary.period_end))


def _periods_overlap(left: PlannerSummary, right: PlannerSummary) -> bool:
    left_start = parse_date(left.period_start)
    left_end = parse_date(left.period_end)
    right_start = parse_date(right.period_start)
    right_end = parse_date(right.period_end)
    return left_start <= right_end and right_start <= left_end


def _append_majority_match(child: PlannerSummary, parent: PlannerSummary) -> bool:
    child_start = parse_date(child.period_start)
    child_end = parse_date(child.period_end)
    parent_start = parse_date(parent.period_start)
    parent_end = parse_date(parent.period_end)
    if child.period_kind == "week":
        return majority_month(child_start, child_end) == majority_month(parent_start, parent_end)
    if child.period_kind == "month":
        return majority_quarter(child_start, child_end) == majority_quarter(
            parent_start, parent_end
        )
    if child.period_kind == "quarter":
        return majority_year(child_start, child_end) == majority_year(parent_start, parent_end)
    return False


async def append_plan(
    db: Database,
    config: Config,
    summary_id: str,
    *,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    child = await get_summary(db, summary_id, actor=acting)
    today = local_today(config)
    errors: list[str] = []
    if child.parent_id is not None:
        errors.append("当前总结已有父总结，不能再次追加")
    if parse_date(child.period_end) >= today:
        errors.append("当前总结尚未结束，不能追加")
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id == acting.id)
            .where(PlannerSummary.parent_id.is_(None))
            .where(PlannerSummary.id != child.id)
        )
        roots = list(result.scalars())
        child_result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id == acting.id)
            .where(PlannerSummary.parent_id.is_not(None))
        )
        existing_children = list(child_result.scalars())
    children_by_parent: dict[str, list[PlannerSummary]] = {}
    for row in existing_children:
        if row.parent_id:
            children_by_parent.setdefault(row.parent_id, []).append(row)
    child_start = parse_date(child.period_start)
    child_end = parse_date(child.period_end)
    candidates: list[dict[str, Any]] = []
    for parent in roots:
        parent_start = parse_date(parent.period_start)
        parent_end = parse_date(parent.period_end)
        if _duration(parent) <= _duration(child):
            continue
        if not periods_touch_or_overlap(child_start, child_end, parent_start, parent_end):
            continue
        siblings = children_by_parent.get(parent.id, [])
        if any(_periods_overlap(child, sibling) for sibling in siblings):
            continue
        new_start = min(child_start, parent_start)
        new_end = max(child_end, parent_end)
        data = summary_dict(parent)
        data["new_start"] = new_start.isoformat()
        data["new_end"] = new_end.isoformat()
        data["new_period_label"] = summary_period_label(new_start, new_end)
        data["contains_child"] = parent_start <= child_start and parent_end >= child_end
        data["majority_match"] = _append_majority_match(child, parent)
        candidates.append(data)
    candidates.sort(
        key=lambda item: (
            not item["majority_match"],
            not item["contains_child"],
            item["period_start"],
        )
    )
    return {
        "target": summary_dict(child),
        "candidates": candidates,
        "errors": errors,
        "ai_enabled": config.ai.enabled,
        "has_candidates": bool(candidates) and not errors,
    }


def _append_prompt(child: dict[str, Any], parent: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"父总结标题：{parent['title']}",
            f"现有周期：{parent['period_start']} ~ {parent['period_end']}",
            f"追加后周期：{parent['new_start']} ~ {parent['new_end']}",
            "",
            "## 现有父总结正文",
            strip_review_sections(str(parent["content"])) or "(空)",
            "",
            "## 新增子总结",
            f"标题：{child['title']}",
            f"周期：{child['period_start']} ~ {child['period_end']}",
            "",
            strip_review_sections(str(child["content"])),
            "",
            "请保留现有 tag 结构，把新增子总结合并进父总结，输出完整正文。",
        ]
    )


async def append_summary(
    db: Database,
    config: Config,
    summary_id: str,
    *,
    parent_id: str,
    ai: ParentSummaryAI | None = None,
    now: datetime | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    if ai is None:
        raise AppError(
            "追加需要启用 AI 汇总，请先配置 [ai] 和 API key",
            code="ai_unavailable",
            status_code=422,
        )
    plan = await append_plan(db, config, summary_id, actor=acting)
    if plan["errors"]:
        raise ValidationError("；".join(plan["errors"]), code="invalid_append")
    candidate = next((item for item in plan["candidates"] if item["id"] == parent_id), None)
    if candidate is None:
        raise ValidationError("选择的父总结不可用", code="invalid_append_parent")
    child = plan["target"]
    prompt = _append_prompt(child, candidate)
    prompt, truncated = _truncate_input(prompt, config.ai.max_input_chars)
    try:
        body = clean_ai_body(await ai.summarize(system=APPEND_SYSTEM_PROMPT, prompt=prompt))
    except AiError as exc:
        raise AppError(
            "AI 汇总失败，未追加任何内容",
            code="ai_failed",
            status_code=502,
            details={"reason": str(exc)},
        ) from exc
    except Exception as exc:
        raise AppError(
            "AI 汇总失败，未追加任何内容",
            code="ai_failed",
            status_code=502,
            details={"reason": f"{type(exc).__name__}: {exc}"},
        ) from exc
    stamp = now_iso()
    meta: dict[str, Any] = {
        "generation": "ai",
        "ai_status": "ok",
        "ai_model": ai.model,
        "ai_prompt_version": config.ai.prompt_version,
        "ai_input_chars": len(prompt),
        "ai_input_truncated": truncated,
        "ai_generated_at": stamp,
    }
    async with db.write_lock, db.session() as session:
        parent = await session.get(PlannerSummary, parent_id)
        fresh_child = await session.get(PlannerSummary, summary_id)
        if parent is None or fresh_child is None:
            raise NotFoundError("总结不存在", code="summary_not_found")
        if parent.owner_id != acting.id or fresh_child.owner_id != acting.id:
            raise NotFoundError("总结不存在", code="summary_not_found")
        if parent.parent_id is not None:
            raise ConflictError("父总结已有父总结，不能追加", code="invalid_append_parent")
        if fresh_child.parent_id is not None:
            raise ConflictError("当前总结已有父总结，不能追加", code="invalid_append")
        today = local_today(config, now)
        if parse_date(fresh_child.period_end) >= today:
            raise ConflictError("当前总结尚未结束，不能追加", code="invalid_append")
        if _duration(parent) <= _duration(fresh_child):
            raise ConflictError("父总结周期必须更长", code="invalid_append_parent")
        if not periods_touch_or_overlap(
            parse_date(fresh_child.period_start),
            parse_date(fresh_child.period_end),
            parse_date(parent.period_start),
            parse_date(parent.period_end),
        ):
            raise ConflictError("父总结与当前总结不相邻", code="invalid_append_parent")
        sibling_result = await session.execute(
            select(PlannerSummary).where(
                PlannerSummary.owner_id == acting.id,
                PlannerSummary.parent_id == parent.id,
                PlannerSummary.id != fresh_child.id,
            )
        )
        if any(_periods_overlap(fresh_child, sibling) for sibling in sibling_result.scalars()):
            raise ConflictError("父总结已有重叠的子总结", code="invalid_append")
        if (
            parent.content != str(candidate["content"])
            or parent.period_start != str(candidate["period_start"])
            or parent.period_end != str(candidate["period_end"])
        ):
            raise ConflictError("父总结在生成期间发生变化，请重试", code="append_plan_changed")
        new_start = min(parse_date(parent.period_start), parse_date(fresh_child.period_start))
        new_end = max(parse_date(parent.period_end), parse_date(fresh_child.period_end))
        if (
            await _period_conflict(
                session, new_start, new_end, owner_id=acting.id, exclude_id=parent.id
            )
            is not None
        ):
            raise ConflictError("合并后的周期已有其他总结", code="summary_period_conflict")
        content = _compose(parent.title, new_start, new_end, body)
        parent.period_start = new_start.isoformat()
        parent.period_end = new_end.isoformat()
        parent.content = content
        parent.source = "children"
        parent.actor_id = acting.id
        parent.meta = meta
        parent.generated_at = stamp
        parent.edited_at = None
        parent.updated_at = stamp
        fresh_child.parent_id = parent.id
        fresh_child.actor_id = acting.id
        fresh_child.updated_at = stamp
        await session.commit()
    return summary_dict(parent)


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


async def regenerate_summary(
    db: Database,
    config: Config,
    summary_id: str,
    *,
    ai: ParentSummaryAI | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    summary = await get_summary(db, summary_id, actor=acting)
    if summary.source == "manual":
        raise ValidationError("手动总结没有可重新生成的来源", code="cannot_regenerate")
    owner_id = summary.owner_id
    if summary.source == "cards":
        start = week_start(parse_date(summary.period_start))
        entries = await list_week_entries(db, start, actor=acting)
        end = week_end(start)
        review_section_lines = await _collect_review_section_lines(
            db,
            config,
            owner_id=owner_id,
            week=week_label(start),
            start=start,
            end=end,
            entries=entries,
        )
        content = build_weekly_content(
            summary.title,
            start,
            end,
            entries,
            timezone=config.timezone,
            review_section_lines=review_section_lines,
        )
        stamp = now_iso()
        async with db.write_lock, db.session() as session:
            fresh = await session.get(PlannerSummary, summary_id)
            if fresh is None:
                raise NotFoundError("总结不存在", code="summary_not_found")
            if fresh.owner_id != owner_id:
                raise NotFoundError("总结不存在", code="summary_not_found")
            await access.assert_can_write(db, acting, fresh.owner_id)
            fresh.content = content
            fresh.source = "cards"
            fresh.actor_id = acting.id
            fresh.meta = {"generation": "rules", "ai_status": "not_used"}
            fresh.generated_at = stamp
            fresh.edited_at = None
            fresh.updated_at = stamp
            await session.commit()
        return summary_dict(fresh)
    children = await list_children(db, summary_id, owner_ids=[owner_id])
    start = parse_date(summary.period_start)
    end = parse_date(summary.period_end)
    prompt = _parent_prompt(summary.title, start, end, children)
    prompt, truncated = _truncate_input(prompt, config.ai.max_input_chars)
    generation = "rules"
    ai_status = "disabled"
    ai_error = ""
    ai_model = ""
    body = ""
    if ai is not None:
        try:
            body = clean_ai_body(await ai.summarize(system=PARENT_SYSTEM_PROMPT, prompt=prompt))
            generation = "ai"
            ai_status = "ok"
            ai_model = ai.model
        except AiError as exc:
            ai_status = "failed"
            ai_error = str(exc)[:500]
        except Exception as exc:
            ai_status = "failed"
            ai_error = f"{type(exc).__name__}: {exc}"[:500]
    content = (
        _compose(summary.title, start, end, body)
        if generation == "ai" and body
        else build_parent_content(summary.title, start, end, children)
    )
    stamp = now_iso()
    meta: dict[str, Any] = {
        "generation": generation,
        "ai_status": ai_status,
        "ai_model": ai_model,
        "ai_prompt_version": config.ai.prompt_version,
        "ai_input_chars": len(prompt),
        "ai_input_truncated": truncated,
        "ai_generated_at": stamp,
    }
    if ai_error:
        meta["ai_error"] = ai_error
    async with db.write_lock, db.session() as session:
        fresh = await session.get(PlannerSummary, summary_id)
        if fresh is None:
            raise NotFoundError("总结不存在", code="summary_not_found")
        if fresh.owner_id != owner_id:
            raise NotFoundError("总结不存在", code="summary_not_found")
        await access.assert_can_write(db, acting, fresh.owner_id)
        fresh.content = content
        fresh.source = "children"
        fresh.actor_id = acting.id
        fresh.meta = meta
        fresh.generated_at = stamp
        fresh.edited_at = None
        fresh.updated_at = stamp
        await session.commit()
    return summary_dict(fresh)


# ---------------------------------------------------------------------------
# Suggestions


def _bucket_label(row: PlannerSummary) -> str:
    start = parse_date(row.period_start)
    end = parse_date(row.period_end)
    if row.period_kind == "week":
        year, month = majority_month(start, end)
        return f"{year}年{month}月"
    if row.period_kind == "month":
        year, quarter = majority_quarter(start, end)
        return quarter_label(year, quarter)
    if row.period_kind == "quarter":
        year, _ = majority_year(start, end)
        return f"{year}年"
    return f"{row.period_start} ~ {row.period_end}"


def _contiguous_runs(
    items: list[PlannerSummary], all_level: list[PlannerSummary]
) -> list[list[PlannerSummary]]:
    order = {row.id: index for index, row in enumerate(all_level)}
    ordered = sorted((item for item in items if item.id in order), key=lambda item: order[item.id])
    runs: list[list[PlannerSummary]] = []
    current: list[PlannerSummary] = []
    previous_index: int | None = None
    for item in ordered:
        index = order[item.id]
        if previous_index is not None and index != previous_index + 1:
            if current:
                runs.append(current)
            current = []
        current.append(item)
        previous_index = index
    if current:
        runs.append(current)
    return runs


async def build_suggestions(
    db: Database,
    config: Config,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    acting = await access.resolve_actor(db, actor)
    scope_owner = owner_id or acting.id
    today = local_today(config)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id == scope_owner)
            .order_by(PlannerSummary.period_start)
        )
        rows = list(result.scalars())
    ended_roots = [
        row for row in rows if row.parent_id is None and parse_date(row.period_end) < today
    ]
    suggestions: list[dict[str, Any]] = []
    for kind, child_kind in (("month", "week"), ("quarter", "month"), ("year", "quarter")):
        all_level = [row for row in rows if row.period_kind == child_kind]
        groups: dict[str, list[PlannerSummary]] = {}
        for row in ended_roots:
            if row.period_kind != child_kind:
                continue
            groups.setdefault(_bucket_label(row), []).append(row)
        for label, items in groups.items():
            for run in _contiguous_runs(items, all_level):
                if len(run) < 2:
                    continue
                start = min(parse_date(item.period_start) for item in run)
                end = max(parse_date(item.period_end) for item in run)
                parent_kind = detect_period_kind(start, end)
                if parent_kind != kind and not (kind == "month" and parent_kind == "custom"):
                    # A 5-week month is still a month suggestion; other
                    # mismatches are not the bucket level we are prompting for.
                    continue
                if await summary_for_period(db, start, end, owner_id=scope_owner) is not None:
                    continue
                suggestions.append(
                    {
                        "level": kind,
                        "level_label": KIND_LABELS[kind],
                        "label": label,
                        "count": len(run),
                        "target_id": run[0].id,
                        "start_id": run[0].id,
                        "end_id": run[-1].id,
                        "period_start": start.isoformat(),
                        "period_end": end.isoformat(),
                    }
                )
    suggestions.sort(key=lambda item: item["period_end"], reverse=True)
    return suggestions
