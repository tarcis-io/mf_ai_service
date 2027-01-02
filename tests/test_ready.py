"""Tests for the /ready readiness probe.

Unlike /health, readiness reaches both backends, so these drive it against the
in-memory repository and storage (reachable → 200) and against doubles whose
probe read raises (unreachable → 503), covering both the success and the
dependency-down paths without any GCP access.
"""

from __future__ import annotations

import inspect

from fastapi.testclient import TestClient

from mf_ai_service import create_app
from mf_ai_service.core.deps import get_batch_repository, get_batch_storage
from mf_ai_service.repository.memory import InMemoryBatchRepository
from mf_ai_service.storage import StoredFile
from mf_ai_service.storage.memory import InMemoryBatchStorage


def _ready_client(
    repo: InMemoryBatchRepository, storage: InMemoryBatchStorage
) -> TestClient:
    app = create_app()
    app.dependency_overrides[get_batch_repository] = lambda: repo
    app.dependency_overrides[get_batch_storage] = lambda: storage
    return TestClient(app)


class _UnreachableRepository(InMemoryBatchRepository):
    """A repository whose readiness probe fails (Firestore unreachable)."""

    def check_readiness(self) -> None:
        raise RuntimeError("firestore unreachable")


class _UnreachableStorage(InMemoryBatchStorage):
    """A storage whose readiness probe read fails (bucket unreachable)."""

    def list_files(self, *args: object, **kwargs: object) -> list[StoredFile]:
        raise RuntimeError("bucket unreachable")


def test_ready_returns_200_when_backends_reachable() -> None:
    client = _ready_client(InMemoryBatchRepository(), InMemoryBatchStorage())
    resp = client.get("/ready")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ready"}


def test_ready_needs_no_user_header() -> None:
    # A global ops probe: it takes no X-User-Id and still answers.
    client = _ready_client(InMemoryBatchRepository(), InMemoryBatchStorage())
    assert client.get("/ready").status_code == 200


def test_ready_503_when_firestore_unreachable() -> None:
    client = _ready_client(_UnreachableRepository(), InMemoryBatchStorage())
    resp = client.get("/ready")
    assert resp.status_code == 503
    assert "not reachable" in resp.json()["detail"].lower()


def test_ready_503_when_storage_unreachable() -> None:
    # The repository probe succeeds, so this also proves storage is probed after it
    # (both backends are checked, not just the first).
    client = _ready_client(InMemoryBatchRepository(), _UnreachableStorage())
    assert client.get("/ready").status_code == 503


def test_ready_route_is_sync() -> None:
    # Like the other backend routes it is plain `def` (blocking backend reads run
    # in FastAPI's threadpool), not `async def`.
    from mf_ai_service.api.v1.ready import get_ready

    assert not inspect.iscoroutinefunction(get_ready)
