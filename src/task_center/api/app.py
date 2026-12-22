"""FastAPI application, security middleware, and server-rendered pages."""

from __future__ import annotations

import asyncio
import logging
import urllib.parse
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartParser

from task_center import __version__
from task_center.ai import build_parent_ai as build_parent_ai
from task_center.api.ai_workflow_routes import router as ai_workflow_router
from task_center.api.collab_routes import router as collab_router
from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.pages import create_templates as _create_templates
from task_center.api.pages import form_text as _form_text
from task_center.api.period_routes import router as period_router
from task_center.api.routes import router as api_router
from task_center.api.state import AppState, uptime
from task_center.config import Config
from task_center.errors import AppError, NotFoundError
from task_center.executor.manager import ExecutorManager
from task_center.plugin_runtime import PluginRuntime
from task_center.scheduler.manager import SchedulerManager
from task_center.services import (
    access,
    artifacts,
    auth,
    delivery,
    links,
    results,
    uploads,
    weekly_visuals,
)
from task_center.services import (
    requests as request_service,
)
from task_center.services.visuals_scenes import MAX_WEEKS, MIN_WEEKS, VisualPlan, VisualSpec
from task_center.storage.db import Database
from task_center.storage.models import User
from task_center.weekutil import shift_week

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
STATIC_DIR = WEB_DIR / "static"

PUBLIC_EXACT_PATHS = {"/health", "/login"}
PUBLIC_PREFIXES = ("/static/",)

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _is_public_path(path: str) -> bool:
    return path in PUBLIC_EXACT_PATHS or path.startswith(PUBLIC_PREFIXES)


