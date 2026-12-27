"""Safe document uploads for the reader UI (owner-scoped).

New uploads are stored per space under ``<data_dir>/spaces/<owner_id>/uploads``.
The legacy ``artifacts.upload_dir`` remains the default admin's upload
directory so pre-v8 files stay readable for the default admin without being
visible to other accounts.  Markdown files are rendered; other text documents
are previewed read-only; binary documents are only stored and downloaded.
"""

from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.errors import ForbiddenError, ValidationError
from task_center.timeutil import iso

MARKDOWN_SUFFIXES = {".md", ".markdown"}
DOCUMENT_SUFFIXES = {
    ".md",
    ".markdown",
    ".txt",
    ".docx",
    ".xlsx",
    ".pptx",
    ".pdf",
    ".csv",
    ".json",
    ".html",
    ".htm",
    ".xml",
}
TEXT_DOCUMENT_SUFFIXES = MARKDOWN_SUFFIXES | {
    ".txt",
    ".csv",
    ".json",
    ".html",
    ".htm",
    ".xml",
}
SUPPORTED_DOCUMENT_LABEL = " / ".join(sorted(DOCUMENT_SUFFIXES))
MAX_NAME_LENGTH = 120


def owner_upload_dir(config: Config, owner_id: str) -> Path:
    """Return the per-space upload directory for ``owner_id``."""
    return config.data_dir / "spaces" / owner_id / "uploads"


def upload_dir(
    config: Config,
    *,
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
    create: bool = True,
) -> Path:
    """Resolve an upload directory.

    ``owner_id=None`` and the default admin id map to the legacy configured
    ``artifacts.upload_dir``; other owners get an isolated space directory.
    """
    if owner_id is None or owner_id == legacy_admin_id:
        if config.artifact_upload_dir is None:
            raise ValidationError("未配置上传目录", code="upload_dir_missing")
        path = config.artifact_upload_dir.expanduser().resolve()
    else:
        path = owner_upload_dir(config, owner_id).expanduser().resolve()
    if create:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValidationError(f"无法创建上传目录: {exc}", code="upload_dir_missing") from exc
    return path


def scoped_upload_dirs(
    config: Config,
    owner_ids: list[str],
    *,
    legacy_admin_id: str | None = None,
    create: bool = True,
) -> list[Path]:
    dirs: list[Path] = []
    for owner_id in owner_ids:
        try:
            path = upload_dir(
                config, owner_id=owner_id, legacy_admin_id=legacy_admin_id, create=create
            )
        except ValidationError:
            continue
        if path not in dirs:
            dirs.append(path)
    return dirs


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _safe_name(filename: str) -> str:
    raw = filename.replace("\\", "/").split("/")[-1].strip()
    if not raw:
        raise ValidationError("文件名不能为空", code="invalid_upload")
    suffix = Path(raw).suffix.lower()
    if suffix not in DOCUMENT_SUFFIXES:
        raise ValidationError(f"只支持文档格式：{SUPPORTED_DOCUMENT_LABEL}", code="invalid_upload")
    stem = Path(raw).stem.strip() or "document"
    if stem.startswith("."):
        stem = stem.lstrip(".") or "document"
    if any(ord(char) < 32 for char in stem):
        raise ValidationError("文件名包含控制字符", code="invalid_upload")
    stem = stem[:MAX_NAME_LENGTH]
    return f"{stem}{suffix}"


def _unique_path(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for index in range(1, 1000):
        candidate = directory / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
    raise ValidationError("同名文件过多，请改名后重试", code="upload_conflict")


def _atomic_write(path: Path, data: bytes) -> None:
    fd, temp_name = tempfile.mkstemp(prefix=".upload-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _file_dict(path: Path, root: Path, owner_id: str | None = None) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError as exc:
        raise ForbiddenError(f"无法读取上传文件: {exc}", code="upload_not_allowed") from exc
    from task_center.services import artifacts

    relative = str(path.relative_to(root))
    root_id = artifacts.root_id_for(root)
    view_href = artifacts.artifact_url("view", root_id, relative)
    download_href = artifacts.artifact_url("download", root_id, relative)
    return {
        "owner_id": owner_id,
        "name": path.name,
        "title": path.stem,
        "path": str(path),
        "relative": relative,
        "root_id": root_id,
        "view_href": view_href,
        "download_href": download_href,
        "size": stat.st_size,
        "mtime": iso(datetime.fromtimestamp(stat.st_mtime, UTC)) or "",
        "suffix": path.suffix.lower(),
        "is_markdown": path.suffix.lower() in MARKDOWN_SUFFIXES,
        "is_upload": True,
    }


def _list_dir(directory: Path, owner_id: str | None) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    if not directory.is_dir():
        return files
    try:
        candidates = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise ForbiddenError(f"无法读取上传目录: {exc}", code="upload_not_allowed") from exc
    for item in candidates:
        if not item.is_file() or item.suffix.lower() not in DOCUMENT_SUFFIXES:
            continue
        try:
            resolved = item.resolve(strict=False)
        except OSError:
            continue
        if not _within(resolved, directory):
            continue
        try:
            files.append(_file_dict(item, directory, owner_id))
        except ForbiddenError:
            continue
    return files


def list_uploads(
    config: Config,
    *,
    owner_ids: list[str] | None = None,
    legacy_admin_id: str | None = None,
) -> list[dict[str, Any]]:
    """List uploads for the given readable owner spaces (default: legacy dir)."""
    files: list[dict[str, Any]] = []
    if owner_ids is None:
        directory = upload_dir(config, create=True)
        files.extend(_list_dir(directory, None))
    else:
        for owner_id in owner_ids:
            try:
                directory = upload_dir(
                    config, owner_id=owner_id, legacy_admin_id=legacy_admin_id, create=False
                )
            except ValidationError:
                continue
            files.extend(_list_dir(directory, owner_id))
    files.sort(key=lambda item: item["mtime"], reverse=True)
    return files


def find_upload(
    config: Config,
    name: str,
    *,
    owner_ids: list[str] | None = None,
    legacy_admin_id: str | None = None,
) -> dict[str, Any] | None:
    for item in list_uploads(config, owner_ids=owner_ids, legacy_admin_id=legacy_admin_id):
        if item["name"] == name:
            return item
    return None


def save_markdown(
    config: Config,
    *,
    filename: str,
    data: bytes,
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
) -> dict[str, Any]:
    name = _safe_name(filename)
    if not data:
        raise ValidationError("文件为空", code="invalid_upload")
    if len(data) > config.artifact_upload_max_bytes:
        raise ValidationError(
            f"文件超过上传上限（{config.artifact_upload_max_bytes} 字节）",
            code="upload_too_large",
        )
    suffix = Path(name).suffix.lower()
    if suffix in TEXT_DOCUMENT_SUFFIXES:
        if b"\x00" in data:
            raise ValidationError("文本文件不能包含 NUL 字节", code="invalid_upload")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("文本文件必须是 UTF-8 编码", code="invalid_upload") from exc
    directory = upload_dir(config, owner_id=owner_id, legacy_admin_id=legacy_admin_id, create=True)
    target = _unique_path(directory, name)
    if not _within(target.resolve(strict=False), directory):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    try:
        _atomic_write(target, data)
    except OSError as exc:
        raise ValidationError(f"保存上传文件失败: {exc}", code="upload_failed") from exc
    return _file_dict(target, directory, owner_id)
