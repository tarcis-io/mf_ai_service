"""The ``/batches`` routes — CRUD over :class:`~mf_ai_service.domain.Batch`.

Every route is scoped to the calling user (the ``X-User-Id`` header, via
:data:`~mf_ai_service.core.deps.UserIdDep`): a user only ever sees or affects their
own batches, and another user's batch id reads as *not found*. The file routes
resolve the batch by ``(user_id, batch_id)`` before touching storage, so a
missing or other-user batch is a ``404`` and never reaches the object store.

Creating a batch uses a signed-URL upload flow (client ``PUT``s each file
straight to object storage, then confirms via ``POST /batches/{id}/complete``) so
the bytes never pass through this service; the per-route docstrings below and the
README cover the steps.

The routes stay thin. Persistence and the per-user name-uniqueness invariant
live in the :class:`~mf_ai_service.repository.BatchRepository`; the routes only
raise the repository's and storage's domain errors, which are mapped to HTTP
status codes — a duplicate name into ``409 Conflict`` and a missing batch or
file into ``404 Not Found`` — in one place in :mod:`mf_ai_service.api.errors`
(wired up by the app factory).
"""

from __future__ import annotations

import base64
import io
import zipfile
from datetime import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import Response

from mf_ai_service.core.deps import BatchRepositoryDep, BatchStorageDep, UserIdDep
from mf_ai_service.domain import REQUIRED_BATCH_FILES, Batch, BatchStatus
from mf_ai_service.repository import DEFAULT_LIST_LIMIT, BatchNotConfirmableError
from mf_ai_service.schemas import (
    BatchCreatedResponse,
    BatchCreateRequest,
    BatchFileResponse,
    BatchPage,
    BatchResponse,
    BatchSummaryResponse,
    BatchUpdateRequest,
)
from mf_ai_service.storage import ObjectNotFoundError

router = APIRouter(prefix="/batches", tags=["batches"])

__all__ = ["router"]

# Pagination bounds for GET /batches. The default page size is the repository's
# DEFAULT_LIST_LIMIT (one source of truth); an explicit ?limit= is clamped to
# _MAX_LIST_LIMIT so a caller can't ask for an unbounded page.
_MAX_LIST_LIMIT = 500


def _encode_cursor(batch: Batch) -> str:
    """Opaque pagination cursor for ``batch`` — its ``(created, id)`` position.

    Opaque but *not* authenticated: it is base64, not signed. Every list query is
    scoped to the caller's own batches, so a tampered cursor only re-pages that
    caller's own data from an arbitrary point — never another user's — so signing
    would buy no security here.
    """
    raw = f"{batch.created.isoformat()}|{batch.id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_cursor(token: str) -> tuple[datetime, str]:
    """Decode a ``?cursor=`` token back to the ``(created, id)`` to resume after.

    A malformed token is a ``422`` rather than a ``500`` — a corrupted or tampered
    cursor is a client error. "Malformed" covers bad base64, a missing separator,
    an unparseable timestamp, an empty id, and a *non-timezone-aware* timestamp
    (see the guard below).
    """
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        created_iso, batch_id = raw.rsplit("|", 1)
        created = datetime.fromisoformat(created_iso)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid pagination cursor.",
        ) from exc
    # Reject the two malformed shapes that parse cleanly but would fail downstream,
    # so both surface here as a 422 rather than a 500: an empty id (nothing after
    # the "|"), and a naive or date-only timestamp — ``datetime.fromisoformat``
    # accepts "2026-01-01T00:00:00" and "2026-01-01" as *naive* datetimes, which
    # then raise "can't compare offset-naive and offset-aware" against the stored
    # aware ``created`` in ``list_for_user``. A real cursor always carries an aware
    # UTC timestamp (see :func:`_encode_cursor`), so a non-aware one was never ours.
    if not batch_id or created.tzinfo is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid pagination cursor.",
        )
    return created, batch_id


