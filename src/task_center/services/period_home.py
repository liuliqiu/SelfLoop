"""Shared helpers for the period home card and period breadcrumbs (P3B)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from task_center.errors import NotFoundError, ValidationError
from task_center.services import access, captures, periods, review_cadence, review_process, reviews
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.weekutil import parse_week_label, week_end, week_label, week_start

KIND_LABELS = {
    "week": "周",
    "month": "月",
    "quarter": "季",
    "year": "年",
    "multi_year": "多年块",
}
REVIEW_STATUS_CLASSES = {
    "missing": "status-queued",
    "in_progress": "status-warn",
    "saved": "status-success",
    "skipped": "status-muted",
}
ROLE_LABELS = {"input": "输入", "output": "输出", "change": "改变"}
EVIDENCE_SOURCE_LABELS = {
    "capture": "捕获",
    "artifact": "文件中心",
    "run": "运行",
    "link": "链接",
    "upload": "上传",
    "health": "健康",
    "other": "其他",
}
CAPTURE_SOURCE_LABELS = {
    "manual": "手动",
    "link": "链接",
    "text": "文本",
    "file": "文件",
    "run": "运行",
    "upload": "上传",
    "health": "健康",
    "other": "其他",
}
CAPTURE_STATUS_LABELS = {"inbox": "收件箱", "linked": "已关联", "archived": "已归档"}
PLAN_STATUS_LABELS = {"open": "待办", "done": "已完成", "partial": "部分完成", "dropped": "已放弃"}
PERIOD_STATUS_LABELS = {"open": "进行中", "closed": "已关闭", "archived": "已归档"}


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


def period_href(kind: str, key: str, owner_id: str | None = None) -> str:
    base = f"/periods/{kind}/{quote(str(key))}"
    if owner_id:
        return f"{base}?owner_id={quote(owner_id)}"
    return base


def summaries_href(kind: str, key: str, owner_id: str | None = None) -> str:
    query: dict[str, str] = {"kind": kind, "key": key}
    if owner_id:
        query["owner_id"] = owner_id
    return "/periods/summaries?" + urlencode(query)


def calendar_href(owner_id: str | None = None, **params: Any) -> str:
    query = "&".join(
        f"{name}={quote(str(value))}" for name, value in params.items() if value not in (None, "")
    )
    if owner_id:
        owner_part = f"owner_id={quote(owner_id)}"
        query = f"{owner_part}&{query}" if query else owner_part
    return "/periods/calendar" + (f"?{query}" if query else "")


async def existing_multi_year(
    db: Database,
    *,
    owner_id: str,
    day: date,
    actor: AuthUser | None = None,
) -> dict[str, Any] | None:
    blocks = await periods.list_periods(
        db,
        actor=actor,
        owner_id=owner_id,
        kind="multi_year",
        date_value=day.isoformat(),
    )
    if not blocks:
        return None
    return blocks[0]


async def breadcrumb_for(
    db: Database,
    *,
    kind: str,
    key: str,
    owner_id: str,
    href_owner: str | None = None,
    actor: AuthUser | None = None,
    link_mode: str = "review",
) -> list[dict[str, Any]]:
    """Clickable chain week -> month -> quarter -> year (+ multi_year).

    ``link_mode="review"`` (default) links to review workbench pages;
    ``link_mode="summaries"`` links to the summary page for the same period
    (and marks crumbs for same-page dynamic loading).
    """

    def _href(spec_kind: str, spec_key: str) -> str:
        if link_mode == "summaries":
            return summaries_href(spec_kind, spec_key, href_owner)
        return period_href(spec_kind, spec_key, href_owner)

    if kind == "multi_year":
        block = await periods.get_period_by_key(
            db, "multi_year", key, actor=actor, owner_id=owner_id
        )
        return [
            {
                "kind": "multi_year",
                "key": key,
                "label": f"多年块 {key}",
                "href": _href("multi_year", key),
                "current": True,
                "exists": block is not None,
                "link_mode": link_mode,
            }
        ]
    if kind not in periods.PERIOD_KINDS:
        raise ValidationError(f"无效周期类型: {kind!r}", code="invalid_period")
    start, _end = periods.key_bounds(kind, key)
    decisions = {
        (item["child_kind"], item["child_key"]): item["decision"]
        for item in await periods.list_boundary_decisions(db, actor=actor, owner_id=owner_id)
    }
    specs: list[tuple[str, str]] = []
    current_kind = kind
    current_key = key.strip()
    seen: set[tuple[str, str]] = set()
    while (current_kind, current_key) not in seen:
        seen.add((current_kind, current_key))
        specs.append((current_kind, current_key))
        if current_kind == "year":
            break
        if current_kind not in periods.PARENT_KIND:
            break
        cur_start, cur_end = periods.key_bounds(current_kind, current_key)
        parent_kind = periods.PARENT_KIND[current_kind]
        parent_key = periods.resolve_rollup_parent_key(
            current_kind,
            cur_start,
            cur_end,
            decisions.get((current_kind, current_key)),
        )
        if parent_key is None:
            break
        current_kind, current_key = parent_kind, parent_key
    crumbs: list[dict[str, Any]] = []
    for index, (spec_kind, spec_key) in enumerate(specs):
        row = await periods.get_period_by_key(
            db, spec_kind, spec_key, actor=actor, owner_id=owner_id
        )
        crumbs.append(
            {
                "kind": spec_kind,
                "key": spec_key,
                "label": f"{kind_label(spec_kind)} {spec_key}",
                "href": _href(spec_kind, spec_key),
                "current": index == 0,
                "exists": row is not None,
                "link_mode": link_mode,
            }
        )
    multi_day = start
    if specs and specs[-1][0] == "year":
        multi_day = periods.key_bounds("year", specs[-1][1])[0]
    multi_block = await existing_multi_year(db, actor=actor, owner_id=owner_id, day=multi_day)
    if multi_block is not None:
        crumbs.append(
            {
                "kind": "multi_year",
                "key": multi_block["key"],
                "label": f"多年块 {multi_block['key']}",
                "href": _href("multi_year", multi_block["key"]),
                "current": False,
                "exists": True,
                "link_mode": link_mode,
            }
        )
    return crumbs


async def build_home_context(
    db: Database,
    *,
    actor: AuthUser,
    today: date,
    owner_id: str | None = None,
    gateway: Any = None,
) -> dict[str, Any]:
    """Build the current-week card data shown on ``/`` and ``/periods``."""
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    can_write = acting.id == target
    href_owner = owner_id if owner_id else None
    owner_query = f"?owner_id={quote(owner_id)}" if owner_id else ""
    week_key = week_label(today)
    period_path = f"/periods/week/{quote(week_key)}"
    start = parse_week_label(week_key)
    end = week_end(start)
    rhythm = review_cadence.week_rhythm(week_key, today)

    period = await periods.get_period_by_key(db, "week", week_key, actor=acting, owner_id=target)
    review: dict[str, Any] | None = None
    process: dict[str, Any] | None = None
    evidence_count = 0
    if period is not None:
        review = await reviews.get_review_for_period(db, period.id, actor=acting, owner_id=target)
        process = await review_process.get_process_for_period(
            db, period.id, actor=acting, owner_id=target
        )
        if review is not None:
            evidence = await reviews.list_evidence(
                db, str(review["id"]), actor=acting, owner_id=target
            )
            evidence_count = len(evidence)
    if review is not None:
        status = "saved"
    elif process is not None and process.get("skipped_at"):
        status = "skipped"
    elif process is not None:
        status = "in_progress"
    else:
        status = "missing"
    inbox_items = await captures.inbox(db, actor=acting, owner_id=target, limit=1000)
    recent_captures = await captures.list_captures(db, actor=acting, owner_id=target, limit=5)

    crumbs = await breadcrumb_for(
        db, kind="week", key=week_key, owner_id=target, href_owner=href_owner, actor=acting
    )

    next_week_start = week_start(today) + timedelta(days=7)
    days_to_next_week = (next_week_start - today).days

    recent_requests: list[dict[str, Any]] = []
    requests_total = 0
    deliveries_total = 0
    try:
        from task_center.services import delivery
        from task_center.services import requests as request_service

        sent = await request_service.list_requests(db, actor=acting, box="all")
        requests_total = len(sent)
        recent_requests = sent[:3]
        deliveries = await delivery.list_deliveries(db, actor=acting, box="received")
        deliveries_total = len(deliveries)
    except Exception:  # pragma: no cover - optional activity summary
        recent_requests = []

    plan_suggestions: list[dict[str, Any]] = []
    maintenance_issues: list[dict[str, Any]] = []
    try:
        from task_center.services import ai_workflows

        plan_suggestions = await ai_workflows.list_suggestions(
            db,
            kind="plan",
            period_id=period.id if period is not None else None,
            status="pending",
            actor=acting,
            owner_id=target,
            limit=5,
        )
        latest_maintenance = await ai_workflows.list_suggestions(
            db,
            kind="maintenance",
            actor=acting,
            owner_id=target,
            limit=1,
        )
        if latest_maintenance:
            maintenance_issues = [
                issue
                for issue in latest_maintenance[0].get("items") or []
                if isinstance(issue, dict)
            ][:5]
    except Exception:  # pragma: no cover - AI suggestions are optional on home
        plan_suggestions = []
        maintenance_issues = []
    ai_state: dict[str, Any] = {"enabled": False, "state": "disabled"}
    if gateway is not None:
        try:
            ai_state = dict(gateway.status())
        except Exception:  # pragma: no cover - defensive
            ai_state = {"enabled": False, "state": "disabled"}

    return {
        "week": week_key,
        "start_date": start.isoformat(),
        "plan_suggestions": plan_suggestions,
        "maintenance_issues": maintenance_issues,
        "ai_state": ai_state,
        "end_date": end.isoformat(),
        "period": period,
        "review": review,
        "status": status,
        "status_label": review_cadence.review_status_label(status),
        "status_class": REVIEW_STATUS_CLASSES.get(status, ""),
        "intent": str(review["intent"]) if review else "",
        "inbox_count": len(inbox_items),
        "evidence_count": evidence_count,
        "rhythm": rhythm,
        "days_to_next_week": days_to_next_week,
        "next_week": week_label(next_week_start),
        "breadcrumb": crumbs,
        "can_write": can_write,
        "owner_id": owner_id,
        "target_owner": target,
        "owner_query": owner_query,
        "period_path": period_path,
        "recent_captures": recent_captures,
        "recent_requests": recent_requests,
        "requests_total": requests_total,
        "deliveries_total": deliveries_total,
        "review_href": period_path + owner_query,
        "capture_href": "/capture" + owner_query,
        "calendar_href": "/periods/calendar" + owner_query,
        "catchup_href": "/periods/catchup" + owner_query,
        "periods_href": "/periods" + owner_query,
        "home_href": "/periods" + owner_query,
    }


async def resolve_period_view(
    db: Database,
    *,
    actor: AuthUser,
    kind: str,
    key: str,
    owner_id: str | None = None,
    ensure: bool = True,
) -> tuple[dict[str, Any], str, bool]:
    """Resolve a period for page views.

    Returns ``(period, target_owner, can_write)``.  For writable (own) spaces
    the period chain is ensured on access; read-only AI spaces only read
    existing periods and raise ``NotFoundError`` when missing.
    """
    if kind not in periods.PERIOD_KINDS:
        raise ValidationError(f"无效周期类型: {kind!r}", code="invalid_period")
    acting = await access.resolve_actor(db, actor)
    target = owner_id or acting.id
    await access.assert_can_view(db, acting, target)
    can_write = acting.id == target
    key = key.strip()
    if not key:
        raise ValidationError("周期 key 不能为空", code="invalid_period")
    if can_write and ensure:
        chain = await review_cadence.ensure_period_chain(
            db, kind, key, actor=acting, owner_id=target
        )
        for item in chain:
            if item["kind"] == kind and item["key"] == key:
                return item, target, True
    period = await periods.get_period_by_key(db, kind, key, actor=acting, owner_id=target)
    if period is None:
        raise NotFoundError("周期不存在", code="period_not_found")
    return periods.period_dict(period), target, can_write


__all__ = [
    "CAPTURE_SOURCE_LABELS",
    "CAPTURE_STATUS_LABELS",
    "EVIDENCE_SOURCE_LABELS",
    "KIND_LABELS",
    "PERIOD_STATUS_LABELS",
    "PLAN_STATUS_LABELS",
    "REVIEW_STATUS_CLASSES",
    "ROLE_LABELS",
    "breadcrumb_for",
    "build_home_context",
    "calendar_href",
    "existing_multi_year",
    "kind_label",
    "period_href",
    "resolve_period_view",
    "summaries_href",
]
