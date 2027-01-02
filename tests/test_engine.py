"""Tests for the mf_ai_engine metadata seam."""

from __future__ import annotations

from mf_ai_engine import metadata as engine_meta

from mf_ai_service.core.engine import engine_metadata


def test_engine_metadata_returns_the_engine_metadata() -> None:
    # The seam returns mf_ai_engine's own metadata object — the engine's single
    # source of truth — rather than anything the service defines itself.
    assert engine_metadata() is engine_meta


def test_engine_metadata_is_cached() -> None:
    # Cached (lru_cache) so the engine metadata is resolved once per process and
    # reused, matching the processor builders in the same seam.
    engine_metadata.cache_clear()
    try:
        first = engine_metadata()
        assert engine_metadata() is first
        assert engine_metadata.cache_info().hits >= 1
    finally:
        engine_metadata.cache_clear()
