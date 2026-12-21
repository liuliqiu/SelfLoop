"""Portable per-run report inputs and file/database input selection."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .artifacts import atomic_write_text
from .config import Settings
from .models import RawItem
from .report_types import RunTrace
from .sources import source_fetch_type
from .timeutil import from_utc_iso, to_utc_iso

INPUT_SCHEMA_VERSION = 1
INPUT_MODES = ("auto", "files", "db")


class ReportInputError(ValueError):
    """Raised when report input files or database are unavailable/invalid."""


@dataclass(frozen=True, slots=True)
class InputItem:
    item: RawItem
    rank: int
    fetched_at: datetime
    fetch_category: str
    confidence: float
    reason: str


@dataclass(frozen=True, slots=True)
class InputRun:
    run: RunTrace
    items: tuple[InputItem, ...]
    taxonomy_sha256: str
    path: Path | None = None


@dataclass(slots=True)
class ReportInput:
    mode: str
    input_dir: Path
    runs: list[InputRun] = field(default_factory=list)
    files: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def input_files(settings: Settings, week: str) -> list[Path]:
    directory = settings.inputs_dir / week
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.glob("*.json") if path.is_file())


def select_input_mode(settings: Settings, week: str, mode: str) -> str:
    if mode not in INPUT_MODES:
        raise ReportInputError(f"未知输入模式: {mode}")
    files = input_files(settings, week)
    has_db = settings.database_path.is_file()
    if mode == "files":
        if not files:
            raise ReportInputError(
                f"没有找到 inputs 文件: {settings.inputs_dir / week}；"
                "请先运行 export_inputs.py 或重新抓取"
            )
        return "files"
    if mode == "db":
        if not has_db:
            raise ReportInputError(f"数据库不存在: {settings.database_path}")
        return "db"
    if files:
        return "files"
    if has_db:
        return "db"
    raise ReportInputError(
        f"没有可用的周报输入: {settings.inputs_dir / week} 无 JSON，"
        f"数据库也不存在: {settings.database_path}"
    )


def load_file_input(settings: Settings, week: str) -> ReportInput:
    files = input_files(settings, week)
    if not files:
        raise ReportInputError(f"没有找到 inputs 文件: {settings.inputs_dir / week}")
    result = ReportInput(mode="files", input_dir=settings.inputs_dir, files=list(files))
    by_run: dict[str, tuple[float, InputRun]] = {}
    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ReportInputError(f"无法读取 inputs 文件 {path}: {exc}") from exc
        loaded = _parse_file(payload, path=path, settings=settings)
        mtime = path.stat().st_mtime
        previous = by_run.get(loaded.run.run_id)
        if previous is not None:
            result.warnings.append(f"重复 run 文件，使用较新的 {path.name}: {loaded.run.run_id}")
            if previous[0] > mtime:
                continue
        by_run[loaded.run.run_id] = (mtime, loaded)
    result.runs = [
        entry[1] for entry in sorted(by_run.values(), key=lambda pair: pair[1].run.started_at)
    ]
    if not result.runs:
        raise ReportInputError(f"inputs 文件没有有效 run: {settings.inputs_dir / week}")
    return result


def write_input_file(
    *,
    settings: Settings,
    week: str,
    run: RunTrace,
    items: list[InputItem],
    taxonomy_sha256: str,
) -> Path:
    directory = settings.inputs_dir / week
    path = directory / f"{run.run_id}.json"
    payload = {
        "schema_version": INPUT_SCHEMA_VERSION,
        "week": week,
        "taxonomy_sha256": taxonomy_sha256,
        "run": {
            "run_id": run.run_id,
            "source": run.source,
            "fetch_type": run.fetch_type or source_fetch_type(run.source),
            "status": run.status,
            "started_at": to_utc_iso(run.started_at),
            "finished_at": to_utc_iso(run.finished_at) if run.finished_at else None,
            "item_count": run.item_count,
            "error": run.error,
            "raw_paths": [_display_path(Path(raw), settings.home) for raw in run.raw_paths],
            "markdown_path": (
                _display_path(Path(run.markdown_path), settings.home) if run.markdown_path else None
            ),
        },
        "items": [
            {
                "source": entry.item.source,
                "external_id": entry.item.external_id,
                "title": entry.item.title,
                "url": entry.item.url,
                "summary": entry.item.summary,
                "author": entry.item.author,
                "language": entry.item.language,
                "tags": list(entry.item.tags),
                "score": entry.item.score,
                "score_label": entry.item.score_label,
                "published_at": (
                    to_utc_iso(entry.item.published_at) if entry.item.published_at else None
                ),
                "extra": dict(entry.item.extra),
                "rank": entry.rank,
                "fetch_category": entry.fetch_category,
                "confidence": entry.confidence,
                "reason": entry.reason,
            }
            for entry in items
        ],
    }
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path


def _parse_file(payload: object, *, path: Path, settings: Settings) -> InputRun:
    if not isinstance(payload, dict):
        raise ReportInputError(f"inputs 文件不是对象: {path}")
    version = payload.get("schema_version")
    if version != INPUT_SCHEMA_VERSION:
        raise ReportInputError(
            f"不支持的 inputs schema_version={version!r}（当前 {INPUT_SCHEMA_VERSION}）: {path}"
        )
    week = payload.get("week")
    if not isinstance(week, str) or not week:
        raise ReportInputError(f"inputs 文件缺少 week: {path}")
    run_raw = payload.get("run")
    if not isinstance(run_raw, dict):
        raise ReportInputError(f"inputs 文件缺少 run: {path}")
    run = _parse_run(run_raw, settings=settings)
    items_raw = payload.get("items")
    if not isinstance(items_raw, list):
        raise ReportInputError(f"inputs 文件 items 必须是数组: {path}")
    items = tuple(_parse_item(item, run=run) for item in items_raw)
    taxonomy_sha256 = str(payload.get("taxonomy_sha256") or "")
    return InputRun(
        run=run,
        items=items,
        taxonomy_sha256=taxonomy_sha256,
        path=path,
    )


def _parse_run(data: dict[str, Any], *, settings: Settings) -> RunTrace:
    started = _datetime(data.get("started_at"), "run.started_at")
    finished = (
        _datetime(data.get("finished_at"), "run.finished_at") if data.get("finished_at") else None
    )
    raw_paths = data.get("raw_paths") or []
    if not isinstance(raw_paths, list) or not all(isinstance(item, str) for item in raw_paths):
        raise ReportInputError("run.raw_paths 必须是字符串数组")
    markdown = data.get("markdown_path")
    if markdown is not None and not isinstance(markdown, str):
        raise ReportInputError("run.markdown_path 必须是字符串或 null")
    source = str(data.get("source") or "")
    fetch_type = str(data.get("fetch_type") or "").strip().lower()
    if fetch_type not in {"list", "content"}:
        fetch_type = source_fetch_type(source)
    return RunTrace(
        run_id=str(data.get("run_id") or ""),
        source=source,
        status=str(data.get("status") or ""),
        started_at=started,
        finished_at=finished,
        item_count=int(data.get("item_count") or 0),
        error=str(data.get("error") or ""),
        raw_paths=tuple(_resolve_path(settings, value) for value in raw_paths),
        markdown_path=_resolve_path(settings, markdown) if markdown else None,
        fetch_type=fetch_type,
    )


def _parse_item(data: object, *, run: RunTrace) -> InputItem:
    if not isinstance(data, dict):
        raise ReportInputError("items 元素必须是对象")
    tags = data.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise ReportInputError("item.tags 必须是字符串数组")
    extra = data.get("extra") or {}
    if not isinstance(extra, dict):
        raise ReportInputError("item.extra 必须是对象")
    published = data.get("published_at")
    published_at = _datetime(published, "item.published_at") if published else None
    item = RawItem(
        source=str(data.get("source") or ""),
        external_id=str(data.get("external_id") or ""),
        title=str(data.get("title") or ""),
        url=str(data.get("url") or ""),
        summary=str(data.get("summary") or ""),
        author=str(data["author"]) if data.get("author") else None,
        language=str(data["language"]) if data.get("language") else None,
        tags=tuple(tags),
        score=_int_or_none(data.get("score")),
        score_label=str(data.get("score_label") or ""),
        published_at=published_at,
        extra=extra,
    )
    return InputItem(
        item=item,
        rank=int(data.get("rank") or 1),
        fetched_at=run.started_at,
        fetch_category=str(data.get("fetch_category") or ""),
        confidence=float(data.get("confidence") or 0.0),
        reason=str(data.get("reason") or ""),
    )


def _resolve_path(settings: Settings, value: str) -> str:
    path = Path(value)
    if path.is_absolute():
        return str(path)
    return str((settings.home / path).resolve())


def _display_path(path: Path, home: Path) -> str:
    try:
        return str(path.resolve().relative_to(home.resolve()))
    except ValueError:
        return str(path)


def _datetime(value: object, name: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ReportInputError(f"{name} 必须是 ISO 时间字符串")
    try:
        return from_utc_iso(value)
    except ValueError as exc:
        raise ReportInputError(f"{name} 时间格式无效: {value!r}") from exc


def _int_or_none(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None
