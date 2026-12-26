from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest_asyncio
from scripts import migrate_legacy_summaries as script
from sqlalchemy import text

from task_center.services import (
    access,
    period_migration,
    planner,
    planner_summaries,
    review_process,
    reviews,
)
from task_center.storage.db import Database


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


def _write_config(config) -> Path:
    path = config.project_root / "self-loop.toml"
    path.write_text(f'[core]\ndata_dir = "{config.data_dir}"\n', encoding="utf-8")
    return path


async def test_migration_script_dry_run_apply_backup_idempotent(database, config, capsys) -> None:
    admin = await access.ensure_default_admin(database)
    await planner_summaries.create_standalone_summary(
        database,
        title="周总结",
        period_start="2026-12-14",
        period_end="2026-12-20",
        content="# 周总结\n\n## 输出\n旧周总结正文",
        actor=admin,
    )
    custom = await planner_summaries.create_standalone_summary(
        database,
        title="自定义区间",
        period_start="2026-12-03",
        period_end="2026-12-11",
        content="自定义内容",
        actor=admin,
    )
    await planner.create_entry(
        database,
        entry_date="2026-12-15",
        tag="work",
        start_time=None,
        end_time=None,
        content="旧周计划卡片",
        actor=admin,
    )
    config_path = _write_config(config)

    # Dry-run writes nothing and creates no backup.
    code = await asyncio.to_thread(script.main, ["--config", str(config_path), "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["backup"] is None
    owner_report = report["owners"][0]
    assert owner_report["summaries_mappable"] == 1
    assert [item["id"] for item in owner_report["summaries_skipped"]] == [custom["id"]]
    week = await planner_summaries.get_summary(database, str(custom["id"]), actor=admin)
    assert week.content == "自定义内容"
    assert await period_migration.list_legacy_owner_ids(database) == [admin.id]
    # No static summary created by dry-run.
    from task_center.services import periods

    period = await periods.get_period_by_key(database, "week", "2026-W51", actor=admin)
    assert period is None

    # Apply creates backup, static summary, and optional plan item.
    code = await asyncio.to_thread(
        script.main, ["--config", str(config_path), "--apply", "--with-entries", "--json"]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is False
    assert report["backup"] and Path(report["backup"]).exists()
    owner_report = report["owners"][0]
    assert owner_report["summaries_created"] == 1
    assert owner_report["plan_items_created"] == 1
    period = await periods.get_period_by_key(database, "week", "2026-W51", actor=admin)
    assert period is not None
    summary = await reviews.get_review_for_period(database, period.id, actor=admin)
    assert summary is not None
    assert summary["markdown"] == "# 周总结\n\n## 输出\n旧周总结正文"
    assert summary["ai_meta"]["legacy"]["legacy_title"] == "周总结"
    assert "status" not in summary and "confirmed_at" not in summary
    assert await review_process.get_process_for_period(database, period.id, actor=admin) is None
    # Legacy tables remain intact.
    legacy = await planner_summaries.get_summary(database, str(custom["id"]), actor=admin)
    assert legacy.content == "自定义内容"

    # Re-running apply is idempotent.
    code = await asyncio.to_thread(
        script.main, ["--config", str(config_path), "--apply", "--with-entries", "--json"]
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    owner_report = report["owners"][0]
    assert owner_report["summaries_created"] == 0
    assert owner_report["summaries_existing"] == 1
    assert owner_report["plan_items_created"] == 0
    assert owner_report["plan_items_existing"] == 1


async def test_migration_service_conflict_and_multi_owner(database) -> None:
    admin = await access.ensure_default_admin(database)
    from task_center.services import auth, periods

    bob_row = await auth.create_user(database, name="bob-migrate", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    # Admin has a legacy summary whose period already has a different summary.
    await planner_summaries.create_standalone_summary(
        database,
        title="旧周总结",
        period_start="2026-12-14",
        period_end="2026-12-20",
        content="旧内容",
        actor=admin,
    )
    week = await periods.ensure_period(database, "week", "2026-W51", actor=admin)
    await reviews.save_summary(database, str(week["id"]), "新内容", actor=admin)
    # Bob has an independent legacy summary.
    await planner_summaries.create_standalone_summary(
        database,
        title="Bob 总结",
        period_start="2026-12-14",
        period_end="2026-12-20",
        content="## Bob\n内容",
        actor=bob,
    )
    owners = await period_migration.list_legacy_owner_ids(database)
    assert set(owners) == {admin.id, bob.id}
    admin_report = await period_migration.migrate_legacy_summaries(
        database, owner_id=admin.id, apply=True
    )
    assert admin_report["summaries_created"] == 0
    assert len(admin_report["conflicts"]) == 1
    existing = await reviews.get_review_for_period(database, str(week["id"]), actor=admin)
    assert existing is not None and existing["markdown"] == "新内容"
    bob_report = await period_migration.migrate_legacy_summaries(
        database, owner_id=bob.id, apply=True
    )
    assert bob_report["summaries_created"] == 1
    bob_week = await periods.get_period_by_key(database, "week", "2026-W51", actor=bob)
    assert bob_week is not None
    bob_summary = await reviews.get_review_for_period(database, bob_week.id, actor=bob)
    assert bob_summary is not None and bob_summary["markdown"] == "## Bob\n内容"
    # Legacy rows untouched in both owners.
    assert (await database.scalar(text("SELECT COUNT(*) FROM planner_summaries"))) == 2
