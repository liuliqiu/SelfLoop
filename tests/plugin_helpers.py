"""Helpers for tests exercising bundled plugins under the repository ``plugins/`` dir."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

REPO_PLUGINS_DIR = Path(__file__).resolve().parents[1] / "plugins"

DEFAULT_PLUGINS = (
    "automation",
    "review",
    "capture",
    "assistant",
    "health-review",
    "garmin",
    "visuals",
    "weekly-visuals",
    "radar",
    "link-proxy",
)


def copy_bundled_plugin(root: Path, plugin_id: str) -> Path:
    """Copy one bundled plugin directory into ``root/plugins/<plugin_id>``."""

    dest = root / "plugins" / plugin_id
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_PLUGINS_DIR / plugin_id, dest)
    return dest


def enable_bundled_plugins(root: Path, *plugin_ids: str) -> Path:
    """Write ``plugins-state.json`` enabling bundled plugins (opt-in policy)."""

    ids = plugin_ids or DEFAULT_PLUGINS
    state_path = root / "var" / "plugins-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps({"plugins": {plugin_id: True for plugin_id in ids}}, ensure_ascii=False),
        encoding="utf-8",
    )
    return state_path
