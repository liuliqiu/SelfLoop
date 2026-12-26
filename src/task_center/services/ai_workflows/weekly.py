"""Weekly review preparation workflow (AI draft with rules fallback)."""

from __future__ import annotations

from datetime import date
from typing import Any

from task_center.ai_gateway import AIGateway, AIResult
from task_center.context_builder import (
    TRUST_FACTS,
    TRUST_UNTRUSTED,
    ContextSource,
)
from task_center.review_sections import ReviewContext, collect_review_sections
from task_center.services import (
    captures,
    periods,
    review_cadence,
    review_chat,
    review_process,
    reviews,
)
from task_center.services.ai_workflows._common import (
    AI_FIELD_KEYS,
    _ai_draft_payload,
    _capture_snippet,
    _clean,
    _draft_fields_from_text,
    _existing_text,
    _facts_text,
    _owner_write,
)
from task_center.storage.db import Database
from task_center.weekutil import parse_date, parse_week_label, week_label, week_start


def _rule_draft_fields(
    captures_rows: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
    plan_items: list[dict[str, Any]],
) -> dict[str, str]:
    input_lines: list[str] = []
    output_lines: list[str] = []
    did_lines: list[str] = []
    next_lines: list[str] = []
    for capture in captures_rows:
        title = str(capture.get("title") or "").strip()
        body = str(capture.get("body") or "").strip()
        link = str(capture.get("link") or "").strip()
        if title and body:
            input_lines.append(f"- {title}：{body[:120]}")
        elif title or body or link:
            input_lines.append(f"- {title or body[:120] or link}")
    for ev in evidence:
        text = str(ev.get("text_snapshot") or "").strip()
        if not text:
            continue
        role = str(ev.get("role") or "input")
        line = f"- {text[:200]}"
        if role == "output":
            output_lines.append(line)
        elif role == "change":
            did_lines.append(line)
        else:
            input_lines.append(line)
    for item in plan_items:
        status = str(item.get("status") or "open")
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        if status == "done":
            did_lines.append(f"- 完成：{title}")
            continue
        marker = {"open": "待办", "partial": "部分完成", "dropped": "已放弃"}.get(status, status)
        next_lines.append(f"- [{marker}] {title}")
    generated: dict[str, str] = {}
    if input_lines:
        generated["input_summary"] = "\n".join(dict.fromkeys(input_lines))
    if output_lines:
        generated["output_text"] = "\n".join(dict.fromkeys(output_lines))
    if did_lines:
        generated["change_did"] = "\n".join(dict.fromkeys(did_lines))
    if next_lines:
        generated["next_steps"] = "\n".join(dict.fromkeys(next_lines))
    return generated


async def _captures_for_period(
    db: Database,
    *,
    actor: Any,
    owner_id: str,
    period: dict[str, Any],
) -> list[dict[str, Any]]:
    rows = await captures.list_captures(db, actor=actor, owner_id=owner_id, limit=1000)
    start = parse_date(str(period["start_date"]))
    end = parse_date(str(period["end_date"]))
    matched: list[dict[str, Any]] = []
    for row in rows:
        meta_period = str((row.get("meta") or {}).get("period_id") or "")
        if meta_period == period["id"]:
            matched.append(row)
            continue
        stamp = str(row.get("occurred_at") or "")[:10]
        if not stamp:
            continue
        try:
            day = parse_date(stamp)
        except ValueError:
            continue
        if start <= day <= end and row.get("source") != "other":
            matched.append(row)
    return matched


