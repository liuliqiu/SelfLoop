"""Read-only browser for configured result/artifact directories.

Public access helpers (used by the kernel file-center routes and by plugin
routes such as the ``reader`` plugin's ``/reader?path=...`` page):

* :func:`readable_roots` resolves the upload roots an authenticated actor may
  read (own space + agent spaces created by the actor, plus the legacy admin
  upload dir) using the same owner rules as ``/artifacts``;
* :func:`read_artifact_bytes` validates an artifact path against those roots
  (realpath containment, regular file only, suffix whitelist, size cap) and
  returns the raw bytes + sha256 content hash.  Plugin routes must use these
  helpers instead of accepting arbitrary filesystem paths.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
from urllib.parse import quote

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
DOCUMENT_SUFFIXES = PREVIEW_SUFFIXES | {
    ".docx",
    ".xlsx",
    ".pptx",
    ".pdf",
}
BINARY_DOCUMENT_SUFFIXES = {".docx", ".xlsx", ".pptx", ".pdf"}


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


def root_id_for(root: Path) -> str:
    """Opaque stable identifier for one allowed file-center root.

    URLs only carry this id plus a root-relative path, so absolute server
    filesystem paths never appear in browser links.
    """

    resolved = root.expanduser().resolve()
    digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
    return f"r_{digest}"


def roots(config: Config, *, upload_roots: tuple[Path, ...] | None = None) -> list[dict[str, str]]:
    return [
        {
            "id": root_id_for(root),
            "name": root.name or str(root),
            "path": str(root),
        }
        for root in _roots(config, upload_roots=upload_roots)
    ]


def artifact_url(action: str, root_id: str, relative: str = "") -> str:
    """Build an in-app file-center URL from a root id + root-relative path."""

    base = "/artifacts" if action == "browse" else f"/artifacts/{action}"
    query = f"root={quote(root_id, safe='')}"
    if relative:
        query += f"&path={quote(relative, safe='/')}"
    return f"{base}?{query}"


def reference_for_path(
    config: Config,
    raw_path: str | Path,
    *,
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, str] | None:
    """Resolve an absolute filesystem path to ``{root_id, relative, name}``."""

    try:
        resolved = Path(raw_path).expanduser().resolve(strict=False)
    except OSError:
        return None
    candidates = _roots(config, upload_roots=upload_roots)
    matches = [root for root in candidates if _within(resolved, root)]
    if not matches:
        return None
    root = max(matches, key=lambda item: len(item.parts))
    return {
        "root_id": root_id_for(root),
        "relative": _relative(root, resolved),
        "name": root.name or str(root),
    }


def artifact_url_for_path(
    config: Config,
    raw_path: str | Path,
    *,
    action: str = "view",
    upload_roots: tuple[Path, ...] | None = None,
) -> str:
    """Build a file-center URL for an absolute path, preferring relative refs."""

    ref = reference_for_path(config, raw_path, upload_roots=upload_roots)
    if ref is not None:
        return artifact_url(action, ref["root_id"], ref["relative"])
    return f"/artifacts/{action}?path={quote(str(raw_path))}"


async def readable_roots(
    database: Any, config: Config, actor: Any
) -> tuple[list[str], str, tuple[Path, ...]]:
    """Resolve the owner/upload scope for ``actor`` (public file-center scope).

    Returns ``(owner_ids, legacy_admin_id, upload_roots)``.  This is the single
    source of truth shared by the kernel ``/artifacts`` routes and plugin
    routes, so plugins perform the exact same owner/space containment checks.
    """

    from task_center.services import access, uploads

    owners = await access.readable_owner_ids(database, actor)
    admin = await access.ensure_default_admin(database)
    paths = uploads.scoped_upload_dirs(config, owners, legacy_admin_id=admin.id, create=False)
    return owners, admin.id, tuple(paths)


def resolve_path(
    config: Config,
    raw_path: str | None,
    *,
    root_id: str | None = None,
    upload_roots: tuple[Path, ...] | None = None,
) -> tuple[Path, Path]:
    """Resolve a root-relative reference inside the allowed roots.

    New callers pass ``root_id`` plus a relative ``raw_path``.  Legacy absolute
    paths are still validated against the same realpath containment for old
    links/report artifacts.
    """

    return _select_root(config, raw_path, root_id=root_id, upload_roots=upload_roots)


def read_artifact_bytes(
    config: Config,
    raw_path: str,
    *,
    root_id: str | None = None,
    upload_roots: tuple[Path, ...] | None = None,
    suffixes: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Read raw bytes for an allowed artifact with file-center access checks.

    Raises :class:`ForbiddenError` for paths outside the allowed roots or
    symlink escapes, :class:`NotFoundError` for missing files and
    :class:`ValidationError` for directories, unsupported suffixes or files
    over the configured size cap.  The original file is never modified.
    """

    root, path = _select_root(config, raw_path, root_id=root_id, upload_roots=upload_roots)
    if not path.exists():
        raise NotFoundError(f"文件不存在: {path}")
    if not path.is_file():
        raise ValidationError(f"不是普通文件: {path}", code="invalid_artifact_path")
    suffix = path.suffix.lower()
    allowed = (
        {item.lower() if item.startswith(".") else f".{item.lower()}" for item in suffixes}
        if suffixes is not None
        else DOCUMENT_SUFFIXES
    )
    if suffix not in allowed:
        raise ValidationError(
            f"不支持打开该文件类型: {suffix or '(无扩展名)'}", code="unsupported_artifact"
        )
    limit = config.artifact_upload_max_bytes if max_bytes is None else max_bytes
    try:
        stat = path.stat()
    except OSError as exc:
        raise ForbiddenError(f"无法读取文件: {exc}", code="artifact_not_allowed") from exc
    if stat.st_size > limit:
        raise ValidationError(f"文件超过大小上限（{limit} 字节）", code="upload_too_large")
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError as exc:
        raise ForbiddenError(f"无法读取文件: {exc}", code="artifact_not_allowed") from exc
    if len(data) > limit:
        raise ValidationError(f"文件超过大小上限（{limit} 字节）", code="upload_too_large")
    parent = path.parent
    parent_relative = (
        _relative(root, parent.resolve(strict=False))
        if path != root and _within(parent.resolve(strict=False), root)
        else ""
    )
    upload_dirs = _resolved_upload_roots(config, upload_roots)
    is_upload = _is_upload_path(path, upload_dirs)
    return {
        "roots": roots(config, upload_roots=upload_roots),
        "root_id": root_id_for(root),
        "root": str(root),
        "root_name": root.name or str(root),
        "path": str(path),
        "parent": parent_relative,
        "relative": _relative(root, path),
        "name": path.name,
        "kind": "file",
        "suffix": suffix,
        "size": len(data),
        "mtime": iso_from_epoch(stat.st_mtime),
        "is_upload": is_upload,
        "source": "upload" if is_upload else "artifact",
        "version_hash": hashlib.sha256(data).hexdigest(),
        "data": data,
    }


