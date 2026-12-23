"""AI usage/cost aggregation for the dashboard (owner-scoped, read-only).

``ai_usage`` aggregates ``ai_invocations`` rows for one owner and one local
calendar month (``YYYY-MM``) against the configured AI budget.  It never
writes to the database and never calls a provider.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select

from task_center.config import AiConfig, Config
from task_center.errors import ValidationError
from task_center.storage.db import Database
from task_center.storage.models import AiInvocation
from task_center.timeutil import parse_iso

_MONTH_RE = re.compile(r"^(?P<year>\d{4})-(?P<month>\d{2})$")
_SUCCESS_STATUS = "ok"
_FALLBACK_STATUS = "fallback"
_UNLIMITED_STATUS = "unlimited"
_WARNING_STATUS = "warning"
_OVER_STATUS = "over"
_OK_STATUS = "ok"


def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("Asia/Shanghai")


def normalize_month(month: str | None, *, tz_name: str = "Asia/Shanghai") -> str:
    """Validate ``YYYY-MM`` or return the current local month."""

    if month is None or not str(month).strip():
        today = datetime.now(_zone(tz_name)).date()
        return f"{today.year:04d}-{today.month:02d}"
    text = str(month).strip()
    match = _MONTH_RE.fullmatch(text)
    if not match:
        raise ValidationError("月份格式应为 YYYY-MM", code="invalid_month", status_code=400)
    year = int(match.group("year"))
    month_number = int(match.group("month"))
    if year < 1970 or year > 9999 or not 1 <= month_number <= 12:
        raise ValidationError("月份超出有效范围（YYYY-MM）", code="invalid_month", status_code=400)
    return f"{year:04d}-{month_number:02d}"


def month_bounds(month: str, *, tz_name: str = "Asia/Shanghai") -> tuple[datetime, datetime]:
    """Return local ``[start, end)`` datetimes for a validated ``YYYY-MM``."""

    key = normalize_month(month, tz_name=tz_name)
    year_text, month_text = key.split("-")
    year = int(year_text)
    month_number = int(month_text)
    zone = _zone(tz_name)
    start = datetime(year, month_number, 1, tzinfo=zone)
    if month_number == 12:
        end = datetime(year + 1, 1, 1, tzinfo=zone)
    else:
        end = datetime(year, month_number + 1, 1, tzinfo=zone)
    return start, end


def _empty_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "succeeded": 0,
        "fallback": 0,
        "failed": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
    }


def _accumulate(bucket: dict[str, Any], row: dict[str, Any]) -> None:
    status = str(row.get("status") or _SUCCESS_STATUS)
    bucket["calls"] += 1
    if status == _SUCCESS_STATUS:
        bucket["succeeded"] += 1
    elif status == _FALLBACK_STATUS:
        bucket["fallback"] += 1
    else:
        bucket["failed"] += 1
    bucket["input_tokens"] += int(row.get("input_tokens") or 0)
    bucket["output_tokens"] += int(row.get("output_tokens") or 0)
    bucket["cost_usd"] = float(bucket["cost_usd"]) + float(row.get("cost_usd") or 0.0)


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    return {
        "calls": int(bucket["calls"]),
        "succeeded": int(bucket["succeeded"]),
        "fallback": int(bucket["fallback"]),
        "failed": int(bucket["failed"]),
        "input_tokens": int(bucket["input_tokens"]),
        "output_tokens": int(bucket["output_tokens"]),
        "total_tokens": int(bucket["input_tokens"]) + int(bucket["output_tokens"]),
        "cost_usd": round(float(bucket["cost_usd"]), 8),
    }


def aggregate_usage(
    rows: list[dict[str, Any]],
    *,
    month: str,
    budget_usd: float,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Aggregate pre-filtered invocation rows into the usage payload."""

    key = normalize_month(month, tz_name=tz_name)
    zone = _zone(tz_name)
    totals = _empty_bucket()
    status_counts: dict[str, int] = {}
    profiles: dict[str, dict[str, Any]] = {}
    models: dict[str, dict[str, Any]] = {}
    days: dict[str, dict[str, Any]] = {}

    for row in rows:
        _accumulate(totals, row)
        status = str(row.get("status") or _SUCCESS_STATUS)
        status_counts[status] = status_counts.get(status, 0) + 1
        profile_name = str(row.get("profile") or "default")
        profile_bucket = profiles.setdefault(profile_name, _empty_bucket())
        _accumulate(profile_bucket, row)
        model_name = str(row.get("model") or "(未设置)")
        model_bucket = models.setdefault(model_name, _empty_bucket())
        _accumulate(model_bucket, row)
        created = parse_iso(str(row.get("created_at") or ""))
        if created is not None:
            day_key = created.astimezone(zone).date().isoformat()
            day_bucket = days.setdefault(day_key, _empty_bucket())
            _accumulate(day_bucket, row)

    total = _finalize_bucket(totals)
    cost_usd = float(total["cost_usd"])
    budget = float(budget_usd or 0.0)
    if budget <= 0:
        remaining: float | None = None
        percent: float | None = None
        status = _UNLIMITED_STATUS
        warning = ""
    else:
        remaining = round(budget - cost_usd, 8)
        percent = round(cost_usd / budget * 100.0, 2)
        if cost_usd >= budget:
            status = _OVER_STATUS
            warning = f"已超出 AI 预算：本月花费 ${cost_usd:.6f}，上限 ${budget:.2f}"
        elif cost_usd >= budget * 0.8:
            status = _WARNING_STATUS
            warning = f"已使用 AI 预算的 {percent:.1f}%，接近上限 ${budget:.2f}"
        else:
            status = _OK_STATUS
            warning = ""

    start_local, end_local = month_bounds(key, tz_name=tz_name)
    by_profile = [
        {"profile": name, **_finalize_bucket(bucket)}
        for name, bucket in sorted(
            profiles.items(),
            key=lambda item: (
                -float(item[1]["cost_usd"]),
                -int(item[1]["calls"]),
                item[0],
            ),
        )
    ]
    by_model = [
        {"model": name, **_finalize_bucket(bucket)}
        for name, bucket in sorted(
            models.items(),
            key=lambda item: (
                -float(item[1]["cost_usd"]),
                -int(item[1]["calls"]),
                item[0],
            ),
        )
    ]
    by_day = [
        {"date": day, **_finalize_bucket(bucket)}
        for day, bucket in sorted(days.items(), key=lambda item: item[0])
    ]

    return {
        "month": key,
        "period": {
            "month": key,
            "start": start_local.date().isoformat(),
            "end": (end_local - timedelta(days=1)).date().isoformat(),
        },
        "calls": total["calls"],
        "succeeded": total["succeeded"],
        "fallback": total["fallback"],
        "failed": total["failed"],
        "status_counts": dict(sorted(status_counts.items())),
        "tokens": {
            "input": total["input_tokens"],
            "output": total["output_tokens"],
            "total": total["total_tokens"],
        },
        "cost_usd": cost_usd,
        "budget_usd": budget,
        "remaining_usd": remaining,
        "percent": percent,
        "status": status,
        "warning": warning,
        "by_profile": by_profile,
        "by_model": by_model,
        "by_day": by_day,
    }


