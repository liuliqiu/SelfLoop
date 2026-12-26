"""Built-in health-review plugin (legacy standalone alias).

Registers the Garmin health/running-dynamics ``ReviewSectionProvider`` through
the plugin runtime.  Since the bundled ``garmin`` plugin owns both the Garmin
CLI and the health review section, this plugin declares
``conflicts_with = ["garmin"]`` in its manifest: while ``garmin`` is discovered
and enabled the registry shadows this plugin (disabled with reason
``conflict_with:garmin``) so it never loads or registers a duplicate provider;
when ``garmin`` is disabled or absent this plugin loads normally.

The rendering implementation lives in ``task_center.services.review_health``
(kept as a thin compatibility module).
"""

from __future__ import annotations

from typing import Any

from task_center.services.review_health import HealthReviewSectionProvider
from task_center.services.review_material_providers import GarminHealthMaterialProvider


class Plugin:
    """Lifecycle object registering the health review section provider."""

    def __init__(self) -> None:
        self.provider: HealthReviewSectionProvider | None = None

    def register(self, ctx: Any) -> None:
        self.provider = HealthReviewSectionProvider()
        ctx.register_review_section_provider(self.provider)
        ctx.register_material_source(GarminHealthMaterialProvider())

    def unload(self) -> None:
        self.provider = None
