"""Object storage seam for batch file uploads.

Defines the :class:`BatchStorage` contract (a ``Protocol``) and its Google Cloud
Storage implementation (the default); routes depend on the contract, never a
concrete backend.

The in-memory implementation used by tests and local runs lives in
:mod:`mf_ai_service.storage.memory` and is deliberately **not** re-exported here,
so production code imports a real backend and never reaches the test double by
accident.
"""

from __future__ import annotations

from mf_ai_service.storage.batch import (
    BatchStorage,
    ObjectNotFoundError,
    StoredFile,
)
from mf_ai_service.storage.gcs import GCSBatchStorage

__all__ = [
    "BatchStorage",
    "GCSBatchStorage",
    "StoredFile",
    "ObjectNotFoundError",
]
