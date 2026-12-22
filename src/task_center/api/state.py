"""Shared application state."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Any

from task_center.config import Config
from task_center.executor.manager import ExecutorManager
from task_center.storage.db import Database


@dataclass
class AppState:
    config: Config
    database: Database
    executor: ExecutorManager
    started_at: float
    plugin_runtime: Any = None
    # Optional injected AI Gateway (tests / custom wiring); routes build one
    # from ``config.ai`` when unset.
    ai_gateway: Any = None


def uptime(state: AppState) -> float:
    return max(0.0, monotonic() - state.started_at)
