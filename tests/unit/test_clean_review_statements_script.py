"""Issue #44: historical dirty review data cleanup script tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest_asyncio
from scripts import clean_review_statements as script

from task_center.services import access, periods, review_chat, review_process, reviews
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


async def _seed_dirty_state(database, admin, config) -> dict:
    await periods.ensure_period(database, "week", "2026-W52", actor=admin)
    row = await periods.get_period_by_key(database, "week", "2026-W52", actor=admin)
    period = periods.period_dict(row)  # type: ignore[arg-type]
    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=None, actor=admin
    )
    state = dict(started["state"])
    state["messages"] = [
        {
            "role": "user",
            "content": "只改目标回顾和下周期重点两段，更简洁清晰、用我的视角、其他不变",
            "created_at": "2026-12-27T21:11:23+08:00",
            "turn_kind": "edit",
        },
        {
            "role": "assistant",
            "content": "已修改。",
            "created_at": "2026-12-27T21:11:30+08:00",
        },
    ]
    state["draft"] = {
        "sections": [
            {
                "title": "目标回顾",
                "content": "我这周想推进范围保护。",
                "sources": [],
            },
            {
                "title": "反思与收获",
                "content": (
                    "我从数据里看到产出集中。\n"
                    "- 用户明确说法：你重写一下\n"
                    "- 用户明确说法：只改两段，其他不变"
                ),
                "sources": [],
            },
            {"title": "下周期重点", "content": "我下周跑通测评基线。", "sources": []},
            {"title": "其他", "content": "", "sources": []},
        ],
        "gaps": [],
        "next_steps": ["写周报"],
        "strengthen": [],
        "statements": [
            "我做了接口联调",
            "你重写一下",
            "只改目标回顾和下周期重点两段，其他不变",
            "用户明确说法：我做了接口联调",
        ],
        "updated_at": "2026-12-27T21:12:00+08:00",
    }
    state["draft_history"] = [
        {
            "archived_at": "2026-12-27T21:12:00+08:00",
            "reason": "update",
            "draft": {"sections": [], "statements": ["你重写一下"]},
        }
    ]
    process = started["process"]
    await review_process.save_process_state(
        database, str(process["id"]), state, actor=admin, owner_id=admin.id
    )
    # A static summary with a dirty meta line (should remain untouched by default).
    await reviews.save_summary(
        database,
        period["id"],
        "## 反思与收获\n\n我从数据里看到产出集中。\n- 用户明确说法：你重写一下\n",
        actor=admin,
    )
    return {"period": period, "process": process, "state": state}


async def test_cleanup_script_dry_run_apply_backup_idempotent_summaries(
    database, config, capsys
) -> None:
    admin = await access.ensure_default_admin(database)
    seeded = await _seed_dirty_state(database, admin, config)
    config_path = _write_config(config)

    # Dry-run reports changes, writes nothing, creates no backup.
    code = await asyncio.to_thread(script.main, ["--config", str(config_path), "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["backup"] is None
    assert report["processes_scanned"] == 1
    assert report["processes_changed"] == 1
    assert report["statements_removed"] == 3
    assert report["lines_removed"] == 2
    assert report["summaries_changed"] == 0
    assert (
        "用户明确说法" in report["processes"][0]["removed_samples"][0]
        or report["processes"][0]["removed_samples"]
    )
    persisted = await review_process.get_process_for_period(
        database, seeded["period"]["id"], actor=admin, owner_id=admin.id
    )
    assert persisted is not None
    assert "你重写一下" in persisted["state"]["draft"]["statements"]
    summary = await reviews.get_review_for_period(
        database, seeded["period"]["id"], actor=admin, owner_id=admin.id
    )
    assert summary is not None and "用户明确说法" in summary["markdown"]

    # Apply creates a backup, cleans dirty statements/meta lines, keeps history.
    code = await asyncio.to_thread(script.main, ["--config", str(config_path), "--apply", "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is False
    assert report["backup"] and Path(report["backup"]).exists()
    assert report["statements_removed"] == 3
    assert report["lines_removed"] == 2
    persisted = await review_process.get_process_for_period(
        database, seeded["period"]["id"], actor=admin, owner_id=admin.id
    )
    assert persisted is not None
    state = persisted["state"]
    assert state["draft"]["statements"] == ["我做了接口联调"]
    sections = {section["title"]: section for section in state["draft"]["sections"]}
    assert sections["反思与收获"]["content"] == "我从数据里看到产出集中。"
    assert "- 用户明确说法" not in json.dumps(state["draft"]["sections"], ensure_ascii=False)
    # Messages and draft_history preserved for audit.
    assert len(state["messages"]) >= 2
    assert any("只改目标回顾" in str(m.get("content")) for m in state["messages"])
    assert state["draft_history"][0]["draft"]["statements"] == ["你重写一下"]
    # Static summary Markdown untouched without --include-summaries.
    summary = await reviews.get_review_for_period(
        database, seeded["period"]["id"], actor=admin, owner_id=admin.id
    )
    assert summary is not None and "用户明确说法" in summary["markdown"]

    # Re-running apply is idempotent (no further changes, still backs up safely).
    code = await asyncio.to_thread(script.main, ["--config", str(config_path), "--apply", "--json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["processes_changed"] == 0
    assert report["statements_removed"] == 0
    assert report["lines_removed"] == 0
    assert report["backup"] and Path(report["backup"]).exists()

    # Explicit --include-summaries cleans saved summary Markdown too.
    code = await asyncio.to_thread(
        script.main,
        ["--config", str(config_path), "--apply", "--include-summaries", "--json"],
    )
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summaries_changed"] == 1
    summary = await reviews.get_review_for_period(
        database, seeded["period"]["id"], actor=admin, owner_id=admin.id
    )
    assert summary is not None
    assert "用户明确说法" not in summary["markdown"]
    assert "我从数据里看到产出集中。" in summary["markdown"]


async def test_cleanup_service_is_idempotent_and_owner_scoped(database) -> None:
    from task_center.services import auth, review_cleanup

    await access.ensure_default_admin(database)
    bob_row = await auth.create_user(database, name="bob-clean", password="pw-bob")
    bob = auth.auth_user(await auth.get_user(database, bob_row["id"]))
    await periods.ensure_period(database, "week", "2026-W51", actor=bob)
    row = await periods.get_period_by_key(database, "week", "2026-W51", actor=bob)
    period = periods.period_dict(row)  # type: ignore[arg-type]
    process, _created = await review_process.ensure_process(
        database,
        period["id"],
        state={
            "draft": {
                "sections": [
                    {
                        "title": "反思与收获",
                        "content": "我写了一句。\n- 用户明确说法：你重写一下",
                        "sources": [],
                    }
                ],
                "statements": ["你重写一下", "我做了测试"],
            },
            "messages": [{"role": "user", "content": "你重写一下"}],
        },
        actor=bob,
        owner_id=bob.id,
    )
    dry = await review_cleanup.run_cleanup(database, apply=False, owner_id=bob.id)
    assert dry["processes_changed"] == 1 and dry["statements_removed"] == 1
    applied = await review_cleanup.run_cleanup(database, apply=True, owner_id=bob.id)
    assert applied["processes_changed"] == 1
    updated = await review_process.get_process_for_period(
        database, period["id"], actor=bob, owner_id=bob.id
    )
    assert updated is not None
    assert updated["state"]["draft"]["statements"] == ["我做了测试"]
    assert updated["state"]["messages"] == [{"role": "user", "content": "你重写一下"}]
    second = await review_cleanup.run_cleanup(database, apply=True, owner_id=bob.id)
    assert second["processes_changed"] == 0
    assert process["id"] == updated["id"]
