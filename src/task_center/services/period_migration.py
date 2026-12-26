"""Migrate legacy ``planner_*`` rows into the new period/summary model.

Legacy tables are never modified or deleted.  Legacy summaries (week / month /
quarter / year calendar intervals) become **static summaries** directly: there
is no draft/confirmed state machine and no review process is created.  The
original Markdown content is copied verbatim into ``reviews.markdown`` and all
legacy metadata is kept under ``ai_meta.legacy``.  ``planner_entries`` can
optionally become ``plan_items`` linked to the ISO week period.
"""

from __future__ import annotations

import re
import secrets
from datetime import date
from typing import Any

from sqlalchemy import select

from task_center.services import access, periods, review_cadence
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
from task_center.weekutil import majority_month, parse_date, week_label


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


async def list_legacy_owner_ids(db: Database) -> list[str]:
    async with db.session() as session:
        rows = (await session.execute(select(PlannerSummary.owner_id).distinct())).scalars().all()
    return sorted(str(item) for item in rows)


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


_TITLE_MONTH_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月")


def _title_year_month(title: str) -> tuple[int, int] | None:
    match = _TITLE_MONTH_RE.search(title or "")
    if match is None:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    if month < 1 or month > 12:
        return (year, month)
    return (year, month)


def _review_plan(summary: PlannerSummary) -> dict[str, Any]:
    """Map a legacy summary to a period, or return a skip reason.

    Exact calendar intervals keep the original mapping.  Legacy parent month
    summaries (``period_kind=month`` or title ``YYYY年M月``) cover the union of
    their child weeks rather than a full natural month, so they map to the
    month containing the majority of their covered days (title month must
    agree).  Other custom intervals are still skipped.
    """
    try:
        start = parse_date(summary.period_start)
        end = parse_date(summary.period_end)
    except ValueError:
        return {"skip_reason": "custom_interval"}
    if end < start:
        return {"skip_reason": "custom_interval"}
    kind = _interval_kind(start, end)
    if kind is not None:
        return {
            "kind": kind,
            "key": _summary_key(kind, start),
            "start": start.isoformat(),
            "end": end.isoformat(),
            "mapping_reason": "exact_calendar",
        }
    title_ym = _title_year_month(summary.title)
    is_month_parent = summary.period_kind == "month" or title_ym is not None
    if is_month_parent:
        year, month = majority_month(start, end)
        majority_key = f"{year}-{month:02d}"
        if title_ym is not None and title_ym != (year, month):
            title_key = f"{title_ym[0]}-{title_ym[1]:02d}"
            return {
                "skip_reason": "month_mismatch",
                "majority_key": majority_key,
                "title_key": title_key,
            }
        return {
            "kind": "month",
            "key": majority_key,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "mapping_reason": "month_majority",
        }
    return {"skip_reason": "custom_interval"}


async def _acting_for_owner(db: Database, actor: AuthUser | None, target: str) -> AuthUser:
    if actor is not None:
        await access.assert_can_write(db, actor, target)
        return actor
    return await access.owner_actor(db, target)


