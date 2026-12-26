"""Rollup planner: assignment resolution, coverage/gaps and parent drafts (P3A).

Rollup rules (ADR-003):

* Assignment comes from ``BoundaryDecision`` when present, otherwise the
  default (a cross-month ISO week belongs to the month containing the
  majority of its days).
  Decisions only affect assignment, never child period dates/data.
* A child belongs to exactly one parent (no 50/50 splitting).
* Coverage numerator = assigned children that have a saved static summary.
  Denominator = assigned children that actually exist as periods (missing
  slots are reported as gaps instead of silently inflating the denominator).
* ``skipped`` processes count in the denominator but never in the numerator.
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
from task_center.services import access, periods, review_philosophy, review_process, reviews
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import BoundaryDecision, Period, Review, ReviewProcess
from task_center.timeutil import now_iso
from task_center.weekutil import (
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
    resolved = periods.resolve_rollup_parent_key(child_kind, child_start, child_end, decision)
    if resolved is None:
        raise ValidationError(f"{child_kind} 无法归属到 {parent_kind}", code="invalid_rollup")
    return resolved


async def _resolve_children(
    db: Database, parent: Period
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (assigned_children, incomplete_children) for a parent period."""
    owner_id = parent.owner_id
    parent_start, parent_end = periods.container_bounds(parent.kind, parent.key, parent.config)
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

    for key, slot_start, slot_end in slots:
        child_period = by_key.get(key)
        if child_kind == "year":
            fully_contained = slot_start >= parent_start and slot_end <= parent_end
            if not fully_contained:
                incomplete.append(
                    {
                        "key": key,
                        "kind": child_kind,
                        "start_date": (
                            child_period.start_date
                            if child_period is not None and child_period.start_date
                            else slot_start.isoformat()
                        ),
                        "end_date": (
                            child_period.end_date
                            if child_period is not None and child_period.end_date
                            else slot_end.isoformat()
                        ),
                        "reason": "incomplete_coverage",
                        "period_id": child_period.id if child_period is not None else None,
                    }
                )
                continue
        decision = decisions.get(key) if child_kind != "year" else None
        if child_kind == "year":
            target_parent = parent.key
        else:
            target_parent = _assigned_parent_key(
                child_kind, slot_start, slot_end, decision, parent.kind
            )
        if target_parent != parent.key:
            continue
        if child_period is None:
            assigned.append(
                {
                    "key": key,
                    "kind": child_kind,
                    "start_date": slot_start.isoformat(),
                    "end_date": slot_end.isoformat(),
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
                    "start_date": child_period.start_date or "",
                    "end_date": child_period.end_date or "",
                    "period_id": child_period.id,
                    "exists": True,
                    "assignment": "decision" if decision else "default",
                    "decision": decision,
                }
            )
    assigned.sort(key=lambda item: (item["start_date"] or "", item["key"]))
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