def _safe_next_target(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    if any(ord(ch) < 32 for ch in value):
        return "/"
    return value


def _parse_authority(value: str) -> tuple[str, int | None] | None:
    """Parse a Host header into its hostname and explicit port."""
    authority = value.strip()
    if not authority:
        return None
    try:
        parsed = urlsplit(f"//{authority}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname or parsed.username or parsed.password:
        return None
    return hostname.lower(), port


def _request_authority(request: Request, host_header: str) -> tuple[str, int | None] | None:
    """Return the authority the browser used, honoring a trusted proxy."""
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        target = _parse_authority(forwarded.split(",")[0].strip())
        if target is not None:
            host, port = target
            if port is None:
                forwarded_port = request.headers.get("x-forwarded-port", "").split(",")[0].strip()
                if forwarded_port.isdigit():
                    port = int(forwarded_port)
            return host, port
    return _parse_authority(host_header)


def _origin_matches_request(origin: str, host_header: str, request: Request) -> bool:
    """Check Origin against the browser-visible authority.

    ``request.url`` is built from the ASGI server address, which can be
    ``0.0.0.0`` or an internal address behind a reverse proxy.  The Host
    header (or a proxy's X-Forwarded-Host) is what the browser actually
    used and is therefore the right target for a same-origin comparison.

    Browsers also send ``Sec-Fetch-Site: same-origin``, which is set by the
    browser and cannot be spoofed by page JavaScript.  It remains correct
    even when a proxy rewrites Host or strips a non-default port.
    """
    try:
        parsed = urlsplit(origin)
        origin_port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return False
    if request.headers.get("sec-fetch-site", "").strip().lower() == "same-origin":
        return True
    origin_host = parsed.hostname.lower()
    default_port = 443 if parsed.scheme == "https" else 80
    if origin_port is None:
        origin_port = default_port

    target = _request_authority(request, host_header)
    if target is None:
        fallback_host = request.url.hostname
        if not fallback_host:
            return False
        target_host = fallback_host.lower()
        target_port = request.url.port
    else:
        target_host, target_port = target

    # Local tooling may forward between loopback ports (for example a dev
    # proxy); a remote site cannot forge a loopback Origin.
    if origin_host in LOOPBACK_HOSTS and target_host in LOOPBACK_HOSTS:
        return True
    if origin_host != target_host:
        return False
    if target_port is None:
        return origin_port == default_port
    return origin_port == target_port


def _origin_rejected(request: Request, origin: str) -> JSONResponse:
    logger.warning(
        "拒绝 Origin: origin=%r host=%r x-forwarded-host=%r "
        "x-forwarded-proto=%r sec-fetch-site=%r path=%s client=%s",
        origin,
        request.headers.get("host"),
        request.headers.get("x-forwarded-host"),
        request.headers.get("x-forwarded-proto"),
        request.headers.get("sec-fetch-site"),
        request.url.path,
        request.client.host if request.client else "-",
    )
    return JSONResponse(
        {"error": {"code": "origin_invalid", "message": "Origin 不被允许"}},
        status_code=403,
    )


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


async def _form_csrf_token(request: Request) -> str:
    """Read ``_csrf`` from a urlencoded or multipart form without breaking the route."""
    content_type = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in content_type:
        body = await request.body()
        parsed = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"))
        values = parsed.get("_csrf") or []
        return values[0] if values else ""
    if "multipart/form-data" in content_type:
        body = await request.body()

        async def _stream() -> AsyncGenerator[bytes, None]:
            yield body
            yield b""

        parser = MultiPartParser(Headers(request.headers), _stream())
        try:
            form = await parser.parse()
        except Exception:
            return ""
        value = form.get("_csrf")
        return str(value) if value is not None else ""
    return ""


def _cookie_secure(request: Request) -> bool:
    state: AppState = request.app.state.tc
    if state.config.cookie_secure:
        return True
    return request.url.scheme == "https"


def secrets_compare(left: str, right: str) -> bool:
    import hmac

    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def secrets_token() -> str:
    import secrets

    return secrets.token_urlsafe(32)


def _csrf_rejected(request: Request, is_api: bool, templates: Jinja2Templates) -> Response:
    if is_api:
        return JSONResponse(
            {"error": {"code": "csrf_invalid", "message": "CSRF 校验失败"}},
            status_code=403,
        )
    error = AppError("CSRF 校验失败，请刷新页面后重试", code="csrf_invalid", status_code=403)
    return templates.TemplateResponse(
        request,
        "error.html",
        _context(request, "error", error=error, status_code=403),
        status_code=403,
    )


async def _upload_scope(state: AppState, actor: Any) -> tuple[list[str], str, tuple[Path, ...]]:
    owners = await access.readable_owner_ids(state.database, actor)
    admin = await access.ensure_default_admin(state.database)
    paths = uploads.scoped_upload_dirs(state.config, owners, legacy_admin_id=admin.id, create=False)
    return owners, admin.id, tuple(paths)


def _visual_view(
    spec: VisualSpec,
    result: weekly_visuals.RenderResult,
) -> dict[str, Any]:
    return {
        "key": spec.key,
        "title": spec.title,
        "image_url": f"/visuals/image/{spec.image_relpath}" if result.ok else "",
        "cached": result.cached,
        "error": result.error,
    }


async def _visuals_plan(
    state: AppState,
    *,
    weeks_raw: str | None,
    end_raw: str | None,
    actor: Any,
) -> tuple[int, list[str], VisualPlan]:
    weeks_value, weeks_warning = weekly_visuals.normalize_weeks(weeks_raw)
    end, end_warning = weekly_visuals.resolve_end_week(end_raw, state.config)
    points = await weekly_visuals.collect_week_series(
        state.database,
        state.config,
        end=end,
        weeks=weeks_value,
        actor=actor,
    )
    plan = weekly_visuals.build_plan(points)
    warnings = [warning for warning in (weeks_warning, end_warning) if warning]
    return weeks_value, warnings, plan


async def _visuals_page_data(
    state: AppState,
    *,
    weeks_raw: str | None,
    end_raw: str | None,
    force_window: bool,
    actor: Any,
) -> dict[str, Any]:
    weeks_value, warnings, plan = await _visuals_plan(
        state,
        weeks_raw=weeks_raw,
        end_raw=end_raw,
        actor=actor,
    )
    result_by_key = {
        result.spec.key: result
        for result in await weekly_visuals.render_specs(
            state.config, plan.window_specs, force=force_window
        )
    }
    window_views = [
        _visual_view(spec, result_by_key.get(spec.key, weekly_visuals.RenderResult(spec=spec)))
        for spec in plan.window_specs
    ]
    errors = [f"{view['title']}：{view['error']}" for view in window_views if view["error"]]
    weeks = list(plan.weeks)
    week_rows = [weekly_visuals.week_display(week) for week in weeks]
    return {
        "weeks_value": weeks_value,
        "weeks_options": list(range(MIN_WEEKS, MAX_WEEKS + 1)),
        "end_week": plan.window,
        "window_start": weeks[0].start.isoformat(),
        "window_end": weeks[-1].end.isoformat(),
        "week_rows": week_rows,
        "window_views": window_views,
        "window_visuals": {view["key"]: view for view in window_views},
        "warnings": warnings,
        "errors": errors,
    }


def create_app(config: Config) -> FastAPI:
    templates = _create_templates(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        database = await Database.open(config)
        executor = ExecutorManager(database, config)
        scheduler = SchedulerManager(database, config, executor)
        executor.on_run_finished = scheduler.handle_run_finished
        plugin_runtime: PluginRuntime | None = getattr(app.state, "plugin_runtime", None)
        await executor.start()
        try:
            if plugin_runtime is not None:
                plugin_runtime.database = database
                await plugin_runtime.apply_migrations(database)
            if config.scheduler_enabled:
                await scheduler.start()
            else:
                logger.info("调度器未启用（scheduler.enabled=false）")
            app.state.tc = AppState(
                config=config,
                database=database,
                executor=executor,
                started_at=monotonic(),
                plugin_runtime=plugin_runtime,
            )
            logger.info(
                "Task Center v%s 启动于 http://%s:%s", __version__, config.host, config.port
            )
            yield
        finally:
            if plugin_runtime is not None:
                try:
                    plugin_runtime.unload_all()
                except Exception:  # pragma: no cover - defensive
                    logger.warning("卸载插件失败", exc_info=True)
            if config.scheduler_enabled:
                await scheduler.stop()
            await executor.stop()
            await database.close()

    app = FastAPI(
        title="Task Center",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(api_router)
    app.include_router(collab_router)
    app.include_router(period_router)
    app.include_router(ai_workflow_router)
    # Load enabled plugins when the app is constructed so their API routes and
    # other contributions are available to TestClient/ASGI clients immediately.
    plugin_runtime = PluginRuntime(config, app=app)
    app.state.plugin_runtime = plugin_runtime
    try:
        plugin_runtime.load_all()
    except Exception:  # pragma: no cover - plugin loading is already isolated
        logger.warning("插件加载异常（已隔离）", exc_info=True)

    # Only install the kernel fallback dashboard when no plugin registered "/".
    if not any(getattr(route, "path", None) == "/" for route in app.router.routes):

        @app.get("/")
        async def dashboard(request: Request) -> Response:
            return templates.TemplateResponse(request, "home.html", _context(request, "dashboard"))

    # P3B: add the current-week card to "/" when the review plugin is loaded.
    from task_center.api.week_card import install_week_card

    install_week_card(app)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Response:
        host_header = request.headers.get("host", "")
        host = _parse_authority(host_header)
        allowed_hosts = {config.host.lower(), "127.0.0.1", "localhost", "::1"}
        wildcard_bind = config.host.lower() in {"0.0.0.0", "::"}
        if host_header and host is None:
            return JSONResponse(
                {"error": {"code": "invalid_host", "message": "Host 不被允许"}},
                status_code=400,
            )
        if host is not None and host[0] not in allowed_hosts and not wildcard_bind:
            return JSONResponse(
                {"error": {"code": "invalid_host", "message": "Host 不被允许"}},
                status_code=400,
            )
        origin = request.headers.get("origin")
        method = request.method.upper()
        unsafe_method = method in {"POST", "PUT", "PATCH", "DELETE"}
        if origin:
            # A sandboxed/opaque origin must not be able to submit
            # mutating browser requests without an API token.
            if origin.strip().lower() == "null":
                if unsafe_method:
                    return _origin_rejected(request, origin)
            elif not _origin_matches_request(origin, host_header, request):
                return _origin_rejected(request, origin)

        path = request.url.path
        is_api = path.startswith("/api/")
        state_obj = getattr(request.app.state, "tc", None)
        database: Database | None = state_obj.database if state_obj is not None else None
        user: auth.AuthUser | None = None
        csrf_token = ""
        auth_via = ""
        if database is not None:
            authorization = request.headers.get("authorization", "")
            bearer = ""
            if authorization.lower().startswith("bearer "):
                bearer = authorization[7:].strip()
            if bearer:
                user = await auth.resolve_api_token(database, bearer)
                auth_via = "bearer" if user is not None else ""
            else:
                session_token = request.cookies.get(auth.SESSION_COOKIE, "")
                if session_token:
                    resolved = await auth.resolve_session(database, session_token)
                    if resolved is not None:
                        user, csrf_token = resolved
                        auth_via = "session"
        request.state.current_user = user
        request.state.csrf_token = csrf_token
        request.state.auth_via = auth_via

        public = _is_public_path(path)
        if not public and user is None:
            if is_api:
                return JSONResponse(
                    {"error": {"code": "unauthenticated", "message": "请先登录"}},
                    status_code=401,
                )
            full_path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            next_target = quote(full_path)
            return RedirectResponse(f"/login?next={next_target}", status_code=303)

        if unsafe_method and path != "/login":
            if user is None:
                if is_api:
                    return JSONResponse(
                        {"error": {"code": "unauthenticated", "message": "请先登录"}},
                        status_code=401,
                    )
            elif auth_via == "session":
                supplied = request.headers.get(auth.CSRF_HEADER, "").strip()
                if not supplied:
                    supplied = await _form_csrf_token(request)
                if not supplied or not csrf_token or not secrets_compare(supplied, csrf_token):
                    return _csrf_rejected(request, is_api, templates)
            # Bearer-token requests are not cookie-authenticated and need no CSRF token.
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        # WebKit serializes a same-origin form POST's Origin as "null"
        # when the document policy is "no-referrer".  "same-origin" still
        # withholds Referer from cross-origin requests.
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers.setdefault("Cache-Control", "no-store")
        if "text/html" in response.headers.get("content-type", ""):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'"
            )
        return response

    @app.get("/login")
    async def login_page(request: Request, next: str | None = None) -> Response:
        state: AppState = request.app.state.tc
        target = _safe_next_target(next)
        if getattr(request.state, "current_user", None) is not None:
            return RedirectResponse(target, status_code=303)
        csrf = request.cookies.get(auth.CSRF_COOKIE, "") or secrets_token()
        has_users = await auth.has_any_user(state.database)
        response = templates.TemplateResponse(
            request,
            "login.html",
            _context(
                request,
                "login",
                error="",
                next_target=target,
                login_name="",
                csrf_token=csrf,
                has_users=has_users,
            ),
        )
        response.set_cookie(
            auth.CSRF_COOKIE,
            csrf,
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(request),
            path="/",
        )
        return response

    @app.post("/login")
    async def login_submit(request: Request) -> Response:
        state: AppState = request.app.state.tc
        response: Response
        form = await request.form()
        login_name = _form_text(form, "name") or _form_text(form, "username")
        password = _form_text(form, "password")
        next_raw = _form_text(form, "next") or request.query_params.get("next", "")
        target = _safe_next_target(next_raw)
        cookie_csrf = request.cookies.get(auth.CSRF_COOKIE, "")
        supplied = request.headers.get(auth.CSRF_HEADER, "").strip() or _form_text(form, "_csrf")
        if not cookie_csrf or not supplied or not secrets_compare(supplied, cookie_csrf):
            return _csrf_rejected(request, False, templates)
        user = await auth.authenticate_user(state.database, login_name, password)
        if user is None:
            has_users = await auth.has_any_user(state.database)
            response = templates.TemplateResponse(
                request,
                "login.html",
                _context(
                    request,
                    "login",
                    error="用户名或密码错误",
                    next_target=target,
                    login_name=login_name,
                    csrf_token=cookie_csrf,
                    has_users=has_users,
                ),
                status_code=401,
            )
            response.set_cookie(
                auth.CSRF_COOKIE,
                cookie_csrf,
                httponly=True,
                samesite="lax",
                secure=_cookie_secure(request),
                path="/",
            )
            return response
        token, _csrf = await auth.create_session(
            state.database,
            user.id,
            ttl_seconds=state.config.session_ttl_seconds,
            csrf_token=cookie_csrf,
        )
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            auth.SESSION_COOKIE,
            token,
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(request),
            max_age=state.config.session_ttl_seconds,
            path="/",
        )
        return response

    @app.post("/logout")
    async def logout_submit(request: Request) -> Response:
        state: AppState = request.app.state.tc
        token = request.cookies.get(auth.SESSION_COOKIE, "")
        if token:
            await auth.delete_session(state.database, token)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(auth.SESSION_COOKIE, path="/")
        return response

    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {
                    "error": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    }
                },
                status_code=exc.status_code,
            )
        return templates.TemplateResponse(
            request,
            "error.html",
            _context(request, "error", error=exc, status_code=exc.status_code),
            status_code=exc.status_code,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"error": {"code": "http_error", "message": str(exc.detail)}},
                status_code=exc.status_code,
            )
        return templates.TemplateResponse(
            request,
            "error.html",
            _context(request, "error", error=exc, status_code=exc.status_code),
            status_code=exc.status_code,
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> Response:
        logger.exception("未处理异常: %s", exc)
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"error": {"code": "internal_error", "message": "服务内部错误"}},
                status_code=500,
            )
        return templates.TemplateResponse(
            request,
            "error.html",
            _context(request, "error", error=exc, status_code=500),
            status_code=500,
        )

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        state = getattr(request.app.state, "tc", None)
        if state is None:
            return {"status": "starting", "version": __version__}
        return {
            "status": "ok",
            "version": __version__,
            "uptime_seconds": round(uptime(state), 1),
            "running": state.executor.active_count,
        }

    @app.get("/l/{link_id}")
    async def link_redirect(request: Request, link_id: str) -> Response:
        state: AppState = request.app.state.tc
        link = await links.get_link(state.database, link_id, system=True)
        try:
            await links.record_click(state.database, link_id)
        except Exception:
            logger.exception("记录链接点击失败: %s", link_id)
        return RedirectResponse(link.url, status_code=302)

    @app.get("/links")
    async def links_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        data = await links.list_links(state.database, limit=200, actor=get_current_user(request))
        return templates.TemplateResponse(
            request,
            "links.html",
            _context(
                request,
                "links",
                data=data,
                base_url=str(request.base_url).rstrip("/"),
            ),
        )

    @app.get("/results")
    async def results_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        data = await asyncio.to_thread(results.latest_result, state.config)
        return templates.TemplateResponse(
            request, "results.html", _context(request, "results", data=data)
        )

    @app.get("/uploads")
    async def uploads_page(request: Request, uploaded: str | None = None) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        owners, legacy_admin, _paths = await _upload_scope(state, actor)
        items = await asyncio.to_thread(
            uploads.list_uploads,
            state.config,
            owner_ids=owners,
            legacy_admin_id=legacy_admin,
        )
        return templates.TemplateResponse(
            request,
            "uploads.html",
            _context(request, "uploads", items=items, uploaded=uploaded),
        )

    @app.post("/uploads")
    async def upload_markdown(request: Request, file: Annotated[UploadFile, File()]) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        admin = await access.ensure_default_admin(state.database)
        data = await file.read(state.config.artifact_upload_max_bytes + 1)
        filename = file.filename or ""
        await file.close()
        item = await asyncio.to_thread(
            uploads.save_markdown,
            state.config,
            filename=filename,
            data=data,
            owner_id=actor.id,
            legacy_admin_id=admin.id,
        )
        return RedirectResponse(f"/uploads?uploaded={quote(str(item['name']))}", status_code=303)

    @app.get("/artifacts")
    async def artifacts_page(request: Request, path: str | None = None) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        _owners, _legacy, upload_roots = await _upload_scope(state, actor)
        data = await asyncio.to_thread(
            artifacts.list_directory, state.config, path, upload_roots=upload_roots
        )
        return templates.TemplateResponse(
            request, "artifacts.html", _context(request, "artifacts", data=data)
        )

    @app.get("/artifacts/view")
    async def artifact_view_page(request: Request, path: str) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        _owners, _legacy, upload_roots = await _upload_scope(state, actor)
        artifact = await asyncio.to_thread(
            artifacts.read_artifact, state.config, path, upload_roots=upload_roots
        )
        return templates.TemplateResponse(
            request, "artifact_view.html", _context(request, "artifacts", artifact=artifact)
        )

    @app.get("/visuals")
    async def visuals_page(
        request: Request,
        weeks: str | None = None,
        end: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        data = await _visuals_page_data(
            state,
            weeks_raw=weeks,
            end_raw=end,
            force_window=False,
            actor=get_current_user(request),
        )
        return templates.TemplateResponse(
            request, "visuals.html", _context(request, "visuals", **data)
        )

    @app.post("/visuals/refresh")
    async def visuals_refresh(request: Request) -> Response:
        state: AppState = request.app.state.tc
        form = await request.form()
        data = await _visuals_page_data(
            state,
            weeks_raw=_form_text(form, "weeks"),
            end_raw=_form_text(form, "end"),
            force_window=True,
            actor=get_current_user(request),
        )
        target = f"/visuals?weeks={data['weeks_value']}&end={quote(str(data['end_week']))}"
        return RedirectResponse(target, status_code=303)

    @app.get("/visuals/image/{relpath:path}")
    async def visuals_image(request: Request, relpath: str) -> Response:
        state: AppState = request.app.state.tc
        root = state.config.visuals.output_dir.resolve()
        try:
            candidate = (root / relpath).resolve()
        except (OSError, ValueError) as exc:
            raise NotFoundError("图片不存在", code="visual_not_found") from exc
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise NotFoundError("图片不存在", code="visual_not_found") from exc
        if candidate.suffix.lower() != ".png" or not candidate.is_file():
            raise NotFoundError("图片不存在", code="visual_not_found")
        return FileResponse(candidate)

    # ------------------------------------------------------------------
    # U4: AI spaces, requests, deliverables and deliveries

    async def _delivery_targets(state: AppState, actor: auth.AuthUser) -> list[dict[str, Any]]:
        """Accounts the human may deliver copies to (own AI spaces + humans)."""
        targets: list[dict[str, Any]] = []
        agents = await request_service.list_agents(state.database, actor=actor)
        for item in agents:
            targets.append({"id": item["id"], "name": item["name"] + "（AI 空间）"})
        async with state.database.session() as session:
            rows = await session.execute(
                select(User).where(User.type == "human", User.id != actor.id)
            )
            for user in rows.scalars().all():
                targets.append({"id": user.id, "name": user.name + "（人类）"})
        return targets

    @app.get("/agents")
    async def agents_page(request: Request, week: str | None = None) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        agents = await request_service.list_agents(state.database, actor=actor)
        return templates.TemplateResponse(
            request,
            "agents.html",
            _context(
                request,
                "agents",
                agents=agents,
                week=week or "",
                error=request.query_params.get("error", ""),
                created_token="",
            ),
        )

    @app.post("/agents")
    async def agents_create_submit(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        form = await request.form()
        name = _form_text(form, "name")
        token_name = _form_text(form, "token_name").strip()
        try:
            agent = await request_service.create_agent(state.database, actor=actor, name=name)
        except AppError as exc:
            agents = await request_service.list_agents(state.database, actor=actor)
            return templates.TemplateResponse(
                request,
                "agents.html",
                _context(
                    request,
                    "agents",
                    agents=agents,
                    week="",
                    error=exc.message,
                    created_token="",
                ),
                status_code=exc.status_code,
            )
        created_token = ""
        if token_name:
            _record, plaintext = await auth.create_api_token(
                state.database, user=str(agent["id"]), name=token_name
            )
            created_token = plaintext
        if created_token:
            agents = await request_service.list_agents(state.database, actor=actor)
            return templates.TemplateResponse(
                request,
                "agents.html",
                _context(
                    request,
                    "agents",
                    agents=agents,
                    week="",
                    error="",
                    created_token=created_token,
                ),
            )
        return RedirectResponse(f"/agents/{agent['id']}", status_code=303)

    @app.get("/agents/{agent_id}")
    async def agent_detail_page(
        request: Request, agent_id: str, week: str | None = None
    ) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        data = await request_service.agent_overview(
            state.database, state.config, actor=actor, agent_id=agent_id, week=week
        )
        label = str(data["activity"]["week"])
        return templates.TemplateResponse(
            request,
            "agent_detail.html",
            _context(
                request,
                "agents",
                agent=data["agent"],
                activity=data["activity"],
                requests=data["requests"],
                deliverables=data["deliverables"],
                copies=data["copies"],
                prev_week=shift_week(label, -1),
                next_week=shift_week(label, 1),
            ),
        )

    @app.get("/requests")
    async def requests_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        agents = (
            await request_service.list_agents(state.database, actor=actor)
            if actor.type == "human"
            else []
        )
        sent = await request_service.list_requests(state.database, actor=actor, box="sent")
        received = (
            [
                item
                for item in await request_service.list_requests(
                    state.database, actor=actor, box="received"
                )
                if item["from_user_id"] != actor.id
            ]
            if actor.type == "human"
            else []
        )
        return templates.TemplateResponse(
            request,
            "requests.html",
            _context(
                request,
                "requests",
                agents=agents,
                sent=sent,
                received=received,
                form={"target_agent_id": "", "instruction": ""},
                error=request.query_params.get("error", ""),
            ),
        )

    @app.post("/requests")
    async def requests_create_submit(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        form = await request.form()
        target = _form_text(form, "target_agent_id")
        instruction = _form_text(form, "instruction")
        attachments: list[dict[str, Any]] = []
        attachment_text = _form_text(form, "attachment_text")
        if attachment_text.strip():
            attachments.append({"kind": "text", "title": "文本附件", "content": attachment_text})
        attachment_upload = _form_text(form, "attachment_upload").strip()
        if attachment_upload:
            attachments.append(
                {"kind": "upload", "name": attachment_upload, "title": attachment_upload}
            )
        attachment_summary = _form_text(form, "attachment_summary").strip()
        if attachment_summary:
            attachments.append({"kind": "summary", "id": attachment_summary})
        try:
            item = await request_service.create_request(
                state.database,
                state.config,
                actor=actor,
                target_agent_id=target,
                instruction=instruction,
                attachments=attachments,
            )
        except AppError as exc:
            agents = (
                await request_service.list_agents(state.database, actor=actor)
                if actor.type == "human"
                else []
            )
            sent = await request_service.list_requests(state.database, actor=actor, box="sent")
            return templates.TemplateResponse(
                request,
                "requests.html",
                _context(
                    request,
                    "requests",
                    agents=agents,
                    sent=sent,
                    received=[],
                    form={"target_agent_id": target, "instruction": instruction},
                    error=exc.message,
                ),
                status_code=exc.status_code,
            )
        return RedirectResponse(f"/requests/{item['id']}", status_code=303)

    @app.get("/requests/{request_id}")
    async def request_detail_page(request: Request, request_id: str) -> Response:
        state: AppState = request.app.state.tc
        item = await request_service.get_request(
            state.database, request_id, actor=get_current_user(request)
        )
        return templates.TemplateResponse(
            request,
            "request_detail.html",
            _context(request, "requests", item=item),
        )

    @app.get("/deliveries")
    async def deliveries_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        copies = await delivery.list_copies(state.database, actor)
        received = await delivery.list_deliveries(state.database, actor, box="received")
        sent = await delivery.list_deliveries(state.database, actor, box="sent")
        return templates.TemplateResponse(
            request,
            "deliveries.html",
            _context(request, "deliveries", copies=copies, received=received, sent=sent),
        )

    @app.get("/deliveries/{delivery_id}")
    async def delivery_detail_page(request: Request, delivery_id: str) -> Response:
        state: AppState = request.app.state.tc
        item = await delivery.get_delivery(
            state.database, delivery_id, actor=get_current_user(request)
        )
        return templates.TemplateResponse(
            request,
            "delivery_detail.html",
            _context(request, "deliveries", delivery=item),
        )

    @app.get("/deliveries/copy/{copy_id}")
    async def copy_detail_page(request: Request, copy_id: str, error_message: str = "") -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        copy = await delivery.get_copy(state.database, copy_id, actor=actor)
        can_edit = actor.type == "human" and copy.owner_id == actor.id
        targets = await _delivery_targets(state, actor) if can_edit else []
        return templates.TemplateResponse(
            request,
            "copy_detail.html",
            _context(
                request,
                "deliveries",
                copy=delivery.copy_dict(copy),
                can_edit=can_edit,
                targets=targets,
                error=error_message,
            ),
        )

    @app.post("/deliveries/copy/{copy_id}/edit")
    async def copy_edit_submit(request: Request, copy_id: str) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        form = await request.form()
        try:
            await delivery.update_copy(
                state.database,
                copy_id,
                actor=actor,
                title=_form_text(form, "title"),
                body=_form_text(form, "body"),
            )
        except AppError as exc:
            return RedirectResponse(
                f"/deliveries/copy/{copy_id}?error_message={quote(exc.message)}", status_code=303
            )
        return RedirectResponse(f"/deliveries/copy/{copy_id}", status_code=303)

    @app.post("/deliveries/copy/{copy_id}/redeliver")
    async def copy_redeliver_submit(request: Request, copy_id: str) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        form = await request.form()
        target = _form_text(form, "target_owner").strip()
        try:
            copy = await delivery.get_copy(state.database, copy_id, actor=actor)
            await delivery.deliver(
                state.database,
                actor=actor,
                source_owner=copy.owner_id,
                target_owner=target,
                source_ref={
                    "table": "delivery_copies",
                    "id": copy.id,
                    "owner_id": copy.owner_id,
                    "origin": copy.origin,
                },
                kind=copy.kind,
                title=copy.title,
                body=copy.body,
                data={**dict(copy.data), "source_copy_id": copy.id},
            )
        except AppError as exc:
            return RedirectResponse(
                f"/deliveries/copy/{copy_id}?error_message={quote(exc.message)}", status_code=303
            )
        return RedirectResponse("/deliveries", status_code=303)

    return app