def _content_disposition(filename: str) -> str:
    """Build a safe ``attachment`` ``Content-Disposition`` for a download.

    ``filename`` is caller-controlled (a URL path segment), so interpolating it
    raw would be unsafe — a ``"`` breaks out of the quoted form and a control
    character could corrupt the header. Per RFC 6266 we emit a plain ``filename``
    (ASCII, quotes/backslashes/control chars stripped) as a legacy fallback plus
    an RFC 5987 ``filename*`` carrying the full UTF-8 name percent-encoded.

    A fully non-ASCII name (e.g. all-CJK) strips to the empty string, which would
    emit ``filename=""``; fall back to ``"download"`` so the legacy header always
    names something. Modern clients prefer ``filename*`` and keep the real name.
    """
    ascii_fallback = (
        "".join(ch for ch in filename if ch.isprintable() and ch not in '"\\')
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    encoded = quote(filename, safe="")
    return (
        f'attachment; filename="{ascii_fallback or "download"}"; '
        f"filename*=UTF-8''{encoded}"
    )


@router.post(
    "",
    response_model=BatchCreatedResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a batch",
    responses={
        status.HTTP_409_CONFLICT: {"description": "Name already in use"},
    },
)
def create_batch(
    body: BatchCreateRequest,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> BatchCreatedResponse:
    """Create a batch and return it with signed upload URLs for its files.

    A JSON ``{"name": ...}`` body, optionally with the abundance ``statistic``,
    ``measure`` and grouping ``fields`` (how the abundances tab(s) are computed;
    omitting ``fields`` lets the engine choose the grouping column(s)). The owning
    user comes from the ``X-User-Id`` header, and the id, timestamps, and initial
    ``creating`` status are server-assigned. Returns ``409`` if the name is already
    taken for this user — in *any* status, so a failed (``error``) or never-finished
    (``creating``) batch holds its name until it is renamed or deleted.

    The response carries the batch (status ``creating``) and one short-lived
    signed URL per file in :data:`~mf_ai_service.domain.REQUIRED_BATCH_FILES`. The
    client uploads each file directly to object storage via its URL (a ``PUT``),
    then calls ``POST /batches/{id}/complete`` to move the batch to ``created``.
    """
    created = repo.create(
        Batch(
            user_id=user_id,
            name=body.name,
            statistic=body.statistic,
            measure=body.measure,
            fields=tuple(body.fields) if body.fields is not None else None,
        )
    )
    # The batch is already persisted as `creating`; if signing fails here the error
    # surfaces and the orphaned record is reclaimed by the /process/timeouts sweep.
    upload_urls = storage.signed_upload_urls(created.id, REQUIRED_BATCH_FILES)
    return BatchCreatedResponse(
        batch=BatchResponse.from_domain(created), upload_urls=upload_urls
    )


@router.post(
    "/{batch_id}/complete",
    response_model=BatchResponse,
    summary="Confirm a batch's uploads and mark it created",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
        status.HTTP_409_CONFLICT: {
            "description": "Files still missing, or the batch is not 'creating'"
        },
    },
)
def complete_batch(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> BatchResponse:
    """Confirm a batch's uploads are done and move it to ``created``.

    Call this once every file returned by ``POST /batches`` has been uploaded to
    its signed URL. The route resolves the batch by ``(user_id, batch_id)`` —
    ``404`` if missing or another user's — then checks that every file in
    :data:`~mf_ai_service.domain.REQUIRED_BATCH_FILES` is present in storage,
    returning ``409`` with the missing names if any are absent (so a premature or
    partial upload can't be marked ready). On success the batch moves to
    ``created`` via the repository; confirming one that is not ``creating`` (e.g.
    already confirmed) is a ``409``.
    """
    batch = repo.get(user_id, batch_id)  # ownership/existence check (raises -> 404)

    # Check status before listing files: a batch that is not `creating` (e.g.
    # already completed) can't be confirmed whatever its files, so report that
    # directly — otherwise one that is also missing a file would get a misleading
    # "uploads incomplete". confirm_upload re-checks this atomically below; raising
    # the same domain error here just gives a correctly-attributed message first.
    if batch.status is not BatchStatus.CREATING:
        raise BatchNotConfirmableError(batch_id)

    stored = {f.filename for f in storage.list_files(batch_id)}
    missing = [name for name in REQUIRED_BATCH_FILES if name not in stored]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Batch uploads incomplete; missing: {', '.join(missing)}.",
        )

    # The checks above give a clean 404/409 on the common path but are not the
    # authority: a concurrent delete or second /complete can land before the flip.
    # confirm_upload re-checks existence, ownership, and the `creating` status
    # inside its own atomic step, so such a race still resolves to a 404/409 rather
    # than a corrupt write or double-confirm.
    return BatchResponse.from_domain(repo.confirm_upload(user_id, batch_id))


@router.get(
    "",
    response_model=BatchPage,
    summary="List the caller's batches",
    responses={
        status.HTTP_422_UNPROCESSABLE_ENTITY: {
            "description": "Invalid pagination cursor"
        },
    },
)
def list_batches(
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=_MAX_LIST_LIMIT,
            description="Maximum batches to return (newest first).",
        ),
    ] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[
        str | None,
        Query(
            description=(
                "Opaque cursor from a previous page's 'next_cursor'; omit for the "
                "first page."
            ),
        ),
    ] = None,
) -> BatchPage:
    """Return a page of the calling user's batches, newest first.

    Cursor-paginated: ``limit`` (default :data:`DEFAULT_LIST_LIMIT`) caps the page
    and ``cursor`` resumes after a previous page (omit it for the first). The
    response's ``next_cursor`` is the token for the next page, or ``null`` on the
    last — a full page always returns one whose next fetch may be empty (the
    standard cursor boundary). An unparseable ``cursor`` is a ``422``.
    """
    after = _decode_cursor(cursor) if cursor is not None else None
    batches = repo.list_for_user(user_id, limit=limit, after=after)
    # A full page means there may be more, so hand back a cursor at the last batch;
    # a short page is the end, so no cursor.
    next_cursor = _encode_cursor(batches[-1]) if len(batches) == limit else None
    return BatchPage(
        batches=[BatchResponse.from_domain(b) for b in batches],
        next_cursor=next_cursor,
    )


