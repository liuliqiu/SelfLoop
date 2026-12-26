"""Static period summary + revision history + evidence services.

A ``Review`` row is the period's saved static summary: one per period, with
``markdown`` as the authoritative content.  There is no ``draft``/``confirmed``
``status`` state machine: the row exists only after a summary is saved (by the
review process, explicit Markdown edit or legacy migration).  Mutable review
conversation state lives separately in ``ReviewProcess``.
"""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select

from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import Capture, Evidence, Period, Review, ReviewSummaryRevision, Run
from task_center.timeutil import now_iso

HUMAN_FIELDS = (
    "intent",
    "input_summary",
    "output_text",
    "change_did",
    "change_self",
    "next_steps",
)
EVIDENCE_ROLES = ("input", "output", "change")
EVIDENCE_SOURCE_TYPES = ("capture", "artifact", "run", "link", "upload", "health", "other")


def has_summary(review: dict[str, Any] | None) -> bool:
    return bool(review and str(review.get("markdown") or "").strip())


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
        "has_summary": bool(str(review.markdown or "").strip()),
        "ai_meta": dict(review.ai_meta or {}),
        "ai_draft": (
            dict(review.ai_meta["ai_draft"])
            if isinstance((review.ai_meta or {}).get("ai_draft"), dict)
            else None
        ),
        "ai_generated": bool((review.ai_meta or {}).get("ai_generated", False)),
        "generated_at": review.generated_at,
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


def revision_dict(row: ReviewSummaryRevision) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "summary_id": row.summary_id,
        "markdown": row.markdown,
        "note": row.note,
        "created_at": row.created_at,
    }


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
    """Return the saved static summary for a period, or ``None``."""
    _acting, target = await _owner_read(db, actor, owner_id)
    period = await _period_for_owner(db, period_id, target)
    async with db.session() as session:
        review = await session.scalar(select(Review).where(Review.period_id == period.id))
    if review is None or not str(review.markdown or "").strip():
        return None
    return review_dict(review, period=period)


# New explicit name; keep get_review_for_period as compatibility alias.
get_summary_for_period = get_review_for_period


async def get_or_create_review(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Deprecated: reviews are static summaries, not drafts.

    Kept as a guard for old callers; use ``save_summary`` or a review process.
    """
    raise ValidationError("周期总结是静态产物，请通过保存总结创建", code="summary_required")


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
        raise NotFoundError("总结不存在", code="review_not_found")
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
    """List saved static summaries (``status`` only accepted for compatibility)."""
    _acting, target = await _owner_read(db, actor, owner_id)
    statement = select(Review).where(Review.owner_id == target)
    if period_ids is not None:
        if not period_ids:
            return []
        statement = statement.where(Review.period_id.in_(period_ids))
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
        periods = {
            p.id: p
            for p in (await session.execute(select(Period).where(Period.owner_id == target)))
            .scalars()
            .all()
        }
    items = [
        review_dict(row, period=periods.get(row.period_id))
        for row in rows
        if str(row.markdown or "").strip()
    ]
    return sorted(items, key=lambda item: item["created_at"])


list_summaries = list_reviews


async def save_summary(
    db: Database,
    period_id: str,
    markdown: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    generated: bool = False,
) -> dict[str, Any]:
    """Create the static summary for a period (fails if one already exists)."""
    acting, target = await _owner_write(db, actor, owner_id)
    period = await _period_for_owner(db, period_id, target)
    text = str(markdown or "")
    if not text.strip():
        raise ValidationError("总结 Markdown 不能为空", code="invalid_summary")
    now = now_iso()
    async with db.write_lock, db.session() as session:
        existing = await session.scalar(select(Review).where(Review.period_id == period.id))
        if existing is not None and str(existing.markdown or "").strip():
            raise ConflictError("该周期已有静态总结", code="summary_exists")
        if existing is not None:
            existing.markdown = text
            existing.actor_id = acting.id
            existing.ai_meta = {**dict(existing.ai_meta or {}), **dict(metadata or {})}
            existing.generated_at = now if generated else existing.generated_at
            existing.edited_at = None
            existing.updated_at = now
            await session.commit()
            return review_dict(existing, period=period)
        row = Review(
            id=f"rev_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            period_id=period.id,
            markdown=text,
            ai_meta=dict(metadata or {}),
            generated_at=now if generated else None,
            edited_at=None,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        await session.commit()
        return review_dict(row, period=period)


async def save_review(
    db: Database,
    review_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Legacy human-field update (kept for old API rows; never derives summary)."""
    acting, target = await _owner_write(db, actor, owner_id)
    updates = {key: value for key, value in (fields or {}).items() if key in HUMAN_FIELDS}
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, review_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("总结不存在", code="review_not_found")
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


async def edit_summary_markdown(
    db: Database,
    summary_id: str,
    markdown: str,
    *,
    note: str = "",
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Explicitly edit a static summary; saves the old Markdown as a revision."""
    acting, target = await _owner_write(db, actor, owner_id)
    text = str(markdown or "")
    if not text.strip():
        raise ValidationError("总结 Markdown 不能为空", code="invalid_summary")
    now = now_iso()
    async with db.write_lock, db.session() as session:
        review = await session.get(Review, summary_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("总结不存在", code="review_not_found")
        old = str(review.markdown or "")
        if old.strip() == text:
            period = await session.get(Period, review.period_id)
            return review_dict(review, period=period)
        session.add(
            ReviewSummaryRevision(
                id=f"rsr_{secrets.token_hex(8)}",
                owner_id=target,
                actor_id=acting.id,
                summary_id=review.id,
                markdown=old,
                note=str(note or "").strip(),
                created_at=now,
            )
        )
        review.markdown = text
        review.actor_id = acting.id
        review.edited_at = now
        review.updated_at = now
        await session.commit()
        period = await session.get(Period, review.period_id)
        return review_dict(review, period=period)


async def list_summary_revisions(
    db: Database,
    summary_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_read(db, actor, owner_id)
    async with db.session() as session:
        review = await session.get(Review, summary_id)
        if review is None or review.owner_id != target:
            raise NotFoundError("总结不存在", code="review_not_found")
        rows = (
            (
                await session.execute(
                    select(ReviewSummaryRevision)
                    .where(
                        ReviewSummaryRevision.owner_id == target,
                        ReviewSummaryRevision.summary_id == summary_id,
                    )
                    .order_by(
                        ReviewSummaryRevision.created_at.desc(),
                        ReviewSummaryRevision.id.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
    return [revision_dict(row) for row in rows]


async def get_summary_revision(
    db: Database,
    revision_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    _acting, target = await _owner_read(db, actor, owner_id)
    async with db.session() as session:
        row = await session.get(ReviewSummaryRevision, revision_id)
    if row is None or row.owner_id != target:
        raise NotFoundError("修改记录不存在", code="revision_not_found")
    return revision_dict(row)


# ---------------------------------------------------------------------------
# Legacy Evidence API (kept for compatibility; not used to freeze materials)


async def _auto_snapshot(
    session: Any, *, owner_id: str, source_type: str, source_ref: str, capture_id: str | None
) -> tuple[str, str | None]:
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


def _capture_snapshot(capture: Capture) -> str:
    parts = [part for part in (capture.title, capture.body) if part]
    return "\n\n".join(parts)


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
            raise NotFoundError("总结不存在", code="review_not_found")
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
            raise NotFoundError("总结不存在", code="review_not_found")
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
