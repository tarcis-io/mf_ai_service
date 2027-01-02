"""In-memory :class:`~mf_ai_service.storage.BatchStorage` implementation.

A dict-backed object store for tests and local runs. It lives in its own module —
not re-exported from the :mod:`mf_ai_service.storage` package surface — so
production code reaches for a real backend (Cloud Storage) and never this test
double by accident. Tests import it explicitly from here.
"""

from __future__ import annotations

import io
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, TextIO

from mf_ai_service.storage.batch import ObjectNotFoundError, StoredFile


@dataclass(frozen=True, slots=True)
class _StoredObject:
    """One object held by :class:`InMemoryBatchStorage` — bytes plus metadata.

    Bundles an object's bytes, content type, and write time in a single record,
    so the in-memory store is one dict keyed by ``(batch_id, filename)`` rather
    than three parallel dicts that each mutator would have to keep in step.
    """

    data: bytes
    content_type: str
    updated: datetime


class InMemoryBatchStorage:
    """A dict-backed :class:`BatchStorage` for tests and local runs.

    One :class:`_StoredObject` per file, keyed by ``(batch_id, filename)``,
    holding its bytes, content type, and write time. A lock guards the store so a
    server-side write and a delete don't race.
    """

    #: Prefix of the fake upload URLs. Not a real endpoint — the in-memory store
    #: has nowhere to PUT — but a stable, assertable shape for tests and local
    #: runs, and visibly distinct from a real GCS signed URL.
    _UPLOAD_URL_PREFIX = "memory://upload/"

    def __init__(self) -> None:
        self._objects: dict[tuple[str, str], _StoredObject] = {}
        self._lock = threading.Lock()

    def signed_upload_url(self, batch_id: str, filename: str) -> str:
        return f"{self._UPLOAD_URL_PREFIX}{batch_id}/{filename}"

    def signed_upload_urls(
        self, batch_id: str, filenames: Iterable[str]
    ) -> dict[str, str]:
        return {
            filename: self.signed_upload_url(batch_id, filename)
            for filename in filenames
        }

    def upload(
        self,
        batch_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        with self._lock:
            self._objects[(batch_id, filename)] = _StoredObject(
                data=data,
                content_type=content_type or "application/octet-stream",
                updated=datetime.now(UTC),
            )

    def upload_stream(
        self,
        batch_id: str,
        filename: str,
        stream: BinaryIO,
        *,
        content_type: str | None = None,
    ) -> None:
        # The in-memory double has nowhere to stream to, so read the stream fully
        # and store the bytes — honouring the same contract as the GCS backend.
        self.upload(batch_id, filename, stream.read(), content_type=content_type)

    def list_files(self, batch_id: str) -> list[StoredFile]:
        with self._lock:
            files = [
                StoredFile(
                    filename=filename,
                    size=len(obj.data),
                    content_type=obj.content_type,
                    updated=obj.updated,
                )
                for (bid, filename), obj in self._objects.items()
                if bid == batch_id
            ]
        # Sort by filename so both backends share one stable order (GCS lists
        # lexicographically); see the BatchStorage.list_files contract.
        return sorted(files, key=lambda f: f.filename)

    def total_size(self, batch_ids: Iterable[str]) -> int:
        # Sum the bytes of every stored object belonging to the given batches in one
        # pass over the backing dict under the lock — no per-batch call, unlike the
        # GCS backend's fan-out — honouring the same total_size contract. The ids go
        # into a set so the single pass is O(objects), not O(objects x batches).
        wanted = set(batch_ids)
        with self._lock:
            return sum(
                len(obj.data)
                for (bid, _filename), obj in self._objects.items()
                if bid in wanted
            )

    def download(self, batch_id: str, filename: str) -> bytes:
        with self._lock:
            try:
                return self._objects[(batch_id, filename)].data
            except KeyError as exc:
                raise ObjectNotFoundError(f"{batch_id}/{filename}") from exc

    def open_input(self, batch_id: str, filename: str) -> TextIO:
        with self._lock:
            obj = self._objects.get((batch_id, filename))
        if obj is None:
            raise ObjectNotFoundError(f"{batch_id}/{filename}")
        # Mirror the GCS reader: a BOM-tolerant UTF-8 text stream with newline=""
        # for csv. Closing the wrapper (the caller's ``with``) closes the BytesIO.
        return io.TextIOWrapper(
            io.BytesIO(obj.data), encoding="utf-8-sig", newline=""
        )

    def delete_batch(self, batch_id: str) -> None:
        with self._lock:
            for key in [k for k in self._objects if k[0] == batch_id]:
                del self._objects[key]

    # --- test helpers (not part of the Protocol) ----------------------------

    def files_for(self, batch_id: str) -> dict[str, bytes]:
        """Return ``{filename: data}`` currently stored for ``batch_id``."""
        with self._lock:
            return {
                filename: obj.data
                for (bid, filename), obj in self._objects.items()
                if bid == batch_id
            }


__all__ = ["InMemoryBatchStorage"]
