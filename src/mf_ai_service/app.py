"""The FastAPI application factory.

:func:`create_app` builds a fresh app: it reads configuration, sets the OpenAPI
metadata from it, registers exception handlers, and mounts the versioned router.
``app`` is the conventional module-level instance for ``uvicorn mf_ai_service:app``.
"""

from __future__ import annotations

from fastapi import FastAPI

from mf_ai_service.api.errors import register_exception_handlers
from mf_ai_service.api.middleware import RequestIdMiddleware
from mf_ai_service.api.v1 import router as v1_router
from mf_ai_service.core.config import Settings, get_settings
from mf_ai_service.core.logging import configure_logging


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and return a configured FastAPI application.

    Parameters
    ----------
    settings:
        Optional settings. Defaults to the cached process settings from
        :func:`get_settings`; pass an explicit instance (e.g. in tests) and it
        is also registered as a ``get_settings`` dependency override, so routes
        and the OpenAPI metadata share the one instance.
    """
    resolved = settings or get_settings()

    # Make the service's background-job loggers actually emit: uvicorn leaves the
    # root logger without a handler, which drops INFO records. The format (text vs
    # json) comes from settings. Idempotent, so building several apps (tests,
    # reload) configures logging only once (the first build fixes the format).
    configure_logging(json_format=resolved.log_format == "json")

    app = FastAPI(
        title=resolved.name,
        description=resolved.description,
        version=resolved.version,
    )

    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: resolved

    # Tag every request with a correlation id (and echo it back), so request-time
    # and post-response background-job logs can be traced together. Registered
    # before the routers so it wraps the whole request.
    app.add_middleware(RequestIdMiddleware)

    # Map the repository's and storage's domain errors to HTTP status codes in one
    # place (mf_ai_service.api.errors), so the routes stay free of try/except.
    # (CORS / timing middleware would be registered alongside the request-id one.)
    register_exception_handlers(app)

    app.include_router(v1_router)

    return app


app = create_app()
