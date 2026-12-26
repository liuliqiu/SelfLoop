"""Rollup draft workflow (AI aggregation into parent review process state).

Only saved static child summaries are aggregated.  Output is stored as a
dynamic parent process draft/AI draft and never overwrites a saved parent
summary.
"""

from __future__ import annotations

from typing import Any

from task_center.ai_gateway import AIGateway, AIResult
from task_center.context_builder import TRUST_USER_TEXT, ContextSource
from task_center.errors import NotFoundError
from task_center.services import periods, review_chat, reviews, rollup
from task_center.services.ai_workflows._common import (
    _ai_draft_payload,
    _draft_fields_from_text,
    _owner_write,
)
from task_center.storage.db import Database
from task_center.timeutil import now_iso


def _rule_rollup_fields(
    plan: dict[str, Any], child_reviews: dict[str, dict[str, Any]]
) -> dict[str, str]:
    output_lines: list[str] = []
    for child in plan["children"]:
        review_id = child.get("review_id")
        review = child_reviews.get(str(review_id)) if review_id else None
        if review is None or not str(review.get("markdown") or "").strip():
            continue
        output_lines.append(f"[{child['key']}]\n{str(review['markdown']).strip()}")
    fields: dict[str, str] = {}
    if output_lines:
        fields["output_text"] = "\n\n".join(output_lines)
    return fields


