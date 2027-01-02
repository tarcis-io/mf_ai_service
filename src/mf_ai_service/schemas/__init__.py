"""API schemas — the typed request/response contracts for the HTTP API.

Keeping the models in their own package (rather than inline in the routes) means
the API surface is documented and validated from a single source, and new
endpoints reuse or extend these models instead of passing around loose dicts.
One module per resource keeps the contracts easy to find as the surface grows.
"""

from __future__ import annotations

from mf_ai_service.schemas.batch import (
    BatchCreatedResponse,
    BatchCreateRequest,
    BatchFileResponse,
    BatchPage,
    BatchResponse,
    BatchSummaryResponse,
    BatchUpdateRequest,
)
from mf_ai_service.schemas.health import HealthResponse, ReadyResponse
from mf_ai_service.schemas.info import ComponentInfo, InfoResponse
from mf_ai_service.schemas.process import ProcessRequest

__all__ = [
    "ComponentInfo",
    "InfoResponse",
    "HealthResponse",
    "ReadyResponse",
    "BatchCreateRequest",
    "BatchCreatedResponse",
    "BatchUpdateRequest",
    "BatchResponse",
    "BatchPage",
    "BatchSummaryResponse",
    "BatchFileResponse",
    "ProcessRequest",
]
