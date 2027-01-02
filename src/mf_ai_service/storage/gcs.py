"""Google Cloud Storage-backed :class:`~mf_ai_service.storage.BatchStorage`.

One folder per batch: objects are written at ``<batch id>/<filename>`` within
the configured bucket. ``google-cloud-storage`` is only used through the passed
client, so importing this module never requires the library (the client is
built in :mod:`mf_ai_service.core.deps`).
"""

from __future__ import annotations

from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from itertools import batched
from typing import TYPE_CHECKING

from mf_ai_service.storage.batch import ObjectNotFoundError, StoredFile

if TYPE_CHECKING:  # type-checker only; no runtime Storage import
    from typing import BinaryIO, TextIO

    from google.cloud.storage import Client

#: How long a signed upload URL stays valid. Long enough for a client to upload a
#: file, short enough that a leaked URL is not a lasting write grant.
_UPLOAD_URL_TTL = timedelta(minutes=15)

#: Objects deleted per batched request when clearing a batch folder. The Cloud
#: Storage JSON API caps a batch at 100 sub-requests, so deletes are chunked to
#: that — turning "one round-trip per object" into one request per 100.
_DELETE_BATCH_CHUNK = 100

#: Max concurrent per-batch LIST calls when summing storage across many batches
#: (GET /batches/summary). Bounds the fan-out so a user with very many batches can't
#: spawn an unbounded number of threads; without it the sum would be latency-bound on
#: one serial round-trip per batch.
_SIZE_FANOUT_MAX_WORKERS = 16


def _object_path(batch_id: str, filename: str) -> str:
    """Return the object path for a batch file: ``<batch id>/<filename>``."""
    return f"{batch_id}/{filename}"


def _batch_prefix(batch_id: str) -> str:
    """Return the folder prefix for a batch: ``<batch id>/``."""
    return f"{batch_id}/"


def _signs_locally(credentials: object) -> bool:
    """Whether ``credentials`` can sign a URL with a local private key.

    A service-account **key** file can (google-auth exposes a callable
    ``sign_bytes`` — its ``Signing`` interface); Cloud Run / GCE metadata-server
    credentials cannot (no private key), so signing falls back to the IAM
    ``signBlob`` API. Keying off a *callable* ``sign_bytes`` matches the storage
    library's own ``isinstance(credentials, Signing)`` check, so the two can't
    disagree — see the regression test for the Cloud Run bug a weaker check caused.
    """
    return callable(getattr(credentials, "sign_bytes", None))