async def _collect_evidence(
    db: Database,
    *,
    actor: Any,
    owner_id: str,
    period: dict[str, Any],
    review: dict[str, Any] | None,
) -> dict[str, Any]:
    capture_rows = await _captures_for_period(db, actor=actor, owner_id=owner_id, period=period)
    evidence_rows = (
        await reviews.list_evidence(db, str(review["id"]), actor=actor, owner_id=owner_id)
        if review
        else []
    )
    plan_items = await captures.list_plan_items(
        db, actor=actor, owner_id=owner_id, period_id=str(period["id"])
    )
    sources: list[ContextSource] = []
    untrusted: list[ContextSource] = []
    section_refs: list[dict[str, Any]] = []
    section_lines: list[str] = []
    try:
        sections = await collect_review_sections(
            ReviewContext(
                week=str(period.get("key") or ""),
                start=parse_date(str(period["start_date"])),
                end=parse_date(str(period["end_date"])),
                payload={"period": period, "review": review},
            )
        )
    except Exception:  # pragma: no cover - provider failures are isolated
        sections = []
    for section in sections:
        source_id = f"sec_{section.id}"
        snippet = _clean(section.content, 1200)
        sources.append(
            ContextSource(
                source_id=source_id,
                source_type="section",
                snippet=snippet,
                trust=TRUST_FACTS,
                title=section.title,
            )
        )
        section_refs.append(
            {"id": source_id, "title": section.title, "refs": list(section.source_refs)}
        )
        section_lines.append(f"{section.title}: {snippet[:200]}")
    for capture in capture_rows:
        source_id = f"cap_{capture['id']}"
        # Captured/external content is always untrusted data for the model.
        source = ContextSource(
            source_id=source_id,
            source_type="capture",
            snippet=_capture_snippet(capture),
            trust=TRUST_UNTRUSTED,
            title=str(capture.get("title") or ""),
        )
        untrusted.append(source)
    for ev in evidence_rows:
        source_id = f"ev_{ev['id']}"
        trust = TRUST_FACTS
        if str(ev.get("source_type") or "") in {"link", "upload"}:
            trust = TRUST_UNTRUSTED
        source = ContextSource(
            source_id=source_id,
            source_type=f"evidence_{ev.get('source_type') or 'other'}",
            snippet=_clean(ev.get("text_snapshot"), 1200),
            trust=trust,
            title=f"证据 {ev.get('role')}",
        )
        if trust == TRUST_UNTRUSTED:
            untrusted.append(source)
        else:
            sources.append(source)
    for item in plan_items:
        sources.append(
            ContextSource(
                source_id=f"plan_{item['id']}",
                source_type="plan_item",
                snippet=f"{item.get('title', '')}\n{item.get('detail', '')}".strip()[:800],
                trust=TRUST_FACTS,
                title=str(item.get("title") or ""),
            )
        )
    facts: dict[str, Any] = {
        "period": f"{period.get('kind')} {period.get('key')}",
        "start_date": period.get("start_date"),
        "end_date": period.get("end_date"),
        "capture_count": len(capture_rows),
        "evidence_count": len(evidence_rows),
        "plan_item_count": len(plan_items),
        "open_plan_items": len([item for item in plan_items if item.get("status") != "done"]),
        "sections": ", ".join(section.title for section in sections) or "(none)",
    }
    human_fields = {}
    if review:
        human_fields = {
            key: str(review.get(key) or "")
            for key in AI_FIELD_KEYS
            if str(review.get(key) or "").strip()
        }
    return {
        "captures": capture_rows,
        "evidence": evidence_rows,
        "plan_items": plan_items,
        "sections": section_refs,
        "sources": sources,
        "untrusted": untrusted,
        "facts": facts,
        "human_fields": human_fields,
    }


async def prepare_review_draft(
    db: Database,
    period_id: str,
    gateway: AIGateway | None,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    kind: str = "weekly_review",
) -> dict[str, Any]:
    """Generate a review AI draft for ``period_id`` (fallback = rules)."""
    acting, target = await _owner_write(db, actor, owner_id)
    period_row = await periods.get_period(db, period_id, actor=acting, owner_id=target)
    period = periods.period_dict(period_row)
    existing = await reviews.get_review_for_period(db, period_id, actor=acting, owner_id=target)
    if existing is not None:
        return {
            "status": "unchanged",
            "reason": "summary_exists",
            "period": period,
            "review": existing,
            "process": None,
            "ai_draft": None,
            "ai_generated": None,
            "disabled": False,
            "error": "",
            "fallback": False,
        }
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    if process is not None and process.get("skipped_at"):
        return {
            "status": "unchanged",
            "reason": "review_skipped",
            "period": period,
            "review": None,
            "process": process,
            "ai_draft": review_chat.process_ai_draft(process),
            "ai_generated": None,
            "disabled": False,
            "error": "",
            "fallback": False,
        }
    collected = await _collect_evidence(
        db, actor=acting, owner_id=target, period=period, review=None
    )
    period_label = f"{period['kind']} {period['key']} ({period['start_date']}~{period['end_date']})"
    human_fields = collected["human_fields"]
    user_text = "\n".join(f"{key}: {value}" for key, value in human_fields.items())
    variables = {
        "period": period_label,
        "facts": _facts_text(collected),
        "user_text": user_text or "(无)",
        "existing": _existing_text(human_fields),
    }
    context = {
        "sources": collected["sources"],
        "untrusted": collected["untrusted"],
        "facts": collected["facts"],
        "ai_generated": _existing_text(human_fields) if human_fields else None,
    }
    result: AIResult | None = None
    if gateway is not None:
        result = await gateway.invoke(
            "review.draft",
            variables,
            context=context,
            owner_id=target,
            actor_id=acting.id,
        )
    if result is not None and result.ok:
        fields = _draft_fields_from_text(result.text)
        if not fields:
            fields = {"output_text": result.text}
        source_ids = list(result.source_ids)
        draft = _ai_draft_payload(
            kind=kind,
            fields=fields,
            source="ai",
            status="ok",
            result=result,
            source_ids=source_ids,
            extra={"period_id": period_id, "context_facts": collected["facts"]},
        )
        updated = await review_chat.save_process_ai_draft(
            db,
            period_id,
            draft=draft,
            meta={"prepared_by": "ai"},
            actor=acting,
            owner_id=target,
        )
        return {
            "status": "ok",
            "period": period,
            "review": None,
            "process": updated,
            "ai_draft": updated.get("ai_draft") if updated else None,
            "ai_generated": draft["ai_generated"],
            "source_ids": source_ids,
            "disabled": False,
            "error": "",
            "fallback": False,
        }

    # Degrade to rule-based draft when AI is disabled/unavailable/failing.
    status = result.status if result is not None else "disabled"
    error = (
        result.error
        if result is not None and not result.ok
        else ("未配置 AI Gateway" if gateway is None else "")
    )
    fields = _rule_draft_fields(
        collected["captures"], collected["evidence"], collected["plan_items"]
    )
    source_ids = list(result.source_ids) if result is not None else []
    draft = _ai_draft_payload(
        kind=kind,
        fields=fields,
        source="rules_prepare",
        status="fallback",
        result=result,
        source_ids=source_ids,
        fallback=True,
        extra={
            "period_id": period_id,
            "context_facts": collected["facts"],
            "rule_draft": True,
        },
    )
    draft["ai_generated"] = {
        **draft["ai_generated"],
        "fallback": True,
        "ai_status": status,
        "error": error,
    }
    updated = await review_chat.save_process_ai_draft(
        db,
        period_id,
        draft=draft,
        meta={"prepared_by": "rules"},
        actor=acting,
        owner_id=target,
    )
    return {
        "status": status,
        "period": period,
        "review": None,
        "process": updated,
        "ai_draft": updated.get("ai_draft") if updated else None,
        "ai_generated": None,
        "source_ids": source_ids,
        "disabled": status == "disabled",
        "error": error,
        "fallback": True,
    }


