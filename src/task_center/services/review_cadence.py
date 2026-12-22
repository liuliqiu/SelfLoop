"""Weekly review rhythm, preparation and catch-up helpers (P3B).

Rhythm model (ISO week Monday..Sunday, based on ADR-003 §2.4/§2.5):

* ``prepare_date`` = Sunday (period end date) — start preparing the review.
* ``due_date``     = Monday after the week — target completion ("周一前完成").
* ``grace_until``  = ``due_date + 3 days`` (Thursday) — +3 day grace window.
* Stages:
  - ``upcoming``: before Sunday (not due yet)
  - ``prepare``:  Sunday (preparation day)
  - ``due``:      Monday (target day)
  - ``grace``:    Tuesday..Thursday (+3 day grace window)
  - ``overdue``:  after Thursday (catch-up mode)

Skipped reviews carry no penalty and no red dot; the next week proceeds
normally.  ``prepare_week_review`` creates/prepares a draft with a rule-based
evidence summary (no AI); P4B later adds AI drafts without blocking this flow.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import select

from task_center.errors import ValidationError
from task_center.services import access, captures, periods, reviews
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import Capture
from task_center.timeutil import now_iso
from task_center.weekutil import (
    parse_date,
    parse_week_label,
    week_end,
    week_label,
    week_start,
)

RHYTHM_STAGES = ("upcoming", "prepare", "due", "grace", "overdue")
RHYTHM_LABELS = {
    "upcoming": "未到预备",
    "prepare": "周日预备",
    "due": "周一截止",
    "grace": "宽限期内",
    "overdue": "已逾期",
}
REVIEW_STATUS_LABELS = {
    "missing": "未准备",
    "draft": "草稿",
    "confirmed": "已确认",
    "skipped": "已跳过",
}
GRACE_DAYS = 3
# Ordered parents from largest to smallest for ensure chain.
_KIND_ORDER = ("multi_year", "year", "quarter", "month", "week")


def week_rhythm(week_key: str, today: date) -> dict[str, Any]:
    """Compute the rhythm/cadence status for an ISO week at ``today``."""
    try:
        start = parse_week_label(week_key)
    except ValueError as exc:
        raise ValidationError(str(exc), code="invalid_period") from exc
    end = week_end(start)
    prepare_date = end
    due_date = end + timedelta(days=1)
    grace_until = due_date + timedelta(days=GRACE_DAYS)
    if today < prepare_date:
        stage = "upcoming"
    elif today == prepare_date:
        stage = "prepare"
    elif today == due_date:
        stage = "due"
    elif today <= grace_until:
        stage = "grace"
    else:
        stage = "overdue"
    return {
        "week": week_label(start),
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "prepare_date": prepare_date.isoformat(),
        "due_date": due_date.isoformat(),
        "grace_until": grace_until.isoformat(),
        "stage": stage,
        "label": RHYTHM_LABELS[stage],
        "needs_attention": stage in ("due", "grace", "overdue"),
        "is_overdue": stage == "overdue",
        "days_until_due": (due_date - today).days,
        "days_until_grace_end": (grace_until - today).days,
    }


def review_status_label(status: str | None) -> str:
    return REVIEW_STATUS_LABELS.get(status or "missing", REVIEW_STATUS_LABELS["missing"])


def _multi_year_length_from_key(key: str) -> tuple[int, int] | None:
    parts = key.strip().split("-")
    if len(parts) != 2 or not all(part.isdigit() and len(part) == 4 for part in parts):
        return None
    start_year, end_year = int(parts[0]), int(parts[1])
    length = end_year - start_year + 1
    if length not in periods.MULTI_YEAR_LENGTHS:
        return None
    return start_year, length


def _chain_specs(kind: str, key: str) -> list[tuple[str, str]]:
    if kind == "multi_year":
        return [("multi_year", key.strip())]
    if kind not in periods.PERIOD_KINDS:
        raise ValidationError(f"无效周期类型: {kind!r}", code="invalid_period")
    start, _end = periods.key_bounds(kind, key)
    specs: list[tuple[str, str]] = []
    if kind == "week":
        specs.append(("week", key.strip()))
    if kind in ("week", "month"):
        specs.append(("month", periods.month_key(start)))
    if kind in ("week", "month", "quarter"):
        specs.append(("quarter", periods.quarter_key(start)))
    specs.append(("year", periods.year_key(start)))
    order = {name: index for index, name in enumerate(_KIND_ORDER)}
    return sorted(specs, key=lambda item: order[item[0]])


async def ensure_period_chain(
    db: Database,
    kind: str,
    key: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    """Idempotently ensure a period and its derived parent chain (own space)."""
    specs = _chain_specs(kind, key)
    created: list[dict[str, Any]] = []
    for spec_kind, spec_key in specs:
        if spec_kind == "multi_year":
            derived = _multi_year_length_from_key(spec_key)
            if derived is None:
                raise ValidationError(f"无效多年块 key: {spec_key!r}", code="invalid_period")
            start_year, length = derived
            period = await periods.ensure_period(
                db,
                "multi_year",
                spec_key,
                actor=actor,
                owner_id=owner_id,
                length=length,
                start_year=start_year,
            )
        else:
            period = await periods.ensure_period(
                db, spec_kind, spec_key, actor=actor, owner_id=owner_id
            )
        created.append(period)
    return created


async def _captures_for_week(
    db: Database, *, owner_id: str, period_id: str, start: date, end: date
) -> list[Capture]:
    async with db.session() as session:
        rows = (
            (
                await session.execute(
                    select(Capture)
                    .where(Capture.owner_id == owner_id)
                    .order_by(Capture.occurred_at.asc(), Capture.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
    matched: list[Capture] = []
    for row in rows:
        meta_period = str((row.meta or {}).get("period_id") or "")
        if meta_period == period_id:
            matched.append(row)
            continue
        stamp = (row.occurred_at or "")[:10]
        if stamp:
            try:
                day = parse_date(stamp)
            except ValueError:
                day = None
            if day is not None and start <= day <= end and row.source != "other":
                matched.append(row)
    return matched


def _rules_evidence_summary(
    captures_rows: list[Capture], plan_items: list[dict[str, Any]]
) -> dict[str, str]:
    input_lines: list[str] = []
    for row in captures_rows:
        title = (row.title or "").strip()
        body = (row.body or "").strip()
        if title and body:
            input_lines.append(f"- {title}：{body[:120]}")
        elif title or body or row.link:
            input_lines.append(f"- {title or body[:120] or row.link}")
    next_lines: list[str] = []
    for item in plan_items:
        status = str(item.get("status") or "open")
        if status == "done":
            continue
        marker = {"open": "待办", "partial": "部分完成", "dropped": "已放弃"}.get(status, status)
        next_lines.append(f"- [{marker}] {item.get('title', '')}")
    generated: dict[str, str] = {}
    if input_lines:
        generated["input_summary"] = "\n".join(input_lines)
    if next_lines:
        generated["next_steps"] = "\n".join(next_lines)
    return generated


async def prepare_week_review(
    db: Database,
    week_key: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Create/prepare a review draft for one ISO week without AI.

    Existing confirmed/skipped reviews are left untouched.  Rule-based evidence
    summary is recorded through ``reviews.apply_ai_draft`` so human edits are
    never overwritten.
    """
    day = today or date.today()
    start = parse_week_label(week_key)
    label = week_label(start)
    chain = await ensure_period_chain(db, "week", label, actor=actor, owner_id=owner_id)
    week_period = next(
        (item for item in chain if item["kind"] == "week" and item["key"] == label), None
    )
    if week_period is None:  # pragma: no cover - defensive
        week_period = await periods.ensure_period(db, "week", label, actor=actor, owner_id=owner_id)
    period_id = str(week_period["id"])
    target_owner = str(week_period["owner_id"])
    existing = await reviews.get_review_for_period(db, period_id, actor=actor, owner_id=owner_id)
    rhythm = week_rhythm(label, day)
    if existing is not None and existing["status"] in ("confirmed", "skipped"):
        return {
            "week": label,
            "period": week_period,
            "review": existing,
            "rhythm": rhythm,
            "action": "unchanged",
            "evidence_summary": "",
        }

    # Ensure write permission on the target space before preparing a draft.
    acting = await access.resolve_actor(db, actor)
    await access.assert_can_write(db, acting, target_owner)

    review = await reviews.get_or_create_review(db, period_id, actor=actor, owner_id=owner_id)
    capture_rows = await _captures_for_week(
        db,
        owner_id=target_owner,
        period_id=period_id,
        start=start,
        end=week_end(start),
    )
    plan_items = await captures.list_plan_items(
        db, actor=actor, owner_id=owner_id, period_id=period_id
    )
    generated = _rules_evidence_summary(capture_rows, plan_items)
    metadata: dict[str, Any] = {
        "prepared_by": "rules",
        "prepared_at": now_iso(),
        "rhythm_stage": rhythm["stage"],
        "ai_pending": "P4",
    }
    updated = await reviews.apply_ai_draft(
        db,
        str(review["id"]),
        generated=generated,
        source="rules_prepare",
        model=None,
        metadata=metadata,
        actor=actor,
        owner_id=owner_id,
    )
    return {
        "week": label,
        "period": week_period,
        "review": updated,
        "rhythm": rhythm,
        "action": "prepared" if existing is None else "updated",
        "evidence_summary": generated.get("input_summary", ""),
    }


