"""Latest weekly radar output discovery and result-card metadata."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from task_center.config import Config
from task_center.timeutil import iso

_WEEK_RE = re.compile(r"^(?P<year>\d{4})-W(?P<week>\d{2})$")
_MARKDOWN_SUFFIXES = {".md", ".markdown"}
_HEAD_BYTES = 8192


def current_week(config: Config, now: datetime | None = None) -> str:
    zone = ZoneInfo(config.timezone)
    local = now.astimezone(zone) if now is not None else datetime.now(zone)
    year, week, _ = local.isocalendar()
    return f"{year}-W{week:02d}"


def _week_key(label: str) -> tuple[int, int] | None:
    match = _WEEK_RE.match(label)
    if not match:
        return None
    return int(match.group("year")), int(match.group("week"))


def _output_roots(config: Config) -> list[Path]:
    roots: list[Path] = []
    for candidate in config.artifact_roots:
        root = candidate.expanduser().resolve()
        output = root / "output"
        if output.is_dir():
            roots.append(output)
        elif root.name == "output" and root.is_dir():
            roots.append(root)
    return list(dict.fromkeys(roots))


def _week_directories(
    output_root: Path, maximum: tuple[int, int]
) -> list[tuple[tuple[int, int], str, Path]]:
    weeks: list[tuple[tuple[int, int], str, Path]] = []
    try:
        candidates = list(output_root.iterdir())
    except OSError:
        return weeks
    for item in candidates:
        if not item.is_dir():
            continue
        key = _week_key(item.name)
        if key is None or key > maximum:
            continue
        weeks.append((key, item.name, item))
    weeks.sort(key=lambda item: item[0], reverse=True)
    return weeks


def _markdown_files(folder: Path, root: Path) -> list[Path]:
    files: list[Path] = []
    try:
        candidates = sorted(folder.iterdir(), key=lambda item: item.name.casefold())
    except OSError:
        return files
    for item in candidates:
        if not item.is_file() or item.suffix.lower() not in _MARKDOWN_SUFFIXES:
            continue
        try:
            resolved = item.resolve(strict=False)
        except OSError:
            continue
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        files.append(item)
    return files


def _read_head(path: Path) -> list[str]:
    try:
        with path.open("rb") as handle:
            text = handle.read(_HEAD_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[:10]


def _file_card(path: Path, config: Config | None = None) -> dict[str, Any]:
    def _url(action: str) -> str:
        if config is not None:
            from task_center.services import artifacts

            return artifacts.artifact_url_for_path(config, path, action=action)
        return f"/artifacts/{action}?path={path}"

    lines = _read_head(path)
    title = ""
    if lines and lines[0].startswith("# "):
        title = lines[0][2:].strip()
    if not title:
        title = path.stem
    meta_lines: list[str] = []
    for line in lines:
        if line == f"# {title}":
            continue
        meta_lines.append(line[1:].strip() if line.startswith(">") else line)
        if len(meta_lines) == 6:
            break
    try:
        stat = path.stat()
        size = stat.st_size
        mtime = iso_from_epoch(stat.st_mtime)
    except OSError:
        size = 0
        mtime = ""
    return {
        "name": path.name,
        "title": title,
        "path": str(path),
        "view_url": _url("view"),
        "meta": "\n".join(meta_lines),
        "size": size,
        "mtime": mtime,
    }


def latest_result(config: Config, now: datetime | None = None) -> dict[str, Any]:
    current = current_week(config, now)
    maximum = _week_key(current)
    if maximum is None:
        return {"current_week": current, "result": None}
    candidates: list[dict[str, Any]] = []
    for output_root in _output_roots(config):
        for key, label, week_dir in _week_directories(output_root, maximum):
            folder = week_dir / f"radar-{label}"
            if folder.is_dir():
                files = _markdown_files(folder, output_root)
                if files:
                    from task_center.services import artifacts

                    candidates.append(
                        {
                            "week": label,
                            "is_current": label == current,
                            "kind": "folder",
                            "folder": str(folder),
                            "folder_url": artifacts.artifact_url_for_path(
                                config, folder, action="browse"
                            ),
                            "output_root": str(output_root),
                            "files": [_file_card(path, config) for path in files],
                            "_key": key,
                        }
                    )
                    continue
            for name in (f"radar-{label}.md", f"tech-radar-{label}.md"):
                summary = week_dir / name
                if summary.is_file():
                    try:
                        summary.resolve(strict=False).relative_to(output_root)
                    except ValueError:
                        continue
                    candidates.append(
                        {
                            "week": label,
                            "is_current": label == current,
                            "kind": "summary",
                            "folder": None,
                            "folder_url": None,
                            "output_root": str(output_root),
                            "files": [_file_card(summary, config)],
                            "_key": key,
                        }
                    )
                    break
    if not candidates:
        return {"current_week": current, "result": None}
    candidates.sort(key=lambda item: (item["_key"], item["kind"] == "folder"), reverse=True)
    result = candidates[0]
    result.pop("_key", None)
    return {"current_week": current, "result": result}


def iso_from_epoch(value: float) -> str:
    from datetime import UTC

    return iso(datetime.fromtimestamp(value, UTC)) or ""
