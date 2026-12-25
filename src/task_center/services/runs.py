"""Run creation, history, cancellation and parameter history (owner-scoped)."""

from __future__ import annotations

import asyncio
import json
import secrets
import shlex
import shutil
from typing import Any

from sqlalchemy import func, select

from task_center.config import Config
from task_center.errors import ConflictError, NotFoundError, QueueFullError, ValidationError
from task_center.executor.manager import ExecutorManager
from task_center.parsing import (
    dangerous_warnings,
    render_argv,
    validate_param_values,
)
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.common import ensure_nonempty, run_dict
from task_center.storage.db import Database
from task_center.storage.models import Run, Script, Task
from task_center.timeutil import now_iso

TERMINAL_STATUSES = {"success", "failed", "timed_out", "cancelled", "interrupted"}


async def active_run_count(db: Database, *, actor: AuthUser | None = None) -> int:
    async with db.session() as session:
        statement = (
            select(func.count()).select_from(Run).where(Run.status.in_(["queued", "running"]))
        )
        if actor is not None:
            owners = await access.readable_owner_ids(db, actor)
            statement = statement.where(Run.owner_id.in_(owners))
        result = await session.execute(statement)
        return int(result.scalar_one())


async def has_active_task(db: Database, task_id: str) -> bool:
    async with db.session() as session:
        result = await session.execute(
            select(Run.id)
            .where(Run.task_id == task_id, Run.status.in_(["queued", "running"]))
            .limit(1)
        )
        return result.scalar_one_or_none() is not None


