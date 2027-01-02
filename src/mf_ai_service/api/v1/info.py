"""The ``/info`` route — service and engine identity.

Reports the identity of both ``mf_ai_service`` and the :mod:`mf_ai_engine` it runs
against, each read from its single source of truth — the service's installed
package metadata (:func:`~mf_ai_service.core.identity.service_identity`) and the
engine's own ``mf_ai_engine.metadata`` (via
:func:`~mf_ai_service.core.engine.engine_metadata`) — so the reported build can't
drift from the deployed one. Both sources are cached, so neither is re-read per
request.
"""

from __future__ import annotations

from fastapi import APIRouter

from mf_ai_service.core.engine import engine_metadata
from mf_ai_service.core.identity import service_identity
from mf_ai_service.schemas import ComponentInfo, InfoResponse

router = APIRouter(tags=["info"])

__all__ = ["router"]


# Stays sync (not async like /health): engine_metadata() lazily imports mf_ai_engine
# on its first call, a potentially heavy import that would block the event loop if
# awaited — so it belongs in FastAPI's threadpool.
@router.get("/info", response_model=InfoResponse, summary="Service and engine info")
def get_info() -> InfoResponse:
    """Report the identity of the service and the mf_ai_engine in use."""
    return InfoResponse(
        mf_ai_service=ComponentInfo.model_validate(service_identity()),
        mf_ai_engine=ComponentInfo.model_validate(engine_metadata()),
    )
