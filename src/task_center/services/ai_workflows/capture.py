"""Capture classification and suggestion decision workflow."""

from __future__ import annotations

from typing import Any

from task_center.ai_gateway import AIGateway
from task_center.context_builder import TRUST_UNTRUSTED, ContextSource
from task_center.errors import NotFoundError, ValidationError
from task_center.services import captures
from task_center.services.ai_workflows._common import (
    _capture_snippet,
    _owner_write,
)
from task_center.storage.db import Database
from task_center.timeutil import now_iso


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
