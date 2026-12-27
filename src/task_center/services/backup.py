"""Backup, verify, restore and daily schedule registration (issue #41).

Pure service layer used by ``self-loop backup ...`` and tests.  All filesystem
and SQLite work happens in synchronous helpers; the public async functions wrap
them with :func:`asyncio.to_thread` so callers never block the service event
loop.  Synchronous ``*_sync`` variants are exported for the CLI and scripts.

Snapshot layout (``<backup_dir>/<YYYYMMDDTHHMMSSZ>/``, mode ``0700``)::

    manifest.json                 format_version=1 metadata + file hashes
    task-center.db                SQLite Online Backup API copy (not raw copy)
    config/<main config>          primary self-loop.toml / task-center.toml
    state/plugins-state.json      plugin state (only env names, no secrets)
    state/ai-config.json          AI settings (only env names, no secrets)
    state/onboarding.json         onboarding marker
    files/uploads/legacy/...      legacy artifacts.upload_dir files
    files/uploads/spaces/<o>/...  <data_dir>/spaces/<owner>/uploads files
    files/health/...              <health.data_dir> JSON files

Never included by default: ``logs/``, artifact roots (``var/radar`` etc.),
caches, WAL/SHM files, ``.env``, secret files and Garmin tokens.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from task_center import __version__
from task_center.config import (
    AI_STATE_FILENAME,
    CONFIG_CANDIDATE_NAMES,
    ONBOARDING_STATE_FILENAME,
    PLUGIN_STATE_FILENAME,
    Config,
)
from task_center.errors import AppError, ValidationError

FORMAT_VERSION = 1
SNAPSHOT_ID_RE = re.compile(r"^\d{8}T\d{6}Z$")
SNAPSHOT_TIME_FORMAT = "%Y%m%dT%H%M%SZ"
STATE_FILES = (PLUGIN_STATE_FILENAME, AI_STATE_FILENAME, ONBOARDING_STATE_FILENAME)
DEFAULT_KEEP = 7
DEFAULT_LOCK_TIMEOUT = 2.0
DEFAULT_SCHEDULE_CRON = "15 4 * * *"
BACKUP_SCRIPT_NAME = "SelfLoop 每日备份"
BACKUP_TASK_NAME = "SelfLoop 每日备份"
BACKUP_SCRIPT_DESCRIPTION = (
    "每日定时创建 SelfLoop 备份快照（self-loop backup create --json），"
    "按 [backup].keep 保留最近快照。"
)
BACKUP_SCHEDULE_REQUIRES = (
    "需要启用 automation 插件以提供 automation.argv 执行器；"
    "插件禁用时定时执行会明确记录失败且不影响服务运行。"
)
EXCLUDED_PATHS = (
    "logs/",
    "artifact_roots (例如 var/radar)",
    "caches",
    "WAL/SHM files",
    ".env",
    "secret/key files",
    "Garmin token",
)


class BackupError(AppError):
    status_code = 400
    code = "backup_failed"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _backup_dir(config: Config) -> Path:
    return Path(config.backup.resolved_dir(config.data_dir)).expanduser().resolve()


def _chmod(path: Path, mode: int) -> None:
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _stamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime(SNAPSHOT_TIME_FORMAT)


def _iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_bytes(target: Path, data: bytes, *, mode: int = 0o600) -> None:
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _chmod(tmp, mode)
        os.replace(tmp, target)
        _chmod(target, mode)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_rel_path(rel: str) -> str | None:
    """Return an error message when ``rel`` is not a safe relative path."""

    if not isinstance(rel, str) or not rel:
        return "路径为空"
    if "\x00" in rel or "\\" in rel:
        return f"路径包含非法字符: {rel}"
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return f"不允许绝对路径: {rel}"
    parts = rel.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return f"路径包含穿越片段: {rel}"
    return None


def _snapshot_path_allowed(rel: str) -> bool:
    """True when ``rel`` belongs to the documented snapshot layout."""

    if _validate_rel_path(rel) is not None:
        return False
    if rel == "task-center.db":
        return True
    for prefix in ("files/uploads/legacy/", "files/health/"):
        if rel.startswith(prefix) and rel[len(prefix) :]:
            return True
    if rel.startswith("files/uploads/spaces/"):
        rest = rel[len("files/uploads/spaces/") :]
        parts = rest.split("/")
        return len(parts) >= 2 and all(bool(part) for part in parts)
    if rel.startswith("config/"):
        name = rel[len("config/") :]
        return (
            "/" not in name
            and name.endswith(".toml")
            and not name.startswith(".")
            and not name.endswith(".local.toml")
            and name != ".env"
        )
    if rel.startswith("state/"):
        name = rel[len("state/") :]
        return name in STATE_FILES
    return False


def _manifest_required_fields(manifest: Any) -> list[str]:
    missing: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest 必须是 JSON 对象"]
    for key in (
        "format_version",
        "created_at",
        "app_version",
        "schema_version",
        "scope",
        "files",
        "db_integrity",
        "warnings",
    ):
        if key not in manifest:
            missing.append(f"manifest 缺少字段: {key}")
    if "format_version" in manifest and manifest.get("format_version") != FORMAT_VERSION:
        missing.append(
            f"不支持的 format_version: {manifest.get('format_version')}（期望 {FORMAT_VERSION}）"
        )
    if "files" in manifest and not isinstance(manifest.get("files"), list):
        missing.append("manifest.files 必须是数组")
    return missing


def _read_manifest(snapshot_dir: Path) -> dict[str, Any]:
    path = snapshot_dir / "manifest.json"
    if not path.is_file() or path.is_symlink():
        raise BackupError(f"快照缺少 manifest.json: {snapshot_dir}", code="manifest_missing")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BackupError(f"manifest.json 无法解析: {exc}", code="manifest_invalid") from exc
    if not isinstance(raw, dict):
        raise BackupError("manifest.json 必须是 JSON 对象", code="manifest_invalid")
    return raw


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _snapshot_lock(backup_dir: Path, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[None]:
    """Exclusive ``flock`` on ``<backup_dir>/.lock`` preventing overlap."""

    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    _chmod(backup_dir, 0o700)
    lock_path = backup_dir / ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    _chmod(lock_path, 0o600)
    deadline = time.monotonic() + max(0.0, timeout)
    locked = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise BackupError(
                        "另一个备份/恢复/清理任务正在运行（备份锁被占用）",
                        code="backup_locked",
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        if locked:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


# ---------------------------------------------------------------------------
# Snapshot creation
# ---------------------------------------------------------------------------


def _iter_source_files(
    root: Path,
    *,
    warnings: list[str],
    label: str,
    suffix: str | None = None,
) -> list[tuple[str, Path]]:
    """Collect regular files under ``root`` (symlinks are refused/skipped)."""

    if not root.exists():
        return []
    if root.is_symlink():
        warnings.append(f"跳过符号链接目录 {label}: {root}")
        return []
    root_resolved = root.resolve()
    collected: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        # Refuse symlinked directories (never descend, never copy through them).
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            child = current / name
            if child.is_symlink():
                warnings.append(f"跳过符号链接目录 {label}: {child}")
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            path = current / name
            if path.is_symlink():
                target = ""
                with contextlib.suppress(OSError):
                    target = str(path.resolve())
                warnings.append(f"跳过符号链接 {label}: {path} -> {target}")
                continue
            try:
                resolved = path.resolve()
            except OSError:
                warnings.append(f"跳过无法解析的路径 {label}: {path}")
                continue
            if not _is_relative_to(resolved, root_resolved):
                warnings.append(f"跳过根外路径 {label}: {path}")
                continue
            if suffix is not None and path.suffix.lower() != suffix:
                continue
            relative = path.relative_to(root).as_posix()
            if _validate_rel_path(relative) is not None:
                warnings.append(f"跳过非法相对路径 {label}: {path}")
                continue
            collected.append((relative, path))
    return collected


def _copy_snapshot_file(
    source: Path,
    snapshot_root: Path,
    rel: str,
    *,
    mode: int = 0o600,
) -> dict[str, Any]:
    target = snapshot_root / rel
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = source.read_bytes()
    _atomic_write_bytes(target, data, mode=mode)
    return {
        "path": rel,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _main_config_source(config: Config) -> Path | None:
    if config.config_path is not None and config.config_path.is_file():
        candidate = config.config_path
    else:
        candidate = None
        for name in CONFIG_CANDIDATE_NAMES:
            option = config.project_root / name
            if option.is_file():
                candidate = option
                break
    if candidate is None:
        return None
    name = candidate.name
    if name.startswith(".") or name.endswith(".local.toml") or not name.endswith(".toml"):
        return None
    return candidate


def _backup_database(
    config: Config, snapshot_tmp: Path
) -> tuple[dict[str, Any] | None, str, str | None]:
    """Create a consistent DB snapshot via the SQLite online backup API."""

    db_path = config.database_path
    if not db_path.is_file():
        return None, "missing", None
    tmp_target = snapshot_tmp / ".task-center.db.tmp"
    dest_path = snapshot_tmp / "task-center.db"
    source_uri = f"file:{quote(str(db_path))}?mode=ro"
    source: sqlite3.Connection | None = None
    dest: sqlite3.Connection | None = None
    try:
        source = sqlite3.connect(source_uri, uri=True, timeout=10.0)
        dest = sqlite3.connect(tmp_target)
        source.backup(dest)
        integrity_rows = [str(row[0]) for row in dest.execute("PRAGMA integrity_check").fetchall()]
        if integrity_rows != ["ok"]:
            raise BackupError(
                f"数据库备份完整性检查失败: {'; '.join(integrity_rows)}",
                code="db_integrity_failed",
            )
        schema_version: str | None = None
        has_meta = dest.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_meta'"
        ).fetchone()
        if has_meta is not None:
            row = dest.execute(
                "SELECT value FROM schema_meta WHERE key='schema_version'"
            ).fetchone()
            if row is not None and row[0] is not None:
                schema_version = str(row[0])
        with contextlib.suppress(sqlite3.Error):
            dest.execute("PRAGMA journal_mode=DELETE")
        dest.commit()
    except sqlite3.Error as exc:
        raise BackupError(f"数据库在线备份失败: {exc}", code="db_backup_failed") from exc
    finally:
        if dest is not None:
            with contextlib.suppress(sqlite3.Error):
                dest.close()
        if source is not None:
            with contextlib.suppress(sqlite3.Error):
                source.close()
    for sidecar in (
        tmp_target.with_name(f"{tmp_target.name}-wal"),
        tmp_target.with_name(f"{tmp_target.name}-shm"),
    ):
        with contextlib.suppress(OSError):
            sidecar.unlink(missing_ok=True)
    if not tmp_target.is_file():
        raise BackupError("数据库在线备份未生成文件", code="db_backup_failed")
    os.replace(tmp_target, dest_path)
    _chmod(dest_path, 0o600)
    return (
        {
            "path": "task-center.db",
            "size": dest_path.stat().st_size,
            "sha256": _sha256_file(dest_path),
        },
        "ok",
        schema_version,
    )


def _finalize_snapshot(
    config: Config,
    *,
    now: datetime | None = None,
    kind: str = "manual",
) -> dict[str, Any]:
    started = time.monotonic()
    backup_dir = _backup_dir(config)
    at = now or _utcnow()
    snapshot_id = _stamp(at)
    # Pick a free timestamp id (never overwrite an existing snapshot).
    bump = 0
    while (backup_dir / snapshot_id).exists():
        bump += 1
        snapshot_id = _stamp(at + timedelta(seconds=bump))
    snapshot_tmp = backup_dir / f".tmp-{snapshot_id}-{uuid.uuid4().hex[:8]}"
    snapshot_final = backup_dir / snapshot_id
    files: list[dict[str, Any]] = []
    warnings: list[str] = [
        "默认不包含 logs/、artifact roots（如 var/radar）、缓存、WAL/SHM、.env、"
        "密钥文件与 Garmin token；这些内容需另行备份或可重新生成。"
    ]
    scope: dict[str, Any] = {
        "database": False,
        "config": [],
        "state": [],
        "uploads": bool(config.backup.include_uploads),
        "health": bool(config.backup.include_health),
        "excluded": list(EXCLUDED_PATHS),
    }
    try:
        backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _chmod(backup_dir, 0o700)
        snapshot_tmp.mkdir(mode=0o700)
        _chmod(snapshot_tmp, 0o700)

        db_entry, db_integrity, schema_version = _backup_database(config, snapshot_tmp)
        if db_entry is not None:
            files.append(db_entry)
            scope["database"] = True
        else:
            warnings.append("数据库文件不存在，本次快照未包含 task-center.db")

        config_source = _main_config_source(config)
        if config_source is not None:
            rel = f"config/{config_source.name}"
            files.append(_copy_snapshot_file(config_source, snapshot_tmp, rel))
            scope["config"].append(config_source.name)
        else:
            warnings.append("未找到可备份的主配置 TOML（self-loop.toml / task-center.toml）")

        for name in STATE_FILES:
            source = config.data_dir / name
            if not source.is_file() or source.is_symlink():
                continue
            rel = f"state/{name}"
            files.append(_copy_snapshot_file(source, snapshot_tmp, rel))
            scope["state"].append(name)

        if config.backup.include_uploads:
            legacy = config.artifact_upload_dir
            if legacy is not None:
                legacy_root = Path(legacy).expanduser()
                for relative, path in _iter_source_files(
                    legacy_root, warnings=warnings, label="legacy uploads"
                ):
                    rel = f"files/uploads/legacy/{relative}"
                    files.append(_copy_snapshot_file(path, snapshot_tmp, rel))
            spaces_dir = config.data_dir / "spaces"
            if spaces_dir.is_dir() and not spaces_dir.is_symlink():
                for owner_dir in sorted(spaces_dir.iterdir()):
                    if owner_dir.is_symlink() or not owner_dir.is_dir():
                        continue
                    uploads = owner_dir / "uploads"
                    if not uploads.is_dir() or uploads.is_symlink():
                        continue
                    owner = owner_dir.name
                    if _validate_rel_path(owner) is not None or "/" in owner:
                        warnings.append(f"跳过非法空间目录名: {owner}")
                        continue
                    for relative, path in _iter_source_files(
                        uploads, warnings=warnings, label=f"spaces/{owner}/uploads"
                    ):
                        rel = f"files/uploads/spaces/{owner}/{relative}"
                        files.append(_copy_snapshot_file(path, snapshot_tmp, rel))

        if config.backup.include_health:
            health_dir = config.health.data_dir
            for relative, path in _iter_source_files(
                health_dir,
                warnings=warnings,
                label="health",
                suffix=".json",
            ):
                rel = f"files/health/{relative}"
                files.append(_copy_snapshot_file(path, snapshot_tmp, rel))

        files.sort(key=lambda item: str(item["path"]))
        manifest = {
            "format_version": FORMAT_VERSION,
            "snapshot_id": snapshot_id,
            "kind": kind,
            "created_at": _iso_utc(at),
            "app_version": __version__,
            "schema_version": schema_version,
            "scope": scope,
            "files": files,
            "db_integrity": db_integrity,
            "warnings": warnings,
        }
        manifest_path = snapshot_tmp / "manifest.json"
        _atomic_write_bytes(
            manifest_path,
            (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            mode=0o600,
        )
        # Ensure all snapshot directories are 0700 before publishing.
        for dirpath, _dirnames, _filenames in os.walk(snapshot_tmp):
            _chmod(Path(dirpath), 0o700)
        os.replace(snapshot_tmp, snapshot_final)
        _chmod(snapshot_final, 0o700)
    except Exception as exc:
        shutil.rmtree(snapshot_tmp, ignore_errors=True)
        if isinstance(exc, BackupError):
            raise
        if isinstance(exc, OSError):
            raise BackupError(f"创建备份快照失败: {exc}", code="backup_create_failed") from exc
        raise

    size_bytes = _snapshot_size(snapshot_final)
    duration_ms = round((time.monotonic() - started) * 1000, 3)
    return {
        "ok": True,
        "snapshot_id": snapshot_id,
        "id": snapshot_id,
        "kind": kind,
        "path": str(snapshot_final),
        "created_at": manifest["created_at"],
        "app_version": manifest["app_version"],
        "schema_version": manifest["schema_version"],
        "scope": scope,
        "size_bytes": size_bytes,
        "duration_ms": duration_ms,
        "files": len(files) + 1,
        "warnings": warnings,
        "manifest": manifest,
    }


def _snapshot_size(path: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            with contextlib.suppress(OSError):
                total += (Path(dirpath) / name).stat().st_size
    return total


def _valid_snapshot_dirs(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    result: list[Path] = []
    for entry in sorted(backup_dir.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not SNAPSHOT_ID_RE.match(entry.name):
            continue
        try:
            manifest = _read_manifest(entry)
        except BackupError:
            continue
        if _manifest_required_fields(manifest):
            continue
        result.append(entry)
    return result


def _snapshot_sort_key(entry: Path) -> tuple[str, str]:
    try:
        manifest = _read_manifest(entry)
        created = str(manifest.get("created_at") or "")
    except BackupError:
        created = ""
    return (created, entry.name)


def _prune_locked(backup_dir: Path, keep: int) -> dict[str, Any]:
    keep = max(1, int(keep))
    snapshots = sorted(_valid_snapshot_dirs(backup_dir), key=_snapshot_sort_key)
    removed: list[str] = []
    while len(snapshots) > keep:
        oldest = snapshots.pop(0)
        if not snapshots:
            # Always retain the newest valid snapshot.
            snapshots.append(oldest)
            break
        shutil.rmtree(oldest, ignore_errors=True)
        removed.append(oldest.name)
    return {"removed": removed, "kept": [entry.name for entry in snapshots]}


def _create_snapshot_locked(
    config: Config,
    *,
    now: datetime | None = None,
    kind: str = "manual",
    prune: bool = True,
) -> dict[str, Any]:
    result = _finalize_snapshot(config, now=now, kind=kind)
    backup_dir = _backup_dir(config)
    if prune:
        keep = config.backup.keep if config.backup.keep >= 1 else DEFAULT_KEEP
        pruned = _prune_locked(backup_dir, keep)
        result["pruned"] = pruned["removed"]
        result["removed"] = pruned["removed"]
        result["kept"] = pruned["kept"]
    else:
        result["pruned"] = []
        result["removed"] = []
    return result


def create_backup_sync(
    config: Config,
    *,
    now: datetime | None = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> dict[str, Any]:
    """Create one snapshot, prune old snapshots and return details."""

    backup_dir = _backup_dir(config)
    with _snapshot_lock(backup_dir, timeout=lock_timeout):
        return _create_snapshot_locked(config, now=now, kind="manual", prune=True)


async def create_backup(
    config: Config,
    *,
    now: datetime | None = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> dict[str, Any]:
    """Async wrapper (runs filesystem/SQLite work in a worker thread)."""

    return await asyncio.to_thread(create_backup_sync, config, now=now, lock_timeout=lock_timeout)


def prune_snapshots_sync(
    config: Config,
    *,
    keep: int | None = None,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> dict[str, Any]:
    backup_dir = _backup_dir(config)
    effective_keep = keep if keep is not None else config.backup.keep
    with _snapshot_lock(backup_dir, timeout=lock_timeout):
        return _prune_locked(backup_dir, effective_keep)


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def list_snapshots_sync(config: Config) -> list[dict[str, Any]]:
    backup_dir = _backup_dir(config)
    items: list[dict[str, Any]] = []
    for entry in _valid_snapshot_dirs(backup_dir):
        try:
            manifest = _read_manifest(entry)
        except BackupError:
            continue
        items.append(
            {
                "id": entry.name,
                "snapshot_id": entry.name,
                "kind": str(manifest.get("kind") or "manual"),
                "path": str(entry),
                "created_at": manifest.get("created_at"),
                "size_bytes": _snapshot_size(entry),
                "app_version": manifest.get("app_version"),
                "schema_version": manifest.get("schema_version"),
                "scope": manifest.get("scope"),
            }
        )
    items.sort(key=lambda item: (str(item.get("created_at") or ""), str(item["id"])), reverse=True)
    return items


async def list_snapshots(config: Config) -> list[dict[str, Any]]:
    return await asyncio.to_thread(list_snapshots_sync, config)


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def resolve_snapshot_dir(config: Config, ref: str) -> Path:
    raw = str(ref)
    candidate = Path(raw).expanduser()
    if candidate.exists():
        return candidate.resolve()
    if "/" in raw or "\\" in raw or raw in {".", ".."}:
        raise BackupError(f"快照不存在: {ref}", code="snapshot_not_found")
    if not SNAPSHOT_ID_RE.match(raw):
        raise BackupError(f"非法的快照 id: {ref}", code="invalid_snapshot_id")
    path = _backup_dir(config) / raw
    if not path.is_dir():
        raise BackupError(f"快照不存在: {ref}", code="snapshot_not_found")
    return path


def verify_snapshot_path(snapshot_dir: Path) -> dict[str, Any]:
    """Verify manifest, file sizes/hashes, path safety and DB integrity."""

    errors: list[str] = []
    checks: dict[str, Any] = {}
    root = Path(snapshot_dir)
    result: dict[str, Any] = {
        "ok": False,
        "valid": False,
        "snapshot_id": root.name,
        "path": str(root),
        "errors": errors,
        "checks": checks,
    }
    if not root.exists() or not root.is_dir():
        errors.append(f"快照目录不存在: {root}")
        result["reason"] = "; ".join(errors)
        return result
    if root.is_symlink():
        errors.append(f"快照目录不能是符号链接: {root}")
        result["reason"] = "; ".join(errors)
        return result
    if not SNAPSHOT_ID_RE.match(root.name):
        errors.append(f"非法的快照目录名: {root.name}")
    root_resolved = root.resolve()
    try:
        manifest = _read_manifest(root)
    except BackupError as exc:
        errors.append(exc.message)
        result["reason"] = "; ".join(errors)
        return result
    manifest_errors = _manifest_required_fields(manifest)
    errors.extend(manifest_errors)
    checks["manifest"] = "ok" if not manifest_errors else "failed"
    result["manifest"] = manifest

    files = manifest.get("files")
    if isinstance(files, list):
        seen: set[str] = set()
        for index, entry in enumerate(files):
            if not isinstance(entry, dict):
                errors.append(f"files[{index}] 必须是对象")
                continue
            rel = entry.get("path")
            if not isinstance(rel, str):
                errors.append(f"files[{index}].path 必须是字符串")
                continue
            rel_error = _validate_rel_path(rel)
            if rel_error is not None:
                errors.append(f"非法路径 {rel!r}: {rel_error}")
                continue
            if not _snapshot_path_allowed(rel):
                errors.append(f"非法路径 {rel}: 不在允许的快照布局内")
                continue
            if rel in seen:
                errors.append(f"files 中存在重复路径: {rel}")
                continue
            seen.add(rel)
            expected_size = entry.get("size")
            expected_hash = entry.get("sha256")
            if (
                not isinstance(expected_size, int)
                or isinstance(expected_size, bool)
                or expected_size < 0
            ):
                errors.append(f"files[{index}].size 非法: {rel}")
                continue
            if not isinstance(expected_hash, str) or not re.fullmatch(
                r"[0-9a-f]{64}", expected_hash
            ):
                errors.append(f"files[{index}].sha256 非法: {rel}")
                continue
            target = root / rel
            # Never follow symlinks inside the snapshot.
            current = root_resolved
            symlink_hit: Path | None = None
            for part in Path(rel).parts:
                current = current / part
                if current.is_symlink():
                    symlink_hit = current
                    break
            if symlink_hit is not None:
                errors.append(f"快照内不允许符号链接: {rel}")
                continue
            target_resolved = target.resolve(strict=False)
            if not _is_relative_to(target_resolved, root_resolved):
                errors.append(f"非法路径（超出快照目录）: {rel}")
                continue
            if not target.is_file():
                errors.append(f"文件缺失: {rel}")
                continue
            actual_size = target.stat().st_size
            if actual_size != expected_size:
                errors.append(f"大小不一致: {rel}（期望 {expected_size}，实际 {actual_size}）")
            try:
                actual_hash = _sha256_file(target)
            except OSError as exc:
                errors.append(f"无法读取文件 {rel}: {exc}")
                continue
            if actual_hash != expected_hash:
                errors.append(f"sha256 不一致: {rel}")

    db_declared = isinstance(files, list) and any(
        isinstance(entry, dict) and entry.get("path") == "task-center.db" for entry in files
    )
    db_integrity = manifest.get("db_integrity")
    db_path = root / "task-center.db"
    if db_declared:
        if not db_path.is_file() or db_path.is_symlink():
            errors.append("缺少 task-center.db")
        else:
            try:
                uri = f"file:{quote(str(db_path.resolve()))}?mode=ro&immutable=1"
                conn = sqlite3.connect(uri, uri=True, timeout=5.0)
                try:
                    rows = [
                        str(row[0]) for row in conn.execute("PRAGMA integrity_check").fetchall()
                    ]
                finally:
                    conn.close()
                if rows != ["ok"]:
                    errors.append(f"数据库损坏（PRAGMA integrity_check）: {'; '.join(rows)}")
                checks["db_integrity"] = "ok" if rows == ["ok"] else "failed"
            except sqlite3.Error as exc:
                errors.append(f"数据库无法打开: {exc}")
                checks["db_integrity"] = "failed"
        if db_integrity not in {"ok", None}:
            errors.append(f"manifest.db_integrity 非 ok: {db_integrity}")
    elif db_integrity not in {"missing", None}:
        errors.append(f"manifest 声明 db_integrity={db_integrity} 但缺少 task-center.db 条目")
    else:
        checks["db_integrity"] = "missing"

    result["ok"] = not errors
    result["valid"] = not errors
    result["reason"] = "ok" if not errors else "; ".join(errors)
    result["errors"] = errors
    return result


def verify_backup_sync(config: Config, ref: str | Path) -> dict[str, Any]:
    try:
        snapshot_dir = resolve_snapshot_dir(config, str(ref))
    except BackupError as exc:
        return {
            "ok": False,
            "valid": False,
            "snapshot_id": str(ref),
            "path": "",
            "errors": [exc.message],
            "reason": exc.message,
            "checks": {},
        }
    return verify_snapshot_path(snapshot_dir)


async def verify_backup(config: Config, ref: str | Path) -> dict[str, Any]:
    return await asyncio.to_thread(verify_backup_sync, config, ref)


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


def _has_current_data(config: Config) -> bool:
    if config.database_path.exists():
        return True
    if config.config_path is not None and config.config_path.exists():
        return True
    if any((config.project_root / name).exists() for name in CONFIG_CANDIDATE_NAMES):
        return True
    if any((config.data_dir / name).exists() for name in STATE_FILES):
        return True
    if config.artifact_upload_dir is not None and Path(config.artifact_upload_dir).exists():
        return True
    spaces = config.data_dir / "spaces"
    if spaces.is_dir() and any(spaces.iterdir()):
        return True
    return config.health.data_dir.exists()


def _check_database_not_busy(config: Config) -> None:
    """Try to take a short exclusive lock; refuse when the DB is in use."""

    db_path = config.database_path
    if not db_path.exists():
        return
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(db_path), timeout=0.25, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=250")
        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        conn.execute("ROLLBACK")
    except sqlite3.Error as exc:
        raise BackupError(
            "数据库正被占用（可能有运行中的 SelfLoop 服务或写入事务），"
            f"请先停止服务后再恢复: {exc}",
            code="database_busy",
        ) from exc
    finally:
        if conn is not None:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            with contextlib.suppress(sqlite3.Error):
                conn.close()


def _reject_symlink_chain(root: Path, rel: str, *, label: str, is_space_upload: bool) -> None:
    """Refuse symlinked roots/intermediate dirs that could escape allowed roots."""

    base = root.expanduser()
    if base.is_symlink():
        raise BackupError(
            f"恢复根目录是符号链接（{label}），拒绝写入: {base}", code="symlink_target"
        )
    if is_space_upload:
        # root is ``.../spaces/<owner>/uploads``: check spaces, owner, uploads.
        for parent in (base.parent.parent, base.parent, base):
            if parent.is_symlink():
                raise BackupError(
                    f"目标路径包含符号链接（{label}），拒绝写入: {parent}",
                    code="symlink_target",
                )
    if rel:
        current = base
        for part in Path(rel).parts:
            current = current / part
            if current.is_symlink():
                raise BackupError(
                    f"目标路径包含符号链接（{label}），拒绝写入: {current}",
                    code="symlink_target",
                )
    # Dangling symlinks on the target itself still count as symlinks.
    target = base / rel if rel else base
    if target.is_symlink():
        raise BackupError(
            f"目标路径包含符号链接（{label}），拒绝写入: {target}", code="symlink_target"
        )


def _safe_target(root: Path, rel: str, *, label: str, is_space_upload: bool = False) -> Path:
    """Resolve ``root/rel`` and refuse traversal / root-escaping symlinks."""

    rel_error = _validate_rel_path(rel)
    if rel_error is not None:
        raise BackupError(f"非法恢复路径 {rel!r}: {rel_error}", code="invalid_restore_path")
    _reject_symlink_chain(root, rel, label=label, is_space_upload=is_space_upload)
    root_resolved = root.expanduser().resolve()
    current = root_resolved
    # Reject any symlink component between root and target.
    for part in Path(rel).parts:
        current = current / part
        if current.is_symlink():
            raise BackupError(
                f"目标路径包含符号链接（{label}），拒绝写入: {current}",
                code="symlink_target",
            )
    target = (root_resolved / rel).resolve(strict=False)
    if not _is_relative_to(target, root_resolved):
        raise BackupError(f"恢复目标超出允许目录（{label}）: {rel}", code="path_outside_root")
    return target


def _restore_target_for(config: Config, rel: str) -> dict[str, Any]:
    rel_error = _validate_rel_path(rel)
    if rel_error is not None:
        raise BackupError(f"非法恢复路径 {rel!r}: {rel_error}", code="invalid_restore_path")
    if rel == "task-center.db":
        data_dir = config.data_dir.expanduser().resolve()
        if config.database_path.parent.expanduser().resolve() != data_dir:
            raise BackupError("数据库恢复目标超出数据目录", code="path_outside_root")
        target = _safe_target(data_dir, config.database_path.name, label="database")
        return {"kind": "db", "target": target, "root": data_dir}
    if rel.startswith("config/"):
        name = rel[len("config/") :]
        if (
            "/" in name
            or not name.endswith(".toml")
            or name.startswith(".")
            or name.endswith(".local.toml")
            or name == ".env"
        ):
            raise BackupError(f"非法的配置文件名: {name}", code="invalid_restore_path")
        project_root = config.project_root.expanduser().resolve()
        if config.config_path is not None and config.config_path.name == name:
            target = _safe_target(project_root, name, label="config")
        else:
            target = project_root / name
        if target.parent.resolve(strict=False) != project_root:
            raise BackupError(f"配置恢复目标超出项目根目录: {name}", code="path_outside_root")
        return {"kind": "config", "target": target, "root": project_root}
    if rel.startswith("state/"):
        name = rel[len("state/") :]
        if name not in STATE_FILES:
            raise BackupError(f"不允许恢复的状态文件: {name}", code="invalid_restore_path")
        data_dir = config.data_dir.expanduser().resolve()
        target = data_dir / name
        if target.parent != data_dir:
            raise BackupError(f"状态恢复目标超出数据目录: {name}", code="path_outside_root")
        return {"kind": "state", "target": target, "root": data_dir}
    if rel.startswith("files/uploads/legacy/"):
        if config.artifact_upload_dir is None:
            raise BackupError(
                "未配置 artifacts.upload_dir，无法恢复旧上传目录", code="no_upload_dir"
            )
        relative = rel[len("files/uploads/legacy/") :]
        root = Path(config.artifact_upload_dir).expanduser()
        return {
            "kind": "upload",
            "target": _safe_target(root, relative, label="legacy uploads"),
            "root": root,
        }
    if rel.startswith("files/uploads/spaces/"):
        rest = rel[len("files/uploads/spaces/") :]
        parts = rest.split("/")
        if len(parts) < 2:
            raise BackupError(f"非法上传路径: {rel}", code="invalid_restore_path")
        owner = parts[0]
        if _validate_rel_path(owner) is not None or "/" in owner:
            raise BackupError(f"非法空间目录名: {owner}", code="invalid_restore_path")
        relative = "/".join(parts[1:])
        root = config.data_dir.expanduser().resolve() / "spaces" / owner / "uploads"
        return {
            "kind": "upload",
            "target": _safe_target(
                root, relative, label=f"spaces/{owner}/uploads", is_space_upload=True
            ),
            "root": root,
        }
    if rel.startswith("files/health/"):
        relative = rel[len("files/health/") :]
        if not relative.lower().endswith(".json"):
            raise BackupError(f"健康恢复只接受 JSON 文件: {rel}", code="invalid_restore_path")
        root = config.health.data_dir.expanduser()
        return {
            "kind": "health",
            "target": _safe_target(root, relative, label="health"),
            "root": root,
        }
    raise BackupError(f"不支持的恢复路径: {rel}", code="invalid_restore_path")


def _mkdirs_private(directory: Path, *, stop_at: Path) -> None:
    """Create ``directory`` and missing parents (up to stop_at) with 0700."""

    stop = stop_at.expanduser().resolve()
    target = directory.expanduser().resolve(strict=False)
    missing: list[Path] = []
    stop_missing = not stop.exists()
    current = target
    while current != stop and not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    target.mkdir(parents=True, exist_ok=True)
    if stop_missing and stop.exists():
        _chmod(stop, 0o700)
    for path in reversed(missing):
        _chmod(path, 0o700)


def _apply_restore_plan(
    config: Config,
    snapshot_dir: Path,
    manifest: dict[str, Any],
) -> dict[str, Any]:
    restored: list[str] = []
    for entry in manifest.get("files", []):
        rel = str(entry["path"])
        plan = _restore_target_for(config, rel)
        source = snapshot_dir / rel
        if not source.is_file() or source.is_symlink():
            raise BackupError(f"快照文件缺失: {rel}", code="restore_source_missing")
        target = Path(plan["target"])
        kind = str(plan["kind"])
        if kind == "db":
            root = Path(plan["root"])
            _mkdirs_private(target.parent, stop_at=root)
            tmp = target.with_name(f".{target.name}.restore.{uuid.uuid4().hex}.tmp")
            try:
                with source.open("rb") as reader, tmp.open("wb") as writer:
                    shutil.copyfileobj(reader, writer)
                    writer.flush()
                    os.fsync(writer.fileno())
                _chmod(tmp, 0o600)
                os.replace(tmp, target)
                _chmod(target, 0o600)
            finally:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = target.with_name(f"{target.name}{suffix}")
                with contextlib.suppress(OSError):
                    sidecar.unlink(missing_ok=True)
            restored.append(rel)
            continue
        root = Path(plan["root"])
        _mkdirs_private(target.parent, stop_at=root)
        data = source.read_bytes()
        mode = 0o600
        if kind in {"upload", "health"}:
            mode = 0o600
        _atomic_write_bytes(target, data, mode=mode)
        restored.append(rel)
    return {"restored": restored, "count": len(restored)}


def restore_backup_sync(
    config: Config,
    ref: str | Path,
    *,
    yes: bool = False,
    dry_run: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> dict[str, Any]:
    """Verify then restore a snapshot into the current configuration."""

    if not yes:
        raise BackupError("恢复会覆盖当前数据，请加 --yes 确认", code="confirmation_required")
    snapshot_dir = resolve_snapshot_dir(config, str(ref))
    verification = verify_snapshot_path(snapshot_dir)
    if not verification["ok"]:
        raise BackupError(
            f"快照校验失败，拒绝恢复: {verification['reason']}",
            code="verify_failed",
            details={"errors": verification.get("errors", [])},
        )
    manifest = verification["manifest"]
    plans: list[dict[str, Any]] = []
    for entry in manifest.get("files", []):
        plan = _restore_target_for(config, str(entry["path"]))
        plans.append(
            {
                "path": str(entry["path"]),
                "kind": plan["kind"],
                "target": str(plan["target"]),
            }
        )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "snapshot_id": snapshot_dir.name,
            "path": str(snapshot_dir),
            "files": plans,
            "count": len(plans),
            "pre_restore": None,
            "warnings": list(manifest.get("warnings") or []),
        }
    backup_dir = _backup_dir(config)
    with _snapshot_lock(backup_dir, timeout=lock_timeout):
        _check_database_not_busy(config)
        pre_restore: dict[str, Any] | None = None
        if _has_current_data(config):
            pre_restore = _create_snapshot_locked(config, kind="pre-restore", prune=False)
        applied = _apply_restore_plan(config, snapshot_dir, manifest)
        return {
            "ok": True,
            "dry_run": False,
            "snapshot_id": snapshot_dir.name,
            "path": str(snapshot_dir),
            "files": plans,
            "restored": applied["restored"],
            "count": applied["count"],
            "pre_restore": (
                {
                    "snapshot_id": pre_restore["snapshot_id"],
                    "path": pre_restore["path"],
                    "size_bytes": pre_restore["size_bytes"],
                }
                if pre_restore is not None
                else None
            ),
            "pre_restore_id": pre_restore["snapshot_id"] if pre_restore is not None else None,
            "warnings": list(manifest.get("warnings") or []),
        }


async def restore_backup(
    config: Config,
    ref: str | Path,
    *,
    yes: bool = False,
    dry_run: bool = False,
    lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        restore_backup_sync,
        config,
        ref,
        yes=yes,
        dry_run=dry_run,
        lock_timeout=lock_timeout,
    )


# ---------------------------------------------------------------------------
# Daily schedule registration
# ---------------------------------------------------------------------------


def _automation_plugin_active(config: Config) -> bool:
    plugins = config.plugins
    if "automation" in plugins.state_overrides:
        return bool(plugins.state_overrides["automation"])
    if "automation" in plugins.disabled:
        return False
    if "automation" in plugins.enabled:
        return True
    if "automation" in plugins.overrides:
        return bool(plugins.overrides["automation"])
    return False


def backup_script_argv() -> list[str]:
    return [sys.executable, "-m", "task_center.cli", "backup", "create", "--json"]


async def register_schedule(
    config: Config,
    *,
    cron: str = DEFAULT_SCHEDULE_CRON,
    user: str | None = None,
) -> dict[str, Any]:
    """Idempotently register the daily backup script, task and cron schedule."""

    from task_center.services import access, auth, schedules
    from task_center.services import scripts as scripts_service
    from task_center.services import tasks as tasks_service
    from task_center.storage.db import Database

    executable = sys.executable
    argv_template = [
        {"kind": "literal", "value": "-m"},
        {"kind": "literal", "value": "task_center.cli"},
        {"kind": "literal", "value": "backup"},
        {"kind": "literal", "value": "create"},
        {"kind": "literal", "value": "--json"},
    ]
    source_command = " ".join(backup_script_argv())
    project_root = config.project_root.expanduser().resolve()
    db = await Database.open(config)
    try:
        if user:
            resolved = await auth._resolve_user_ref(db, user)
            if resolved is None:
                raise BackupError(f"用户不存在: {user}", code="user_not_found")
            actor = auth.auth_user(resolved)
        else:
            actor = await access.ensure_default_admin(db)
        existing_script = next(
            (
                item
                for item in await scripts_service.list_scripts(
                    db, include_archived=True, actor=actor
                )
                if item["name"] == BACKUP_SCRIPT_NAME
            ),
            None,
        )
        if existing_script is not None and existing_script.get("archived_at"):
            raise BackupError("同名备份脚本已归档，请先恢复或改名", code="script_archived")
        if existing_script is None:
            script = await scripts_service.create_script(
                db,
                name=BACKUP_SCRIPT_NAME,
                description=BACKUP_SCRIPT_DESCRIPTION,
                executable=executable,
                argv_template=argv_template,
                params=[],
                cwd=str(project_root),
                timeout_seconds=3600,
                source_command=source_command,
                warnings=[],
                project_root=project_root,
                actor=actor,
            )
            script_id = script.id
            script_created = True
        else:
            script_id = str(existing_script["id"])
            script_created = False
            try:
                await scripts_service.update_script(
                    db,
                    script_id,
                    description=BACKUP_SCRIPT_DESCRIPTION,
                    cwd=str(project_root),
                    timeout_seconds=3600,
                    project_root=project_root,
                    actor=actor,
                )
            except (ValidationError, AppError) as exc:
                raise BackupError(f"更新备份脚本失败: {exc}", code="script_update_failed") from exc
        existing_task = next(
            (
                item
                for item in await tasks_service.list_tasks(db, include_archived=True, actor=actor)
                if item["name"] == BACKUP_TASK_NAME
            ),
            None,
        )
        if existing_task is not None and existing_task.get("archived_at"):
            raise BackupError("同名备份任务已归档，请先恢复或改名", code="task_archived")
        if existing_task is None:
            task = await tasks_service.create_task(
                db,
                config,
                name=BACKUP_TASK_NAME,
                description=BACKUP_SCRIPT_DESCRIPTION,
                script_id=script_id,
                params={},
                actor=actor,
            )
            task_id = str(task["id"])
            task_created = True
        else:
            task_id = str(existing_task["id"])
            task_created = False
        schedule = await schedules.upsert_schedule(
            db,
            config,
            task_id,
            actor=actor,
            cron=cron,
            enabled=True,
            allow_dangerous=False,
            success_policy=schedules.SUCCESS_KEEP,
        )
    finally:
        await db.close()
    automation_available = _automation_plugin_active(config)
    warnings: list[str] = []
    if not automation_available:
        warnings.append(BACKUP_SCHEDULE_REQUIRES)
    return {
        "ok": True,
        "script_id": script_id,
        "task_id": task_id,
        "script_created": script_created,
        "task_created": task_created,
        "cron": schedule.get("cron", cron),
        "schedule": schedule,
        "timezone": config.timezone,
        "project_root": str(project_root),
        "argv": backup_script_argv(),
        "automation_available": automation_available,
        "warnings": warnings,
    }
