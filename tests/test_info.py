"""Tests for the /info endpoint."""

from __future__ import annotations

import inspect

from fastapi.testclient import TestClient
from mf_ai_engine import metadata as engine_meta

import mf_ai_service
from mf_ai_service.core.identity import service_identity

# The field set every component block carries (service and engine alike).
_FIELDS = {
    "name",
    "display_name",
    "version",
    "description",
    "author",
    "author_email",
    "repository",
    "keywords",
}


def test_info_returns_both_components_with_the_full_field_set(
    client: TestClient,
) -> None:
    resp = client.get("/info")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"mf_ai_service", "mf_ai_engine"}
    assert set(body["mf_ai_service"]) == _FIELDS
    assert set(body["mf_ai_engine"]) == _FIELDS


def test_info_service_block_matches_package_identity(client: TestClient) -> None:
    # The service block is read from the installed package metadata (via
    # service_identity), with the display name fixed in code. Assert the route
    # passes that through faithfully rather than hard-coding install-specific
    # values, and pin the two non-metadata constants.
    identity = service_identity()
    block = client.get("/info").json()["mf_ai_service"]
    assert block == {
        "name": identity.name,
        "display_name": identity.display_name,
        "version": identity.version,
        "description": identity.description,
        "author": identity.author,
        "author_email": identity.author_email,
        "repository": identity.repository,
        "keywords": list(identity.keywords),
    }
    assert block["name"] == "mf_ai_service"
    assert block["display_name"] == "MassFlow AI Service"


def test_info_service_version_is_the_package_version(client: TestClient) -> None:
    # The reported service version is the package's single source of truth.
    body = client.get("/info").json()
    assert body["mf_ai_service"]["version"] == mf_ai_service.__version__


def test_info_engine_block_matches_engine_metadata(client: TestClient) -> None:
    # The engine block is read straight from mf_ai_engine.metadata — the engine's
    # own single source of truth — so the service can't misreport the engine build.
    block = client.get("/info").json()["mf_ai_engine"]
    assert block == {
        "name": engine_meta.name,
        "display_name": engine_meta.display_name,
        "version": engine_meta.version,
        "description": engine_meta.description,
        "author": engine_meta.author,
        "author_email": engine_meta.author_email,
        "repository": engine_meta.repository,
        "keywords": list(engine_meta.keywords),
    }


def test_info_route_is_sync() -> None:
    # Pins that /info stays sync (rationale in info.py).
    from mf_ai_service.api.v1.info import get_info

    assert not inspect.iscoroutinefunction(get_info)
