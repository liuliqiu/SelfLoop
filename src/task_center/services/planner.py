"""Weekly planner cards and deterministic Markdown rendering."""

from __future__ import annotations

import re
import secrets
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from task_center.config import Config
from task_center.errors import NotFoundError, ValidationError
from task_center.markdown import render_markdown
from task_center.services import access, planner_metrics
from task_center.services.auth import AuthUser
from task_center.storage.db import Database
from task_center.storage.models import PlannerEntry, PlannerSummary
from task_center.timeutil import now_iso
from task_center.weekutil import (
    WEEKDAY_LABELS,
    days_between,
    parse_date,
    parse_week_label,
    shift_week,
    week_days,
    week_end,
    week_label,
    week_start,
)

TOP_TAGS = {"work": "工作", "life": "生活"}
TOP_TAG_ALIASES = {
    "work": "work",
    "工作": "work",
    "life": "life",
    "生活": "life",
}
KIND_LABELS = {
    "week": "周总结",
    "month": "月总结",
    "quarter": "季度总结",
    "year": "年度总结",
    "custom": "自定义总结",
}
SOURCE_LABELS = {"cards": "周卡片", "children": "子总结", "manual": "手动"}
GENERATION_LABELS = {"ai": "AI 汇总", "rules": "规则汇总", "manual": "手动"}

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_GARMIN_RUN_MARKER_LINES = {"<!-- garmin:run -->", "<!-- /garmin:run -->"}


def strip_garmin_run_marker_lines(text: str) -> tuple[str, int]:
    """Remove only standalone Garmin run marker lines, preserving everything else."""

    kept: list[str] = []
    removed = 0
    for line in text.splitlines(keepends=True):
        if line.strip() in _GARMIN_RUN_MARKER_LINES:
            removed += 1
            continue
        kept.append(line)
    return "".join(kept), removed


def normalize_tag(raw: str) -> str:
    """Normalize a slash-separated tag path such as ``生活/开发``."""
    text = raw.strip()
    if not text:
        raise ValidationError("标签不能为空", code="invalid_tag")
    parts = [part.strip() for part in text.split("/")]
    if len(parts) > 2 or any(not part for part in parts):
        raise ValidationError(
            "标签格式应为 工作/子标签 或 生活/子标签（也可使用 work/life）",
            code="invalid_tag",
        )
    top = TOP_TAG_ALIASES.get(parts[0]) or TOP_TAG_ALIASES.get(parts[0].lower())
    if top is None:
        raise ValidationError(
            "tag 必须是 工作、生活、work 或 life，并用 / 追加可选子标签",
            code="invalid_tag",
        )
    if len(parts) == 1:
        return top
    sub = parts[1]
    if len(sub) > 40:
        raise ValidationError("子标签不能超过 40 个字符", code="invalid_tag")
    if any(ord(ch) < 32 for ch in sub):
        raise ValidationError("子标签不能包含控制字符", code="invalid_tag")
    return f"{top}/{sub}"


def validate_tag(raw: str) -> str:
    return normalize_tag(raw)


def tag_parts(tag: str) -> tuple[str, str | None]:
    top, _, sub = tag.partition("/")
    return top, sub or None


def tag_label(tag: str) -> str:
    top, sub = tag_parts(tag)
    label = TOP_TAGS.get(top, top)
    return f"{label}/{sub}" if sub else label


def validate_tag_filter(raw: str | None) -> str | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    return normalize_tag(text)


def validate_entry_date(raw: str) -> date:
    try:
        return parse_date(raw)
    except ValueError as exc:
        raise ValidationError(str(exc), code="invalid_date") from exc


def validate_time(raw: str, field: str, *, allow_end_of_day: bool = False) -> str | None:
    text = raw.strip()
    if not text:
        return None
    if allow_end_of_day and text == "24:00":
        return text
    if not _TIME_RE.match(text):
        raise ValidationError(f"{field}必须是 HH:MM", code="invalid_time")
    return text


