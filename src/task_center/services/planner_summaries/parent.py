"""Parent summary planning, range validation, and creation."""

from __future__ import annotations

import secrets
from datetime import date, datetime
from typing import Any

from sqlalchemy import select, update

from task_center.ai import AiError, ParentSummaryAI
from task_center.config import Config
from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import KIND_LABELS, local_today, summary_period_label
from task_center.services.planner_summaries._common import (
    PARENT_SYSTEM_PROMPT,
    _period_conflict,
    get_summary,
    summary_dict,
)
from task_center.services.planner_summaries.render import (
    _compose,
    _parent_prompt,
    _truncate_input,
    build_parent_content,
    clean_ai_body,
)
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import (
    detect_period_kind,
    format_period,
    level_key,
    majority_month,
    majority_quarter,
    majority_year,
    parse_date,
    quarter_label,
    week_label,
)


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
        "ai_enabled": config.ai.usable,
        "level_label": KIND_LABELS.get(topmost.period_kind, topmost.period_kind),
    }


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
            ai_error = redact_text(str(exc))[:500]
        except Exception as exc:
            ai_status = "failed"
            ai_error = redact_text(f"{type(exc).__name__}: {exc}")[:500]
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
