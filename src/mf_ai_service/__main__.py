"""Console entry point: run the service with uvicorn.

Enables both ``python -m mf_ai_service`` and the ``mf-ai-service`` script declared in
``pyproject.toml``. Host and port come from
:class:`~mf_ai_service.core.config.Settings` (overridable via ``MF_AI_SERVICE_HOST`` /
``MF_AI_SERVICE_PORT``).
"""

from __future__ import annotations

import uvicorn

from mf_ai_service.core.config import get_settings


def main() -> None:
    """Start the ASGI server."""
    settings = get_settings()
    uvicorn.run("mf_ai_service:app", host=settings.host, port=settings.port)


if __name__ == "__main__":  # pragma: no cover - thin CLI wrapper
    main()
