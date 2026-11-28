"""Uniform, non-leaking API errors."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

log = logging.getLogger("tasting")


class ApiError(Exception):
    """An error whose message is safe to show to the caller.

    Domain code must never put a formula name or formula id in ``message`` for
    host/participant callers.  Callers pass a short operational message and an
    optional machine-readable ``code``.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


def _error_response(
    status_code: int, code: str, message: str, extra: dict[str, Any] | None = None
) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message}
    if extra:
        body.update(extra)
    return JSONResponse(status_code=status_code, content={"error": body})


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error_response(exc.status_code, exc.code, exc.message, exc.extra)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Deliberately do not echo the payload: it could contain a formula name
        # in a misdirected request, and host/participant callers must never see
        # one.  Field names only.
        fields = sorted(
            {
                ".".join(str(p) for p in err.get("loc", ()) if p != "body")
                for err in exc.errors()
            }
        )
        return _error_response(
            422,
            "validation_error",
            "Invalid request payload.",
            {"fields": fields} if fields else None,
        )

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error: %s", type(exc).__name__)
        return _error_response(500, "internal_error", "Internal server error.")
