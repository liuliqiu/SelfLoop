"""Task scheduling: validation, persistence, claims, and state transitions.

Schedules inherit their owner from the task (``task_schedules.owner_id`` is
kept in sync with ``tasks.owner_id``).  User-facing operations are owner
scoped; scheduler-side ``list_due``/``claim_due``/``advance_missed``/``record_*``
operate across all spaces by design.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select, update

from task_center.config import Config
from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.parsing import dangerous_warnings
from task_center.scheduler.cron import (
    CronError,
    first_run_in_next_month,
    next_run_after,
    normalize_cron,
)
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.common import validate_task_params
from task_center.services.redaction import redact_text
from task_center.services.tasks import get_task
from task_center.storage.db import Database
from task_center.storage.models import Script, Task, TaskSchedule
from task_center.timeutil import iso, now_iso, utcnow

SUCCESS_KEEP = "keep"
SUCCESS_PAUSE_NEXT_MONTH = "pause_until_next_month"
SUCCESS_POLICIES = (SUCCESS_KEEP, SUCCESS_PAUSE_NEXT_MONTH)


@dataclass(frozen=True, slots=True)
class DueSchedule:
    schedule: TaskSchedule
    task: Task
    script: Script


def schedule_dict(schedule: TaskSchedule, timezone: str) -> dict[str, Any]:
    return {
        "task_id": schedule.task_id,
        "owner_id": schedule.owner_id,
        "cron": schedule.cron,
        "timezone": timezone,
        "enabled": bool(schedule.enabled),
        "next_run_at": schedule.next_run_at,
        "last_fire_at": schedule.last_fire_at,
        "last_error": redact_text(schedule.last_error or ""),
        "allow_dangerous": bool(schedule.allow_dangerous),
        "success_policy": schedule.success_policy or SUCCESS_KEEP,
        "last_success_at": schedule.last_success_at,
        "created_at": schedule.created_at,
        "updated_at": schedule.updated_at,
    }


async def get_schedule(
    db: Database,
    task_id: str,
    timezone: str,
    *,
    actor: AuthUser | None = None,
) -> dict[str, Any] | None:
    acting = await access.resolve_actor(db, actor)
    async with db.session() as session:
        schedule = await session.get(TaskSchedule, task_id)
        task = await session.get(Task, task_id)
    if schedule is None or task is None:
        if task is not None:
            await access.assert_can_view(db, acting, task.owner_id)
        return None
    await access.assert_can_view(db, acting, task.owner_id)
    return schedule_dict(schedule, timezone)


async def list_schedules(
    db: Database,
    timezone: str,
    *,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    async with db.session() as session:
        result = await session.execute(
            select(TaskSchedule).where(TaskSchedule.owner_id.in_(owner_ids))
        )
        return {item.task_id: schedule_dict(item, timezone) for item in result.scalars()}


async def upsert_schedule(
    db: Database,
    config: Config,
    task_id: str,
    *,
    cron: str,
    enabled: bool,
    allow_dangerous: bool,
    success_policy: str | None = None,
    now: datetime | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    at = now or utcnow()
    if success_policy is not None and success_policy not in SUCCESS_POLICIES:
        raise ValidationError(
            f"未知的成功策略: {success_policy}",
            code="invalid_success_policy",
        )
    task, script = await get_task(db, task_id, actor=acting, for_write=True)
    if task.archived_at:
        raise ConflictError("任务已归档，不能设置定时", code="task_archived")
    if script.archived_at:
        raise ConflictError("脚本已归档，不能设置定时", code="script_archived")
    valid, errors = validate_task_params(task, script)
    if not valid:
        raise ValidationError(
            f"任务参数无效，请先修复: {'; '.join(errors)}",
            code="invalid_task",
        )
    warnings = dangerous_warnings(script.executable, script.argv_template)
    if warnings and not allow_dangerous:
        raise ValidationError(
            "脚本包含危险操作，请确认后再设置定时",
            code="dangerous_confirmation_required",
            details={"warnings": warnings},
        )
    try:
        cron_text = normalize_cron(cron)
    except CronError as exc:
        raise ValidationError(str(exc), code="invalid_schedule") from exc
    next_run_at: str | None = None
    if enabled:
        try:
            next_run_at = iso(next_run_after(cron_text, at, config.timezone))
        except CronError as exc:
            raise ValidationError(str(exc), code="invalid_schedule") from exc
    stamp = iso(at) or now_iso()
    async with db.write_lock, db.session() as session:
        schedule = await session.get(TaskSchedule, task_id)
        if schedule is None:
            schedule = TaskSchedule(
                task_id=task_id,
                owner_id=task.owner_id,
                actor_id=acting.id,
                created_at=stamp,
            )
            session.add(schedule)
        schedule.owner_id = task.owner_id
        schedule.actor_id = acting.id
        schedule.cron = cron_text
        schedule.enabled = enabled
        schedule.next_run_at = next_run_at
        schedule.last_error = ""
        schedule.allow_dangerous = allow_dangerous
        if success_policy is not None:
            schedule.success_policy = success_policy
        elif not schedule.success_policy:
            schedule.success_policy = SUCCESS_KEEP
        schedule.updated_at = stamp
        await session.commit()
        return schedule_dict(schedule, config.timezone)


async def delete_schedule(db: Database, task_id: str, *, actor: AuthUser | None = None) -> None:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        schedule = await session.get(TaskSchedule, task_id)
        task = await session.get(Task, task_id)
    owner_id = (
        schedule.owner_id if schedule is not None else (task.owner_id if task is not None else None)
    )
    if owner_id is None:
        raise NotFoundError("任务不存在")
    await access.assert_can_write(db, acting, owner_id)
    async with db.write_lock, db.session() as session:
        schedule = await session.get(TaskSchedule, task_id)
        if schedule is not None:
            await session.delete(schedule)
            await session.commit()


async def list_due(db: Database, now: datetime, limit: int) -> list[DueSchedule]:
    now_text = iso(now) or now_iso()
    async with db.session() as session:
        result = await session.execute(
            select(TaskSchedule, Task, Script)
            .join(Task, TaskSchedule.task_id == Task.id)
            .join(Script, Task.script_id == Script.id)
            .where(
                TaskSchedule.enabled.is_(True),
                TaskSchedule.next_run_at.is_not(None),
                TaskSchedule.next_run_at <= now_text,
                TaskSchedule.owner_id == Task.owner_id,
                Task.owner_id == Script.owner_id,
                Task.archived_at.is_(None),
                Script.archived_at.is_(None),
            )
            .order_by(TaskSchedule.next_run_at.asc())
            .limit(limit)
        )
        return [DueSchedule(schedule, task, script) for schedule, task, script in result.all()]


async def claim_due(
    db: Database,
    task_id: str,
    expected_next_run_at: str,
    next_run_at: str,
    fired_at: datetime,
) -> bool:
    stamp = iso(fired_at) or now_iso()
    async with db.write_lock, db.session() as session:
        result = await session.execute(
            update(TaskSchedule)
            .where(
                TaskSchedule.task_id == task_id,
                TaskSchedule.next_run_at == expected_next_run_at,
                TaskSchedule.enabled.is_(True),
            )
            .values(next_run_at=next_run_at, last_fire_at=stamp, updated_at=stamp)
        )
        await session.commit()
        return bool(getattr(result, "rowcount", 0))


async def advance_missed(
    db: Database,
    task_id: str,
    expected_next_run_at: str,
    next_run_at: str,
    message: str,
    now: datetime,
) -> bool:
    stamp = iso(now) or now_iso()
    async with db.write_lock, db.session() as session:
        result = await session.execute(
            update(TaskSchedule)
            .where(
                TaskSchedule.task_id == task_id,
                TaskSchedule.next_run_at == expected_next_run_at,
                TaskSchedule.enabled.is_(True),
            )
            .values(
                next_run_at=next_run_at,
                last_error=redact_text(message)[:2000],
                updated_at=stamp,
            )
        )
        await session.commit()
        return bool(getattr(result, "rowcount", 0))


async def record_error(db: Database, task_id: str, message: str, now: datetime) -> None:
    stamp = iso(now) or now_iso()
    async with db.write_lock, db.session() as session:
        await session.execute(
            update(TaskSchedule)
            .where(TaskSchedule.task_id == task_id)
            .values(last_error=redact_text(message)[:2000], updated_at=stamp)
        )
        await session.commit()


async def record_success(db: Database, task_id: str, now: datetime) -> None:
    stamp = iso(now) or now_iso()
    async with db.write_lock, db.session() as session:
        await session.execute(
            update(TaskSchedule)
            .where(TaskSchedule.task_id == task_id)
            .values(last_error="", updated_at=stamp)
        )
        await session.commit()


async def record_scheduled_success(
    db: Database,
    config: Config,
    task_id: str,
    *,
    finished_at: datetime,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Record a successful scheduled run and optionally pause daily retries."""
    at = now or utcnow()
    stamp = iso(at) or now_iso()
    success_at = iso(finished_at) or stamp
    async with db.write_lock, db.session() as session:
        schedule = await session.get(TaskSchedule, task_id)
        if schedule is None:
            return None
        schedule.last_success_at = success_at
        schedule.last_error = ""
        if schedule.enabled and schedule.success_policy == SUCCESS_PAUSE_NEXT_MONTH:
            schedule.next_run_at = iso(
                first_run_in_next_month(schedule.cron, finished_at, config.timezone)
            )
        schedule.updated_at = stamp
        await session.commit()
        return schedule_dict(schedule, config.timezone)


async def disable_with_error(db: Database, task_id: str, message: str, now: datetime) -> None:
    stamp = iso(now) or now_iso()
    async with db.write_lock, db.session() as session:
        await session.execute(
            update(TaskSchedule)
            .where(TaskSchedule.task_id == task_id)
            .values(
                enabled=False,
                next_run_at=None,
                last_error=redact_text(message)[:2000],
                updated_at=stamp,
            )
        )
        await session.commit()
