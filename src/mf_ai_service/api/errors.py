"""Domain-error → HTTP mapping for the API.

The repository and storage layers raise domain errors — a missing batch
(:class:`~mf_ai_service.repository.BatchNotFoundError`), a duplicate name, a
missing file (:class:`~mf_ai_service.storage.ObjectNotFoundError`), and so on —
rather than returning sentinels, so the routes stay free of ``try``/``except``.
This module owns the one place each such error becomes an HTTP status and body,
and :func:`register_exception_handlers` wires them onto the app.

It lives directly under ``api`` (not in a route module) because the mapping spans
both the repository and storage layers and is version-agnostic — an ``api/v2``
reuses it unchanged. The app factory calls :func:`register_exception_handlers`
once, the same way it calls :func:`~mf_ai_service.core.logging.configure_logging`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from fastapi import status
from fastapi.responses import JSONResponse

from mf_ai_service.repository import (
    BatchNotConfirmableError,
    BatchNotFoundError,
    BatchNotProcessableError,
    DuplicateBatchNameError,
)
from mf_ai_service.storage import ObjectNotFoundError

if TYPE_CHECKING:  # type-checker only; FastAPI/Request are used in annotations
    from fastapi import FastAPI, Request


def _error_handler(
    status_code: int, detail_prefix: str
) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    """Build a handler whose body is ``{"detail": "<prefix>: <exc>"}``."""

    async def _handler(_request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=status_code,
            content={"detail": f"{detail_prefix}: {exc}"},
        )

    return _handler


def register_exception_handlers(app: FastAPI) -> None:
    """Register every domain-error → HTTP handler on ``app``.

    Called once from :func:`~mf_ai_service.app.create_app`. Each repository/storage
    domain error is mapped to its status and message here, in one place, so the
    routes raise the error and get a consistent response with no ``try``/``except``
    — a duplicate name into ``409``, a missing batch or file into ``404``.
    """
    app.add_exception_handler(
        BatchNotFoundError,
        _error_handler(status.HTTP_404_NOT_FOUND, "Batch not found"),
    )
    app.add_exception_handler(
        DuplicateBatchNameError,
        _error_handler(status.HTTP_409_CONFLICT, "Batch name already in use"),
    )
    app.add_exception_handler(
        ObjectNotFoundError,
        _error_handler(status.HTTP_404_NOT_FOUND, "File not found"),
    )
    app.add_exception_handler(
        BatchNotProcessableError,
        _error_handler(status.HTTP_409_CONFLICT, "Batch is not processable"),
    )
    app.add_exception_handler(
        BatchNotConfirmableError,
        _error_handler(status.HTTP_409_CONFLICT, "Batch upload is not confirmable"),
    )


__all__ = ["register_exception_handlers"]
