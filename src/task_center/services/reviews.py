"""Review + Evidence services (P3A).

A ``Review`` belongs to exactly one ``Period`` (unique ``period_id``) and holds
human-written fields (intent / input_summary / output_text / change_did /
change_self / next_steps) plus a separate ``ai_meta`` JSON.  AI-generated
content is recorded in ``ai_meta`` and never silently overwrites human fields.

Evidence rows point at a review with a role (``input`` / ``output`` /
``change``), a source type and a stable ``text_snapshot``.  Confirming a review
freezes snapshots for capture-backed evidence so later edits to the source
capture do not distort history.
"""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select

from task_center.errors import NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import Capture, Evidence, Period, Review, Run
from task_center.timeutil import now_iso

HUMAN_FIELDS = (
    "intent",
    "input_summary",
    "output_text",
    "change_did",
    "change_self",
    "next_steps",
)
REVIEW_STATUSES = ("draft", "confirmed", "skipped")
EVIDENCE_ROLES = ("input", "output", "change")
EVIDENCE_SOURCE_TYPES = ("capture", "artifact", "run", "link", "upload", "health", "other")


def review_dict(review: Review, *, period: Period | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": review.id,
        "owner_id": review.owner_id,
        "actor_id": review.actor_id,
        "period_id": review.period_id,
        "intent": review.intent,
        "input_summary": review.input_summary,
        "output_text": review.output_text,
        "change_did": review.change_did,
        "change_self": review.change_self,
        "next_steps": review.next_steps,
        "markdown": review.markdown,
        "status": review.status,
        "ai_meta": dict(review.ai_meta or {}),
        "ai_draft": (
            dict(review.ai_meta["ai_draft"])
            if isinstance((review.ai_meta or {}).get("ai_draft"), dict)
            else None
        ),
        "ai_generated": bool((review.ai_meta or {}).get("ai_generated", False)),
        "generated_at": review.generated_at,
        "confirmed_at": review.confirmed_at,
        "edited_at": review.edited_at,
        "created_at": review.created_at,
        "updated_at": review.updated_at,
    }
    if period is not None:
        data["period"] = {
            "id": period.id,
            "kind": period.kind,
            "key": period.key,
            "start_date": period.start_date,
            "end_date": period.end_date,
            "status": period.status,
        }
    return data


def evidence_dict(row: Evidence) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "review_id": row.review_id,
        "role": row.role,
        "source_type": row.source_type,
        "source_ref": row.source_ref,
        "text_snapshot": row.text_snapshot,
        "capture_id": row.capture_id,
        "created_at": row.created_at,
    }