async def legacy_report(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Read-only dry-run report: what migration would create."""
    acting = await access.resolve_actor(db, actor) if actor is not None else None
    target = owner_id if owner_id is not None else (acting.id if acting is not None else None)
    if target is None:
        raise ValueError("owner_id required")
    if acting is not None:
        await access.assert_can_view(db, acting, target)
    summaries, entries = await _legacy_rows(db, target)
    mapped_summaries: list[dict[str, Any]] = []
    skipped_summaries: list[dict[str, Any]] = []
    for summary in summaries:
        plan = _review_plan(summary)
        if "kind" not in plan:
            skipped_item = {
                "id": summary.id,
                "period_kind": summary.period_kind,
                "period_start": summary.period_start,
                "period_end": summary.period_end,
                "title": summary.title,
                "reason": str(plan.get("skip_reason") or "custom_interval"),
            }
            for extra_key in ("majority_key", "title_key"):
                if extra_key in plan:
                    skipped_item[extra_key] = plan[extra_key]
            skipped_summaries.append(skipped_item)
            continue
        mapped_summaries.append(
            {
                "id": summary.id,
                "title": summary.title,
                "source": summary.source,
                **plan,
            }
        )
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


async def migrate_legacy_summaries(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    apply: bool = False,
    include_entries: bool = False,
) -> dict[str, Any]:
    """Migrate legacy planner summaries into static summaries idempotently."""
    if not apply:
        return await legacy_report(db, actor=actor, owner_id=owner_id)
    target = owner_id
    if target is None:
        acting = await access.resolve_actor(db, actor)
        target = acting.id
    owner_actor = await _acting_for_owner(db, actor, target)
    summaries, entries = await _legacy_rows(db, target)

    created = 0
    existing = 0
    conflicts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    period_ids_seen: set[str] = set()
    created_plan_items = 0
    existing_plan_items = 0
    stamp = now_iso()

    mapped: list[dict[str, Any]] = []
    for summary in summaries:
        plan = _review_plan(summary)
        if "kind" not in plan:
            skipped_item = {
                "id": summary.id,
                "reason": str(plan.get("skip_reason") or "custom_interval"),
                "period_kind": summary.period_kind,
                "period_start": summary.period_start,
                "period_end": summary.period_end,
            }
            for extra_key in ("majority_key", "title_key"):
                if extra_key in plan:
                    skipped_item[extra_key] = plan[extra_key]
            skipped.append(skipped_item)
            continue
        mapped.append(
            {
                "id": summary.id,
                "title": summary.title,
                "period_kind": summary.period_kind,
                "period_start": summary.period_start,
                "period_end": summary.period_end,
                **plan,
            }
        )
        chain = await review_cadence.ensure_period_chain(
            db, plan["kind"], plan["key"], actor=owner_actor, owner_id=target
        )
        period = next(
            (item for item in chain if item["kind"] == plan["kind"] and item["key"] == plan["key"]),
            None,
        )
        if period is None:  # pragma: no cover - defensive
            continue
        for item in chain:
            period_ids_seen.add(str(item["id"]))
        period_id = str(period["id"])
        async with db.write_lock, db.session() as session:
            existing_row = await session.scalar(
                select(Review).where(Review.owner_id == target, Review.period_id == period_id)
            )
            if existing_row is not None:
                meta = dict(existing_row.ai_meta or {})
                legacy_meta = meta.get("legacy")
                same_legacy = (
                    isinstance(legacy_meta, dict)
                    and legacy_meta.get("legacy_summary_id") == summary.id
                )
                if same_legacy and str(existing_row.markdown or "") == str(summary.content or ""):
                    existing += 1
                else:
                    conflicts.append(
                        {
                            "id": summary.id,
                            "period_kind": plan["kind"],
                            "period_key": plan["key"],
                            "existing_summary_id": existing_row.id,
                        }
                    )
                continue
            legacy_meta = {
                "legacy_summary_id": summary.id,
                "legacy_title": summary.title,
                "legacy_source": summary.source,
                "legacy_content": summary.content,
                "legacy_meta": dict(summary.meta or {}),
                "legacy_period_kind": summary.period_kind,
                "legacy_period_start": summary.period_start,
                "legacy_period_end": summary.period_end,
                "legacy_parent_id": summary.parent_id,
                "mapped_kind": plan["kind"],
                "mapped_key": plan["key"],
                "mapping_reason": plan.get("mapping_reason", "exact_calendar"),
                "legacy_generated": bool(
                    summary.source != "manual" or summary.meta.get("generation") == "ai"
                ),
                "legacy_generated_at": summary.generated_at,
                "legacy_edited_at": summary.edited_at,
                "legacy_created_at": summary.created_at,
                "legacy_updated_at": summary.updated_at,
                "migrated_at": stamp,
                "migration": "planner_summaries",
            }
            row = Review(
                id=f"rev_{secrets.token_hex(8)}",
                owner_id=target,
                actor_id=owner_actor.id,
                period_id=period_id,
                markdown=str(summary.content or ""),
                ai_meta={"legacy": legacy_meta, "source": "legacy_migration"},
                generated_at=summary.generated_at,
                edited_at=summary.edited_at,
                created_at=summary.created_at or stamp,
                updated_at=summary.updated_at or stamp,
            )
            session.add(row)
            await session.commit()
            created += 1

    if include_entries:
        for entry in entries:
            try:
                entry_date = parse_date(entry.entry_date)
            except ValueError:
                skipped.append({"id": entry.id, "reason": "invalid_entry_date"})
                continue
            chain = await review_cadence.ensure_period_chain(
                db, "week", week_label(entry_date), actor=owner_actor, owner_id=target
            )
            period = next(
                (
                    item
                    for item in chain
                    if item["kind"] == "week" and item["key"] == week_label(entry_date)
                ),
                None,
            )
            if period is None:  # pragma: no cover - defensive
                continue
            for item in chain:
                period_ids_seen.add(str(item["id"]))
            legacy_plan_id = f"pi_legacy_{entry.id}"[:40]
            async with db.write_lock, db.session() as session:
                existing_item = await session.get(PlanItem, legacy_plan_id)
                if existing_item is not None:
                    existing_plan_items += 1
                    continue
                lines = [line.strip() for line in entry.content.splitlines() if line.strip()]
                title = (lines[0] if lines else entry.tag)[:200]
                plan_item = PlanItem(
                    id=legacy_plan_id,
                    owner_id=target,
                    actor_id=owner_actor.id,
                    period_id=str(period["id"]),
                    title=title,
                    detail=entry.content,
                    status="done",
                    source_capture_id=None,
                    sort_order=0,
                    created_at=entry.created_at or stamp,
                    updated_at=entry.updated_at or stamp,
                )
                session.add(plan_item)
                await session.commit()
                created_plan_items += 1

    return {
        "owner_id": target,
        "dry_run": False,
        "summaries_total": len(summaries),
        "summaries_mappable": len(summaries) - len([s for s in skipped if "period_kind" in s]),
        "mapped": mapped,
        "summaries_created": created,
        "reviews_created": created,
        "summaries_existing": existing,
        "reviews_existing": existing,
        "conflicts": conflicts,
        "periods_created": len(period_ids_seen),
        "entries_total": len(entries),
        "plan_items_created": created_plan_items,
        "plan_items_existing": existing_plan_items,
        "skipped": skipped,
    }


async def adapt_legacy(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Compatibility wrapper used by ``POST /api/v1/periods/adapt-legacy``."""
    return await migrate_legacy_summaries(
        db,
        actor=actor,
        owner_id=owner_id,
        apply=apply,
        include_entries=True,
    )


async def legacy_capture_to_capture(
    db: Database, *, actor: AuthUser | None = None, owner_id: str | None = None
) -> list[Capture]:
    """Placeholder hook: legacy planner rows never write captures directly."""
    return []


__all__ = [
    "adapt_legacy",
    "legacy_capture_to_capture",
    "legacy_report",
    "list_legacy_owner_ids",
    "migrate_legacy_summaries",
]