async def _processes_for(
    db: Database, *, owner_id: str, period_ids: list[str]
) -> dict[str, ReviewProcess]:
    if not period_ids:
        return {}
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(ReviewProcess).where(
                        ReviewProcess.owner_id == owner_id,
                        ReviewProcess.period_id.in_(period_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
    return {row.period_id: row for row in rows}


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
    processes_by_period = await _processes_for(db, owner_id=target, period_ids=existing_ids)

    summarized = 0
    existing_count = 0
    children_out: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    for item in assigned:
        pid = item["period_id"]
        review = reviews_by_period.get(pid) if pid else None
        has_saved = review is not None and bool(str(review.markdown or "").strip())
        process = processes_by_period.get(pid) if pid else None
        skipped = bool(process is not None and process.skipped_at)
        if item["exists"]:
            existing_count += 1
        if has_saved:
            summarized += 1
        child_out = {
            **item,
            "review_id": review.id if has_saved and review is not None else None,
            "has_summary": has_saved,
            "summary_updated_at": review.updated_at if has_saved and review is not None else None,
            "summarized_at": review.updated_at if has_saved and review is not None else None,
            "skipped": skipped and not has_saved,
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
        elif not has_saved:
            gaps.append(
                {
                    "key": item["key"],
                    "kind": item["kind"],
                    "reason": "skipped" if skipped else "missing_review",
                    "period_id": pid,
                }
            )

    denominator = existing_count
    ratio = (summarized / denominator) if denominator else 0.0
    parent_review = await _review_for_period(db, target, parent.id)
    parent_has_summary = bool(
        parent_review is not None and str(parent_review.markdown or "").strip()
    )
    stale = False
    if parent_review is not None and parent_has_summary:
        sources = _stale_sources(parent_review)
        for _key, source in sources.items():
            summary_id = str(source.get("summary_id") or source.get("review_id") or "")
            current_review = next(
                (row for row in reviews_by_period.values() if row.id == summary_id), None
            )
            if current_review is None or current_review.updated_at != source.get("updated_at"):
                stale = True
                break

    return {
        "parent": periods.period_dict(parent),
        "children": children_out,
        "incomplete": incomplete,
        "expected_total": len(assigned),
        "existing_total": existing_count,
        "summary_total": summarized,
        "coverage": {
            "summarized": summarized,
            "denominator": denominator,
            "ratio": ratio,
            "percent": round(ratio * 100, 1),
            "expected": len(assigned),
            "existing": existing_count,
        },
        "gaps": gaps,
        "stale": stale,
        "review": reviews.review_dict(parent_review)
        if parent_review is not None and parent_has_summary
        else None,
    }


async def _review_for_period(db: Database, owner_id: str, period_id: str) -> Review | None:
    async with db.session() as session:
        row = await session.scalar(
            select(Review).where(Review.owner_id == owner_id, Review.period_id == period_id)
        )
    return row


def _rollup_sections(
    plan: dict[str, Any], child_reviews: dict[str, Review]
) -> list[dict[str, Any]]:
    philosophy = review_philosophy.default_philosophy()
    lines: list[str] = []
    sources: list[str] = []
    for child in plan["children"]:
        rid = child.get("review_id")
        review = child_reviews.get(str(rid)) if rid else None
        if review is None or not str(review.markdown or "").strip():
            continue
        lines.append(f"### {child['key']}\n\n{review.markdown.strip()}")
        sources.append(f"child_{child['kind']}_{child['key']}")
    body = "\n\n".join(lines).strip()
    sections: list[dict[str, Any]] = []
    for item in philosophy:
        title = item["title"]
        is_progress = any(keyword in title for keyword in ("进展", "成果", "输入", "产出", "输出"))
        content = body if is_progress else ""
        sections.append(
            {
                "title": title,
                "content": content,
                "sources": list(sources) if content else [],
            }
        )
    sections.append({"title": review_philosophy.EXTRA_SECTION_TITLE, "content": "", "sources": []})
    return sections


async def generate_rollup_draft(
    db: Database,
    parent_period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate/refresh a dynamic parent process draft from child summaries.

    Only child static summaries are aggregated.  The parent's static summary
    (if already saved) is never modified by rollup generation.
    """
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    parent = await periods.get_period(db, parent_period_id, actor=acting, owner_id=target)
    plan = await rollup_plan(db, parent.id, actor=acting, owner_id=target)
    parent_review = await _review_for_period(db, target, parent.id)
    if parent_review is not None and str(parent_review.markdown or "").strip() and not force:
        return {
            "generated": False,
            "reason": "summary_exists",
            "stale": plan["stale"],
            "review": reviews.review_dict(parent_review),
            "plan": plan,
        }
    child_review_ids = [
        str(child["review_id"])
        for child in plan["children"]
        if child.get("review_id") and child.get("has_summary")
    ]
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
    sources: dict[str, dict[str, Any]] = {}
    for child in plan["children"]:
        rid = child.get("review_id")
        review = child_reviews.get(str(rid)) if rid else None
        if review is None or not str(review.markdown or "").strip():
            continue
        sources[child["key"]] = {
            "period_id": child["period_id"],
            "summary_id": review.id,
            "review_id": review.id,
            "updated_at": review.updated_at,
        }
    generated_at = now_iso()
    rollup_meta: dict[str, Any] = {
        "generated_at": generated_at,
        "coverage": plan["coverage"],
        "gaps": plan["gaps"],
        "incomplete": plan["incomplete"],
        "sources": sources,
        "child_count": len(plan["children"]),
    }
    sections = _rollup_sections(plan, child_reviews)
    now = now_iso()
    state: dict[str, Any] = {
        "version": 1,
        "philosophy": review_philosophy.default_philosophy(),
        "messages": [],
        "draft": {
            "sections": sections,
            "gaps": [],
            "next_steps": [],
            "strengthen": [],
            "statements": [],
            "updated_at": now,
        },
        "supplements": [],
        "ended": False,
        "ended_at": None,
        "next_candidates": [],
        "created_candidates": {},
        "created_at": now,
        "updated_at": now,
        "rollup": rollup_meta,
        "prepared_by": "rollup_rules",
    }
    process, _created = await review_process.ensure_process(
        db, parent.id, state=state, actor=acting, owner_id=target
    )
    updated = await review_process.save_process_state(
        db, str(process["id"]), state, actor=acting, owner_id=target
    )
    refreshed = await rollup_plan(db, parent.id, actor=acting, owner_id=target)
    return {
        "generated": True,
        "reason": "ok",
        "stale": refreshed["stale"],
        "review": None,
        "process": updated,
        "state": updated["state"],
        "plan": refreshed,
        "coverage": plan["coverage"],
        "gaps": plan["gaps"],
        "incomplete": plan["incomplete"],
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
