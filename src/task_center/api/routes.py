"""JSON API routes (mounted at /api/v1)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import PlainTextResponse

from task_center.api.deps import get_current_user
from task_center.api.schemas import (
    LinkCreate,
    MkdirRequest,
    ParseRequest,
    PreviewRequest,
    RerunRequest,
    RunCreate,
    ScriptCreate,
    ScriptUpdate,
    TaskCreate,
    TaskScheduleRequest,
    TaskUpdate,
)
from task_center.api.state import AppState
from task_center.errors import AppError, HelpIntrospectionError, NotFoundError
from task_center.parsing import ParseError
from task_center.services import commands, fs, links, runs, schedules, scripts, tasks
from task_center.services.common import run_dict, script_dict, task_dict

router = APIRouter(prefix="/api/v1")


def state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


@router.post("/commands/parse")
async def parse(request: Request, payload: ParseRequest) -> dict[str, object]:
    app = state(request)
    cwd = Path.home()
    if payload.cwd:
        cwd = Path(payload.cwd).expanduser()
        if not cwd.is_absolute():
            cwd = app.config.project_root / cwd
        try:
            cwd = cwd.resolve()
        except (OSError, ValueError) as exc:
            raise AppError(f"工作目录无效: {cwd}", code="invalid_cwd", status_code=400) from exc
        if not cwd.is_dir():
            raise AppError(f"工作目录不存在: {cwd}", code="invalid_cwd", status_code=400)
    try:
        parsed = commands.parse_with_fallback(payload.command, cwd, app.config.project_root)
        if payload.introspect:
            try:
                parsed = await commands.introspect_help(app.config, payload.command, parsed, cwd)
            except HelpIntrospectionError as exc:
                warnings = parsed.setdefault("warnings", [])
                if isinstance(warnings, list):
                    warnings.append(str(exc))
        return parsed
    except ParseError as exc:
        raise AppError(str(exc), code="invalid_command", status_code=400) from exc


@router.get("/scripts")
async def list_scripts(
    request: Request,
    q: str | None = None,
    include_archived: bool = False,
) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    items = await scripts.list_scripts(
        app.database, include_archived=include_archived, query=q, actor=actor
    )
    return {"items": items, "total": len(items)}


@router.post("/scripts", status_code=201)
async def create_script(request: Request, payload: ScriptCreate) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    script = await scripts.create_script(
        app.database,
        name=payload.name,
        description=payload.description,
        executable=payload.executable,
        argv_template=payload.argv_template,
        params=payload.params,
        cwd=payload.cwd,
        timeout_seconds=payload.timeout_seconds,
        source_command=payload.source_command,
        warnings=payload.warnings,
        project_root=app.config.project_root,
        actor=actor,
    )
    return script_dict(script)


@router.get("/scripts/{script_id}")
async def get_script(request: Request, script_id: str) -> dict[str, object]:
    app = state(request)
    script = await scripts.get_script(app.database, script_id, actor=get_current_user(request))
    return script_dict(script)


@router.patch("/scripts/{script_id}")
async def update_script(
    request: Request, script_id: str, payload: ScriptUpdate
) -> dict[str, object]:
    app = state(request)
    script = await scripts.update_script(
        app.database,
        script_id,
        actor=get_current_user(request),
        name=payload.name,
        description=payload.description,
        cwd=payload.cwd,
        timeout_seconds=payload.timeout_seconds,
        params=payload.params,
        project_root=app.config.project_root,
    )
    return script_dict(script)


@router.post("/scripts/{script_id}/archive")
async def archive_script(request: Request, script_id: str) -> dict[str, object]:
    app = state(request)
    await scripts.archive_script(app.database, script_id, actor=get_current_user(request))
    return {"ok": True}


@router.post("/scripts/{script_id}/duplicate", status_code=201)
async def duplicate_script(request: Request, script_id: str) -> dict[str, object]:
    app = state(request)
    script = await scripts.duplicate_script(
        app.database, script_id, actor=get_current_user(request)
    )
    return script_dict(script)


@router.get("/scripts/{script_id}/param-history")
async def param_history(request: Request, script_id: str) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    script = await scripts.get_script(app.database, script_id, actor=actor)
    return await runs.param_history(app.database, script, actor=actor)


@router.post("/scripts/{script_id}/preview")
async def preview_script(
    request: Request, script_id: str, payload: PreviewRequest
) -> dict[str, object]:
    app = state(request)
    script = await scripts.get_script(app.database, script_id, actor=get_current_user(request))
    return await runs.preview_run(app.config, script, payload.params)


@router.post("/scripts/{script_id}/runs", status_code=202)
async def create_script_run(
    request: Request, script_id: str, payload: RunCreate
) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    script = await scripts.get_script(app.database, script_id, actor=actor, for_write=True)
    save_task = payload.save_as_task
    return await runs.create_run(
        app.database,
        app.config,
        app.executor,
        script=script,
        params=payload.params,
        save_as_task_name=save_task.name if save_task else None,
        save_as_task_description=save_task.description if save_task else "",
        confirm_dangerous=payload.confirm_dangerous,
        actor=actor,
    )


@router.get("/tasks")
async def list_tasks(request: Request, include_archived: bool = False) -> dict[str, object]:
    app = state(request)
    items = await tasks.list_tasks(
        app.database, include_archived=include_archived, actor=get_current_user(request)
    )
    return {"items": items, "total": len(items)}


@router.post("/tasks", status_code=201)
async def create_task(request: Request, payload: TaskCreate) -> dict[str, object]:
    app = state(request)
    return await tasks.create_task(
        app.database,
        app.config,
        actor=get_current_user(request),
        name=payload.name,
        description=payload.description,
        script_id=payload.script_id,
        params=payload.params,
    )


@router.get("/tasks/{task_id}")
async def get_task(request: Request, task_id: str) -> dict[str, object]:
    app = state(request)
    task, script = await tasks.get_task(app.database, task_id, actor=get_current_user(request))
    return task_dict(task, script)


@router.patch("/tasks/{task_id}")
async def update_task(request: Request, task_id: str, payload: TaskUpdate) -> dict[str, object]:
    app = state(request)
    return await tasks.update_task(
        app.database,
        app.config,
        task_id,
        actor=get_current_user(request),
        name=payload.name,
        description=payload.description,
        params=payload.params,
    )


@router.get("/tasks/{task_id}/schedule")
async def get_task_schedule(request: Request, task_id: str) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    await tasks.get_task(app.database, task_id, actor=actor)
    return {
        "schedule": await schedules.get_schedule(
            app.database, task_id, app.config.timezone, actor=actor
        )
    }


@router.put("/tasks/{task_id}/schedule")
async def put_task_schedule(
    request: Request, task_id: str, payload: TaskScheduleRequest
) -> dict[str, object]:
    app = state(request)
    return await schedules.upsert_schedule(
        app.database,
        app.config,
        task_id,
        actor=get_current_user(request),
        cron=payload.cron,
        enabled=payload.enabled,
        allow_dangerous=payload.allow_dangerous,
        success_policy=payload.success_policy,
    )


@router.delete("/tasks/{task_id}/schedule")
async def delete_task_schedule(request: Request, task_id: str) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    await tasks.get_task(app.database, task_id, actor=actor, for_write=True)
    await schedules.delete_schedule(app.database, task_id, actor=actor)
    return {"ok": True}


@router.post("/tasks/{task_id}/archive")
async def archive_task(request: Request, task_id: str) -> dict[str, object]:
    app = state(request)
    await tasks.archive_task(app.database, task_id, actor=get_current_user(request))
    return {"ok": True}


@router.post("/tasks/{task_id}/duplicate", status_code=201)
async def duplicate_task(request: Request, task_id: str) -> dict[str, object]:
    app = state(request)
    return await tasks.duplicate_task(app.database, task_id, actor=get_current_user(request))


@router.post("/tasks/{task_id}/runs", status_code=202)
async def create_task_run(request: Request, task_id: str, payload: RunCreate) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    task, script = await tasks.get_task(app.database, task_id, actor=actor, for_write=True)
    return await runs.create_run(
        app.database,
        app.config,
        app.executor,
        script=script,
        params=payload.params,
        task=task,
        confirm_dangerous=payload.confirm_dangerous,
        actor=actor,
    )


@router.get("/runs")
async def list_runs(
    request: Request,
    script_id: str | None = None,
    task_id: str | None = None,
    status: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, object]:
    app = state(request)
    return await runs.list_runs(
        app.database,
        actor=get_current_user(request),
        script_id=script_id,
        task_id=task_id,
        status=status,
        limit=limit,
        offset=offset,
    )


@router.get("/runs/{run_id}")
async def get_run(request: Request, run_id: str) -> dict[str, object]:
    app = state(request)
    run = await runs.get_run(app.database, run_id, actor=get_current_user(request))
    return run_dict(run, include_definition=True)


@router.post("/runs/{run_id}/cancel")
async def cancel_run(request: Request, run_id: str) -> dict[str, object]:
    app = state(request)
    return await runs.cancel_run(
        app.database, app.executor, run_id, actor=get_current_user(request)
    )


@router.post("/runs/{run_id}/rerun", status_code=202)
async def rerun(request: Request, run_id: str, payload: RerunRequest) -> dict[str, object]:
    app = state(request)
    return await runs.rerun_run(
        app.database,
        app.config,
        app.executor,
        run_id,
        confirm_dangerous=payload.confirm_dangerous,
        actor=get_current_user(request),
    )


@router.delete("/runs/{run_id}")
async def delete_run(request: Request, run_id: str) -> dict[str, object]:
    app = state(request)
    await runs.delete_run(app.database, app.config, run_id, actor=get_current_user(request))
    return {"ok": True}


@router.get("/runs/{run_id}/logs")
async def get_logs(
    request: Request,
    run_id: str,
    stream: str = Query("stdout", pattern="^(stdout|stderr)$"),
    tail_bytes: int = Query(262144, ge=1, le=2 * 1024 * 1024),
    download: bool = False,
) -> Response:
    app = state(request)
    run = await runs.get_run(app.database, run_id, actor=get_current_user(request))
    path_text = run.stdout_path if stream == "stdout" else run.stderr_path
    if not path_text:
        raise NotFoundError("日志不存在", code="log_not_found")
    path = Path(path_text)
    if not path.is_file():
        raise NotFoundError("日志文件不存在", code="log_not_found")
    size = path.stat().st_size
    if download:
        content = await asyncio.to_thread(path.read_bytes)
        return Response(
            content=content,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{run_id}-{stream}.log"'},
        )
    content = await asyncio.to_thread(read_tail, path, tail_bytes)
    truncated = size > len(content)
    return PlainTextResponse(
        content.decode("utf-8", errors="replace"),
        headers={
            "X-Log-Bytes": str(size),
            "X-Log-Truncated": "true" if truncated else "false",
            "X-Log-Encoding": "utf-8",
        },
    )


def read_tail(path: Path, limit: int) -> bytes:
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > limit:
            handle.seek(size - limit)
        return handle.read()


@router.get("/fs/roots")
async def fs_roots(request: Request) -> dict[str, object]:
    app = state(request)
    return {"roots": fs.roots(app.config)}


@router.get("/fs/list")
async def fs_list(
    request: Request,
    path: str | None = None,
    limit: int = Query(500, ge=1, le=2000),
    offset: int = Query(0, ge=0),
    show_hidden: bool = False,
) -> dict[str, object]:
    app = state(request)
    return fs.list_directory(
        app.config,
        raw_path=path,
        limit=limit,
        offset=offset,
        show_hidden=show_hidden,
    )


@router.post("/fs/mkdir")
async def fs_mkdir(request: Request, payload: MkdirRequest) -> dict[str, object]:
    app = state(request)
    return fs.make_directory(app.config, payload.path)


@router.post("/links", status_code=201)
async def create_link(
    request: Request, payload: LinkCreate, response: Response
) -> dict[str, object]:
    app = state(request)
    actor = get_current_user(request)
    item, created = await links.ensure_link(
        app.database,
        url=payload.url,
        title=payload.title,
        source=payload.source,
        actor=actor,
    )
    response.status_code = 201 if created else 200
    return {
        **item,
        "proxy_url": str(request.base_url).rstrip("/") + str(item["proxy_path"]),
        "deduplicated": not created,
    }


@router.get("/links")
async def list_links(
    request: Request,
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    source: str | None = None,
) -> dict[str, object]:
    app = state(request)
    page = await links.list_links(
        app.database,
        limit=limit,
        offset=offset,
        source=source,
        actor=get_current_user(request),
    )
    base = str(request.base_url).rstrip("/")
    for item in page["items"]:
        item["proxy_url"] = base + str(item["proxy_path"])
    return page
