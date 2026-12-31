"""Append a finished summary into a larger parent summary."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select

from task_center.ai import AiError, ParentSummaryAI
from task_center.config import Config
from task_center.errors import AppError, ConflictError, NotFoundError, ValidationError
from task_center.review_sections import strip_review_sections
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import local_today, summary_period_label
from task_center.services.planner_summaries._common import (
    APPEND_SYSTEM_PROMPT,
    _period_conflict,
    get_summary,
    summary_dict,
)
from task_center.services.planner_summaries.render import (
    _compose,
    _truncate_input,
    clean_ai_body,
)
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import (
    days_between,
    majority_month,
    majority_quarter,
    majority_year,
    parse_date,
    periods_touch_or_overlap,
)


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
        "ai_enabled": config.ai.usable,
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
            details={"reason": redact_text(str(exc))},
        ) from exc
    except Exception as exc:
        raise AppError(
            "AI 汇总失败，未追加任何内容",
            code="ai_failed",
            status_code=502,
            details={"reason": redact_text(f"{type(exc).__name__}: {exc}")},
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
