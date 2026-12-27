"""Safe document uploads for the reader UI (owner-scoped).

New uploads are stored per space under ``<data_dir>/spaces/<owner_id>/uploads``.
The legacy ``artifacts.upload_dir`` remains the default admin's upload
directory so pre-v8 files stay readable for the default admin without being
visible to other accounts.  Markdown files are rendered; other text documents
are previewed read-only; binary documents are only stored and downloaded.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from task_center.config import Config
from task_center.errors import ForbiddenError, NotFoundError, ValidationError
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


def _list_dir(
    directory: Path, owner_id: str | None, *, root: Path | None = None
) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    if not directory.is_dir():
        return files
    root = root or directory
    try:
        candidates = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise ForbiddenError(f"无法读取上传目录: {exc}", code="upload_not_allowed") from exc
    for item in candidates:
        if item.name.startswith("."):
            continue
        try:
            resolved = item.resolve(strict=False)
        except OSError:
            continue
        if not _within(resolved, root):
            continue
        if item.is_dir():
            if item.is_symlink():
                continue
            files.extend(_list_dir(item, owner_id, root=root))
            continue
        if not item.is_file() or item.suffix.lower() not in DOCUMENT_SUFFIXES:
            continue
        try:
            files.append(_file_dict(item, root, owner_id))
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
    relative_dir: str = "",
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
    root = upload_dir(config, owner_id=owner_id, legacy_admin_id=legacy_admin_id, create=True)
    clean_dir = normalize_relative_path(relative_dir)
    directory = (root / clean_dir).resolve(strict=False) if clean_dir else root
    if not _within(directory, root):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    if directory.exists() and not directory.is_dir():
        raise ValidationError("上传目标不是目录", code="invalid_upload_path")
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValidationError(f"无法创建上传目录: {exc}", code="upload_dir_missing") from exc
    target = _unique_path(directory, name)
    if not _within(target.resolve(strict=False), root):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    try:
        _atomic_write(target, data)
    except OSError as exc:
        raise ValidationError(f"保存上传文件失败: {exc}", code="upload_failed") from exc
    return _file_dict(target, root, owner_id)


def normalize_relative_path(raw: str | None, *, allow_empty: bool = True) -> str:
    """Validate a root-relative upload path (reject escapes/hidden segments)."""

    text = str(raw or "").strip()
    if not text:
        if allow_empty:
            return ""
        raise ValidationError("路径不能为空", code="invalid_upload_path")
    if any(ord(char) < 32 for char in text) or "\\" in text:
        raise ValidationError("路径包含非法字符", code="invalid_upload_path")
    if text.startswith("/"):
        raise ValidationError("路径必须是相对路径", code="invalid_upload_path")
    parts: list[str] = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValidationError("路径不能包含上级目录", code="invalid_upload_path")
        if part.startswith("."):
            raise ValidationError("不允许访问隐藏文件", code="invalid_upload_path")
        parts.append(part)
    return "/".join(parts)


def _safe_folder_name(name: str) -> str:
    clean = str(name or "").strip()
    if not clean:
        raise ValidationError("文件夹名称不能为空", code="invalid_upload")
    if clean in {".", ".."} or clean.startswith("."):
        raise ValidationError("文件夹名称不能以点开头", code="invalid_upload")
    if "/" in clean or "\\" in clean or any(ord(char) < 32 for char in clean):
        raise ValidationError("文件夹名称包含非法字符", code="invalid_upload")
    if len(clean) > MAX_NAME_LENGTH:
        raise ValidationError("文件夹名称过长", code="invalid_upload")
    return clean


def _resolve_owner_path(
    config: Config,
    relative: str,
    *,
    owner_id: str | None,
    legacy_admin_id: str | None,
    create_root: bool = True,
) -> tuple[Path, Path, str]:
    root = upload_dir(
        config, owner_id=owner_id, legacy_admin_id=legacy_admin_id, create=create_root
    )
    clean = normalize_relative_path(relative)
    path = (root / clean).resolve(strict=False) if clean else root
    if not _within(path, root):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    return root, path, clean


def _entry_dict(path: Path, root: Path, owner_id: str | None = None) -> dict[str, Any]:
    from task_center.services import artifacts

    relative = str(path.relative_to(root))
    stat = path.stat()
    root_id = artifacts.root_id_for(root)
    base: dict[str, Any] = {
        "owner_id": owner_id,
        "name": path.name,
        "relative": relative,
        "root_id": root_id,
        "path": str(path),
        "size": stat.st_size,
        "mtime": iso(datetime.fromtimestamp(stat.st_mtime, UTC)) or "",
        "suffix": path.suffix.lower(),
        "is_upload": True,
        "source": "upload",
    }
    if path.is_dir():
        base.update({"kind": "directory", "is_markdown": False, "size": None})
        return base
    base.update(
        {
            "kind": "file",
            "title": path.stem,
            "is_markdown": path.suffix.lower() in MARKDOWN_SUFFIXES,
            "view_href": artifacts.artifact_url("view", root_id, relative),
            "download_href": artifacts.artifact_url("download", root_id, relative),
        }
    )
    return base


def list_entries(
    config: Config,
    *,
    relative: str = "",
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
    query: str = "",
    create_root: bool = True,
) -> dict[str, Any]:
    """List one folder inside the actor's upload root (document center)."""

    root, path, clean = _resolve_owner_path(
        config,
        relative,
        owner_id=owner_id,
        legacy_admin_id=legacy_admin_id,
        create_root=create_root,
    )
    if not path.exists():
        raise NotFoundError("目录不存在")
    if not path.is_dir():
        raise ValidationError("目标不是目录", code="invalid_upload_path")
    needle = query.strip().casefold()
    entries: list[dict[str, Any]] = []
    try:
        candidates = sorted(path.iterdir(), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise ForbiddenError(f"无法读取上传目录: {exc}", code="upload_not_allowed") from exc
    for item in candidates:
        if item.name.startswith("."):
            continue
        try:
            resolved = item.resolve(strict=False)
        except OSError:
            continue
        if not _within(resolved, root):
            continue
        if item.is_symlink():
            continue
        if not item.is_dir() and (
            not item.is_file() or item.suffix.lower() not in DOCUMENT_SUFFIXES
        ):
            continue
        if needle and needle not in item.name.casefold():
            continue
        try:
            entry = _entry_dict(item, root, owner_id)
        except OSError:
            continue
        entries.append(entry)
    entries.sort(key=lambda entry: (entry["kind"] != "directory", entry["name"].casefold()))
    parent: str | None = None
    if clean:
        parts = clean.split("/")
        parts.pop()
        parent = "/".join(parts)
    return {
        "root_id": artifacts_root_id(root),
        "root": str(root),
        "root_name": "我的文档",
        "relative": clean,
        "parent": parent,
        "entries": entries,
    }


def artifacts_root_id(root: Path) -> str:
    from task_center.services import artifacts

    return artifacts.root_id_for(root)


def list_folders(
    config: Config,
    *,
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
) -> list[dict[str, str]]:
    root = upload_dir(config, owner_id=owner_id, legacy_admin_id=legacy_admin_id, create=True)
    folders: list[dict[str, str]] = [{"path": "", "name": "我的文档（根目录）"}]

    def _walk(directory: Path, prefix: str) -> None:
        try:
            children = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
        except OSError:
            return
        for child in children:
            if child.name.startswith(".") or child.is_symlink() or not child.is_dir():
                continue
            try:
                resolved = child.resolve(strict=False)
            except OSError:
                continue
            if not _within(resolved, root):
                continue
            rel = f"{prefix}/{child.name}" if prefix else child.name
            folders.append({"path": rel, "name": " / ".join(rel.split("/"))})
            _walk(child, rel)

    _walk(root, "")
    return folders


def _unique_entry_name(directory: Path, name: str) -> str:
    if not (directory / name).exists():
        return name
    dot = name.rfind(".")
    stem = name[:dot] if dot > 0 else name
    suffix = name[dot:] if dot > 0 else ""
    for index in range(1, 1000):
        candidate = f"{stem}-{index}{suffix}"
        if not (directory / candidate).exists():
            return candidate
    raise ValidationError("同名项目过多，请改名后重试", code="upload_conflict")


def create_folder(
    config: Config,
    *,
    relative_dir: str,
    name: str,
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
) -> dict[str, Any]:
    clean_name = _safe_folder_name(name)
    root, parent, clean_dir = _resolve_owner_path(
        config,
        relative_dir,
        owner_id=owner_id,
        legacy_admin_id=legacy_admin_id,
    )
    if not parent.is_dir():
        raise NotFoundError("目标文件夹不存在")
    if (parent / clean_name).exists():
        raise ValidationError("已存在同名项目", code="upload_conflict")
    target = parent / clean_name
    if not _within(target.resolve(strict=False), root):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    try:
        target.mkdir()
    except OSError as exc:
        raise ValidationError(f"创建文件夹失败: {exc}", code="upload_failed") from exc
    entry = _entry_dict(target, root, owner_id)
    entry["parent_relative"] = clean_dir
    return entry


def _existing_entry(
    config: Config,
    relative: str,
    *,
    owner_id: str | None,
    legacy_admin_id: str | None,
) -> tuple[Path, Path, str, Path]:
    root, path, clean = _resolve_owner_path(
        config,
        relative,
        owner_id=owner_id,
        legacy_admin_id=legacy_admin_id,
    )
    if not clean:
        raise ValidationError("不能操作上传根目录", code="invalid_upload_path")
    if not path.exists():
        raise NotFoundError("项目不存在")
    lexical = root / clean
    if lexical.is_symlink():
        raise ForbiddenError("不允许操作符号链接", code="upload_not_allowed")
    return root, path, clean, lexical


def rename_entry(
    config: Config,
    *,
    relative: str,
    new_name: str,
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
) -> dict[str, Any]:
    root, path, _clean, lexical = _existing_entry(
        config, relative, owner_id=owner_id, legacy_admin_id=legacy_admin_id
    )
    clean_name = _safe_folder_name(new_name) if path.is_dir() else _safe_name(new_name)
    target = lexical.parent / clean_name
    if target.exists():
        raise ValidationError("已存在同名项目", code="upload_conflict")
    if not _within(target.resolve(strict=False), root):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    try:
        lexical.rename(target)
    except OSError as exc:
        raise ValidationError(f"重命名失败: {exc}", code="upload_failed") from exc
    return _entry_dict(target, root, owner_id)


def move_entry(
    config: Config,
    *,
    relative: str,
    target_dir: str,
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
) -> dict[str, Any]:
    root, _path, clean, lexical = _existing_entry(
        config, relative, owner_id=owner_id, legacy_admin_id=legacy_admin_id
    )
    clean_target = normalize_relative_path(target_dir)
    current_parent = "/".join(clean.split("/")[:-1])
    if clean_target == current_parent:
        raise ValidationError("项目已在目标文件夹中", code="invalid_upload_path")
    if clean_target == clean or clean_target.startswith(clean + "/"):
        raise ValidationError("不能移动到自身或子目录", code="invalid_upload_path")
    destination = (root / clean_target).resolve(strict=False) if clean_target else root
    if not _within(destination, root):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    if not destination.is_dir():
        raise NotFoundError("目标文件夹不存在")
    final_name = _unique_entry_name(destination, lexical.name)
    target = destination / final_name
    if not _within(target.resolve(strict=False), root):
        raise ForbiddenError("上传路径不在允许目录内", code="upload_not_allowed")
    try:
        lexical.rename(target)
    except OSError as exc:
        raise ValidationError(f"移动失败: {exc}", code="upload_failed") from exc
    return _entry_dict(target, root, owner_id)


def delete_entry(
    config: Config,
    *,
    relative: str,
    owner_id: str | None = None,
    legacy_admin_id: str | None = None,
) -> None:
    _root, path, _clean, lexical = _existing_entry(
        config, relative, owner_id=owner_id, legacy_admin_id=legacy_admin_id
    )
    try:
        if path.is_dir():
            shutil.rmtree(lexical)
        else:
            lexical.unlink()
    except OSError as exc:
        raise ValidationError(f"删除失败: {exc}", code="upload_failed") from exc
