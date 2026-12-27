"""Reader plugin routes (pages + JSON endpoints + bundled PDF.js assets).

Routes contributed by the plugin (mounted only while ``reader`` is enabled):

* ``GET /reader?path=...`` - reader page (document area + notes/Q&A panel);
* ``GET /reader/file?path=...`` - current artifact bytes for PDF.js;
* ``GET /reader/static/{asset_path}`` - bundled local PDF.js assets + reader JS/CSS;
* ``GET /reader/api/document?path=...`` - document metadata, blocks, notes, Q&A;
* ``POST /reader/notes`` - create an owner-scoped note (explicit action only);
* ``POST /reader/notes/{note_id}/delete`` - delete an owned note;
* ``POST /reader/qa`` - contextual Q&A via kernel ``AIGateway`` (no auto-save).

Every route reuses the kernel file-center access scope via
:mod:`task_center.services.artifacts` (``readable_roots`` +
``read_artifact_bytes``), so forged paths or other users' files are rejected
exactly like ``/artifacts``.  Uploaded files are never modified.
"""

from __future__ import annotations

import asyncio
import importlib.util
import mimetypes
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.ai_gateway import AIGateway, parse_json_content
from task_center.api.deps import get_current_user
from task_center.api.pages import TEMPLATES_DIR, build_context, register_filters
from task_center.errors import AppError, ValidationError
from task_center.services import artifacts

READER_SUFFIXES = (".pdf", ".md", ".markdown", ".html", ".htm")
MARKDOWN_SUFFIXES = {".md", ".markdown"}
HTML_SUFFIXES = {".html", ".htm"}
PDF_SUFFIXES = {".pdf"}
PLUGIN_DIR = Path(__file__).resolve().parent
READER_TEMPLATES_DIR = PLUGIN_DIR / "templates"
READER_STATIC_DIR = PLUGIN_DIR / "static"
MAX_QUESTION_CHARS = 2000
MAX_NOTE_CHARS = 5000
MAX_SCOPE_CHARS = 6000
MAX_QUOTE_CHARS = 2000

_STATIC_MEDIA_TYPES = {
    ".mjs": "text/javascript; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".bcmap": "application/octet-stream",
    ".ttf": "font/ttf",
    ".pfb": "application/octet-stream",
    ".otf": "font/otf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
}
_ALLOWED_STATIC_SUFFIXES = set(_STATIC_MEDIA_TYPES) | {"license", ""}

_AI_STATE_LABELS = {
    "ready": "就绪",
    "disabled": "已关闭",
    "unconfigured": "未配置模型",
    "missing_key": "缺少 API Key",
}


def _load_renderers() -> Any:
    path = PLUGIN_DIR / "renderers.py"
    module_name = f"task_center_plugin_reader_renderers_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 reader renderers: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _load_store() -> Any:
    path = PLUGIN_DIR / "store.py"
    module_name = f"task_center_plugin_reader_store_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 reader store: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


RENDERERS = _load_renderers()
STORE = _load_store()


def _templates(config: Any) -> Jinja2Templates:
    templates = Jinja2Templates(directory=[str(READER_TEMPLATES_DIR), str(TEMPLATES_DIR)])
    register_filters(templates, config)
    return templates


def _state(request: Request) -> Any:
    return request.app.state.tc


def _gateway(state: Any) -> AIGateway:
    injected = getattr(state, "ai_gateway", None)
    if injected is not None:
        return injected  # type: ignore[no-any-return]
    return AIGateway(state.config.ai, db=state.database)


def _ai_status(gateway: AIGateway) -> dict[str, Any]:
    try:
        return dict(gateway.status())
    except Exception:  # pragma: no cover - defensive
        return {"enabled": False, "state": "unconfigured"}


def _ai_unavailable_message(ai_state: str) -> str:
    if ai_state == "disabled":
        return "AI 已关闭（ai.enabled=false），无法回答问题。可在设置 → 模型或配置中开启后再试。"
    if ai_state == "missing_key":
        return "AI 缺少 API Key（环境变量未设置），暂时无法回答问题。请联系管理员配置。"
    return "AI 尚未配置模型，暂时无法回答问题。请管理员在 设置 → 模型 中配置。"


async def _authorize(
    request: Request, raw_path: str | None, *, root_id: str | None = None
) -> tuple[Any, Any, dict[str, Any]]:
    state = _state(request)
    actor = get_current_user(request)
    if not raw_path or not str(raw_path).strip():
        raise ValidationError("缺少 path 参数", code="invalid_artifact_path")
    _owners, _legacy, upload_roots = await artifacts.readable_roots(
        state.database, state.config, actor
    )
    info = await asyncio.to_thread(
        artifacts.read_artifact_bytes,
        state.config,
        raw_path,
        root_id=root_id,
        upload_roots=upload_roots,
        suffixes=set(READER_SUFFIXES),
    )
    return state, actor, info


