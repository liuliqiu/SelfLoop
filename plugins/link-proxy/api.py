"""Link-proxy JSON API routes (``/api/v1/links``) contributed by the plugin."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response

from task_center.api.deps import get_current_user
from task_center.api.schemas import LinkCreate
from task_center.api.state import AppState
from task_center.services import links


def _state(request: Request) -> AppState:
    return request.app.state.tc  # type: ignore[no-any-return]


def create_router() -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.post("/links", status_code=201)
    async def create_link(
        request: Request, payload: LinkCreate, response: Response
    ) -> dict[str, object]:
        app = _state(request)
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
        app = _state(request)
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

    return router
