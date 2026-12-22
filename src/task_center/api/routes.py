"""JSON API routes (mounted at /api/v1)."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Query, Request, Response

from task_center import ai_gateway
from task_center.api.deps import get_current_user
from task_center.api.schemas import LinkCreate, MkdirRequest, ParseRequest
from task_center.api.state import AppState
from task_center.errors import AppError, HelpIntrospectionError
from task_center.parsing import ParseError
from task_center.services import commands, fs, links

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


@router.get("/ai/status")
async def ai_status(request: Request) -> dict[str, object]:
    """AI Gateway status for the authenticated actor (read-only)."""

    app = state(request)
    get_current_user(request)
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


@router.get("/ai/profiles")
async def ai_profiles(request: Request) -> dict[str, object]:
    """List configured AI profiles (no secrets; key availability only)."""

    app = state(request)
    get_current_user(request)
    gateway = ai_gateway.AIGateway(app.config)
    return gateway.status()
