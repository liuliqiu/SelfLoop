"""Helpers for inspecting effective FastAPI routes across versions.

FastAPI represents routers added via ``include_router`` as ``_IncludedRouter``
entries whose real routes live behind ``effective_route_contexts()`` instead of
exposing a ``path`` attribute directly.  These helpers flatten both direct
routes and included-router contexts so kernel code can detect routes
contributed by plugins (for example a plugin-owned ``GET /`` dashboard).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any


def iter_effective_routes(routes: Iterable[Any]) -> Iterator[Any]:
    """Yield direct routes plus effective contexts from included routers."""

    for route in routes:
        yield from _iter_route(route)


def _iter_route(route: Any) -> Iterator[Any]:
    contexts = getattr(route, "effective_route_contexts", None)
    if callable(contexts):
        try:
            yield from contexts()
        except Exception:  # pragma: no cover - defensive across FastAPI versions
            return
        return
    original_router = getattr(route, "original_router", None)
    if original_router is not None:
        yield from iter_effective_routes(getattr(original_router, "routes", ()) or ())
        return
    yield route