def _resolved_upload_roots(
    config: Config, upload_roots: tuple[Path, ...] | None = None
) -> tuple[Path, ...]:
    raw: list[Path] = []
    if upload_roots is not None:
        raw.extend(upload_roots)
    elif config.artifact_upload_dir is not None:
        raw.append(config.artifact_upload_dir)
    resolved: list[Path] = []
    for candidate in raw:
        path = candidate.expanduser().resolve()
        if path not in resolved:
            resolved.append(path)
    return tuple(resolved)


def _is_upload_path(path: Path, upload_roots: tuple[Path, ...]) -> bool:
    return any(_within(path, root) for root in upload_roots)


def _relative_ref(raw_path: str | None) -> str:
    """Validate a root-relative file-center reference."""

    text = str(raw_path or "")
    if any(ord(char) < 32 for char in text) or "\x00" in text:
        raise ValidationError("文件路径包含控制字符", code="invalid_artifact_path")
    if "\\" in text:
        raise ValidationError("文件路径不能包含反斜杠", code="invalid_artifact_path")
    if text.startswith("/"):
        raise ValidationError("文件中心路径必须是相对路径", code="invalid_artifact_path")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValidationError("文件路径不能包含上级目录", code="invalid_artifact_path")
        if part.startswith("."):
            raise ValidationError("不允许访问隐藏文件", code="invalid_artifact_path")
        parts.append(part)
    return "/".join(parts)


