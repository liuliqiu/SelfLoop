"""In-process scheduler that turns due task schedules into queued runs."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from task_center.config import Config
from task_center.errors import ConflictError, QueueFullError, ValidationError
from task_center.executor.manager import ExecutorManager
from task_center.jobs import (
    JOB_STATUS_SKIPPED,
    JOB_STATUS_SUCCESS,
    JobContext,
    get_job_handler,
    handler_id_for_schedule,
)
from task_center.scheduler.cron import CronError, next_run_after
from task_center.services import runs, schedules, tasks
from task_center.storage.db import Database
from task_center.timeutil import iso, parse_iso, utcnow

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SchedulerTickResult:
    fired: int = 0
    skipped: int = 0
    errors: int = 0


class SchedulerManager:
    def __init__(self, db: Database, config: Config, executor: ExecutorManager) -> None:
        self.db = db
        self.config = config
        self.executor = executor
        self._stopping = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name="task-center-scheduler")
        logger.info(
            "调度器已启动: tick=%ss batch=%s missed_grace=%ss",
            self.config.scheduler_tick_seconds,
            self.config.scheduler_batch_size,
            self.config.scheduler_missed_grace_seconds,
        )

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            logger.info("调度器已停止")

    def wake(self) -> None:
        self._wake.set()

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                result = await self.tick()
                if result.fired or result.skipped or result.errors:
                    logger.info(
                        "调度 tick: fired=%s skipped=%s errors=%s",
                        result.fired,
                        result.skipped,
                        result.errors,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("调度循环异常")
            if self._stopping:
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._wake.wait(), timeout=self.config.scheduler_tick_seconds
                )
            self._wake.clear()

    async def handle_run_finished(self, run_id: str) -> None:
        """Apply a successful scheduled run's post-success policy."""
        run = await runs.get_run(self.db, run_id, system=True)
        if run.status != "success" or run.requested_from != "schedule" or not run.task_id:
            return
        finished = parse_iso(run.finished_at) or utcnow()
        if finished.tzinfo is None:
            finished = finished.replace(tzinfo=UTC)
        updated = await schedules.record_scheduled_success(
            self.db,
            self.config,
            run.task_id,
            finished_at=finished,
        )
        if updated is not None:
            logger.info(
                "定时运行成功: task=%s policy=%s next=%s",
                run.task_id,
                updated["success_policy"],
                updated["next_run_at"],
            )

    async def tick(self, now: datetime | None = None) -> SchedulerTickResult:
        at = now or utcnow()
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        result = SchedulerTickResult()
        due = await schedules.list_due(self.db, at, self.config.scheduler_batch_size)
        for item in due:
            schedule = item.schedule
            due_text = schedule.next_run_at
            due_at = parse_iso(due_text) if due_text else None
            if due_at is None or due_text is None:
                await schedules.disable_with_error(
                    self.db, schedule.task_id, "定时缺少有效 next_run_at", at
                )
                result.errors += 1
                continue
            if due_at.tzinfo is None:
                due_at = due_at.replace(tzinfo=UTC)
            try:
                next_run = next_run_after(schedule.cron, at, self.config.timezone)
            except CronError as exc:
                await schedules.disable_with_error(
                    self.db, schedule.task_id, f"cron 计算失败: {exc}", at
                )
                result.errors += 1
                continue
            next_text = iso(next_run)
            if next_text is None:
                await schedules.disable_with_error(
                    self.db, schedule.task_id, "无法计算下一次运行时间", at
                )
                result.errors += 1
                continue
            late_seconds = max(0.0, (at - due_at).total_seconds())
            if late_seconds > self.config.scheduler_missed_grace_seconds:
                await schedules.advance_missed(
                    self.db,
                    schedule.task_id,
                    due_text,
                    next_text,
                    "错过计划时间（超过 "
                    f"{self.config.scheduler_missed_grace_seconds} 秒），本次未运行",
                    at,
                )
                result.skipped += 1
                continue
            claimed = await schedules.claim_due(
                self.db,
                schedule.task_id,
                due_text,
                next_text,
                at,
            )
            if not claimed:
                continue
            loaded = await tasks.get_task_optional(self.db, schedule.task_id)
            if loaded is None:
                await schedules.disable_with_error(self.db, schedule.task_id, "任务不存在", at)
                result.errors += 1
                continue
            task, script = loaded
            if task.archived_at or script.archived_at:
                await schedules.disable_with_error(
                    self.db, schedule.task_id, "任务或脚本已归档，定时已停用", at
                )
                result.errors += 1
                continue
            handler_id = handler_id_for_schedule(schedule)
            handler = get_job_handler(handler_id)
            if handler is None:
                logger.error(
                    "未知的 JobHandler: task=%s handler=%s",
                    schedule.task_id,
                    handler_id,
                )
                await schedules.disable_with_error(
                    self.db,
                    schedule.task_id,
                    f"未知的 JobHandler: {handler_id}（若为自动化任务，请启用 automation 插件）",
                    at,
                )
                result.errors += 1
                continue
            ctx = JobContext(
                job_id=schedule.task_id,
                handler_id=handler_id,
                task_id=task.id,
                script_id=script.id,
                cron=schedule.cron,
                scheduled_for=due_text,
                next_run_at=next_text,
                trigger_time=at,
                timezone=self.config.timezone,
                allow_dangerous=bool(schedule.allow_dangerous),
                last_fire_at=schedule.last_fire_at,
                db=self.db,
                config=self.config,
                executor=self.executor,
                task=task,
                script=script,
                schedule=schedule,
            )
            try:
                job_result = await handler.run(ctx)
            except QueueFullError as exc:
                await schedules.record_error(self.db, schedule.task_id, f"运行队列已满: {exc}", at)
                result.errors += 1
                continue
            except (ConflictError, ValidationError) as exc:
                await schedules.disable_with_error(
                    self.db, schedule.task_id, f"定时运行被拒绝: {exc}", at
                )
                result.errors += 1
                continue
            except Exception:
                logger.exception("定时创建运行失败: task=%s", schedule.task_id)
                await schedules.record_error(
                    self.db, schedule.task_id, "调度内部错误，本次运行未创建", at
                )
                result.errors += 1
                continue
            if job_result.status == JOB_STATUS_SUCCESS:
                await schedules.record_success(self.db, schedule.task_id, at)
                result.fired += 1
                logger.info(
                    "定时触发: task=%s cron=%s next=%s",
                    schedule.task_id,
                    schedule.cron,
                    next_text,
                )
            elif job_result.status == JOB_STATUS_SKIPPED:
                message = job_result.message or "本次定时触发已跳过"
                await schedules.record_error(self.db, schedule.task_id, message, at)
                result.skipped += 1
            else:
                message = job_result.message or "调度内部错误，本次运行未创建"
                if job_result.disable_schedule:
                    await schedules.disable_with_error(self.db, schedule.task_id, message, at)
                else:
                    await schedules.record_error(self.db, schedule.task_id, message, at)
                result.errors += 1
        return result
