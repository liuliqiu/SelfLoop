"""Build parent-summary suggestions for contiguous finished summaries."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from task_center.config import Config
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.planner import KIND_LABELS, local_today
from task_center.services.planner_summaries.crud import summary_for_period
from task_center.storage.db import Database
from task_center.storage.models import PlannerSummary
from task_center.weekutil import (
    detect_period_kind,
    majority_month,
    majority_quarter,
    majority_year,
    parse_date,
    quarter_label,
)


def _bucket_label(row: PlannerSummary) -> str:
    start = parse_date(row.period_start)
    end = parse_date(row.period_end)
    if row.period_kind == "week":
        year, month = majority_month(start, end)
        return f"{year}年{month}月"
    if row.period_kind == "month":
        year, quarter = majority_quarter(start, end)
        return quarter_label(year, quarter)
    if row.period_kind == "quarter":
        year, _ = majority_year(start, end)
        return f"{year}年"
    return f"{row.period_start} ~ {row.period_end}"


def _contiguous_runs(
    items: list[PlannerSummary], all_level: list[PlannerSummary]
) -> list[list[PlannerSummary]]:
    order = {row.id: index for index, row in enumerate(all_level)}
    ordered = sorted((item for item in items if item.id in order), key=lambda item: order[item.id])
    runs: list[list[PlannerSummary]] = []
    current: list[PlannerSummary] = []
    previous_index: int | None = None
    for item in ordered:
        index = order[item.id]
        if previous_index is not None and index != previous_index + 1:
            if current:
                runs.append(current)
            current = []
        current.append(item)
        previous_index = index
    if current:
        runs.append(current)
    return runs


async def build_suggestions(
    db: Database,
    config: Config,
    *,
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    acting = await access.resolve_actor(db, actor)
    scope_owner = owner_id or acting.id
    today = local_today(config)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerSummary)
            .where(PlannerSummary.owner_id == scope_owner)
            .order_by(PlannerSummary.period_start)
        )
        rows = list(result.scalars())
    ended_roots = [
        row for row in rows if row.parent_id is None and parse_date(row.period_end) < today
    ]
    suggestions: list[dict[str, Any]] = []
    for kind, child_kind in (("month", "week"), ("quarter", "month"), ("year", "quarter")):
        all_level = [row for row in rows if row.period_kind == child_kind]
        groups: dict[str, list[PlannerSummary]] = {}
        for row in ended_roots:
            if row.period_kind != child_kind:
                continue
            groups.setdefault(_bucket_label(row), []).append(row)
        for label, items in groups.items():
            for run in _contiguous_runs(items, all_level):
                if len(run) < 2:
                    continue
                start = min(parse_date(item.period_start) for item in run)
                end = max(parse_date(item.period_end) for item in run)
                parent_kind = detect_period_kind(start, end)
                if parent_kind != kind and not (kind == "month" and parent_kind == "custom"):
                    # A 5-week month is still a month suggestion; other
                    # mismatches are not the bucket level we are prompting for.
                    continue
                if await summary_for_period(db, start, end, owner_id=scope_owner) is not None:
                    continue
                suggestions.append(
                    {
                        "level": kind,
                        "level_label": KIND_LABELS[kind],
                        "label": label,
                        "count": len(run),
                        "target_id": run[0].id,
                        "start_id": run[0].id,
                        "end_id": run[-1].id,
                        "period_start": start.isoformat(),
                        "period_end": end.isoformat(),
                    }
                )
    suggestions.sort(key=lambda item: item["period_end"], reverse=True)
    return suggestions
