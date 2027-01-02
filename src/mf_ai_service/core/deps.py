"""Shared FastAPI dependencies — the seam between routes and their backends.

Routes obtain the calling user's id and the batch repository through providers
declared here (via ``Depends``) rather than constructing them inline. This keeps
construction in one place and gives a single spot to decide a dependency's
lifetime. The ``*Dep`` ``Annotated`` aliases let routes write ``user_id:
UserIdDep`` instead of repeating the ``Depends`` wiring.

Because every backend is reached through one of these providers, tests swap in
the in-memory implementations (and fake clients) via
``app.dependency_overrides[provider]`` — so the whole route surface is exercised
with no live Firestore, bucket, or engine. That override seam is why the
providers and client builders below are each their own function.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends, Header, HTTPException, status

from mf_ai_service.core.config import Settings, get_settings
from mf_ai_service.core.engine import (
    get_abundance_processor,
    get_annotation_processor,
)
from mf_ai_service.repository import BatchRepository, FirestoreBatchRepository
from mf_ai_service.storage import BatchStorage, GCSBatchStorage

if TYPE_CHECKING:  # type-checker only; no runtime GCP / engine imports
    from google.cloud.firestore import Client as FirestoreClient
    from google.cloud.storage import Client as StorageClient
    from mf_ai_engine.processors.abundance import AbundanceProcessor
    from mf_ai_engine.processors.annotation import AnnotationProcessor


# Settings are a process singleton (see core.config). This alias lets routes
# write ``settings: SettingsDep`` and keeps the dependency wiring here in deps,
# rather than each route repeating ``Annotated[Settings, Depends(get_settings)]``.
SettingsDep = Annotated[Settings, Depends(get_settings)]


#: Upper bound on the accepted ``X-User-Id`` length. A real id is short (a UUID or
#: similar); the cap mirrors the deliberate bounds on the request id (see
#: :mod:`mf_ai_service.core.context`) and the ``batch_id`` body field (see
#: :mod:`mf_ai_service.schemas.process`), so a pathological multi-KB header can't
#: flow into a Firestore query, every stored document, and every log line. It is
#: *rejected* (422), not truncated: the id is an identity, and silently shortening
#: it could collapse two distinct users into one namespace.
_MAX_USER_ID_LENGTH = 255


def get_user_id(x_user_id: Annotated[str, Header()]) -> str:
    """Return the calling user's id (trimmed) from the ``X-User-Id`` header.

    The service is called by another service that identifies the end user via
    this header, and every batch operation is scoped by this value — so one
    user's batches stay invisible to another. A blank or whitespace-only value
    is rejected with 422 (a missing header is FastAPI's own 422), so a blank id
    can never become a shared namespace that owns batches. A value longer than
    :data:`_MAX_USER_ID_LENGTH` (after trimming) is likewise rejected with 422.
    """
    user_id = x_user_id.strip()
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="X-User-Id header must not be blank.",
        )
    if len(user_id) > _MAX_USER_ID_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"X-User-Id header must be at most {_MAX_USER_ID_LENGTH} "
                "characters."
            ),
        )
    return user_id


UserIdDep = Annotated[str, Depends(get_user_id)]


@lru_cache
def _build_firestore_client(
    project: str | None, database: str
) -> FirestoreClient:  # pragma: no cover - constructs a live client (needs GCP)
    """Build (once per project+database) the Firestore client.

    In its own function so the Firestore library is imported lazily — importing
    this module never pulls it in. ``project`` left ``None`` auto-detects from
    Application Default Credentials.
    """
    from google.cloud import firestore

    if project:
        return firestore.Client(project=project, database=database)
    return firestore.Client(database=database)


def get_batch_repository(
    settings: Annotated[Settings, Depends(get_settings)],
) -> BatchRepository:
    """Return the :class:`~mf_ai_service.repository.BatchRepository`.

    Builds the Firestore-backed repository from settings (database and
    collection name, project auto-detected unless configured).
    """
    client = _build_firestore_client(
        settings.gcp_project, settings.firestore_database
    )
    return FirestoreBatchRepository(
        client, collection=settings.batches_collection
    )


BatchRepositoryDep = Annotated[BatchRepository, Depends(get_batch_repository)]


@lru_cache
def _build_storage_client(
    project: str | None,
) -> StorageClient:  # pragma: no cover - constructs a live client (needs GCP)
    """Build (once per project) the Cloud Storage client.

    In its own function to stay lazily imported, as with
    :func:`_build_firestore_client`. ``project`` left ``None`` auto-detects from
    Application Default Credentials (the shared GCP project — see Settings.gcp_project).
    """
    from google.cloud import storage

    if project:
        return storage.Client(project=project)
    return storage.Client()


def get_batch_storage(
    settings: Annotated[Settings, Depends(get_settings)],
) -> BatchStorage:
    """Return the :class:`~mf_ai_service.storage.BatchStorage`.

    Builds the GCS-backed storage from settings (bucket name, project
    auto-detected unless configured).
    """
    client = _build_storage_client(settings.gcp_project)
    return GCSBatchStorage(client, bucket=settings.storage_bucket)


BatchStorageDep = Annotated[BatchStorage, Depends(get_batch_storage)]


def get_annotation_processor_factory() -> Callable[[], AnnotationProcessor]:
    """Return the process-wide ``AnnotationProcessor`` builder (not the processor).

    A *factory*: resolving this dependency hands back
    :func:`~mf_ai_service.core.engine.get_annotation_processor` unexecuted, so it
    does **not** import the engine — only invoking the returned builder does.
    ``POST /process`` calls the builder only after a batch is claimed, so an
    empty-queue poll never imports the engine; depending on the built processor
    directly would import it even on that nothing-to-do path.
    """
    return get_annotation_processor


#: Factory dependency: a route receives a zero-arg builder and calls it only when it
#: needs the processor. Typed ``Callable[[], Any]`` at the boundary because the engine
#: type is import-deferred here; the provider above carries the precise type.
AnnotationProcessorFactoryDep = Annotated[
    Callable[[], Any], Depends(get_annotation_processor_factory)
]


def get_abundance_processor_factory() -> Callable[[], AbundanceProcessor]:
    """Return the process-wide ``AbundanceProcessor`` builder (not the processor).

    The abundance counterpart of :func:`get_annotation_processor_factory` — same
    import-deferral.
    """
    return get_abundance_processor


AbundanceProcessorFactoryDep = Annotated[
    Callable[[], Any], Depends(get_abundance_processor_factory)
]


__all__ = [
    "SettingsDep",
    "get_user_id",
    "UserIdDep",
    "get_batch_repository",
    "BatchRepositoryDep",
    "get_batch_storage",
    "BatchStorageDep",
    "get_annotation_processor_factory",
    "AnnotationProcessorFactoryDep",
    "get_abundance_processor_factory",
    "AbundanceProcessorFactoryDep",
]