def _public_record(record: dict[str, Any], relative: str) -> dict[str, Any]:
    """Hide the absolute filesystem path from reader API/JS payloads."""

    cleaned = dict(record)
    if "path" in cleaned:
        cleaned["path"] = relative
    return cleaned


def _document_kind(suffix: str) -> str:
    if suffix in MARKDOWN_SUFFIXES:
        return "markdown"
    if suffix in HTML_SUFFIXES:
        return "html"
    if suffix in PDF_SUFFIXES:
        return "pdf"
    raise ValidationError("阅读插件不支持该文件类型", code="unsupported_artifact")


def _safe_block_meta(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(block.get("id") or ""),
            "index": int(block.get("index") or 0),
            "type": str(block.get("type") or "paragraph"),
            "heading": str(block.get("heading") or ""),
            "heading_path": list(block.get("heading_path") or []),
            "page": block.get("page"),
            "quote_excerpt": str(block.get("quote_excerpt") or ""),
            "height": int(block.get("height") or 0),
        }
        for block in blocks
    ]


async def _build_document(state: Any, actor: Any, info: dict[str, Any]) -> dict[str, Any]:
    suffix = str(info.get("suffix") or "").lower()
    kind = _document_kind(suffix)
    version_hash = str(info.get("version_hash") or "")
    blocks: list[dict[str, Any]] = []
    if kind == "markdown":
        text = bytes(info.get("data") or b"").decode("utf-8", errors="replace")
        rendered = RENDERERS.render_markdown_blocks(text, version_hash=version_hash)
        blocks = list(rendered.get("blocks") or [])
    elif kind == "html":
        text = bytes(info.get("data") or b"").decode("utf-8", errors="replace")
        rendered = RENDERERS.sanitize_html_blocks(text, version_hash=version_hash)
        blocks = list(rendered.get("blocks") or [])
    await STORE.ensure_schema(state.database)
    await STORE.record_document(
        state.database,
        owner_id=actor.id,
        path=str(info["path"]),
        version_hash=version_hash,
        kind=kind,
        title=str(info.get("name") or ""),
        blocks=blocks,
    )
    return {
        "kind": kind,
        "version_hash": version_hash,
        "blocks": blocks,
        "meta_blocks": _safe_block_meta(blocks),
    }


def _json_error(exc: AppError) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": exc.message, "code": exc.code},
        status_code=exc.status_code,
    )


