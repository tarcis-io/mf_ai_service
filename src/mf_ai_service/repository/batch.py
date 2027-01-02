"""The :class:`BatchRepository` contract and its domain errors.

The repository owns batch storage and the per-user name-uniqueness invariant:
the check and the write stay together in the repository (not in the route) so
they can be made atomic. Operations raise :class:`DuplicateBatchNameError` /
:class:`BatchNotFoundError` rather than returning sentinels, so the route maps
each to an HTTP status once.

The concrete implementations live in sibling modules: Firestore (the default) in
:mod:`mf_ai_service.repository.firestore`, and an in-memory one for tests and
local runs in :mod:`mf_ai_service.repository.memory`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from mf_ai_service.domain import Batch, BatchStatus

# Statuses that mean a batch is mid-work and could get stuck if its background
# job dies: the create upload (``creating``) and the processing pipeline
# (``processing``). The timeout sweep targets exactly these.
IN_PROGRESS_STATUSES: tuple[BatchStatus, ...] = (
    BatchStatus.CREATING,
    BatchStatus.PROCESSING,
)

#: Default page size for :meth:`BatchRepository.list_for_user` when a caller gives
#: no explicit ``limit``. The list endpoint is paginated (see
#: ``api/v1/batches.py``), so a user with many batches never fetches an unbounded
#: result in a single call; the default also bounds any direct repository caller.
DEFAULT_LIST_LIMIT = 100

#: Maximum batches :meth:`BatchRepository.fail_timed_out` processes in one sweep.
#: The sweep is idempotent and scheduled, so a backlog larger than this clears over
#: successive runs rather than being read (and flipped) unbounded in a single call.
TIMEOUT_SWEEP_LIMIT = 500


class BatchNotFoundError(Exception):
    """Raised when a batch id does not exist (for this user)."""


class DuplicateBatchNameError(Exception):
    """Raised when a batch name already exists for the user."""


class BatchNotProcessableError(Exception):
    """Raised when a batch cannot be processed because it is not ``created``."""


class BatchNotConfirmableError(Exception):
    """Raised when a batch's upload can't be confirmed: it is not ``creating``."""


@runtime_checkable
class BatchRepository(Protocol):
    """Storage contract for :class:`~mf_ai_service.domain.Batch` entities.

    Reads and writes are scoped by ``user_id`` — an id belonging to another user
    reads as not found — except :meth:`update_status`, which is server-side.
    Returned batches are immutable (see :class:`~mf_ai_service.domain.Batch`); change
    the store only through these methods, each of which persists a new version.
    """

    def create(self, batch: Batch) -> Batch:
        """Persist a new batch, or raise :class:`DuplicateBatchNameError`."""

    def get(self, user_id: str, batch_id: str) -> Batch:
        """Return the user's batch by id, or raise :class:`BatchNotFoundError`."""

    def list_for_user(
        self,
        user_id: str,
        *,
        limit: int = DEFAULT_LIST_LIMIT,
        after: tuple[datetime, str] | None = None,
    ) -> list[Batch]:
        """Return a page of the user's batches, newest first.

        Ordered by ``(created descending, id ascending)`` — a total order, so
        paging is stable even when batches share a ``created`` timestamp. ``limit``
        caps the page size (default :data:`DEFAULT_LIST_LIMIT`, so no call returns
        an unbounded result). ``after`` is the ``(created, id)`` of the previous
        page's last batch; the result starts strictly after it — omit it (``None``)
        for the first page. Cursor-based rather than offset-based, so deep paging
        does not cost more as the page depth grows.
        """

    def list_all_for_user(self, user_id: str) -> list[Batch]:
        """Return *every* batch owned by ``user_id`` (unpaginated, unordered).

        For whole-set-per-user work like the summary endpoint, which must see all
        of a user's batches at once rather than a page. Deliberately unbounded —
        unlike the paginated :meth:`list_for_user` — so the caller can count by
        status and sum stored bytes across the lot; order is irrelevant to an
        aggregate, so none is imposed.

        Unbounded is acceptable at the service's expected scale (a few hundred
        batches per user); a caller that must handle far larger sets should
        paginate or keep maintained aggregates instead (see ``GET /batches/summary``).
        """

    def rename(self, user_id: str, batch_id: str, name: str) -> Batch:
        """Rename the user's batch and return it.

        Raises :class:`BatchNotFoundError` if absent, or
        :class:`DuplicateBatchNameError` if the new name is taken by another of
        the user's batches. A rename is not a status change, so ``updated`` is
        left untouched.
        """

    def confirm_upload(self, user_id: str, batch_id: str) -> Batch:
        """Atomically move the user's ``creating`` batch to ``created``.

        Called once the client has uploaded every required file through the
        signed URLs (see the ``/batches/{id}/complete`` route), so ``created``
        still means the files are present. Scoped by ``user_id`` — another user's
        id raises :class:`BatchNotFoundError`. Raises
        :class:`BatchNotConfirmableError` if the batch is not in
        :attr:`~mf_ai_service.domain.BatchStatus.CREATING` (e.g. already confirmed),
        so a double-confirm is rejected rather than re-stamping it. The check and
        the flip are one atomic step; ``updated`` is stamped by the status change.
        """

    def update_status(
        self,
        batch_id: str,
        status: BatchStatus,
        *,
        error_message: str | None = None,
    ) -> Batch:
        """Set a batch's ``status`` (and optional ``error_message``), stamping
        ``updated``. Any transition is allowed. ``error_message`` is kept only
        for :attr:`~mf_ai_service.domain.BatchStatus.ERROR` and cleared otherwise.

        Not scoped by ``user_id``: it is for server-side work (a future
        processing worker) that already holds a batch id. Raises
        :class:`BatchNotFoundError` if the id does not exist.
        """

    def claim_for_processing(self, batch_id: str) -> Batch:
        """Atomically move a specific ``created`` batch to ``processing``.

        For the ``/process`` endpoint, which is not user-scoped: the batch is
        looked up globally by id. Raises :class:`BatchNotFoundError` if the id
        does not exist, or :class:`BatchNotProcessableError` if the batch is not
        in :attr:`~mf_ai_service.domain.BatchStatus.CREATED`. The check and the flip
        are one atomic step, so two concurrent claims can't both win. ``updated``
        is stamped by the status change.
        """

    def claim_oldest_created(self) -> Batch | None:
        """Atomically move the oldest ``created`` batch to ``processing``.

        Picks the oldest batch (by ``created``) in
        :attr:`~mf_ai_service.domain.BatchStatus.CREATED` across all users, flips it
        to ``processing``, and returns it — or ``None`` if none is waiting. The
        select-and-flip is atomic, so overlapping calls never claim the same
        batch.
        """

    def fail_timed_out(
        self, older_than: datetime, *, error_message: str
    ) -> list[Batch]:
        """Move every stuck in-progress batch to ``error`` and return them.

        A batch is stuck if its status is in :data:`IN_PROGRESS_STATUSES`
        (``creating`` or ``processing``) and its ``updated`` timestamp is
        strictly before ``older_than`` — i.e. it has not changed status in too
        long, so its background job likely died. Each is moved to
        :attr:`~mf_ai_service.domain.BatchStatus.ERROR` with ``error_message`` (which
        stamps ``updated``). Not user-scoped: the sweep is global. At most
        :data:`TIMEOUT_SWEEP_LIMIT` are swept per call (oldest-stuck first); a larger
        backlog clears over successive runs. Returns the batches it timed out (empty
        if none).
        """

    def delete(self, user_id: str, batch_id: str) -> None:
        """Delete the user's batch, or raise :class:`BatchNotFoundError`."""

    def check_readiness(self) -> None:
        """Verify the backend can serve the service's queries (for ``GET /ready``).

        Runs one cheap, read-only query per composite index the repository's own
        queries depend on — the ``(user_id, created, id)`` index behind
        :meth:`list_for_user`, the ``(status, created)`` index behind
        :meth:`claim_oldest_created`, and the ``(status, updated)`` index behind
        :meth:`fail_timed_out` — so a readiness probe fails if *any* required
        index is missing, not just the primary one, as well as when the backend
        is unreachable. Writes nothing and discards every result; raises the
        backend's own error when a query cannot be served (e.g. Firestore's
        ``FAILED_PRECONDITION`` for a missing index). The index set is listed in
        the README's Persistence section.
        """
