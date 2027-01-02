"""Persistence seam for domain entities.

The ``repository`` package defines the storage *contract* (a ``Protocol``) and
its errors, and the Firestore implementation (the default). Routes depend on the
contract (via ``Depends``), never on a concrete backend, so the HTTP layer is
unaware of how batches are stored and a new backend can be added without touching
the routes.

The in-memory implementation used by tests and local runs lives in
:mod:`mf_ai_service.repository.memory` and is deliberately **not** re-exported
here, so production code imports a real backend and never reaches the test double
by accident.
"""

from __future__ import annotations

from mf_ai_service.repository.batch import (
    DEFAULT_LIST_LIMIT,
    IN_PROGRESS_STATUSES,
    TIMEOUT_SWEEP_LIMIT,
    BatchNotConfirmableError,
    BatchNotFoundError,
    BatchNotProcessableError,
    BatchRepository,
    DuplicateBatchNameError,
)
from mf_ai_service.repository.firestore import FirestoreBatchRepository

__all__ = [
    "BatchRepository",
    "BatchNotFoundError",
    "DuplicateBatchNameError",
    "BatchNotProcessableError",
    "BatchNotConfirmableError",
    "FirestoreBatchRepository",
    "IN_PROGRESS_STATUSES",
    "DEFAULT_LIST_LIMIT",
    "TIMEOUT_SWEEP_LIMIT",
]
