"""Previous-report history and novelty detection."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .report_paths import legacy_report_stem, report_stem
from .report_types import HistoryEntry, HistoryTrace, ItemTrace
from .urls import canonicalize_url, title_key


def load_history(
    history_dirs: Sequence[Path],
    current_week: str,
    *,
    weeks: int = 12,
) -> HistoryTrace:
    history = HistoryTrace()
    if weeks <= 0:
        return history
    history.weeks = previous_weeks(current_week, weeks)
    for week in history.weeks:
        path = _find_report(history_dirs, week)
        if path is None:
            continue
        try:
            items = _selected_items(path)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            history.warnings.append(f"无法读取历史周报 {path}: {exc}")
            continue
        for data in items:
            entry = _entry_from_item(data, week)
            if entry is None:
                continue
            if entry.canonical_url:
                history.entries[entry.canonical_url] = entry
            key = title_key(entry.title)
            if key:
                history.by_title[key] = entry
    return history


def previous_weeks(current_week: str, count: int) -> list[str]:
    try:
        year_text, week_text = current_week.split("-W", 1)
        current = date.fromisocalendar(int(year_text), int(week_text), 1)
    except (ValueError, TypeError):
        return []
    result: list[str] = []
    for offset in range(count, 0, -1):
        moment = current - timedelta(days=7 * offset)
        iso = moment.isocalendar()
        result.append(f"{iso.year}-W{iso.week:02d}")
    return result


def classify_novelty(item: ItemTrace, history: HistoryTrace) -> tuple[str, str]:
    entry = history.entries.get(item.canonical_url) if item.canonical_url else None
    if entry is None:
        key = title_key(item.title)
        entry = history.by_title.get(key) if key else None
    if entry is None:
        return "new", "首次出现"

    if entry.period_label and item.period_label and entry.period_label != item.period_label:
        return "new", f"新数据周期：{item.period_label}"

    reasons: list[str] = []
    new_sources = sorted(set(item.sources) - set(entry.sources))
    if new_sources:
        reasons.append(f"新增来源 {', '.join(new_sources)}")
    if entry.summary_hash != _summary_hash(item.summary):
        reasons.append("摘要更新")
    if (
        item.score is not None
        and entry.score is not None
        and entry.score > 0
        and item.score >= entry.score * 1.2
    ):
        reasons.append(f"分数上升 {entry.score:,} → {item.score:,}")
    if item.rank_score > entry.rank_score + 0.1:
        reasons.append(f"综合排名上升 {entry.rank_score:.2f} → {item.rank_score:.2f}")
    new_tags = sorted(set(item.tags) - set(entry.tags))
    if new_tags:
        reasons.append(f"新增标签 {', '.join(new_tags[:3])}")
    if reasons:
        return "progress", "；".join(reasons)
    return "repeat", f"上次展示于 {entry.week}"


def _find_report(directories: Sequence[Path], week: str) -> Path | None:
    for directory in directories:
        week_dir = directory / week
        candidates = [
            week_dir / f"{report_stem(week)}.process.json",
            week_dir / f"{legacy_report_stem(week)}.process.json",
            week_dir / f"{report_stem(week)}.json",
            week_dir / f"{legacy_report_stem(week)}.json",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
    return None


def _selected_items(path: Path) -> list[dict[str, Any]]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("周报 JSON 不是对象")
    raw_items = payload.get("items")
    if isinstance(raw_items, list):
        return [
            item
            for item in raw_items
            if isinstance(item, dict) and item.get("decision") == "selected"
        ]
    categories = payload.get("categories")
    if not isinstance(categories, list):
        return []
    result: list[dict[str, Any]] = []
    for category in categories:
        if not isinstance(category, dict):
            continue
        items = category.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            copy = dict(item)
            copy.setdefault("report_category", category.get("key"))
            result.append(copy)
    return result


def _entry_from_item(data: Mapping[str, Any], week: str) -> HistoryEntry | None:
    url = str(data.get("url") or "").strip()
    title = str(data.get("title") or "").strip()
    if not url and not title:
        return None
    sources_raw = data.get("sources")
    sources = [str(source) for source in sources_raw] if isinstance(sources_raw, list) else []
    tags_raw = data.get("tags")
    tags = [str(tag) for tag in tags_raw] if isinstance(tags_raw, list) else []
    category = str(data.get("report_category") or data.get("category") or "")
    summary = str(data.get("summary") or "")
    period_label = str(data.get("period_label") or "")
    if not period_label:
        extra = data.get("extra")
        if isinstance(extra, dict):
            period = extra.get("period")
            if isinstance(period, dict):
                period_label = str(period.get("label") or "")
            period_label = period_label or str(extra.get("month_label") or "")
    return HistoryEntry(
        week=week,
        category=category,
        sources=sources,
        title=title,
        url=url,
        canonical_url=canonicalize_url(url) if url else "",
        summary_hash=_summary_hash(summary),
        rank_score=float(data.get("rank_score") or 0.0),
        score=_int_or_none(data.get("score")),
        period_label=period_label,
        tags=tags,
    )


def _summary_hash(value: str) -> str:
    return hashlib.sha256(" ".join(value.split()).encode("utf-8")).hexdigest()


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
