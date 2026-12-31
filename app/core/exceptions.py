from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse


class FanectoError(Exception):
    """Base application error."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "error",
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.details = details or {}


class NotFoundError(FanectoError):
    def __init__(self, message: str = "Resource not found", **kwargs: Any) -> None:
        super().__init__(message, code="not_found", status_code=404, **kwargs)


class UnauthorizedError(FanectoError):
    def __init__(self, message: str = "Authentication required", **kwargs: Any) -> None:
        super().__init__(message, code="unauthorized", status_code=401, **kwargs)


class ForbiddenError(FanectoError):
    def __init__(self, message: str = "Not allowed", **kwargs: Any) -> None:
        super().__init__(message, code="forbidden", status_code=403, **kwargs)


class ConflictError(FanectoError):
    def __init__(self, message: str = "Conflict", **kwargs: Any) -> None:
        super().__init__(message, code="conflict", status_code=409, **kwargs)


class ValidationAppError(FanectoError):
    def __init__(self, message: str, **kwargs: Any) -> None:
        super().__init__(message, code="validation_error", status_code=422, **kwargs)


async def fanecto_error_handler(_: Request, exc: FanectoError) -> JSONResponse:
    retry = getattr(exc, "retry_after", None)
    headers = {"Retry-After": str(retry), "Cache-Control": "no-store"} if exc.status_code == 429 and retry else None
    return JSONResponse(
        status_code=exc.status_code,
        headers=headers,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        },
    )
