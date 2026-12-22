"""AI-native workflows (P4B): weekly prep, coach, rollup, capture, plan, maintenance.

All workflows call the P4A :class:`~task_center.ai_gateway.AIGateway` and keep
human fields protected:

* Weekly review preparation stores an independent ``ai_draft`` under
  ``review.ai_meta`` and never touches ``intent``/``input_summary``/
  ``output_text``/``change_did``/``change_self``/``next_steps``.  Human
  adoption is an explicit action.
* Output coaching stores the conversation in ``review.ai_meta['coach_messages']``
  and never writes ``output_text``.
* Rollup drafts only aggregate confirmed child reviews and store coverage/gaps
  alongside the independent draft; a confirmed parent is never overwritten.
* Capture classification only records suggestions in ``capture.meta`` and never
  archives/deletes/merges captures.
* Plan suggestions are stored in ``ai_suggestions`` and only become
  ``PlanItem`` rows after an explicit human adopt call.
* Maintenance scans are advisory only and never mutate/delete data.

Every AI call carries ``ai_generated`` metadata (prompt id/version, model,
provider, created_at, source_ids, usage/cost, invocation id) and is audited by
the gateway in ``ai_invocations``.  When AI is disabled/unavailable/failing the
workflows degrade: prepare/rollup fall back to rule drafts, others return a
structured disabled/unavailable result without blocking manual flows.

External content (captures / links / uploads) is passed to the ContextBuilder
as ``untrusted``; prompts instruct the model to treat it as data only.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import select

from task_center.ai_gateway import AIGateway, AIResult
from task_center.context_builder import (
    TRUST_FACTS,
    TRUST_UNTRUSTED,
    TRUST_USER_TEXT,
    ContextSource,
)
from task_center.errors import NotFoundError, ValidationError
from task_center.review_sections import ReviewContext, collect_review_sections
from task_center.services import access, captures, periods, review_cadence, reviews, rollup
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import AiFeedback, AiSuggestion
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date, parse_week_label, week_label, week_start

DRAFT_STATUS_LABELS = {
    "pending": "未采纳",
    "accepted": "已采纳",
    "ignored": "已忽略",
}
FEEDBACK_VERDICTS = ("useful", "not_useful")
AI_FIELD_KEYS = (
    "intent",
    "input_summary",
    "output_text",
    "change_did",
    "change_self",
    "next_steps",
)
_FIELD_ALIASES = {
    "intent": "intent",
    "input": "input_summary",
    "input_summary": "input_summary",
    "output": "output_text",
    "output_text": "output_text",
    "change_did": "change_did",
    "did": "change_did",
    "change_self": "change_self",
    "self": "change_self",
    "next": "next_steps",
    "next_steps": "next_steps",
}


def _clean(value: Any, limit: int = 4000) -> str:
    text = str(value or "").strip()
    return text[:limit]


async def _owner_read(db: Database, actor: Any, owner_id: str | None) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    return acting, target


async def _owner_write(db: Database, actor: Any, owner_id: str | None) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    return acting, target


def _draft_fields_from_text(text: str) -> dict[str, str]:
    """Extract human-field draft values from plain text or JSON model output."""

    raw = (text or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            import json

            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            fields: dict[str, str] = {}
            for key, value in data.items():
                mapped = _FIELD_ALIASES.get(str(key).strip().lower())
                if mapped is None or value is None:
                    continue
                if isinstance(value, list):
                    text_value = "\n".join(str(item) for item in value)
                else:
                    text_value = str(value)
                if text_value.strip():
                    fields[mapped] = text_value.strip()
            if fields:
                return fields
    fields = {}
    current: str | None = None
    buffer: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        candidate = stripped.lstrip("#-*0123456789. ").strip()
        prefix = ""
        for sep in (":", "："):
            if sep in candidate:
                prefix = candidate.split(sep, 1)[0].strip().lower()
                break
        mapped = _FIELD_ALIASES.get(prefix)
        has_sep = ":" in candidate or "：" in candidate
        if mapped is not None and has_sep:
            if current is not None:
                fields[current] = "\n".join(buffer).strip()
            current = mapped
            value = candidate.split(":", 1)[-1] if ":" in candidate else candidate.split("：", 1)[1]
            buffer = [value.strip()] if value.strip() else []
            continue
        if current is not None and stripped:
            buffer.append(stripped)
    if current is not None:
        fields[current] = "\n".join(buffer).strip()
        fields = {key: value for key, value in fields.items() if value}
        if fields:
            return fields
    return {"output_text": raw}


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


def _capture_snippet(capture: dict[str, Any]) -> str:
    parts = [str(capture.get("title") or ""), str(capture.get("body") or "")]
    if capture.get("link"):
        parts.append(f"链接: {capture['link']}")
    return "\n".join(part for part in parts if part).strip()[:1200]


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


def _existing_text(human_fields: dict[str, str]) -> str:
    if not human_fields:
        return "(无)"
    return "\n".join(f"{key}: {value[:400]}" for key, value in human_fields.items())


def _facts_text(collected: dict[str, Any]) -> str:
    facts = collected["facts"]
    lines = [f"- {key}: {value}" for key, value in facts.items()]
    for item in collected["sources"][:30]:
        snippet = item.snippet.replace("\n", " ")[:160]
        lines.append(f"- [{item.source_id}] {item.title or item.source_type}: {snippet}")
    for item in collected["untrusted"][:20]:
        snippet = item.snippet.replace("\n", " ")[:160]
        lines.append(f"- [{item.source_id}] (untrusted) {snippet}")
    return "\n".join(lines)


def _ai_draft_payload(
    *,
    kind: str,
    fields: dict[str, str],
    source: str,
    status: str,
    result: AIResult | None,
    source_ids: list[str],
    fallback: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    created_at = now_iso()
    meta: dict[str, Any] | None = None
    if result is not None and result.ai_generated is not None:
        meta = dict(result.ai_generated)
    if meta is None:
        meta = {
            "prompt_id": result.prompt_id if result is not None else "",
            "prompt_version": result.prompt_version if result is not None else 0,
            "provider": result.provider if result is not None else "rules",
            "model": result.model if result is not None else "",
            "created_at": created_at,
            "source_ids": list(source_ids),
            "usage": dict(result.usage) if result is not None else {},
            "costUsd": result.cost_usd if result is not None else 0.0,
        }
        if result is not None and result.audit_id:
            meta["invocation_id"] = result.audit_id
    meta["source_ids"] = list(source_ids)
    draft: dict[str, Any] = {
        "kind": kind,
        "status": "pending",
        "source": source,
        "fields": fields,
        "text": result.text if result is not None else "",
        "source_ids": list(source_ids),
        "ai_generated": meta,
        "ai_meta": meta,
        "model": meta.get("model", ""),
        "provider": meta.get("provider", ""),
        "prompt_id": meta.get("prompt_id", ""),
        "prompt_version": meta.get("prompt_version", 0),
        "invocation_id": meta.get("invocation_id"),
        "generated_at": created_at,
        "created_at": created_at,
        "fallback": fallback,
        "ai_status": result.status if result is not None else "fallback",
        "error": result.error if result is not None and not result.ok else "",
    }
    if extra:
        draft.update(extra)
    return draft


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
    if existing is not None and existing["status"] in ("confirmed", "skipped"):
        return {
            "status": "unchanged",
            "reason": "review_finalized",
            "period": period,
            "review": existing,
            "ai_draft": (existing.get("ai_meta") or {}).get("ai_draft"),
            "ai_generated": None,
            "disabled": False,
            "error": "",
            "fallback": False,
        }
    review = existing or await reviews.get_or_create_review(
        db, period_id, actor=acting, owner_id=target
    )
    collected = await _collect_evidence(
        db, actor=acting, owner_id=target, period=period, review=review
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
        updated = await reviews.save_ai_draft(
            db,
            str(review["id"]),
            draft=draft,
            actor=acting,
            owner_id=target,
        )
        return {
            "status": "ok",
            "period": period,
            "review": updated,
            "ai_draft": updated.get("ai_draft"),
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
    updated = await reviews.save_ai_draft(
        db,
        str(review["id"]),
        draft=draft,
        actor=acting,
        owner_id=target,
    )
    return {
        "status": status,
        "period": period,
        "review": updated,
        "ai_draft": updated.get("ai_draft"),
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
        else ("prepared" if prepared["review"].get("ai_draft") else "updated")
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
    if existing is not None and existing["status"] in ("confirmed", "skipped"):
        return {
            "action": "unchanged",
            "week": key,
            "rhythm": rhythm,
            "status": "skipped",
            "review": existing,
        }
    draft = (existing or {}).get("ai_draft") if existing else None
    if isinstance(draft, dict) and draft.get("status") in ("pending", "accepted", "ignored"):
        return {
            "action": "existing",
            "week": key,
            "rhythm": rhythm,
            "status": "ok",
            "review": existing,
        }
    return await prepare_weekly_review(db, key, gateway, actor=acting, owner_id=target, today=day)


async def coach(
    db: Database,
    review_id: str,
    message: str,
    gateway: AIGateway | None,
    *,
    history: list[dict[str, str]] | None = None,
    actor: Any = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Output coaching: questions/challenges, never writes ``output_text``."""
    text = _clean(message, 4000)
    if not text:
        raise ValidationError("陪练问题不能为空", code="invalid_coach_message")
    acting, target = await _owner_write(db, actor, owner_id)
    review = await reviews.get_review(db, review_id, actor=acting, owner_id=target)
    period = review.get("period") or {}
    period_label = f"{period.get('kind', 'period')} {period.get('key', review['period_id'])}"
    evidence = await reviews.list_evidence(db, review_id, actor=acting, owner_id=target)
    sources: list[ContextSource] = []
    untrusted: list[ContextSource] = []
    for ev in evidence:
        source = ContextSource(
            source_id=f"ev_{ev['id']}",
            source_type=f"evidence_{ev.get('source_type') or 'other'}",
            snippet=_clean(ev.get("text_snapshot"), 1000),
            trust=TRUST_UNTRUSTED
            if str(ev.get("source_type") or "") in {"link", "upload"}
            else TRUST_FACTS,
            title=f"证据 {ev.get('role')}",
        )
        if source.trust == TRUST_UNTRUSTED:
            untrusted.append(source)
        else:
            sources.append(source)
    draft_text = _existing_text(
        {key: str(review.get(key) or "") for key in AI_FIELD_KEYS if review.get(key)}
    )
    evidence_text = "\n".join(
        f"- {ev.get('role')}: {str(ev.get('text_snapshot') or '')[:200]}" for ev in evidence
    )
    ai_meta = dict(review.get("ai_meta") or {})
    stored_messages = ai_meta.get("coach_messages")
    messages: list[dict[str, Any]] = (
        [dict(item) for item in stored_messages if isinstance(item, dict)]
        if isinstance(stored_messages, list)
        else []
    )
    if history:
        messages.extend(dict(item) for item in history if isinstance(item, dict))
    result: AIResult | None = None
    if gateway is not None:
        result = await gateway.invoke(
            "review.coach",
            {
                "period": period_label,
                "intent": str(review.get("intent") or "(无)"),
                "draft": draft_text,
                "facts": evidence_text or "(无证据)",
            },
            context={
                "sources": sources,
                "untrusted": untrusted,
                "user_text": text,
                "facts": {
                    "period": period_label,
                    "intent": str(review.get("intent") or ""),
                    "message": text,
                },
            },
            owner_id=target,
            actor_id=acting.id,
        )
    if result is None or not result.ok:
        status = result.status if result is not None else "disabled"
        error = (
            result.error if result is not None else "未配置 AI，陪练不可用；人工复盘流程不受影响"
        )
        return {
            "ok": False,
            "status": status,
            "disabled": status == "disabled",
            "error": error,
            "answer": "",
            "messages": messages,
            "ai_generated": None,
        }
    now = now_iso()
    meta = dict(result.ai_generated or {})
    meta["source_ids"] = list(result.source_ids)
    if result.audit_id:
        meta["invocation_id"] = result.audit_id
    user_message = {
        "role": "user",
        "content": text,
        "created_at": now,
        "ai_generated": False,
    }
    assistant_message = {
        "role": "assistant",
        "content": result.text,
        "created_at": now,
        "ai_generated": meta,
        "source_ids": list(result.source_ids),
    }
    stored = [*messages, user_message, assistant_message]
    updated = await reviews.update_ai_meta(
        db,
        review_id,
        updates={"coach_messages": stored[-50:]},
        actor=acting,
        owner_id=target,
    )
    final_messages = (updated.get("ai_meta") or {}).get("coach_messages") or stored
    return {
        "ok": True,
        "status": "ok",
        "disabled": False,
        "error": "",
        "answer": result.text,
        "messages": final_messages,
        "ai_generated": meta,
        "review": updated,
    }


