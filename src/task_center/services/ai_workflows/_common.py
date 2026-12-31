"""Shared constants and helpers for AI workflow modules."""

from __future__ import annotations

from typing import Any

from task_center.ai_gateway import AIResult
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import AiSuggestion
from task_center.timeutil import now_iso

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


def _capture_snippet(capture: dict[str, Any]) -> str:
    parts = [str(capture.get("title") or ""), str(capture.get("body") or "")]
    if capture.get("link"):
        parts.append(f"链接: {capture['link']}")
    return "\n".join(part for part in parts if part).strip()[:1200]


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
        "error": (redact_text(result.error) if result is not None and not result.ok else ""),
    }
    if extra:
        draft.update(extra)
    return draft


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
        "error": redact_text(row.error or ""),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }
