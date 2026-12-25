"""Task CRUD (a task is a script plus saved parameter values), owner-scoped."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from task_center.config import Config
from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.parsing import validate_param_values
from task_center.services import access
from task_center.services.auth import AuthUser
from task_center.services.common import ensure_nonempty, task_dict
from task_center.storage.db import Database
from task_center.storage.models import Run, Script, Task, TaskSchedule
from task_center.timeutil import now_iso


async def create_task(
    db: Database,
    config: Config,
    *,
    name: str,
    description: str,
    script_id: str,
    params: dict[str, Any],
    actor: AuthUser | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    target_owner = owner_id or acting.id
    clean_name = ensure_nonempty(name, "任务名称")
    async with db.write_lock, db.session() as session:
        script = await session.get(Script, script_id)
        if script is None or script.owner_id != target_owner:
            raise NotFoundError("脚本不存在", details={"script_id": script_id})
        if script.archived_at:
            raise ConflictError("脚本已归档，不能创建任务", code="script_archived")
        try:
            normalized = validate_param_values(
                script.params,
                params,
                cwd=script.cwd,
                allowed_roots=config.allowed_roots,
            )
        except ValueError as exc:
            raise ValidationError(str(exc), details={"script_id": script_id}) from exc
        now = now_iso()
        task = Task(
            id=f"t_{secrets.token_hex(16)}",
            owner_id=target_owner,
            actor_id=acting.id,
            name=clean_name,
            description=description.strip(),
            script_id=script_id,
            params=normalized,
            created_at=now,
            updated_at=now,
        )
        session.add(task)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError(f"任务名称已存在: {clean_name}") from exc
        return task_dict(task, script)


async def list_tasks(
    db: Database,
    *,
    include_archived: bool = False,
    script_id: str | None = None,
    query: str | None = None,
    actor: AuthUser | None = None,
    owner_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    if owner_ids is None:
        acting = await access.resolve_actor(db, actor)
        owner_ids = await access.readable_owner_ids(db, acting)
    async with db.session() as session:
        statement = (
            select(Task, Script)
            .join(Script, Task.script_id == Script.id)
            .where(Task.owner_id.in_(owner_ids), Script.owner_id == Task.owner_id)
            .order_by(Task.updated_at.desc())
        )
        if not include_archived:
            statement = statement.where(Task.archived_at.is_(None))
        if script_id:
            statement = statement.where(Task.script_id == script_id)
        text = (query or "").strip()
        if text:
            like = f"%{text}%"
            statement = statement.where(
                Task.name.ilike(like) | Task.description.ilike(like) | Script.name.ilike(like)
            )
        result = await session.execute(statement)
        rows = list(result.all())
        latest: dict[str, tuple[str, str]] = {}
        task_ids = [task.id for task, _script in rows]
        if task_ids:
            run_rows = await session.execute(
                select(Run.task_id, Run.status, Run.finished_at, Run.created_at)
                .where(Run.task_id.in_(task_ids), Run.owner_id.in_(owner_ids))
                .order_by(Run.created_at.desc())
            )
            for task_id, status, finished_at, created_at in run_rows.all():
                if task_id is not None and task_id not in latest:
                    latest[str(task_id)] = (str(status), str(finished_at or created_at or ""))
        items: list[dict[str, Any]] = []
        for task, script in rows:
            data = task_dict(task, script)
            info = latest.get(task.id)
            data["last_run_status"] = info[0] if info else None
            if info and info[1] and not data.get("last_run_at"):
                data["last_run_at"] = info[1]
            items.append(data)
        return items


async def get_task(
    db: Database, task_id: str, *, actor: AuthUser | None = None, for_write: bool = False
) -> tuple[Task, Script]:
    acting = await access.resolve_actor(db, actor)
    async with db.session() as session:
        task = await session.get(Task, task_id)
        if task is None:
            raise NotFoundError("任务不存在", details={"task_id": task_id})
        script = await session.get(Script, task.script_id)
        if script is None or script.owner_id != task.owner_id:
            raise NotFoundError("任务关联的脚本不存在")
    if for_write:
        await access.assert_can_write(db, acting, task.owner_id)
    else:
        await access.assert_can_view(db, acting, task.owner_id)
    return task, script


async def get_task_optional(
    db: Database, task_id: str, *, actor: AuthUser | None = None
) -> tuple[Task, Script] | None:
    if actor is not None:
        try:
            return await get_task(db, task_id, actor=actor)
        except NotFoundError:
            return None
    async with db.session() as session:
        task = await session.get(Task, task_id)
        if task is None:
            return None
        script = await session.get(Script, task.script_id)
        if script is None:
            return None
    return task, script


async def update_task(
    db: Database,
    config: Config,
    task_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    params: dict[str, Any] | None = None,
    actor: AuthUser | None = None,
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        task = await session.get(Task, task_id)
        if task is None:
            raise NotFoundError("任务不存在")
        await access.assert_can_write(db, acting, task.owner_id)
        script = await session.get(Script, task.script_id)
        if script is None or script.owner_id != task.owner_id:
            raise NotFoundError("任务关联的脚本不存在")
        if name is not None:
            task.name = ensure_nonempty(name, "任务名称")
        if description is not None:
            task.description = description.strip()
        if params is not None:
            try:
                task.params = validate_param_values(
                    script.params,
                    params,
                    cwd=script.cwd,
                    allowed_roots=config.allowed_roots,
                )
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        task.actor_id = acting.id
        task.updated_at = now_iso()
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError(f"任务名称已存在: {task.name}") from exc
        return task_dict(task, script)


async def archive_task(db: Database, task_id: str, *, actor: AuthUser | None = None) -> None:
    acting = await access.resolve_actor(db, actor)
    async with db.write_lock, db.session() as session:
        task = await session.get(Task, task_id)
        if task is None:
            raise NotFoundError("任务不存在")
        await access.assert_can_write(db, acting, task.owner_id)
        now = now_iso()
        task.archived_at = now
        task.actor_id = acting.id
        task.updated_at = now
        await session.execute(
            update(TaskSchedule)
            .where(TaskSchedule.task_id == task_id, TaskSchedule.owner_id == task.owner_id)
            .values(
                enabled=False,
                next_run_at=None,
                last_error="任务已归档",
                updated_at=now,
            )
        )
        await session.commit()


async def duplicate_task(
    db: Database, task_id: str, *, actor: AuthUser | None = None
) -> dict[str, Any]:
    acting = await access.resolve_actor(db, actor)
    task, script = await get_task(db, task_id, actor=acting, for_write=True)
    base_name = f"{task.name} 副本"
    name = base_name
    async with db.session() as session:
        for index in range(2, 12):
            exists = await session.scalar(
                select(Task.id).where(Task.owner_id == task.owner_id, Task.name == name)
            )
            if not exists:
                break
            name = f"{base_name} {index}"
    now = now_iso()
    copy = Task(
        id=f"t_{secrets.token_hex(16)}",
        owner_id=task.owner_id,
        actor_id=acting.id,
        name=name,
        description=task.description,
        script_id=task.script_id,
        params=task.params,
        created_at=now,
        updated_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(copy)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError("复制任务失败：名称冲突") from exc
    return task_dict(copy, script)


def cwd_path(script: Script) -> Path:
    return Path(script.cwd)
