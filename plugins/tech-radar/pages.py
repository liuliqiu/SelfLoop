"""Tech-radar pages: ``/results``, ``/links`` and the ``/l/{id}`` proxy.

Migrated out of the kernel app (P5A): these routes are mounted only when the
bundled ``tech-radar`` personal plugin is enabled.  The ``/l/{id}`` redirect
stays anonymous (``system=True``) so links embedded in exported reports keep
resolving; listing links is scoped to the current actor's readable spaces.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from task_center.api.deps import get_current_user
from task_center.api.pages import build_context
from task_center.api.state import AppState
from task_center.services import links, results

logger = logging.getLogger(__name__)


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/l/{link_id}")
    async def link_redirect(request: Request, link_id: str) -> Response:
        state: AppState = request.app.state.tc
        link = await links.get_link(state.database, link_id, system=True)
        try:
            await links.record_click(state.database, link_id)
        except Exception:
            logger.exception("记录链接点击失败: %s", link_id)
        return RedirectResponse(link.url, status_code=302)

    @router.get("/links")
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

    @router.get("/results")
    async def results_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        data = await asyncio.to_thread(results.latest_result, state.config)
        return templates.TemplateResponse(
            request, "results.html", _context(request, "results", data=data)
        )

    return router