def _select_root(
    config: Config,
    raw_path: str | None,
    *,
    root_id: str | None = None,
    upload_roots: tuple[Path, ...] | None = None,
) -> tuple[Path, Path]:
    candidates = _roots(config, upload_roots=upload_roots)
    if not candidates:
        raise ValidationError("未配置可用的文件目录", code="artifact_root_missing")
    if root_id:
        matches = [root for root in candidates if root_id_for(root) == root_id]
        if not matches:
            raise ForbiddenError("文件根目录不在允许的目录内", code="artifact_not_allowed")
        root = matches[0]
        relative = _relative_ref(raw_path)
        try:
            resolved = (root / relative).resolve(strict=False) if relative else root
        except OSError as exc:
            raise ForbiddenError(f"无法解析文件路径: {exc}", code="artifact_not_allowed") from exc
        if not _within(resolved, root):
            raise ForbiddenError("文件路径不在允许的目录内", code="artifact_not_allowed")
        return root, resolved
    if not raw_path:
        root = candidates[0]
        return root, root
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        raise ValidationError(
            "文件中心路径必须使用 root 参数加相对路径", code="invalid_artifact_path"
        )
    try:
        resolved = path.resolve(strict=False)
    except OSError as exc:
        raise ForbiddenError(f"无法解析文件路径: {exc}", code="artifact_not_allowed") from exc
    matches = [root for root in candidates if _within(resolved, root)]
    if not matches:
        raise ForbiddenError("文件路径不在允许的目录内", code="artifact_not_allowed")
    root = max(matches, key=lambda item: len(item.parts))
    return root, resolved