def validate_time_range(start: str | None, end: str | None) -> tuple[str | None, str | None]:
    if (start is None) != (end is None):
        raise ValidationError("开始时间和结束时间必须同时填写或同时留空", code="invalid_time")
    if start and end and start >= end:
        raise ValidationError("开始时间必须早于结束时间", code="invalid_time")
    return start, end


def validate_content(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise ValidationError("内容不能为空", code="invalid_content")
    if len(text) > 20000:
        raise ValidationError("内容不能超过 20000 个字符", code="invalid_content")
    if "\x00" in text:
        raise ValidationError("内容不能包含 NUL", code="invalid_content")
    return text


def local_today(config: Config, now: datetime | None = None) -> date:
    zone = ZoneInfo(config.timezone)
    moment = now or datetime.now(zone)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=zone)
    return moment.astimezone(zone).date()


def time_label(entry: PlannerEntry | dict[str, Any]) -> str:
    start = entry["start_time"] if isinstance(entry, dict) else entry.start_time
    end = entry["end_time"] if isinstance(entry, dict) else entry.end_time
    if not start or not end:
        return ""
    return f"{start}–{end}"


def entry_dict(entry: PlannerEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "owner_id": entry.owner_id,
        "actor_id": entry.actor_id,
        "entry_date": entry.entry_date,
        "tag": entry.tag,
        "tag_display": tag_label(entry.tag),
        "start_time": entry.start_time,
        "end_time": entry.end_time,
        "time_label": time_label(entry),
        "content": entry.content,
        "content_html": render_markdown(entry.content),
        "source": dict(entry.source or {}),
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
    }


def entry_sort_key(entry: PlannerEntry) -> tuple[int, str, str]:
    return (0 if entry.start_time else 1, entry.start_time or "", entry.created_at)


def _read_owner_ids(actor: AuthUser, owner_ids: list[str] | None) -> list[str] | None:
    return owner_ids


async def _scope_ids(
    db: Database, actor: AuthUser | None, owner_ids: list[str] | None
) -> tuple[AuthUser, list[str]]:
    acting = await access.resolve_actor(db, actor)
    if owner_ids is not None:
        return acting, owner_ids
    return acting, await access.readable_owner_ids(db, acting)


async def get_entry(
    db: Database,
    entry_id: str,
    *,
    actor: AuthUser | None = None,
    for_write: bool = False,
) -> PlannerEntry:
    acting = await access.resolve_actor(db, actor)
    async with db.session() as session:
        entry = await session.get(PlannerEntry, entry_id)
    if entry is None:
        raise NotFoundError("周计划卡片不存在", code="planner_entry_not_found")
    if for_write:
        await access.assert_can_write(db, acting, entry.owner_id)
    else:
        await access.assert_can_view(db, acting, entry.owner_id)
    return entry


