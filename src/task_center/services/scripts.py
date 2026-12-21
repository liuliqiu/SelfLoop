"""Script CRUD and validation."""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from task_center.errors import ConflictError, NotFoundError, ValidationError
from task_center.parsing import content_hash, validate_definition
from task_center.services.common import ensure_nonempty, script_dict
from task_center.storage.db import Database
from task_center.storage.models import Script, Task, TaskSchedule
from task_center.timeutil import now_iso


def _normalize_cwd(cwd: str, project_root: Path) -> str:
    path = Path(cwd).expanduser()
    if not path.is_absolute():
        path = project_root / path
    path = path.resolve()
    if not path.is_dir():
        raise ValidationError(f"工作目录不存在: {path}", details={"field": "cwd"})
    return str(path)


async def create_script(
    db: Database,
    *,
    name: str,
    description: str,
    executable: str,
    argv_template: list[dict[str, Any]],
    params: list[dict[str, Any]],
    cwd: str,
    timeout_seconds: int,
    source_command: str,
    warnings: list[str],
    project_root: Path,
) -> Script:
    clean_name = ensure_nonempty(name, "脚本名称")
    clean_cwd = _normalize_cwd(cwd, project_root)
    try:
        template, normalized_params = validate_definition(
            executable=executable,
            argv_template=argv_template,
            params=params,
            cwd=clean_cwd,
            timeout_seconds=timeout_seconds,
        )
    except ValueError as exc:
        raise ValidationError(str(exc), code="invalid_script") from exc
    now = now_iso()
    script = Script(
        id=f"s_{secrets.token_hex(16)}",
        name=clean_name,
        description=description.strip(),
        executable=executable.strip(),
        argv_template=template,
        params=normalized_params,
        cwd=clean_cwd,
        timeout_seconds=timeout_seconds,
        source_command=source_command,
        warnings=warnings,
        version=1,
        content_hash=content_hash(
            executable, template, normalized_params, clean_cwd, timeout_seconds
        ),
        created_at=now,
        updated_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(script)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError(f"脚本名称已存在: {clean_name}", details={"field": "name"}) from exc
    return script


async def list_scripts(
    db: Database,
    *,
    include_archived: bool = False,
    query: str | None = None,
) -> list[dict[str, Any]]:
    async with db.session() as session:
        statement = select(Script)
        if not include_archived:
            statement = statement.where(Script.archived_at.is_(None))
        if query:
            like = f"%{query.strip()}%"
            statement = statement.where(
                (Script.name.ilike(like)) | (Script.description.ilike(like))
            )
        statement = statement.order_by(Script.updated_at.desc())
        result = await session.execute(statement)
        return [script_dict(item) for item in result.scalars()]


async def get_script(db: Database, script_id: str) -> Script:
    async with db.session() as session:
        script = await session.get(Script, script_id)
    if script is None:
        raise NotFoundError("脚本不存在", details={"script_id": script_id})
    return script


async def get_script_optional(db: Database, script_id: str) -> Script | None:
    async with db.session() as session:
        return await session.get(Script, script_id)


async def update_script(
    db: Database,
    script_id: str,
    *,
    name: str | None = None,
    description: str | None = None,
    cwd: str | None = None,
    timeout_seconds: int | None = None,
    params: list[dict[str, Any]] | None = None,
    project_root: Path,
) -> Script:
    async with db.write_lock, db.session() as session:
        script = await session.get(Script, script_id)
        if script is None:
            raise NotFoundError("脚本不存在")
        if name is not None:
            script.name = ensure_nonempty(name, "脚本名称")
        if description is not None:
            script.description = description.strip()
        if cwd is not None:
            script.cwd = _normalize_cwd(cwd, project_root)
        if timeout_seconds is not None:
            if timeout_seconds < 0:
                raise ValidationError("超时时间不能为负数")
            script.timeout_seconds = timeout_seconds
        next_params = params if params is not None else script.params
        try:
            template, normalized_params = validate_definition(
                executable=script.executable,
                argv_template=script.argv_template,
                params=next_params,
                cwd=script.cwd,
                timeout_seconds=script.timeout_seconds,
            )
        except ValueError as exc:
            raise ValidationError(str(exc), code="invalid_script") from exc
        script.argv_template = template
        script.params = normalized_params
        script.version += 1
        script.updated_at = now_iso()
        script.content_hash = content_hash(
            script.executable,
            template,
            normalized_params,
            script.cwd,
            script.timeout_seconds,
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError(f"脚本名称已存在: {script.name}") from exc
    return script


async def archive_script(db: Database, script_id: str) -> None:
    now = now_iso()
    async with db.write_lock, db.session() as session:
        script = await session.get(Script, script_id)
        if script is None:
            raise NotFoundError("脚本不存在")
        script.archived_at = now
        script.updated_at = now
        await session.execute(
            update(Task)
            .where(Task.script_id == script_id, Task.archived_at.is_(None))
            .values(archived_at=now, updated_at=now)
        )
        task_ids = select(Task.id).where(Task.script_id == script_id)
        await session.execute(
            update(TaskSchedule)
            .where(TaskSchedule.task_id.in_(task_ids))
            .values(
                enabled=False,
                next_run_at=None,
                last_error="脚本已归档",
                updated_at=now,
            )
        )
        await session.commit()


async def duplicate_script(db: Database, script_id: str) -> Script:
    original = await get_script(db, script_id)
    base_name = f"{original.name} 副本"
    name = base_name
    async with db.session() as session:
        for index in range(2, 12):
            exists = await session.scalar(select(Script.id).where(Script.name == name))
            if not exists:
                break
            name = f"{base_name} {index}"
    now = now_iso()
    copy = Script(
        id=f"s_{secrets.token_hex(16)}",
        name=name,
        description=original.description,
        executable=original.executable,
        argv_template=original.argv_template,
        params=original.params,
        cwd=original.cwd,
        timeout_seconds=original.timeout_seconds,
        source_command=original.source_command,
        warnings=original.warnings,
        version=1,
        content_hash=original.content_hash,
        created_at=now,
        updated_at=now,
    )
    async with db.write_lock, db.session() as session:
        session.add(copy)
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ConflictError("复制脚本失败：名称冲突") from exc
    return copy
