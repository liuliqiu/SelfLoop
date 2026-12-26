"""Period domain: week / month / quarter / year / multi_year containers.

A ``Period`` is the aggregate root/time slot for a review.  Keys are canonical
strings:

* ``week``       -> ``2026-W51`` (ISO week, Monday..Sunday)
* ``month``      -> ``2026-12``
* ``quarter``    -> ``2026-Q4``
* ``year``       -> ``2026``
* ``multi_year`` -> ``2026-2030`` (spanning start year..end year inclusive)

``multi_year`` blocks are user created with a length of 3/4/5 years and an
anchor date (defaults to January 1st of the anchor year).  The anchor/length
live in ``periods.config`` (``{"length": n, "anchor_date": iso}``).

Boundary decisions (``boundary_decisions``) only affect rollup assignment; they
never change a child period's dates or content.  The default assignment of a
cross-month ISO week is the month containing the majority of its days;
``prev`` forces the month containing Monday and ``next`` the month containing
Sunday.  ``parent_kind/parent_key/parent_id`` on a child period are derived
fields kept in sync with the resolved assignment.  Parent period
``start_date/end_date`` are rollup spans derived from existing assigned direct
children (empty when there are no existing children); natural calendar bounds
live only in ``container_bounds``.
"""

from __future__ import annotations

import calendar
import secrets
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import BoundaryDecision, Period, PlanItem, Review, ReviewProcess
from task_center.timeutil import now_iso
from task_center.weekutil import majority_month, parse_date, parse_week_label, week_end, week_label