async def _owner_read(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    return acting, target


async def _owner_write(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    return acting, target


async def _period_for_owner(db: Database, period_id: str, owner_id: str) -> Period:
    async with db.session() as session:
        period = await session.get(Period, period_id)
    if period is None or period.owner_id != owner_id:
        raise NotFoundError("周期不存在", code="period_not_found")
    return period


async def get_review_for_period(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any] | None:
    """Return the review for a period or ``None`` when not created yet."""
    _acting, target = await _owner_read(db, actor, owner_id)
    period = await _period_for_owner(db, period_id, target)
    async with db.session() as session:
        review = await session.scalar(select(Review).where(Review.period_id == period.id))
    if review is None:
        return None
    return review_dict(review, period=period)


async def get_or_create_review(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Idempotently return (or create as ``draft``) the review for a period."""
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_for_owner(db, period_id, target)
    async with db.write_lock, db.session() as session:
        review = await session.scalar(select(Review).where(Review.period_id == period.id))
        if review is not None:
            return review_dict(review, period=period)
        now = now_iso()
        review = Review(
            id=f"rev_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            period_id=period.id,
            status="draft",
            ai_meta={},
            created_at=now,
            updated_at=now,
        )
        session.add(review)
        await session.commit()
        return review_dict(review, period=period)


async def get_review(
    db: Database,
    review_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    _acting, target = await _owner_read(db, actor, owner_id)
    async with db.session() as session:
        review = await session.get(Review, review_id)
    if review is None or review.owner_id != target:
        raise NotFoundError("复盘不存在", code="review_not_found")
    period = await _period_for_owner(db, review.period_id, target)
    return review_dict(review, period=period)


async def list_reviews(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    period_ids: list[str] | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    if status is not None and status not in REVIEW_STATUSES:
        raise ValidationError(f"无效复盘状态: {status!r}", code="invalid_review")
    statement = select(Review).where(Review.owner_id == target)
    if period_ids is not None:
        if not period_ids:
            return []
        statement = statement.where(Review.period_id.in_(period_ids))
    if status is not None:
        statement = statement.where(Review.status == status)
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
        periods = {
            p.id: p
            for p in (await session.execute(select(Period).where(Period.owner_id == target)))
            .scalars()
            .all()
        }
    return [
        review_dict(row, period=periods.get(row.period_id))
        for row in sorted(rows, key=lambda item: item.created_at)
    ]


async def save_review(
    db: Database,
    review_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Save human-edited review fields.

    Only the provided human fields are updated.  ``ai_meta`` is never touched
    here.  Editing a confirmed review keeps it confirmed, bumps ``updated_at``
    and sets ``edited_at`` so parent rollups can detect staleness.
    """
    acting, target = await _owner_write(db, actor, owner_id)
    updates = {key: value for key, value in (fields or {}).items() if key in HUMAN_FIELDS}
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        changed = False
        for key, value in updates.items():
            text = str(value) if value is not None else ""
            if getattr(review, key) != text:
                setattr(review, key, text)
                changed = True
        now = now_iso()
        if updates:
            review.edited_at = now
        if changed or updates:
            review.actor_id = acting.id
            review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


async def apply_ai_draft(
    db: Database,
    review_id: str,
    *,
    generated: dict[str, str],
    source: str,
    model: str | None = None,
    metadata: dict[str, Any] | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Record AI-generated draft content without clobbering human fields.

    * Only empty human fields are filled (unless ``review.edited_at`` is unset
      and the review is still a draft).
    * AI output is always recorded in ``ai_meta["ai_fields"]`` with its source
      and model, independent of human fields.
    """
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        now = now_iso()
        ai_meta = dict(review.ai_meta or {})
        ai_fields: dict[str, str] = {}
        for key in HUMAN_FIELDS:
            if key not in generated:
                continue
            text = str(generated[key] or "")
            if not text:
                continue
            ai_fields[key] = text
            current = getattr(review, key)
            if current:
                continue
            if review.status == "confirmed" or review.edited_at is not None:
                continue
            setattr(review, key, text)
        ai_meta["ai_fields"] = ai_fields
        ai_meta["ai_generated"] = bool(ai_fields)
        ai_meta["ai_source"] = source
        ai_meta["ai_model"] = model
        ai_meta["ai_generated_at"] = now
        if metadata:
            ai_meta.update(metadata)
        review.ai_meta = ai_meta
        review.generated_at = now
        review.actor_id = acting.id
        review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


async def save_ai_draft(
    db: Database,
    review_id: str,
    *,
    draft: dict[str, Any],
    meta: dict[str, Any] | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Store a standalone AI draft on ``review.ai_meta['ai_draft']``.

    Human fields (intent/input_summary/output_text/change_did/change_self/
    next_steps) are never touched.  ``draft`` is stored verbatim (status,
    fields, ai_generated metadata, source_ids, coverage, etc.).  ``meta`` is
    merged into ``review.ai_meta`` alongside the draft (e.g. rollup plan data).
    """
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        now = now_iso()
        ai_meta = dict(review.ai_meta or {})
        if meta:
            ai_meta.update(meta)
        stored = dict(draft)
        stored.setdefault("created_at", now)
        ai_meta["ai_draft"] = stored
        fields = stored.get("fields")
        if isinstance(fields, dict):
            ai_fields = {str(k): str(v) for k, v in fields.items() if v}
            ai_meta["ai_fields"] = ai_fields
            ai_meta["ai_generated"] = bool(ai_fields)
        elif "ai_generated" in stored:
            ai_meta["ai_generated"] = bool(stored.get("ai_generated"))
        meta_info = stored.get("ai_meta") if isinstance(stored.get("ai_meta"), dict) else None
        if meta_info is not None:
            ai_meta["ai_generated_meta"] = meta_info
        ai_meta["ai_source"] = str(stored.get("source") or ai_meta.get("ai_source") or "")
        if stored.get("model"):
            ai_meta["ai_model"] = str(stored["model"])
        ai_meta["ai_generated_at"] = str(stored.get("ai_generated_at") or now)
        extra_meta = stored.get("meta")
        if isinstance(extra_meta, dict):
            ai_meta.update(extra_meta)
        review.ai_meta = ai_meta
        review.generated_at = now
        review.actor_id = acting.id
        review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


async def decide_ai_draft(
    db: Database,
    review_id: str,
    *,
    action: str,
    fields: list[str] | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Human decision on the stored AI draft: ``adopt`` or ``ignore``.

    Adopting copies selected draft fields into the human fields (explicit human
    action).  Ignoring only marks the draft ignored.  Both keep the draft in
    ``ai_meta['ai_draft']`` for audit.
    """
    if action not in ("adopt", "ignore"):
        raise ValidationError(f"无效 AI 草稿操作: {action!r}", code="invalid_ai_draft")
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        ai_meta = dict(review.ai_meta or {})
        draft = ai_meta.get("ai_draft")
        if not isinstance(draft, dict):
            raise NotFoundError("没有可处理的 AI 草稿", code="ai_draft_missing")
        now = now_iso()
        draft = dict(draft)
        if action == "ignore":
            draft["status"] = "ignored"
            draft["decided_at"] = now
            draft["decided_by"] = acting.id
        else:
            raw_fields = draft.get("fields")
            draft_fields: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}
            allowed = set(HUMAN_FIELDS)
            requested = fields if fields is not None else list(draft_fields)
            adopted: list[str] = []
            for key in requested:
                if key not in allowed or key not in draft_fields:
                    continue
                text = str(draft_fields.get(key) or "")
                if not text:
                    continue
                setattr(review, key, text)
                adopted.append(key)
            draft["status"] = "accepted"
            draft["adopted_fields"] = adopted
            draft["decided_at"] = now
            draft["decided_by"] = acting.id
            review.edited_at = now
        ai_meta["ai_draft"] = draft
        ai_meta["ai_fields"] = dict(draft.get("fields") or {})
        review.ai_meta = ai_meta
        review.actor_id = acting.id
        review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


async def update_ai_meta(
    db: Database,
    review_id: str,
    *,
    updates: dict[str, Any],
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Merge ``updates`` into ``review.ai_meta`` without touching human fields."""
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        ai_meta = dict(review.ai_meta or {})
        ai_meta.update(updates)
        review.ai_meta = ai_meta
        review.actor_id = acting.id
        review.updated_at = now_iso()
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


async def confirm_review(
    db: Database,
    review_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Confirm a review (idempotent) and freeze capture evidence snapshots."""
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        evidence_rows = (
            (await session.execute(select(Evidence).where(Evidence.review_id == review.id)))
            .scalars()
            .all()
        )
        # Freeze the latest capture text into evidence snapshots at confirm time.
        frozen_at = now_iso()
        for row in evidence_rows:
            if row.source_type == "capture" and row.capture_id:
                capture = await session.get(Capture, row.capture_id)
                if capture is not None and capture.owner_id == target:
                    row.text_snapshot = _capture_snapshot(capture)
        already = review.status == "confirmed"
        now = frozen_at
        ai_meta = dict(review.ai_meta or {})
        ai_meta["confirmed_snapshot_at"] = now
        ai_meta["evidence_count"] = len(evidence_rows)
        review.ai_meta = ai_meta
        if not already:
            review.status = "confirmed"
            review.confirmed_at = now
            review.actor_id = acting.id
            review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


async def skip_review(
    db: Database,
    review_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        now = now_iso()
        review.status = "skipped"
        review.confirmed_at = None
        review.actor_id = acting.id
        review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


# ---------------------------------------------------------------------------
# Evidence


def _capture_snapshot(capture: Capture) -> str:
    parts = [part for part in (capture.title, capture.body) if part]
    return "\n\n".join(parts)


async def _auto_snapshot(
    session: Any, *, owner_id: str, source_type: str, source_ref: str, capture_id: str | None
) -> tuple[str, str | None]:
    """Best-effort snapshot for capture/run sources; returns (text, capture_id)."""
    if source_type == "capture":
        ref = capture_id or source_ref
        if ref:
            capture = await session.get(Capture, ref)
            if capture is not None and capture.owner_id == owner_id:
                return _capture_snapshot(capture), capture.id
        return "", capture_id
    if source_type == "run" and source_ref:
        run = await session.get(Run, source_ref)
        if run is not None and run.owner_id == owner_id:
            pieces = [f"运行 {run.script_name} ({run.status})"]
            if run.summary_text:
                pieces.append(run.summary_text)
            elif run.command_preview:
                pieces.append(run.command_preview)
            return "\n\n".join(pieces), None
    return "", capture_id


async def add_evidence(
    db: Database,
    *,
    review_id: str,
    role: str = "input",
    source_type: str = "other",
    source_ref: str = "",
    text_snapshot: str = "",
    capture_id: str | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_write(db, actor, owner_id)
    if role not in EVIDENCE_ROLES:
        raise ValidationError(f"无效证据角色: {role!r}", code="invalid_evidence")
    if source_type not in EVIDENCE_SOURCE_TYPES:
        raise ValidationError(f"无效证据来源类型: {source_type!r}", code="invalid_evidence")
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        snapshot = text_snapshot.strip()
        resolved_capture = capture_id
        if source_type == "capture" or capture_id:
            auto_text, resolved_capture = await _auto_snapshot(
                session,
                owner_id=target,
                source_type="capture",
                source_ref=source_ref or (capture_id or ""),
                capture_id=capture_id,
            )
            if not snapshot:
                snapshot = auto_text
            if not source_ref and resolved_capture:
                source_ref = resolved_capture
        elif not snapshot:
            auto_text, resolved_capture = await _auto_snapshot(
                session,
                owner_id=target,
                source_type=source_type,
                source_ref=source_ref,
                capture_id=None,
            )
            snapshot = auto_text
        if capture_id is not None and resolved_capture is not None:
            capture = await session.get(Capture, resolved_capture)
            if capture is None or capture.owner_id != target:
                raise NotFoundError("捕获项不存在", code="capture_not_found")
        if not (snapshot or source_ref or resolved_capture):
            raise ValidationError("证据需要来源引用或文本快照", code="invalid_evidence")
        row = Evidence(
            id=f"ev_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            review_id=review.id,
            role=role,
            source_type=source_type,
            source_ref=source_ref,
            text_snapshot=snapshot,
            capture_id=resolved_capture,
            created_at=now_iso(),
        )
        session.add(row)
        await session.commit()
        return evidence_dict(row)


async def list_evidence(
    db: Database,
    review_id: str,
    *,
    role: str | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    if role is not None and role not in EVIDENCE_ROLES:
        raise ValidationError(f"无效证据角色: {role!r}", code="invalid_evidence")
    async with db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("复盘不存在", code="review_not_found")
        statement = select(Evidence).where(
            Evidence.owner_id == target, Evidence.review_id == review_id
        )
        if role is not None:
            statement = statement.where(Evidence.role == role)
        statement = statement.order_by(Evidence.created_at.asc(), Evidence.id.asc())
        rows = (await session.execute(statement)).scalars().all()
    return [evidence_dict(row) for row in rows]


async def delete_evidence(
    db: Database,
    evidence_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> None:
    _acting, target = await _owner_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        row = await session.get(Evidence, evidence_id)
        if row is None or row.owner_id != target:
            raise NotFoundError("证据不存在", code="evidence_not_found")
        await session.delete(row)
        await session.commit()
