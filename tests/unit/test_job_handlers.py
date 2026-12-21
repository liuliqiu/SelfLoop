"""Tests for the JobHandler SPI, registry, and scheduler handler dispatch."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import pytest_asyncio

from task_center.executor.manager import ExecutorManager
from task_center.jobs import (
    DEFAULT_JOB_HANDLER_ID,
    JOB_STATUS_ERROR,
    JOB_STATUS_SKIPPED,
    JOB_STATUS_SUCCESS,
    JobContext,
    JobHandlerRegistry,
    JobResult,
    clear_job_handlers,
    get_job_handler,
    get_job_handler_registry,
    handler_id_for_schedule,
    list_job_handlers,
    register_job_handler,
    reset_job_handlers,
)
from task_center.scheduler import manager as scheduler_manager
from task_center.scheduler.manager import SchedulerManager
from task_center.services import runs, schedules, scripts, tasks
from task_center.storage.db import Database
from task_center.storage.models import TaskSchedule


@pytest.fixture(autouse=True)
def _reset_handlers():
    reset_job_handlers()
    yield
    reset_job_handlers()


@pytest_asyncio.fixture
async def env(config):
    db = await Database.open(config)
    executor = ExecutorManager(db, config)
    try:
        yield db, executor, config
    finally:
        await db.close()


async def _make_scheduled_task(db: Database, config) -> tuple[str, str]:
    script = await scripts.create_script(
        db,
        name="job handler script",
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
        name="job handler task",
        description="",
        script_id=script.id,
        params={},
    )
    await schedules.upsert_schedule(
        db,
        config,
        task["id"],
        cron="* * * * *",
        enabled=True,
        allow_dangerous=False,
        now=datetime(2026, 11, 15, 6, 59, 30, tzinfo=UTC),
    )
    return str(task["id"]), script.id


async def _run_count(db: Database, task_id: str) -> int:
    page = await runs.list_runs(db, task_id=task_id)
    return int(page["total"])


class _RecordingHandler:
    def __init__(
        self,
        *,
        result: JobResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self.contexts: list[JobContext] = []
        self.result = result or JobResult(status=JOB_STATUS_SUCCESS, outcome="recorded")
        self.error = error

    async def run(self, ctx: JobContext) -> JobResult:
        self.contexts.append(ctx)
        if self.error is not None:
            raise self.error
        return self.result


def test_registry_register_get_list_clear_reset() -> None:
    registry = JobHandlerRegistry()
    assert registry.list() == []
    handler = _RecordingHandler()
    registry.register("review.prepare_weekly", handler)
    assert registry.get("review.prepare_weekly") is handler
    assert registry.get("missing") is None
    assert registry.list() == ["review.prepare_weekly"]
    registry.clear()
    assert registry.list() == []

    registry.reset()
    assert DEFAULT_JOB_HANDLER_ID in registry.list()
    assert registry.get(DEFAULT_JOB_HANDLER_ID) is not None


def test_registry_rejects_empty_id() -> None:
    registry = JobHandlerRegistry()
    with pytest.raises(ValueError):
        registry.register("   ", _RecordingHandler())


def test_global_registry_defaults_and_reset() -> None:
    assert DEFAULT_JOB_HANDLER_ID in list_job_handlers()
    assert get_job_handler(DEFAULT_JOB_HANDLER_ID) is not None
    handler = _RecordingHandler()
    register_job_handler("custom.one", handler)
    assert "custom.one" in list_job_handlers()
    assert get_job_handler("custom.one") is handler
    assert get_job_handler_registry().get("custom.one") is handler
    clear_job_handlers()
    assert list_job_handlers() == []
    reset_job_handlers()
    assert DEFAULT_JOB_HANDLER_ID in list_job_handlers()


def test_handler_id_for_schedule_defaults_and_override() -> None:
    legacy = TaskSchedule(task_id="t_1", cron="* * * * *", created_at="", updated_at="")
    assert handler_id_for_schedule(legacy) == DEFAULT_JOB_HANDLER_ID

    class WithHandler:
        handler_id = " custom.handler "

    assert handler_id_for_schedule(WithHandler()) == "custom.handler"

    class EmptyHandler:
        handler_id = ""

    assert handler_id_for_schedule(EmptyHandler()) == DEFAULT_JOB_HANDLER_ID


async def test_default_automation_handler_creates_run(env) -> None:
    db, executor, config = env
    task_id, _ = await _make_scheduled_task(db, config)
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.fired == 1
    assert await _run_count(db, task_id) == 1
    page = await runs.list_runs(db, task_id=task_id)
    assert page["items"][0]["requested_from"] == "schedule"


async def test_registered_handler_receives_context_and_skips_run(env) -> None:
    db, executor, config = env
    task_id, script_id = await _make_scheduled_task(db, config)
    handler = _RecordingHandler(
        result=JobResult(status=JOB_STATUS_SUCCESS, outcome="handled", run_id="r_custom")
    )
    register_job_handler(DEFAULT_JOB_HANDLER_ID, handler)

    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.fired == 1
    assert await _run_count(db, task_id) == 0
    assert len(handler.contexts) == 1
    ctx = handler.contexts[0]
    assert ctx.job_id == task_id
    assert ctx.handler_id == DEFAULT_JOB_HANDLER_ID
    assert ctx.task_id == task_id
    assert ctx.script_id == script_id
    assert ctx.cron == "* * * * *"
    assert ctx.scheduled_for == "2026-11-15T07:00:00.000000+00:00"
    assert ctx.next_run_at == "2026-11-15T07:01:00.000000+00:00"
    assert ctx.trigger_time == datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC)
    assert ctx.timezone == config.timezone
    assert ctx.allow_dangerous is False
    assert ctx.db is db
    assert ctx.config is config
    assert ctx.executor is executor
    assert ctx.task is not None and ctx.task.id == task_id
    assert ctx.script is not None and ctx.script.id == script_id
    assert ctx.schedule is not None


async def test_custom_handler_id_via_schedule(env, monkeypatch) -> None:
    db, executor, config = env
    task_id, _ = await _make_scheduled_task(db, config)
    handler = _RecordingHandler(result=JobResult(status=JOB_STATUS_SUCCESS))
    register_job_handler("review.prepare_weekly", handler)
    monkeypatch.setattr(
        scheduler_manager,
        "handler_id_for_schedule",
        lambda _schedule: "review.prepare_weekly",
    )
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.fired == 1
    assert len(handler.contexts) == 1
    assert handler.contexts[0].handler_id == "review.prepare_weekly"
    assert await _run_count(db, task_id) == 0


async def test_handler_skipped_result_records_error_and_skips(env) -> None:
    db, executor, config = env
    task_id, _ = await _make_scheduled_task(db, config)
    handler = _RecordingHandler(
        result=JobResult(
            status=JOB_STATUS_SKIPPED,
            message="上一次运行仍在排队/运行中，本次定时触发已跳过",
        )
    )
    register_job_handler(DEFAULT_JOB_HANDLER_ID, handler)
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.skipped == 1
    assert result.fired == 0
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["enabled"] is True
    assert "跳过" in updated["last_error"]
    assert await _run_count(db, task_id) == 0


async def test_handler_error_result_records_error(env) -> None:
    db, executor, config = env
    task_id, _ = await _make_scheduled_task(db, config)
    handler = _RecordingHandler(
        result=JobResult(status=JOB_STATUS_ERROR, message="自定义失败", disable_schedule=False)
    )
    register_job_handler(DEFAULT_JOB_HANDLER_ID, handler)
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.errors == 1
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["enabled"] is True
    assert updated["last_error"] == "自定义失败"


async def test_handler_error_result_can_disable_schedule(env) -> None:
    db, executor, config = env
    task_id, _ = await _make_scheduled_task(db, config)
    handler = _RecordingHandler(
        result=JobResult(status=JOB_STATUS_ERROR, message="被拒绝", disable_schedule=True)
    )
    register_job_handler(DEFAULT_JOB_HANDLER_ID, handler)
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.errors == 1
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["enabled"] is False
    assert updated["next_run_at"] is None
    assert updated["last_error"] == "被拒绝"


async def test_unknown_handler_disables_schedule(env) -> None:
    db, executor, config = env
    task_id, _ = await _make_scheduled_task(db, config)
    clear_job_handlers()
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.errors == 1
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["enabled"] is False
    assert updated["next_run_at"] is None
    assert "未知的 JobHandler" in updated["last_error"]
    assert await _run_count(db, task_id) == 0


async def test_handler_exception_isolated_from_tick(env) -> None:
    db, executor, config = env
    task_id, _ = await _make_scheduled_task(db, config)
    handler = _RecordingHandler(error=RuntimeError("boom"))
    register_job_handler(DEFAULT_JOB_HANDLER_ID, handler)
    manager = SchedulerManager(db, config, executor)
    result = await manager.tick(now=datetime(2026, 11, 15, 7, 0, 5, tzinfo=UTC))
    assert result.errors == 1
    assert await _run_count(db, task_id) == 0
    updated = await schedules.get_schedule(db, task_id, config.timezone)
    assert updated is not None
    assert updated["enabled"] is True
    assert updated["last_error"] == "调度内部错误，本次运行未创建"
    assert updated["next_run_at"] == "2026-11-15T07:01:00.000000+00:00"
