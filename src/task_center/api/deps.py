"""Authentication helpers shared by API routes."""

from __future__ import annotations

from fastapi import Request

from task_center.errors import UnauthorizedError
from task_center.services.auth import AuthUser


def optional_current_user(request: Request) -> AuthUser | None:
    return getattr(request.state, "current_user", None)


def get_current_user(request: Request) -> AuthUser:
    user = optional_current_user(request)
    if user is None:
        raise UnauthorizedError("请先登录", code="unauthenticated")
    return user