class GCSBatchStorage:
    """A :class:`~mf_ai_service.storage.BatchStorage` backed by a GCS bucket."""

    def __init__(self, client: Client, *, bucket: str) -> None:
        self._client = client
        self._bucket_name = bucket

    def signed_upload_url(self, batch_id: str, filename: str) -> str:
        # Single-file convenience: delegate to the batch signer so there is one
        # signing code path (it resolves the credentials for the one file).
        return self.signed_upload_urls(batch_id, (filename,))[filename]

    def signed_upload_urls(
        self, batch_id: str, filenames: Iterable[str]
    ) -> dict[str, str]:
        # One V4 PUT URL per file. Resolve the signing credentials ONCE here and
        # reuse them for every file, so minting the create endpoint's full set of
        # URLs costs a single resolution rather than one per file. What those
        # credentials are, and the local-key-vs-IAM choice they encode, is in
        # _signing_credentials.
        bucket = self._client.bucket(self._bucket_name)
        email, token = self._signing_credentials()
        urls: dict[str, str] = {}
        for filename in filenames:
            blob = bucket.blob(_object_path(batch_id, filename))
            # generate_signed_url is untyped (google-cloud-storage ships no
            # stubs), so bind to a typed local or mypy's warn_return_any trips
            # (as in download).
            url: str = blob.generate_signed_url(
                version="v4",
                expiration=_UPLOAD_URL_TTL,
                method="PUT",
                service_account_email=email,
                access_token=token,
            )
            urls[filename] = url
        return urls

    def _signing_credentials(
        self,
    ) -> tuple[str | None, str | None]:  # pragma: no cover - needs live ADC
        """Return ``(service_account_email, access_token)`` for URL signing.

        Resolved from Application Default Credentials. Returns ``(None, None)`` when
        ADC exposes a local private key (e.g. a key file), letting it sign locally;
        otherwise (Cloud Run / metadata server) refreshes an OAuth token and returns
        it with the service account's email, so ``generate_signed_url`` signs via the
        IAM ``signBlob`` API. The local-vs-IAM choice is :func:`_signs_locally` (pure,
        unit-tested); only this ADC lookup and token refresh need live credentials,
        hence the ``no cover``. The email is read *after* ``refresh``: on the metadata
        server it is the literal ``"default"`` until the first refresh resolves it.
        """
        import google.auth
        import google.auth.transport.requests

        credentials, _ = google.auth.default()
        if _signs_locally(credentials):
            return None, None
        credentials.refresh(google.auth.transport.requests.Request())
        # Read via getattr (not attribute access): google.auth.default() is typed
        # to the base Credentials, which has no service_account_email — only the
        # metadata-server/key-file subclasses do — so direct access would not
        # type-check. (Same reason the local-vs-IAM decision goes through the
        # object-typed _signs_locally helper.)
        email: str | None = getattr(credentials, "service_account_email", None)
        return email, credentials.token

    def upload(
        self,
        batch_id: str,
        filename: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> None:
        bucket = self._client.bucket(self._bucket_name)
        blob = bucket.blob(_object_path(batch_id, filename))
        blob.upload_from_string(data, content_type=content_type)

    def upload_stream(
        self,
        batch_id: str,
        filename: str,
        stream: BinaryIO,
        *,
        content_type: str | None = None,
    ) -> None:
        # Upload straight from the stream, which the client sends in resumable
        # chunks, so a large output is never materialised as one bytes object.
        bucket = self._client.bucket(self._bucket_name)
        blob = bucket.blob(_object_path(batch_id, filename))
        blob.upload_from_file(stream, content_type=content_type)

    def list_files(self, batch_id: str) -> list[StoredFile]:
        # List the batch's folder and strip the prefix so callers see bare
        # filenames, not <batch id>/<filename>. Pass the Bucket object (as
        # delete_batch does) rather than the name, so list_blobs is called the
        # same way in both places. Sort by filename for a stable order (GCS
        # already lists lexicographically; sorting makes the guarantee explicit
        # and backend-independent — see the BatchStorage.list_files contract).
        prefix = _batch_prefix(batch_id)
        bucket = self._client.bucket(self._bucket_name)
        blobs = self._client.list_blobs(bucket, prefix=prefix)
        files: list[StoredFile] = []
        for blob in blobs:
            filename = blob.name.removeprefix(prefix)
            # Skip any "folder placeholder" object — one whose name is the prefix
            # itself (<batch id>/, which strips to "") or a nested sub-prefix
            # (<batch id>/sub/, stripping to "sub/"). The service only ever writes
            # flat <batch id>/<filename> objects, but another tool sharing the
            # bucket could leave such a marker, and surfacing it as an empty or
            # trailing-slash filename would be wrong.
            if not filename or filename.endswith("/"):
                continue
            files.append(
                StoredFile(
                    filename=filename,
                    size=blob.size or 0,
                    content_type=blob.content_type or "application/octet-stream",
                    updated=blob.updated,
                )
            )
        return sorted(files, key=lambda f: f.filename)

    def total_size(self, batch_ids: Iterable[str]) -> int:
        # Sum the live sizes of every stored file across the given batches. Each batch
        # is a separate LIST (objects live under <batch id>/, with no shared prefix
        # across batches), so GET /batches/summary would otherwise pay one serial
        # round-trip per batch. Fan the per-batch lookups out across a bounded thread
        # pool instead — the google-cloud-storage client is thread-safe for these
        # reads — so latency stops growing serially with the batch count. An exception
        # in any lookup propagates out when the results are summed, as the serial form
        # would have raised.
        def _batch_bytes(batch_id: str) -> int:
            return sum(stored.size for stored in self.list_files(batch_id))

        ids = list(batch_ids)
        if not ids:
            return 0
        with ThreadPoolExecutor(
            max_workers=min(_SIZE_FANOUT_MAX_WORKERS, len(ids))
        ) as pool:
            return sum(pool.map(_batch_bytes, ids))

    def download(self, batch_id: str, filename: str) -> bytes:
        from google.cloud.exceptions import NotFound

        bucket = self._client.bucket(self._bucket_name)
        blob = bucket.blob(_object_path(batch_id, filename))
        try:
            data: bytes = blob.download_as_bytes()
        except NotFound as exc:
            raise ObjectNotFoundError(
                _object_path(batch_id, filename)
            ) from exc
        return data

    def open_input(self, batch_id: str, filename: str) -> TextIO:
        # Stream the object as BOM-tolerant UTF-8 text (newline="" for csv) so a
        # large input is parsed incrementally, never held whole in memory.
        # BlobReader is itself a context manager, so the caller can `with` it. A
        # missing object surfaces as NotFound on first read; the pipeline only
        # reads a confirmed batch's inputs, so that is not expected here.
        bucket = self._client.bucket(self._bucket_name)
        blob = bucket.blob(_object_path(batch_id, filename))
        # blob.open is untyped (no stubs); bind to a typed local so returning it
        # doesn't trip warn_return_any (as download/generate_signed_url do).
        stream: TextIO = blob.open("r", encoding="utf-8-sig", newline="")
        return stream

    def delete_batch(self, batch_id: str) -> None:
        # List the batch's folder and delete its objects. Listing by prefix is
        # how GCS models a "folder"; an empty result (nothing uploaded) deletes
        # nothing, so this is safe for a batch that never finished uploading.
        # Deletes go through client.batch() in chunks of _DELETE_BATCH_CHUNK, so
        # clearing a many-file folder costs a few grouped requests rather than one
        # round-trip per object.
        bucket = self._client.bucket(self._bucket_name)
        blobs = list(
            self._client.list_blobs(bucket, prefix=_batch_prefix(batch_id))
        )
        for chunk in batched(blobs, _DELETE_BATCH_CHUNK):
            with self._client.batch():
                for blob in chunk:
                    blob.delete()


__all__ = ["GCSBatchStorage"]
