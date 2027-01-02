"""Tests for the batch storage backends.

``InMemoryBatchStorage`` is exercised directly. ``GCSBatchStorage`` is driven
against a tiny in-memory fake of the google-cloud-storage client surface it uses
(``bucket``/``blob``/``upload_from_string``/``download_as_bytes`` and
``list_blobs`` + ``blob.delete``), plus a fake ``google.cloud.exceptions.NotFound``
installed for the download path — so the full contract runs without the real
library or a live bucket.
"""

from __future__ import annotations

import io
import sys
import types
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from _fakes import patched_modules
from mf_ai_service.storage import (
    BatchStorage,
    GCSBatchStorage,
    ObjectNotFoundError,
    StoredFile,
)
from mf_ai_service.storage.memory import InMemoryBatchStorage

# --- in-memory ---------------------------------------------------------------


def test_in_memory_satisfies_the_protocol() -> None:
    assert isinstance(InMemoryBatchStorage(), BatchStorage)


def test_in_memory_upload_then_read_back() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"hello", content_type="text/csv")
    assert store.files_for("b1") == {"a.csv": b"hello"}


def test_in_memory_upload_overwrites() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"one")
    store.upload("b1", "a.csv", b"two")
    assert store.files_for("b1") == {"a.csv": b"two"}


def test_in_memory_delete_batch_removes_only_that_batch() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"x")
    store.upload("b1", "b.csv", b"y")
    store.upload("b2", "a.csv", b"z")
    store.delete_batch("b1")
    assert store.files_for("b1") == {}
    assert store.files_for("b2") == {"a.csv": b"z"}  # untouched


def test_in_memory_delete_unknown_batch_is_noop() -> None:
    store = InMemoryBatchStorage()
    store.delete_batch("nope")  # must not raise


def test_in_memory_list_files_returns_metadata() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"hello", content_type="text/csv")
    store.upload("b2", "other.csv", b"x")  # another batch, must not appear
    files = store.list_files("b1")
    assert [f.filename for f in files] == ["a.csv"]
    f = files[0]
    assert isinstance(f, StoredFile)
    assert f.size == 5
    assert f.content_type == "text/csv"
    assert f.updated is not None  # upload stamps a write time


def test_in_memory_list_files_defaults_content_type() -> None:
    # An upload with no content_type falls back to octet-stream.
    store = InMemoryBatchStorage()
    store.upload("b1", "a.bin", b"x")
    assert store.list_files("b1")[0].content_type == "application/octet-stream"


def test_in_memory_list_files_empty_for_unknown_batch() -> None:
    assert InMemoryBatchStorage().list_files("nope") == []


def test_in_memory_list_files_sorted_by_filename() -> None:
    # The listing is ordered lexicographically by filename, independent of upload
    # order — a stable, backend-independent guarantee clients can rely on, and the
    # folder may hold files written by another service too.
    store = InMemoryBatchStorage()
    for name in ("c.csv", "a.csv", "b.csv", "massflowai.xlsx"):
        store.upload("b1", name, b"x")
    assert [f.filename for f in store.list_files("b1")] == [
        "a.csv",
        "b.csv",
        "c.csv",
        "massflowai.xlsx",
    ]


def test_in_memory_download_returns_bytes() -> None:
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"hello")
    assert store.download("b1", "a.csv") == b"hello"


def test_in_memory_download_missing_raises() -> None:
    store = InMemoryBatchStorage()
    with pytest.raises(ObjectNotFoundError):
        store.download("b1", "ghost.csv")


def test_in_memory_signed_upload_url_is_deterministic() -> None:
    # The fake URL encodes the object path so create-endpoint tests can assert on
    # it; it is stable for a given (batch_id, filename).
    store = InMemoryBatchStorage()
    url = store.signed_upload_url("b1", "a.csv")
    assert url == "memory://upload/b1/a.csv"
    assert store.signed_upload_url("b1", "a.csv") == url


