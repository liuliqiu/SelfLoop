from __future__ import annotations

from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy import update

from task_center.errors import ValidationError
from task_center.executor.manager import ExecutorManager
from task_center.scheduler.manager import SchedulerManager
from task_center.services import runs, schedules, scripts, tasks
from task_center.storage.db import Database
from task_center.storage.models import Run


@pytest_asyncio.fixture
async def env(config):
    db = await Database.open(config)
    executor = ExecutorManager(db, config)
    try:
        yield db, executor, config
    finally:
        await db.close()


async def make_task(db: Database, config, name: str = "scheduled") -> tuple[str, str]:
    script = await scripts.create_script(
        db,
        name=f"{name} script",
        description="",
        executable="echo",
        argv_template=[{"kind": "literal", "value": "hi"}],
        params=[],
        cwd=str(config.project_root),
        timeout_seconds=60,
        source_command="",
        warnings=[],
        project_root=config.project_root,
    )
    task = await tasks.create_task(
        db,
        config,
        name=name,
        description="",
        script_id=script.id,
        params={},
    )
    return task["id"], script.id


async def run_count(db: Database, task_id: str) -> int:
    page = await runs.list_runs(db, task_id=task_id)
    return int(page["total"])


async def test_tick_fires_once(env) -> None:
    db, executor, config = env
    task_id, _ = await make_task(db, config)
    base = datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC)
    schedule = await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="* * * * *",
        enabled=True,
        allow_dangerous=False,
        now=base,
    )
    assert schedule["next_run_at"] == "2026-11-15T07:00:00.000000+00:00"

    manager = SchedulerManager(db, config, executor)
    first = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert first.fired == 1
    assert await run_count(db, task_id) == 1
    page = await runs.list_runs(db, task_id=task_id)
    assert page["items"][0]["requested_from"] == "schedule"
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["last_error"] == ""
    assert updated["next_run_at"] == "2026-11-15T07:01:00.000000+00:00"

    second = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 10, tzinfo=UTC))
    assert second.fired == 0
    assert await run_count(db, task_id) == 1


async def test_tick_skips_missed(env) -> None:
    db, executor, config = env
    task_id, _ = await make_task(db, config)
    base = datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC)
    await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="* * * * *",
        enabled=True,
        allow_dangerous=False,
        now=base,
    )
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 2, 0, tzinfo=UTC))
    assert result.skipped == 1
    assert await run_count(db, task_id) == 0
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert "错过" in updated["last_error"]
    assert updated["next_run_at"] > "2026-11-15T07:02:00"


async def test_tick_skips_when_task_is_active(env) -> None:
    db, executor, config = env
    task_id, script_id = await make_task(db, config)
    script = await scripts.get_script(db, script_id)
    task, _ = await tasks.get_task(db, task_id)
    await runs.create_run(
        db,
        config,
        executor,
        script=script,
        params={},
        task=task,
        requested_from="web",
    )
    base = datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC)
    await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="* * * * *",
        enabled=True,
        allow_dangerous=False,
        now=base,
    )
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.skipped == 1
    assert await run_count(db, task_id) == 1
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert "跳过" in updated["last_error"]


async def test_disabled_schedule_does_not_fire(env) -> None:
    db, executor, config = env
    task_id, _ = await make_task(db, config)
    base = datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC)
    schedule = await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="* * * * *",
        enabled=False,
        allow_dangerous=False,
        now=base,
    )
    assert schedule["next_run_at"] is None
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.fired == 0
    assert await run_count(db, task_id) == 0


async def test_archive_disables_schedule(env) -> None:
    db, executor, config = env
    task_id, _ = await make_task(db, config)
    await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="* * * * *",
        enabled=True,
        allow_dangerous=False,
        now=datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC),
    )
    await tasks.archive_task(db, task_id)
    schedule = await schedules.get_schedule(db, task_id, config.timezone)
    assert schedule is not None
    assert schedule["enabled"] is False
    assert schedule["next_run_at"] is None
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.fired == 0
    assert await run_count(db, task_id) == 0


