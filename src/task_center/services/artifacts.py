"""Read-only browser for configured result/artifact directories."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.errors import ForbiddenError, NotFoundError, ValidationError
from task_center.markdown import render_markdown
from task_center.timeutil import iso

PREVIEW_SUFFIXES = {
    ".md",
    ".markdown",
    ".json",
    ".txt",
    ".log",
    ".csv",
    ".html",
    ".htm",
    ".xml",
}


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _roots(
    config: Config,
    *,
    upload_roots: tuple[Path, ...] | None = None,
) -> tuple[Path, ...]:
    candidates = list(config.artifact_roots)
    if upload_roots is not None:
        candidates.extend(upload_roots)
    elif config.artifact_upload_dir is not None:
        # Legacy behavior for direct service/CLI callers without a scoped
        # upload root (the web/API layer passes the readable upload dirs).
        candidates.append(config.artifact_upload_dir)
    roots: list[Path] = []
    for candidate in candidates:
        root = candidate.expanduser().resolve()
        if root.is_dir() and root not in roots:
            roots.append(root)
    return tuple(roots)


def roots(config: Config, *, upload_roots: tuple[Path, ...] | None = None) -> list[dict[str, str]]:
    return [
        {"name": root.name or str(root), "path": str(root)}
        for root in _roots(config, upload_roots=upload_roots)
    ]


def _select_root(
    config: Config, raw_path: str | None, *, upload_roots: tuple[Path, ...] | None = None
) -> tuple[Path, Path]:
    candidates = _roots(config, upload_roots=upload_roots)
    if not candidates:
        raise ValidationError("未配置可用的结果目录", code="artifact_root_missing")
    if not raw_path:
        root = candidates[0]
        return root, root
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        raise ValidationError("结果文件路径必须是绝对路径", code="invalid_artifact_path")
    try:
        resolved = path.resolve(strict=False)
    except OSError as exc:
        raise ForbiddenError(f"无法解析结果路径: {exc}", code="artifact_not_allowed") from exc
    matches = [root for root in candidates if _within(resolved, root)]
    if not matches:
        raise ForbiddenError("结果路径不在允许的目录内", code="artifact_not_allowed")
    root = max(matches, key=lambda item: len(item.parts))
    return root, resolved


def list_directory(
    config: Config,
    raw_path: str | None = None,
    *,
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    root, path = _select_root(config, raw_path, upload_roots=upload_roots)
    if not path.exists():
        if raw_path:
            raise NotFoundError(f"目录不存在: {path}")
        return {
            "roots": roots(config, upload_roots=upload_roots),
            "root": str(root),
            "root_name": root.name or str(root),
            "path": str(path),
            "relative": "",
            "parent": None,
            "entries": [],
            "warnings": [f"结果目录不存在: {path}"],
        }
    if not path.is_dir():
        raise ValidationError(f"不是目录: {path}", code="invalid_artifact_path")
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    try:
        candidates = sorted(path.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise ForbiddenError(f"无法读取目录: {exc}", code="artifact_not_allowed") from exc
    for item in candidates:
        if item.name.startswith("."):
            continue
        try:
            resolved = item.resolve(strict=False)
        except OSError:
            warnings.append(f"跳过无法解析的条目: {item.name}")
            continue
        if not _within(resolved, root):
            warnings.append(f"跳过目录之外的符号链接: {item.name}")
            continue
        try:
            stat = item.stat()
        except OSError as exc:
            warnings.append(f"无法读取 {item.name}: {exc}")
            continue
        kind = "directory" if item.is_dir() else "file" if item.is_file() else "other"
        suffix = item.suffix.lower()
        if kind == "file" and suffix not in PREVIEW_SUFFIXES:
            continue
        if kind == "other":
            continue
        entries.append(
            {
                "name": item.name,
                "path": str(item),
                "kind": kind,
                "suffix": suffix,
                "size": stat.st_size,
                "mtime": iso_from_epoch(stat.st_mtime),
            }
        )
    entries.sort(key=lambda entry: (entry["kind"] != "directory", str(entry["name"]).casefold()))
    parent = path.parent
    parent_path = (
        str(parent) if path != root and _within(parent.resolve(strict=False), root) else None
    )
    return {
        "roots": roots(config, upload_roots=upload_roots),
        "root": str(root),
        "root_name": root.name or str(root),
        "path": str(path),
        "relative": _relative(root, path),
        "parent": parent_path,
        "entries": entries,
        "warnings": warnings,
    }


def read_artifact(
    config: Config, raw_path: str, *, upload_roots: tuple[Path, ...] | None = None
) -> dict[str, Any]:
    root, path = _select_root(config, raw_path, upload_roots=upload_roots)
    if not path.is_file():
        raise NotFoundError(f"文件不存在: {path}")
    suffix = path.suffix.lower()
    if suffix not in PREVIEW_SUFFIXES:
        raise ValidationError(
            f"不支持预览该文件类型: {suffix or '(无扩展名)'}", code="unsupported_artifact"
        )
    limit = config.artifact_max_bytes
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
        stat = path.stat()
    except OSError as exc:
        raise ForbiddenError(f"无法读取文件: {exc}", code="artifact_not_allowed") from exc
    truncated = len(data) > limit
    text = data[:limit].decode("utf-8", errors="replace")
    display_text = text
    rendered_html: str | None = None
    if suffix in {".md", ".markdown"}:
        rendered_html = render_markdown(text)
    elif suffix == ".json" and not truncated:
        display_text = _pretty_json(text)
    parent = path.parent
    parent_path = (
        str(parent) if path != root and _within(parent.resolve(strict=False), root) else str(root)
    )
    return {
        "roots": roots(config, upload_roots=upload_roots),
        "root": str(root),
        "root_name": root.name or str(root),
        "path": str(path),
        "parent": parent_path,
        "relative": _relative(root, path),
        "name": path.name,
        "suffix": suffix,
        "size": stat.st_size,
        "mtime": iso_from_epoch(stat.st_mtime),
        "truncated": truncated,
        "content": display_text,
        "rendered_html": rendered_html,
        "is_markdown": rendered_html is not None,
    }


def iso_from_epoch(value: float) -> str:
    from datetime import UTC, datetime

    return iso(datetime.fromtimestamp(value, UTC)) or ""


def _relative(root: Path, path: Path) -> str:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return path.name
    return str(relative) if str(relative) != "." else ""


def _pretty_json(text: str) -> str:
    import json

    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return text
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"
