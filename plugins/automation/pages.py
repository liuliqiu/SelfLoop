"""Automation server-rendered pages (scripts / tasks / runs / dashboard)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context, form_text
from task_center.api.state import AppState
from task_center.errors import ValidationError
from task_center.parsing import dangerous_warnings
from task_center.services import runs, schedules, scripts, tasks
from task_center.services.common import script_dict, validate_task_params


def _state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def _params_from_form(form: Any, script: Any) -> list[dict[str, Any]]:
    params: list[dict[str, Any]] = []
    for old in script.params:
        prefix = f"param__{old['id']}__"
        param = dict(old)
        param["key"] = form_text(form, prefix + "key", str(old["key"])).strip()
        param["label"] = form_text(form, prefix + "label", str(old["label"])).strip()
        param["type"] = form_text(form, prefix + "type", str(old["type"]))
        param["required"] = form.get(prefix + "required") == "on"
        param["multiple"] = form.get(prefix + "multiple") == "on"
        param["path_kind"] = form_text(form, prefix + "path_kind", str(old.get("path_kind", "any")))
        param["must_exist"] = form.get(prefix + "must_exist") == "on"
        param["require_parent"] = form.get(prefix + "require_parent") == "on"
        param["description"] = form_text(
            form, prefix + "description", str(old.get("description", ""))
        )
        choices_raw = form_text(form, prefix + "choices", "")
        choices = [item.strip() for item in choices_raw.split(",") if item.strip()]
        param["choices"] = choices if param["type"] == "select" else None
        default_raw = form_text(form, prefix + "default", "")
        if param["type"] == "boolean":
            param["default"] = default_raw in {"on", "true", "1"}
        elif param["multiple"]:
            try:
                parsed = json.loads(default_raw) if default_raw.strip() else []
            except json.JSONDecodeError:
                parsed = [line.strip() for line in default_raw.splitlines() if line.strip()]
            param["default"] = parsed if isinstance(parsed, list) else [parsed]
        elif param["type"] == "number":
            try:
                param["default"] = float(default_raw) if default_raw.strip() else None
            except ValueError as exc:
                raise ValidationError(f"参数 {param['key']} 的默认值必须是数字") from exc
        else:
            param["default"] = default_raw if default_raw != "" else None
        params.append(param)
    return params


def _initial_params(
    script: Any, task: Any = None, override: dict[str, Any] | None = None
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for param in script.params:
        default = param.get("default")
        values[str(param["id"])] = [] if default is None and param.get("multiple") else default
    if task is not None:
        values.update(dict(task.params))
    if override:
        values.update(override)
    return values


def _run_form_data(
    *,
    mode: str,
    script: Any,
    task: Any = None,
    initial: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "mode": mode,
        "script": script_dict(script),
        "task": {
            "id": task.id,
            "name": task.name,
            "description": task.description,
        }
        if task is not None
        else None,
        "initial_params": initial if initial is not None else _initial_params(script, task),
        "history": history or {"recent_sets": [], "fields": {}},
        "dangerous": dangerous_warnings(script.executable, script.argv_template),
    }


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/")
    async def dashboard(request: Request) -> Response:
        state = _state(request)
        data = await runs.dashboard_data(state.database, actor=get_current_user(request))
        return templates.TemplateResponse(
            request, "dashboard.html", _context(request, "dashboard", data=data)
        )

    @router.get("/scripts")
    async def scripts_page(
        request: Request, q: str | None = None, include_archived: bool = False
    ) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        items = await scripts.list_scripts(
            state.database, include_archived=include_archived, query=q, actor=actor
        )
        return templates.TemplateResponse(
            request,
            "scripts.html",
            _context(
                request,
                "scripts",
                scripts=items,
                query=q or "",
                include_archived=include_archived,
            ),
        )

    @router.get("/scripts/import")
    async def import_page(request: Request) -> Response:
        state = _state(request)
        return templates.TemplateResponse(
            request,
            "import.html",
            _context(
                request,
                "import",
                default_cwd=str(Path.home()),
                default_timeout=state.config.default_timeout,
            ),
        )

    @router.get("/scripts/{script_id}")
    async def script_detail(request: Request, script_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        script = await scripts.get_script(state.database, script_id, actor=actor)
        history = await runs.param_history(state.database, script, actor=actor)
        script_runs = await runs.list_runs(
            state.database, script_id=script_id, limit=10, actor=actor
        )
        script_tasks = await tasks.list_tasks(
            state.database, include_archived=True, script_id=script_id, actor=actor
        )
        return templates.TemplateResponse(
            request,
            "script_detail.html",
            _context(
                request,
                "scripts",
                script=script,
                history=history,
                runs=script_runs["items"],
                tasks=script_tasks,
            ),
        )

    @router.get("/scripts/{script_id}/edit")
    async def script_edit_page(request: Request, script_id: str) -> Response:
        state = _state(request)
        script = await scripts.get_script(
            state.database, script_id, actor=get_current_user(request), for_write=True
        )
        return templates.TemplateResponse(
            request, "script_edit.html", _context(request, "scripts", script=script)
        )

    @router.post("/scripts/{script_id}/edit")
    async def script_edit_submit(request: Request, script_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        script = await scripts.get_script(state.database, script_id, actor=actor, for_write=True)
        form = await request.form()
        try:
            timeout_seconds = int(form_text(form, "timeout_seconds", str(script.timeout_seconds)))
        except ValueError as exc:
            raise ValidationError("超时时间必须是整数") from exc
        params = _params_from_form(form, script)
        await scripts.update_script(
            state.database,
            script_id,
            name=form_text(form, "name", script.name),
            description=form_text(form, "description", script.description),
            cwd=form_text(form, "cwd", script.cwd),
            timeout_seconds=timeout_seconds,
            params=params,
            project_root=state.config.project_root,
            actor=actor,
        )
        return RedirectResponse(f"/scripts/{script_id}", status_code=303)

    @router.post("/scripts/{script_id}/archive")
    async def script_archive_submit(request: Request, script_id: str) -> Response:
        state = _state(request)
        await scripts.archive_script(state.database, script_id, actor=get_current_user(request))
        return RedirectResponse("/scripts", status_code=303)

    @router.post("/scripts/{script_id}/duplicate")
    async def script_duplicate_submit(request: Request, script_id: str) -> Response:
        state = _state(request)
        copy = await scripts.duplicate_script(
            state.database, script_id, actor=get_current_user(request)
        )
        return RedirectResponse(f"/scripts/{copy.id}", status_code=303)

    @router.get("/scripts/{script_id}/run")
    async def script_run_page(request: Request, script_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        script = await scripts.get_script(state.database, script_id, actor=actor, for_write=True)
        history = await runs.param_history(state.database, script, actor=actor)
        data = _run_form_data(mode="run", script=script, history=history)
        return templates.TemplateResponse(
            request, "run_form.html", _context(request, "scripts", script=script, run_data=data)
        )

    @router.get("/tasks")
    async def tasks_page(request: Request, include_archived: bool = False) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        items = await tasks.list_tasks(
            state.database, include_archived=include_archived, actor=actor
        )
        schedule_map = await schedules.list_schedules(
            state.database, state.config.timezone, actor=actor
        )
        return templates.TemplateResponse(
            request,
            "tasks.html",
            _context(
                request,
                "tasks",
                tasks=items,
                schedules=schedule_map,
                include_archived=include_archived,
            ),
        )

    @router.get("/tasks/new")
    async def task_new_page(request: Request, script_id: str | None = None) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        if script_id is None:
            items = await scripts.list_scripts(state.database, actor=actor)
            return templates.TemplateResponse(
                request, "task_choose.html", _context(request, "tasks", scripts=items)
            )
        script = await scripts.get_script(state.database, script_id, actor=actor, for_write=True)
        history = await runs.param_history(state.database, script, actor=actor)
        data = _run_form_data(mode="save_task", script=script, history=history)
        return templates.TemplateResponse(
            request, "run_form.html", _context(request, "tasks", script=script, run_data=data)
        )

    @router.get("/tasks/{task_id}")
    async def task_detail(request: Request, task_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        task, script = await tasks.get_task(state.database, task_id, actor=actor)
        task_runs = await runs.list_runs(state.database, task_id=task_id, limit=10, actor=actor)
        valid, errors = validate_task_params(task, script)
        schedule = await schedules.get_schedule(
            state.database, task_id, state.config.timezone, actor=actor
        )
        return templates.TemplateResponse(
            request,
            "task_detail.html",
            _context(
                request,
                "tasks",
                task=task,
                script=script,
                runs=task_runs["items"],
                valid=valid,
                errors=errors,
                schedule=schedule,
                schedule_warnings=dangerous_warnings(script.executable, script.argv_template),
            ),
        )

    @router.get("/tasks/{task_id}/edit")
    async def task_edit_page(request: Request, task_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        task, script = await tasks.get_task(state.database, task_id, actor=actor, for_write=True)
        history = await runs.param_history(state.database, script, actor=actor)
        data = _run_form_data(
            mode="edit_task",
            script=script,
            task=task,
            initial=_initial_params(script, task),
            history=history,
        )
        return templates.TemplateResponse(
            request,
            "run_form.html",
            _context(request, "tasks", script=script, run_data=data, task=task),
        )

    @router.post("/tasks/{task_id}/archive")
    async def task_archive_submit(request: Request, task_id: str) -> Response:
        state = _state(request)
        await tasks.archive_task(state.database, task_id, actor=get_current_user(request))
        return RedirectResponse("/tasks", status_code=303)

    @router.post("/tasks/{task_id}/duplicate")
    async def task_duplicate_submit(request: Request, task_id: str) -> Response:
        state = _state(request)
        copy = await tasks.duplicate_task(state.database, task_id, actor=get_current_user(request))
        return RedirectResponse(f"/tasks/{copy['id']}", status_code=303)

    @router.post("/tasks/{task_id}/schedule")
    async def task_schedule_submit(request: Request, task_id: str) -> Response:
        state = _state(request)
        form = await request.form()
        await schedules.upsert_schedule(
            state.database,
            state.config,
            task_id,
            actor=get_current_user(request),
            cron=form_text(form, "cron", ""),
            enabled=form.get("enabled") == "on",
            allow_dangerous=form.get("allow_dangerous") == "on",
            success_policy=form_text(form, "success_policy", "").strip() or None,
        )
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)

    @router.post("/tasks/{task_id}/schedule/delete")
    async def task_schedule_delete(request: Request, task_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        await tasks.get_task(state.database, task_id, actor=actor, for_write=True)
        await schedules.delete_schedule(state.database, task_id, actor=actor)
        return RedirectResponse(f"/tasks/{task_id}", status_code=303)

    @router.get("/tasks/{task_id}/run")
    async def task_run_page(request: Request, task_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        task, script = await tasks.get_task(state.database, task_id, actor=actor, for_write=True)
        history = await runs.param_history(state.database, script, actor=actor)
        data = _run_form_data(
            mode="run_task",
            script=script,
            task=task,
            initial=_initial_params(script, task),
            history=history,
        )
        return templates.TemplateResponse(
            request,
            "run_form.html",
            _context(request, "tasks", script=script, task=task, run_data=data),
        )

    @router.get("/runs")
    async def runs_page(
        request: Request,
        script_id: str | None = None,
        task_id: str | None = None,
        status: str | None = None,
        offset: int = 0,
    ) -> Response:
        state = _state(request)
        page = await runs.list_runs(
            state.database,
            actor=get_current_user(request),
            script_id=script_id,
            task_id=task_id,
            status=status,
            limit=50,
            offset=max(0, offset),
        )
        return templates.TemplateResponse(
            request,
            "runs.html",
            _context(
                request,
                "runs",
                runs=page["items"],
                total=page["total"],
                offset=page["offset"],
                limit=page["limit"],
                script_id=script_id or "",
                task_id=task_id or "",
                status=status or "",
            ),
        )

    @router.get("/runs/{run_id}")
    async def run_detail(request: Request, run_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        run = await runs.get_run(state.database, run_id, actor=actor)
        script = await scripts.get_script_optional(state.database, run.script_id, actor=actor)
        return templates.TemplateResponse(
            request,
            "run_detail.html",
            _context(request, "runs", run=run, script=script),
        )

    @router.get("/runs/{run_id}/rerun")
    async def rerun_page(request: Request, run_id: str) -> Response:
        state = _state(request)
        actor = get_current_user(request)
        run = await runs.get_run(state.database, run_id, actor=actor, for_write=True)
        script = await scripts.get_script(
            state.database, run.script_id, actor=actor, for_write=True
        )
        history = await runs.param_history(state.database, script, actor=actor)
        data = _run_form_data(
            mode="run",
            script=script,
            initial=dict(run.params),
            history=history,
        )
        return templates.TemplateResponse(
            request, "run_form.html", _context(request, "runs", script=script, run_data=data)
        )

    return router


__all__ = ["create_router"]