def test_in_memory_signed_upload_urls_signs_each_file() -> None:
    # The batch variant returns one URL per filename (the shape the create
    # endpoint consumes), each matching the single-file URL.
    store = InMemoryBatchStorage()
    urls = store.signed_upload_urls("b1", ["a.csv", "b.csv"])
    assert urls == {
        "a.csv": "memory://upload/b1/a.csv",
        "b.csv": "memory://upload/b1/b.csv",
    }


def test_in_memory_total_size_sums_across_batches() -> None:
    # total_size sums the bytes of every stored file across the requested batches,
    # ignoring batches not asked for — the storage_bytes behind GET /batches/summary.
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"01234")  # 5
    store.upload("b1", "b.csv", b"abc")  # 3
    store.upload("b2", "c.csv", b"0123456789")  # 10
    store.upload("b3", "d.csv", b"x")  # 1, not requested
    assert store.total_size(["b1", "b2"]) == 18  # 5 + 3 + 10, b3 excluded


def test_in_memory_total_size_zero_for_empty_or_unknown() -> None:
    # No batch ids -> 0; an unknown batch contributes nothing (not an error).
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"x")
    assert store.total_size([]) == 0
    assert store.total_size(["nope"]) == 0


# --- a tiny fake of the GCS surface the repo uses ----------------------------


class _FakeNotFound(Exception):
    """Stand-in for ``google.cloud.exceptions.NotFound``."""


class _Blob:
    def __init__(self, client: _FakeStorageClient, path: str) -> None:
        self._client = client
        self.name = path

    # Metadata the list path reads (populated on upload).
    @property
    def size(self) -> int | None:
        # The real client leaves `size` as None until the blob's metadata is
        # loaded; mirror that for paths marked unsized, so the repo's `size or 0`
        # guard against a missing size can be exercised.
        if self.name in self._client._unsized:
            return None
        data = self._client._store.get(self.name)
        return None if data is None else len(data)

    @property
    def content_type(self) -> str | None:
        return self._client._ctype.get(self.name)

    @property
    def updated(self) -> Any:
        return self._client._updated.get(self.name)

    def upload_from_string(
        self, data: bytes, content_type: str | None = None
    ) -> None:
        self._client._store[self.name] = data
        if content_type is not None:
            self._client._ctype[self.name] = content_type
        self._client._updated[self.name] = "2026-01-15T09:30:05Z"

    def download_as_bytes(self) -> bytes:
        try:
            return self._client._store[self.name]
        except KeyError as exc:
            raise _FakeNotFound(self.name) from exc

    def open(
        self, mode: str, encoding: str | None = None, newline: str | None = None
    ) -> Any:
        # Mirror BlobReader in text mode (the repo opens "r"): a decoding stream
        # over the stored bytes. A missing object raises NotFound (the real reader
        # defers the fetch, but the repo's open_input isn't used for absent files).
        data = self._client._store.get(self.name)
        if data is None:
            raise _FakeNotFound(self.name)
        return io.TextIOWrapper(
            io.BytesIO(data), encoding=encoding, newline=newline
        )

    def upload_from_file(
        self, file_obj: Any, content_type: str | None = None
    ) -> None:
        # The repo streams the workbook out via this; read it fully and store the
        # bytes, mirroring upload_from_string's end state.
        self.upload_from_string(file_obj.read(), content_type=content_type)

    def generate_signed_url(self, **kwargs: Any) -> str:
        # Record the signing kwargs so a test can assert them, and return a
        # deterministic, recognisable URL (the real client returns an opaque
        # signed URL — the repo only passes it through).
        self._client._signed_calls.append({"name": self.name, **kwargs})
        return f"https://signed.example/{self.name}"

    def delete(self) -> None:
        self._client._store.pop(self.name, None)
        self._client._ctype.pop(self.name, None)
        self._client._updated.pop(self.name, None)


