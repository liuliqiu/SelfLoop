"""Radar pages: ``/results`` (plugin renamed from tech-radar, issue #11).

Migrated out of the kernel app (P5A): this route is mounted only when the
bundled ``radar`` personal plugin is enabled.  Link proxy pages
(``/links`` and ``/l/{id}``) were extracted into the ``link-proxy`` plugin
(issue #10).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates

from task_center.api.pages import build_context
from task_center.api.state import AppState
from task_center.services import results


def _context(request: Request, page: str, **extra: Any) -> dict[str, Any]:
    return build_context(request, page, **extra)


def create_router(templates: Jinja2Templates) -> APIRouter:
    router = APIRouter()

    @router.get("/results")
    async def results_page(request: Request) -> Response:
        state: AppState = request.app.state.tc
        data = await asyncio.to_thread(results.latest_result, state.config)
        return templates.TemplateResponse(
            request, "results.html", _context(request, "results", data=data)
        )

    return router