# Declared before ``/{batch_id}`` so the literal ``/summary`` path wins over the
# catch-all id parameter (routes match in declaration order); otherwise a batch id
# of ``summary`` would shadow it — the same ordering trick as ``/files/archive``.
@router.get(
    "/summary",
    response_model=BatchSummaryResponse,
    summary="Summarise the caller's batches",
)
def get_batch_summary(
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> BatchSummaryResponse:
    """Return per-status counts and total stored bytes for the caller's batches.

    ``by_status`` carries every status (0 when none); ``storage_bytes`` is summed
    live from storage (via :meth:`~mf_ai_service.storage.BatchStorage.total_size`),
    so it reflects what is actually in storage now (a batch mid-upload contributes
    only the bytes present). It reads *all* of the user's batches and still lists
    each one's files, so the number of storage calls grows with the batch count —
    but the Cloud Storage backend fans those lists out concurrently, so latency no
    longer grows serially with it.

    **Scale.** This is sized for the service's expected workload — on the order of
    a few hundred batches per user. It does no pagination, so both the Firestore
    read and the storage fan-out (and the single response) grow with the user's
    batch count; for a user accumulating *thousands* of batches, switch to
    maintained aggregate counters (per-status counts and a running byte total,
    updated on write) rather than recomputing the whole set per request.
    """
    # Reads the user's whole batch set (unpaginated) and lists each batch's files
    # — O(batches) backend work, sized for the expected few-hundred-per-user scale
    # (see the docstring for the revisit path if that grows into the thousands).
    batches = repo.list_all_for_user(user_id)
    by_status = dict.fromkeys(BatchStatus, 0)
    for batch in batches:
        by_status[batch.status] += 1
    storage_bytes = storage.total_size(batch.id for batch in batches)
    return BatchSummaryResponse(
        total=len(batches),
        by_status=by_status,
        storage_bytes=storage_bytes,
    )


@router.get(
    "/{batch_id}",
    response_model=BatchResponse,
    summary="Get a batch",
    responses={status.HTTP_404_NOT_FOUND: {"description": "No such batch"}},
)
def get_batch(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
) -> BatchResponse:
    """Return one of the caller's batches by id (``404`` if it does not exist)."""
    batch = repo.get(user_id, batch_id)
    return BatchResponse.from_domain(batch)


@router.get(
    "/{batch_id}/files",
    response_model=list[BatchFileResponse],
    summary="List a batch's files",
    responses={status.HTTP_404_NOT_FOUND: {"description": "No such batch"}},
)
def list_batch_files(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> list[BatchFileResponse]:
    """List the files stored for one of the caller's batches.

    Lists the objects under ``<batch_id>/`` (see the module docstring for the
    ownership check). A batch whose upload has not finished, or failed, may list
    fewer than the full set.
    """
    repo.get(user_id, batch_id)  # ownership/existence check (raises -> 404)
    return [
        BatchFileResponse.from_stored(f) for f in storage.list_files(batch_id)
    ]


# Declared before ``/files/{filename}`` so the literal ``/files/archive`` path
# wins over the catch-all filename parameter (routes match in declaration order).
# Consequence: a stored object named exactly ``archive`` (no extension) can never
# be fetched via the single-file route — this path always resolves to the zip. No
# current file hits it (every REQUIRED_BATCH_FILES name and the ``massflowai.xlsx``
# output has an extension); revisit if a future output could be named ``archive``.
@router.get(
    "/{batch_id}/files/archive",
    response_class=Response,
    summary="Download all of a batch's files as a zip",
    responses={
        status.HTTP_200_OK: {
            "content": {"application/zip": {}},
            "description": "A zip archive of the batch's stored files.",
        },
        status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
    },
)
def download_batch_archive(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> Response:
    """Download all of one of the caller's batch files as a single zip.

    Zips whatever is stored under ``<batch_id>/`` (each entry named by its bare
    filename; see the module docstring for the ownership check). The download is
    named after the batch (``<name>.zip``). A batch whose upload has not
    finished, or failed, yields fewer entries — an empty batch yields a valid
    empty zip. A file deleted between the listing and being read is skipped, so a
    concurrent delete can't fail the whole archive.

    The archive is built in memory, so the whole set of files is held at once;
    fine at the current handful of files, but the spot to revisit (streamed zip,
    or signed URLs) if the set grows large.
    """
    # Also the ownership/existence check (raises -> 404); the batch's name is
    # used for the download filename below.
    batch = repo.get(user_id, batch_id)

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for stored in storage.list_files(batch_id):
            try:
                data = storage.download(batch_id, stored.filename)
            except ObjectNotFoundError:
                # Raced with a delete between the listing and this read. The
                # archive is "whatever is present", so skip the vanished entry
                # rather than failing the whole download with a misleading 404.
                continue
            archive.writestr(stored.filename, data)
    return Response(
        content=buffer.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": _content_disposition(f"{batch.name}.zip")
        },
    )


@router.get(
    "/{batch_id}/files/{filename}",
    response_class=Response,
    summary="Download one of a batch's files",
    responses={
        status.HTTP_200_OK: {
            "content": {"application/octet-stream": {}},
            "description": "The file's bytes.",
        },
        status.HTTP_404_NOT_FOUND: {"description": "No such batch or file"},
    },
)
def download_batch_file(
    batch_id: str,
    filename: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> Response:
    """Download one file from one of the caller's batches.

    Returns the object at ``<batch_id>/<filename>`` (see the module docstring for
    the ownership check); a missing file is also a ``404``. ``filename`` is a
    single path segment (it cannot contain ``/``), so it cannot escape the
    batch's folder.

    Loaded fully into memory and returned in one ``Response`` (like the archive
    route); fine at current sizes — ``massflowai.xlsx`` is the one output that
    could grow enough to warrant streaming or a signed download URL instead.
    """
    repo.get(user_id, batch_id)  # ownership/existence check (raises -> 404)
    data = storage.download(batch_id, filename)
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"Content-Disposition": _content_disposition(filename)},
    )


@router.patch(
    "/{batch_id}",
    response_model=BatchResponse,
    summary="Rename a batch",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "No such batch"},
        status.HTTP_409_CONFLICT: {"description": "Name already in use"},
    },
)
def update_batch(
    batch_id: str,
    body: BatchUpdateRequest,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
) -> BatchResponse:
    """Rename a batch.

    Only the name is mutable; all other fields are server-managed. Fails with
    ``404`` if it does not exist or ``409`` if the new name is already taken by
    another of the user's batches.
    """
    batch = repo.rename(user_id, batch_id, body.name)
    return BatchResponse.from_domain(batch)


@router.delete(
    "/{batch_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a batch",
    responses={status.HTTP_404_NOT_FOUND: {"description": "No such batch"}},
)
def delete_batch(
    batch_id: str,
    user_id: UserIdDep,
    repo: BatchRepositoryDep,
    storage: BatchStorageDep,
) -> None:
    """Delete one of the caller's batches and its stored files.

    Checks the caller owns the batch (``404`` if it does not exist or belongs to
    another user), then removes the batch's whole storage folder
    (``<bucket>/<batch id>/``), then deletes the record. The ownership check runs
    first, before any storage access — so a ``404`` never touches the object store
    and another user's files are left intact — even though the storage layer
    itself is not user-scoped.

    The files are dropped **before** the record on purpose: if the object-store
    delete fails, the failure surfaces and the record survives, so the batch stays
    listable and the delete can be retried — rather than leaving an orphaned folder
    under a record that is already gone (and that no sweep would reclaim). The
    folder delete is a no-op when the batch had no uploaded files.
    """
    repo.get(user_id, batch_id)  # ownership/existence check (raises -> 404)
    storage.delete_batch(batch_id)
    repo.delete(user_id, batch_id)
