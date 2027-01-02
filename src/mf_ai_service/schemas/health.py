"""Schemas for the liveness (``/health``) and readiness (``/ready``) probes."""

from __future__ import annotations

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """Liveness payload returned by ``GET /health``."""

    status: str = Field(
        default="ok",
        description="Liveness indicator; always 'ok' when the service is up.",
        examples=["ok"],
    )


class ReadyResponse(BaseModel):
    """Readiness payload returned by ``GET /ready`` when the backends are reachable.

    A ``200`` with this body means the service reached both Firestore and Cloud
    Storage; an unreachable backend is a ``503`` instead (see the ``/ready`` route).
    """

    status: str = Field(
        default="ready",
        description="Readiness indicator; 'ready' when the backends are reachable.",
        examples=["ready"],
    )


__all__ = ["HealthResponse", "ReadyResponse"]