async def create_run(
    db: Database,
    config: Config,
    manager: ExecutorManager,
    *,
    script: Script,
    params: dict[str, Any],
    task: Task | None = None,
    save_as_task_name: str | None = None,
    save_as_task_description: str = "",
    confirm_dangerous: bool = False,
    requested_from: str = "web",
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    await access.assert_can_write(db, acting, script.owner_id)
    if task is not None:
        await access.assert_can_write(db, acting, task.owner_id)
        if task.owner_id != script.owner_id:
            raise NotFoundError("任务或脚本不存在")
        if task.script_id != script.id:
            raise NotFoundError("任务或脚本不存在")
    if script.archived_at:
        raise ConflictError("脚本已归档，不能运行", code="script_archived")
    if task is not None and task.archived_at:
        raise ConflictError("任务已归档，不能运行", code="task_archived")
    merged = dict(params)
    if task is not None:
        merged = {**dict(task.params), **params}
    try:
        normalized = validate_param_values(
            script.params,
            merged,
            cwd=script.cwd,
            allowed_roots=config.allowed_roots,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    try:
        argv = render_argv(script.executable, script.argv_template, normalized)
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    if not argv:
        raise ValidationError("生成的命令为空")
    warnings = dangerous_warnings(script.executable, script.argv_template)
    if warnings and not confirm_dangerous:
        raise ConflictError(
            "命令包含危险操作，请确认后重试",
            code="dangerous_confirmation_required",
            details={"warnings": warnings},
        )
    # Queue limit stays global (shared process concurrency), not per space.
    if await active_run_count(db) >= config.max_queue:
        raise QueueFullError("运行队列已满，请稍后重试")
    now = now_iso()
    definition = {
        "executable": script.executable,
        "argv_template": script.argv_template,
        "params": script.params,
        "cwd": script.cwd,
        "timeout_seconds": script.timeout_seconds,
        "version": script.version,
    }
    task_created: Task | None = None
    async with db.write_lock, db.session() as session:
        if save_as_task_name is not None:
            if task is not None:
                raise ValidationError("从任务运行时不能再次保存为任务")
            clean_name = ensure_nonempty(save_as_task_name, "任务名称")
            existing = await session.scalar(
                select(Task.id).where(
                    Task.owner_id == acting.id,
                    Task.name == clean_name,
                )
            )
            if existing:
                raise ConflictError(f"任务名称已存在: {clean_name}")
            task_created = Task(
                id=f"t_{secrets.token_hex(16)}",
                owner_id=script.owner_id,
                actor_id=acting.id,
                name=clean_name,
                description=save_as_task_description.strip(),
                script_id=script.id,
                params=normalized,
                created_at=now,
                updated_at=now,
            )
            session.add(task_created)
            await session.flush()
        run = Run(
            id=f"r_{secrets.token_hex(16)}",
            owner_id=script.owner_id,
            actor_id=acting.id,
            script_id=script.id,
            task_id=task_created.id if task_created else (task.id if task else None),
            script_version=script.version,
            script_name=script.name,
            task_name=task_created.name if task_created else (task.name if task else None),
            params=normalized,
            definition=definition,
            argv=argv,
            command_preview=shlex.join(argv),
            cwd=script.cwd,
            status="queued",
            created_at=now,
            requested_from=requested_from,
        )
        session.add(run)
        await session.commit()
    manager.wake()
    return run_dict(run)


async def preview_run(
    config: Config,
    script: Script,
    params: dict[str, Any],
    task: Task | None = None,
) -> dict[str, Any]:
    merged = dict(params)
    if task is not None:
        merged = {**dict(task.params), **params}
    try:
        normalized = validate_param_values(
            script.params,
            merged,
            cwd=script.cwd,
            allowed_roots=config.allowed_roots,
        )
        argv = render_argv(script.executable, script.argv_template, normalized)
        warnings = dangerous_warnings(script.executable, script.argv_template)
        return {
            "ok": True,
            "argv": argv,
            "command_preview": shlex.join(argv),
            "warnings": warnings,
            "params": normalized,
            "errors": [],
        }
    except ValueError as exc:
        return {
            "ok": False,
            "argv": [],
            "command_preview": "",
            "warnings": [],
            "params": {},
            "errors": [str(exc)],
        }


async def get_run(
    db: Database,
    run_id: str,
    *,
    actor: AuthUser | None = None,
    for_write: bool = False,
    system: bool = False,
) -> Run:
    async with db.session() as session:
        run = await session.get(Run, run_id)
    if run is None:
        raise NotFoundError("运行不存在", details={"run_id": run_id})
    if system:
        return run
    acting = await access.resolve_actor(db, actor)
    if for_write:
        await access.assert_can_write(db, acting, run.owner_id)
    else:
        await access.assert_can_view(db, acting, run.owner_id)
    return run


async def list_runs(
    db: Database,
    *,
    script_id: str | None = None,
    task_id: str | None = None,
    status: str | None = None,
    query: str | None = None,
    limit: int = 50,
    offset: int = 0,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> dict[str, Any]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    filters: list[Any] = [Run.owner_id.in_(owner_ids)]
    if script_id:
        filters.append(Run.script_id == script_id)
    if task_id:
        filters.append(Run.task_id == task_id)
    if status:
        filters.append(Run.status == status)
    text = (query or "").strip()
    if text:
        like = f"%{text}%"
        filters.append(
            Run.script_name.ilike(like) | Run.task_name.ilike(like) | Run.summary_text.ilike(like)
        )
    async with db.session() as session:
        total_result = await session.execute(select(func.count()).select_from(Run).where(*filters))
        total = int(total_result.scalar_one())
        result = await session.execute(
            select(Run).where(*filters).order_by(Run.created_at.desc()).limit(limit).offset(offset)
        )
        items = [run_dict(item) for item in result.scalars()]
    return {"items": items, "total": total, "limit": limit, "offset": offset}


async def cancel_run(
    db: Database,
    manager: ExecutorManager,
    run_id: str,
    *,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    now = now_iso()
    async with db.write_lock, db.session() as session:
        run = await session.get(Run, run_id)
        if run is None:
            raise NotFoundError("运行不存在")
        await access.assert_can_write(db, acting, run.owner_id)
        if run.status in TERMINAL_STATUSES:
            raise ConflictError("运行已结束，不能取消", code="run_terminal")
        if run.status == "queued":
            run.status = "cancelled"
            run.finished_at = now
            run.error_type = "cancelled"
            run.error_message = "运行在开始前被取消"
            run.cancel_requested_at = now
        else:
            run.cancel_requested_at = now
        run.actor_id = acting.id
        await session.commit()
        data = run_dict(run)
    manager.request_cancel(run_id)
    manager.wake()
    return data


async def rerun_run(
    db: Database,
    config: Config,
    manager: ExecutorManager,
    run_id: str,
    *,
    confirm_dangerous: bool = False,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    await get_run(db, run_id, actor=acting, for_write=True)
    async with db.session() as session:
        old = await session.get(Run, run_id)
        if old is None:
            raise NotFoundError("运行不存在")
        script = await session.get(Script, old.script_id)
        if script is None or script.owner_id != old.owner_id:
            raise NotFoundError("原脚本不存在")
        task = await session.get(Task, old.task_id) if old.task_id else None
        if task is not None and task.owner_id != old.owner_id:
            raise NotFoundError("原任务不存在")
        params = dict(old.params)
    return await create_run(
        db,
        config,
        manager,
        script=script,
        params=params,
        task=task,
        confirm_dangerous=confirm_dangerous,
        requested_from="web",
        actor=acting,
    )


async def delete_run(
    db: Database, config: Config, run_id: str, *, actor: AuthUser | None = None
) -> None:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        run = await session.get(Run, run_id)
        if run is None:
            raise NotFoundError("运行不存在")
        await access.assert_can_write(db, acting, run.owner_id)
        if run.status not in TERMINAL_STATUSES:
            raise ConflictError("只能删除已结束的运行", code="run_terminal")
        log_dir = config.logs_dir / "runs" / run.id
        await session.delete(run)
        await session.commit()
    await asyncio.to_thread(shutil.rmtree, log_dir, True)


async def param_history(
    db: Database, script: Script, *, actor: AuthUser | None = None
) -> dict[str, Any]:
    if actor is not None:
        await access.assert_can_view(db, actor, script.owner_id)
    async with db.session() as session:
        result = await session.execute(
            select(Run)
            .where(Run.script_id == script.id, Run.owner_id == script.owner_id)
            .order_by(Run.created_at.desc())
            .limit(100)
        )
        runs = list(result.scalars())
    sets: dict[str, dict[str, Any]] = {}
    field_values: dict[str, list[Any]] = {str(p["id"]): [] for p in script.params}
    for run in runs:
        canonical = json.dumps(run.params, sort_keys=True, ensure_ascii=False)
        entry = sets.get(canonical)
        if entry is None:
            sets[canonical] = {
                "params": run.params,
                "last_used_at": run.finished_at or run.created_at,
                "count": 1,
                "last_status": run.status,
            }
        else:
            entry["count"] += 1
        for param in script.params:
            if bool(param.get("multiple")):
                continue
            param_id = str(param["id"])
            value = run.params.get(param_id)
            if value is None or value == "":
                continue
            bucket = field_values[param_id]
            if value not in bucket and len(bucket) < 10:
                bucket.append(value)
    recent_sets = list(sets.values())[:10]
    return {"recent_sets": recent_sets, "fields": field_values}


async def dashboard_data(db: Database, *, actor: AuthUser | None = None) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    owners = await access.readable_owner_ids(db, acting)
    async with db.session() as session:
        scripts = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Script)
                    .where(Script.archived_at.is_(None), Script.owner_id.in_(owners))
                )
            ).scalar_one()
        )
        tasks = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Task)
                    .where(Task.archived_at.is_(None), Task.owner_id.in_(owners))
                )
            ).scalar_one()
        )
        status_rows = await session.execute(
            select(Run.status, func.count()).where(Run.owner_id.in_(owners)).group_by(Run.status)
        )
        counts = {str(status): int(count) for status, count in status_rows.all()}
        recent_result = await session.execute(
            select(Run).where(Run.owner_id.in_(owners)).order_by(Run.created_at.desc()).limit(8)
        )
        recent = [run_dict(item) for item in recent_result.scalars()]
    return {
        "script_count": scripts,
        "task_count": tasks,
        "status_counts": counts,
        "total_runs": sum(counts.values()),
        "recent_runs": recent,
    }
