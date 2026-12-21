"""Shared application state."""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from task_center.config import Config
from task_center.executor.manager import ExecutorManager
from task_center.storage.db import Database


@dataclass
class AppState:
    config: Config
    database: Database
    executor: ExecutorManager
    started_at: float


def uptime(state: AppState) -> float:
    return max(0.0, monotonic() - state.started_at)
