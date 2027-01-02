"""Tests for the package surface and the application factory."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError

import pytest
from fastapi import FastAPI

import mf_ai_service
from mf_ai_service import app, create_app
from mf_ai_service.core import identity
from mf_ai_service.core.identity import (
    DISPLAY_NAME,
    DISTRIBUTION,
    VERSION_FALLBACK,
    service_identity,
)


def test_public_surface() -> None:
    assert set(mf_ai_service.__all__) == {"app", "create_app", "__version__"}
    assert isinstance(app, FastAPI)
    assert callable(create_app)


def test_version_is_a_string() -> None:
    assert isinstance(mf_ai_service.__version__, str)
    assert mf_ai_service.__version__


def test_create_app_builds_distinct_apps() -> None:
    # The factory returns a fresh instance each call (isolation for tests and
    # alternate entry points), and the module-level `app` is one such instance.
    first = create_app()
    second = create_app()
    assert isinstance(first, FastAPI)
    assert first is not second
    assert isinstance(app, FastAPI)


def test_openapi_schema_is_served_and_lists_the_routes() -> None:
    # The OpenAPI schema is the API's published contract; serving it exercises every
    # route's response_model. A smoke check that it builds (200) and carries the main
    # paths guards against a model that can't be schematised.
    from fastapi.testclient import TestClient

    client = TestClient(create_app())
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    paths = resp.json()["paths"]
    for path in ("/info", "/health", "/ready", "/batches", "/process"):
        assert path in paths


def test_app_metadata_comes_from_identity() -> None:
    # OpenAPI metadata is sourced from the package identity (single source).
    ident = service_identity()
    built = create_app()
    assert built.title == ident.name
    assert built.version == ident.version


def test_create_app_with_explicit_settings_registers_override() -> None:
    # Passing an explicit Settings registers it as a get_settings dependency
    # override (the documented test seam), so routes and the OpenAPI metadata share
    # that one instance; the default create_app() registers no such override.
    from mf_ai_service.core.config import Settings, get_settings

    settings = Settings(name="custom-name")
    built = create_app(settings)
    assert built.dependency_overrides[get_settings]() is settings
    assert built.title == "custom-name"  # metadata reflects the passed settings
    assert get_settings not in create_app().dependency_overrides  # no-settings path


def test_identity_falls_back_for_uninstalled_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When the distribution isn't installed, importlib.metadata raises
    # PackageNotFoundError; service_identity must swallow it and return the fallback
    # identity rather than blow up at import. Force that path, clearing the lru_cache
    # around it so the real (installed) metadata isn't reused.
    def raise_not_found(_name: str) -> object:
        raise PackageNotFoundError

    monkeypatch.setattr(identity, "metadata", raise_not_found)
    service_identity.cache_clear()
    try:
        ident = service_identity()
    finally:
        service_identity.cache_clear()
    assert ident.name == DISTRIBUTION
    assert ident.version == VERSION_FALLBACK == "0.0.0"
    assert ident.display_name == DISPLAY_NAME
    assert ident.description == ""
    assert ident.author == ""
    assert ident.author_email == ""
    assert ident.repository == ""
    assert ident.keywords == ()


def test_identity_coerces_missing_summary_to_empty_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # importlib.metadata's PackageMetadata yields None (not KeyError) for an absent
    # key, so service_identity's `or ""` coerces a missing Summary to "" (and an
    # absent Keywords / Author / Project-URL to empty). A minimal stand-in supplies
    # the __getitem__/get_all surface the reader touches.
    class _FakeMeta:
        def __init__(self) -> None:
            self._data: dict[str, str | None] = {
                "Name": "mf_ai_service",
                "Summary": None,
                "Version": "1.2.3",
            }

        def __getitem__(self, key: str) -> str | None:
            return self._data.get(key)

        def get_all(self, name: str, failobj: object = None) -> object:
            return failobj

    monkeypatch.setattr(identity, "metadata", lambda _name: _FakeMeta())
    service_identity.cache_clear()
    try:
        ident = service_identity()
    finally:
        service_identity.cache_clear()
    assert ident.description == ""  # missing Summary coerced to ""
    assert ident.name == "mf_ai_service"
    assert ident.version == "1.2.3"
    assert ident.keywords == ()
    assert ident.author == ""
    assert ident.author_email == ""
    assert ident.repository == ""
