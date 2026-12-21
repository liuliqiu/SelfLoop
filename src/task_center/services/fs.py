"""Safe server-side file browser for parameter pickers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.errors import ForbiddenError, NotFoundError, ValidationError
from task_center.timeutil import iso


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def ensure_allowed(config: Config, raw: str | None) -> Path:
    if raw:
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            raise ValidationError("路径必须是绝对路径")
    else:
        path = config.allowed_roots[0]
    resolved = path.resolve(strict=False)
    if not any(_within(resolved, root.resolve()) for root in config.allowed_roots):
        raise ForbiddenError(f"路径不在允许的根目录内: {resolved}", code="path_not_allowed")
    return resolved


def roots(config: Config) -> list[dict[str, str]]:
    return [{"name": root.name or str(root), "path": str(root)} for root in config.allowed_roots]


def list_directory(
    config: Config,
    *,
    raw_path: str | None,
    limit: int = 500,
    offset: int = 0,
    show_hidden: bool = False,
) -> dict[str, Any]:
    path = ensure_allowed(config, raw_path)
    if not path.exists() or not path.is_dir():
        raise NotFoundError(f"目录不存在: {path}")
    limit = max(1, min(limit, 2000))
    offset = max(0, offset)
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    try:
        candidates = sorted(path.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise ForbiddenError(f"无法读取目录: {exc}") from exc
    for item in candidates:
        if not show_hidden and item.name.startswith("."):
            continue
        try:
            resolved = item.resolve(strict=False)
        except OSError:
            continue
        if not any(_within(resolved, root.resolve()) for root in config.allowed_roots):
            warnings.append(f"跳过根目录之外的符号链接: {item.name}")
            continue
        try:
            stat = item.stat()
        except OSError as exc:
            warnings.append(f"无法读取 {item.name}: {exc}")
            continue
        if item.is_dir():
            kind = "directory"
        elif item.is_file():
            kind = "file"
        else:
            kind = "other"
        entries.append(
            {
                "name": item.name,
                "path": str(item),
                "kind": kind,
                "size": stat.st_size,
                "mtime": iso_from_epoch(stat.st_mtime),
                "hidden": item.name.startswith("."),
            }
        )
    entries.sort(key=lambda entry: (entry["kind"] != "directory", str(entry["name"]).casefold()))
    total = len(entries)
    page = entries[offset : offset + limit]
    parent = path.parent
    parent_allowed = any(_within(parent.resolve(), root.resolve()) for root in config.allowed_roots)
    parent_path = str(parent) if parent != path and parent_allowed else None
    return {
        "path": str(path),
        "parent": parent_path,
        "entries": page,
        "total": total,
        "has_more": offset + limit < total,
        "warnings": warnings,
    }


def iso_from_epoch(value: float) -> str:
    from datetime import UTC, datetime

    return iso(datetime.fromtimestamp(value, UTC)) or ""


def make_directory(config: Config, raw_path: str) -> dict[str, Any]:
    path = ensure_allowed(config, raw_path)
    parent = path.parent
    if not parent.is_dir():
        raise ValidationError(f"父目录不存在: {parent}")
    if path.exists():
        if not path.is_dir():
            raise ValidationError(f"已存在同名文件: {path}")
        return {"path": str(path), "created": False}
    try:
        path.mkdir()
    except OSError as exc:
        raise ValidationError(f"创建目录失败: {exc}") from exc
    return {"path": str(path), "created": True}
