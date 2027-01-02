"""mf_ai_service

MassFlow AI Service - A FastAPI service for metabolomics batch processing
powered by the MassFlow AI Engine.

The public surface is intentionally small:

    from mf_ai_service import app          # the ASGI application
    from mf_ai_service import create_app   # the application factory

The application is assembled by :func:`create_app` (see
:mod:`mf_ai_service.app`); ``app`` is a ready-to-serve instance for ``uvicorn
mf_ai_service:app``.
"""

from __future__ import annotations

from mf_ai_service.app import app, create_app
from mf_ai_service.core import __version__

__all__ = ["app", "create_app", "__version__"]