async def _payload(request: Request) -> dict[str, Any]:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception as exc:
            raise ValidationError("请求体不是合法 JSON", code="invalid_payload") from exc
        if not isinstance(data, dict):
            raise ValidationError("请求体必须是对象", code="invalid_payload")
        return {str(key): value for key, value in data.items()}
    form = await request.form()
    return {str(key): form.get(key) for key in form}


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def create_router(app_config: Any) -> APIRouter:
    templates = _templates(app_config)
    router = APIRouter()

    @router.get("/reader")
    async def reader_page(
        request: Request,
        root: str | None = None,
        path: str | None = None,
    ) -> Response:
        state, actor, info = await _authorize(request, path, root_id=root)
        document = await _build_document(state, actor, info)
        doc_path = str(info["path"])
        relative = str(info.get("relative") or "")
        root_id = str(info.get("root_id") or "")
        version_hash = document["version_hash"]
        notes = [
            _public_record(note, relative)
            for note in await STORE.list_notes(
                state.database, owner_id=actor.id, path=doc_path, version_hash=version_hash
            )
        ]
        version_rows = await STORE.version_summary(state.database, owner_id=actor.id, path=doc_path)
        old_versions: list[dict[str, Any]] = []
        for row in version_rows:
            if row["version_hash"] == version_hash:
                continue
            old_notes = await STORE.list_notes(
                state.database,
                owner_id=actor.id,
                path=doc_path,
                version_hash=row["version_hash"],
            )
            old_versions.append(
                {
                    "version_hash": row["version_hash"],
                    "short_hash": row["version_hash"][:12],
                    "note_count": row["note_count"],
                    "notes": [_public_record(note, relative) for note in old_notes],
                }
            )
        messages = [
            _public_record(message, relative)
            for message in await STORE.list_messages(
                state.database, owner_id=actor.id, path=doc_path, version_hash=version_hash
            )
        ]
        status = _ai_status(_gateway(state))
        ai_state_value = str(status.get("state") or "unconfigured")
        parent_relative = info.get("parent")
        back_href = (
            artifacts.artifact_url("browse", root_id, str(parent_relative or ""))
            if parent_relative is not None
            else "/artifacts"
        )
        page_state = {
            "root": root_id,
            "path": relative,
            "name": info.get("name") or "",
            "extension": str(info.get("suffix") or "").lstrip("."),
            "kind": document["kind"],
            "version_hash": version_hash,
            "size": info.get("size"),
            "parent": parent_relative or "",
            "blocks": document["meta_blocks"],
            "ai_state": ai_state_value,
            "max_question_chars": MAX_QUESTION_CHARS,
            "max_note_chars": MAX_NOTE_CHARS,
            "max_quote_chars": MAX_QUOTE_CHARS,
        }
        context = build_context(
            request,
            "artifacts",
            artifact=info,
            document=document,
            notes=notes,
            old_versions=old_versions,
            messages=messages,
            ai_status=status,
            ai_state_value=ai_state_value,
            ai_state_label=_AI_STATE_LABELS.get(ai_state_value, ai_state_value),
            back_href=back_href,
            page_state=page_state,
        )
        return templates.TemplateResponse(request, "reader.html", context)

    @router.get("/reader/file")
    async def reader_file(
        request: Request,
        root: str | None = None,
        path: str | None = None,
    ) -> Response:
        _state_obj, _actor, info = await _authorize(request, path, root_id=root)
        headers = {
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(str(info['name']))}",
            "Cache-Control": "no-store",
        }
        return Response(
            content=bytes(info.get("data") or b""),
            media_type="application/pdf"
            if str(info.get("suffix")) in PDF_SUFFIXES
            else "application/octet-stream",
            headers=headers,
        )

    @router.get("/reader/static/{asset_path:path}")
    async def reader_static(asset_path: str) -> Response:
        base = READER_STATIC_DIR.resolve()
        candidate = (base / asset_path).resolve()
        try:
            candidate.relative_to(base)
        except ValueError:
            return JSONResponse({"error": {"code": "not_found"}}, status_code=404)
        if not candidate.is_file():
            return JSONResponse({"error": {"code": "not_found"}}, status_code=404)
        suffix = candidate.suffix.lower()
        if suffix not in _ALLOWED_STATIC_SUFFIXES and candidate.name != "LICENSE":
            return JSONResponse({"error": {"code": "not_found"}}, status_code=404)
        media_type = _STATIC_MEDIA_TYPES.get(suffix) or (
            "text/plain; charset=utf-8"
            if candidate.name.startswith("LICENSE") or candidate.name.endswith("_FOXIT")
            else mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        )
        return FileResponse(candidate, media_type=media_type)

    @router.get("/reader/api/document")
    async def reader_document_api(
        request: Request,
        root: str | None = None,
        path: str | None = None,
    ) -> Response:
        try:
            state, actor, info = await _authorize(request, path, root_id=root)
            document = await _build_document(state, actor, info)
            doc_path = str(info["path"])
            relative = str(info.get("relative") or "")
            version_hash = document["version_hash"]
            notes = await STORE.list_notes(
                state.database, owner_id=actor.id, path=doc_path, version_hash=version_hash
            )
            version_rows = await STORE.version_summary(
                state.database, owner_id=actor.id, path=doc_path
            )
            old_notes = await STORE.list_all_notes_for_path(
                state.database, owner_id=actor.id, path=doc_path
            )
            messages = await STORE.list_messages(
                state.database, owner_id=actor.id, path=doc_path, version_hash=version_hash
            )
            status = _ai_status(_gateway(state))
            return JSONResponse(
                {
                    "ok": True,
                    "root": info.get("root_id") or "",
                    "path": relative,
                    "name": info.get("name") or "",
                    "kind": document["kind"],
                    "version_hash": version_hash,
                    "parent": info.get("parent") or "",
                    "blocks": document["meta_blocks"],
                    "notes": [_public_record(note, relative) for note in notes],
                    "old_notes": [
                        _public_record(note, relative)
                        for note in old_notes
                        if note["version_hash"] != version_hash
                    ],
                    "versions": version_rows,
                    "messages": [_public_record(message, relative) for message in messages],
                    "ai_state": status.get("state", "unconfigured"),
                }
            )
        except AppError as exc:
            return _json_error(exc)

    @router.post("/reader/notes")
    async def reader_create_note(request: Request) -> Response:
        try:
            payload = await _payload(request)
            state, actor, info = await _authorize(
                request,
                str(payload.get("path") or ""),
                root_id=str(payload.get("root") or "") or None,
            )
            doc_path = str(info["path"])
            relative = str(info.get("relative") or "")
            document = await _build_document(state, actor, info)
            version_hash = document["version_hash"]
            supplied_hash = str(payload.get("version_hash") or "").strip()
            if supplied_hash and supplied_hash != version_hash:
                raise ValidationError(
                    "文档内容已更新（版本哈希已变化），请刷新页面后再记笔记",
                    code="document_changed",
                    status_code=409,
                )
            note_text = str(payload.get("note") or "").strip()
            if not note_text:
                raise ValidationError("笔记内容不能为空", code="invalid_note")
            if len(note_text) > MAX_NOTE_CHARS:
                raise ValidationError("笔记内容过长", code="invalid_note")
            kind = document["kind"]
            block_id = str(payload.get("block_id") or "").strip()
            page_value = _int_or_none(payload.get("page"))
            quote_text = str(payload.get("quote") or "").strip()
            heading = str(payload.get("heading") or "").strip()
            if kind == "pdf":
                if page_value is None or page_value < 1:
                    raise ValidationError("PDF 笔记需要当前页码", code="invalid_note")
                if not quote_text:
                    raise ValidationError("PDF 笔记需要选中的原文", code="invalid_note")
                quote_text = quote_text[:MAX_QUOTE_CHARS]
                block_id = RENDERERS.pdf_block_id(page_value, quote_text)
            else:
                blocks = list(document["blocks"])
                target = None
                if block_id:
                    target = RENDERERS.find_block(blocks, block_id)
                if target is None and page_value is None:
                    raise ValidationError("请选择文档中的文本块或选区", code="invalid_note")
                if target is not None:
                    block_id = str(target["id"])
                    quote_text = str(target.get("quote") or "")[:MAX_QUOTE_CHARS]
                    heading = str(target.get("heading") or "")
                else:
                    raise ValidationError("找不到对应的文本块", code="invalid_note")
            note = await STORE.create_note(
                state.database,
                owner_id=actor.id,
                path=doc_path,
                version_hash=version_hash,
                block_id=block_id,
                page=page_value if kind == "pdf" else None,
                heading=heading,
                quote=quote_text,
                note=note_text,
            )
            return JSONResponse(
                {
                    "ok": True,
                    "note": _public_record(note, relative),
                    "version_hash": version_hash,
                }
            )
        except AppError as exc:
            return _json_error(exc)

    @router.post("/reader/notes/{note_id}/delete")
    async def reader_delete_note(request: Request, note_id: str) -> Response:
        try:
            state = _state(request)
            actor = get_current_user(request)
            await STORE.ensure_schema(state.database)
            deleted = await STORE.delete_note(state.database, owner_id=actor.id, note_id=note_id)
            return JSONResponse({"ok": True, "deleted": deleted})
        except AppError as exc:
            return _json_error(exc)

    @router.post("/reader/qa")
    async def reader_qa(request: Request) -> Response:
        try:
            payload = await _payload(request)
            state, actor, info = await _authorize(
                request,
                str(payload.get("path") or ""),
                root_id=str(payload.get("root") or "") or None,
            )
            document = await _build_document(state, actor, info)
            version_hash = document["version_hash"]
            supplied_hash = str(payload.get("version_hash") or "").strip()
            if supplied_hash and supplied_hash != version_hash:
                raise ValidationError(
                    "文档内容已更新（版本哈希已变化），请刷新页面后再提问",
                    code="document_changed",
                    status_code=409,
                )
            question = str(payload.get("question") or "").strip()
            if not question:
                raise ValidationError("问题不能为空", code="invalid_question")
            if len(question) > MAX_QUESTION_CHARS:
                question = question[:MAX_QUESTION_CHARS]
            kind = document["kind"]
            blocks = list(document["blocks"])
            scope_kind = str(payload.get("scope_kind") or "").strip() or "block"
            scope_id = str(payload.get("scope_id") or "").strip()
            page_value = _int_or_none(payload.get("page"))
            if kind == "pdf":
                if page_value is None or page_value < 1:
                    raise ValidationError("PDF 问答需要当前页码", code="invalid_scope")
                scope_text = str(payload.get("scope_text") or "").strip()
                if not scope_text:
                    raise ValidationError("PDF 问答需要当前页文本", code="invalid_scope")
                scope_text = scope_text[:MAX_SCOPE_CHARS]
                scope_kind = "page"
                scope_id = str(page_value)
                scope_label = f"第 {page_value} 页"
                default_citation = {"block_id": "", "page": page_value, "quote": scope_text[:200]}
            else:
                target = RENDERERS.find_block(blocks, scope_id) if scope_id else None
                if target is None and scope_kind == "selection":
                    target = RENDERERS.find_block(blocks, str(payload.get("block_id") or ""))
                if target is None:
                    raise ValidationError("请选择当前章节或文本块", code="invalid_scope")
                scope_id = str(target["id"])
                scope_kind = "selection" if scope_kind == "selection" else "block"
                scope_text = str(target.get("quote") or "")[:MAX_SCOPE_CHARS]
                if not scope_text:
                    raise ValidationError("当前文本块没有可用的原文", code="invalid_scope")
                heading = str(target.get("heading") or "")
                scope_label = f"章节/块 {scope_id}" + (f"（{heading}）" if heading else "")
                default_citation = {
                    "block_id": scope_id,
                    "page": None,
                    "quote": scope_text[:200],
                }
            gateway = _gateway(state)
            status = _ai_status(gateway)
            ai_state_value = str(status.get("state") or "unconfigured")
            if ai_state_value != "ready":
                return JSONResponse(
                    {
                        "ok": False,
                        "ai_state": ai_state_value,
                        "error": _ai_unavailable_message(ai_state_value),
                        "answer": "",
                        "citations": [],
                    }
                )
            variables = {
                "document": str(info.get("name") or ""),
                "kind": kind,
                "scope_label": scope_label,
                "scope_text": scope_text,
                "question": question,
            }
            try:
                result = await gateway.invoke(
                    "reader.qa",
                    variables,
                    owner_id=actor.id,
                    actor_id=actor.id,
                    context={
                        "untrusted": [
                            {
                                "id": f"scope:{scope_id}",
                                "type": "reader_scope",
                                "snippet": scope_text,
                                "trust": "untrusted",
                            }
                        ],
                    },
                )
            except Exception as exc:  # pragma: no cover - defensive
                return JSONResponse(
                    {
                        "ok": False,
                        "ai_state": ai_state_value,
                        "error": f"AI 调用失败: {exc}",
                        "answer": "",
                        "citations": [],
                    }
                )
            if not result.ok:
                message = result.error or "AI 调用失败"
                if result.status == "disabled":
                    message = _ai_unavailable_message("disabled")
                elif result.status == "unavailable":
                    message = result.error or _ai_unavailable_message(ai_state_value)
                return JSONResponse(
                    {
                        "ok": False,
                        "ai_state": ai_state_value,
                        "status": result.status,
                        "error": message,
                        "answer": "",
                        "citations": [],
                    }
                )
            parsed: Any = None
            try:
                parsed = parse_json_content(result.text)
            except (ValueError, TypeError):
                parsed = None
            answer = ""
            raw_citations: list[Any] = []
            if isinstance(parsed, dict):
                answer = str(parsed.get("answer") or "").strip()
                raw = parsed.get("citations")
                if isinstance(raw, list):
                    raw_citations = raw
            if not answer:
                answer = result.text.strip()
            normalized: list[dict[str, Any]] = []
            if kind == "pdf":
                for item in raw_citations:
                    if not isinstance(item, dict):
                        continue
                    cite_page = _int_or_none(item.get("page"))
                    if cite_page is None or cite_page < 1:
                        continue
                    normalized.append(
                        {
                            "block_id": "",
                            "page": cite_page,
                            "quote": str(item.get("quote") or "")[:200],
                            "heading": "",
                        }
                    )
            else:
                for item in raw_citations:
                    if not isinstance(item, dict):
                        continue
                    cite_block = RENDERERS.find_block(blocks, str(item.get("block_id") or ""))
                    if cite_block is None:
                        continue
                    normalized.append(
                        {
                            "block_id": str(cite_block["id"]),
                            "page": None,
                            "quote": str(cite_block.get("quote") or "")[:200],
                            "heading": str(cite_block.get("heading") or ""),
                        }
                    )
            if not normalized:
                normalized.append(
                    {
                        "block_id": default_citation["block_id"],
                        "page": default_citation["page"],
                        "quote": default_citation["quote"],
                        "heading": "",
                    }
                )
            saved = await STORE.save_message(
                state.database,
                owner_id=actor.id,
                path=str(info["path"]),
                version_hash=version_hash,
                scope_kind=scope_kind,
                scope_id=scope_id,
                page=page_value if kind == "pdf" else None,
                question=question,
                answer=answer,
                citations=normalized,
            )
            return JSONResponse(
                {
                    "ok": True,
                    "ai_state": ai_state_value,
                    "answer": answer,
                    "citations": normalized,
                    "message": saved,
                    "saved_as_note": False,
                }
            )
        except AppError as exc:
            return _json_error(exc)

    return router
