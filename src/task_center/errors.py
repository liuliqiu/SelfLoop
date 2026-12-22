"""Domain exceptions mapped to HTTP errors and CLI messages."""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    status_code = 400
    code = "invalid_request"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.details = details or {}


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"


class ValidationError(AppError):
    status_code = 422
    code = "invalid_params"


class UnauthorizedError(AppError):
    status_code = 401
    code = "unauthenticated"


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"


class CsrfError(ForbiddenError):
    code = "csrf_invalid"


class HelpIntrospectionError(AppError):
    status_code = 400
    code = "help_introspection_failed"


class QueueFullError(ConflictError):
    code = "queue_full"