async def test_dangerous_requires_ack(env) -> None:
    db, executor, config = env
    script = await scripts.create_script(
        db,
        name="danger",
        description="",
        executable="rm",
        argv_template=[
            {"kind": "literal", "value": "-f"},
            {"kind": "literal", "value": "x"},
        ],
        params=[],
        cwd=str(config.project_root),
        timeout_seconds=60,
        source_command="",
        warnings=[],
        project_root=config.project_root,
    )
    task = await tasks.create_task(
        db,
        config,
        name="danger task",
        description="",
        script_id=script.id,
        params={},
    )
    with pytest.raises(ValidationError, match="危险"):
        await schedules.upsert_schedule(
            db,
            config,
            task["id"],
            cron="* * * * *",
            enabled=True,
            allow_dangerous=False,
            now=datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC),
        )
    schedule = await schedules.upsert_schedule(
        db,
        config,
        task["id"],
        cron="* * * * *",
        enabled=True,
        allow_dangerous=True,
        now=datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC),
    )
    assert schedule["allow_dangerous"] is True
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.fired == 1
    assert await run_count(db, task["id"]) == 1


async def test_invalid_cron_is_rejected(env) -> None:
    db, _, config = env
    task_id, _ = await make_task(db, config)
    with pytest.raises(ValidationError, match="5 段"):
        await schedules.upsert_schedule(
            db,
            config,
            task_id,
            cron="0 7 * *",
            enabled=True,
            allow_dangerous=False,
        )


async def test_archive_script_disables_task_schedules(env) -> None:
    db, _, config = env
    task_id, script_id = await make_task(db, config)
    await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="* * * * *",
        enabled=True,
        allow_dangerous=False,
        now=datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC),
    )
    await scripts.archive_script(db, script_id)
    schedule = await schedules.get_schedule(db, task_id, config.timezone)
    assert schedule is not None
    assert schedule["enabled"] is False
    assert schedule["next_run_at"] is None


async def make_scheduled_run(
    env,
    task_id: str,
    script_id: str,
    *,
    status: str = "success",
    requested_from: str = "schedule",
    finished_at: str = "2026-11-07T23:05:00+00:00",
) -> str:
    db, executor, config = env
    script = await scripts.get_script(db, script_id)
    task, _ = await tasks.get_task(db, task_id)
    created = await runs.create_run(
        db,
        config,
        executor,
        script=script,
        params={},
        task=task,
        requested_from=requested_from,
    )
    await db.execute(
        update(Run).where(Run.id == created["id"]).values(status=status, finished_at=finished_at)
    )
    return str(created["id"])


async def test_success_policy_pauses_until_next_month(env) -> None:
    db, _, config = env
    task_id, script_id = await make_task(db, config)
    await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="0 7 7-31 * *",
        enabled=True,
        allow_dangerous=False,
        success_policy="pause_until_next_month",
        now=datetime(2026, 11, 7, 5, 0, tzinfo=UTC),
    )
    run_id = await make_scheduled_run(env, task_id, script_id)
    manager = SchedulerManager(db, config, ExecutorManager(db, config))
    await manager.handle_run_finished(run_id)

    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["success_policy"] == "pause_until_next_month"
    assert updated["last_success_at"] == "2026-11-07T23:05:00.000000+00:00"
    assert updated["next_run_at"] == "2026-12-06T23:00:00.000000+00:00"


async def test_success_policy_keep_leaves_next_run(env) -> None:
    db, _, config = env
    task_id, script_id = await make_task(db, config)
    schedule = await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="0 7 7-31 * *",
        enabled=True,
        allow_dangerous=False,
        success_policy="keep",
        now=datetime(2026, 11, 7, 5, 0, tzinfo=UTC),
    )
    run_id = await make_scheduled_run(env, task_id, script_id)
    manager = SchedulerManager(db, config, ExecutorManager(db, config))
    await manager.handle_run_finished(run_id)

    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["next_run_at"] == schedule["next_run_at"]
    assert updated["last_success_at"] is not None


async def test_failed_or_manual_run_does_not_pause(env) -> None:
    db, _, config = env
    task_id, script_id = await make_task(db, config)
    schedule = await schedules.upsert_schedule(
        db,
        config,
        task_id,
        cron="0 7 7-31 * *",
        enabled=True,
        allow_dangerous=False,
        success_policy="pause_until_next_month",
        now=datetime(2026, 11, 7, 5, 0, tzinfo=UTC),
    )
    manager = SchedulerManager(db, config, ExecutorManager(db, config))

    failed_id = await make_scheduled_run(env, task_id, script_id, status="failed")
    await manager.handle_run_finished(failed_id)
    failed = await schedules.get_schedule(db, task_id, config.timezone)
    assert failed is not None
    assert failed["next_run_at"] == schedule["next_run_at"]
    assert failed["last_success_at"] is None

    manual_id = await make_scheduled_run(env, task_id, script_id, requested_from="web")
    await manager.handle_run_finished(manual_id)
    manual = await schedules.get_schedule(db, task_id, config.timezone)
    assert manual is not None
    assert manual["next_run_at"] == schedule["next_run_at"]
    assert manual["last_success_at"] is None
