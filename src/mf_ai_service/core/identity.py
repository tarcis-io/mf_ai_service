"""The service's own identity, read once from the installed package metadata.

``pyproject.toml`` is the single source of truth; :func:`importlib.metadata.metadata`
reads the installed distribution's recorded metadata. :func:`service_identity`
caches the parsed result, so the ``METADATA`` file is read once per process rather
than on every request. Both the package ``__version__`` and the ``GET /info``
endpoint consume it, and :mod:`mf_ai_service.core.config` uses it to backfill
``Settings``.
"""

from __future__ import annotations

from dataclasses import dataclass
from email.utils import getaddresses
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, metadata
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # type-checker only; used just in annotations
    from importlib.metadata import PackageMetadata

#: The installed distribution name (matches ``[project].name`` in pyproject).
DISTRIBUTION = "mf_ai_service"

#: Human-facing name. pyproject has no display-name field, so it is defined here
#: as the single source (the package metadata supplies every other field).
DISPLAY_NAME = "MassFlow AI Service"

#: Fallback version for an uninstalled source tree (mirrors mf_ai_engine's
#: behaviour). Seen only when the package has not been installed.
VERSION_FALLBACK = "0.0.0"


@dataclass(frozen=True)
class ServiceIdentity:
    """The service's identity, as reported by ``GET /info``.

    Mirrors the field set of ``mf_ai_engine.metadata`` so both halves of the
    ``/info`` response share one shape (see the ``ComponentInfo`` schema).
    """

    name: str
    display_name: str
    version: str
    description: str
    author: str
    author_email: str
    repository: str
    keywords: tuple[str, ...]


@lru_cache
def service_identity() -> ServiceIdentity:
    """Return the service's identity from the installed package metadata.

    Cached (``lru_cache``): the distribution's ``METADATA`` is parsed once per
    process, not on every ``GET /info``. For an uninstalled source tree the
    metadata is unavailable, so a minimal identity (name, display name and the
    ``0.0.0`` fallback version) is returned rather than raising — importing the
    package never fails just because it has not been ``pip install``-ed.
    """
    try:
        meta = metadata(DISTRIBUTION)
    except PackageNotFoundError:
        return ServiceIdentity(
            name=DISTRIBUTION,
            display_name=DISPLAY_NAME,
            version=VERSION_FALLBACK,
            description="",
            author="",
            author_email="",
            repository="",
            keywords=(),
        )
    author, author_email = _first_author(meta)
    return ServiceIdentity(
        name=meta["Name"],
        display_name=DISPLAY_NAME,
        version=meta["Version"],
        # __getitem__ yields None (not KeyError) for an absent key, so `or ""`
        # coerces a missing Summary to a plain string.
        description=meta["Summary"] or "",
        author=author,
        author_email=author_email,
        repository=_project_url(meta, "Repository"),
        keywords=_keywords(meta),
    )


def _first_author(meta: PackageMetadata) -> tuple[str, str]:
    """``(name, email)`` of the first author, parsed from the metadata.

    pyproject ``authors`` entries carrying an email are recorded as an RFC 5322
    ``Author-email`` header (``Name <email>``, comma-separated when several), so
    :func:`email.utils.getaddresses` splits it and the first pair is the first
    author. The plain ``Author`` header is a fallback for the name when the
    ``Author-email`` carries no display name.
    """
    addresses = getaddresses([meta["Author-email"] or ""])
    name, email = addresses[0] if addresses else ("", "")
    return name or (meta["Author"] or ""), email


def _keywords(meta: PackageMetadata) -> tuple[str, ...]:
    """The ``keywords`` tuple (metadata stores them comma-joined)."""
    return tuple(kw for kw in (meta["Keywords"] or "").split(",") if kw)


def _project_url(meta: PackageMetadata, label: str) -> str:
    """The URL of the ``[project.urls]`` entry labelled ``label`` (``""`` if none).

    ``Project-URL`` metadata lines read ``"<label>, <url>"``; the label is matched
    case-insensitively.
    """
    for raw in meta.get_all("Project-URL") or []:
        entry_label, _, url = str(raw).partition(",")
        if entry_label.strip().casefold() == label.casefold():
            return url.strip()
    return ""


#: The service version — the single source of truth, re-exported as
#: ``mf_ai_service.__version__``. Read once at import from the package metadata.
__version__ = service_identity().version

__all__ = [
    "DISTRIBUTION",
    "DISPLAY_NAME",
    "VERSION_FALLBACK",
    "ServiceIdentity",
    "service_identity",
    "__version__",
]