class _Bucket:
    def __init__(self, client: _FakeStorageClient, name: str) -> None:
        self._client = client
        self.name = name

    def blob(self, path: str) -> _Blob:
        return _Blob(self._client, path)


class _FakeBatchFlushError(Exception):
    """Stand-in for an error raised when ``Client.batch()`` flushes on exit.

    The real client groups the enclosed mutations and sends them when the context
    exits, raising if any sub-request failed (e.g. a concurrently-deleted object
    returns a 404). The fake raises this instead when the client is primed to.
    """


class _FakeBatchContext:
    """Context-manager mirror of ``Client.batch()``.

    Counts how many batch contexts were entered (so a test can assert deletes are
    grouped into chunks, not sent one request per object) and, when the client is
    primed with a flush error, raises it on exit the way the real client does.
    """

    def __init__(self, client: _FakeStorageClient) -> None:
        self._client = client

    def __enter__(self) -> _FakeBatchContext:
        self._client._batch_calls += 1
        return self

    def __exit__(
        self, exc_type: object, exc_value: object, traceback: object
    ) -> None:
        # Flush happens on exit. Raise the primed error only on the clean exit
        # path (the real client flushes grouped requests here), never masking an
        # exception already propagating out of the with-block. Returns None rather
        # than False: both are falsy (so exceptions are never suppressed), but None
        # satisfies mypy's exit-return check for an __exit__ that never returns True.
        if exc_type is None and self._client._batch_flush_error is not None:
            raise self._client._batch_flush_error


class _FakeStorageClient:
    def __init__(self) -> None:
        self._store: dict[str, bytes] = {}
        self._ctype: dict[str, str] = {}
        self._updated: dict[str, Any] = {}
        self._unsized: set[str] = set()  # paths whose blob.size reads as None
        self._signed_calls: list[dict[str, Any]] = []  # generate_signed_url kwargs
        self._batch_calls = 0  # number of Client.batch() contexts entered
        # If set, raised when a Client.batch() context flushes on exit.
        self._batch_flush_error: Exception | None = None

    def bucket(self, name: str) -> _Bucket:
        return _Bucket(self, name)

    def batch(self) -> _FakeBatchContext:
        # Mirror Client.batch()'s context-manager shape. The real client defers
        # the enclosed mutations and flushes them on exit; the fake applies them
        # immediately (via _Blob.delete), so the end state matches. The context
        # adds the two behaviours the old no-op nullcontext couldn't model:
        # counting the grouped requests (to prove delete_batch's chunking) and
        # raising on flush (to exercise the error path).
        return _FakeBatchContext(self)

    def list_blobs(self, bucket: _Bucket, prefix: str = "") -> list[_Blob]:
        # The real client accepts a bucket name or a Bucket; the repo passes a
        # Bucket in both call sites, so pin that here — a regression to a bare
        # name string would trip this assert.
        assert isinstance(bucket, _Bucket), "list_blobs expects a Bucket object"
        return [
            _Blob(self, path)
            for path in list(self._store)
            if path.startswith(prefix)
        ]


@pytest.fixture
def fake_gcs_exceptions() -> Iterator[None]:
    """Install a fake ``google.cloud.exceptions`` exposing ``NotFound``.

    The GCS download path imports ``NotFound`` lazily; the real library is not
    installed in tests, so stand one in (restoring any prior modules after).
    """
    module = types.ModuleType("google.cloud.exceptions")
    module.NotFound = _FakeNotFound  # type: ignore[attr-defined]
    google = sys.modules.get("google") or types.ModuleType("google")
    cloud = sys.modules.get("google.cloud") or types.ModuleType("google.cloud")
    with patched_modules(
        {
            "google": google,
            "google.cloud": cloud,
            "google.cloud.exceptions": module,
        }
    ):
        yield


@pytest.fixture
def gcs() -> GCSBatchStorage:
    return GCSBatchStorage(_FakeStorageClient(), bucket="batches")


# --- GCS-backed --------------------------------------------------------------


