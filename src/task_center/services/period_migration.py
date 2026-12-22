"""Read-old/write-new adapters for legacy ``planner_*`` rows (P3A).

The legacy tables (``planner_entries``, ``planner_summaries``, ``planner_meta``)
are never modified or deleted.  The adapter reads them and maps rows into the
period domain:

* ``planner_summaries`` (week / month / quarter / year intervals) ->
  ``periods`` + ``reviews``.  ``source == "manual"`` content becomes the human
  ``output_text``; generated content is preserved under ``reviews.ai_meta`` so
  the old summary body is never lost and human fields stay human-only.
* ``planner_entries`` -> ``plan_items`` linked to the ISO week period
  (deterministic legacy ids keep the adapter idempotent).

``apply=False`` (default) is a read-only dry-run report; ``apply=True`` writes
the mapped rows.  Custom (non-calendar) summary intervals are reported as
``skipped`` and left untouched.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import select

from task_center.services import access, periods, reviews
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import (
    Capture,
    PlanItem,
    PlannerEntry,
    PlannerSummary,
    Review,
)
from task_center.timeutil import now_iso
from task_center.weekutil import parse_date, week_label


def _interval_kind(start: date, end: date) -> str | None:
    if start.weekday() == 0 and (end - start).days == 6:
        return "week"
    if start.day == 1:
        next_month = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
        if end == next_month.fromordinal(next_month.toordinal() - 1):
            return "month"
    if start.month in (1, 4, 7, 10) and start.day == 1:
        q = (start.month - 1) // 3 + 1
        q_start, q_end = periods.quarter_bounds(start.year, q)
        if start == q_start and end == q_end:
            return "quarter"
    if start.month == 1 and start.day == 1 and end.month == 12 and end.day == 31:
        return "year"
    return None


def _summary_key(kind: str, start: date) -> str:
    if kind == "week":
        return week_label(start)
    if kind == "month":
        return periods.month_key(start)
    if kind == "quarter":
        return periods.quarter_key(start)
    return periods.year_key(start)


async def _legacy_rows(
    db: Database, owner_id: str
) -> tuple[list[PlannerSummary], list[PlannerEntry]]:
    async with db.session() as session:
        summaries = list(
            (
                await session.execute(
                    select(PlannerSummary)
                    .where(PlannerSummary.owner_id == owner_id)
                    .order_by(PlannerSummary.period_start.asc(), PlannerSummary.id.asc())
                )
            )
            .scalars()
            .all()
        )
        entries = list(
            (
                await session.execute(
                    select(PlannerEntry)
                    .where(PlannerEntry.owner_id == owner_id)
                    .order_by(PlannerEntry.entry_date.asc(), PlannerEntry.id.asc())
                )
            )
            .scalars()
            .all()
        )
    return summaries, entries


def _review_plan(summary: PlannerSummary) -> dict[str, Any] | None:
    try:
        start = parse_date(summary.period_start)
        end = parse_date(summary.period_end)
    except ValueError:
        return None
    kind = _interval_kind(start, end)
    if kind is None:
        return None
    return {
        "kind": kind,
        "key": _summary_key(kind, start),
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


async def legacy_report(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Read-only dry-run report: what the adapter would create."""
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    summaries, entries = await _legacy_rows(db, target)
    mapped_summaries: list[dict[str, Any]] = []
    skipped_summaries: list[dict[str, Any]] = []
    for summary in summaries:
        plan = _review_plan(summary)
        if plan is None:
            skipped_summaries.append(
                {
                    "id": summary.id,
                    "period_kind": summary.period_kind,
                    "period_start": summary.period_start,
                    "period_end": summary.period_end,
                    "reason": "custom_interval",
                }
            )
            continue
        mapped_summaries.append({"id": summary.id, **plan})
    week_entries = 0
    for entry in entries:
        try:
            week_label(parse_date(entry.entry_date))
        except ValueError:
            continue
        week_entries += 1
    return {
        "owner_id": target,
        "dry_run": True,
        "summaries_total": len(summaries),
        "summaries_mappable": len(mapped_summaries),
        "summaries_skipped": skipped_summaries,
        "entries_total": len(entries),
        "entries_mappable": week_entries,
        "planned": mapped_summaries,
    }