async def create_entry(
    db: Database,
    *,
    entry_date: str,
    tag: str,
    start_time: str | None,
    end_time: str | None,
    content: str,
    source: dict[str, Any] | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    parsed_date = validate_entry_date(entry_date)
    clean_tag = validate_tag(tag)
    start = validate_time(start_time or "", "开始时间")
    end = validate_time(end_time or "", "结束时间", allow_end_of_day=True)
    start, end = validate_time_range(start, end)
    clean_content = validate_content(content)
    now = now_iso()
    entry = PlannerEntry(
        id=f"pe_{secrets.token_hex(8)}",
        owner_id=acting.id,
        actor_id=acting.id,
        entry_date=parsed_date.isoformat(),
        tag=clean_tag,
        start_time=start,
        end_time=end,
        content=clean_content,
        source=dict(source or {}),
        created_at=now,
        updated_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(entry)
        await session.commit()
    return entry_dict(entry)


async def update_entry(
    db: Database,
    entry_id: str,
    *,
    entry_date: str,
    tag: str,
    start_time: str | None,
    end_time: str | None,
    content: str,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    parsed_date = validate_entry_date(entry_date)
    clean_tag = validate_tag(tag)
    start = validate_time(start_time or "", "开始时间")
    end = validate_time(end_time or "", "结束时间", allow_end_of_day=True)
    start, end = validate_time_range(start, end)
    clean_content = validate_content(content)
    async with db.write_lock, db.session() as session:
        entry = await session.get(PlannerEntry, entry_id)
        if entry is None:
            raise NotFoundError("周计划卡片不存在", code="planner_entry_not_found")
        await access.assert_can_write(db, acting, entry.owner_id)
        entry.entry_date = parsed_date.isoformat()
        entry.tag = clean_tag
        entry.start_time = start
        entry.end_time = end
        entry.content = clean_content
        entry.actor_id = acting.id
        entry.updated_at = now_iso()
        await session.commit()
    return entry_dict(entry)


async def move_entry(
    db: Database,
    entry_id: str,
    *,
    entry_date: str,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    """Move a card to another day without touching its other fields."""
    acting = await access.resolve_actor(db, actor)
    parsed_date = validate_entry_date(entry_date)
    async with db.write_lock, db.session() as session:
        entry = await session.get(PlannerEntry, entry_id)
        if entry is None:
            raise NotFoundError("周计划卡片不存在", code="planner_entry_not_found")
        await access.assert_can_write(db, acting, entry.owner_id)
        if entry.entry_date != parsed_date.isoformat():
            entry.entry_date = parsed_date.isoformat()
            entry.actor_id = acting.id
            entry.updated_at = now_iso()
            await session.commit()
    return entry_dict(entry)


async def delete_entry(db: Database, entry_id: str, *, actor: AuthUser | None = None) -> str:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        entry = await session.get(PlannerEntry, entry_id)
        if entry is None:
            raise NotFoundError("周计划卡片不存在", code="planner_entry_not_found")
        await access.assert_can_write(db, acting, entry.owner_id)
        entry_date = entry.entry_date
        await session.delete(entry)
        await session.commit()
    return entry_date


async def list_week_entries(
    db: Database,
    start: date,
    *,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> list[PlannerEntry]:
    _acting, owners = await _scope_ids(db, actor, owner_ids)
    end = start + timedelta(days=6)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerEntry)
            .where(PlannerEntry.owner_id.in_(owners))
            .where(PlannerEntry.entry_date >= start.isoformat())
            .where(PlannerEntry.entry_date <= end.isoformat())
            .order_by(PlannerEntry.entry_date, PlannerEntry.created_at)
        )
        return list(result.scalars())


async def list_entries_between(
    db: Database,
    *,
    owner_id: str,
    start_date: date,
    end_date: date,
) -> list[dict[str, Any]]:
    """List one owner's planner cards inside an inclusive date range."""
    async with db.session() as session:
        result = await session.execute(
            select(PlannerEntry)
            .where(PlannerEntry.owner_id == owner_id)
            .where(PlannerEntry.entry_date >= start_date.isoformat())
            .where(PlannerEntry.entry_date <= end_date.isoformat())
            .order_by(PlannerEntry.entry_date, PlannerEntry.created_at)
        )
        return [entry_dict(entry) for entry in result.scalars()]


async def tag_options(
    db: Database,
    *,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> dict[str, Any]:
    _acting, owners = await _scope_ids(db, actor, owner_ids)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerEntry.tag, func.count())
            .where(PlannerEntry.owner_id.in_(owners))
            .group_by(PlannerEntry.tag)
        )
        counts = {str(tag): int(count) for tag, count in result.all()}
    tops: list[dict[str, Any]] = []
    subtags: list[dict[str, Any]] = []
    for top, label in TOP_TAGS.items():
        top_count = sum(
            count for tag, count in counts.items() if tag == top or tag.startswith(top + "/")
        )
        children = []
        for tag in sorted(counts):
            if tag.startswith(top + "/"):
                _, sub = tag_parts(tag)
                children.append({"value": tag, "label": sub or tag, "count": counts[tag]})
                subtags.append({"value": tag, "label": tag_label(tag), "count": counts[tag]})
        tops.append(
            {
                "value": top,
                "label": label,
                "count": top_count,
                "subtags": children,
            }
        )
    return {"tops": tops, "subtags": subtags, "counts": counts}


def build_tag_chips(
    entries: list[PlannerEntry],
    *,
    week: str,
    selected: str | None = None,
) -> list[dict[str, Any]]:
    """Return page-local tag chips, including top tags and their subtags."""
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry.tag] = counts.get(entry.tag, 0) + 1
    chips: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(value: str, label: str, count: int) -> None:
        active = value == selected
        href = f"/planner?week={week}"
        if not active:
            href += f"&tag={quote(value)}"
        chips.append(
            {
                "value": value,
                "label": label,
                "count": count,
                "active": active,
                "href": href,
            }
        )
        seen.add(value)

    for top, label in TOP_TAGS.items():
        top_count = sum(
            count for tag, count in counts.items() if tag == top or tag.startswith(top + "/")
        )
        if top_count:
            add(top, label, top_count)
        for tag in sorted(counts):
            if tag.startswith(top + "/"):
                _, sub = tag_parts(tag)
                add(tag, f"{label} · {sub}" if sub else tag, counts[tag])
    if selected and selected not in seen:
        add(selected, tag_label(selected), 0)
    return chips


async def week_view(
    db: Database,
    config: Config,
    *,
    start: date,
    tag: str | None = None,
    now: datetime | None = None,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> dict[str, Any]:
    acting, owners = await _scope_ids(db, actor, owner_ids)
    clean_tag = validate_tag_filter(tag)
    end = start + timedelta(days=6)
    async with db.session() as session:
        result = await session.execute(
            select(PlannerEntry)
            .where(PlannerEntry.owner_id.in_(owners))
            .where(PlannerEntry.entry_date >= start.isoformat())
            .where(PlannerEntry.entry_date <= end.isoformat())
            .order_by(PlannerEntry.entry_date, PlannerEntry.created_at)
        )
        all_entries = sorted(result.scalars(), key=entry_sort_key)
        summary = await session.scalar(
            select(PlannerSummary).where(
                PlannerSummary.owner_id == acting.id,
                PlannerSummary.period_start == start.isoformat(),
                PlannerSummary.period_end == end.isoformat(),
            )
        )
    if clean_tag is None:
        entries = all_entries
    elif clean_tag in TOP_TAGS:
        entries = [
            entry
            for entry in all_entries
            if entry.tag == clean_tag or entry.tag.startswith(clean_tag + "/")
        ]
    else:
        entries = [entry for entry in all_entries if entry.tag == clean_tag]
    by_day: dict[str, list[dict[str, Any]]] = {day.isoformat(): [] for day in week_days(start)}
    for entry in entries:
        by_day.setdefault(entry.entry_date, []).append(entry_dict(entry))
    today = local_today(config, now)
    options = await tag_options(db, owner_ids=owners)
    week = week_label(start)
    week_metrics = await planner_metrics.resolve_week_metrics(db, start, actor=acting)
    days = []
    for offset, day in enumerate(week_days(start)):
        days.append(
            {
                "date": day.isoformat(),
                "weekday": WEEKDAY_LABELS[offset],
                "short_date": f"{day.month:02d}-{day.day:02d}",
                "is_today": day == today,
                "entries": by_day.get(day.isoformat(), []),
            }
        )
    tag_query = f"&tag={quote(clean_tag)}" if clean_tag else ""
    summary_data = None
    if summary is not None:
        summary_data = {"id": summary.id, "title": summary.title}
    return {
        "week_label": week,
        "week_start": start.isoformat(),
        "week_end": end.isoformat(),
        "prev_week": shift_week(week, -1),
        "next_week": shift_week(week, 1),
        "current_week": week_label(today),
        "is_current": start == week_start(today),
        "is_ended": end < today,
        "today": today.isoformat(),
        "days": days,
        "entries": [entry_dict(entry) for entry in entries],
        "entry_count": len(entries),
        "tag": clean_tag or "",
        "tag_label": tag_label(clean_tag) if clean_tag else "",
        "tag_query": tag_query,
        "metrics": {
            "weight_kg": week_metrics.get("weight_kg"),
            "commute_km": week_metrics.get("commute_km"),
            "workdays": week_metrics.get("manual_work_days"),
        },
        "tag_options": options,
        "tag_chips": build_tag_chips(all_entries, week=week, selected=clean_tag),
        "blank_form": {
            "entry_date": today.isoformat(),
            "tag_input": tag_label("work"),
            "start_time": "",
            "end_time": "",
            "content": "",
        },
        "summary": summary_data,
    }


def demote_headings(text: str, levels: int = 4) -> str:
    lines: list[str] = []
    in_fence = False
    fence = ""
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence = marker
            elif marker == fence:
                in_fence = False
                fence = ""
            lines.append(line)
            continue
        if not in_fence:
            match = re.match(r"^(#{1,6})(\s+.*)$", line)
            if match:
                new_level = min(6, len(match.group(1)) + levels)
                line = "#" * new_level + match.group(2)
        lines.append(line)
    return "\n".join(lines)


def build_weekly_content(
    title: str,
    start: date,
    end: date,
    entries: list[PlannerEntry],
    *,
    timezone: str = "Asia/Shanghai",
    metrics: dict[str, Any] | None = None,
    source_content: str | None = None,
    health_data: dict[str, Any] | None = None,
    review_section_lines: list[str] | None = None,
) -> str:
    del timezone
    collected = planner_metrics.collect_week_metrics_from_manual(entries, metrics)
    conflicts = planner_metrics.verify_metrics(collected, source_content or "")
    lines = [f"# {title}", "", f"> {start.isoformat()} ~ {end.isoformat()}", ""]
    week_data = planner_metrics.render_week_data_section(
        collected,
        conflicts,
        health_data=health_data,
        include_health=review_section_lines is None,
    )
    if review_section_lines:
        week_data = [*week_data[:-1], *review_section_lines, *week_data[-1:]]
    lines.extend(week_data)
    grouped: dict[str, dict[str, list[PlannerEntry]]] = {}
    for entry in entries:
        top, sub = tag_parts(entry.tag)
        grouped.setdefault(top, {}).setdefault(sub or "", []).append(entry)
    for top, label in TOP_TAGS.items():
        if top not in grouped:
            continue
        lines.append(f"## {label}")
        lines.append("")
        for sub in sorted(grouped[top]):
            items = grouped[top][sub]
            if sub:
                lines.append(f"### {sub}")
                lines.append("")
            for entry in items:
                day = parse_date(entry.entry_date)
                heading = f"#### {day.month:02d}-{day.day:02d} {WEEKDAY_LABELS[day.weekday()]}"
                if entry.start_time and entry.end_time:
                    heading += f" {entry.start_time}–{entry.end_time}"
                lines.append(heading)
                lines.append("")
                content = strip_garmin_run_marker_lines(entry.content)[0]
                lines.append(demote_headings(content, 4))
                lines.append("")
    if not entries:
        lines.append("_本周没有卡片。_")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def week_period(start: date) -> tuple[date, date]:
    return start, week_end(start)


def summary_period_label(start: date, end: date) -> str:
    days = days_between(start, end)
    return f"{start.isoformat()} ~ {end.isoformat()} ({days} 天)"


def resolve_week_label(week: str | None, date_value: str | None, config: Config) -> date:
    if date_value:
        return week_start(parse_date(date_value))
    if week:
        return parse_week_label(week)
    return week_start(local_today(config))
