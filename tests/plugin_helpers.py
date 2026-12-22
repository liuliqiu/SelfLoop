"""Helpers for tests exercising bundled plugins under the repository ``plugins/`` dir."""

from __future__ import annotations

import shutil
from pathlib import Path

REPO_PLUGINS_DIR = Path(__file__).resolve().parents[1] / "plugins"


def copy_bundled_plugin(root: Path, plugin_id: str) -> Path:
    """Copy one bundled plugin directory into ``root/plugins/<plugin_id>``."""

    dest = root / "plugins" / plugin_id
    if dest.exists():
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_PLUGINS_DIR / plugin_id, dest)
    return dest