PERIOD_KINDS = ("week", "month", "quarter", "year", "multi_year")
STATUSES = ("open", "closed", "archived")
# child kind -> parent kind
PARENT_KIND = {
    "week": "month",
    "month": "quarter",
    "quarter": "year",
    "year": "multi_year",
}
CHILD_KIND = {value: key for key, value in PARENT_KIND.items()}
DECISIONS = ("prev", "next")
MULTI_YEAR_LENGTHS = (3, 4, 5)


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _shift_months(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return total // 12, total % 12 + 1


def month_bounds(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), _month_end(year, month)


def quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    if quarter not in (1, 2, 3, 4):
        raise ValidationError("季度必须为 1..4", code="invalid_period")
    start_month = (quarter - 1) * 3 + 1
    end_year, end_month = _shift_months(year, start_month, 2)
    return date(year, start_month, 1), _month_end(end_year, end_month)


def month_key(value: date) -> str:
    return f"{value.year}-{value.month:02d}"


def quarter_key(value: date) -> str:
    return f"{value.year}-Q{(value.month - 1) // 3 + 1}"


def year_key(value: date) -> str:
    return f"{value.year}"


def key_for_date(kind: str, value: date) -> str:
    if kind == "week":
        return week_label(value)
    if kind == "month":
        return month_key(value)
    if kind == "quarter":
        return quarter_key(value)
    if kind == "year":
        return year_key(value)
    raise ValidationError(
        f"{kind} 周期不能按日期自动生成 key，请显式提供 key/length/anchor",
        code="invalid_period",
    )


def key_bounds(kind: str, key: str) -> tuple[date, date]:
    """Return ``(start_date, end_date)`` for a canonical key."""
    text = key.strip()
    try:
        if kind == "week":
            start = parse_week_label(text)
            return start, week_end(start)
        if kind == "month":
            year_text, month_text = text.split("-")
            start, end = month_bounds(int(year_text), int(month_text))
            return start, end
        if kind == "quarter":
            year_text, quarter_text = text.split("-Q")
            return quarter_bounds(int(year_text), int(quarter_text))
        if kind == "year":
            if len(text) != 4 or not text.isdigit():
                raise ValueError
            year = int(text)
            return date(year, 1, 1), date(year, 12, 31)
    except (ValueError, IndexError) as exc:
        raise ValidationError(f"无效周期 key: {kind} {key!r}", code="invalid_period") from exc
    raise ValidationError(f"无效周期类型: {kind!r}", code="invalid_period")


def multi_year_key(start: date, end: date) -> str:
    return f"{start.year}-{end.year}"


def multi_year_bounds(anchor: date, length: int) -> tuple[date, date]:
    if length not in MULTI_YEAR_LENGTHS:
        raise ValidationError("多年块长度必须为 3、4 或 5 年", code="invalid_period")
    end = date(anchor.year + length, anchor.month, anchor.day) - timedelta(days=1)
    return anchor, end


def container_bounds(
    kind: str, key: str, config: dict[str, Any] | None = None
) -> tuple[date, date]:
    """Natural calendar bounds of a period *container* (not rollup span).

    For ``week``/``month``/``quarter``/``year`` this is the canonical calendar
    boundary of the key.  For ``multi_year`` it comes from the block config
    (``length`` + ``anchor_date``), falling back to the key years.  Container
    bounds are used for slot enumeration / date lookup / containment checks;
    the stored ``periods.start_date/end_date`` for parent kinds are rollup
    spans derived from existing assigned children.
    """
    if kind != "multi_year":
        return key_bounds(kind, key)
    cfg = dict(config or {})
    text = key.strip()
    try:
        parts = text.split("-")
        if (
            len(parts) != 2 or not all(part.isdigit() and len(part) == 4 for part in parts)
        ) and not cfg.get("anchor_date"):
            raise ValueError
        anchor_raw = cfg.get("anchor_date")
        anchor = parse_date(str(anchor_raw)) if anchor_raw else date(int(parts[0]), 1, 1)
        raw_length = cfg.get("length")
        if raw_length is not None:
            length = int(raw_length)
        elif not anchor_raw:
            length = int(parts[1]) - int(parts[0]) + 1
        else:
            length = 5
        return multi_year_bounds(anchor, length)
    except (ValueError, TypeError) as exc:
        raise ValidationError(f"无效多年块配置: {key!r}", code="invalid_period") from exc


def default_parent_key(kind: str, start: date, end: date) -> tuple[str, str] | None:
    """Default (parent_kind, parent_key) for a child period.

    A cross-month ISO week defaults to the month containing the majority of
    its days (matching the legacy planner rule), e.g. 2026-W49 (2026-11-30 ..
    2026-12-06) belongs to 2026-12 by default.
    """
    parent_kind = PARENT_KIND.get(kind)
    if parent_kind is None:
        return None
    if kind == "week":
        year, month = majority_month(start, end)
        return parent_kind, f"{year}-{month:02d}"
    if parent_kind == "quarter":
        return parent_kind, quarter_key(start)
    if parent_kind == "year":
        return parent_kind, year_key(start)
    return None


def decision_parent_key(kind: str, start: date, end: date, decision: str) -> str:
    """Parent key for an explicit ``prev`` / ``next`` decision.

    * ``week -> month``: ``prev`` = month containing Monday, ``next`` = month
      containing Sunday (only differs when the ISO week straddles a month).
    * ``month -> quarter``: ``prev`` = previous quarter (day before start),
      ``next`` = next quarter (day after end).
    * ``quarter -> year``: ``prev`` = previous year, ``next`` = next year.
    """
    if decision not in DECISIONS:
        raise ValidationError("decision 必须为 prev 或 next", code="invalid_boundary_decision")
    if kind == "week":
        anchor = start if decision == "prev" else end
        return month_key(anchor)
    if kind == "month":
        anchor = start - timedelta(days=1) if decision == "prev" else end + timedelta(days=1)
        return quarter_key(anchor)
    if kind == "quarter":
        if decision == "prev":
            return year_key(date(start.year - 1, 1, 1))
        return year_key(date(end.year + 1, 1, 1))
    raise ValidationError(f"{kind} 不支持 prev/next 边界决定", code="invalid_boundary_decision")


def period_dict(period: Period) -> dict[str, Any]:
    return {
        "id": period.id,
        "owner_id": period.owner_id,
        "actor_id": period.actor_id,
        "kind": period.kind,
        "key": period.key,
        "start_date": period.start_date,
        "end_date": period.end_date,
        "parent_kind": period.parent_kind,
        "parent_key": period.parent_key,
        "parent_id": period.parent_id,
        "status": period.status,
        "config": dict(period.config or {}),
        "created_at": period.created_at,
        "updated_at": period.updated_at,
    }


def boundary_decision_dict(row: BoundaryDecision) -> dict[str, Any]:
    return {
        "id": row.id,
        "owner_id": row.owner_id,
        "actor_id": row.actor_id,
        "child_kind": row.child_kind,
        "child_key": row.child_key,
        "parent_kind": row.parent_kind,
        "parent_key": row.parent_key,
        "decision": row.decision,
        "decided_by": row.decided_by,
        "decided_at": row.decided_at,
        "note": row.note,
        "history": list(row.history or []),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


async def _owner_for_read(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    return acting, target


async def _owner_for_write(
    db: Database, actor: AuthUser | None, owner_id: str | None
) -> tuple[AuthUser, str]:
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_write(db, acting, target)
    return acting, target


def _resolve_multi_year_input(
    *,
    key: str | None,
    length: int | None,
    start_year: int | None,
    anchor_date: str | None,
    config: dict[str, Any] | None,
) -> tuple[date, date, int, dict[str, Any]]:
    cfg = dict(config or {})
    raw_length = length if length is not None else cfg.get("length")
    chosen_length = int(raw_length) if raw_length is not None else 5
    if chosen_length not in MULTI_YEAR_LENGTHS:
        raise ValidationError("多年块长度必须为 3、4 或 5 年", code="invalid_period")
    anchor: date | None = None
    if anchor_date:
        try:
            anchor = parse_date(anchor_date)
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_period") from exc
    elif start_year is not None:
        anchor = date(int(start_year), 1, 1)
    elif cfg.get("anchor_date"):
        anchor = parse_date(str(cfg["anchor_date"]))
    elif key:
        first = key.split("-")[0]
        if first.isdigit():
            anchor = date(int(first), 1, 1)
    if anchor is None:
        raise ValidationError("多年块需要 anchor_date 或 start_year", code="invalid_period")
    start, end = multi_year_bounds(anchor, chosen_length)
    cfg.update({"length": chosen_length, "anchor_date": anchor.isoformat()})
    return start, end, chosen_length, cfg


_SPAN_CHILD_KIND = {
    "month": "week",
    "quarter": "month",
    "year": "quarter",
    "multi_year": "year",
}
_SPAN_ORDER = ("month", "quarter", "year", "multi_year")


async def _recompute_spans_in_session(session: Any, *, owner_id: str) -> None:
    """Recompute derived parent links and rollup spans for one owner.

    * ``week`` span is always its ISO Monday..Sunday.
    * ``month``/``quarter``/``year``/``multi_year`` spans are derived from the
      existing direct children assigned to them: ``min(child.start_date)`` ..
      ``max(child.end_date)``.  No child with dates -> empty span (``""``).
    * Derived parent pointers are kept in sync with decision/default rules.
    """
    rows = (
        (await session.execute(select(Period).where(Period.owner_id == owner_id))).scalars().all()
    )
    if not rows:
        return
    decision_rows = (
        (
            await session.execute(
                select(BoundaryDecision).where(BoundaryDecision.owner_id == owner_id)
            )
        )
        .scalars()
        .all()
    )
    decisions = {(row.child_kind, row.child_key): row.decision for row in decision_rows}
    by_key = {(row.kind, row.key): row for row in rows}
    resolved: dict[tuple[str, str], tuple[str | None, str | None, str | None]] = {}
    blocks = sorted(
        (row for row in rows if row.kind == "multi_year" and row.status != "archived"),
        key=lambda row: row.key,
    )
    for row in rows:
        if row.kind in ("week", "month", "quarter"):
            start, end = key_bounds(row.kind, row.key)
            parent_kind = PARENT_KIND.get(row.kind)
            parent_key = resolve_rollup_parent_key(
                row.kind, start, end, decisions.get((row.kind, row.key))
            )
            parent_row = (
                by_key.get((parent_kind, parent_key)) if parent_kind and parent_key else None
            )
            resolved[(row.kind, row.key)] = (
                parent_kind if parent_key else None,
                parent_key,
                parent_row.id if parent_row is not None else None,
            )
        elif row.kind == "year":
            year_start, year_end = key_bounds("year", row.key)
            chosen: Period | None = None
            for block in blocks:
                try:
                    block_start, block_end = container_bounds("multi_year", block.key, block.config)
                except ValidationError:
                    continue
                if block_start <= year_start and block_end >= year_end:
                    chosen = block
                    break
            resolved[(row.kind, row.key)] = (
                ("multi_year", chosen.key, chosen.id) if chosen is not None else (None, None, None)
            )
        else:
            resolved[(row.kind, row.key)] = (None, None, None)

    for row in rows:
        if row.kind == "week":
            try:
                start, end = key_bounds("week", row.key)
            except ValidationError:
                continue
            row.start_date = start.isoformat()
            row.end_date = end.isoformat()

    for parent_kind in _SPAN_ORDER:
        child_kind = _SPAN_CHILD_KIND[parent_kind]
        children_by_parent: dict[str, list[Period]] = {}
        for row in rows:
            if row.kind != child_kind:
                continue
            parent_tuple = resolved.get((row.kind, row.key), (None, None, None))
            if parent_tuple[0] == parent_kind and parent_tuple[1]:
                children_by_parent.setdefault(parent_tuple[1], []).append(row)
        for row in rows:
            if row.kind != parent_kind:
                continue
            children = children_by_parent.get(row.key, [])
            starts = [child.start_date for child in children if child.start_date]
            ends = [child.end_date for child in children if child.end_date]
            row.start_date = min(starts) if starts else ""
            row.end_date = max(ends) if ends else ""

    for row in rows:
        parent_kind, parent_key, parent_id = resolved.get((row.kind, row.key), (None, None, None))
        if (
            row.parent_kind != parent_kind
            or row.parent_key != parent_key
            or row.parent_id != parent_id
        ):
            row.parent_kind = parent_kind
            row.parent_key = parent_key
            row.parent_id = parent_id


async def recompute_period_spans(db: Database, *, owner_id: str) -> None:
    """Public helper to recompute all derived spans/parent links for an owner."""
    async with db.write_lock, db.session() as session:
        await _recompute_spans_in_session(session, owner_id=owner_id)
        await session.commit()


async def ensure_period(
    db: Database,
    kind: str,
    key: str | None = None,
    *,
    date_value: str | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    length: int | None = None,
    start_year: int | None = None,
    anchor_date: str | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Idempotently create/return a period for ``kind`` and key or date."""
    if kind not in PERIOD_KINDS:
        raise ValidationError(f"无效周期类型: {kind!r}", code="invalid_period")
    acting, target = await _owner_for_write(db, actor, owner_id)
    cfg = dict(config or {})
    if kind == "multi_year":
        start, end, _chosen_length, my_cfg = _resolve_multi_year_input(
            key=key,
            length=length,
            start_year=start_year,
            anchor_date=anchor_date,
            config=cfg,
        )
        canonical_key = key.strip() if key else multi_year_key(start, end)
        cfg = my_cfg
    else:
        if key is None:
            if date_value is None:
                raise ValidationError("需要 key 或 date", code="invalid_period")
            try:
                parsed_date = parse_date(date_value)
            except ValueError as exc:
                raise ValidationError(str(exc), code="invalid_period") from exc
            key = key_for_date(kind, parsed_date)
        start, end = key_bounds(kind, key)
        canonical_key = key.strip()

    async with db.write_lock, db.session() as session:
        existing = await session.scalar(
            select(Period).where(
                Period.owner_id == target,
                Period.kind == kind,
                Period.key == canonical_key,
            )
        )
        if existing is not None:
            await _recompute_spans_in_session(session, owner_id=target)
            await session.commit()
            return period_dict(existing)
        parent = default_parent_key(kind, start, end)
        parent_kind = parent[0] if parent else None
        parent_key = parent[1] if parent else None
        if parent_kind is not None and kind in ("week", "month", "quarter"):
            decision_row = await session.scalar(
                select(BoundaryDecision).where(
                    BoundaryDecision.owner_id == target,
                    BoundaryDecision.child_kind == kind,
                    BoundaryDecision.child_key == canonical_key,
                    BoundaryDecision.parent_kind == parent_kind,
                )
            )
            if decision_row is not None:
                parent_key = resolve_rollup_parent_key(kind, start, end, decision_row.decision)
        parent_id: str | None = None
        if parent_kind and parent_key:
            parent_row = await session.scalar(
                select(Period).where(
                    Period.owner_id == target,
                    Period.kind == parent_kind,
                    Period.key == parent_key,
                )
            )
            if parent_row is not None:
                parent_id = parent_row.id
        elif kind == "year":
            # Attach to an existing multi_year block when fully contained.
            blocks = (
                await session.execute(
                    select(Period).where(
                        Period.owner_id == target,
                        Period.kind == "multi_year",
                        Period.status != "archived",
                    )
                )
            ).scalars()
            for block in blocks:
                try:
                    block_start, block_end = container_bounds("multi_year", block.key, block.config)
                except ValidationError:
                    continue
                if block_start <= start and block_end >= end:
                    parent_kind, parent_key, parent_id = block.kind, block.key, block.id
                    break
        now = now_iso()
        initial_start = start.isoformat() if kind == "week" else ""
        initial_end = end.isoformat() if kind == "week" else ""
        period = Period(
            id=f"per_{secrets.token_hex(8)}",
            owner_id=target,
            actor_id=acting.id,
            kind=kind,
            key=canonical_key,
            start_date=initial_start,
            end_date=initial_end,
            parent_kind=parent_kind,
            parent_key=parent_key,
            parent_id=parent_id,
            status="open",
            config=cfg,
            created_at=now,
            updated_at=now,
        )
        session.add(period)
        await session.flush()
        await _recompute_spans_in_session(session, owner_id=target)
        try:
            await session.commit()
        except IntegrityError as exc:  # pragma: no cover - race fallback
            await session.rollback()
            existing = await session.scalar(
                select(Period).where(
                    Period.owner_id == target,
                    Period.kind == kind,
                    Period.key == canonical_key,
                )
            )
            if existing is None:
                raise ConflictError("周期已存在", code="period_conflict") from exc
            return period_dict(existing)
        return period_dict(period)


async def get_period(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> Period:
    _acting, target = await _owner_for_read(db, actor, owner_id)
    async with db.session() as session:
        period = await session.get(Period, period_id)
    if period is None or period.owner_id != target:
        raise NotFoundError("周期不存在", code="period_not_found")
    return period


async def get_period_by_key(
    db: Database,
    kind: str,
    key: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> Period | None:
    _acting, target = await _owner_for_read(db, actor, owner_id)
    async with db.session() as session:
        row = await session.scalar(
            select(Period).where(Period.owner_id == target, Period.kind == kind, Period.key == key)
        )
    return row


async def list_periods(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    date_value: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
) -> list[dict[str, Any]]:
    """List periods filtered by kind/status/date container containment/range.

    Date filters use natural *container* bounds (so an empty parent span is
    still locatable by date; e.g. a ``multi_year`` block with no year children
    can be found by an anchor date).  Returned ``start_date/end_date`` are the
    derived rollup spans.
    """
    _acting, target = await _owner_for_read(db, actor, owner_id)
    if kind is not None and kind not in PERIOD_KINDS:
        raise ValidationError(f"无效周期类型: {kind!r}", code="invalid_period")
    statement = select(Period).where(Period.owner_id == target)
    if kind:
        statement = statement.where(Period.kind == kind)
    if status:
        if status not in STATUSES:
            raise ValidationError(f"无效状态: {status!r}", code="invalid_period")
        statement = statement.where(Period.status == status)
    parsed_date: date | None = None
    if date_value:
        try:
            parsed_date = parse_date(date_value)
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_period") from exc
    parsed_range_start: date | None = None
    if range_start:
        try:
            parsed_range_start = parse_date(range_start)
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_period") from exc
    parsed_range_end: date | None = None
    if range_end:
        try:
            parsed_range_end = parse_date(range_end)
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_period") from exc
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            c_start, c_end = container_bounds(row.kind, row.key, row.config)
        except ValidationError:
            continue
        if parsed_date is not None and not (c_start <= parsed_date <= c_end):
            continue
        if parsed_range_start is not None and c_end < parsed_range_start:
            continue
        if parsed_range_end is not None and c_start > parsed_range_end:
            continue
        result.append(period_dict(row))
    result.sort(key=lambda item: (item["start_date"] or "", item["kind"], item["key"]))
    return result


async def set_period_status(
    db: Database,
    period_id: str,
    status: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    if status not in STATUSES:
        raise ValidationError(f"无效状态: {status!r}", code="invalid_period")
    acting, target = await _owner_for_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        period = await session.get(Period, period_id)
        if period is None or period.owner_id != target:
            raise NotFoundError("周期不存在", code="period_not_found")
        period.status = status
        period.actor_id = acting.id
        period.updated_at = now_iso()
        await session.commit()
        return period_dict(period)


async def close_period(
    db: Database, period_id: str, *, actor: AuthUser | None = None, owner_id: str | None = None
) -> dict[str, Any]:
    return await set_period_status(db, period_id, "closed", actor=actor, owner_id=owner_id)


async def archive_period(
    db: Database, period_id: str, *, actor: AuthUser | None = None, owner_id: str | None = None
) -> dict[str, Any]:
    return await set_period_status(db, period_id, "archived", actor=actor, owner_id=owner_id)


async def delete_multi_year_period(
    db: Database, period_id: str, *, actor: AuthUser | None = None, owner_id: str | None = None
) -> dict[str, Any]:
    """Delete an empty multi_year block (own space only).

    Refuses to delete blocks that already carry review/rollup data (a Review on
    the block or plan items linked to it) so user data is never silently lost.
    Child periods that referenced the block are detached and boundary decisions
    pointing at the block are cleaned up.
    """
    _acting, target = await _owner_for_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        period = await session.get(Period, period_id)
        if period is None or period.owner_id != target:
            raise NotFoundError("周期不存在", code="period_not_found")
        if period.kind != "multi_year":
            raise ValidationError("仅支持删除多年块周期", code="invalid_period")
        review_exists = await session.scalar(
            select(Review.id)
            .where(Review.owner_id == target, Review.period_id == period_id)
            .limit(1)
        )
        process_exists = await session.scalar(
            select(ReviewProcess.id)
            .where(ReviewProcess.owner_id == target, ReviewProcess.period_id == period_id)
            .limit(1)
        )
        plan_exists = await session.scalar(
            select(PlanItem.id)
            .where(PlanItem.owner_id == target, PlanItem.period_id == period_id)
            .limit(1)
        )
        if review_exists is not None or process_exists is not None or plan_exists is not None:
            raise ConflictError(
                "该多年块已有复盘/上卷数据，无法删除；请先清理相关复盘。",
                code="period_has_data",
            )
        now = now_iso()
        children = (
            await session.execute(
                select(Period).where(Period.owner_id == target, Period.parent_id == period_id)
            )
        ).scalars()
        for child in children:
            child.parent_kind = None
            child.parent_key = None
            child.parent_id = None
            child.updated_at = now
        decisions = (
            await session.execute(
                select(BoundaryDecision).where(
                    BoundaryDecision.owner_id == target,
                    BoundaryDecision.parent_kind == "multi_year",
                    BoundaryDecision.parent_key == period.key,
                )
            )
        ).scalars()
        for decision in decisions:
            await session.delete(decision)
        deleted = period_dict(period)
        await session.delete(period)
        await session.flush()
        await _recompute_spans_in_session(session, owner_id=target)
        await session.commit()
        return deleted


async def period_breadcrumb(
    db: Database,
    period_id: str,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return the chain child -> parent -> ... (existing parents only)."""
    period = await get_period(db, period_id, actor=actor, owner_id=owner_id)
    chain = [period_dict(period)]
    current = period
    seen = {current.id}
    async with db.session() as session:
        while current.parent_kind and current.parent_key:
            parent = await session.scalar(
                select(Period).where(
                    Period.owner_id == current.owner_id,
                    Period.kind == current.parent_kind,
                    Period.key == current.parent_key,
                )
            )
            if parent is None or parent.id in seen:
                break
            chain.append(period_dict(parent))
            seen.add(parent.id)
            current = parent
    return chain


# ---------------------------------------------------------------------------
# Boundary decisions (rollup assignment only; child dates/content unchanged)


async def set_boundary_decision(
    db: Database,
    *,
    child_kind: str,
    child_key: str,
    decision: str,
    parent_kind: str | None = None,
    note: str = "",
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting, target = await _owner_for_write(db, actor, owner_id)
    expected_parent = PARENT_KIND.get(child_kind)
    if expected_parent is None:
        raise ValidationError(f"{child_kind} 不支持边界归属决定", code="invalid_boundary_decision")
    resolved_parent = parent_kind or expected_parent
    if resolved_parent != expected_parent:
        raise ValidationError(
            f"{child_kind} 的父周期类型必须为 {expected_parent}",
            code="invalid_boundary_decision",
        )
    start, end = key_bounds(child_kind, child_key)
    parent_key = decision_parent_key(child_kind, start, end, decision)
    now = now_iso()
    async with db.write_lock, db.session() as session:
        row = await session.scalar(
            select(BoundaryDecision).where(
                BoundaryDecision.owner_id == target,
                BoundaryDecision.child_kind == child_kind,
                BoundaryDecision.child_key == child_key.strip(),
                BoundaryDecision.parent_kind == resolved_parent,
            )
        )
        if row is None:
            row = BoundaryDecision(
                id=f"bd_{secrets.token_hex(8)}",
                owner_id=target,
                actor_id=acting.id,
                child_kind=child_kind,
                child_key=child_key.strip(),
                parent_kind=resolved_parent,
                parent_key=parent_key,
                decision=decision,
                decided_by=acting.id,
                decided_at=now,
                note=note,
                history=[],
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        else:
            history = list(row.history or [])
            history.append(
                {
                    "decision": row.decision,
                    "parent_key": row.parent_key,
                    "decided_by": row.decided_by,
                    "decided_at": row.decided_at,
                    "note": row.note,
                }
            )
            row.history = history
            row.parent_key = parent_key
            row.decision = decision
            row.decided_by = acting.id
            row.decided_at = now
            row.actor_id = acting.id
            row.note = note
            row.updated_at = now
        await session.flush()
        await _recompute_spans_in_session(session, owner_id=target)
        await session.commit()
        return boundary_decision_dict(row)


async def get_boundary_decision(
    db: Database,
    *,
    child_kind: str,
    child_key: str,
    parent_kind: str,
    owner_id: str,
) -> BoundaryDecision | None:
    async with db.session() as session:
        row = await session.scalar(
            select(BoundaryDecision).where(
                BoundaryDecision.owner_id == owner_id,
                BoundaryDecision.child_kind == child_kind,
                BoundaryDecision.child_key == child_key,
                BoundaryDecision.parent_kind == parent_kind,
            )
        )
    return row


async def list_boundary_decisions(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
    child_kind: str | None = None,
) -> list[dict[str, Any]]:
    _acting, target = await _owner_for_read(db, actor, owner_id)
    statement = select(BoundaryDecision).where(BoundaryDecision.owner_id == target)
    if child_kind:
        statement = statement.where(BoundaryDecision.child_kind == child_kind)
    statement = statement.order_by(BoundaryDecision.child_key.asc())
    async with db.session() as session:
        rows = (await session.execute(statement)).scalars().all()
    return [boundary_decision_dict(row) for row in rows]


async def delete_boundary_decision(
    db: Database,
    *,
    child_kind: str,
    child_key: str,
    parent_kind: str | None = None,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> bool:
    """Delete/reset a decision back to the default. Returns True if deleted."""
    _acting, target = await _owner_for_write(db, actor, owner_id)
    resolved_parent = parent_kind or PARENT_KIND.get(child_kind)
    if resolved_parent is None:
        raise ValidationError(f"{child_kind} 不支持边界归属决定", code="invalid_boundary_decision")
    async with db.write_lock, db.session() as session:
        row = await session.scalar(
            select(BoundaryDecision).where(
                BoundaryDecision.owner_id == target,
                BoundaryDecision.child_kind == child_kind,
                BoundaryDecision.child_key == child_key.strip(),
                BoundaryDecision.parent_kind == resolved_parent,
            )
        )
        if row is None:
            return False
        await session.delete(row)
        await session.flush()
        await _recompute_spans_in_session(session, owner_id=target)
        await session.commit()
        return True


async def delete_boundary_decision_by_id(
    db: Database, decision_id: str, *, actor: AuthUser | None = None, owner_id: str | None = None
) -> bool:
    _acting, target = await _owner_for_write(db, actor, owner_id)
    async with db.write_lock, db.session() as session:
        row = await session.get(BoundaryDecision, decision_id)
        if row is None or row.owner_id != target:
            return False
        await session.delete(row)
        await session.flush()
        await _recompute_spans_in_session(session, owner_id=target)
        await session.commit()
        return True


def resolve_rollup_parent_key(
    kind: str, start: date, end: date, decision: str | None
) -> str | None:
    """Resolve the parent key for a child period via decision or default."""
    if kind not in PARENT_KIND or kind == "year":
        return None
    if decision in DECISIONS:
        return decision_parent_key(kind, start, end, decision)
    default = default_parent_key(kind, start, end)
    return default[1] if default else None
