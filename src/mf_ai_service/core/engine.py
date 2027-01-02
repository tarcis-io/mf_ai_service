"""The mf_ai_engine seam — the one place the service reaches into the engine.

Exposes the engine's metadata (for ``GET /info``) and the processors the processing
pipeline runs (the annotation and abundance processors). ``mf_ai_engine`` is imported
inside the functions (never at module load), so importing the app does not pull in
the engine or its heavier dependencies until a feature actually needs them.

The processor builders are cached (``lru_cache``), so each processor is built once
and shared by every request and background job in the process — process-wide
singletons used concurrently (the ``/process`` pipeline runs in a worker thread /
background task). The engine's processors are therefore **required to be stateless
and thread-safe**; that is a contract on ``mf_ai_engine`` this seam relies on, not
something the service enforces.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # type-checker only; no runtime engine import
    from mf_ai_engine.processors.abundance import AbundanceProcessor
    from mf_ai_engine.processors.annotation import AnnotationProcessor


@lru_cache
def engine_metadata() -> Any:
    """Return ``mf_ai_engine.metadata`` — the engine's identity.

    The engine's own metadata object: its attributes (``name``, ``display_name``,
    ``version``, ``description``, ``author``, ``author_email``, ``repository``,
    ``keywords``) are read by the ``GET /info`` response model. Cached (like the
    processor builders below): the engine metadata is fixed for the life of the
    process, so it is imported once on the first ``GET /info`` and reused rather
    than re-imported per request. Typed ``Any`` at this import-deferred boundary,
    as with the processor factories in :mod:`mf_ai_service.core.deps`.
    """
    from mf_ai_engine import metadata

    return metadata


@lru_cache
def get_annotation_processor() -> AnnotationProcessor:  # pragma: no cover - real engine
    """Return the process-wide ``AnnotationProcessor``, built once (it's stateless).

    Tests override this via ``app.dependency_overrides``, so its body (the real
    engine build) isn't exercised in-suite — hence the ``no cover`` pragma.
    """
    from mf_ai_engine.processors.annotation import AnnotationProcessor

    return AnnotationProcessor()


@lru_cache
def get_abundance_processor() -> AbundanceProcessor:  # pragma: no cover - real engine
    """Return the process-wide ``AbundanceProcessor``, built once (it's stateless).

    As with :func:`get_annotation_processor`, tests override this via
    ``app.dependency_overrides``, so its body (the real engine build) isn't
    exercised in-suite — hence the ``no cover`` pragma.
    """
    from mf_ai_engine.processors.abundance import AbundanceProcessor

    return AbundanceProcessor()


__all__ = [
    "engine_metadata",
    "get_annotation_processor",
    "get_abundance_processor",
]
