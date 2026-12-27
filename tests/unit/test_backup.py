"""Tests for backup/restore/verify/schedule (issue #41)."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from typer.testing import CliRunner

import task_center.cli.main as cli
from task_center.config import BackupConfig, ConfigError, init_project, load_config
from task_center.executor.manager import ExecutorManager
from task_center.jobs import clear_job_handlers
from task_center.scheduler.manager import SchedulerManager
from task_center.services import backup
from task_center.services import schedules as schedules_service
from task_center.services import scripts as scripts_service
from task_center.services import tasks as tasks_service
from task_center.storage.db import SCHEMA_VERSION, Database


def _project(tmp_path: Path) -> tuple[Path, object]:
    """Create a temp project with config/main db and realistic data."""

    root = tmp_path.resolve()
    config_path = init_project(root)
    config = load_config(config_path)
    # extra test data: uploads, legacy uploads, health, state, secrets/logs
    config.artifact_upload_dir.mkdir(parents=True, exist_ok=True)
    (config.artifact_upload_dir / "legacy.md").write_text("# legacy\n", encoding="utf-8")
    space_dir = config.data_dir / "spaces" / "u_owner1" / "uploads"
    space_dir.mkdir(parents=True, exist_ok=True)
    (space_dir / "doc.txt").write_text("space upload", encoding="utf-8")
    health_weekly = config.health.weekly_dir
    health_weekly.mkdir(parents=True, exist_ok=True)
    (health_weekly / "2026-W52.json").write_text('{"week": "2026-W52"}\n', encoding="utf-8")
    (config.health.data_dir / "note.txt").write_text("not json", encoding="utf-8")
    (config.data_dir / "plugins-state.json").write_text(
        json.dumps({"plugins": {"automation": True}, "configs": {}}), encoding="utf-8"
    )
    (config.data_dir / "ai-config.json").write_text(
        json.dumps({"enabled": True, "api_key_env": "MY_KEY_ENV"}), encoding="utf-8"
    )
    (config.data_dir / "onboarding.json").write_text('{"done": true}\n', encoding="utf-8")
    # things that must NOT be included
    logs = config.data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "run.log").write_text("secret log", encoding="utf-8")
    radar = config.data_dir / "radar"
    radar.mkdir(parents=True, exist_ok=True)
    (radar / "artifact.md").write_text("radar artifact", encoding="utf-8")
    (config.project_root / ".env").write_text("MY_KEY_ENV=super-secret\n", encoding="utf-8")
    (config.project_root / "self-loop.local.toml").write_text(
        "[core]\ndata_dir='var'\n", encoding="utf-8"
    )
    token_dir = config.project_root / ".config" / "garmin"
    token_dir.mkdir(parents=True, exist_ok=True)
    (token_dir / "token").write_text("garmin-token-secret", encoding="utf-8")
    return root, config


async def _seed_db(config) -> None:
    db = await Database.open(config)
    try:
        await scripts_service.create_script(
            db,
            name="hello",
            description="hello script",
            executable="echo",
            argv_template=[{"kind": "literal", "value": "hi"}],
            params=[],
            cwd=str(config.project_root),
            timeout_seconds=60,
            source_command="echo hi",
            warnings=[],
            project_root=config.project_root,
        )
    finally:
        await db.close()


@pytest_asyncio.fixture
async def project(tmp_path: Path):
    _root, config = _project(tmp_path)
    await _seed_db(config)
    return config


def _snapshot_files(snapshot: Path) -> list[str]:
    return sorted(p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_backup_config_defaults_and_overrides(tmp_path: Path) -> None:
    config_path = init_project(tmp_path)
    config = load_config(config_path)
    assert config.backup.keep == 7
    assert config.backup.include_uploads is True
    assert config.backup.include_health is True
    assert config.backup_dir == (config.data_dir / "backups").resolve()
    assert config.backup.resolved_dir(config.data_dir) == (config.data_dir / "backups").resolve()

    custom = tmp_path / "custom.toml"
    custom_dir = tmp_path / "outside backups"
    custom.write_text(
        f'[backup]\ndir = "{custom_dir}"\nkeep = 3\n'
        "include_uploads = false\ninclude_health = false\n",
        encoding="utf-8",
    )
    loaded = load_config(custom)
    assert loaded.backup.dir == custom_dir.resolve()
    assert loaded.backup.keep == 3
    assert loaded.backup.include_uploads is False
    assert loaded.backup.include_health is False
    assert loaded.backup_dir == custom_dir.resolve()


@pytest.mark.parametrize(
    "text",
    [
        "[backup]\nkeep = 0\n",
        '[backup]\nkeep = "many"\n',
        '[backup]\ninclude_uploads = "yes"\n',
        "[backup]\ninclude_health = 1\n",
        '[backup]\ndir = ""\n',
    ],
)
def test_backup_config_invalid(tmp_path: Path, text: str) -> None:
    path = tmp_path / "self-loop.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(path)


# ---------------------------------------------------------------------------
# Create / verify / scope / permissions
# ---------------------------------------------------------------------------


async def test_create_generates_verifiable_snapshot(project) -> None:
    config = project
    result = await backup.create_backup(config)
    snapshot = Path(result["path"])
    assert snapshot.is_dir()
    assert snapshot.name == result["snapshot_id"]
    assert backup.SNAPSHOT_ID_RE.match(snapshot.name)
    assert result["size_bytes"] > 0
    assert result["duration_ms"] >= 0
    assert result["manifest"]["db_integrity"] == "ok"
    assert result["schema_version"] == SCHEMA_VERSION
    assert result["app_version"]
    assert result["removed"] == []

    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format_version"] == 1
    assert manifest["created_at"].endswith("Z")
    assert manifest["app_version"]
    assert manifest["schema_version"] == SCHEMA_VERSION
    assert manifest["db_integrity"] == "ok"
    assert isinstance(manifest["warnings"], list) and manifest["warnings"]
    paths = {entry["path"]: entry for entry in manifest["files"]}
    assert "task-center.db" in paths
    assert paths["task-center.db"]["size"] > 0
    assert len(paths["task-center.db"]["sha256"]) == 64
    assert "config/self-loop.toml" in paths
    assert "state/plugins-state.json" in paths
    assert "state/ai-config.json" in paths
    assert "state/onboarding.json" in paths
    assert "files/uploads/legacy/legacy.md" in paths
    assert "files/uploads/spaces/u_owner1/doc.txt" in paths
    assert "files/health/weekly/2026-W52.json" in paths
    # health only includes JSON files
    assert "files/health/note.txt" not in paths
    # scope records exclusions and included parts
    assert "logs/" in manifest["scope"]["excluded"]
    assert manifest["scope"]["database"] is True

    verified = await backup.verify_backup(config, result["snapshot_id"])
    assert verified["ok"], verified
    assert verified["errors"] == []
    verified_by_path = await backup.verify_backup(config, str(snapshot))
    assert verified_by_path["ok"], verified_by_path

    # Direct sqlite integrity check on the snapshot db.
    conn = sqlite3.connect(snapshot / "task-center.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        scripts = conn.execute("SELECT name FROM scripts").fetchall()
        assert [row[0] for row in scripts] == ["hello"]
    finally:
        conn.close()

    # Listing shows the snapshot with metadata.
    listed = await backup.list_snapshots(config)
    assert [item["id"] for item in listed] == [result["snapshot_id"]]
    assert listed[0]["app_version"] == result["app_version"]
    assert listed[0]["schema_version"] == SCHEMA_VERSION
    assert listed[0]["size_bytes"] == result["size_bytes"]
    assert listed[0]["created_at"] == result["created_at"]


async def test_snapshot_excludes_logs_env_artifact_roots_and_tokens(project) -> None:
    config = project
    result = await backup.create_backup(config)
    snapshot = Path(result["path"])
    files = _snapshot_files(snapshot)
    for needle in ("logs/", "radar/", ".env", "local.toml", "garmin", "token"):
        assert not any(needle in path for path in files), (needle, files)
    # Manifest also does not reference excluded paths.
    manifest_text = (snapshot / "manifest.json").read_text(encoding="utf-8")
    assert "run.log" not in manifest_text
    assert "artifact.md" not in manifest_text
    assert "super-secret" not in manifest_text
    assert "garmin-token-secret" not in manifest_text


async def test_snapshot_permissions(project) -> None:
    config = project
    result = await backup.create_backup(config)
    snapshot = Path(result["path"])
    backup_dir = config.backup_dir
    assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
    for directory in [p for p in snapshot.rglob("*") if p.is_dir()]:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700, directory
    for file in [p for p in snapshot.rglob("*") if p.is_file()]:
        assert stat.S_IMODE(file.stat().st_mode) == 0o600, file


async def test_consistent_snapshot_with_wal_writer(project) -> None:
    config = project
    writer = sqlite3.connect(config.database_path, timeout=10.0)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE IF NOT EXISTS backup_probe (value TEXT)")
        writer.execute("INSERT INTO backup_probe (value) VALUES ('before')")
        writer.commit()
        # Keep an uncommitted WAL write open while creating the snapshot.
        writer.execute("INSERT INTO backup_probe (value) VALUES ('uncommitted')")
        assert (config.database_path.parent / "task-center.db-wal").exists()
        result = await backup.create_backup(config)
        writer.rollback()
    finally:
        writer.close()
    snapshot = Path(result["path"])
    assert not any(name.endswith(("-wal", "-shm")) for name in _snapshot_files(snapshot))
    verified = await backup.verify_backup(config, result["snapshot_id"])
    assert verified["ok"], verified
    conn = sqlite3.connect(snapshot / "task-center.db")
    try:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT value FROM backup_probe").fetchall() == [("before",)]
        assert conn.execute("SELECT name FROM scripts").fetchall() == [("hello",)]
    finally:
        conn.close()


async def test_include_flags_disable_uploads_and_health(project) -> None:
    config = replace(
        project,
        backup=BackupConfig(dir=project.backup_dir, include_uploads=False, include_health=False),
    )
    result = await backup.create_backup(config)
    files = _snapshot_files(Path(result["path"]))
    assert not any(path.startswith("files/") for path in files)
    assert result["scope"]["uploads"] is False
    assert result["scope"]["health"] is False


async def test_create_failure_leaves_no_partial_and_keeps_existing(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = project
    first = await backup.create_backup(config)
    existing = Path(first["path"])
    original_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src, dst):  # type: ignore[no-untyped-def]
        calls["count"] += 1
        if Path(src).is_dir() and Path(dst).parent == _backup_dir_of(config):
            # fail while publishing the snapshot directory
            raise OSError("simulated publish failure")
        return original_replace(src, dst)

    monkeypatch.setattr(backup.os, "replace", flaky_replace)
    with pytest.raises(backup.BackupError):
        await backup.create_backup(config)
    monkeypatch.setattr(backup.os, "replace", original_replace)

    backup_dir = config.backup_dir
    entries = sorted(p.name for p in backup_dir.iterdir() if p.name != ".lock")
    assert entries == [first["snapshot_id"]]
    assert existing.is_dir()
    verified = await backup.verify_backup(config, first["snapshot_id"])
    assert verified["ok"], verified


def _backup_dir_of(config) -> Path:
    return config.backup_dir


# ---------------------------------------------------------------------------
# Verify failures
# ---------------------------------------------------------------------------


async def _created(project) -> tuple[object, Path]:
    result = await backup.create_backup(project)
    return project, Path(result["path"])


async def test_verify_detects_missing_file(project) -> None:
    config, snapshot = await _created(project)
    (snapshot / "state" / "onboarding.json").unlink()
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    assert any("文件缺失" in error and "onboarding.json" in error for error in result["errors"])


async def test_verify_detects_tampered_file(project) -> None:
    config, snapshot = await _created(project)
    target = snapshot / "files" / "uploads" / "legacy" / "legacy.md"
    target.write_text("# tampered\n", encoding="utf-8")
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    reasons = " ".join(result["errors"])
    assert "legacy.md" in reasons
    assert "大小不一致" in reasons or "sha256 不一致" in reasons


async def test_verify_detects_same_size_tamper_sha256(project) -> None:
    config, snapshot = await _created(project)
    target = snapshot / "files" / "uploads" / "spaces" / "u_owner1" / "doc.txt"
    original = target.read_bytes()
    tampered = b"X" * len(original)
    target.write_bytes(tampered)
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    assert any("sha256 不一致" in error for error in result["errors"])


async def test_verify_detects_corrupt_database(project) -> None:
    config, snapshot = await _created(project)
    db_file = snapshot / "task-center.db"
    data = bytearray(db_file.read_bytes())
    data[:64] = b"\x00" * 64
    db_file.write_bytes(bytes(data))
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    assert any("sha256 不一致" in error or "数据库" in error for error in result["errors"])


async def test_verify_detects_corrupt_manifest_and_missing_manifest(project) -> None:
    config, snapshot = await _created(project)
    (snapshot / "manifest.json").write_text("{not json", encoding="utf-8")
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    assert "manifest" in result["reason"]

    (snapshot / "manifest.json").unlink()
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    assert "manifest.json" in result["reason"]


async def test_verify_rejects_illegal_paths_in_manifest(project) -> None:
    config, snapshot = await _created(project)
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append({"path": "../escape.txt", "size": 1, "sha256": "a" * 64})
    manifest["files"].append({"path": "/etc/passwd", "size": 1, "sha256": "b" * 64})
    manifest["files"].append({"path": "logs/run.log", "size": 1, "sha256": "c" * 64})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    joined = " ".join(result["errors"])
    assert "非法路径" in joined
    assert "../escape.txt" in joined
    assert "/etc/passwd" in joined
    assert "logs/run.log" in joined


async def test_verify_rejects_symlink_inside_snapshot(project) -> None:
    config, snapshot = await _created(project)
    target = snapshot / "state" / "onboarding.json"
    target.unlink()
    target.symlink_to(snapshot / "manifest.json")
    result = await backup.verify_backup(config, snapshot.name)
    assert result["ok"] is False
    assert any("符号链接" in error for error in result["errors"])


async def test_list_ignores_invalid_and_unrelated_dirs(project) -> None:
    config = project
    result = await backup.create_backup(config)
    backup_dir = config.backup_dir
    (backup_dir / "not-a-snapshot").mkdir()
    (backup_dir / "20990101T000000Z").mkdir()  # valid name but no manifest
    listed = await backup.list_snapshots(config)
    assert [item["id"] for item in listed] == [result["snapshot_id"]]


# ---------------------------------------------------------------------------
# Retention and locking
# ---------------------------------------------------------------------------


async def test_retention_keeps_newest_and_removes_only_valid(project) -> None:
    config = project
    backup_dir = config.backup_dir
    base = datetime(2026, 12, 1, 4, 15, tzinfo=UTC)
    ids: list[str] = []
    for index in range(4):
        result = await backup.create_backup(config, now=base + timedelta(days=index))
        ids.append(result["snapshot_id"])
    # Unrelated directory and an invalid-name directory with a manifest must be ignored.
    unrelated = backup_dir / "manual-copy"
    unrelated.mkdir()
    (unrelated / "manifest.json").write_text("{}", encoding="utf-8")
    invalid_name = backup_dir / "20990101T000000Z"
    invalid_name.mkdir()
    (invalid_name / "manifest.json").write_text(json.dumps({"files": []}), encoding="utf-8")

    trimmed = replace(config, backup=BackupConfig(dir=backup_dir, keep=2))
    result = await backup.create_backup(trimmed, now=base + timedelta(days=10))
    newest = result["snapshot_id"]
    assert result["removed"] == ids[:3]
    remaining = sorted(p.name for p in backup_dir.iterdir() if p.is_dir())
    assert newest in remaining
    assert ids[3] in remaining
    assert unrelated.is_dir()
    assert invalid_name.is_dir()
    for old in ids[:3]:
        assert not (backup_dir / old).exists()


async def test_retention_always_keeps_at_least_one(project) -> None:
    config = project
    result = await backup.create_backup(config)
    trimmed = replace(config, backup=BackupConfig(dir=config.backup_dir, keep=1))
    pruned = backup.prune_snapshots_sync(trimmed, keep=0)
    assert pruned["removed"] == []
    assert Path(result["path"]).is_dir()
    listed = await backup.list_snapshots(trimmed)
    assert len(listed) == 1


async def test_lock_prevents_overlapping_operations(project) -> None:
    config = project
    backup_dir = config.backup_dir
    backup_dir.mkdir(parents=True, exist_ok=True)
    errors: list[Exception] = []
    started = threading.Event()

    def holder() -> None:
        with backup._snapshot_lock(backup_dir, timeout=1):
            started.set()
            time.sleep(0.4)

    thread = threading.Thread(target=holder)
    thread.start()
    assert started.wait(timeout=2)
    try:
        with pytest.raises(backup.BackupError) as excinfo:
            await asyncio.to_thread(backup.create_backup_sync, config, lock_timeout=0.05)
        assert excinfo.value.code == "backup_locked"
    finally:
        thread.join(timeout=2)
    assert not errors
    # After release the lock can be acquired again.
    result = await backup.create_backup(config, lock_timeout=1)
    assert result["ok"] is True


# ---------------------------------------------------------------------------
# Restore
# ---------------------------------------------------------------------------


async def test_restore_requires_yes(project) -> None:
    config = project
    result = await backup.create_backup(config)
    with pytest.raises(backup.BackupError) as excinfo:
        await backup.restore_backup(config, result["snapshot_id"])
    assert excinfo.value.code == "confirmation_required"
    # Restore through the CLI also refuses without --yes.
    original_load = cli.load_config
    cli.load_config = lambda: config  # type: ignore[assignment]
    try:
        cli_result = await asyncio.to_thread(
            CliRunner().invoke, cli.app, ["backup", "restore", result["snapshot_id"]]
        )
    finally:
        cli.load_config = original_load  # type: ignore[assignment]
    assert cli_result.exit_code != 0


async def test_restore_dry_run_does_not_modify(project) -> None:
    config = project
    snapshot_result = await backup.create_backup(config)
    snapshot_id = snapshot_result["snapshot_id"]
    db_before = config.database_path.read_bytes()
    upload_before = (config.artifact_upload_dir / "legacy.md").read_bytes()
    config_before = Path(config.config_path).read_bytes()  # type: ignore[arg-type]
    result = await backup.restore_backup(config, snapshot_id, yes=True, dry_run=True)
    assert result["dry_run"] is True
    assert result["count"] >= 1
    assert config.database_path.read_bytes() == db_before
    assert (config.artifact_upload_dir / "legacy.md").read_bytes() == upload_before
    assert Path(config.config_path).read_bytes() == config_before  # type: ignore[arg-type]
    listed = await backup.list_snapshots(config)
    assert [item["id"] for item in listed] == [snapshot_id]


async def test_restore_refuses_when_database_busy(project) -> None:
    config = project
    snapshot_result = await backup.create_backup(config)
    holder = sqlite3.connect(config.database_path, timeout=5.0, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        holder.execute("CREATE TABLE IF NOT EXISTS busy_probe (x INTEGER)")
        holder.execute("INSERT INTO busy_probe (x) VALUES (1)")
        with pytest.raises(backup.BackupError) as excinfo:
            await backup.restore_backup(
                config, snapshot_result["snapshot_id"], yes=True, lock_timeout=0.5
            )
        assert excinfo.value.code == "database_busy"
        assert "停止服务" in excinfo.value.message
    finally:
        holder.execute("ROLLBACK")
        holder.close()


async def test_restore_roundtrip_and_pre_restore_snapshot(project) -> None:
    config = project
    snapshot_result = await backup.create_backup(config)
    snapshot_id = snapshot_result["snapshot_id"]
    snapshot = Path(snapshot_result["path"])
    expected_db = (snapshot / "task-center.db").read_bytes()
    expected_config = (snapshot / "config" / "self-loop.toml").read_bytes()
    expected_uploads = {
        "legacy.md": (snapshot / "files/uploads/legacy/legacy.md").read_bytes(),
        "spaces/u_owner1/uploads/doc.txt": (
            snapshot / "files/uploads/spaces/u_owner1/doc.txt"
        ).read_bytes(),
    }
    expected_health = (snapshot / "files/health/weekly/2026-W52.json").read_bytes()
    expected_state = (snapshot / "state/plugins-state.json").read_bytes()

    # Mutate all current data after the snapshot.
    async def mutate() -> None:
        db = await Database.open(config)
        try:
            await scripts_service.create_script(
                db,
                name="after-snapshot",
                description="changed",
                executable="echo",
                argv_template=[{"kind": "literal", "value": "new"}],
                params=[],
                cwd=str(config.project_root),
                timeout_seconds=60,
                source_command="echo new",
                warnings=[],
                project_root=config.project_root,
            )
        finally:
            await db.close()

    await mutate()
    (config.artifact_upload_dir / "legacy.md").write_text("changed", encoding="utf-8")
    (config.artifact_upload_dir / "extra-current.md").write_text("keep me", encoding="utf-8")
    extra_space = config.data_dir / "spaces" / "u_owner1" / "uploads" / "extra.txt"
    extra_space.write_text("keep space extra", encoding="utf-8")
    (config.config_path).write_text("[server]\nport = 9999\n", encoding="utf-8")  # type: ignore[union-attr]
    (config.data_dir / "plugins-state.json").write_text("{}", encoding="utf-8")
    (config.health.weekly_dir / "2026-W52.json").write_text('{"changed": true}\n', encoding="utf-8")
    # Old WAL/SHM sidecars should be removed on restore.
    for suffix in ("-wal", "-shm"):
        Path(str(config.database_path) + suffix).write_bytes(b"stale")

    result = await backup.restore_backup(config, snapshot_id, yes=True)
    assert result["ok"] is True
    assert result["pre_restore"] is not None
    pre_id = result["pre_restore"]["snapshot_id"]
    assert backup.SNAPSHOT_ID_RE.match(pre_id)
    pre_path = Path(result["pre_restore"]["path"])
    assert pre_path.is_dir()
    pre_manifest = json.loads((pre_path / "manifest.json").read_text(encoding="utf-8"))
    assert pre_manifest["kind"] == "pre-restore"
    # pre-restore snapshot captured the mutated data.
    pre_conn = sqlite3.connect(pre_path / "task-center.db")
    try:
        pre_scripts = {row[0] for row in pre_conn.execute("SELECT name FROM scripts").fetchall()}
        assert "after-snapshot" in pre_scripts
    finally:
        pre_conn.close()

    # Restored files match the snapshot contents.
    assert config.database_path.read_bytes() == expected_db
    assert not Path(str(config.database_path) + "-wal").exists()
    assert not Path(str(config.database_path) + "-shm").exists()
    assert Path(config.config_path).read_bytes() == expected_config  # type: ignore[arg-type]
    assert (config.artifact_upload_dir / "legacy.md").read_bytes() == expected_uploads["legacy.md"]
    assert (config.data_dir / "spaces/u_owner1/uploads/doc.txt").read_bytes() == expected_uploads[
        "spaces/u_owner1/uploads/doc.txt"
    ]
    assert (config.health.weekly_dir / "2026-W52.json").read_bytes() == expected_health
    assert (config.data_dir / "plugins-state.json").read_bytes() == expected_state
    # Extra current files are NOT deleted.
    assert (config.artifact_upload_dir / "extra-current.md").read_text(
        encoding="utf-8"
    ) == "keep me"
    assert extra_space.read_text(encoding="utf-8") == "keep space extra"

    # Restored DB works normally and has original scripts only.
    db = await Database.open(config)
    try:
        scripts = await scripts_service.list_scripts(db, include_archived=True)
        assert {item["name"] for item in scripts} == {"hello"}
    finally:
        await db.close()

    # Both snapshots are listed (pre-restore is never pruned away).
    listed = [item["id"] for item in await backup.list_snapshots(config)]
    assert snapshot_id in listed
    assert pre_id in listed


async def test_restore_rejects_path_traversal_and_symlink_targets(project) -> None:
    config = project
    snapshot_result = await backup.create_backup(config)
    snapshot = Path(snapshot_result["path"])
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # 1. Traversal path through manifest tampering.
    evil = snapshot / "files" / "uploads" / "legacy" / "evil.md"
    evil.write_text("evil", encoding="utf-8")
    digest = backup._sha256_file(evil)
    manifest["files"].append(
        {
            "path": "files/uploads/legacy/../../../../escape.md",
            "size": evil.stat().st_size,
            "sha256": digest,
        }
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(backup.BackupError) as excinfo:
        await backup.restore_backup(config, snapshot_result["snapshot_id"], yes=True)
    assert excinfo.value.code == "verify_failed"
    assert "非法路径" in excinfo.value.message

    # Restore a clean manifest before testing symlink targets.
    manifest["files"].pop()
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    upload_root = config.artifact_upload_dir
    assert upload_root is not None
    outside = config.project_root / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    link = upload_root / "legacy.md"
    link.unlink()
    link.symlink_to(outside)
    with pytest.raises(backup.BackupError) as excinfo2:
        await backup.restore_backup(config, snapshot_result["snapshot_id"], yes=True)
    assert excinfo2.value.code == "symlink_target"
    assert outside.read_text(encoding="utf-8") == "outside"
    link.unlink()


async def test_restore_rejects_absolute_and_config_outside_manifest(project) -> None:
    config = project
    snapshot_result = await backup.create_backup(config)
    snapshot = Path(snapshot_result["path"])
    manifest_path = snapshot / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    config_file = snapshot / "config" / "self-loop.toml"
    manifest["files"].append(
        {
            "path": f"config/{config_file.name}",
            "size": config_file.stat().st_size,
            "sha256": backup._sha256_file(config_file),
        }
    )
    # Duplicate path is rejected by verify too.
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = await backup.verify_backup(config, snapshot_result["snapshot_id"])
    assert result["ok"] is False
    assert any("重复路径" in error for error in result["errors"])

    manifest["files"] = [
        entry for entry in manifest["files"] if entry["path"] != f"config/{config_file.name}"
    ]
    manifest["files"].append({"path": "config/evil.local.toml", "size": 1, "sha256": "a" * 64})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = await backup.verify_backup(config, snapshot_result["snapshot_id"])
    assert result["ok"] is False
    assert any("非法路径" in error for error in result["errors"])


def test_restore_target_helpers_reject_escaping_paths(tmp_path: Path) -> None:
    root, config = _project(tmp_path)
    outside = root / "outside"
    outside.mkdir()
    with pytest.raises(backup.BackupError):
        backup._safe_target(config.artifact_upload_dir, "../outside/x.md", label="uploads")
    with pytest.raises(backup.BackupError):
        backup._restore_target_for(config, "files/uploads/legacy/../../escape.md")
    with pytest.raises(backup.BackupError):
        backup._restore_target_for(config, "/etc/passwd")
    with pytest.raises(backup.BackupError):
        backup._restore_target_for(config, "config/../self-loop.toml")
    with pytest.raises(backup.BackupError):
        backup._restore_target_for(config, "state/secrets.json")


# ---------------------------------------------------------------------------
# Register schedule
# ---------------------------------------------------------------------------


async def test_register_schedule_idempotent_and_auto_plugin_semantics(project) -> None:
    config = replace(
        project,
        plugins=replace(project.plugins, enabled=("automation",)),
    )
    first = await backup.register_schedule(config)
    assert first["script_created"] is True
    assert first["task_created"] is True
    assert first["cron"] == "15 4 * * *"
    assert first["schedule"]["cron"] == "15 4 * * *"
    assert first["schedule"]["enabled"] is True
    assert first["schedule"]["success_policy"] == "keep"
    assert first["schedule"]["next_run_at"] is not None
    assert first["argv"][1:] == ["-m", "task_center.cli", "backup", "create", "--json"]
    assert first["warnings"] == []

    db = await Database.open(config)
    try:
        scripts = await scripts_service.list_scripts(db, include_archived=True)
        tasks = await tasks_service.list_tasks(db, include_archived=True)
        assert backup.BACKUP_SCRIPT_NAME in [item["name"] for item in scripts]
        assert [item["name"] for item in tasks] == [backup.BACKUP_TASK_NAME]
        detail = await scripts_service.get_script(db, str(scripts[0]["id"]))
        assert detail.executable == first["argv"][0]
        assert detail.cwd == str(config.project_root.resolve())
        assert detail.argv_template == [
            {"kind": "literal", "value": "-m"},
            {"kind": "literal", "value": "task_center.cli"},
            {"kind": "literal", "value": "backup"},
            {"kind": "literal", "value": "create"},
            {"kind": "literal", "value": "--json"},
        ]
    finally:
        await db.close()

    second = await backup.register_schedule(config, cron="30 5 * * *")
    assert second["script_created"] is False
    assert second["task_created"] is False
    assert second["script_id"] == first["script_id"]
    assert second["task_id"] == first["task_id"]
    assert second["cron"] == "30 5 * * *"
    assert second["schedule"]["cron"] == "30 5 * * *"
    db = await Database.open(config)
    try:
        script_names = [
            item["name"] for item in await scripts_service.list_scripts(db, include_archived=True)
        ]
        assert script_names.count(backup.BACKUP_SCRIPT_NAME) == 1
        assert len(await tasks_service.list_tasks(db, include_archived=True)) == 1
        schedule = await schedules_service.get_schedule(db, first["task_id"], config.timezone)
        assert schedule is not None and schedule["cron"] == "30 5 * * *"
    finally:
        await db.close()

    # With automation plugin disabled, registration still succeeds with an explicit warning.
    disabled = replace(
        config, plugins=replace(config.plugins, enabled=(), disabled=("automation",))
    )
    third = await backup.register_schedule(disabled)
    assert third["automation_available"] is False
    assert any("automation" in warning for warning in third["warnings"])


async def test_register_schedule_execution_with_disabled_automation_is_safe(project) -> None:
    config = replace(
        project,
        plugins=replace(project.plugins, enabled=("automation",)),
    )
    registered = await backup.register_schedule(config)
    db = await Database.open(config)
    executor = ExecutorManager(db, config)
    try:
        # Simulate the automation plugin being disabled after registration: its
        # handler is removed, so the scheduler must fail clearly and keep serving.
        clear_job_handlers()
        due = datetime.now(UTC) + timedelta(days=1)
        schedule = await schedules_service.get_schedule(db, registered["task_id"], config.timezone)
        assert schedule is not None
        next_at = datetime.fromisoformat(str(schedule["next_run_at"]))
        manager = SchedulerManager(db, config, executor)
        tick = await manager.tick(now=next_at + timedelta(seconds=5))
        assert tick.errors == 1
        updated = await schedules_service.get_schedule(db, registered["task_id"], config.timezone)
        assert updated is not None
        assert updated["enabled"] is False
        assert "automation" in updated["last_error"]
        assert not Path(registered["argv"][0]).is_dir()
        assert due is not None
    finally:
        await db.close()


async def test_register_schedule_requires_existing_user(project) -> None:
    config = project
    with pytest.raises(backup.BackupError) as excinfo:
        await backup.register_schedule(config, user="missing-user")
    assert excinfo.value.code == "user_not_found"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


async def test_cli_backup_create_list_verify_restore_json(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = project
    monkeypatch.setattr(cli, "load_config", lambda: config)
    runner = CliRunner()

    created = await asyncio.to_thread(runner.invoke, cli.app, ["backup", "create", "--json"])
    assert created.exit_code == 0, created.output
    payload = json.loads(created.stdout)
    assert payload["ok"] is True
    snapshot_id = payload["snapshot_id"]
    assert payload["schema_version"] == SCHEMA_VERSION
    assert payload["path"] == str(config.backup_dir / snapshot_id)

    listed = await asyncio.to_thread(runner.invoke, cli.app, ["backup", "list", "--json"])
    assert listed.exit_code == 0, listed.output
    listed_payload = json.loads(listed.stdout)
    assert [item["id"] for item in listed_payload["snapshots"]] == [snapshot_id]

    verified = await asyncio.to_thread(
        runner.invoke, cli.app, ["backup", "verify", snapshot_id, "--json"]
    )
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.stdout)["ok"] is True

    human_list = await asyncio.to_thread(runner.invoke, cli.app, ["backup", "list"])
    assert human_list.exit_code == 0
    assert snapshot_id in human_list.output

    dry = await asyncio.to_thread(
        runner.invoke,
        cli.app,
        ["backup", "restore", snapshot_id, "--yes", "--dry-run", "--json"],
    )
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.stdout)["dry_run"] is True

    restored = await asyncio.to_thread(
        runner.invoke, cli.app, ["backup", "restore", snapshot_id, "--yes", "--json"]
    )
    assert restored.exit_code == 0, restored.output
    restored_payload = json.loads(restored.stdout)
    assert restored_payload["ok"] is True
    assert restored_payload["pre_restore"] is not None

    # help works
    help_result = await asyncio.to_thread(runner.invoke, cli.app, ["backup", "--help"])
    assert help_result.exit_code == 0
    for command in ("create", "list", "verify", "restore", "register-schedule"):
        assert command in help_result.output


async def test_cli_backup_verify_failure_exit_code(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = project
    monkeypatch.setattr(cli, "load_config", lambda: config)
    runner = CliRunner()
    created = await asyncio.to_thread(runner.invoke, cli.app, ["backup", "create", "--json"])
    snapshot = Path(json.loads(created.stdout)["path"])
    (snapshot / "state" / "onboarding.json").write_text("tampered", encoding="utf-8")
    failed = await asyncio.to_thread(
        runner.invoke, cli.app, ["backup", "verify", snapshot.name, "--json"]
    )
    assert failed.exit_code == 1
    payload = json.loads(failed.stdout)
    assert payload["ok"] is False
    assert payload["errors"]

    missing = await asyncio.to_thread(
        runner.invoke, cli.app, ["backup", "verify", "20990101T000000Z"]
    )
    assert missing.exit_code == 1
    assert "不存在" in missing.output


async def test_cli_backup_create_failure_returns_nonzero(
    project, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(
        project, backup=BackupConfig(dir=Path("/proc/definitely/not/writable"), keep=7)
    )
    monkeypatch.setattr(cli, "load_config", lambda: config)

    def boom(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise backup.BackupError("simulated failure", code="backup_create_failed")

    monkeypatch.setattr(backup, "create_backup_sync", boom)
    result = await asyncio.to_thread(CliRunner().invoke, cli.app, ["backup", "create", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["code"] == "backup_create_failed"


async def test_cli_backup_register_schedule_json(project, monkeypatch: pytest.MonkeyPatch) -> None:
    config = replace(
        project,
        plugins=replace(project.plugins, enabled=("automation",)),
    )
    monkeypatch.setattr(cli, "load_config", lambda: config)
    runner = CliRunner()
    first = await asyncio.to_thread(
        runner.invoke,
        cli.app,
        ["backup", "register-schedule", "--cron", "15 4 * * *", "--json"],
    )
    assert first.exit_code == 0, first.output
    payload = json.loads(first.stdout)
    assert payload["ok"] is True
    assert payload["cron"] == "15 4 * * *"
    assert payload["schedule"]["success_policy"] == "keep"

    second = await asyncio.to_thread(
        runner.invoke,
        cli.app,
        ["backup", "register-schedule", "--json"],
    )
    assert second.exit_code == 0, second.output
    payload2 = json.loads(second.stdout)
    assert payload2["script_id"] == payload["script_id"]
    assert payload2["task_id"] == payload["task_id"]

    human = await asyncio.to_thread(runner.invoke, cli.app, ["backup", "register-schedule"])
    assert human.exit_code == 0, human.output
    assert "15 4 * * *" in human.output


def test_python_m_task_center_cli_backup_help() -> None:
    import subprocess
    import sys

    completed = subprocess.run(
        [sys.executable, "-m", "task_center.cli", "backup", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "create" in completed.stdout
    assert "restore" in completed.stdout
