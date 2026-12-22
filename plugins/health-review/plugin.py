"""Built-in health-review plugin.

Registers the Garmin health/running-dynamics ``ReviewSectionProvider`` through
the P2A plugin runtime.  The rendering implementation lives in
``task_center.services.review_health`` (kept as a thin compatibility module);
this plugin is what wires it into weekly summaries.
"""

from __future__ import annotations

from typing import Any

from task_center.services.review_health import HealthReviewSectionProvider


class Plugin:
    """Lifecycle object registering the health review section provider."""

    def __init__(self) -> None:
        self.provider: HealthReviewSectionProvider | None = None

    def register(self, ctx: Any) -> None:
        self.provider = HealthReviewSectionProvider()
        ctx.register_review_section_provider(self.provider)

    def unload(self) -> None:
        self.provider = None
