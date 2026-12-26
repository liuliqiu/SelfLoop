"""Issue #37: run material filtering, local times and material linking fixes."""

from __future__ import annotations

import json

import pytest
import pytest_asyncio

from task_center.material_sources import clear_material_sources, register_material_source
from task_center.services import (
    access,
    captures,
    periods,
    planner,
    review_chat,
    review_materials,
)
from task_center.services.review_material_providers import (
    CapturesMaterialProvider,
    CardsMaterialProvider,
    GarminHealthMaterialProvider,
    PeriodContextMaterialProvider,
    RunsMaterialProvider,
)
from task_center.storage.db import Database
from task_center.storage.models import Run, Script


@pytest_asyncio.fixture
async def database(config):
    db = await Database.open(config)
    try:
        yield db
    finally:
        await db.close()


@pytest.fixture(autouse=True)
def _register_sources():
    clear_material_sources()
    for provider in (
        CardsMaterialProvider(),
        CapturesMaterialProvider(),
        RunsMaterialProvider(),
        PeriodContextMaterialProvider(),
        GarminHealthMaterialProvider(),
    ):
        register_material_source(provider)
    yield
    clear_material_sources()


async def _admin(database):
    return await access.ensure_default_admin(database)


async def _period(db, admin, kind: str, key: str) -> dict:
    await periods.ensure_period(db, kind, key, actor=admin)
    row = await periods.get_period_by_key(db, kind, key, actor=admin)
    return periods.period_dict(row)  # type: ignore[arg-type]


async def _seed_script(db, owner_id: str, script_id: str, name: str) -> None:
    async with db.write_lock, db.session() as session:
        session.add(
            Script(
                id=script_id,
                owner_id=owner_id,
                actor_id=owner_id,
                name=name,
                description="",
                executable="python",
                argv_template=[],
                params=[],
                cwd="/tmp",
                timeout_seconds=60,
                version=1,
                source_command="",
                warnings=[],
                created_at="2026-12-01T00:00:00+00:00",
                updated_at="2026-12-01T00:00:00+00:00",
            )
        )
        await session.commit()


async def _insert_run(
    db,
    *,
    owner_id: str,
    script_id: str,
    run_id: str,
    created_at: str,
    status: str = "success",
    summary_text: str = "执行成功：用时 2 秒，退出码 0，输出 19 行",
    stdout_lines: int = 19,
    stderr_lines: int = 1,
    script_name: str = "fetch_all",
) -> None:
    async with db.write_lock, db.session() as session:
        session.add(
            Run(
                id=run_id,
                owner_id=owner_id,
                actor_id=owner_id,
                script_id=script_id,
                script_version=1,
                script_name=script_name,
                params={},
                definition={},
                argv=[],
                command_preview="python fetch_all.py",
                cwd="/tmp",
                status=status,
                created_at=created_at,
                stdout_lines=stdout_lines,
                stderr_lines=stderr_lines,
                summary_text=summary_text,
                requested_from="schedule",
            )
        )
        await session.commit()


async def test_run_materials_aggregate_filter_stderr_and_use_local_timezone(
    database, config
) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")  # 2026-12-21..27
    await _seed_script(database, admin.id, "s_fetch", "fetch_all")
    for index in range(5):
        await _insert_run(
            database,
            owner_id=admin.id,
            script_id="s_fetch",
            run_id=f"r_fetch_{index}",
            created_at="2026-12-25T16:30:00+00:00",
            summary_text=("执行成功：用时 2 秒，退出码 0，输出 19 行，错误输出 1 行"),
        )
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=config, actor=admin
    )
    runs_cat = next(cat for cat in materials["categories"] if cat["key"] == "runs")
    assert runs_cat["count"] == 1
    item = runs_cat["items"][0]
    assert item["title"] == "fetch_all"
    assert "本周运行 5 次均成功" in item["summary"]
    assert "输出正常" in item["summary"]
    assert "错误输出" not in item["summary"]
    assert "错误输出" not in item["detail"]
    assert item["metadata"]["total"] == 5
    assert item["metadata"]["success_count"] == 5
    assert item["metadata"]["failed_count"] == 0
    assert item["metadata"]["no_output_count"] == 0
    # 16:30 UTC on Dec 25 is 00:30 on Dec 26 in Asia/Shanghai.
    assert item["time"] == "2026-12-26 00:30:00"
    assert "2026-12-25 16:30" not in item["detail"]

    started = await review_chat.start_or_resume(
        database, period["id"], gateway=None, config=config, actor=admin
    )
    gaps_text = json.dumps(started["state"]["draft"]["gaps"], ensure_ascii=False)
    assert "错误输出" not in gaps_text
    assert "stderr" not in gaps_text
    assert not any(gap["kind"] == "contradiction" for gap in started["state"]["draft"]["gaps"])


