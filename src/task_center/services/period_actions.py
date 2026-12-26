"""View/action helpers backing the P3B period UI routes."""

from __future__ import annotations

from datetime import date
from typing import Any

from task_center.errors import ForbiddenError, ValidationError
from task_center.services import access, captures, periods, reviews
from task_center.services.auth import AuthUser
from task_center.services.captures import CAPTURE_SOURCES
from task_center.storage.db import Database


def _clean(value: Any) -> str:
    return str(value).strip() if value is not None else ""


async def create_capture_from_form(
    db: Database,
    form: Any,
    *,
    actor: AuthUser,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Create a capture from a page form (supports link/text/file/upload)."""
    title = _clean(form.get("title"))
    body = _clean(form.get("body"))
    link = _clean(form.get("link")) or None
    raw_source = _clean(form.get("source"))
    uploaded = form.get("file")
    meta: dict[str, Any] = {}
    source = raw_source
    if uploaded is not None and not isinstance(uploaded, str):
        filename = _clean(getattr(uploaded, "filename", ""))
        if filename:
            raw = await uploaded.read()
            if len(raw) > 200000:
                raw = raw[:200000]
            text = raw.decode("utf-8", errors="replace").strip()
            if not title:
                title = filename
            if text:
                body = f"{body}\n\n{text}".strip() if body else text
            meta["filename"] = filename
            if not source:
                source = "file"
    if not source:
        if any((title, body, link)):
            if meta.get("filename"):
                source = "file"
            elif link and not body and not title:
                source = "link"
            else:
                source = "text"
        else:
            source = "manual"
    if source not in CAPTURE_SOURCES:
        raise ValidationError(f"无效捕获来源: {source!r}", code="invalid_capture_source")
    if not (title or body or link):
        raise ValidationError("捕获项至少需要标题、内容或链接", code="invalid_capture")
    return await captures.create_capture(
        db,
        title=title,
        body=body,
        link=link,
        source=source,
        meta=meta,
        actor=actor,
        owner_id=owner_id,
    )


def _can_write(actor: AuthUser, target: str) -> bool:
    return actor.id == target


async def assert_write_space(db: Database, *, actor: AuthUser, owner_id: str | None = None) -> str:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    return target


async def resolve_target(
    db: Database, *, actor: AuthUser, owner_id: str | None = None
) -> tuple[AuthUser, str, bool]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    return acting, target, _can_write(acting, target)


def period_review_context(
    *,
    period: dict[str, Any],
    review: dict[str, Any] | None,
    evidence: list[dict[str, Any]],
    captures_rows: list[dict[str, Any]],
    plan_items: list[dict[str, Any]],
    rollup_data: dict[str, Any] | None,
    breadcrumb: list[dict[str, Any]],
    rhythm: dict[str, Any] | None,
    can_write: bool,
    owner_id: str | None,
) -> dict[str, Any]:
    fields = ("intent", "input_summary", "output_text", "change_did", "change_self", "next_steps")
    form = {
        name: str(review[name]) if review and review.get(name) is not None else ""
        for name in fields
    }
    ai_fields: dict[str, str] = {}
    ai_draft: dict[str, Any] | None = None
    coach_messages: list[dict[str, Any]] = []
    if review:
        meta = dict(review.get("ai_meta") or {})
        raw_ai = meta.get("ai_fields")
        if isinstance(raw_ai, dict):
            ai_fields = {str(key): str(value) for key, value in raw_ai.items()}
        if isinstance(meta.get("ai_draft"), dict):
            ai_draft = dict(meta["ai_draft"])
        raw_messages = meta.get("coach_messages")
        if isinstance(raw_messages, list):
            coach_messages = [dict(item) for item in raw_messages if isinstance(item, dict)]
    open_items = [item for item in plan_items if item.get("status") != "done"]
    return {
        "period": period,
        "review": review,
        "form": form,
        "evidence": evidence,
        "captures": captures_rows,
        "plan_items": plan_items,
        "open_items": open_items,
        "rollup": rollup_data,
        "breadcrumb": breadcrumb,
        "rhythm": rhythm,
        "can_write": can_write,
        "owner_id": owner_id,
        "ai_fields": ai_fields,
        "ai_draft": ai_draft,
        "ai_draft_status_label": _draft_status_label(ai_draft),
        "coach_messages": coach_messages,
    }


def _draft_status_label(ai_draft: dict[str, Any] | None) -> str:
    if not ai_draft:
        return ""
    status = str(ai_draft.get("status") or "pending")
    return {
        "pending": "AI 草稿（未采纳）",
        "accepted": "AI 草稿（已采纳）",
        "ignored": "AI 草稿（已忽略）",
    }.get(status, "AI 草稿")


async def list_period_captures(
    db: Database, *, actor: AuthUser, owner_id: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    return await captures.list_captures(db, actor=actor, owner_id=owner_id, limit=limit)


async def period_list_for_owner(
    db: Database, *, actor: AuthUser, owner_id: str | None = None
) -> list[dict[str, Any]]:
    return await periods.list_periods(db, actor=actor, owner_id=owner_id)


async def review_items_for_capture(
    db: Database, *, actor: AuthUser, owner_id: str | None = None
) -> list[dict[str, Any]]:
    items = await reviews.list_reviews(db, actor=actor, owner_id=owner_id)
    out: list[dict[str, Any]] = []
    for item in items:
        period = item.get("period") or {}
        out.append(
            {
                "id": item["id"],
                "status": "saved" if item.get("has_summary") else "missing",
                "has_summary": bool(item.get("has_summary")),
                "period_key": str(period.get("key") or item["period_id"]),
            }
        )
    return out


def forbidden_read_only() -> ForbiddenError:
    return ForbiddenError("该空间为只读空间，不能执行写操作", code="space_read_only")


def validate_week_keys(raw_values: list[str]) -> list[str]:
    keys: list[str] = []
    for raw in raw_values:
        for piece in str(raw).split(","):
            text = piece.strip()
            if text and text not in keys:
                keys.append(text)
    if not keys:
        raise ValidationError("请至少选择一个周", code="invalid_period")
    return keys


def default_today() -> date:
    return date.today()