async def ai_usage(
    db: Database,
    *,
    actor: Any = None,
    owner_id: str | None = None,
    month: str | None = None,
    config: Config | None = None,
    ai_config: AiConfig | None = None,
) -> dict[str, Any]:
    """Return owner-scoped AI usage/cost for ``month`` (default: local month)."""

    if config is None and ai_config is None:
        from task_center.config import load_config

        config = load_config()
    tz_name = config.timezone if config is not None else "Asia/Shanghai"
    resolved_ai = (
        ai_config if ai_config is not None else (config.ai if config is not None else AiConfig())
    )
    month_key = normalize_month(month, tz_name=tz_name)
    start_local, end_local = month_bounds(month_key, tz_name=tz_name)
    start_utc = start_local.astimezone(UTC).isoformat(timespec="microseconds")
    end_utc = end_local.astimezone(UTC).isoformat(timespec="microseconds")

    from task_center.services import access

    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)

    statement = select(AiInvocation).where(
        AiInvocation.owner_id == target,
        AiInvocation.created_at >= start_utc,
        AiInvocation.created_at < end_utc,
    )
    async with db.session() as session:
        orm_rows = (await session.execute(statement)).scalars().all()
    rows = [
        {
            "profile": row.profile,
            "model": row.model,
            "status": row.status,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "cost_usd": row.cost_usd,
            "created_at": row.created_at,
        }
        for row in orm_rows
    ]
    data = aggregate_usage(
        rows, month=month_key, budget_usd=resolved_ai.budget_usd, tz_name=tz_name
    )
    data["owner_id"] = target
    return data


__all__ = [
    "aggregate_usage",
    "ai_usage",
    "month_bounds",
    "normalize_month",
]