async def prepare_weekly_review(
    db: Database,
    week_key: str,
    gateway: AIGateway | None = None,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Sunday/manual weekly review preparation with AI draft + rules fallback."""
    acting, target = await _owner_write(db, actor, owner_id)
    start = parse_week_label(week_key)
    label = week_label(start)
    chain = await review_cadence.ensure_period_chain(
        db, "week", label, actor=acting, owner_id=target
    )
    week_period = next(
        (item for item in chain if item["kind"] == "week" and item["key"] == label), None
    )
    if week_period is None:  # pragma: no cover - defensive
        week_period = await periods.ensure_period(db, "week", label, actor=acting, owner_id=target)
    day = today or date.today()
    rhythm = review_cadence.week_rhythm(label, day)
    prepared = await prepare_review_draft(
        db, str(week_period["id"]), gateway, actor=acting, owner_id=target, kind="weekly_review"
    )
    prepared["week"] = label
    prepared["rhythm"] = rhythm
    prepared["action"] = (
        "unchanged"
        if prepared.get("status") == "unchanged"
        else ("prepared" if prepared.get("ai_draft") else "updated")
    )
    return prepared


async def ensure_weekly_draft(
    db: Database,
    gateway: AIGateway | None = None,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Lazy "Sunday / on-access" draft ensure for the current ISO week.

    Generates only when the current week has reached the preparation stage
    (Sunday or later), the review is not confirmed/skipped, and there is no
    pending AI draft yet (ignored drafts are never regenerated).
    """
    day = today or date.today()
    key = week_label(week_start(day))
    rhythm = review_cadence.week_rhythm(key, day)
    if rhythm["stage"] == "upcoming":
        return {"action": "not_due", "week": key, "rhythm": rhythm, "status": "skipped"}
    acting, target = await _owner_write(db, actor, owner_id)
    period = await periods.get_period_by_key(db, "week", key, actor=acting, owner_id=target)
    if period is None:
        return await prepare_weekly_review(
            db, key, gateway, actor=acting, owner_id=target, today=day
        )
    existing = await reviews.get_review_for_period(db, period.id, actor=acting, owner_id=target)
    if existing is not None:
        return {
            "action": "unchanged",
            "week": key,
            "rhythm": rhythm,
            "status": "skipped",
            "review": existing,
        }
    process = await review_process.get_process_for_period(
        db, period.id, actor=acting, owner_id=target
    )
    if process is not None and process.get("skipped_at"):
        return {
            "action": "unchanged",
            "week": key,
            "rhythm": rhythm,
            "status": "skipped",
            "process": process,
        }
    draft = review_chat.process_ai_draft(process)
    if isinstance(draft, dict) and draft.get("status") in ("pending", "accepted", "ignored"):
        return {
            "action": "existing",
            "week": key,
            "rhythm": rhythm,
            "status": "ok",
            "process": process,
            "ai_draft": draft,
        }
    return await prepare_weekly_review(db, key, gateway, actor=acting, owner_id=target, today=day)