async def test_failed_or_no_output_run_produces_anomaly_gap(database, config) -> None:
    admin = await _admin(database)
    await _seed_script(database, admin.id, "s_failed", "fetch_failed")
    await _seed_script(database, admin.id, "s_empty", "report_weekly")
    failed_period = await _period(database, admin, "week", "2026-W50")
    await _insert_run(
        database,
        owner_id=admin.id,
        script_id="s_failed",
        run_id="r_failed_1",
        created_at="2026-12-08T01:00:00+00:00",
        status="failed",
        summary_text="执行失败：退出码 1，用时 1 秒，错误：boom",
        stdout_lines=0,
        script_name="fetch_failed",
    )
    failed_materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=failed_period, config=config, actor=admin
    )
    failed_item = next(
        item
        for cat in failed_materials["categories"]
        if cat["key"] == "runs"
        for item in cat["items"]
    )
    assert failed_item["metadata"]["failed_count"] == 1
    started = await review_chat.start_or_resume(
        database, failed_period["id"], gateway=None, config=config, actor=admin
    )
    gaps = started["state"]["draft"]["gaps"]
    anomaly = next(gap for gap in gaps if gap["kind"] == "contradiction")
    assert anomaly["priority"] == 1
    assert "fetch_failed" in anomaly["question"] or "失败" in anomaly["question"]

    no_output_period = await _period(database, admin, "week", "2026-W51")
    await _insert_run(
        database,
        owner_id=admin.id,
        script_id="s_empty",
        run_id="r_empty_1",
        created_at="2026-12-15T01:00:00+00:00",
        status="success",
        summary_text="执行成功：用时 1 秒，退出码 0，输出 0 行",
        stdout_lines=0,
        stderr_lines=0,
        script_name="report_weekly",
    )
    no_output_materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=no_output_period, config=config, actor=admin
    )
    no_output_item = next(
        item
        for cat in no_output_materials["categories"]
        if cat["key"] == "runs"
        for item in cat["items"]
    )
    assert no_output_item["metadata"]["no_output_count"] == 1
    assert "无输出" in no_output_item["summary"]
    started_empty = await review_chat.start_or_resume(
        database, no_output_period["id"], gateway=None, config=config, actor=admin
    )
    anomaly_empty = next(
        gap for gap in started_empty["state"]["draft"]["gaps"] if gap["kind"] == "contradiction"
    )
    assert anomaly_empty["priority"] == 1


async def test_w52_numeric_tokens_do_not_link_fetch_all_to_christmas_card(database, config) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W52")
    card = await planner.create_entry(
        database,
        entry_date="2026-12-25",
        tag="life",
        start_time="19:30",
        end_time="20:30",
        content="圣诞节晚餐与礼物安排",
        actor=admin,
    )
    await _seed_script(database, admin.id, "s_fetch", "fetch_all")
    for index in range(5):
        await _insert_run(
            database,
            owner_id=admin.id,
            script_id="s_fetch",
            run_id=f"r_xmas_fetch_{index}",
            created_at=f"2026-12-25T11:3{index}:00+00:00",
            summary_text="执行成功：用时 2 秒，退出码 0，输出 19 行，错误输出 1 行",
        )
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=config, actor=admin
    )
    card_item = next(item for item in materials["cards"] if item["object_id"] == card["id"])
    assert card_item["material_count"] == 0
    assert card_item["materials"] == []
    unlinked_runs = [item for item in materials["unlinked"] if item["category"] == "runs"]
    assert len(unlinked_runs) == 1
    assert unlinked_runs[0]["linked_by"] == ""
    assert unlinked_runs[0]["related_card_ids"] == []

    # Same-date weak signal alone never links.
    await captures.create_capture(
        database,
        title="生活记录",
        body="和日期有关的随手记",
        occurred_at="2026-12-25T12:00:00+08:00",
        actor=admin,
    )
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=config, actor=admin
    )
    same_day = next(item for item in materials["unlinked"] if item["title"] == "生活记录")
    assert same_day["linked_by"] == ""


async def test_explicit_garmin_and_github_linking_and_manual_override(database, config) -> None:
    admin = await _admin(database)
    period = await _period(database, admin, "week", "2026-W50")  # 2026-12-07..13
    garmin_card = await planner.create_entry(
        database,
        entry_date="2026-12-08",
        tag="life/运动",
        start_time=None,
        end_time=None,
        content=(
            "<!-- garmin:run -->\n跑步 6.17 km · 配速 5'42\" · 心率 152\n<!-- /garmin:run -->"
        ),
        actor=admin,
    )
    config.health.weekly_dir.mkdir(parents=True, exist_ok=True)
    (config.health.weekly_dir / "2026-W50.json").write_text(
        json.dumps(
            {
                "week": "2026-W50",
                "runs": {
                    "count": 1,
                    "total_distance_km": 6.17,
                    "activities": [
                        {"date": "2026-12-08", "activity_id": "a1", "distance_km": 6.17}
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    github_card = await planner.create_entry(
        database,
        entry_date="2026-12-09",
        tag="work",
        start_time=None,
        end_time=None,
        content="处理 issue #37 的复盘缺口和关联问题",
        actor=admin,
    )
    await captures.create_capture(
        database,
        title="同步 GitHub 进展",
        body="https://github.com/acme/selfloop/issues/37",
        occurred_at="2026-12-09T10:00:00+08:00",
        actor=admin,
    )
    materials = await review_materials.collect_materials(
        database, owner_id=admin.id, period=period, config=config, actor=admin
    )
    garmin_card_item = next(
        item for item in materials["cards"] if item["object_id"] == garmin_card["id"]
    )
    garmin_runs = [
        item for item in garmin_card_item["materials"] if item["source_id"] == "health_runs"
    ]
    assert garmin_runs and garmin_runs[0]["linked_by"] == "explicit"
    github_card_item = next(
        item for item in materials["cards"] if item["object_id"] == github_card["id"]
    )
    capture_links = [
        item for item in github_card_item["materials"] if item["source_id"].startswith("cap_")
    ]
    assert capture_links and capture_links[0]["linked_by"] == "explicit"

    # Manual override still wins over automatic/explicit linking.
    overridden = await review_materials.collect_materials(
        database,
        owner_id=admin.id,
        period=period,
        config=config,
        actor=admin,
        overrides={"health_runs": ""},
    )
    assert all(
        item["source_id"] != "health_runs"
        for card in overridden["cards"]
        for item in card["materials"]
    )
    unlinked_health = next(
        item for item in overridden["unlinked"] if item["source_id"] == "health_runs"
    )
    assert unlinked_health["linked_by"] == "manual"
