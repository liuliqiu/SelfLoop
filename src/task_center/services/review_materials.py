"""Review materials by period level (issue #29).

* Week review: raw materials that actually exist in the current week —
  planner cards, captures, uploaded files, runs and per-click link events.
  Only categories with at least one item are returned (no empty/zero rows).
* Month / quarter / year / multi_year review: read ONLY the confirmed
  summaries of direct child periods (never child raw cards/captures/files/
  runs).  Unconfirmed children never enter materials; missing or unconfirmed
  children are listed as gaps with a ``去补这一期复盘`` link.

Every item carries time, source label, title/summary and a link back to the
original object.  All queries are owner scoped.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from task_center.config import Config
from task_center.errors import AppError
from task_center.services import access, captures, links, planner, runs, uploads
from task_center.storage.db import Database
from task_center.weekutil import parse_date, week_label

LONG_KINDS = ("month", "quarter", "year", "multi_year")
KIND_LABELS = {
    "week": "周",
    "month": "月",
    "quarter": "季",
    "year": "年",
    "multi_year": "多年块",
}
CATEGORY_LABELS = {
    "cards": "周计划卡片",
    "captures": "捕获",
    "files": "文件",
    "runs": "运行",
    "links": "读过的链接",
    "supplements": "对话补充",
}
CHILD_KIND_LABELS = {"week": "周", "month": "月", "quarter": "季", "year": "年"}


def _tz(config: Config | None) -> ZoneInfo:
    name = getattr(config, "timezone", None) or "Asia/Shanghai"
    try:
        return ZoneInfo(name)
    except Exception:  # pragma: no cover - fallback
        return ZoneInfo("UTC")


def _local_date(stamp: str | None, tz: ZoneInfo) -> date | None:
    if not stamp:
        return None
    text = str(stamp).strip()
    if not text:
        return None
    try:
        if len(text) == 10:
            return parse_date(text)
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("UTC"))
    return parsed.astimezone(tz).date()


def _local_window(start: date, end: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    begin = datetime.combine(start, time.min, tzinfo=tz)
    finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tz)
    return begin, finish


def _excerpt(text: str, limit: int = 160) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def _owner_query(owner_id: str | None) -> str:
    return f"?owner_id={quote(owner_id)}" if owner_id else ""


async def _week_cards(
    db: Database, *, owner_id: str, start: date, end: date, owner_id_hint: str | None
) -> list[dict[str, Any]]:
    entries = await planner.list_entries_between(
        db, owner_id=owner_id, start_date=start, end_date=end
    )
    week_key = week_label(start)
    items: list[dict[str, Any]] = []
    for entry in entries:
        time_text = str(entry.get("entry_date") or "")
        if entry.get("time_label"):
            time_text = f"{time_text} {entry['time_label']}"
        items.append(
            {
                "source_id": f"card_{entry['id']}",
                "category": "cards",
                "time": time_text,
                "source": f"周计划 · {entry.get('tag_display') or entry.get('tag') or ''}".strip(),
                "title": _excerpt(str(entry.get("content") or ""), 80) or "（无内容卡片）",
                "summary": _excerpt(str(entry.get("content") or ""), 220),
                "href": f"/planner?week={quote(week_key)}#{quote(str(entry['id']))}",
                "edit_href": f"/planner/entries/{quote(str(entry['id']))}/edit",
                "object_id": str(entry["id"]),
            }
        )
    return items


async def _week_captures(
    db: Database, *, owner_id: str, period_id: str, start: date, end: date, tz: ZoneInfo
) -> list[dict[str, Any]]:
    rows = await captures.list_captures(db, owner_id=owner_id, limit=1000)
    items: list[dict[str, Any]] = []
    for row in rows:
        meta_period = str((row.get("meta") or {}).get("period_id") or "")
        matched = meta_period == period_id
        if not matched:
            day = _local_date(str(row.get("occurred_at") or ""), tz)
            if day is not None and start <= day <= end and row.get("source") != "other":
                matched = True
        if not matched:
            continue
        title = str(row.get("title") or "").strip()
        body = str(row.get("body") or "").strip()
        link = str(row.get("link") or "").strip()
        summary = _excerpt(body or link or title, 220)
        items.append(
            {
                "source_id": f"cap_{row['id']}",
                "category": "captures",
                "time": str(row.get("occurred_at") or row.get("created_at") or "")[:19],
                "source": f"捕获 · {row.get('source') or 'manual'}",
                "title": title or _excerpt(body or link or row["id"], 80),
                "summary": summary,
                "href": f"/capture{_owner_query(owner_id)}#capture-{row['id']}",
                "object_id": str(row["id"]),
            }
        )
    return items


async def _week_files(
    db: Database,
    config: Config | None,
    *,
    owner_id: str,
    start: date,
    end: date,
    tz: ZoneInfo,
) -> list[dict[str, Any]]:
    if config is None:
        return []
    admin = await access.ensure_default_admin(db)
    legacy_admin = admin.id
    try:
        files = await asyncio.to_thread(
            uploads.list_uploads, config, owner_ids=[owner_id], legacy_admin_id=legacy_admin
        )
    except AppError:
        return []
    items: list[dict[str, Any]] = []
    for item in files:
        if item.get("owner_id") not in (owner_id, None):
            continue
        day = _local_date(str(item.get("mtime") or ""), tz)
        if day is None or not (start <= day <= end):
            continue
        path = str(item.get("path") or "")
        relative = str(item.get("relative") or item.get("name") or "")
        href = (
            f"/artifacts/view?path={quote(path)}"
            if item.get("is_markdown")
            else f"/artifacts/download?path={quote(path)}"
        )
        items.append(
            {
                "source_id": f"file_{item.get('name')}",
                "category": "files",
                "time": str(item.get("mtime") or "")[:19],
                "source": "文件",
                "title": str(item.get("title") or item.get("name") or ""),
                "summary": f"{relative} · {item.get('size')} bytes",
                "href": href,
                "object_id": relative,
            }
        )
    return items


async def _week_runs(
    db: Database, *, owner_id: str, start: date, end: date, tz: ZoneInfo
) -> list[dict[str, Any]]:
    listing = await runs.list_runs(db, owner_ids=[owner_id], limit=200)
    items: list[dict[str, Any]] = []
    for item in listing.get("items") or []:
        day = _local_date(str(item.get("created_at") or ""), tz)
        if day is None or not (start <= day <= end):
            continue
        summary = str(item.get("summary_text") or item.get("command_preview") or "").strip()
        items.append(
            {
                "source_id": f"run_{item.get('id')}",
                "category": "runs",
                "time": str(item.get("created_at") or "")[:19],
                "source": f"运行 · {item.get('status') or ''}".strip(),
                "title": str(item.get("script_name") or item.get("id") or ""),
                "summary": _excerpt(summary, 220),
                "href": f"/runs/{quote(str(item.get('id')))}{_owner_query(owner_id)}",
                "object_id": str(item.get("id")),
            }
        )
    return items


async def _week_links(
    db: Database, *, owner_id: str, start: date, end: date, tz: ZoneInfo
) -> list[dict[str, Any]]:
    begin, finish = _local_window(start, end, tz)
    try:
        events = await links.list_link_clicks_between(
            db, owner_id=owner_id, start_utc=begin, end_utc=finish
        )
    except Exception:  # pragma: no cover - defensive
        return []
    items: list[dict[str, Any]] = []
    for event in events:
        title = str(event.get("title") or "").strip() or str(event.get("url") or "")
        items.append(
            {
                "source_id": f"link_{event['link_id']}_{event['id']}",
                "category": "links",
                "time": str(event.get("clicked_at") or "")[:19],
                "source": f"链接 · {event.get('source') or 'link'}",
                "title": title,
                "summary": str(event.get("url") or ""),
                "href": str(event.get("proxy_path") or ""),
                "object_id": str(event["link_id"]),
                "clicked_at": event.get("clicked_at"),
            }
        )
    return items


def _supplement_items(extras: list[dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for extra in extras:
        items.append(
            {
                "source_id": f"supp_{extra.get('id')}",
                "category": "supplements",
                "time": str(extra.get("added_at") or "")[:19],
                "source": "对话补充",
                "title": str(extra.get("title") or "补充材料"),
                "summary": _excerpt(str(extra.get("text") or ""), 240),
                "href": "#review-materials",
                "object_id": str(extra.get("id") or ""),
            }
        )
    return items


async def week_materials(
    db: Database,
    *,
    owner_id: str,
    period: dict[str, Any],
    config: Config | None,
    extras: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    tz = _tz(config)
    start = parse_date(str(period["start_date"]))
    end = parse_date(str(period["end_date"]))
    categories: list[dict[str, Any]] = []
    cards = await _week_cards(db, owner_id=owner_id, start=start, end=end, owner_id_hint=None)
    capture_items = await _week_captures(
        db, owner_id=owner_id, period_id=str(period["id"]), start=start, end=end, tz=tz
    )
    file_items = await _week_files(db, config, owner_id=owner_id, start=start, end=end, tz=tz)
    run_items = await _week_runs(db, owner_id=owner_id, start=start, end=end, tz=tz)
    link_items = await _week_links(db, owner_id=owner_id, start=start, end=end, tz=tz)
    supplement_items = _supplement_items(list(extras or []))
    groups = {
        "cards": cards,
        "captures": capture_items,
        "files": file_items,
        "runs": run_items,
        "links": link_items,
        "supplements": supplement_items,
    }
    for key in ("cards", "captures", "files", "runs", "links", "supplements"):
        items = groups[key]
        if not items:
            continue
        categories.append(
            {
                "key": key,
                "label": CATEGORY_LABELS[key],
                "items": items,
                "count": len(items),
            }
        )
    return {
        "level": "week",
        "categories": categories,
        "gaps": [],
        "children": [],
        "notes": [],
        "total": sum(cat["count"] for cat in categories),
    }


async def _confirmed_child_summary(db: Database, review_id: str | None) -> dict[str, Any] | None:
    if not review_id:
        return None
    from task_center.services import reviews

    try:
        review = await reviews.get_review(db, review_id, owner_id=None)
    except Exception:
        return None
    return review


async def long_period_materials(
    db: Database,
    *,
    owner_id: str,
    period: dict[str, Any],
) -> dict[str, Any]:
    """Materials for month/quarter/year/multi_year: confirmed direct children only."""
    from task_center.services import reviews, rollup

    plan = await rollup.rollup_plan(db, str(period["id"]), actor=None, owner_id=owner_id)
    categories_items: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []
    children_summary: list[dict[str, Any]] = []
    confirmed_markdowns: dict[str, dict[str, Any]] = {}
    confirmed_ids = [
        str(child["review_id"])
        for child in plan["children"]
        if child.get("exists")
        and child.get("review_status") == "confirmed"
        and child.get("review_id")
    ]
    if confirmed_ids:
        async with db.session() as session:
            from sqlalchemy import select

            from task_center.storage.models import Review

            rows = (
                (
                    await session.execute(
                        select(Review).where(
                            Review.owner_id == owner_id, Review.id.in_(confirmed_ids)
                        )
                    )
                )
                .scalars()
                .all()
            )
        for row in rows:
            confirmed_markdowns[row.id] = reviews.review_dict(row)

    from task_center.services.review_chat import effective_review_markdown

    for child in plan["children"]:
        kind = str(child.get("kind") or "")
        key = str(child.get("key") or "")
        label = f"{CHILD_KIND_LABELS.get(kind, kind)} {key}"
        review_id = child.get("review_id")
        confirmed = child.get("exists") and child.get("review_status") == "confirmed"
        review_data = confirmed_markdowns.get(str(review_id)) if confirmed else None
        if confirmed and review_data is not None:
            markdown = effective_review_markdown(review_data)
            excerpt = _excerpt(markdown.replace("#", " "), 240)
            categories_items.append(
                {
                    "source_id": f"child_{kind}_{key}",
                    "category": "children",
                    "time": str(
                        review_data.get("confirmed_at") or review_data.get("updated_at") or ""
                    )[:19],
                    "source": f"{label} 已确认总结",
                    "title": f"{label} 总结",
                    "summary": excerpt,
                    "href": f"/periods/summaries?kind={quote(kind)}&key={quote(key)}"
                    + (
                        f"&owner_id={quote(str(review_data.get('owner_id') or ''))}"
                        if review_data.get("owner_id")
                        else ""
                    ),
                    "object_id": str(review_id or ""),
                }
            )
            children_summary.append(
                {
                    "kind": kind,
                    "key": key,
                    "label": label,
                    "status": "confirmed",
                    "markdown": markdown,
                    "review_id": review_id,
                }
            )
            continue
        review_status = str(child.get("review_status") or "")
        reason = (
            "missing_period"
            if not child.get("exists") or not review_status or review_status == "missing"
            else review_status
        )
        gaps.append(
            {
                "kind": kind,
                "key": key,
                "label": label,
                "reason": reason,
                "reason_label": {
                    "missing_period": "缺这一期",
                    "missing": "未复盘",
                    "unconfirmed": "未确认",
                    "draft": "草稿未确认",
                    "skipped": "已跳过",
                }.get(reason, "未确认"),
                "href": f"/periods/{quote(kind)}/{quote(key)}",
            }
        )
    categories: list[dict[str, Any]] = []
    if categories_items:
        categories.append(
            {
                "key": "children",
                "label": "直接子周期已确认总结",
                "items": categories_items,
                "count": len(categories_items),
            }
        )
    return {
        "level": str(period.get("kind") or ""),
        "categories": categories,
        "gaps": gaps,
        "children": children_summary,
        "notes": [f"仅读取直接子周期已确认总结（{len(categories_items)} 份）；未确认/缺期见下。"]
        if plan["children"]
        else [],
        "total": len(categories_items),
    }


async def collect_materials(
    db: Database,
    *,
    owner_id: str,
    period: dict[str, Any],
    config: Config | None = None,
    extras: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    kind = str(period.get("kind") or "")
    if kind == "week":
        return await week_materials(
            db, owner_id=owner_id, period=period, config=config, extras=extras
        )
    if kind in LONG_KINDS:
        return await long_period_materials(db, owner_id=owner_id, period=period)
    return {
        "level": kind,
        "categories": [],
        "gaps": [],
        "children": [],
        "notes": [],
        "total": 0,
    }


__all__ = [
    "CATEGORY_LABELS",
    "CHILD_KIND_LABELS",
    "KIND_LABELS",
    "LONG_KINDS",
    "collect_materials",
    "long_period_materials",
    "week_materials",
]
