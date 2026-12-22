"""Kernel-side injection of the current-week card into ``/`` pages (P3B).

Automation owns ``GET /`` (its dashboard route).  When the ``review`` plugin is
loaded, the kernel wraps that route so the request handler computes the
current-week card and stores it on ``request.state.week_home``;
``build_context`` picks it up for the template.  When ``review`` is disabled
the dashboard renders exactly as before.  The card is also served at
``/periods`` by the review plugin itself.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request


def install_week_card(app: Any) -> bool:
    """Wrap the ``GET /`` endpoint to populate ``request.state.week_home``."""
    runtime = getattr(app.state, "plugin_runtime", None)
    if runtime is None or not runtime.is_loaded("review"):
        return False
    target_route = None
    for route in app.router.routes:
        if getattr(route, "path", None) == "/" and "GET" in getattr(route, "methods", set()):
            target_route = route
            break
    if target_route is None:
        return False
    original = target_route.endpoint
    if getattr(original, "_period_week_card_wrapped", False):
        return True

    async def wrapped(request: Request, *args: Any, **kwargs: Any) -> Any:
        state = getattr(request.app.state, "tc", None)
        actor = getattr(request.state, "current_user", None)
        week_home: dict[str, Any] | None = None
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
        return await original(request, *args, **kwargs)

    wrapped._period_week_card_wrapped = True  # type: ignore[attr-defined]
    wrapped.__name__ = getattr(original, "__name__", "dashboard")
    wrapped.__doc__ = getattr(original, "__doc__", None)
    target_route.endpoint = wrapped
    dependant = getattr(target_route, "dependant", None)
    if dependant is not None:
        dependant.call = wrapped
    return True