def _rollup_sources_map(
    plan: dict[str, Any], child_reviews: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    sources: dict[str, dict[str, Any]] = {}
    for child in plan["children"]:
        rid = child.get("review_id")
        review = child_reviews.get(str(rid)) if rid else None
        if review is None or not str(review.get("markdown") or "").strip():
            continue
        sources[child["key"]] = {
            "period_id": child["period_id"],
            "summary_id": review["id"],
            "review_id": review["id"],
            "updated_at": review.get("updated_at"),
        }
    return sources


async def generate_rollup_draft(
    db: Database,
    parent_period_id: str,
    gateway: AIGateway | None = None,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate an AI (or rule fallback) draft on the parent process."""
    acting, target = await _owner_write(db, actor, owner_id)
    parent_row = await periods.get_period(db, parent_period_id, actor=acting, owner_id=target)
    parent = periods.period_dict(parent_row)
    plan = await rollup.rollup_plan(db, str(parent["id"]), actor=acting, owner_id=target)
    existing = await reviews.get_review_for_period(
        db, str(parent["id"]), actor=acting, owner_id=target
    )
    if existing is not None:
        return {
            "generated": False,
            "reason": "summary_exists",
            "status": "unchanged",
            "stale": plan["stale"],
            "disabled": False,
            "fallback": False,
            "error": "",
            "review": existing,
            "process": None,
            "plan": plan,
            "coverage": plan["coverage"],
            "gaps": plan["gaps"],
            "incomplete": plan["incomplete"],
            "ai_draft": None,
            "ai_generated": None,
        }
    child_review_ids = [
        str(child["review_id"])
        for child in plan["children"]
        if child.get("review_id") and child.get("has_summary")
    ]
    child_reviews: dict[str, dict[str, Any]] = {}
    for review_id in child_review_ids:
        try:
            child_reviews[review_id] = await reviews.get_review(
                db, review_id, actor=acting, owner_id=target
            )
        except NotFoundError:
            continue
    saved_children = [
        child
        for child in plan["children"]
        if child.get("review_id") in child_reviews
        and str(child_reviews[str(child["review_id"])].get("markdown") or "").strip()
    ]
    children_text_lines: list[str] = []
    sources: list[ContextSource] = []
    for child in saved_children:
        child_review = child_reviews[str(child["review_id"])]
        body = str(child_review.get("markdown") or "").strip() or "(空)"
        children_text_lines.append(f"### {child['key']} ({child['review_id']})\n{body}")
        sources.append(
            ContextSource(
                source_id=f"rev_{child['review_id']}",
                source_type="review",
                snippet=body[:1500],
                trust=TRUST_USER_TEXT,
                title=f"已保存子总结 {child['key']}",
            )
        )
    coverage = plan["coverage"]
    gaps = plan["gaps"]
    incomplete = plan["incomplete"]
    coverage_lines = [
        f"覆盖率 {coverage['summarized']}/{coverage['denominator']} ({coverage['percent']}%)",
        f"应存在 {coverage['existing']} / 预期 {coverage['expected']}",
    ]
    for gap in gaps:
        coverage_lines.append(f"缺口 {gap['key']}: {gap['reason']}")
    for item in incomplete:
        coverage_lines.append(f"未完整覆盖 {item['key']}: {item['reason']}")
    facts: dict[str, Any] = {
        "parent": f"{parent['kind']} {parent['key']}",
        "coverage_percent": coverage["percent"],
        "summarized": coverage["summarized"],
        "denominator": coverage["denominator"],
        "gaps": ", ".join(f"{gap['key']}({gap['reason']})" for gap in gaps) or "(none)",
        "incomplete": ", ".join(item["key"] for item in incomplete) or "(none)",
    }
    variables = {
        "parent": f"{parent['kind']} {parent['key']} ({parent['start_date']}~{parent['end_date']})",
        "children": "\n\n".join(children_text_lines) or "(无已保存子总结)",
        "coverage": "\n".join(coverage_lines),
    }
    result: AIResult | None = None
    if gateway is not None:
        result = await gateway.invoke(
            "rollup.draft",
            variables,
            context={"sources": sources, "facts": facts, "untrusted": []},
            owner_id=target,
            actor_id=acting.id,
        )
    now = now_iso()
    rollup_meta = {
        "generated_at": now,
        "coverage": coverage,
        "gaps": gaps,
        "incomplete": incomplete,
        "sources": _rollup_sources_map(plan, child_reviews),
        "child_count": len(plan["children"]),
    }
    extra = {
        "coverage": coverage,
        "gaps": gaps,
        "incomplete": incomplete,
        "notes": coverage_lines,
        "parent_period_id": parent["id"],
    }
    if result is not None and result.ok:
        fields = _draft_fields_from_text(result.text)
        if not fields:
            fields = {"output_text": result.text}
        draft = _ai_draft_payload(
            kind="rollup",
            fields=fields,
            source="rollup_ai",
            status="ok",
            result=result,
            source_ids=list(result.source_ids),
            extra=extra,
        )
        updated = await review_chat.save_process_ai_draft(
            db,
            str(parent["id"]),
            draft=draft,
            meta={"rollup": rollup_meta, "prepared_by": "ai"},
            actor=acting,
            owner_id=target,
        )
        refreshed = await rollup.rollup_plan(db, str(parent["id"]), actor=acting, owner_id=target)
        return {
            "generated": True,
            "reason": "ok",
            "status": "ok",
            "stale": refreshed["stale"],
            "disabled": False,
            "fallback": False,
            "error": "",
            "review": None,
            "process": updated,
            "plan": refreshed,
            "coverage": coverage,
            "gaps": gaps,
            "incomplete": incomplete,
            "ai_draft": updated.get("ai_draft") if updated else None,
            "ai_generated": draft["ai_generated"],
            "source_ids": list(result.source_ids),
        }
    status = result.status if result is not None else "disabled"
    error = (
        result.error
        if result is not None and not result.ok
        else ("未配置 AI Gateway" if gateway is None else "")
    )
    fields = _rule_rollup_fields(plan, child_reviews)
    source_ids = list(result.source_ids) if result is not None else []
    draft = _ai_draft_payload(
        kind="rollup",
        fields=fields,
        source="rollup_rules",
        status="fallback",
        result=result,
        source_ids=source_ids,
        fallback=True,
        extra=extra,
    )
    draft["ai_generated"] = {
        **draft["ai_generated"],
        "fallback": True,
        "ai_status": status,
        "error": error,
    }
    updated = await review_chat.save_process_ai_draft(
        db,
        str(parent["id"]),
        draft=draft,
        meta={"rollup": rollup_meta, "prepared_by": "rules"},
        actor=acting,
        owner_id=target,
    )
    refreshed = await rollup.rollup_plan(db, str(parent["id"]), actor=acting, owner_id=target)
    return {
        "generated": True,
        "reason": "fallback",
        "status": status,
        "stale": refreshed["stale"],
        "disabled": status == "disabled",
        "fallback": True,
        "error": error,
        "review": None,
        "process": updated,
        "plan": refreshed,
        "coverage": coverage,
        "gaps": gaps,
        "incomplete": incomplete,
        "ai_draft": updated.get("ai_draft") if updated else None,
        "ai_generated": None,
        "source_ids": source_ids,
    }
