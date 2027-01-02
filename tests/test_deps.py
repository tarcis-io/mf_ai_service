"""Tests for the shared FastAPI dependencies."""

from __future__ import annotations

import pytest

from mf_ai_service.core import deps
from mf_ai_service.core.config import Settings
from mf_ai_service.repository import BatchRepository, FirestoreBatchRepository
from mf_ai_service.storage import BatchStorage, GCSBatchStorage


def test_get_batch_repository_builds_firestore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The provider builds the Firestore-backed repository from settings, using
    # the configured collection — without opening a live connection (the client
    # builder is patched).
    captured: dict[str, object] = {}

    def fake_client(project: str | None, database: str) -> object:
        captured["project"] = project
        captured["database"] = database
        return object()  # stand-in Firestore client

    monkeypatch.setattr(deps, "_build_firestore_client", fake_client)

    settings = Settings(
        gcp_project="proj-x",
        firestore_database="db-x",
        batches_collection="my_batches",
    )
    repo = deps.get_batch_repository(settings)

    assert isinstance(repo, FirestoreBatchRepository)
    assert isinstance(repo, BatchRepository)  # satisfies the contract
    assert captured == {"project": "proj-x", "database": "db-x"}
    assert repo._collection_name == "my_batches"


def test_get_batch_storage_builds_gcs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The provider builds the GCS-backed storage from settings, using the
    # configured bucket and the (shared) GCP project — without a live client.
    captured: dict[str, object] = {}

    def fake_client(project: str | None) -> object:
        captured["project"] = project
        return object()  # stand-in Storage client

    monkeypatch.setattr(deps, "_build_storage_client", fake_client)

    settings = Settings(gcp_project="proj-x", storage_bucket="my-bucket")
    storage = deps.get_batch_storage(settings)

    assert isinstance(storage, GCSBatchStorage)
    assert isinstance(storage, BatchStorage)  # satisfies the contract
    assert captured == {"project": "proj-x"}
    assert storage._bucket_name == "my-bucket"


def test_get_user_id_rejects_blank() -> None:
    # Direct unit check of the header dependency's trim-and-reject behaviour.
    from fastapi import HTTPException

    assert deps.get_user_id("  user-1  ") == "user-1"
    with pytest.raises(HTTPException) as exc:
        deps.get_user_id("   ")
    assert exc.value.status_code == 422


def test_get_user_id_preserves_internal_whitespace() -> None:
    # Only leading/trailing whitespace is trimmed; whitespace *inside* the id is
    # part of it and kept verbatim. The trim guards against a blank id becoming a
    # shared namespace — it is not a normaliser, so it must not collapse or alter
    # an interior space.
    assert deps.get_user_id("  a b  ") == "a b"


def test_get_user_id_at_max_length_is_allowed() -> None:
    # The boundary value is accepted: the cap bounds a pathological multi-KB
    # header, not a realistic id.
    user_id = "u" * deps._MAX_USER_ID_LENGTH
    assert deps.get_user_id(user_id) == user_id


def test_get_user_id_rejects_overlong() -> None:
    # One past the cap is a 422 (measured after trimming), mirroring the deliberate
    # bounds on the request id and the batch_id body field — an over-long id never
    # reaches a Firestore query, a stored document, or a log line.
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        deps.get_user_id("u" * (deps._MAX_USER_ID_LENGTH + 1))
    assert exc.value.status_code == 422


def test_processor_factories_return_the_builders_without_importing_the_engine() -> None:
    # The POST /process factory deps hand the route the engine-processor *builders*
    # unexecuted — resolving them imports nothing; the route calls them only after a
    # batch is claimed. Each returns the real builder from core.engine, by identity,
    # so the (otherwise route-overridden) provider bodies are exercised here too.
    from mf_ai_service.core import engine

    assert deps.get_annotation_processor_factory() is engine.get_annotation_processor
    assert deps.get_abundance_processor_factory() is engine.get_abundance_processor
