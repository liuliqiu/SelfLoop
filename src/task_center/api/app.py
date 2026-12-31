"""FastAPI application, security middleware, and server-rendered pages."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import urllib.parse
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import Any, cast
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.datastructures import Headers
from starlette.datastructures import UploadFile as StarletteUploadFile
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
from task_center.api.route_utils import iter_effective_routes
from task_center.api.routes import router as api_router
from task_center.api.settings_accounts import create_router as create_settings_accounts_router
from task_center.api.settings_config import create_router as create_settings_config_router
from task_center.api.settings_models import create_router as create_settings_models_router
from task_center.api.settings_nav import create_router as create_settings_nav_router
from task_center.api.state import AppState, uptime
from task_center.api.welcome import create_router as create_welcome_router
from task_center.config import Config
from task_center.errors import AppError, ForbiddenError, NotFoundError, ValidationError
from task_center.executor.manager import ExecutorManager
from task_center.plugin_runtime import (
    PluginActionError,
    PluginNotFoundError,
    PluginRuntime,
)
from task_center.plugins import format_relationship_graph
from task_center.scheduler.manager import SchedulerManager
from task_center.services import (
    access,
    artifacts,
    auth,
    delivery,
    file_center,
    uploads,
)
from task_center.services import (
    requests as request_service,
)
from task_center.services.redaction import (
    redact_text,
    redact_value,
    register_config_secret_envs,
)
from task_center.storage.db import Database
from task_center.storage.models import User
from task_center.weekutil import shift_week

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
STATIC_DIR = WEB_DIR / "static"

PUBLIC_EXACT_PATHS = {"/health", "/login"}
# ``/l/{id}`` link proxy redirects stay anonymous so links embedded in exported
# reports keep resolving; listing/managing links still requires auth.
PUBLIC_PREFIXES = ("/static/", "/l/")

SETTINGS_PLUGINS_HREF = "/settings/plugins"


def _settings_plugin_status_label(record: Any) -> str:
    if record.status == "error":
        return "加载错误"
    if record.loaded:
        return "已启用（已加载）"
    if record.status == "enabled":
        return "已启用（仅元数据）"
    if record.status == "disabled":
        return "已禁用"
    return str(record.status)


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
    return await artifacts.readable_roots(state.database, state.config, actor)


def _attach_openers(
    request: Request, artifact: dict[str, Any], *, kind: str
) -> list[dict[str, str]]:
    """Resolve generic plugin-contributed openers for one artifact entry."""

    runtime = getattr(request.app.state, "plugin_runtime", None)
    if runtime is None:
        return []
    try:
        return list(runtime.artifact_opener_entries(artifact, kind=kind))
    except Exception:  # pragma: no cover - defensive against plugin builders
        logger.warning("解析 artifact opener 失败", exc_info=True)
        return []


def create_app(config: Config) -> FastAPI:
    register_config_secret_envs(config)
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
            logger.info("SelfLoop v%s 启动于 http://%s:%s", __version__, config.host, config.port)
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
        title="SelfLoop",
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
    app.include_router(create_settings_accounts_router(templates))
    app.include_router(create_settings_config_router(templates))
    app.include_router(create_settings_models_router(templates))
    app.include_router(create_settings_nav_router(templates))
    app.include_router(create_welcome_router(templates))
    # Load enabled plugins when the app is constructed so their API routes and
    # other contributions are available to TestClient/ASGI clients immediately.
    plugin_runtime = PluginRuntime(config, app=app)
    app.state.plugin_runtime = plugin_runtime
    try:
        plugin_runtime.load_all()
    except Exception:  # pragma: no cover - plugin loading is already isolated
        logger.warning("插件加载异常（已隔离）", exc_info=True)

    # Only install the kernel fallback dashboard when no plugin registered "/".
    # It is re-created by ``ensure_kernel_dashboard`` when a plugin owning "/"
    # (automation) is hot-disabled at runtime and removed when hot-enabled.
    def ensure_kernel_dashboard() -> None:
        existing = getattr(app.state, "kernel_dashboard_route", None)
        plugin_dashboard = False
        for route in iter_effective_routes(app.router.routes):
            original = getattr(route, "original_route", route)
            if route is existing or original is existing:
                continue
            if getattr(route, "path", None) != "/":
                continue
            if "GET" in (getattr(route, "methods", None) or set()):
                plugin_dashboard = True
                break
        if plugin_dashboard:
            if existing is not None:
                with contextlib.suppress(ValueError):
                    app.router.routes.remove(existing)
                app.state.kernel_dashboard_route = None
            return
        if existing is not None and existing in app.router.routes:
            return

        @app.get("/")
        async def dashboard(request: Request) -> Response:
            return templates.TemplateResponse(request, "home.html", _context(request, "dashboard"))

        app.state.kernel_dashboard_route = app.router.routes[-1]
        # ``@app.get`` marks the router changed; included routers cache
        # effective route contexts by router version, so the next
        # ``effective_route_contexts`` call sees the fresh kernel route.

    app.state.kernel_dashboard_route = None
    app.state.ensure_kernel_dashboard = ensure_kernel_dashboard
    ensure_kernel_dashboard()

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
        if method == "GET" and path == "/" and user is not None:
            from task_center.api.week_card import populate_week_card

            await populate_week_card(request)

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
                "base-uri 'none'; form-action 'self'; worker-src 'self'"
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
        # Issue #47: every error output boundary (HTML page and JSON API)
        # redacts secret-shaped text and configured known secret values.
        message = redact_text(exc.message, config=config)
        details = redact_value(exc.details, config=config)
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {
                    "error": {
                        "code": exc.code,
                        "message": message,
                        "details": details,
                    }
                },
                status_code=exc.status_code,
            )
        safe_error = AppError(
            message,
            code=exc.code,
            status_code=exc.status_code,
            details=details if isinstance(details, dict) else {},
        )
        return templates.TemplateResponse(
            request,
            "error.html",
            _context(request, "error", error=safe_error, status_code=exc.status_code),
            status_code=exc.status_code,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        detail = redact_text(str(exc.detail), config=config)
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"error": {"code": "http_error", "message": detail}},
                status_code=exc.status_code,
            )
        return templates.TemplateResponse(
            request,
            "error.html",
            _context(request, "error", error=detail, status_code=exc.status_code),
            status_code=exc.status_code,
        )

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> Response:
        # Never echo raw exception text (it may contain provider bodies or
        # credentials) into pages or logs without redaction.
        message = redact_text(str(exc), config=config)
        logger.exception("未处理异常: %s", message)
        if request.url.path.startswith("/api/"):
            return JSONResponse(
                {"error": {"code": "internal_error", "message": "服务内部错误"}},
                status_code=500,
            )
        return templates.TemplateResponse(
            request,
            "error.html",
            _context(request, "error", error=message, status_code=500),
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

    @app.get("/settings")
    async def settings_page(request: Request) -> Response:
        actor = get_current_user(request)
        if not actor.is_admin:
            raise ForbiddenError("仅管理员可访问设置", code="admin_required")
        return templates.TemplateResponse(
            request,
            "settings.html",
            _context(request, "settings", active_settings_href="/settings"),
        )

    def _require_admin(request: Request) -> Any:
        actor = get_current_user(request)
        if not actor.is_admin:
            raise ForbiddenError("仅管理员可访问设置", code="admin_required")
        return actor

    def _plugin_runtime_for_settings(request: Request) -> PluginRuntime:
        runtime = getattr(request.app.state, "plugin_runtime", None)
        if runtime is None:
            raise NotFoundError("插件运行时不可用", code="not_found")
        return cast(PluginRuntime, runtime)

    def _settings_plugins_context(
        request: Request,
        *,
        error: str = "",
        warn: str = "",
        notice: str = "",
    ) -> dict[str, Any]:
        runtime = _plugin_runtime_for_settings(request)
        records = runtime.list()
        rows: list[dict[str, Any]] = []
        for record in records:
            data = record.to_dict()
            data["status_label"] = _settings_plugin_status_label(record)
            data["loaded"] = runtime.is_loaded(record.id) or record.loaded
            data["manifest"] = record.manifest.to_dict() if record.manifest is not None else None
            data["relationships"] = runtime.relationships(record.id)
            rows.append(data)
        return {
            "plugin_rows": rows,
            "error": error or request.query_params.get("error", ""),
            "warn": warn or request.query_params.get("warn", ""),
            "notice": notice or request.query_params.get("notice", ""),
        }

    @app.get("/settings/plugins")
    async def settings_plugins_page(request: Request) -> Response:
        _require_admin(request)
        context = _settings_plugins_context(request)
        return templates.TemplateResponse(
            request,
            "settings_plugins.html",
            _context(
                request,
                "settings",
                active_settings_href=SETTINGS_PLUGINS_HREF,
                **context,
            ),
        )

    @app.get("/settings/plugins/{plugin_id}")
    async def settings_plugin_detail_page(request: Request, plugin_id: str) -> Response:
        _require_admin(request)
        runtime = _plugin_runtime_for_settings(request)
        record = runtime.get(plugin_id)
        if record is None or record.manifest is None:
            raise NotFoundError(f"未找到插件: {plugin_id}", code="plugin_not_found")
        data = record.to_dict()
        data["status_label"] = _settings_plugin_status_label(record)
        data["loaded"] = runtime.is_loaded(plugin_id) or record.loaded
        relationships = runtime.relationships(plugin_id)
        return templates.TemplateResponse(
            request,
            "settings_plugin_detail.html",
            _context(
                request,
                "settings",
                active_settings_href=SETTINGS_PLUGINS_HREF,
                plugin=data,
                manifest=record.manifest.to_dict(),
                relationships=relationships,
                relationship_graph=format_relationship_graph(relationships),
                contributions=runtime.contributions(),
            ),
        )

    @app.post("/settings/plugins/{plugin_id}/enable")
    async def settings_plugin_enable(request: Request, plugin_id: str) -> Response:
        _require_admin(request)
        runtime = _plugin_runtime_for_settings(request)
        try:
            record = runtime.enable_plugin(plugin_id)
        except PluginNotFoundError as exc:
            raise NotFoundError(f"未找到插件: {plugin_id}", code="plugin_not_found") from exc
        except PluginActionError as exc:
            return RedirectResponse(
                f"{SETTINGS_PLUGINS_HREF}?error={quote(str(exc))}", status_code=303
            )
        if record.status == "error":
            return RedirectResponse(
                f"{SETTINGS_PLUGINS_HREF}?error={quote(record.error or '插件加载失败')}",
                status_code=303,
            )
        if record.conflict_reason:
            message = (
                f"插件 {plugin_id} 已记录启用，但因 {record.conflict_reason} 声明式让位"
                "（未加载；需先禁用冲突插件）"
            )
            return RedirectResponse(
                f"{SETTINGS_PLUGINS_HREF}?warn={quote(message)}", status_code=303
            )
        return RedirectResponse(
            f"{SETTINGS_PLUGINS_HREF}?notice={quote(f'已启用插件 {plugin_id}')}",
            status_code=303,
        )

    @app.post("/settings/plugins/{plugin_id}/disable")
    async def settings_plugin_disable(request: Request, plugin_id: str) -> Response:
        _require_admin(request)
        runtime = _plugin_runtime_for_settings(request)
        try:
            affected = runtime.disable_plugin(plugin_id)
        except PluginNotFoundError as exc:
            raise NotFoundError(f"未找到插件: {plugin_id}", code="plugin_not_found") from exc
        # A conflict-shadowed plugin (e.g. garmin vs health-review) does not need
        # to persist state; disabling the blocker is enough.
        dependents = [item for item in affected if item != plugin_id]
        if dependents:
            message = f"已禁用插件 {plugin_id}；同时禁用受依赖影响的插件: {', '.join(dependents)}"
            return RedirectResponse(
                f"{SETTINGS_PLUGINS_HREF}?warn={quote(message)}", status_code=303
            )
        return RedirectResponse(
            f"{SETTINGS_PLUGINS_HREF}?notice={quote(f'已禁用插件 {plugin_id}')}",
            status_code=303,
        )

    async def _render_docs(
        request: Request,
        *,
        path: str = "",
        query: str = "",
        uploaded: str | None = None,
        notice: str | None = None,
        page: str = "uploads",
    ) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        _owners, legacy_admin, _paths = await _upload_scope(state, actor)
        data = await asyncio.to_thread(
            uploads.list_entries,
            state.config,
            relative=path,
            owner_id=actor.id,
            legacy_admin_id=legacy_admin,
            query=query,
        )
        folders = await asyncio.to_thread(
            uploads.list_folders,
            state.config,
            owner_id=actor.id,
            legacy_admin_id=legacy_admin,
        )
        crumbs: list[dict[str, str]] = [{"title": "我的文档", "href": "/uploads"}]
        accumulated = ""
        for part in [chunk for chunk in str(data.get("relative") or "").split("/") if chunk]:
            accumulated = f"{accumulated}/{part}" if accumulated else part
            crumbs.append(
                {
                    "title": part,
                    "href": f"/uploads?path={quote(accumulated, safe='/')}",
                }
            )
        parent_href: str | None = None
        if data.get("parent") is not None:
            parent = str(data.get("parent") or "")
            parent_href = f"/uploads?path={quote(parent, safe='/')}" if parent else "/uploads"
        for entry in data.get("entries") or []:
            entry["openers"] = _attach_openers(request, entry, kind=str(entry.get("kind") or ""))
        return templates.TemplateResponse(
            request,
            "uploads.html",
            _context(
                request,
                page,
                data=data,
                folders=folders,
                crumbs=crumbs,
                parent_href=parent_href,
                uploaded=uploaded,
                notice=notice,
                query=query,
                file_center_active_tab="docs",
            ),
        )

    async def _save_upload_form(
        request: Request, *, state: AppState, actor: Any, legacy_admin_id: str, relative_dir: str
    ) -> list[dict[str, Any]]:
        form = await request.form()
        raw_items: list[Any] = []
        for key in ("file", "files"):
            raw_items.extend(form.getlist(key))
        uploads_in = [item for item in raw_items if isinstance(item, StarletteUploadFile)]
        if not uploads_in:
            raise ValidationError("请选择要上传的文件", code="invalid_upload")
        saved: list[dict[str, Any]] = []
        for upload in uploads_in:
            filename = upload.filename or ""
            data = await upload.read(state.config.artifact_upload_max_bytes + 1)
            await upload.close()
            item = await asyncio.to_thread(
                uploads.save_markdown,
                state.config,
                filename=filename,
                data=data,
                owner_id=actor.id,
                legacy_admin_id=legacy_admin_id,
                relative_dir=relative_dir,
            )
            saved.append(item)
        return saved

    def _public_upload_item(item: dict[str, Any]) -> dict[str, Any]:
        return {
            key: item.get(key)
            for key in (
                "name",
                "title",
                "relative",
                "root_id",
                "view_href",
                "download_href",
                "size",
                "mtime",
                "suffix",
                "is_markdown",
                "is_upload",
            )
        }

    @app.get("/uploads")
    async def uploads_page(
        request: Request,
        uploaded: str | None = None,
        path: str = "",
        q: str = "",
        notice: str | None = None,
    ) -> Response:
        return await _render_docs(
            request, path=path, query=q, uploaded=uploaded, notice=notice, page="uploads"
        )

    @app.post("/uploads")
    async def upload_markdown(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        admin = await access.ensure_default_admin(state.database)
        form = await request.form()
        path_value = _form_text(form, "path")
        # Re-parse upload fields from the same cached form via Starlette.
        # (``request.form()`` already parsed both fields and files.)
        raw_items: list[Any] = []
        for key in ("file", "files"):
            raw_items.extend(form.getlist(key))
        uploads_in = [item for item in raw_items if isinstance(item, StarletteUploadFile)]
        if not uploads_in:
            raise ValidationError("请选择要上传的文件", code="invalid_upload")
        saved: list[dict[str, Any]] = []
        for upload in uploads_in:
            filename = upload.filename or ""
            data = await upload.read(state.config.artifact_upload_max_bytes + 1)
            await upload.close()
            item = await asyncio.to_thread(
                uploads.save_markdown,
                state.config,
                filename=filename,
                data=data,
                owner_id=actor.id,
                legacy_admin_id=admin.id,
                relative_dir=path_value,
            )
            saved.append(item)
        last_name = quote(str(saved[-1]["name"]))
        location = f"/uploads?uploaded={last_name}"
        if path_value:
            location += f"&path={quote(path_value, safe='/')}"
        return RedirectResponse(location, status_code=303)

    @app.post("/api/v1/uploads")
    async def api_upload_files(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        admin = await access.ensure_default_admin(state.database)
        form = await request.form()
        path_value = _form_text(form, "path")
        saved = await _save_upload_form(
            request,
            state=state,
            actor=actor,
            legacy_admin_id=admin.id,
            relative_dir=path_value,
        )
        return JSONResponse({"items": [_public_upload_item(item) for item in saved]})

    @app.post("/uploads/folders")
    async def uploads_create_folder(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        admin = await access.ensure_default_admin(state.database)
        form = await request.form()
        path_value = _form_text(form, "path")
        name = _form_text(form, "name")
        await asyncio.to_thread(
            uploads.create_folder,
            state.config,
            relative_dir=path_value,
            name=name,
            owner_id=actor.id,
            legacy_admin_id=admin.id,
        )
        location = f"/uploads?path={quote(path_value, safe='/')}&notice={quote('已创建文件夹')}"
        return RedirectResponse(location, status_code=303)

    @app.post("/uploads/rename")
    async def uploads_rename_entry(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        admin = await access.ensure_default_admin(state.database)
        form = await request.form()
        relative = _form_text(form, "relative")
        new_name = _form_text(form, "name")
        await asyncio.to_thread(
            uploads.rename_entry,
            state.config,
            relative=relative,
            new_name=new_name,
            owner_id=actor.id,
            legacy_admin_id=admin.id,
        )
        parent = "/".join(relative.split("/")[:-1])
        location = f"/uploads?path={quote(parent, safe='/')}&notice={quote('已重命名')}"
        return RedirectResponse(location, status_code=303)

    @app.post("/uploads/move")
    async def uploads_move_entry(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        admin = await access.ensure_default_admin(state.database)
        form = await request.form()
        relative = _form_text(form, "relative")
        target_dir = _form_text(form, "target_dir")
        await asyncio.to_thread(
            uploads.move_entry,
            state.config,
            relative=relative,
            target_dir=target_dir,
            owner_id=actor.id,
            legacy_admin_id=admin.id,
        )
        parent = "/".join(relative.split("/")[:-1])
        location = f"/uploads?path={quote(parent, safe='/')}&notice={quote('已移动')}"
        return RedirectResponse(location, status_code=303)

    @app.post("/uploads/delete")
    async def uploads_delete_entry(request: Request) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        admin = await access.ensure_default_admin(state.database)
        form = await request.form()
        relative = _form_text(form, "relative")
        await asyncio.to_thread(
            uploads.delete_entry,
            state.config,
            relative=relative,
            owner_id=actor.id,
            legacy_admin_id=admin.id,
        )
        parent = "/".join(relative.split("/")[:-1])
        location = f"/uploads?path={quote(parent, safe='/')}&notice={quote('已删除')}"
        return RedirectResponse(location, status_code=303)

    def _decorate_openers(request: Request, entries: list[dict[str, Any]]) -> None:
        for entry in entries:
            entry["openers"] = _attach_openers(request, entry, kind=str(entry.get("kind") or ""))

    @app.get("/artifacts")
    async def artifacts_page(
        request: Request,
        tab: str | None = None,
        root: str | None = None,
        path: str | None = None,
        q: str = "",
        type: str = "all",
        time: str = "all",
        sort: str = "updated-desc",
    ) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        if tab == "docs":
            return await _render_docs(request, path=path or "", query=q, page="artifacts")
        owners, legacy_admin, upload_roots = await _upload_scope(state, actor)
        runtime = getattr(request.app.state, "plugin_runtime", None)
        if tab == "browse" or root is not None or path is not None:
            root_value = root or None
            if root_value is None and path:
                data = await asyncio.to_thread(
                    file_center.build_legacy_browse_view,
                    state.config,
                    runtime=runtime,
                    raw_path=path,
                    query=q,
                    type_filter=type,
                    time_filter=time,
                    sort=sort,
                    upload_roots=upload_roots,
                )
                data["browse_href"] = "/artifacts?tab=browse"
            else:
                data = await asyncio.to_thread(
                    file_center.build_browse_view,
                    state.config,
                    runtime=runtime,
                    root_id=root_value,
                    path=path,
                    query=q,
                    type_filter=type,
                    time_filter=time,
                    sort=sort,
                    upload_roots=upload_roots,
                )
            _decorate_openers(request, data.get("entries") or [])
            return templates.TemplateResponse(
                request,
                "artifacts.html",
                _context(
                    request,
                    "artifacts",
                    data=data,
                    file_center_active_tab="browse",
                ),
            )
        overview = await file_center.recent_view(
            state.config,
            runtime,
            database=state.database,
            actor=actor,
            owner_ids=owners,
            legacy_admin_id=legacy_admin,
            upload_roots=upload_roots,
        )
        return templates.TemplateResponse(
            request,
            "artifacts_recent.html",
            _context(
                request,
                "artifacts",
                overview=overview,
                file_center_active_tab="recent",
            ),
        )

    @app.get("/artifacts/view")
    async def artifact_view_page(
        request: Request,
        path: str,
        root: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        _owners, _legacy, upload_roots = await _upload_scope(state, actor)
        artifact = await asyncio.to_thread(
            artifacts.read_artifact,
            state.config,
            path,
            root_id=root,
            upload_roots=upload_roots,
        )
        openers = _attach_openers(request, artifact, kind="file")
        neighbors = await asyncio.to_thread(
            file_center.preview_neighbors,
            state.config,
            artifact,
            upload_roots=upload_roots,
        )
        return templates.TemplateResponse(
            request,
            "artifact_view.html",
            _context(
                request,
                "artifacts",
                artifact=artifact,
                artifact_openers=openers,
                neighbors=neighbors,
            ),
        )

    @app.get("/artifacts/download")
    async def artifact_download_page(
        request: Request,
        path: str,
        root: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        actor = get_current_user(request)
        _owners, _legacy, upload_roots = await _upload_scope(state, actor)
        info = await asyncio.to_thread(
            artifacts.download_artifact,
            state.config,
            path,
            root_id=root,
            upload_roots=upload_roots,
        )
        return FileResponse(
            info["path"],
            media_type=info["media_type"],
            filename=info["filename"],
        )

    # ------------------------------------------------------------------
    # U4: AI spaces, requests, deliverables and deliveries

    async def _delivery_targets(state: AppState, actor: auth.AuthUser) -> list[dict[str, Any]]:
        """Accounts the human may deliver copies to (own AI spaces + humans)."""
        targets: list[dict[str, Any]] = []
        agents = await request_service.list_agents(state.database, actor=actor)
        for item in agents:
            targets.append({"id": item["id"], "name": item["name"] + "（智能体）"})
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
