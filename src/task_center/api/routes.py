"""JSON API routes (mounted at /api/v1)."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Query, Request

from task_center import ai_gateway
from task_center.api.deps import get_current_user
from task_center.api.schemas import MkdirRequest, ParseRequest
from task_center.api.state import AppState
from task_center.errors import AppError, HelpIntrospectionError
from task_center.parsing import ParseError
from task_center.services import commands, fs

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


@router.get("/ai/status")
async def ai_status(request: Request) -> dict[str, object]:
    """AI Gateway status for the authenticated actor (read-only)."""

    app = state(request)
    get_current_user(request)
    injected = getattr(app, "ai_gateway", None)
    if injected is not None:
        return dict(injected.status())
    return await ai_gateway.ai_status(app.database, config=app.config)


@router.get("/ai/invocations")
async def ai_invocations(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    status: str | None = None,
) -> dict[str, object]:
    """List AI invocation audit rows for the current owner."""

    app = state(request)
    actor = get_current_user(request)
    rows = await ai_gateway.list_ai_invocations(
        app.database, actor=actor, limit=limit, status=status
    )
    return {"items": rows}


@router.get("/ai/tool-invocations")
async def ai_tool_invocations(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    status: str | None = None,
    invocation_id: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, object]:
    """List persistent AI tool-call audit rows for the current owner."""

    from task_center.services import ai_tool_audit

    app = state(request)
    actor = get_current_user(request)
    rows = await ai_tool_audit.list_tool_invocations(
        app.database,
        actor=actor,
        limit=limit,
        status=status,
        invocation_id=invocation_id,
        conversation_id=conversation_id,
    )
    return {"items": rows}


@router.get("/ai/usage")
async def ai_usage(
    request: Request,
    month: str | None = None,
) -> dict[str, object]:
    """Owner-scoped AI usage/cost aggregation for ``month=YYYY-MM``."""

    from task_center.services import ai_usage as ai_usage_service

    app = state(request)
    actor = get_current_user(request)
    return await ai_usage_service.ai_usage(
        app.database, actor=actor, month=month, config=app.config
    )


@router.delete("/ai/invocations")
async def ai_invocations_delete(
    request: Request,
    invocation_id: str | None = None,
) -> dict[str, object]:
    """Delete AI invocation audit rows for the current owner (all or one)."""

    app = state(request)
    actor = get_current_user(request)
    deleted = await ai_gateway.delete_ai_invocations(
        app.database, actor=actor, invocation_id=invocation_id
    )
    return {"deleted": deleted}


@router.get("/ai/audit")
async def ai_audit(
    request: Request,
    limit: int = Query(50, ge=1, le=500),
    tool_limit: int = Query(100, ge=1, le=500),
) -> dict[str, object]:
    """Combined owner-scoped AI audit: model invocations + tool call rows."""

    from task_center.services import ai_tool_audit

    app = state(request)
    actor = get_current_user(request)
    invocations = await ai_gateway.list_ai_invocations(app.database, actor=actor, limit=limit)
    tool_rows = await ai_tool_audit.list_tool_invocations(
        app.database, actor=actor, limit=tool_limit
    )
    return {
        "invocations": invocations,
        "tool_invocations": tool_rows,
        "items": invocations,
    }


@router.get("/ai/profiles")
async def ai_profiles(request: Request) -> dict[str, object]:
    """List configured AI profiles (no secrets; key availability only)."""

    app = state(request)
    get_current_user(request)
    injected = getattr(app, "ai_gateway", None)
    if injected is not None:
        return dict(injected.status())
    gateway = ai_gateway.AIGateway(app.config)
    return gateway.status()


@router.get("/nav")
async def nav_palette(request: Request) -> dict[str, object]:
    """Command palette entries visible for the current user (issue #16)."""

    from task_center.navigation import build_palette_items

    app = state(request)
    actor = get_current_user(request)
    return {"items": build_palette_items(app, actor)}