def list_directory(
    config: Config,
    raw_path: str | None = None,
    *,
    root_id: str | None = None,
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    root, path = _select_root(config, raw_path, root_id=root_id, upload_roots=upload_roots)
    if not path.exists():
        if raw_path:
            raise NotFoundError(f"目录不存在: {path}")
        return {
            "roots": roots(config, upload_roots=upload_roots),
            "root_id": root_id_for(root),
            "root": str(root),
            "root_name": root.name or str(root),
            "path": str(path),
            "relative": "",
            "parent": None,
            "entries": [],
            "warnings": [f"文件目录不存在: {path}"],
        }
    if not path.is_dir():
        raise ValidationError(f"不是目录: {path}", code="invalid_artifact_path")
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    upload_dirs = _resolved_upload_roots(config, upload_roots)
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
        is_upload = _is_upload_path(resolved, upload_dirs)
        if kind == "file":
            allowed = DOCUMENT_SUFFIXES if is_upload else PREVIEW_SUFFIXES
            if suffix not in allowed:
                continue
        if kind == "other":
            continue
        entries.append(
            {
                "name": item.name,
                "path": str(item),
                "relative": _relative(root, resolved),
                "root_id": root_id_for(root),
                "parent": _relative(root, path),
                "kind": kind,
                "suffix": suffix,
                "size": stat.st_size,
                "mtime": iso_from_epoch(stat.st_mtime),
                "is_upload": is_upload,
                "source": "upload" if is_upload else "artifact",
            }
        )
    entries.sort(key=lambda entry: (entry["kind"] != "directory", str(entry["name"]).casefold()))
    parent = path.parent
    parent_relative: str | None = None
    if path != root and _within(parent.resolve(strict=False), root):
        parent_relative = _relative(root, parent)
    return {
        "roots": roots(config, upload_roots=upload_roots),
        "root_id": root_id_for(root),
        "root": str(root),
        "root_name": root.name or str(root),
        "path": str(path),
        "relative": _relative(root, path),
        "parent": parent_relative,
        "entries": entries,
        "warnings": warnings,
    }


def download_artifact(
    config: Config,
    raw_path: str,
    *,
    root_id: str | None = None,
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """Resolve a safe downloadable file (realpath-checked, size-capped)."""
    _root, path = _select_root(config, raw_path, root_id=root_id, upload_roots=upload_roots)
    if not path.is_file():
        raise NotFoundError(f"文件不存在: {path}")
    suffix = path.suffix.lower()
    if suffix not in DOCUMENT_SUFFIXES:
        raise ValidationError(
            f"不支持下载该文件类型: {suffix or '(无扩展名)'}", code="unsupported_artifact"
        )
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ForbiddenError(f"无法读取文件: {exc}", code="artifact_not_allowed") from exc
    if size > config.artifact_upload_max_bytes:
        raise ValidationError(
            f"文件超过下载上限（{config.artifact_upload_max_bytes} 字节）",
            code="upload_too_large",
        )
    import mimetypes

    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if suffix in {".md", ".markdown"}:
        media_type = "text/markdown; charset=utf-8"
    elif suffix in PREVIEW_SUFFIXES and media_type.startswith("text/"):
        media_type = f"{media_type}; charset=utf-8"
    return {
        "path": path,
        "filename": path.name,
        "media_type": media_type,
        "size": size,
    }


def content_hash(
    config: Config,
    raw_path: str,
    *,
    root_id: str | None = None,
    upload_roots: tuple[Path, ...] | None = None,
) -> str:
    """Return the sha256 content hash (document version) for an allowed file."""

    info = read_artifact_bytes(config, raw_path, root_id=root_id, upload_roots=upload_roots)
    return str(info["version_hash"])


def read_artifact(
    config: Config,
    raw_path: str,
    *,
    root_id: str | None = None,
    upload_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    root, path = _select_root(config, raw_path, root_id=root_id, upload_roots=upload_roots)
    if not path.is_file():
        raise NotFoundError(f"文件不存在: {path}")
    suffix = path.suffix.lower()
    if suffix not in PREVIEW_SUFFIXES and suffix not in BINARY_DOCUMENT_SUFFIXES:
        raise ValidationError(
            f"不支持预览该文件类型: {suffix or '(无扩展名)'}", code="unsupported_artifact"
        )
    limit = config.artifact_max_bytes
    try:
        stat = path.stat()
        data: bytes | None = None
        if suffix not in BINARY_DOCUMENT_SUFFIXES:
            with path.open("rb") as handle:
                data = handle.read(limit + 1)
    except OSError as exc:
        raise ForbiddenError(f"无法读取文件: {exc}", code="artifact_not_allowed") from exc
    truncated = data is not None and len(data) > limit
    display_text: str | None = None
    rendered_html: str | None = None
    if data is not None:
        text = data[:limit].decode("utf-8", errors="replace")
        display_text = text
        if suffix in {".md", ".markdown"}:
            rendered_html = render_markdown(text)
        elif suffix == ".json" and not truncated:
            display_text = _pretty_json(text)
    parent = path.parent
    parent_relative = (
        _relative(root, parent.resolve(strict=False))
        if path != root and _within(parent.resolve(strict=False), root)
        else ""
    )
    upload_dirs = _resolved_upload_roots(config, upload_roots)
    is_upload = _is_upload_path(path, upload_dirs)
    return {
        "roots": roots(config, upload_roots=upload_roots),
        "root_id": root_id_for(root),
        "root": str(root),
        "root_name": root.name or str(root),
        "path": str(path),
        "parent": parent_relative,
        "relative": _relative(root, path),
        "name": path.name,
        "kind": "file",
        "suffix": suffix,
        "size": stat.st_size,
        "mtime": iso_from_epoch(stat.st_mtime),
        "truncated": truncated,
        "content": display_text,
        "rendered_html": rendered_html,
        "is_markdown": rendered_html is not None,
        "is_binary": suffix in BINARY_DOCUMENT_SUFFIXES,
        "is_upload": is_upload,
        "source": "upload" if is_upload else "artifact",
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