def test_gcs_satisfies_the_protocol(gcs: GCSBatchStorage) -> None:
    assert isinstance(gcs, BatchStorage)


def test_gcs_upload_writes_under_batch_folder(gcs: GCSBatchStorage) -> None:
    gcs.upload("b1", "a.csv", b"hello", content_type="text/csv")
    # Stored at <batch id>/<filename>.
    assert gcs._client._store == {"b1/a.csv": b"hello"}  # type: ignore[attr-defined]


def test_gcs_delete_batch_removes_the_whole_folder(
    gcs: GCSBatchStorage,
) -> None:
    gcs.upload("b1", "a.csv", b"x")
    gcs.upload("b1", "b.csv", b"y")
    gcs.upload("b2", "a.csv", b"z")
    gcs.delete_batch("b1")
    store = gcs._client._store  # type: ignore[attr-defined]
    assert store == {"b2/a.csv": b"z"}  # only b1/* removed


def test_gcs_delete_unknown_batch_is_noop(gcs: GCSBatchStorage) -> None:
    gcs.delete_batch("nope")  # nothing to delete, must not raise
    assert gcs._client._store == {}  # type: ignore[attr-defined]


def test_gcs_delete_batch_chunks_large_folders(gcs: GCSBatchStorage) -> None:
    # delete_batch groups deletes into client.batch() requests of at most
    # _DELETE_BATCH_CHUNK (100) — the GCS JSON API's per-batch sub-request cap.
    # Seed more than one chunk's worth so the batched() loop runs several times
    # (the single-chunk path alone can't prove the grouping happens) and confirm
    # every object is removed across exactly ceil(N / chunk) grouped requests, not
    # one request per object.
    from mf_ai_service.storage.gcs import _DELETE_BATCH_CHUNK

    count = _DELETE_BATCH_CHUNK * 2 + 5  # 205 -> three chunks (100 + 100 + 5)
    for i in range(count):
        gcs.upload("b1", f"f{i:04d}.csv", b"x")
    gcs.upload("b2", "keep.csv", b"y")  # another batch, must survive

    gcs.delete_batch("b1")

    store = gcs._client._store  # type: ignore[attr-defined]
    assert store == {"b2/keep.csv": b"y"}  # all of b1/* gone, b2 untouched
    expected_chunks = -(-count // _DELETE_BATCH_CHUNK)  # ceil(count / chunk)
    assert expected_chunks == 3
    assert gcs._client._batch_calls == expected_chunks  # type: ignore[attr-defined]


def test_gcs_delete_batch_propagates_a_flush_error(gcs: GCSBatchStorage) -> None:
    # The real client.batch() flushes its grouped deletes on exit and raises if a
    # sub-request errored (e.g. an object was concurrently deleted — a 404). The
    # storage layer is a thin wrapper: it does NOT swallow that, it propagates, so
    # the decision is left to the caller (the DELETE route deletes files before the
    # record precisely so such a failure leaves the record intact). This pins that
    # the flush error surfaces here rather than being silently dropped.
    gcs.upload("b1", "a.csv", b"x")
    gcs._client._batch_flush_error = _FakeBatchFlushError("boom")  # type: ignore[attr-defined]
    with pytest.raises(_FakeBatchFlushError):
        gcs.delete_batch("b1")


def test_gcs_list_files_strips_prefix_and_carries_metadata(
    gcs: GCSBatchStorage,
) -> None:
    gcs.upload("b1", "a.csv", b"hello", content_type="text/csv")
    gcs.upload("b2", "other.csv", b"x")  # another batch, must not appear
    files = gcs.list_files("b1")
    assert [f.filename for f in files] == ["a.csv"]  # <batch id>/ stripped
    assert files[0].size == 5
    assert files[0].content_type == "text/csv"
    assert files[0].updated == "2026-01-15T09:30:05Z"


def test_gcs_list_files_defaults_content_type_when_absent(
    gcs: GCSBatchStorage,
) -> None:
    # A blob with no content_type (the fake leaves it unset when none is passed)
    # falls back to octet-stream — the `blob.content_type or ...` guard.
    gcs.upload("b1", "a.bin", b"x")  # no content_type
    files = gcs.list_files("b1")
    assert files[0].content_type == "application/octet-stream"


def test_gcs_list_files_defaults_size_when_unknown(gcs: GCSBatchStorage) -> None:
    # The real client can report `blob.size` as None (metadata not loaded); the
    # repo guards that with `size or 0`. Mark the blob unsized to exercise it.
    gcs.upload("b1", "a.csv", b"hello", content_type="text/csv")
    gcs._client._unsized.add("b1/a.csv")  # type: ignore[attr-defined]
    files = gcs.list_files("b1")
    assert files[0].size == 0


def test_gcs_list_files_empty_for_unknown_batch(gcs: GCSBatchStorage) -> None:
    assert gcs.list_files("nope") == []


def test_gcs_list_files_sorted_by_filename(gcs: GCSBatchStorage) -> None:
    # Ordered lexicographically by filename. Upload out of order (the fake lists
    # in insertion order) so the sort is proven to happen in GCSBatchStorage, not
    # the fake client.
    for name in ("c.csv", "a.csv", "b.csv", "massflowai.xlsx"):
        gcs.upload("b1", name, b"x")
    assert [f.filename for f in gcs.list_files("b1")] == [
        "a.csv",
        "b.csv",
        "c.csv",
        "massflowai.xlsx",
    ]


def test_gcs_list_files_skips_folder_placeholder_objects(
    gcs: GCSBatchStorage,
) -> None:
    # A "folder placeholder" object — one whose name is the batch prefix itself
    # (<batch id>/, which strips to "") or a nested sub-prefix (<batch id>/sub/,
    # stripping to "sub/") — is not one of the batch's files. The service only ever
    # writes flat <batch id>/<filename> objects, but another tool sharing the bucket
    # could leave such a marker; list_files must skip it rather than surface it as
    # an empty or trailing-slash filename.
    gcs.upload("b1", "a.csv", b"hello", content_type="text/csv")
    # Markers written straight into the store, as an external tool would leave them.
    gcs._client._store["b1/"] = b""  # type: ignore[attr-defined]
    gcs._client._store["b1/sub/"] = b""  # type: ignore[attr-defined]
    assert [f.filename for f in gcs.list_files("b1")] == ["a.csv"]


def test_gcs_total_size_sums_across_batches(gcs: GCSBatchStorage) -> None:
    # Fans the per-batch LISTs out and sums their file sizes across the requested
    # batches, ignoring the rest (the concurrent counterpart of the in-memory sum).
    gcs.upload("b1", "a.csv", b"01234")  # 5
    gcs.upload("b1", "b.csv", b"abc")  # 3
    gcs.upload("b2", "c.csv", b"0123456789")  # 10
    gcs.upload("b3", "d.csv", b"x")  # 1, not requested
    assert gcs.total_size(["b1", "b2"]) == 18  # 5 + 3 + 10, b3 excluded


def test_gcs_total_size_zero_for_empty_or_unknown(gcs: GCSBatchStorage) -> None:
    # No batch ids short-circuits to 0 (no pool, no LIST); an unknown batch lists
    # empty and contributes nothing.
    gcs.upload("b1", "a.csv", b"x")
    assert gcs.total_size([]) == 0
    assert gcs.total_size(["nope"]) == 0


def test_gcs_download_returns_bytes(gcs: GCSBatchStorage) -> None:
    gcs.upload("b1", "a.csv", b"hello")
    assert gcs.download("b1", "a.csv") == b"hello"


def test_gcs_download_missing_raises_object_not_found(
    gcs: GCSBatchStorage, fake_gcs_exceptions: None
) -> None:
    # The GCS NotFound is translated into the storage-agnostic error the route
    # maps to 404; needs the fake google.cloud.exceptions installed.
    with pytest.raises(ObjectNotFoundError):
        gcs.download("b1", "ghost.csv")


def test_gcs_signed_upload_url_signs_a_v4_put_for_the_object(
    gcs: GCSBatchStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stub the live-ADC credential dance (its own pragma'd method) so signing
    # doesn't touch GCP; the key-file path signs locally with (None, None).
    monkeypatch.setattr(gcs, "_signing_credentials", lambda: (None, None))

    url = gcs.signed_upload_url("b1", "a.csv")

    assert url == "https://signed.example/b1/a.csv"
    # The repo signed a V4 PUT for exactly <batch id>/<filename>, with a
    # positive, finite expiry.
    (call,) = gcs._client._signed_calls  # type: ignore[attr-defined]
    assert call["name"] == "b1/a.csv"
    assert call["version"] == "v4"
    assert call["method"] == "PUT"
    assert isinstance(call["expiration"], timedelta)
    assert call["expiration"] > timedelta(0)


def test_gcs_signed_upload_url_passes_iam_signer_when_present(
    gcs: GCSBatchStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On Cloud Run the credentials have no private key, so signing goes through
    # the IAM API: the service account email + an access token are forwarded to
    # generate_signed_url. Simulate that by having _signing_credentials return a
    # pair, and assert it reaches the signer.
    monkeypatch.setattr(
        gcs, "_signing_credentials", lambda: ("svc@proj.iam", "tok-123")
    )

    gcs.signed_upload_url("b1", "a.csv")

    (call,) = gcs._client._signed_calls  # type: ignore[attr-defined]
    assert call["service_account_email"] == "svc@proj.iam"
    assert call["access_token"] == "tok-123"


def test_gcs_signed_upload_urls_resolves_credentials_once(
    gcs: GCSBatchStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The point of the batch signer: resolve the signing credentials a
    # single time for the whole set of files, not once per file — on Cloud Run
    # each resolution is a live ADC lookup + token refresh.
    calls = {"n": 0}

    def counting_credentials() -> tuple[str | None, str | None]:
        calls["n"] += 1
        return None, None

    monkeypatch.setattr(gcs, "_signing_credentials", counting_credentials)

    urls = gcs.signed_upload_urls("b1", ["a.csv", "b.csv", "c.csv"])

    assert set(urls) == {"a.csv", "b.csv", "c.csv"}
    assert urls["a.csv"] == "https://signed.example/b1/a.csv"
    assert calls["n"] == 1  # resolved once for all three, not three times
    signed_names = {
        c["name"]
        for c in gcs._client._signed_calls  # type: ignore[attr-defined]
    }
    assert signed_names == {"b1/a.csv", "b1/b.csv", "b1/c.csv"}


# --- _signs_locally (pure credential-capability pick) ------------------------
#
# The live-ADC dance in _signing_credentials stays `no cover`, but the one piece
# of real logic in it — whether the credential can sign with a local private key,
# which decides local vs IAM signing — is extracted into _signs_locally so it can
# be unit-tested with fake credential objects (no GCP, no network).


def test_signs_locally_true_for_credentials_with_sign_bytes() -> None:
    # A local service-account key file implements the Signing interface: it has a
    # callable sign_bytes, so it signs the URL locally with its private key.
    from types import SimpleNamespace

    from mf_ai_service.storage.gcs import _signs_locally

    creds = SimpleNamespace(
        sign_bytes=lambda message: b"signature",
        signer_email="svc@proj.iam.gserviceaccount.com",
    )
    assert _signs_locally(creds) is True


def test_signs_locally_false_without_sign_bytes() -> None:
    # Cloud Run / GCE metadata credentials have no private key and no sign_bytes;
    # the helper returns False so the caller refreshes a token and signs via IAM.
    from types import SimpleNamespace

    from mf_ai_service.storage.gcs import _signs_locally

    creds = SimpleNamespace(
        service_account_email="svc@proj.iam.gserviceaccount.com",
        token="ya29.token",
    )  # no sign_bytes attribute
    assert _signs_locally(creds) is False


def test_signs_locally_false_when_sign_bytes_is_not_callable() -> None:
    # Regression guard for the production bug: the Cloud Run credential exposes a
    # service_account_email but cannot sign locally, and must route to IAM. An
    # earlier version keyed off a signer_email attribute instead — which the
    # metadata-server credential does not expose — so it misread that credential
    # as a local signer and let the library raise "you need a private key to sign
    # credentials" from the local-signing path. Keying off a *callable*
    # sign_bytes fixes that; guard that a non-callable sign_bytes attribute is
    # likewise not mistaken for signing ability.
    from types import SimpleNamespace

    from mf_ai_service.storage.gcs import _signs_locally

    creds = SimpleNamespace(
        sign_bytes=None,
        service_account_email="svc@proj.iam.gserviceaccount.com",
    )
    assert _signs_locally(creds) is False


# --- object-path confinement (download isolation) ----------------------------


def test_object_path_confines_filename_to_the_batch_folder() -> None:
    # Regression lock for the file-download path's isolation: an object key is
    # always <batch id>/<filename>, so even a traversal-looking filename stays
    # under the batch's own prefix in the flat object namespace — it cannot climb
    # out to another batch's folder. (The route also forbids a '/' in the
    # single-segment filename; this pins the storage-layer half of the guarantee.)
    from mf_ai_service.storage.gcs import _object_path

    assert _object_path("batch-a", "x.csv") == "batch-a/x.csv"
    assert _object_path("batch-a", "..") == "batch-a/.."
    assert _object_path("batch-a", "../batch-b/secret").startswith("batch-a/")


# --- open_input (streaming text read) + upload_stream (streaming write) ------


def test_in_memory_open_input_streams_decoded_text() -> None:
    # open_input yields a text stream (BOM-tolerant UTF-8) the pipeline consumes
    # incrementally, instead of loading the whole file as bytes + str at once.
    store = InMemoryBatchStorage()
    store.upload("b1", "a.csv", b"\xef\xbb\xbfcol\n1", content_type="text/csv")
    with store.open_input("b1", "a.csv") as stream:
        assert stream.read() == "col\n1"  # BOM stripped


def test_in_memory_open_input_missing_raises() -> None:
    with pytest.raises(ObjectNotFoundError):
        InMemoryBatchStorage().open_input("b1", "ghost.csv")


def test_in_memory_upload_stream_stores_stream_bytes() -> None:
    # upload_stream reads the whole stream and stores it, honouring the same
    # contract as the GCS backend (which streams the upload to the bucket).
    store = InMemoryBatchStorage()
    store.upload_stream(
        "b1", "out.bin", io.BytesIO(b"streamed"), content_type="application/x"
    )
    assert store.download("b1", "out.bin") == b"streamed"
    assert store.list_files("b1")[0].content_type == "application/x"


def test_gcs_open_input_streams_decoded_text(gcs: GCSBatchStorage) -> None:
    # The GCS reader decodes the object under <batch id>/ as BOM-tolerant UTF-8.
    gcs.upload("b1", "a.csv", b"\xef\xbb\xbfcol\n1", content_type="text/csv")
    with gcs.open_input("b1", "a.csv") as stream:
        assert stream.read() == "col\n1"  # BOM stripped


def test_gcs_upload_stream_uploads_from_the_stream(gcs: GCSBatchStorage) -> None:
    # The workbook streams out via upload_from_file; the bytes land under the
    # batch folder with the given content type.
    gcs.upload_stream(
        "b1", "massflowai.xlsx", io.BytesIO(b"xlsx"), content_type="ct"
    )
    store = gcs._client._store  # type: ignore[attr-defined]
    ctype = gcs._client._ctype  # type: ignore[attr-defined]
    assert store == {"b1/massflowai.xlsx": b"xlsx"}
    assert ctype["b1/massflowai.xlsx"] == "ct"