def _rule_rollup_fields(
    plan: dict[str, Any], child_reviews: dict[str, dict[str, Any]]
) -> dict[str, str]:
    input_lines: list[str] = []
    output_lines: list[str] = []
    did_lines: list[str] = []
    self_lines: list[str] = []
    next_lines: list[str] = []
    for child in plan["children"]:
        review_id = child.get("review_id")
        review = child_reviews.get(str(review_id)) if review_id else None
        if review is None or review.get("status") != "confirmed":
            continue
        prefix = f"[{child['key']}]"
        if review.get("input_summary"):
            input_lines.append(f"{prefix} {review['input_summary']}")
        if review.get("output_text"):
            output_lines.append(f"{prefix} {review['output_text']}")
        if review.get("change_did"):
            did_lines.append(f"{prefix} {review['change_did']}")
        if review.get("change_self"):
            self_lines.append(f"{prefix} {review['change_self']}")
        if review.get("next_steps"):
            next_lines.append(f"{prefix} {review['next_steps']}")
    fields: dict[str, str] = {}
    if input_lines:
        fields["input_summary"] = "\n".join(input_lines)
    if output_lines:
        fields["output_text"] = "\n".join(output_lines)
    if did_lines:
        fields["change_did"] = "\n".join(did_lines)
    if self_lines:
        fields["change_self"] = "\n".join(self_lines)
    if next_lines:
        fields["next_steps"] = "\n".join(next_lines)
    return fields


