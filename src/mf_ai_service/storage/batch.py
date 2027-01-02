"""The :class:`BatchStorage` contract, its :class:`StoredFile` value type, and error.

Batch files live under one folder per batch (``<batch id>/<filename>``) in an
object store. The contract/backend split is described in the package docstring
(:mod:`mf_ai_service.storage`); the Cloud Storage implementation (the default)
lives in :mod:`mf_ai_service.storage.gcs` and the in-memory one that backs the
tests in :mod:`mf_ai_service.storage.memory`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import BinaryIO, Protocol, TextIO, runtime_checkable


class ObjectNotFoundError(Exception):
    """Raised when a batch file does not exist in storage."""


@dataclass(frozen=True, slots=True)
class StoredFile:
    """Metadata for one stored batch file (storage-agnostic).

    ``filename`` is the bare name within the batch (not the full
    ``<batch id>/<filename>`` key). A frozen value object: it is built from a
    backend listing and only ever read, never mutated.
    """

    filename: str
    size: int
    content_type: str
    updated: datetime | None


@runtime_checkable
class BatchStorage(Protocol):
    """Object-store contract for a batch's uploaded files.

    Objects are addressed by ``(batch_id, filename)`` and stored under the
    batch's folder. :meth:`delete_batch` removes the whole folder.
    """

    def signed_upload_url(self, batch_id: str, filename: str) -> str:
        """Return a short-lived URL the caller ``PUT``s the file's bytes to.

        The create endpoint hands these back so the client uploads each input
        directly to the object store, rather than streaming bytes through the
        service. The URL authorises writing exactly ``<batch_id>/<filename>`` and
        expires after a short, fixed window; a client that wants the stored
        object to carry a content type sets the ``Content-Type`` header on the
        ``PUT``. The service never sees the bytes — it confirms the upload later
        via :meth:`list_files` (see the ``/batches/{id}/complete`` route).
        """

    def signed_upload_urls(
        self, batch_id: str, filenames: Iterable[str]
    ) -> dict[str, str]:
        """Return ``{filename: signed PUT URL}`` for several files at once.

        The create endpoint mints one URL per required file; this signs the whole
        set in one call so any signing credentials are resolved **once** rather
        than per file (see :class:`GCSBatchStorage`, where that resolution is a
        live round-trip). Each URL carries the same guarantees as
        :meth:`signed_upload_url`.
        """

    def upload(
        self,
        batch_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        """Store ``data`` as ``<batch_id>/<filename>`` (overwriting).

        For small, fully-in-memory server-side writes. A large output streams
        through :meth:`upload_stream` instead; client uploads go straight to the
        object store through a :meth:`signed_upload_url`, not through here.
        """

    def upload_stream(
        self,
        batch_id: str,
        filename: str,
        stream: BinaryIO,
        *,
        content_type: str | None = None,
    ) -> None:
        """Store the bytes read from ``stream`` as ``<batch_id>/<filename>``.

        The streaming counterpart to :meth:`upload`, for a large server-side
        output (the processing pipeline's ``massflowai.xlsx``): the backend reads
        ``stream`` incrementally rather than the caller first materialising the
        whole payload as one ``bytes``. ``stream`` is read from its current
        position to EOF, so the caller rewinds it first if needed.
        """

    def list_files(self, batch_id: str) -> list[StoredFile]:
        """Return metadata for every file stored under ``<batch_id>/``.

        Each :class:`StoredFile` carries the bare filename. An empty list if the
        batch has no stored files (e.g. its upload has not finished or failed).

        Ordered lexicographically by ``filename`` — a stable, backend-independent
        order clients can rely on. The folder is just an object-store prefix, so
        it may hold more than this batch's required files (another service can
        write there too); a filename sort is deterministic however many files are
        present and whoever wrote them, where arrival/insertion order is not.
        """

    def total_size(self, batch_ids: Iterable[str]) -> int:
        """Return the combined byte size of every stored file across ``batch_ids``.

        Summed live from storage — like :meth:`list_files`, so a batch mid-upload
        contributes only the bytes present — across the given batches, and ``0`` for
        an empty ``batch_ids``. Backs ``GET /batches/summary``'s ``storage_bytes``
        over a user's whole batch set. A backend may satisfy it concurrently (the
        Cloud Storage one does), since different batches' files live under unrelated
        prefixes with no single listable parent.
        """

    def download(self, batch_id: str, filename: str) -> bytes:
        """Return the bytes of ``<batch_id>/<filename>``.

        Raises :class:`ObjectNotFoundError` if no such file exists. Loads the
        whole object into memory; for a potentially large input parsed row by
        row, prefer :meth:`open_input`.
        """

    def open_input(self, batch_id: str, filename: str) -> TextIO:
        """Open ``<batch_id>/<filename>`` as a UTF-8 text stream for reading.

        Returns a text stream — usable as a context manager, so the caller closes
        it (e.g. via ``with``) — that decodes the object as UTF-8 incrementally,
        tolerating a leading BOM, and is opened with ``newline=""`` for the
        ``csv`` module. A large input can thus be parsed without ever holding the
        whole file in memory as one string (unlike :meth:`download`). The
        processing pipeline reads its input tables this way.

        Raises :class:`ObjectNotFoundError` if no such file exists — best effort,
        since a backend may surface a missing object only on the first read.
        """

    def delete_batch(self, batch_id: str) -> None:
        """Delete every object under ``<batch_id>/``.

        A no-op if the batch has no stored files, so it is safe to call for a
        batch whose upload never ran or already errored.
        """


__all__ = [
    "BatchStorage",
    "StoredFile",
    "ObjectNotFoundError",
]
