"""Shared constants, prompts, metadata helpers, and summary serialization."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any, cast

from sqlalchemy import select

from task_center.config import Config
from task_center.errors import NotFoundError
from task_center.markdown import render_markdown
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import KIND_LABELS, summary_period_label
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import PlannerMeta, PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date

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
        "ai_error": redact_text(str(meta.get("ai_error") or "")),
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
