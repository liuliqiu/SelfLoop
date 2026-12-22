"""Minimal JobHandler SPI and registry (P1 seam).

Scheduled triggers are dispatched through this protocol rather than directly
creating a ``Run``.  The ``automation.argv`` handler (which keeps the legacy
Task cron behavior) is contributed by the bundled ``automation`` plugin, not by
the kernel registry.  Plugins can register additional handlers without changing
the scheduler or the database schema.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

LOGGER = logging.getLogger(__name__)

DEFAULT_JOB_HANDLER_ID = "automation.argv"

JOB_STATUS_SUCCESS = "success"
JOB_STATUS_SKIPPED = "skipped"
JOB_STATUS_ERROR = "error"


@dataclass(frozen=True, slots=True)
class JobContext:
    """Read-only context passed to a JobHandler for one scheduled trigger."""

    job_id: str
    handler_id: str
    task_id: str
    script_id: str
    cron: str
    scheduled_for: str | None
    next_run_at: str | None
    trigger_time: datetime
    timezone: str = "Asia/Shanghai"
    allow_dangerous: bool = False
    last_fire_at: str | None = None
    db: Any = None
    config: Any = None
    executor: Any = None
    task: Any = None
    script: Any = None
    schedule: Any = None


@dataclass(frozen=True, slots=True)
class JobResult:
    """Outcome returned by a JobHandler.

    ``status`` is one of ``success``/``skipped``/``error``.  For ``error``
    results, setting ``disable_schedule`` mirrors the legacy fatal error
    semantics (invalid/dangerous/rejected runs disable the schedule); other
    errors keep the schedule enabled and only record ``last_error``.
    """

    status: str = JOB_STATUS_SUCCESS
    outcome: str = ""
    run_id: str | None = None
    message: str = ""
    disable_schedule: bool = False


@runtime_checkable
class JobHandler(Protocol):
    """Protocol implemented by scheduled job handlers."""

    async def run(self, ctx: JobContext) -> JobResult: ...


class JobHandlerRegistry:
    """In-memory registry mapping handler ids to JobHandler implementations."""

    def __init__(self) -> None:
        self._handlers: dict[str, JobHandler] = {}

    def register(self, handler_id: str, handler: JobHandler) -> None:
        clean = handler_id.strip()
        if not clean:
            raise ValueError("JobHandler id 不能为空")
        self._handlers[clean] = handler

    def unregister(self, handler_id: str) -> bool:
        """Remove a handler if present (used when a plugin is unloaded)."""

        return self._handlers.pop(handler_id, None) is not None

    def get(self, handler_id: str) -> JobHandler | None:
        return self._handlers.get(handler_id)

    def list(self) -> list[str]:
        return list(self._handlers)

    def clear(self) -> None:
        self._handlers.clear()

    def reset(self) -> None:
        """Restore the registry to the built-in default handlers."""

        self._handlers.clear()
        for handler_id, handler in _builtin_handlers().items():
            self.register(handler_id, handler)


def _builtin_handlers() -> dict[str, JobHandler]:
    """Built-in fallback handlers available even without plugin loading."""

    from task_center.services.automation_jobs import AutomationArgvJobHandler

    return {DEFAULT_JOB_HANDLER_ID: AutomationArgvJobHandler()}


def _build_default_registry() -> JobHandlerRegistry:
    registry = JobHandlerRegistry()
    registry.reset()
    return registry


_REGISTRY: JobHandlerRegistry | None = None


def get_job_handler_registry() -> JobHandlerRegistry:
    """Return the global job handler registry."""

    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = _build_default_registry()
    return _REGISTRY


def register_job_handler(handler_id: str, handler: JobHandler) -> None:
    get_job_handler_registry().register(handler_id, handler)


def unregister_job_handler(handler_id: str) -> bool:
    return get_job_handler_registry().unregister(handler_id)


def get_job_handler(handler_id: str) -> JobHandler | None:
    return get_job_handler_registry().get(handler_id)


def list_job_handlers() -> list[str]:
    return get_job_handler_registry().list()


def clear_job_handlers() -> None:
    """Disable all handlers until plugins/re-registration add them back."""

    get_job_handler_registry().clear()


def reset_job_handlers() -> None:
    """Restore built-in job handlers (plugin contributions must be re-registered)."""

    get_job_handler_registry().reset()


def handler_id_for_schedule(schedule: Any) -> str:
    """Resolve a schedule's handler id, falling back to the default handler.

    No database schema change is required: a schedule object may optionally
    expose a non-empty ``handler_id`` attribute; legacy Task schedules use
    ``automation.argv``.
    """

    explicit = getattr(schedule, "handler_id", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return DEFAULT_JOB_HANDLER_ID
