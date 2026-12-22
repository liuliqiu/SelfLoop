"""Built-in health-review plugin (legacy standalone alias).

Registers the Garmin health/running-dynamics ``ReviewSectionProvider`` through
the P2A plugin runtime.  Since P5A the bundled ``garmin`` personal plugin owns
both the Garmin CLI and the health review section; when a ``garmin`` plugin is
present in discovery (enabled or disabled) this plugin steps aside so that
disabling ``garmin`` also hides the health section.  When only this plugin is
installed (legacy layouts / tests), it still registers the provider itself.

The rendering implementation lives in ``task_center.services.review_health``
(kept as a thin compatibility module).
"""

from __future__ import annotations

from typing import Any

from task_center.services.review_health import HealthReviewSectionProvider


def _garmin_discovered(ctx: Any) -> bool:
    registry = getattr(ctx, "registry", None)
    if registry is None:
        return False
    try:
        records = registry.list()
    except Exception:  # pragma: no cover - defensive
        return False
    return any(getattr(record, "id", None) == "garmin" for record in records)


class Plugin:
    """Lifecycle object registering the health review section provider."""

    def __init__(self) -> None:
        self.provider: HealthReviewSectionProvider | None = None

    def register(self, ctx: Any) -> None:
        if _garmin_discovered(ctx):
            return
        self.provider = HealthReviewSectionProvider()
        ctx.register_review_section_provider(self.provider)

    def unload(self) -> None:
        self.provider = None
