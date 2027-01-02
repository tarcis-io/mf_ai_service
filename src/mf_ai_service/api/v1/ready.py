"""The ``/ready`` route — a readiness probe that checks backend reachability.

Unlike ``/health`` (liveness — deliberately backend-free), readiness answers
"can this instance actually serve a request *right now*", so it does a cheap,
read-only round-trip to each backend the service depends on: Firestore (via the
repository) and Cloud Storage (via the storage). It returns ``200`` when both
answer and ``503`` when either does not — so an orchestrator can keep traffic off
an instance whose credentials are wrong, whose Firestore is unreachable, or any of
whose composite indexes are not built yet (it probes all three, not just the list
index), rather than letting the first real request fail. A transient backend blip
must not recycle a running instance — that is liveness' job (``/health``), which
this is deliberately *not*.

Point a Cloud Run **startup** probe (and/or a readiness gate) here, not the
liveness check. It is a global maintenance-style operation (no ``X-User-Id``).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, status

from mf_ai_service.core.deps import BatchRepositoryDep, BatchStorageDep
from mf_ai_service.schemas import ReadyResponse

# Stable logger name (not __name__); see mf_ai_service.core.logging for the rationale.
logger = logging.getLogger("mf_ai_service.ready")

router = APIRouter(tags=["health"])

__all__ = ["router"]

#: Storage prefix used by the readiness probe's file listing below. An unused
#: prefix holds no files, so the listing is a cheap, empty, side-effect-free
#: round-trip to Cloud Storage. (Firestore is probed by the repository itself, via
#: :meth:`~mf_ai_service.repository.BatchRepository.check_readiness`.)
_PROBE_ID = "__readiness_probe__"


@router.get(
    "/ready",
    response_model=ReadyResponse,
    summary="Readiness check (backend reachability)",
    responses={
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "A backend (Firestore or Cloud Storage) is unreachable"
        },
    },
)
def get_ready(
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> ReadyResponse:
    """Report whether the service can reach its backends (Firestore + Storage).

    Does cheap, read-only probes against each. ``repo.check_readiness()`` runs one
    query per composite index the service depends on — the ``(user_id, created,
    id)``, ``(status, created)`` and ``(status, updated)`` indexes (see the
    README's Persistence section) — so *every* required index is confirmed built,
    not just the one ``GET /batches`` uses; ``storage.list_files`` lists a
    non-existent batch's files, reaching Cloud Storage. All return empty without
    writing anything. Any failure (backend down, bad credentials, or a missing
    index surfacing as ``FAILED_PRECONDITION``) is logged and answered with a
    ``503``; when all answer it returns ``200`` with ``{"status": "ready"}``.
    """
    try:
        repo.check_readiness()
        storage.list_files(_PROBE_ID)
    except Exception as exc:  # any backend error means not ready (then re-raised)
        logger.warning("readiness check failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Service dependencies are not reachable.",
        ) from exc
    return ReadyResponse()
