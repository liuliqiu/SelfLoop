"""Built-in Garmin health plugin (personal/integration, optional).

Contributes through the plugin runtime:

* the ``self-loop health ...`` CLI group (``append`` / ``clean-markers`` /
  ``runs`` / ``register-fetch-task``, implemented in ``cli.py`` next to this
  module);
* the ``garmin.health`` ``ReviewSectionProvider`` for weekly summaries.

Health services remain in ``task_center.services.{health,health_runs,
review_health,planner_summaries}`` for compatibility; the kernel CLI never
registers the ``health`` commands unless this plugin is enabled.  Garmin SDK
packages are imported lazily inside the fetch code paths, so core startup and
tests never require tokens or personal data.  Trusted in-process code (no
sandbox).
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from pathlib import Path
from typing import Any

from task_center.services.review_health import HealthReviewSectionProvider
from task_center.services.review_material_providers import GarminHealthMaterialProvider


def _load_sibling(module_file: str, name: str) -> Any:
    path = Path(__file__).resolve().parent / module_file
    module_name = f"task_center_plugin_garmin_{name}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 garmin 插件模块: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class Plugin:
    """Lifecycle object registering Garmin CLI commands and review section."""

    def __init__(self) -> None:
        self.provider: HealthReviewSectionProvider | None = None
        self.cli: Any = None

    def register(self, ctx: Any) -> None:
        self.provider = HealthReviewSectionProvider()
        ctx.register_review_section_provider(self.provider)
        ctx.register_material_source(GarminHealthMaterialProvider())

        cli_module = _load_sibling("cli.py", "cli")
        self.cli = cli_module.build_health_app()
        ctx.register_cli_command("health", self.cli, help="Garmin 健康数据与周总结。")

    def unload(self) -> None:
        self.provider = None
        self.cli = None
