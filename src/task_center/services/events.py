"""Lightweight in-process event bus with per-subscriber failure isolation.

Plugins subscribe to kernel events through :class:`PluginContext`; core
services emit events such as ``request.created`` and ``delivery.created``.
Subscribers are plain sync callables (or async callables, which are scheduled
on the running loop or executed synchronously when no loop is running).
Exceptions raised by subscribers are recorded and never propagate to the
emitter or other subscribers.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

LOGGER = logging.getLogger(__name__)

EventHandler = Callable[[dict[str, Any]], Any]

WILDCARD_EVENT = "*"


@dataclass
class Subscription:
    """Handle returned by :meth:`EventBus.subscribe`."""

    id: int
    event: str
    callback: EventHandler
    plugin_id: str | None = None
    active: bool = True
    bus: EventBus | None = field(default=None, repr=False, compare=False)

    def cancel(self) -> None:
        if self.bus is not None:
            self.bus.unsubscribe(self)
        else:
            self.active = False


class EventBus:
    """In-memory pub/sub bus used between kernel and plugins."""

    def __init__(self) -> None:
        self._subscriptions: list[Subscription] = []
        self._errors: list[dict[str, Any]] = []
        self._next_id = 1
        self._tasks: set[asyncio.Task[Any]] = set()

    def subscribe(
        self,
        event: str,
        callback: EventHandler,
        *,
        plugin_id: str | None = None,
    ) -> Subscription:
        if not isinstance(event, str) or not event.strip():
            raise ValueError("事件名不能为空")
        if not callable(callback):
            raise ValueError("事件回调必须可调用")
        subscription = Subscription(
            id=self._next_id,
            event=event.strip(),
            callback=callback,
            plugin_id=plugin_id,
        )
        self._next_id += 1
        subscription.bus = self
        self._subscriptions.append(subscription)
        return subscription

    def unsubscribe(self, subscription: Subscription) -> bool:
        if subscription in self._subscriptions:
            self._subscriptions.remove(subscription)
            subscription.active = False
            return True
        subscription.active = False
        return False

    def unsubscribe_owner(self, plugin_id: str) -> int:
        """Cancel every subscription owned by ``plugin_id``."""

        removed = [s for s in self._subscriptions if s.plugin_id == plugin_id]
        for subscription in removed:
            subscription.active = False
            self._subscriptions.remove(subscription)
        return len(removed)

    def subscribers(self, event: str | None = None) -> list[Subscription]:
        if event is None:
            return [s for s in self._subscriptions if s.active]
        return [s for s in self._subscriptions if s.active and s.event in {event, WILDCARD_EVENT}]

    def errors(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self._errors]

    def clear(self) -> None:
        for subscription in self._subscriptions:
            subscription.active = False
        self._subscriptions.clear()
        self._errors.clear()

    def emit(self, event: str, payload: Mapping[str, Any] | None = None) -> int:
        """Emit ``event`` synchronously and return how many callbacks ran."""

        data: dict[str, Any] = dict(payload or {})
        delivered = 0
        for subscription in list(self._subscriptions):
            if not subscription.active:
                continue
            if subscription.event not in {event, WILDCARD_EVENT}:
                continue
            delivered += 1
            try:
                result = subscription.callback(data)
                if inspect.isawaitable(result):
                    self._handle_awaitable(event, subscription, result)
            except Exception as exc:  # isolate subscriber failures
                self._record_error(event, subscription, exc)
        return delivered

    def _handle_awaitable(self, event: str, subscription: Subscription, awaitable: Any) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            try:
                asyncio.run(_await_result(awaitable))
            except Exception as exc:
                self._record_error(event, subscription, exc)
            return
        task = loop.create_task(_await_result(awaitable))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

        def _done(completed: asyncio.Task[Any]) -> None:
            if completed.cancelled():
                return
            exc = completed.exception()
            if exc is not None:
                self._record_error(event, subscription, exc)

        task.add_done_callback(_done)

    def _record_error(self, event: str, subscription: Subscription, exc: BaseException) -> None:
        message = f"{type(exc).__name__}: {exc}"
        LOGGER.warning(
            "事件订阅者异常已隔离: event=%s plugin=%s callback=%s error=%s",
            event,
            subscription.plugin_id or "-",
            getattr(subscription.callback, "__name__", repr(subscription.callback)),
            message,
        )
        self._errors.append(
            {
                "event": event,
                "plugin_id": subscription.plugin_id,
                "error": message,
            }
        )


async def _await_result(awaitable: Any) -> Any:
    return await awaitable


_BUS: EventBus | None = None


def get_event_bus() -> EventBus:
    global _BUS
    if _BUS is None:
        _BUS = EventBus()
    return _BUS


def subscribe_event(
    event: str,
    callback: EventHandler,
    *,
    plugin_id: str | None = None,
) -> Subscription:
    return get_event_bus().subscribe(event, callback, plugin_id=plugin_id)


def emit_event(event: str, payload: Mapping[str, Any] | None = None) -> int:
    return get_event_bus().emit(event, payload)


def clear_event_bus() -> None:
    get_event_bus().clear()