async def adapt_legacy(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Adapt legacy planner rows into Period/Review/PlanItem.

    ``apply=False`` returns the dry-run report; ``apply=True`` writes the new
    rows idempotently (legacy rows stay untouched).
    """
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    if not apply:
        return await legacy_report(db, actor=acting, owner_id=target)
    await access.assert_can_write(db, acting, target)
    summaries, entries = await _legacy_rows(db, target)

    created_reviews = 0
    existing_reviews = 0
    created_plan_items = 0
    existing_plan_items = 0
    skipped: list[dict[str, Any]] = []
    period_cache: dict[tuple[str, str], dict[str, Any]] = {}

    async def _period(kind: str, key: str) -> dict[str, Any]:
        if (kind, key) not in period_cache:
            period_cache[(kind, key)] = await periods.ensure_period(
                db, kind, key, actor=acting, owner_id=target
            )
        return period_cache[(kind, key)]

    for summary in summaries:
        plan = _review_plan(summary)
        if plan is None:
            skipped.append({"id": summary.id, "reason": "custom_interval"})
            continue
        period = await _period(plan["kind"], plan["key"])
        async with db.write_lock, db.session() as session:
            existing = await session.scalar(select(Review).where(Review.period_id == period["id"]))
        if existing is not None:
            existing_reviews += 1
            continue
        review = await reviews.get_or_create_review(
            db, str(period["id"]), actor=acting, owner_id=target
        )
        created_reviews += 1
        generated = bool(summary.source != "manual" or summary.meta.get("generation") == "ai")
        legacy_meta = {
            "legacy_summary_id": summary.id,
            "legacy_title": summary.title,
            "legacy_source": summary.source,
            "legacy_content": summary.content,
            "legacy_meta": dict(summary.meta or {}),
            "legacy_period_kind": summary.period_kind,
            "legacy_parent_id": summary.parent_id,
            "legacy_generated": generated,
        }
        fields: dict[str, Any] = {}
        if summary.source == "manual":
            fields["output_text"] = summary.content
            fields["intent"] = summary.title
        if fields:
            await reviews.save_review(
                db, str(review["id"]), fields=fields, actor=acting, owner_id=target
            )
        async with db.write_lock, db.session() as session:
            row = await session.get(Review, str(review["id"]))
            if row is not None:
                meta = dict(row.ai_meta or {})
                meta["legacy"] = legacy_meta
                row.ai_meta = meta
                await session.commit()
        if summary.edited_at:
            async with db.write_lock, db.session() as session:
                row = await session.get(Review, str(review["id"]))
                if row is not None:
                    row.edited_at = summary.edited_at
                    await session.commit()

    for entry in entries:
        try:
            entry_date = parse_date(entry.entry_date)
        except ValueError:
            skipped.append({"id": entry.id, "reason": "invalid_entry_date"})
            continue
        period = await _period("week", week_label(entry_date))
        legacy_plan_id = f"pi_legacy_{entry.id}"[:40]
        async with db.write_lock, db.session() as session:
            existing_item = await session.get(PlanItem, legacy_plan_id)
            if existing_item is not None:
                existing_plan_items += 1
                continue
            lines = [line.strip() for line in entry.content.splitlines() if line.strip()]
            title = (lines[0] if lines else entry.tag)[:200]
            stamp = now_iso()
            item = PlanItem(
                id=legacy_plan_id,
                owner_id=target,
                actor_id=acting.id,
                period_id=str(period["id"]),
                title=title,
                detail=entry.content,
                status="done",
                source_capture_id=None,
                sort_order=0,
                created_at=entry.created_at or stamp,
                updated_at=entry.updated_at or stamp,
            )
            session.add(item)
            await session.commit()
            created_plan_items += 1

    return {
        "owner_id": target,
        "dry_run": False,
        "summaries_total": len(summaries),
        "reviews_created": created_reviews,
        "reviews_existing": existing_reviews,
        "periods_created": len(period_cache),
        "entries_total": len(entries),
        "plan_items_created": created_plan_items,
        "plan_items_existing": existing_plan_items,
        "skipped": skipped,
    }


async def legacy_capture_to_capture(
    db: Database, *, actor: AuthUser | None = None, owner_id: str | None = None
) -> list[Capture]:
    """Placeholder hook: legacy planner rows never write captures directly."""
    return []


__all__ = ["adapt_legacy", "legacy_capture_to_capture", "legacy_report"]
