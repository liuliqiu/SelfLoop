"""Output coaching workflow (never writes human output fields)."""

from __future__ import annotations

from typing import Any

from task_center.ai_gateway import AIGateway, AIResult
from task_center.context_builder import TRUST_FACTS, TRUST_UNTRUSTED, ContextSource
from task_center.errors import ValidationError
from task_center.services import review_chat, review_process, reviews
from task_center.services.ai_workflows._common import (
    AI_FIELD_KEYS,
    _clean,
    _existing_text,
    _owner_write,
)
from task_center.storage.db import Database
from task_center.timeutil import now_iso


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
    period_id = str(review.get("period_id") or "")
    process = await review_process.get_process_for_period(
        db, period_id, actor=acting, owner_id=target
    )
    state = review_chat.chat_state(process) or {}
    ai_meta = dict(state.get("ai_meta") or {})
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
    if process is None:
        process, _created = await review_process.ensure_process(
            db, period_id, state=state, actor=acting, owner_id=target
        )
    state = dict(state)
    state.setdefault("ai_meta", {})
    state["ai_meta"] = {**dict(state["ai_meta"]), "coach_messages": stored[-50:]}
    updated_process = await review_process.save_process_state(
        db, str(process["id"]), state, actor=acting, owner_id=target
    )
    final_messages = (updated_process.get("state") or {}).get("ai_meta", {}).get(
        "coach_messages"
    ) or stored
    return {
        "ok": True,
        "status": "ok",
        "disabled": False,
        "error": "",
        "answer": result.text,
        "messages": final_messages,
        "ai_generated": meta,
        "review": review,
        "process": updated_process,
    }