def _rollup_sources_map(
    plan: dict[str, Any], child_reviews: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    sources: dict[str, dict[str, Any]] = {}
    for child in plan["children"]:
        rid = child.get("review_id")
        review = child_reviews.get(str(rid)) if rid else None
        if review is None:
            continue
        sources[child["key"]] = {
            "period_id": child["period_id"],
            "review_id": review["id"],
            "status": review.get("status"),
            "updated_at": review.get("updated_at"),
            "confirmed_at": review.get("confirmed_at"),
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
    """Generate an AI (or rule fallback) rollup draft on the parent review."""
    acting, target = await _owner_write(db, actor, owner_id)
    parent_row = await periods.get_period(db, parent_period_id, actor=acting, owner_id=target)
    parent = periods.period_dict(parent_row)
    plan = await rollup.rollup_plan(db, str(parent["id"]), actor=acting, owner_id=target)
    review = await reviews.get_review_for_period(
        db, str(parent["id"]), actor=acting, owner_id=target
    )
    if review is None:
        review = await reviews.get_or_create_review(
            db, str(parent["id"]), actor=acting, owner_id=target
        )
    if review["status"] == "confirmed" and not force:
        return {
            "generated": False,
            "reason": "parent_confirmed",
            "status": "unchanged",
            "stale": True,
            "disabled": False,
            "fallback": False,
            "error": "",
            "review": review,
            "plan": plan,
            "coverage": plan["coverage"],
            "gaps": plan["gaps"],
            "incomplete": plan["incomplete"],
            "ai_draft": (review.get("ai_meta") or {}).get("ai_draft"),
            "ai_generated": None,
        }
    child_review_ids = [
        str(child["review_id"]) for child in plan["children"] if child.get("review_id")
    ]
    child_reviews: dict[str, dict[str, Any]] = {}
    for review_id in child_review_ids:
        try:
            child_reviews[review_id] = await reviews.get_review(
                db, review_id, actor=acting, owner_id=target
            )
        except NotFoundError:
            continue
    confirmed_children = [
        child
        for child in plan["children"]
        if child.get("review_id") in child_reviews
        and child_reviews[str(child["review_id"])].get("status") == "confirmed"
    ]
    children_text_lines: list[str] = []
    sources: list[ContextSource] = []
    for child in confirmed_children:
        child_review = child_reviews[str(child["review_id"])]
        body_parts = [
            f"{key}: {child_review.get(key)}" for key in AI_FIELD_KEYS if child_review.get(key)
        ]
        body = "\n".join(body_parts) or "(空)"
        children_text_lines.append(f"### {child['key']} ({child['review_id']})\n{body}")
        sources.append(
            ContextSource(
                source_id=f"rev_{child['review_id']}",
                source_type="review",
                snippet=body[:1500],
                trust=TRUST_USER_TEXT,
                title=f"已确认子复盘 {child['key']}",
            )
        )
    coverage = plan["coverage"]
    gaps = plan["gaps"]
    incomplete = plan["incomplete"]
    coverage_lines = [
        f"覆盖率 {coverage['confirmed']}/{coverage['denominator']} ({coverage['percent']}%)",
        f"应存在 {coverage['existing']} / 预期 {coverage['expected']}",
    ]
    for gap in gaps:
        coverage_lines.append(f"缺口 {gap['key']}: {gap['reason']}")
    for item in incomplete:
        coverage_lines.append(f"未完整覆盖 {item['key']}: {item['reason']}")
    facts: dict[str, Any] = {
        "parent": f"{parent['kind']} {parent['key']}",
        "coverage_percent": coverage["percent"],
        "confirmed": coverage["confirmed"],
        "denominator": coverage["denominator"],
        "gaps": ", ".join(f"{gap['key']}({gap['reason']})" for gap in gaps) or "(none)",
        "incomplete": ", ".join(item["key"] for item in incomplete) or "(none)",
    }
    variables = {
        "parent": f"{parent['kind']} {parent['key']} ({parent['start_date']}~{parent['end_date']})",
        "children": "\n\n".join(children_text_lines) or "(无已确认子复盘)",
        "coverage": "\n".join(coverage_lines),
    }
    result: AIResult | None = None
    if gateway is not None:
        result = await gateway.invoke(
            "rollup.draft",
            variables,
            context={
                "sources": sources,
                "facts": facts,
                "untrusted": [],
            },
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
        updated = await reviews.save_ai_draft(
            db,
            str(review["id"]),
            draft=draft,
            actor=acting,
            owner_id=target,
            meta={"rollup": rollup_meta, "prepared_by": "ai"},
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
            "review": updated,
            "plan": refreshed,
            "coverage": coverage,
            "gaps": gaps,
            "incomplete": incomplete,
            "ai_draft": updated.get("ai_draft"),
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
    updated = await reviews.save_ai_draft(
        db,
        str(review["id"]),
        draft=draft,
        actor=acting,
        owner_id=target,
        meta={"rollup": rollup_meta, "prepared_by": "rules"},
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
        "review": updated,
        "plan": refreshed,
        "coverage": coverage,
        "gaps": gaps,
        "incomplete": incomplete,
        "ai_draft": updated.get("ai_draft"),
        "ai_generated": None,
        "source_ids": source_ids,
    }


def _duplicate_candidates(capture: dict[str, Any], all_captures: list[dict[str, Any]]) -> list[str]:
    duplicates: list[str] = []
    link = str(capture.get("link") or "").strip().rstrip("/")
    title = str(capture.get("title") or "").strip().lower()
    body = str(capture.get("body") or "").strip().lower()
    for other in all_captures:
        if other["id"] == capture["id"]:
            continue
        other_link = str(other.get("link") or "").strip().rstrip("/")
        if link and other_link and link == other_link:
            duplicates.append(str(other["id"]))
            continue
        other_title = str(other.get("title") or "").strip().lower()
        other_body = str(other.get("body") or "").strip().lower()
        if title and title == other_title and other_title:
            duplicates.append(str(other["id"]))
            continue
        if body and len(body) > 30 and body == other_body:
            duplicates.append(str(other["id"]))
    return duplicates[:10]


async def classify_captures(
    db: Database,
    gateway: AIGateway | None,
    *,
    capture_ids: list[str] | None = None,
    actor: Any = None,
    owner_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Suggest kind/tags/summary/duplicates for captures (never auto-applies)."""
    acting, target = await _owner_write(db, actor, owner_id)
    all_captures = await captures.list_captures(db, actor=acting, owner_id=target, limit=1000)
    if capture_ids:
        targets: list[dict[str, Any]] = []
        for capture_id in capture_ids:
            capture_row = await captures.get_capture(db, capture_id, actor=acting, owner_id=target)
            targets.append(captures.capture_dict(capture_row))
    else:
        inbox_rows = await captures.inbox(
            db, actor=acting, owner_id=target, limit=max(1, min(limit, 100))
        )
        targets = list(inbox_rows)
    if not targets:
        return {
            "status": "ok",
            "disabled": False,
            "error": "",
            "items": [],
            "suggestions": [],
            "processed": 0,
        }
    items: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []
    overall_status = "ok"
    first_error = ""
    created_at = now_iso()
    for capture in targets:
        if gateway is not None:
            source = ContextSource(
                source_id=f"cap_{capture['id']}",
                source_type="capture",
                snippet=_capture_snippet(capture),
                trust=TRUST_UNTRUSTED,
                title=str(capture.get("title") or ""),
            )
            result = await gateway.invoke(
                "capture.classify",
                {
                    "title": str(capture.get("title") or ""),
                    "body": str(capture.get("body") or "")[:4000],
                    "link": str(capture.get("link") or ""),
                },
                context={"untrusted": [source]},
                owner_id=target,
                actor_id=acting.id,
            )
        else:
            result = None
        duplicates = _duplicate_candidates(capture, all_captures)
        if result is not None and result.ok:
            payload = result.data if isinstance(result.data, dict) else {}
            meta = dict(result.ai_generated or {})
            meta["source_ids"] = list(result.source_ids)
            if result.audit_id:
                meta["invocation_id"] = result.audit_id
            suggestion = {
                "kind": str(payload.get("kind") or ""),
                "tags": [str(tag) for tag in payload.get("tags") or []],
                "summary": str(payload.get("summary") or ""),
                "possible_duplicates": duplicates,
                "status": "pending",
                "created_at": created_at,
                "ai_generated": meta,
                "source_ids": list(result.source_ids),
                "invocation_id": result.audit_id,
            }
            meta_capture = dict(capture.get("meta") or {})
            existing_suggestions = meta_capture.get("ai_suggestions")
            if not isinstance(existing_suggestions, list):
                existing_suggestions = []
            existing_suggestions.append(suggestion)
            meta_capture["ai_suggestions"] = existing_suggestions[-20:]
            updated_capture = await captures.update_capture(
                db,
                str(capture["id"]),
                meta=meta_capture,
                actor=acting,
                owner_id=target,
            )
            items.append(
                {
                    "capture_id": capture["id"],
                    "status": "ok",
                    "disabled": False,
                    "error": "",
                    "suggestion": suggestion,
                    "capture": updated_capture,
                }
            )
            suggestions.append({"capture_id": capture["id"], **suggestion})
        else:
            status = result.status if result is not None else "disabled"
            error = result.error if result is not None else "未配置 AI，跳过捕获分类"
            if overall_status == "ok":
                overall_status = status
                first_error = error
            items.append(
                {
                    "capture_id": capture["id"],
                    "status": status,
                    "disabled": status == "disabled",
                    "error": error,
                    "suggestion": None,
                    "possible_duplicates": duplicates,
                    "capture": capture,
                }
            )
    return {
        "status": overall_status,
        "disabled": overall_status == "disabled",
        "error": first_error,
        "items": items,
        "suggestions": suggestions,
        "processed": len(targets),
    }


async def decide_capture_suggestion(
    db: Database,
    capture_id: str,
    *,
    action: str,
    index: int = 0,
    actor: Any = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Human accept/ignore for a capture classification suggestion (no archive)."""
    if action not in ("accept", "ignore"):
        raise ValidationError(f"无效捕获建议操作: {action!r}", code="invalid_ai_suggestion")
    acting, target = await _owner_write(db, actor, owner_id)
    capture = await captures.get_capture(db, capture_id, actor=acting, owner_id=target)
    meta = dict(capture.meta or {})
    suggestions = meta.get("ai_suggestions")
    if not isinstance(suggestions, list) or not suggestions:
        raise NotFoundError("没有可处理的捕获建议", code="ai_suggestion_missing")
    if index < 0 or index >= len(suggestions):
        raise NotFoundError("没有可处理的捕获建议", code="ai_suggestion_missing")
    suggestion = dict(suggestions[index])
    now = now_iso()
    if action == "ignore":
        suggestion["status"] = "ignored"
    else:
        suggestion["status"] = "accepted"
        tags = list(meta.get("tags") or []) if isinstance(meta.get("tags"), list) else []
        for tag in suggestion.get("tags") or []:
            if tag not in tags:
                tags.append(str(tag))
        meta["tags"] = tags
        meta["ai_summary"] = str(suggestion.get("summary") or "")
        meta["ai_kind_suggestion"] = str(suggestion.get("kind") or "")
    suggestion["decided_at"] = now
    suggestion["decided_by"] = acting.id
    suggestions[index] = suggestion
    meta["ai_suggestions"] = suggestions
    updated = await captures.update_capture(
        db, capture_id, meta=meta, actor=acting, owner_id=target
    )
    return {"capture": updated, "suggestion": suggestion, "action": action}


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


def _suggestion_dict(row: AiSuggestion) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "kind": row.kind,
        "period_id": row.period_id,
        "capture_id": row.capture_id,
        "status": row.status,
        "items": list(row.items or []),
        "ai_meta": dict(row.ai_meta or {}),
        "ai_generated": bool((row.ai_meta or {}).get("ai_generated")),
        "error": row.error,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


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


async def maintenance_scan(
    db: Database,
    gateway: AIGateway | None = None,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    today: date | None = None,
    weeks: int = 6,
) -> dict[str, Any]:
    """Advisory maintenance scan (rules first, optional AI summary; no writes to data)."""
    import secrets

    acting, target = await _owner_write(db, actor, owner_id)
    day = today or date.today()
    issues: list[dict[str, Any]] = []

    entries = await review_cadence.week_catchup_entries(
        db, actor=acting, owner_id=target, today=day, weeks=weeks
    )
    current_week = week_label(week_start(day))
    for entry in entries:
        week = entry["week"]
        status = entry["status"]
        if entry["rhythm"]["stage"] == "upcoming":
            continue
        if status == "missing":
            issues.append(
                {
                    "kind": "missing_review",
                    "ref": week,
                    "reason": f"{week} 尚未开始复盘（{entry['rhythm']['label']}）",
                }
            )
        elif status == "draft":
            issues.append(
                {
                    "kind": "unconfirmed_review",
                    "ref": week,
                    "reason": f"{week} 复盘仍是草稿，未确认（{entry['rhythm']['label']}）",
                }
            )
        elif week != current_week and status == "confirmed":
            continue
    all_captures = await captures.list_captures(db, actor=acting, owner_id=target, limit=1000)
    cutoff = day - timedelta(days=14)
    for capture in all_captures:
        if capture.get("status") != "inbox":
            continue
        stamp = str(capture.get("occurred_at") or "")[:10]
        if not stamp:
            continue
        try:
            occurred = parse_date(stamp)
        except ValueError:
            continue
        if occurred < cutoff:
            issues.append(
                {
                    "kind": "stale_capture",
                    "ref": str(capture["id"]),
                    "reason": f"收件箱捕获自 {stamp} 起未整理（{(day - occurred).days} 天）",
                }
            )
    link_groups: dict[str, list[str]] = {}
    for capture in all_captures:
        link = str(capture.get("link") or "").strip().rstrip("/").lower()
        if link:
            link_groups.setdefault(link, []).append(str(capture["id"]))
    for link, ids in link_groups.items():
        if len(ids) > 1:
            issues.append(
                {
                    "kind": "duplicate_link",
                    "ref": ids[0],
                    "reason": f"发现 {len(ids)} 条相同链接捕获: {', '.join(ids)}（{link}）",
                    "refs": ids,
                }
            )
    non_week = await periods.list_periods(db, actor=acting, owner_id=target)
    stale_rollups: list[dict[str, Any]] = []
    for period in non_week:
        if period["kind"] == "week":
            continue
        try:
            plan = await rollup.rollup_plan(db, period["id"], actor=acting, owner_id=target)
        except Exception:
            continue
        if plan["stale"]:
            stale_rollups.append({"id": period["id"], "kind": period["kind"], "key": period["key"]})
            issues.append(
                {
                    "kind": "stale_rollup",
                    "ref": period["id"],
                    "reason": f"上卷草稿可能过期: {period['kind']} {period['key']}",
                }
            )
    rules_issues = [dict(issue) for issue in issues]
    status = "ok"
    error = ""
    ai_generated_meta: dict[str, Any] | None = None
    fallback = False
    if gateway is not None:
        materials = "\n".join(
            f"- {issue['kind']} [{issue['ref']}]: {issue['reason']}" for issue in issues
        )
        result = await gateway.invoke(
            "maintenance.scan",
            {"materials": materials or "(无规则发现)"},
            context={
                "facts": {
                    "today": day.isoformat(),
                    "rule_issue_count": len(issues),
                    "issues": materials or "(none)",
                },
                "untrusted": [],
            },
            owner_id=target,
            actor_id=acting.id,
        )
        if result.ok:
            status = "ok"
            ai_generated_meta = dict(result.ai_generated or {})
            ai_generated_meta["source_ids"] = list(result.source_ids)
            if result.audit_id:
                ai_generated_meta["invocation_id"] = result.audit_id
            data = result.data if isinstance(result.data, dict) else {}
            existing_keys = {(issue["kind"], issue["ref"]) for issue in issues}
            for item in data.get("issues") or []:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "ai_note")
                ref = str(item.get("ref") or "")
                reason = str(item.get("reason") or "")
                if not reason or (kind, ref) in existing_keys:
                    continue
                issues.append(
                    {
                        "kind": kind,
                        "ref": ref,
                        "reason": reason,
                        "source": "ai",
                    }
                )
        else:
            status = result.status
            error = result.error
            fallback = True
    else:
        status = "disabled"
        fallback = True
    ai_meta: dict[str, Any] = {
        "advisory": True,
        "rules_issue_count": len(rules_issues),
        "fallback": fallback,
        "ai_status": status,
    }
    if ai_generated_meta is not None:
        ai_meta["ai_generated"] = ai_generated_meta
    now = now_iso()
    async with db.write_lock, db.session() as session:
        row = AiSuggestion(
            id=f"ais_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            kind="maintenance",
            period_id=None,
            capture_id=None,
            status="pending",
            items=issues,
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
        "issues": issues,
        "rules_issues": rules_issues,
        "suggestion": suggestion,
        "suggestion_id": suggestion["id"],
        "ai_generated": ai_generated_meta,
        "stale_rollups": stale_rollups,
        "today": day.isoformat(),
    }


def _feedback_dict(row: AiFeedback) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "invocation_id": row.invocation_id,
        "target_type": row.target_type,
        "target_ref": row.target_ref,
        "verdict": row.verdict,
        "note": row.note,
        "created_at": row.created_at,
    }


async def record_feedback(
    db: Database,
    *,
    verdict: str,
    invocation_id: str | None = None,
    target_type: str = "",
    target_ref: str = "",
    note: str = "",
    actor: Any = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Record useful / not_useful feedback for an AI output or invocation."""
    import secrets

    if verdict not in FEEDBACK_VERDICTS:
        raise ValidationError(
            f"无效反馈: {verdict!r}（应为 useful 或 not_useful）", code="invalid_feedback"
        )
    acting, target = await _owner_write(db, actor, owner_id)
    now = now_iso()
    row = AiFeedback(
        id=f"aifb_{secrets.token_hex(8)}",
        owner_id=target,
        actor_id=acting.id,
        invocation_id=(invocation_id or "").strip() or None,
        target_type=target_type.strip(),
        target_ref=target_ref.strip(),
        verdict=verdict,
        note=_clean(note, 1000),
        created_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(row)
        await session.commit()
    return _feedback_dict(row)


async def list_feedback(
    db: Database,
    *,
    invocation_id: str | None = None,
    actor: Any = None,
    owner_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    statement = select(AiFeedback).where(AiFeedback.owner_id == target)
    if invocation_id:
        statement = statement.where(AiFeedback.invocation_id == invocation_id)
    statement = statement.order_by(AiFeedback.created_at.desc()).limit(max(1, min(limit, 500)))
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [_feedback_dict(row) for row in rows]


__all__ = [
    "DRAFT_STATUS_LABELS",
    "FEEDBACK_VERDICTS",
    "adopt_plan_suggestions",
    "classify_captures",
    "coach",
    "decide_capture_suggestion",
    "ensure_weekly_draft",
    "generate_rollup_draft",
    "ignore_suggestion",
    "list_feedback",
    "list_suggestions",
    "maintenance_scan",
    "prepare_review_draft",
    "prepare_weekly_review",
    "record_feedback",
    "suggest_plan",
]
