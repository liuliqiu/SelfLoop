"""Thin generic visuals plugin pages: ``/visuals``, ``/visuals/render``, image files.

This plugin only knows about generic JSON -> image rendering
(``task_center.services.visual_render``).  Weekly-metrics visualization lives
in the separate ``weekly-visuals`` consumer plugin, which contributes
``/visuals/weekly`` and the legacy ``/visuals/refresh`` route.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.pages import build_context, form_text
from task_center.api.state import AppState
from task_center.errors import NotFoundError
from task_center.services import visual_render

_MEDIA_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def _effective_config(state: AppState, plugin_config: Mapping[str, Any]) -> Any:
    return visual_render.effective_visuals_config(state.config, plugin_config)


def _wants_json(request: Request, form: Any | None = None) -> bool:
    if form is not None and form_text(form, "format").strip().lower() == "json":
        return True
    if request.query_params.get("format", "").strip().lower() == "json":
        return True
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept


def _page_data(
    request: Request,
    state: AppState,
    plugin_config: Mapping[str, Any],
    *,
    document_text: str = "",
    source: str = "",
    engine: str = "",
    result: visual_render.RenderResult | None = None,
    error: str = "",
) -> dict[str, Any]:
    effective = _effective_config(state, plugin_config)
    configured_engine = effective.visuals.engine
    selected_engine = (engine or configured_engine or visual_render.DEFAULT_ENGINE).strip()
    if selected_engine not in visual_render.ENGINES:
        selected_engine = visual_render.DEFAULT_ENGINE
    return {
        "engine": selected_engine,
        "engines": list(visual_render.ENGINES),
        "configured_engine": configured_engine,
        "document_text": document_text,
        "source": source,
        "sources": visual_render.list_source_documents(state.config.data_dir),
        "renders": visual_render.list_render_files(effective),
        "result": result,
        "error": error,
        "sample_json": visual_render.sample_json(),
        "max_kb": visual_render.MAX_DOCUMENT_BYTES // 1024,
        "weekly_enabled": "weekly-visuals" in _loaded_plugins(request),
        "notice": request.query_params.get("notice", ""),
    }


def _loaded_plugins(request: Request) -> set[str]:
    runtime = getattr(request.app.state, "plugin_runtime", None)
    if runtime is None:
        return set()
    try:
        return {str(record.id) for record in runtime.list() if getattr(record, "loaded", False)}
    except Exception:  # pragma: no cover - defensive
        return set()


def create_router(
    templates: Jinja2Templates,
    plugin_config: Mapping[str, Any] | None = None,
) -> APIRouter:
    router = APIRouter()
    config_snapshot: dict[str, Any] = dict(plugin_config or {})

    @router.get("/visuals")
    async def visuals_page(
        request: Request,
        doc: str | None = None,
        engine: str | None = None,
        sample: str | None = None,
    ) -> Response:
        state: AppState = request.app.state.tc
        document_text = ""
        source = ""
        error = ""
        if doc:
            try:
                document_text = visual_render.read_source_document(state.config.data_dir, doc)
                source = doc
            except visual_render.VisualRenderError as exc:
                error = str(exc)
        elif sample:
            document_text = visual_render.sample_json()
        data = _page_data(
            request,
            state,
            config_snapshot,
            document_text=document_text,
            source=source,
            engine=engine or "",
            error=error,
        )
        return templates.TemplateResponse(
            request, "visuals_generic.html", _context(request, "visuals", **data)
        )

    @router.post("/visuals/render")
    async def visuals_render(request: Request) -> Response:
        state: AppState = request.app.state.tc
        content_type = request.headers.get("content-type", "")
        form: Any = None
        document_text = ""
        source = ""
        engine = ""
        uploaded_name = ""
        if "application/json" in content_type and "multipart" not in content_type:
            raw_body = await request.body()
            payload: Any = None
            if raw_body.strip():
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    payload = None
                if not isinstance(payload, dict):
                    result = visual_render.RenderResult(
                        engine=visual_render.DEFAULT_ENGINE,
                        error='JSON 请求体解析失败（需要 {"document": {...}, "engine": "svg"}）',
                    )
                    return JSONResponse(result.to_dict(), status_code=422)
                engine = str(payload.get("engine") or "")
                if "document" in payload and isinstance(payload["document"], (dict, str)):
                    document = payload["document"]
                else:
                    document = {k: v for k, v in payload.items() if k != "engine"}
                effective = _effective_config(state, config_snapshot)
                result = await visual_render.render_generic_async(
                    document,
                    engine or effective.visuals.engine,
                    config=effective,
                )
                return JSONResponse(result.to_dict(), status_code=200 if result.ok else 422)

        form = await request.form()
        engine = form_text(form, "engine").strip()
        source = form_text(form, "source").strip()
        document_text = form_text(form, "document")
        upload = form.get("file")
        document: Any = None
        if upload is not None and hasattr(upload, "read"):
            filename = str(getattr(upload, "filename", "") or "")
            uploaded_name = filename
            if filename:
                raw = await upload.read()
                if raw:
                    if len(raw) > visual_render.MAX_DOCUMENT_BYTES:
                        document = raw
                    else:
                        try:
                            document = raw.decode("utf-8")
                        except UnicodeDecodeError:
                            document = raw
                    document_text = document if isinstance(document, str) else ""
        if document is None and document_text.strip():
            document = document_text
        if document is None and source:
            try:
                document = visual_render.read_source_document(state.config.data_dir, source)
                document_text = document
            except visual_render.VisualRenderError as exc:
                result = visual_render.RenderResult(engine=engine, error=str(exc))
                if _wants_json(request, form):
                    return JSONResponse(result.to_dict(), status_code=422)
                data = _page_data(
                    request,
                    state,
                    config_snapshot,
                    engine=engine,
                    source=source,
                    error=str(exc),
                )
                return templates.TemplateResponse(
                    request,
                    "visuals_generic.html",
                    _context(request, "visuals", **data),
                    status_code=422,
                )
        if document is None:
            result = visual_render.RenderResult(
                engine=engine or visual_render.DEFAULT_ENGINE,
                error="请粘贴 JSON 文档、上传 .json 文件或选择一个已有文档。",
            )
        else:
            effective = _effective_config(state, config_snapshot)
            chosen_engine = engine or effective.visuals.engine
            result = await visual_render.render_generic_async(
                document,
                chosen_engine,
                config=effective,
            )
        if _wants_json(request, form):
            return JSONResponse(result.to_dict(), status_code=200 if result.ok else 422)
        if result.ok:
            data = _page_data(
                request,
                state,
                config_snapshot,
                document_text=document_text,
                source=source or uploaded_name,
                engine=result.engine,
                result=result,
            )
            return templates.TemplateResponse(
                request,
                "visuals_generic.html",
                _context(request, "visuals", **data),
            )
        data = _page_data(
            request,
            state,
            config_snapshot,
            document_text=document_text,
            source=source or uploaded_name,
            engine=result.engine,
            result=result,
            error=result.error,
        )
        return templates.TemplateResponse(
            request,
            "visuals_generic.html",
            _context(request, "visuals", **data),
            status_code=422,
        )

    @router.get("/visuals/image/{relpath:path}")
    async def visuals_image(request: Request, relpath: str) -> Response:
        state: AppState = request.app.state.tc
        effective = _effective_config(state, config_snapshot)
        root = effective.visuals.output_dir.resolve()
        try:
            candidate = (root / relpath).resolve()
        except (OSError, ValueError) as exc:
            raise NotFoundError("图片不存在", code="visual_not_found") from exc
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise NotFoundError("图片不存在", code="visual_not_found") from exc
        suffix = candidate.suffix.lower()
        if (
            suffix not in visual_render.IMAGE_SUFFIXES
            or any(part.startswith(".") for part in candidate.relative_to(root).parts)
            or not candidate.is_file()
        ):
            raise NotFoundError("图片不存在", code="visual_not_found")
        media_type = _MEDIA_TYPES.get(suffix)
        headers = {"Content-Disposition": f'inline; filename="{candidate.name}"'}
        if suffix == ".svg":
            headers["Content-Security-Policy"] = (
                "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
            )
        return FileResponse(candidate, media_type=media_type, headers=headers)

    return router
