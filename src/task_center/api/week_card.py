"""Kernel-side injection of the current-week card into ``/`` pages (P3B).

Automation owns ``GET /`` (its dashboard route).  When the ``review`` plugin is
loaded, the kernel computes the current-week card for ``GET /`` requests and
stores it on ``request.state.week_home``; ``build_context`` picks it up for the
template.  When ``review`` is disabled the dashboard renders exactly as before.
The card is also served at ``/periods`` by the review plugin itself.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from task_center.api.route_utils import iter_effective_routes


async def populate_week_card(request: Request) -> None:
    """Attach ``request.state.week_home`` for an authenticated ``GET /``."""

    runtime = getattr(request.app.state, "plugin_runtime", None)
    active = runtime is not None and runtime.is_loaded("review")
    week_home: dict[str, Any] | None = None
    if active:
        state = getattr(request.app.state, "tc", None)
        actor = getattr(request.state, "current_user", None)
        if state is not None and actor is not None:
            owner_id = request.query_params.get("owner_id")
            try:
                from task_center.services import period_home
                from task_center.services.planner import local_today

                gateway = getattr(state, "ai_gateway", None)
                if gateway is None:
                    from task_center.ai_gateway import AIGateway

                    gateway = AIGateway(state.config.ai, db=state.database)
                week_home = await period_home.build_home_context(
                    state.database,
                    actor=actor,
                    today=local_today(state.config),
                    owner_id=owner_id,
                    gateway=gateway,
                )
            except Exception:
                week_home = None
    request.state.week_home = week_home


def install_week_card(app: Any) -> bool:
    """Compatibility hook retained for callers that used to wrap the route.

    The week card is now populated per request by the kernel middleware (which
    works for both direct routes and ``_IncludedRouter`` plugin routers).  This
    function only reports whether the app has a plugin runtime and a ``GET /``
    route, and remains idempotent/safe to call on hot enable/disable.
    """

    runtime = getattr(app.state, "plugin_runtime", None)
    if runtime is None:
        return False
    has_home = any(
        getattr(route, "path", None) == "/" and "GET" in (getattr(route, "methods", None) or set())
        for route in iter_effective_routes(app.router.routes)
    )
    if not has_home:
        return False
    return bool(runtime.is_loaded("review"))
