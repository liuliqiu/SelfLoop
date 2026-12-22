"""Rollup planner: assignment resolution, coverage/gaps and parent drafts (P3A).

Rollup rules (ADR-003):

* Assignment comes from ``BoundaryDecision`` when present, otherwise the
  default (a cross-month ISO week belongs to the month containing its Monday).
  Decisions only affect assignment, never child period dates/data.
* A child belongs to exactly one parent (no 50/50 splitting).
* Coverage numerator = assigned children whose review is ``confirmed``.
  Denominator = assigned children that actually exist as periods (missing
  slots are reported as gaps instead of silently inflating the denominator).
* ``skipped`` children count in the denominator but never in the numerator.
* ``multi_year`` only rolls up years it fully contains; partially overlapping
  boundary years are listed as ``incomplete`` and neither counted nor dropped.
* Parent drafts only aggregate confirmed child reviews; AI output is stored in
  the parent review's human-empty fields + ``ai_meta`` (never overwriting
  human-edited/confirmed content).  Child changes mark the parent stale.
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any, cast

from sqlalchemy import select

from task_center.errors import ValidationError
from task_center.services import access, periods, reviews
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import BoundaryDecision, Evidence, Period, Review
from task_center.timeutil import now_iso
from task_center.weekutil import (
    parse_date,
    parse_week_label,
    week_end,
    week_label,
)

# parent kind -> child kind
ROLLUP_CHILD_KIND = {value: key for key, value in periods.PARENT_KIND.items()}
PARENT_CHILD_KIND = {
    "month": "week",
    "quarter": "month",
    "year": "quarter",
    "multi_year": "year",
}


def _iter_weeks(start: date, end: date) -> list[tuple[str, date, date]]:
    weeks: list[tuple[str, date, date]] = []
    seen: set[str] = set()
    current = start
    while current <= end:
        label = week_label(current)
        if label not in seen:
            seen.add(label)
            ws = parse_week_label(label)
            weeks.append((label, ws, week_end(ws)))
        current += timedelta(days=1)
    return weeks


def _month_slots(start: date, end: date) -> list[tuple[str, date, date]]:
    slots: list[tuple[str, date, date]] = []
    year, month = start.year, start.month
    while date(year, month, 1) <= end:
        m_start = date(year, month, 1)
        m_end = date(year, month, calendar.monthrange(year, month)[1])
        slots.append((periods.month_key(m_start), m_start, m_end))
        year, month = periods._shift_months(year, month, 1)
    return slots


def _quarter_slots(start: date, end: date) -> list[tuple[str, date, date]]:
    slots: list[tuple[str, date, date]] = []
    year = start.year
    while year <= end.year:
        for quarter in (1, 2, 3, 4):
            q_start, q_end = periods.quarter_bounds(year, quarter)
            if q_start > end:
                break
            if q_end >= start:
                slots.append((f"{year}-Q{quarter}", q_start, q_end))
        year += 1
    return slots


async def _decision_map(
    db: Database, *, owner_id: str, child_kind: str, parent_kind: str
) -> dict[str, str]:
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(BoundaryDecision).where(
                        BoundaryDecision.owner_id == owner_id,
                        BoundaryDecision.child_kind == child_kind,
                        BoundaryDecision.parent_kind == parent_kind,
                    )
                )
            )
            .scalars()
            .all()
        )
    return {row.child_key: row.decision for row in rows}


def _assigned_parent_key(
    child_kind: str, child_start: date, child_end: date, decision: str | None, parent_kind: str
) -> str:
    if child_kind == "week":
        if decision in periods.DECISIONS:
            return periods.decision_parent_key("week", child_start, child_end, decision)
        return periods.month_key(child_start)
    if decision in periods.DECISIONS:
        return periods.decision_parent_key(child_kind, child_start, child_end, decision)
    if child_kind == "month":
        return periods.quarter_key(child_start)
    if child_kind == "quarter":
        return periods.year_key(child_start)
    raise ValidationError(f"{child_kind} 无法归属到 {parent_kind}", code="invalid_rollup")


async def _resolve_children(
    db: Database, parent: Period
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (assigned_children, incomplete_children) for a parent period."""
    owner_id = parent.owner_id
    parent_start = parse_date(parent.start_date)
    parent_end = parse_date(parent.end_date)
    child_kind = PARENT_CHILD_KIND.get(parent.kind)
    if child_kind is None:
        raise ValidationError(f"{parent.kind} 周期不支持上卷", code="invalid_rollup")
    decisions = await _decision_map(
        db, owner_id=owner_id, child_kind=child_kind, parent_kind=parent.kind
    )
    async with db.session() as session:
        existing_periods = (
            (
                await session.execute(
                    select(Period).where(Period.owner_id == owner_id, Period.kind == child_kind)
                )
            )
            .scalars()
            .all()
        )
    by_key = {row.key: row for row in existing_periods}

    assigned: list[dict[str, Any]] = []
    incomplete: list[dict[str, Any]] = []

    if child_kind == "week":
        slots = _iter_weeks(parent_start, parent_end)
    elif child_kind == "month":
        prev_year, prev_month = periods._shift_months(parent_start.year, parent_start.month, -1)
        next_year, next_month = periods._shift_months(parent_end.year, parent_end.month, 1)
        slots = _month_slots(date(prev_year, prev_month, 1), date(next_year, next_month, 1))
    elif child_kind == "quarter":
        prev_year, prev_month = periods._shift_months(parent_start.year, parent_start.month, -3)
        prev_quarter_start, _ = periods.quarter_bounds(prev_year, (prev_month - 1) // 3 + 1)
        next_year, next_month = periods._shift_months(parent_end.year, parent_end.month, 3)
        next_quarter_start, _ = periods.quarter_bounds(next_year, (next_month - 1) // 3 + 1)
        slots = _quarter_slots(prev_quarter_start, next_quarter_start)
    else:  # year -> multi_year
        slots = []
        for year in range(parent_start.year, parent_end.year + 1):
            slots.append((f"{year}", date(year, 1, 1), date(year, 12, 31)))

    for key, c_start, c_end in slots:
        if remaining_existing := by_key.get(key):
            c_start = parse_date(remaining_existing.start_date)
            c_end = parse_date(remaining_existing.end_date)
        if child_kind == "year":
            fully_contained = c_start >= parent_start and c_end <= parent_end
            if not fully_contained:
                incomplete.append(
                    {
                        "key": key,
                        "kind": child_kind,
                        "start_date": c_start.isoformat(),
                        "end_date": c_end.isoformat(),
                        "reason": "incomplete_coverage",
                        "period_id": by_key[key].id if key in by_key else None,
                    }
                )
                continue
        decision = decisions.get(key) if child_kind != "year" else None
        if child_kind == "year":
            target_parent = parent.key
        else:
            target_parent = _assigned_parent_key(child_kind, c_start, c_end, decision, parent.kind)
        if target_parent != parent.key:
            continue
        child_period = by_key.get(key)
        if child_period is None:
            assigned.append(
                {
                    "key": key,
                    "kind": child_kind,
                    "start_date": c_start.isoformat(),
                    "end_date": c_end.isoformat(),
                    "period_id": None,
                    "exists": False,
                    "assignment": "decision" if decision else "default",
                    "decision": decision,
                }
            )
        else:
            assigned.append(
                {
                    "key": key,
                    "kind": child_kind,
                    "start_date": child_period.start_date,
                    "end_date": child_period.end_date,
                    "period_id": child_period.id,
                    "exists": True,
                    "assignment": "decision" if decision else "default",
                    "decision": decision,
                }
            )
    assigned.sort(key=lambda item: item["start_date"])
    return assigned, incomplete


async def _reviews_for(db: Database, *, owner_id: str, period_ids: list[str]) -> dict[str, Review]:
    if not period_ids:
        return {}
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(Review).where(
                        Review.owner_id == owner_id, Review.period_id.in_(period_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
    return {row.period_id: row for row in rows}


def _stale_sources(review: Review) -> dict[str, dict[str, Any]]:
    meta = dict(review.ai_meta or {})
    rollup = meta.get("rollup")
    if isinstance(rollup, dict):
        sources = rollup.get("sources")
        if isinstance(sources, dict):
            return cast(dict[str, dict[str, Any]], sources)
    return {}


async def rollup_plan(
    db: Database,
    parent_period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Compute assignment, coverage, gaps and staleness for a parent period."""
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    parent = await periods.get_period(db, parent_period_id, actor=acting, owner_id=target)
    assigned, incomplete = await _resolve_children(db, parent)
    existing_ids = [item["period_id"] for item in assigned if item["period_id"]]
    reviews_by_period = await _reviews_for(db, owner_id=target, period_ids=existing_ids)

    confirmed = 0
    existing_count = 0
    children_out: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for item in assigned:
        pid = item["period_id"]
        review = reviews_by_period.get(pid) if pid else None
        status = review.status if review is not None else "missing"
        if item["exists"]:
            existing_count += 1
        if review is not None and review.status == "confirmed":
            confirmed += 1
        child_out = {
            **item,
            "review_id": review.id if review else None,
            "review_status": status if item["exists"] else "missing",
            "review_updated_at": review.updated_at if review else None,
            "confirmed_at": review.confirmed_at if review else None,
        }
        children_out.append(child_out)
        if not item["exists"]:
            gaps.append(
                {
                    "key": item["key"],
                    "kind": item["kind"],
                    "reason": "missing_period",
                    "period_id": None,
                }
            )
        elif review is None:
            gaps.append(
                {
                    "key": item["key"],
                    "kind": item["kind"],
                    "reason": "missing_review",
                    "period_id": pid,
                }
            )
        elif review.status == "skipped":
            gaps.append(
                {
                    "key": item["key"],
                    "kind": item["kind"],
                    "reason": "skipped",
                    "period_id": pid,
                }
            )
        elif review.status != "confirmed":
            gaps.append(
                {
                    "key": item["key"],
                    "kind": item["kind"],
                    "reason": "unconfirmed",
                    "period_id": pid,
                }
            )

    denominator = existing_count
    ratio = (confirmed / denominator) if denominator else 0.0
    parent_review = await _review_for_period(db, target, parent.id)
    stale = False
    if parent_review is not None:
        sources = _stale_sources(parent_review)
        for _key, source in sources.items():
            current_review = reviews_by_period.get(str(source.get("period_id") or ""))
            if current_review is None or current_review.updated_at != source.get("updated_at"):
                stale = True
                break
            if current_review.status != source.get("status"):
                stale = True
                break

    return {
        "parent": periods.period_dict(parent),
        "children": children_out,
        "incomplete": incomplete,
        "expected_total": len(assigned),
        "existing_total": existing_count,
        "confirmed_total": confirmed,
        "coverage": {
            "confirmed": confirmed,
            "denominator": denominator,
            "ratio": ratio,
            "percent": round(ratio * 100, 1),
            "expected": len(assigned),
            "existing": existing_count,
        },
        "gaps": gaps,
        "stale": stale,
        "review": reviews.review_dict(parent_review) if parent_review is not None else None,
    }


async def _review_for_period(db: Database, owner_id: str, period_id: str) -> Review | None:
    async with db.session() as session:
        row = await session.scalar(
            select(Review).where(Review.owner_id == owner_id, Review.period_id == period_id)
        )
    return row


def _build_parent_draft(plan: dict[str, Any], evidence: list[Evidence]) -> dict[str, str]:
    confirmed_children = [
        child
        for child in plan["children"]
        if child.get("exists") and child.get("review_status") == "confirmed"
    ]
    input_lines: list[str] = []
    output_lines: list[str] = []
    did_lines: list[str] = []
    self_lines: list[str] = []
    next_lines: list[str] = []
    for child in confirmed_children:
        review = child.get("_review")
        if review is None:
            continue
        prefix = f"[{child['key']}]"
        if review.input_summary:
            input_lines.append(f"{prefix} {review.input_summary}")
        if review.output_text:
            output_lines.append(f"{prefix} {review.output_text}")
        if review.change_did:
            did_lines.append(f"{prefix} {review.change_did}")
        if review.change_self:
            self_lines.append(f"{prefix} {review.change_self}")
        if review.next_steps:
            next_lines.append(f"{prefix} {review.next_steps}")
    for ev in evidence:
        text = ev.text_snapshot.strip()
        if not text:
            continue
        if ev.role == "input":
            input_lines.append(f"- {text}")
        elif ev.role == "output":
            output_lines.append(f"- {text}")
        else:
            did_lines.append(f"- {text}")
    return {
        "input_summary": "\n".join(input_lines),
        "output_text": "\n".join(output_lines),
        "change_did": "\n".join(did_lines),
        "change_self": "\n".join(self_lines),
        "next_steps": "\n".join(next_lines),
    }


async def generate_rollup_draft(
    db: Database,
    parent_period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate/refresh the parent review draft from confirmed child reviews.

    AI output goes into empty human fields only and is recorded under
    ``ai_meta["ai_fields"]`` + ``ai_meta["rollup"]``.  If the parent review is
    already ``confirmed`` it is never modified automatically (the plan reports
    staleness instead).  Human-edited drafts keep their edited fields.
    """
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    parent = await periods.get_period(db, parent_period_id, actor=acting, owner_id=target)
    plan = await rollup_plan(db, parent.id, actor=acting, owner_id=target)

    parent_review = await _review_for_period(db, target, parent.id)
    if parent_review is None:
        created = await reviews.get_or_create_review(db, parent.id, actor=acting, owner_id=target)
        parent_review_id = str(created["id"])
    else:
        parent_review_id = parent_review.id

    current = await _review_for_period(db, target, parent.id)
    assert current is not None
    if current.status == "confirmed" and not force:
        return {
            "generated": False,
            "reason": "parent_confirmed",
            "stale": True,
            "review": reviews.review_dict(current),
            "plan": plan,
        }

    # Attach child reviews to plan entries (used to assemble draft text).
    child_review_ids = [child["review_id"] for child in plan["children"] if child.get("review_id")]
    child_reviews: dict[str, Review] = {}
    if child_review_ids:
        async with db.session() as session:
            rows = (
                (
                    await session.execute(
                        select(Review).where(
                            Review.owner_id == target, Review.id.in_(child_review_ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
        child_reviews = {row.id: row for row in rows}
    for child in plan["children"]:
        rid = child.get("review_id")
        child["_review"] = child_reviews.get(str(rid)) if rid else None

    evidence_rows: list[Evidence] = []
    if child_review_ids:
        async with db.session() as session:
            evidence_rows = list(
                (
                    await session.execute(
                        select(Evidence).where(
                            Evidence.owner_id == target,
                            Evidence.review_id.in_(child_review_ids),
                        )
                    )
                )
                .scalars()
                .all()
            )

    draft = _build_parent_draft(plan, evidence_rows)
    sources: dict[str, dict[str, Any]] = {}
    for child in plan["children"]:
        review = child.get("_review")
        if review is None:
            continue
        sources[child["key"]] = {
            "period_id": child["period_id"],
            "review_id": review.id,
            "status": review.status,
            "updated_at": review.updated_at,
            "confirmed_at": review.confirmed_at,
        }

    generated_at = now_iso()
    metadata: dict[str, Any] = {
        "rollup": {
            "generated_at": generated_at,
            "coverage": plan["coverage"],
            "gaps": plan["gaps"],
            "incomplete": plan["incomplete"],
            "sources": sources,
            "child_count": len(plan["children"]),
        }
    }
    updated = await reviews.apply_ai_draft(
        db,
        parent_review_id,
        generated=draft,
        source="rollup_rules",
        model=None,
        metadata=metadata,
        actor=acting,
        owner_id=target,
    )
    refreshed = await rollup_plan(db, parent.id, actor=acting, owner_id=target)
    return {
        "generated": True,
        "reason": "ok",
        "stale": refreshed["stale"],
        "review": updated,
        "plan": refreshed,
    }


async def regenerate_rollup(
    db: Database,
    parent_period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return await generate_rollup_draft(
        db, parent_period_id, actor=actor, owner_id=owner_id, force=False
    )


def month_week_slots(year: int, month: int) -> list[str]:
    """List ISO week keys touching a calendar month (helper for UI/tests)."""
    start, end = periods.month_bounds(year, month)
    return [label for label, _s, _e in _iter_weeks(start, end)]


__all__ = [
    "ROLLUP_CHILD_KIND",
    "generate_rollup_draft",
    "month_week_slots",
    "regenerate_rollup",
    "rollup_plan",
]