async def prepare_weeks(
    db: Database,
    week_keys: list[str],
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for raw in week_keys:
        key = week_label(parse_week_label(raw))
        results.append(
            await prepare_week_review(db, key, actor=actor, owner_id=owner_id, today=today)
        )
    return results


async def week_catchup_entries(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    today: date | None = None,
    weeks: int = 6,
) -> list[dict[str, Any]]:
    """List due/missed weeks for the catch-up page (most recent last)."""
    day = today or date.today()
    count = max(1, min(weeks, 26))
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    current_start = week_start(day)
    entries: list[dict[str, Any]] = []
    for offset in range(count - 1, -1, -1):
        start = current_start - timedelta(weeks=offset)
        key = week_label(start)
        rhythm = week_rhythm(key, day)
        period = await periods.get_period_by_key(db, "week", key, actor=actor, owner_id=target)
        review: dict[str, Any] | None = None
        if period is not None:
            review = await reviews.get_review_for_period(
                db, period.id, actor=actor, owner_id=target
            )
        if rhythm["stage"] == "upcoming" and review is None:
            continue
        status = str(review["status"]) if review is not None else "missing"
        entries.append(
            {
                "week": key,
                "period_id": period.id if period is not None else None,
                "review_id": review["id"] if review is not None else None,
                "status": status,
                "status_label": review_status_label(status),
                "rhythm": rhythm,
                "needs_action": status in ("missing", "draft"),
                "review": review,
            }
        )
    return entries


async def confirm_weeks(
    db: Database,
    week_keys: list[str],
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Prepare (when needed) and confirm multiple weeks in one call."""
    day = today or date.today()
    results: list[dict[str, Any]] = []
    for raw in week_keys:
        label = week_label(parse_week_label(raw))
        prepared = await prepare_week_review(db, label, actor=actor, owner_id=owner_id, today=day)
        review = prepared["review"]
        if review["status"] != "confirmed":
            review = await reviews.confirm_review(
                db, str(review["id"]), actor=actor, owner_id=owner_id
            )
        results.append(
            {
                "week": label,
                "review": review,
                "rhythm": prepared["rhythm"],
                "action": "confirmed",
            }
        )
    return results


async def skip_weeks(
    db: Database,
    week_keys: list[str],
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Explicitly skip multiple weeks (no penalty, no red dot)."""
    day = today or date.today()
    results: list[dict[str, Any]] = []
    for raw in week_keys:
        label = week_label(parse_week_label(raw))
        period = await periods.ensure_period(db, "week", label, actor=actor, owner_id=owner_id)
        review = await reviews.get_or_create_review(
            db, str(period["id"]), actor=actor, owner_id=owner_id
        )
        if review["status"] != "skipped":
            review = await reviews.skip_review(
                db, str(review["id"]), actor=actor, owner_id=owner_id
            )
        results.append(
            {
                "week": label,
                "review": review,
                "rhythm": week_rhythm(label, day),
                "action": "skipped",
            }
        )
    return results


def recent_week_keys(today: date, weeks: int) -> list[str]:
    """Return the last ``weeks`` ISO week labels ending at ``today``'s week."""
    count = max(1, min(weeks, 52))
    start = week_start(today)
    return [week_label(start - timedelta(weeks=offset)) for offset in range(count - 1, -1, -1)]


__all__ = [
    "REVIEW_STATUS_LABELS",
    "RHYTHM_LABELS",
    "RHYTHM_STAGES",
    "confirm_weeks",
    "ensure_period_chain",
    "prepare_week_review",
    "prepare_weeks",
    "recent_week_keys",
    "review_status_label",
    "skip_weeks",
    "week_catchup_entries",
    "week_rhythm",
]
