"""Plan suggestion workflow (suggest/list/adopt/ignore focus candidates)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from task_center.ai_gateway import AIGateway, AIResult
from task_center.errors import NotFoundError, ValidationError
from task_center.services import captures, periods, reviews
from task_center.services.ai_workflows._common import (
    _owner_read,
    _owner_write,
    _suggestion_dict,
)
from task_center.storage.db import Database
from task_center.storage.models import AiSuggestion
from task_center.timeutil import now_iso


def _parse_plan_candidates(text: str) -> list[dict[str, str]]:
    raw = (text or "").strip()
    if not raw:
        return []
    if raw.startswith("{"):
        try:
            import json

            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            raw_items = data.get("candidates") or data.get("items")
            if isinstance(raw_items, list):
                out: list[dict[str, str]] = []
                for item in raw_items[:3]:
                    if isinstance(item, dict):
                        title = str(item.get("title") or item.get("name") or "").strip()
                        detail = str(item.get("detail") or item.get("reason") or "").strip()
                        if title:
                            out.append({"title": title[:200], "detail": detail[:2000]})
                    elif str(item).strip():
                        out.append({"title": str(item).strip()[:200], "detail": ""})
                if out:
                    return out
    lines = [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    out = []
    for line in lines:
        cleaned = line.lstrip("-*• ").strip()
        cleaned = cleaned.split(". ", 1)[-1] if cleaned[:2].isdigit() else cleaned
        if not cleaned:
            continue
        out.append({"title": cleaned[:200], "detail": cleaned[:2000]})
        if len(out) >= 3:
            break
    return out


async def suggest_plan(
    db: Database,
    period_id: str,
    gateway: AIGateway | None,
    *,
    actor: Any = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Suggest 1-3 focus candidates for a period (never creates PlanItems)."""
    import secrets

    acting, target = await _owner_write(db, actor, owner_id)
    period_row = await periods.get_period(db, period_id, actor=acting, owner_id=target)
    period = periods.period_dict(period_row)
    review = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    intent = str(review.get("intent") or "") if review else ""
    open_items = await captures.list_plan_items(
        db, actor=acting, owner_id=target, period_id=period_id, status="open"
    )
    all_periods = await periods.list_periods(db, actor=acting, owner_id=target, kind=period["kind"])
    earlier = [item for item in all_periods if item["start_date"] < period["start_date"]]
    last_load_parts: list[str] = []
    if earlier:
        previous = earlier[-1]
        prev_items = await captures.list_plan_items(
            db, actor=acting, owner_id=target, period_id=previous["id"]
        )
        prev_captures = await captures.list_captures(db, actor=acting, owner_id=target, limit=500)
        prev_review = await reviews.get_review_for_period(
            db, previous["id"], actor=acting, owner_id=target
        )
        count_caps = len(
            [c for c in prev_captures if (c.get("meta") or {}).get("period_id") == previous["id"]]
        )
        done = len([item for item in prev_items if item.get("status") == "done"])
        last_load_parts.append(
            f"上一周期 {previous['key']}: 计划项 {len(prev_items)}（完成 {done}），"
            f"关联捕获 {count_caps}，复盘状态 {prev_review['status'] if prev_review else 'missing'}"
        )
    open_text = "\n".join(
        f"- {item['title']}{'：' + item['detail'] if item.get('detail') else ''}"
        for item in open_items
    )
    facts: dict[str, Any] = {
        "period": f"{period['kind']} {period['key']}",
        "intent": intent or "(未填写)",
        "open_items": len(open_items),
        "load": "; ".join(last_load_parts) or "(无历史周期)",
    }
    result: AIResult | None = None
    if gateway is not None:
        result = await gateway.invoke(
            "plan.suggest",
            {
                "intent": intent or "(未填写)",
                "load": "; ".join(last_load_parts) or "(无历史周期)",
                "open_items": open_text or "(无未完成项)",
            },
            context={"facts": facts, "untrusted": []},
            owner_id=target,
            actor_id=acting.id,
        )
    now = now_iso()
    ai_meta: dict[str, Any]
    fallback = False
    if result is not None and result.ok:
        status = "ok"
        error = ""
        candidates = _parse_plan_candidates(result.text)
        meta = dict(result.ai_generated or {})
        meta["source_ids"] = list(result.source_ids)
        if result.audit_id:
            meta["invocation_id"] = result.audit_id
        ai_meta = {"ai_generated": meta, "source_ids": list(result.source_ids)}
        source_ids = list(result.source_ids)
    else:
        status = result.status if result is not None else "disabled"
        error = result.error if result is not None else "未配置 AI，返回规则建议"
        fallback = True
        candidates = [
            {
                "title": item["title"][:200],
                "detail": f"规则建议：延续未完成计划项。{item.get('detail') or ''}".strip(),
            }
            for item in open_items[:2]
        ]
        source_ids = list(result.source_ids) if result is not None else []
        ai_meta = {"fallback": True, "ai_status": status, "source_ids": source_ids}
        if result is not None and result.ai_generated is not None:
            ai_meta["ai_generated"] = result.ai_generated
    items = [
        {
            "title": candidate["title"],
            "detail": candidate.get("detail", ""),
            "ai_generated": bool(status == "ok"),
            "reason": "AI 建议" if status == "ok" else "规则降级建议",
            "source_ids": source_ids,
        }
        for candidate in candidates
    ]
    async with db.write_lock, db.session() as session:
        row = AiSuggestion(
            id=f"ais_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            kind="plan",
            period_id=period_id,
            capture_id=None,
            status="pending",
            items=items,
            ai_meta=ai_meta,
            error=error,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        await session.commit()
        suggestion = _suggestion_dict(row)
    return {
        "status": status,
        "disabled": status == "disabled",
        "fallback": fallback,
        "error": error,
        "period": period,
        "items": items,
        "suggestion": suggestion,
        "suggestion_id": suggestion["id"],
        "ai_generated": suggestion["ai_meta"].get("ai_generated"),
        "source_ids": source_ids,
    }


async def list_suggestions(
    db: Database,
    *,
    kind: str | None = None,
    period_id: str | None = None,
    status: str | None = None,
    actor: Any = None,
    owner_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    statement = select(AiSuggestion).where(AiSuggestion.owner_id == target)
    if kind:
        statement = statement.where(AiSuggestion.kind == kind)
    if period_id:
        statement = statement.where(AiSuggestion.period_id == period_id)
    if status:
        statement = statement.where(AiSuggestion.status == status)
    statement = statement.order_by(AiSuggestion.created_at.desc()).limit(max(1, min(limit, 500)))
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [_suggestion_dict(row) for row in rows]


async def adopt_plan_suggestions(
    db: Database,
    suggestion_id: str,
    *,
    indexes: list[int] | None = None,
    actor: Any = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Human-confirmed adoption of plan suggestions -> creates PlanItems."""
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.session() as session:
        row = await session.get(AiSuggestion, suggestion_id)
    if row is None or row.owner_id != target:
        raise NotFoundError("AI 建议不存在", code="ai_suggestion_not_found")
    if row.kind != "plan":
        raise ValidationError("该建议不支持采纳为计划项", code="invalid_ai_suggestion")
    suggestion = _suggestion_dict(row)
    if row.status == "accepted":
        return {
            "created": [],
            "suggestion": suggestion,
            "already_adopted": True,
            "created_ids": [],
        }
    items = list(row.items or [])
    if indexes is None:
        chosen = list(range(len(items)))
    else:
        chosen = [index for index in indexes if 0 <= index < len(items)]
    created: list[dict[str, Any]] = []
    for index in chosen:
        item = items[index]
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        created_item = await captures.create_plan_item(
            db,
            title=title[:200],
            detail=str(item.get("detail") or "")[:20000],
            period_id=row.period_id,
            actor=acting,
            owner_id=target,
        )
        created.append(created_item)
    created_ids = [str(item["id"]) for item in created]
    ai_meta = dict(row.ai_meta or {})
    ai_meta["adopted_at"] = now_iso()
    ai_meta["adopted_by"] = acting.id
    ai_meta["adopted_plan_item_ids"] = created_ids
    async with db.write_lock, db.session() as session:
        stored = await session.get(AiSuggestion, suggestion_id)
        if stored is not None:
            stored.status = "accepted" if created else "ignored"
            stored.ai_meta = ai_meta
            stored.actor_id = acting.id
            stored.updated_at = now_iso()
            await session.commit()
            suggestion = _suggestion_dict(stored)
    return {
        "created": created,
        "created_ids": created_ids,
        "suggestion": suggestion,
        "already_adopted": False,
    }


async def ignore_suggestion(
    db: Database,
    suggestion_id: str,
    *,
    actor: Any = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        row = await session.get(AiSuggestion, suggestion_id)
        if row is None or row.owner_id != target:
            raise NotFoundError("AI 建议不存在", code="ai_suggestion_not_found")
        row.status = "ignored"
        row.actor_id = acting.id
        row.updated_at = now_iso()
        await session.commit()
        return _suggestion_dict(row)
