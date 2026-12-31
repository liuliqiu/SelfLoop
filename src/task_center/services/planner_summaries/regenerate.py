"""Regenerate existing summaries from cards or children (with optional AI)."""

from __future__ import annotations

from typing import Any

from task_center.ai import AiError, ParentSummaryAI
from task_center.config import Config
from task_center.errors import NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import build_weekly_content, list_week_entries
from task_center.services.planner_summaries._common import (
    PARENT_SYSTEM_PROMPT,
    get_summary,
    summary_dict,
)
from task_center.services.planner_summaries.crud import list_children
from task_center.services.planner_summaries.render import (
    _compose,
    _parent_prompt,
    _truncate_input,
    build_parent_content,
    clean_ai_body,
)
from task_center.services.planner_summaries.weekly import _collect_review_section_lines
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date, week_end, week_label, week_start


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
            ai_error = redact_text(str(exc))[:500]
        except Exception as exc:
            ai_status = "failed"
            ai_error = redact_text(f"{type(exc).__name__}: {exc}")[:500]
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
