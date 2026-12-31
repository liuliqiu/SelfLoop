"""Read-only service helpers for the AI assistant (issue #26).

Provides date-range filtered listings, card/summary/file detail reads, and the
multi-domain activity overview.  Every query is scoped to the current owner
(``owner_id`` from the tool context) and file access reuses the file-center
allowed roots/extension/size rules.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from task_center.config import Config
from task_center.errors import NotFoundError, ValidationError
from task_center.services import access, artifacts, delivery, uploads
from task_center.services import captures as captures_service
from task_center.services import planner as planner_service
from task_center.services import requests as requests_service
from task_center.services.date_range import (
    build_date_context,
    in_date_range,
    local_date_of_timestamp,
    parse_date_arg,
    parse_date_range,
)
from task_center.services.planner_summaries import _common as summaries_common
from task_center.services.redaction import redact_text
from task_center.storage.db import Database
from task_center.storage.models import Capture, PlannerEntry, PlannerSummary, Run
from task_center.timeutil import iso, now_iso
from task_center.weekutil import week_label

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
OVERVIEW_MAX_ITEMS = 5
SUMMARY_PREVIEW_CHARS = 200
OVERVIEW_PREVIEW_CHARS = 120
CARD_PREVIEW_CHARS = 120
DETAIL_DEFAULT_CHARS = 6000
DETAIL_MAX_CHARS = 20000
OVERVIEW_CATEGORIES = (
    "cards",
    "summaries",
    "captures",
    "runs",
    "requests",
    "deliveries",
    "files",
)


def _short(text: Any, limit: int = SUMMARY_PREVIEW_CHARS) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _paging(limit: int, offset: int) -> tuple[int, int]:
    clean_limit = max(1, min(int(limit), MAX_LIMIT))
    clean_offset = max(0, int(offset))
    return clean_limit, clean_offset


def _range_meta(start: Any, end: Any) -> dict[str, Any]:
    return {
        "start_date": start.isoformat() if start else None,
        "end_date": end.isoformat() if end else None,
    }


def _envelope(
    items: list[dict[str, Any]],
    *,
    total: int,
    limit: int,
    offset: int,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    offset_count = min(total, offset + len(items))
    data: dict[str, Any] = {
        "items": items,
        "total": total,
        "returned": len(items),
        "has_more": offset_count < total,
        "limit": limit,
        "offset": offset,
        "remaining": max(0, total - offset_count),
    }
    if data["has_more"]:
        data["next_offset"] = offset + len(items)
    if extra:
        data.update(extra)
    return data


async def _context_parts(
    context: dict[str, Any] | None,
) -> tuple[dict[str, Any], Database, Any, str]:
    ctx = context or {}
    db = ctx.get("db")
    if not isinstance(db, Database):
        raise RuntimeError("数据库上下文不可用")
    acting = await access.resolve_actor(db, ctx.get("actor"))
    target = str(ctx.get("owner_id") or acting.id)
    await access.assert_can_view(db, acting, target)
    return ctx, db, acting, target


def _config_from(context: dict[str, Any]) -> Config | None:
    raw = context.get("config")
    return raw if isinstance(raw, Config) else None


def _timezone_name(config: Config | None) -> str:
    return config.timezone if config is not None else "Asia/Shanghai"


def _detail_slice(
    content: str | None,
    *,
    offset: int,
    limit: int,
    total_chars: int | None = None,
    file_truncated: bool = False,
) -> dict[str, Any]:
    text = content or ""
    clean_offset = max(0, int(offset))
    clean_limit = max(1, min(int(limit), DETAIL_MAX_CHARS))
    total = len(text) if total_chars is None else max(total_chars, len(text))
    chunk = text[clean_offset : clean_offset + clean_limit]
    end = clean_offset + len(chunk)
    has_more = end < total
    return {
        "content": chunk,
        "content_offset": clean_offset,
        "content_limit": clean_limit,
        "returned_chars": len(chunk),
        "total_chars": total,
        "has_more": has_more,
        "next_offset": end if has_more else None,
        "file_truncated": file_truncated,
        "continuation_hint": (
            f"调用同一工具并传 offset={end} 继续读取" if has_more else "已读取全部内容"
        ),
    }


# ---------------------------------------------------------------------------
# Cards


def _card_item(entry: PlannerEntry) -> dict[str, Any]:
    date_label = week_label(planner_service.validate_entry_date(entry.entry_date))
    return {
        "id": entry.id,
        "entry_date": entry.entry_date,
        "date": entry.entry_date,
        "tag": entry.tag,
        "tag_display": planner_service.tag_label(entry.tag),
        "start_time": entry.start_time,
        "end_time": entry.end_time,
        "time_label": planner_service.time_label(entry),
        "summary": _short(entry.content, CARD_PREVIEW_CHARS),
        "updated_at": entry.updated_at,
        "route": f"/planner?week={date_label}",
    }


def _card_matches_tag(entry: PlannerEntry, clean_tag: str | None) -> bool:
    if clean_tag is None:
        return True
    if clean_tag in planner_service.TOP_TAGS:
        return entry.tag == clean_tag or entry.tag.startswith(clean_tag + "/")
    return entry.tag == clean_tag


async def list_cards_read(
    context: dict[str, Any] | None,
    *,
    start_date: Any = None,
    end_date: Any = None,
    tag: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    _ctx, db, _acting, target = await _context_parts(context)
    start, end = parse_date_range(start_date, end_date)
    clean_tag = planner_service.validate_tag_filter(tag)
    clean_limit, clean_offset = _paging(limit, offset)
    async with db.session() as session:
        statement = select(PlannerEntry).where(PlannerEntry.owner_id == target)
        if start is not None:
            statement = statement.where(PlannerEntry.entry_date >= start.isoformat())
        if end is not None:
            statement = statement.where(PlannerEntry.entry_date <= end.isoformat())
        statement = statement.order_by(
            PlannerEntry.entry_date.desc(), PlannerEntry.created_at.desc(), PlannerEntry.id.desc()
        )
        rows = list((await session.execute(statement)).scalars().all())
    filtered = [row for row in rows if _card_matches_tag(row, clean_tag)]
    total = len(filtered)
    page = filtered[clean_offset : clean_offset + clean_limit]
    return _envelope(
        [_card_item(item) for item in page],
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        extra={
            **_range_meta(start, end),
            "tag": clean_tag,
            "hint": "列表仅含摘要；用 get_card(card_id) 读取完整卡片内容",
        },
    )


async def get_card_read(
    context: dict[str, Any] | None,
    *,
    card_id: str,
    offset: int = 0,
    limit: int = DETAIL_DEFAULT_CHARS,
) -> dict[str, Any]:
    _ctx, db, acting, target = await _context_parts(context)
    entry = await planner_service.get_entry(db, card_id, actor=acting)
    if entry.owner_id != target:
        raise NotFoundError("周计划卡片不存在", code="planner_entry_not_found")
    data = planner_service.entry_dict(entry)
    sliced = _detail_slice(entry.content, offset=offset, limit=limit)
    return {
        "id": data["id"],
        "owner_id": data["owner_id"],
        "entry_date": data["entry_date"],
        "tag": data["tag"],
        "tag_display": data["tag_display"],
        "start_time": data["start_time"],
        "end_time": data["end_time"],
        "time_label": data["time_label"],
        "created_at": data["created_at"],
        "updated_at": data["updated_at"],
        "route": (
            f"/planner?week={week_label(planner_service.validate_entry_date(entry.entry_date))}"
        ),
        **sliced,
    }


# ---------------------------------------------------------------------------
# Summaries


def _summary_item(row: PlannerSummary, *, child_count: int = 0) -> dict[str, Any]:
    return {
        "id": row.id,
        "title": row.title,
        "period_kind": row.period_kind,
        "period_start": row.period_start,
        "period_end": row.period_end,
        "date": row.period_start,
        "period_label": data_period_label(row),
        "source": row.source,
        "source_label": summaries_common.SOURCE_LABELS.get(row.source, row.source),
        "parent_id": row.parent_id,
        "child_count": child_count,
        "updated_at": row.updated_at,
        "summary": _short(row.content, SUMMARY_PREVIEW_CHARS),
        "route": f"/summaries/{row.id}",
    }


def data_period_label(row: PlannerSummary) -> str:
    from task_center.services.planner import summary_period_label
    from task_center.weekutil import parse_date

    return summary_period_label(parse_date(row.period_start), parse_date(row.period_end))


async def list_summaries_read(
    context: dict[str, Any] | None,
    *,
    start_date: Any = None,
    end_date: Any = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    _ctx, db, _acting, target = await _context_parts(context)
    start, end = parse_date_range(start_date, end_date)
    clean_limit, clean_offset = _paging(limit, offset)
    filters: list[Any] = [PlannerSummary.owner_id == target]
    # Intersection with the requested date range (inclusive local dates).
    if start is not None:
        filters.append(PlannerSummary.period_end >= start.isoformat())
    if end is not None:
        filters.append(PlannerSummary.period_start <= end.isoformat())
    async with db.session() as session:
        total = int(
            (
                await session.execute(
                    select(func.count()).select_from(PlannerSummary).where(*filters)
                )
            ).scalar_one()
        )
        rows = list(
            (
                await session.execute(
                    select(PlannerSummary)
                    .where(*filters)
                    .order_by(
                        PlannerSummary.period_start.desc(),
                        PlannerSummary.period_end.desc(),
                        PlannerSummary.id.desc(),
                    )
                    .limit(clean_limit)
                    .offset(clean_offset)
                )
            )
            .scalars()
            .all()
        )
        child_counts: dict[str, int] = {}
        ids = [row.id for row in rows]
        if ids:
            count_rows = await session.execute(
                select(PlannerSummary.parent_id, func.count())
                .where(PlannerSummary.parent_id.in_(ids))
                .group_by(PlannerSummary.parent_id)
            )
            child_counts = {str(parent_id): int(count) for parent_id, count in count_rows.all()}
    items = [_summary_item(row, child_count=child_counts.get(row.id, 0)) for row in rows]
    return _envelope(
        items,
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        extra={
            **_range_meta(start, end),
            "hint": "列表仅含摘要；用 get_summary(summary_id) 读取正文（可读子总结或父总结）",
        },
    )


async def get_summary_read(
    context: dict[str, Any] | None,
    *,
    summary_id: str,
    offset: int = 0,
    limit: int = DETAIL_DEFAULT_CHARS,
) -> dict[str, Any]:
    _ctx, db, acting, target = await _context_parts(context)
    summary = await summaries_common.get_summary(db, summary_id, actor=acting)
    if summary.owner_id != target:
        raise NotFoundError("总结不存在", code="summary_not_found")
    data = summaries_common.summary_dict(summary)
    parent: dict[str, Any] | None = None
    if summary.parent_id:
        parent_row = await summaries_common.get_summary(db, summary.parent_id, actor=acting)
        if parent_row.owner_id == target:
            parent = {
                "id": parent_row.id,
                "title": parent_row.title,
                "period_start": parent_row.period_start,
                "period_end": parent_row.period_end,
                "route": f"/summaries/{parent_row.id}",
            }
    children: list[dict[str, Any]] = []
    async with db.session() as session:
        child_rows = list(
            (
                await session.execute(
                    select(PlannerSummary)
                    .where(PlannerSummary.owner_id == target)
                    .where(PlannerSummary.parent_id == summary.id)
                    .order_by(PlannerSummary.period_start)
                )
            )
            .scalars()
            .all()
        )
    for row in child_rows:
        children.append(
            {
                "id": row.id,
                "title": row.title,
                "period_start": row.period_start,
                "period_end": row.period_end,
                "route": f"/summaries/{row.id}",
            }
        )
    sliced = _detail_slice(summary.content, offset=offset, limit=limit)
    return {
        "id": data["id"],
        "owner_id": data["owner_id"],
        "title": data["title"],
        "period_kind": data["period_kind"],
        "period_start": data["period_start"],
        "period_end": data["period_end"],
        "period_label": data["period_label"],
        "source": data["source"],
        "source_label": data["source_label"],
        "parent_id": data["parent_id"],
        "parent": parent,
        "children": children,
        "generation": data["generation"],
        "ai_status": data["ai_status"],
        "created_at": data["created_at"],
        "updated_at": data["updated_at"],
        "route": f"/summaries/{summary.id}",
        "content_markdown": True,
        **sliced,
    }


# ---------------------------------------------------------------------------
# Captures


def _capture_item(row: Capture, tz_name: str) -> dict[str, Any]:
    local_date = local_date_of_timestamp(row.occurred_at, tz_name)
    return {
        "id": row.id,
        "title": row.title,
        "source": row.source,
        "status": row.status,
        "occurred_at": row.occurred_at,
        "date": local_date.isoformat() if local_date else None,
        "link": row.link,
        "summary": _short(row.body or row.title, SUMMARY_PREVIEW_CHARS),
        "created_at": row.created_at,
        "route": "/capture",
    }


async def list_captures_read(
    context: dict[str, Any] | None,
    *,
    status: str | None = None,
    start_date: Any = None,
    end_date: Any = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    ctx, db, _acting, target = await _context_parts(context)
    config = _config_from(ctx)
    tz_name = _timezone_name(config)
    start, end = parse_date_range(start_date, end_date)
    if status is not None and status not in captures_service.CAPTURE_STATUSES:
        raise ValidationError(f"无效捕获状态: {status!r}", code="invalid_capture_status")
    clean_limit, clean_offset = _paging(limit, offset)
    statement = select(Capture).where(Capture.owner_id == target)
    if status is not None:
        statement = statement.where(Capture.status == status)
    statement = statement.order_by(Capture.occurred_at.desc(), Capture.created_at.desc())
    async with db.session() as session:
        rows = list((await session.execute(statement)).scalars().all())
    filtered = [row for row in rows if in_date_range(row.occurred_at, start, end, tz_name)]
    total = len(filtered)
    page = filtered[clean_offset : clean_offset + clean_limit]
    items = [_capture_item(row, tz_name) for row in page]
    return _envelope(
        items,
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        extra={**_range_meta(start, end), "timezone": tz_name, "captures": items},
    )


# ---------------------------------------------------------------------------
# Runs


def _run_item(run: Run, tz_name: str) -> dict[str, Any]:
    local_date = local_date_of_timestamp(run.created_at, tz_name)
    return {
        "id": run.id,
        "script_name": run.script_name,
        "task_name": run.task_name,
        "status": run.status,
        "date": local_date.isoformat() if local_date else None,
        "created_at": run.created_at,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "duration_ms": run.duration_ms,
        "exit_code": run.exit_code,
        "summary": _short(
            redact_text(run.summary_text or "") or run.summary or "", SUMMARY_PREVIEW_CHARS
        ),
        "error_type": run.error_type,
        "error_message": _short(redact_text(run.error_message or ""), 160),
        "requested_from": run.requested_from,
        "route": f"/runs/{run.id}",
    }


async def list_runs_read(
    context: dict[str, Any] | None,
    *,
    start_date: Any = None,
    end_date: Any = None,
    limit: int = 10,
    offset: int = 0,
) -> dict[str, Any]:
    ctx, db, _acting, target = await _context_parts(context)
    config = _config_from(ctx)
    tz_name = _timezone_name(config)
    start, end = parse_date_range(start_date, end_date)
    clean_limit, clean_offset = _paging(limit, offset)
    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(Run)
                    .where(Run.owner_id == target)
                    .order_by(Run.created_at.desc(), Run.id.desc())
                )
            )
            .scalars()
            .all()
        )
    filtered = [row for row in rows if in_date_range(row.created_at, start, end, tz_name)]
    total = len(filtered)
    page = filtered[clean_offset : clean_offset + clean_limit]
    items = [_run_item(row, tz_name) for row in page]
    return _envelope(
        items,
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        extra={**_range_meta(start, end), "timezone": tz_name, "runs": items},
    )


# ---------------------------------------------------------------------------
# Requests and deliveries


def _compact_request(row: dict[str, Any], tz_name: str) -> dict[str, Any]:
    local_date = local_date_of_timestamp(row.get("created_at"), tz_name)
    return {
        "id": row.get("id"),
        "from_user_id": row.get("from_user_id"),
        "to_user_id": row.get("to_user_id"),
        "from_name": row.get("from_name"),
        "to_name": row.get("to_name"),
        "status": row.get("status"),
        "date": local_date.isoformat() if local_date else None,
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "finished_at": row.get("finished_at"),
        "summary": _short(
            row.get("instruction") or row.get("message") or "", SUMMARY_PREVIEW_CHARS
        ),
        "route": f"/requests/{row.get('id')}",
    }


async def list_requests_read(
    context: dict[str, Any] | None,
    *,
    box: str = "all",
    status: str | None = None,
    start_date: Any = None,
    end_date: Any = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    ctx, db, acting, target = await _context_parts(context)
    config = _config_from(ctx)
    tz_name = _timezone_name(config)
    start, end = parse_date_range(start_date, end_date)
    clean_limit, clean_offset = _paging(limit, offset)
    rows = await requests_service.list_requests(db, actor=acting, box=box, status=status)
    scoped = [
        row for row in rows if row.get("from_user_id") == target or row.get("to_user_id") == target
    ]
    filtered = [row for row in scoped if in_date_range(row.get("created_at"), start, end, tz_name)]
    total = len(filtered)
    page = filtered[clean_offset : clean_offset + clean_limit]
    items = [_compact_request(row, tz_name) for row in page]
    return _envelope(
        items,
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        extra={**_range_meta(start, end), "timezone": tz_name, "requests": items},
    )


def _compact_delivery(row: dict[str, Any], tz_name: str) -> dict[str, Any]:
    local_date = local_date_of_timestamp(row.get("created_at"), tz_name)
    raw_copy = row.get("copy")
    copy: dict[str, Any] = raw_copy if isinstance(raw_copy, dict) else {}
    return {
        "id": row.get("id"),
        "kind": row.get("kind"),
        "source_owner": row.get("source_owner"),
        "target_owner": row.get("target_owner"),
        "date": local_date.isoformat() if local_date else None,
        "created_at": row.get("created_at"),
        "copy_id": copy.get("id"),
        "summary": _short(copy.get("title") or "", SUMMARY_PREVIEW_CHARS),
        "route": f"/deliveries/{row.get('id')}",
    }


def _compact_copy(row: dict[str, Any], tz_name: str) -> dict[str, Any]:
    local_date = local_date_of_timestamp(row.get("created_at"), tz_name)
    return {
        "id": row.get("id"),
        "kind": row.get("kind"),
        "title": row.get("title"),
        "source_owner": row.get("source_owner"),
        "date": local_date.isoformat() if local_date else None,
        "created_at": row.get("created_at"),
        "summary": _short(row.get("title") or row.get("body") or "", SUMMARY_PREVIEW_CHARS),
        "route": f"/deliveries/copy/{row.get('id')}",
    }


async def list_deliveries_read(
    context: dict[str, Any] | None,
    *,
    box: str = "all",
    kind: str | None = None,
    start_date: Any = None,
    end_date: Any = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    ctx, db, acting, target = await _context_parts(context)
    config = _config_from(ctx)
    tz_name = _timezone_name(config)
    start, end = parse_date_range(start_date, end_date)
    clean_limit, clean_offset = _paging(limit, offset)
    deliveries = await delivery.list_deliveries(db, acting, box=box, owner_id=target, kind=kind)
    copies = await delivery.list_copies(db, acting, owner_id=target, kind=kind)
    filtered_deliveries = [
        row for row in deliveries if in_date_range(row.get("created_at"), start, end, tz_name)
    ]
    filtered_copies = [
        row for row in copies if in_date_range(row.get("created_at"), start, end, tz_name)
    ]
    total = len(filtered_deliveries)
    page = filtered_deliveries[clean_offset : clean_offset + clean_limit]
    delivery_items = [_compact_delivery(row, tz_name) for row in page]
    copy_page = filtered_copies[clean_offset : clean_offset + clean_limit]
    copy_items = [_compact_copy(row, tz_name) for row in copy_page]
    return _envelope(
        delivery_items,
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        extra={
            **_range_meta(start, end),
            "timezone": tz_name,
            "deliveries": delivery_items,
            "copies": copy_items,
            "copies_total": len(filtered_copies),
            "copies_returned": len(copy_items),
            "copies_has_more": (clean_offset + len(copy_items)) < len(filtered_copies),
        },
    )


# ---------------------------------------------------------------------------
# Files


def _file_roots(config: Config, upload_roots: tuple[Path, ...]) -> list[dict[str, Any]]:
    return artifacts.roots(config, upload_roots=upload_roots)


def _walk_root(
    root: Path,
    *,
    is_upload_root: bool,
    upload_roots: tuple[Path, ...],
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    base = root.expanduser().resolve()
    if not base.is_dir():
        return results
    for current, dirs, files in os.walk(base, followlinks=False):
        dirs[:] = sorted(
            (name for name in dirs if not name.startswith(".")),
            key=str.casefold,
        )
        current_path = Path(current)
        for filename in sorted(files, key=str.casefold):
            if filename.startswith("."):
                continue
            candidate = current_path / filename
            try:
                resolved = candidate.resolve(strict=False)
            except OSError:
                continue
            try:
                resolved.relative_to(base)
            except ValueError:
                continue
            if not resolved.is_file():
                continue
            suffix = resolved.suffix.lower()
            in_upload = (
                any(_is_within(resolved, upload_root) for upload_root in upload_roots)
                or is_upload_root
            )
            allowed = uploads.DOCUMENT_SUFFIXES if in_upload else artifacts.PREVIEW_SUFFIXES
            if suffix not in allowed:
                continue
            try:
                stat = resolved.stat()
            except OSError:
                continue
            results.append(
                {
                    "name": resolved.name,
                    "path": str(resolved),
                    "relative": _relative(base, resolved),
                    "suffix": suffix,
                    "size": stat.st_size,
                    "mtime": iso_from_epoch(stat.st_mtime),
                    "mtime_epoch": stat.st_mtime,
                    "source": "upload" if in_upload else "artifact",
                    "is_upload": in_upload,
                    "type": _file_type(suffix),
                    "previewable": suffix in artifacts.PREVIEW_SUFFIXES,
                }
            )
    return results


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _relative(root: Path, path: Path) -> str:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return path.name
    text = str(relative)
    return text if text != "." else ""


def _file_type(suffix: str) -> str:
    if suffix in uploads.MARKDOWN_SUFFIXES:
        return "markdown"
    if suffix in artifacts.PREVIEW_SUFFIXES:
        return "text"
    return "binary_document"


def iso_from_epoch(value: float) -> str:
    from datetime import UTC, datetime

    return iso(datetime.fromtimestamp(value, UTC)) or ""


def _iso_local_date(value: Any, tz_name: str) -> str | None:
    local_date = local_date_of_timestamp(value, tz_name)
    return local_date.isoformat() if local_date else None


def _file_route(config: Config, path: str, suffix: str) -> str:
    action = "view" if suffix in artifacts.PREVIEW_SUFFIXES else "download"
    return artifacts.artifact_url_for_path(config, path, action=action)


async def _file_access_scope(
    context: dict[str, Any] | None,
) -> tuple[dict[str, Any], Database, Any, str, Config, tuple[Path, ...]]:
    ctx, db, acting, target = await _context_parts(context)
    config = _config_from(ctx)
    if config is None:
        raise RuntimeError("配置上下文不可用")
    owners = await access.readable_owner_ids(db, acting)
    admin = await access.ensure_default_admin(db)
    upload_roots = tuple(
        uploads.scoped_upload_dirs(config, owners, legacy_admin_id=admin.id, create=False)
    )
    return ctx, db, acting, target, config, upload_roots


async def list_files_read(
    context: dict[str, Any] | None,
    *,
    search: str | None = None,
    start_date: Any = None,
    end_date: Any = None,
    suffix: str | None = None,
    limit: int = DEFAULT_LIMIT,
    offset: int = 0,
) -> dict[str, Any]:
    _ctx, _db, _acting, _target, config, upload_roots = await _file_access_scope(context)
    tz_name = _timezone_name(config)
    start, end = parse_date_range(start_date, end_date)
    clean_limit, clean_offset = _paging(limit, offset)
    clean_search = (search or "").strip().casefold()
    clean_suffix = (suffix or "").strip().lower()
    if clean_suffix and not clean_suffix.startswith("."):
        clean_suffix = "." + clean_suffix
    upload_root_set = set(upload_roots)
    seen: set[str] = set()
    collected: list[dict[str, Any]] = []
    for root_info in _file_roots(config, upload_roots):
        root_path = Path(str(root_info.get("path") or ""))
        is_upload_root = root_path in upload_root_set
        for item in _walk_root(root_path, is_upload_root=is_upload_root, upload_roots=upload_roots):
            item_path = str(item["path"])
            if item_path in seen:
                continue
            seen.add(item_path)
            if clean_suffix and item["suffix"] != clean_suffix:
                continue
            if clean_search and clean_search not in (
                f"{item['name']} {item['relative']}".casefold()
            ):
                continue
            if not in_date_range(item["mtime"], start, end, tz_name):
                continue
            collected.append(item)
    collected.sort(key=lambda item: (float(item["mtime_epoch"]), str(item["path"])), reverse=True)
    total = len(collected)
    page = collected[clean_offset : clean_offset + clean_limit]
    items: list[dict[str, Any]] = []
    for item in page:
        suffix_value = str(item["suffix"])
        ref = artifacts.reference_for_path(config, str(item["path"]))
        items.append(
            {
                "name": item["name"],
                "path": item["path"],
                "relative": item["relative"],
                "root_id": (ref or {}).get("root_id", ""),
                "suffix": suffix_value,
                "type": item["type"],
                "size": item["size"],
                "mtime": item["mtime"],
                "date": _iso_local_date(item["mtime"], tz_name),
                "source": item["source"],
                "previewable": item["previewable"],
                "route": _file_route(config, str(item["path"]), suffix_value),
            }
        )
    return _envelope(
        items,
        total=total,
        limit=clean_limit,
        offset=clean_offset,
        extra={
            **_range_meta(start, end),
            "timezone": tz_name,
            "search": search or "",
            "suffix": clean_suffix or None,
            "hint": (
                "文件列表只含元数据；用 read_file(path, offset?, limit?) 读取文本摘录"
                "（PDF/二进制文档正文读取依赖 #25 阅读器能力）"
            ),
        },
    )


async def read_file_read(
    context: dict[str, Any] | None,
    *,
    path: str,
    offset: int = 0,
    limit: int = 4000,
) -> dict[str, Any]:
    _ctx, _db, _acting, _target, config, upload_roots = await _file_access_scope(context)
    raw_path = (path or "").strip()
    if not raw_path:
        raise ValidationError("path 不能为空", code="invalid_artifact_path")
    try:
        artifact = artifacts.read_artifact(config, raw_path, upload_roots=upload_roots)
    except ValidationError as exc:
        if exc.code == "unsupported_artifact":
            raise ValidationError(
                "暂不支持读取该类型正文"
                f"（PDF/二进制文档正文读取依赖 #25 阅读器能力）: {exc.message}",
                code="unsupported_document_body",
            ) from exc
        raise
    if artifact.get("is_binary"):
        raise ValidationError(
            "暂不支持读取 PDF/二进制文档正文（依赖 #25 阅读器能力）；可先用 list_files 查看元数据",
            code="unsupported_document_body",
        )
    content = str(artifact.get("content") or "")
    sliced = _detail_slice(
        content,
        offset=offset,
        limit=limit,
        total_chars=len(content),
        file_truncated=bool(artifact.get("truncated")),
    )
    if sliced["file_truncated"] and not sliced["has_more"]:
        sliced["continuation_hint"] = (
            f"文件超过文件中心预览上限（{config.artifact_max_bytes} 字节），"
            "仅能读取前段内容（可下载完整文件或等待 #25 阅读器能力）"
        )
    return {
        "path": artifact["path"],
        "relative": artifact.get("relative") or "",
        "root_id": artifact.get("root_id") or "",
        "name": artifact["name"],
        "suffix": artifact["suffix"],
        "size": artifact["size"],
        "mtime": artifact["mtime"],
        "source": artifact["source"],
        "is_upload": artifact["is_upload"],
        "route": _file_route(config, str(artifact["path"]), str(artifact["suffix"])),
        **sliced,
    }


# ---------------------------------------------------------------------------
# Overview


def _overview_range(
    config: Config | None,
    start_date: Any,
    end_date: Any,
    *,
    turn_date_context: dict[str, Any] | None = None,
) -> tuple[Any, Any, str]:
    tz_name = _timezone_name(config)
    start = parse_date_arg(start_date, "start_date")
    end = parse_date_arg(end_date, "end_date")
    context = (
        turn_date_context if isinstance(turn_date_context, dict) else build_date_context(tz_name)
    )
    if start is None and end is None:
        from task_center.weekutil import parse_date

        start = parse_date(context["recent7_start"])
        end = parse_date(context["recent7_end"])
    elif start is None and end is not None:
        start = end - timedelta(days=6)
    elif end is None and start is not None:
        from task_center.weekutil import parse_date

        end = parse_date(context["local_date"])
    if start is not None and end is not None and start > end:
        raise ValidationError(
            f"无效日期范围: start_date={start.isoformat()} 晚于 end_date={end.isoformat()}"
            "（invalid_date_range）",
            code="invalid_date_range",
        )
    return start, end, tz_name


def _overview_entry(
    item: dict[str, Any], *, summary_limit: int = OVERVIEW_PREVIEW_CHARS
) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "date": item.get("date") or item.get("entry_date") or item.get("period_start"),
        "summary": _short(item.get("summary") or item.get("title") or "", summary_limit),
        "route": item.get("route"),
        "path": item.get("path"),
    }


def _overview_category(
    items: list[dict[str, Any]], total: int, *, max_items: int = OVERVIEW_MAX_ITEMS
) -> dict[str, Any]:
    selected = items[:max_items]
    remaining = max(0, total - len(selected))
    return {
        "total": total,
        "returned": len(selected),
        "has_more": remaining > 0,
        "remaining": remaining,
        "items": selected,
    }


async def activity_overview_read(
    context: dict[str, Any] | None,
    *,
    start_date: Any = None,
    end_date: Any = None,
    max_items: int = OVERVIEW_MAX_ITEMS,
) -> dict[str, Any]:
    ctx, _db, _acting, _target = await _context_parts(context)
    config = _config_from(ctx)
    start, end, tz_name = _overview_range(
        config,
        start_date,
        end_date,
        turn_date_context=ctx.get("date_context")
        if isinstance(ctx.get("date_context"), dict)
        else None,
    )
    start_text = start.isoformat() if start else None
    end_text = end.isoformat() if end else None
    limit = max(1, min(int(max_items), OVERVIEW_MAX_ITEMS))

    cards = await list_cards_read(
        context, start_date=start_text, end_date=end_text, limit=limit, offset=0
    )
    summaries = await list_summaries_read(
        context, start_date=start_text, end_date=end_text, limit=limit, offset=0
    )
    captures = await list_captures_read(
        context, start_date=start_text, end_date=end_text, limit=limit, offset=0
    )
    runs = await list_runs_read(
        context, start_date=start_text, end_date=end_text, limit=limit, offset=0
    )
    requests = await list_requests_read(
        context, start_date=start_text, end_date=end_text, limit=limit, offset=0
    )
    deliveries = await list_deliveries_read(
        context, start_date=start_text, end_date=end_text, limit=limit, offset=0
    )
    files = await list_files_read(
        context, start_date=start_text, end_date=end_text, limit=limit, offset=0
    )

    raw_categories: dict[str, tuple[list[dict[str, Any]], int, str]] = {
        "cards": (cards["items"], int(cards["total"]), "list_cards"),
        "summaries": (summaries["items"], int(summaries["total"]), "list_summaries"),
        "captures": (captures["items"], int(captures["total"]), "get_captures"),
        "runs": (runs["items"], int(runs["total"]), "get_recent_runs"),
        "requests": (requests["items"], int(requests["total"]), "list_requests"),
        "deliveries": (deliveries["items"], int(deliveries["total"]), "list_deliveries"),
        "files": (files["items"], int(files["total"]), "list_files"),
    }
    categories: dict[str, Any] = {}
    totals: dict[str, int] = {}
    for name, (items, total, list_tool) in raw_categories.items():
        category = _overview_category(
            [_overview_entry(item) for item in items], total, max_items=limit
        )
        category["list_tool"] = list_tool
        categories[name] = category
        totals[name] = total
    return {
        "timezone": tz_name,
        "start_date": start_text,
        "end_date": end_text,
        "generated_at": now_iso(),
        "max_items_per_category": limit,
        "totals": totals,
        "total_items": sum(totals.values()),
        "categories": categories,
        "note": (
            "每类最多返回 "
            f"{limit} 个代表项；has_more=true 时 remaining 表示该类剩余条数，"
            "请用对应列表/详情工具按日期分页继续读取；不包含正文/运行参数/文件内容"
        ),
        "hint": "需要完整内容时用 get_card / get_summary / read_file 等详情工具",
    }


__all__ = [
    "OVERVIEW_CATEGORIES",
    "activity_overview_read",
    "get_card_read",
    "get_summary_read",
    "list_captures_read",
    "list_cards_read",
    "list_deliveries_read",
    "list_files_read",
    "list_requests_read",
    "list_runs_read",
    "list_summaries_read",
    "read_file_read",
]
