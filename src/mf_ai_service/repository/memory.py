"""In-memory :class:`~mf_ai_service.repository.BatchRepository` implementation.

A dict-backed repository for tests and local runs. It lives in its own module —
not re-exported from the :mod:`mf_ai_service.repository` package surface — so
production code reaches for a real backend (Firestore) and never this test
double by accident. Tests import it explicitly from here.
"""

from __future__ import annotations

import threading
from datetime import datetime

from mf_ai_service.domain import Batch, BatchStatus
from mf_ai_service.repository.batch import (
    DEFAULT_LIST_LIMIT,
    IN_PROGRESS_STATUSES,
    TIMEOUT_SWEEP_LIMIT,
    BatchNotConfirmableError,
    BatchNotFoundError,
    BatchNotProcessableError,
    DuplicateBatchNameError,
)


class InMemoryBatchRepository:
    """A dict-backed :class:`BatchRepository` for tests and local runs.

    Batches are immutable (see :class:`~mf_ai_service.domain.Batch`), so the store
    holds frozen objects and hands them straight back — no defensive copying. A
    lock makes each check-and-write atomic.
    """

    def __init__(self) -> None:
        self._batches: dict[str, Batch] = {}
        self._lock = threading.Lock()

    def _name_taken(
        self, user_id: str, name: str, *, exclude_id: str | None = None
    ) -> bool:
        return any(
            b.user_id == user_id and b.name == name and b.id != exclude_id
            for b in self._batches.values()
        )

    def _require(self, batch_id: str, *, user_id: str | None = None) -> Batch:
        """Return the stored batch, or raise :class:`BatchNotFoundError`.

        The load-and-authorize step shared by every id-addressed operation. A
        missing id — or, when ``user_id`` is given, one owned by another user —
        raises *not found* (never *forbidden*), so a user's batches stay invisible
        to others. User-scoped methods pass ``user_id``; the server-side ones
        (``update_status``, ``claim_for_processing``) omit it, looking the batch
        up globally.
        """
        batch = self._batches.get(batch_id)
        if batch is None or (user_id is not None and batch.user_id != user_id):
            raise BatchNotFoundError(batch_id)
        return batch

    def create(self, batch: Batch) -> Batch:
        with self._lock:
            # No exclude_id: the batch is not in the store yet (unlike rename).
            if self._name_taken(batch.user_id, batch.name):
                raise DuplicateBatchNameError(batch.name)
            self._batches[batch.id] = batch
            return batch

    def get(self, user_id: str, batch_id: str) -> Batch:
        with self._lock:
            return self._require(batch_id, user_id=user_id)

    def list_for_user(
        self,
        user_id: str,
        *,
        limit: int = DEFAULT_LIST_LIMIT,
        after: tuple[datetime, str] | None = None,
    ) -> list[Batch]:
        with self._lock:
            owned = [
                b for b in self._batches.values() if b.user_id == user_id
            ]
        # Order by (created DESC, id ASC): two stable passes (id first, then created
        # descending) leave a total order whose id tiebreak matches Firestore's
        # document-name tiebreak, so paging is identical across both backends.
        ordered = sorted(owned, key=lambda b: b.id)
        ordered.sort(key=lambda b: b.created, reverse=True)
        if after is not None:
            # Keep only batches strictly after the cursor in that order.
            created_after, id_after = after
            ordered = [
                b
                for b in ordered
                if b.created < created_after
                or (b.created == created_after and b.id > id_after)
            ]
        return ordered[:limit]

    def list_all_for_user(self, user_id: str) -> list[Batch]:
        with self._lock:
            return [
                b for b in self._batches.values() if b.user_id == user_id
            ]

    def rename(self, user_id: str, batch_id: str, name: str) -> Batch:
        with self._lock:
            batch = self._require(batch_id, user_id=user_id)
            if self._name_taken(user_id, name, exclude_id=batch_id):
                raise DuplicateBatchNameError(name)
            renamed = batch.rename(name)
            self._batches[batch_id] = renamed
            return renamed

    def confirm_upload(self, user_id: str, batch_id: str) -> Batch:
        with self._lock:
            batch = self._require(batch_id, user_id=user_id)
            if batch.status is not BatchStatus.CREATING:
                raise BatchNotConfirmableError(batch_id)
            return self._store(batch.with_status(BatchStatus.CREATED))

    def update_status(
        self,
        batch_id: str,
        status: BatchStatus,
        *,
        error_message: str | None = None,
    ) -> Batch:
        with self._lock:
            batch = self._require(batch_id)
            # Delegate to the entity so the updated-stamp and error_message
            # coupling live only in the domain.
            return self._store(
                batch.with_status(status, error_message=error_message)
            )

    def claim_for_processing(self, batch_id: str) -> Batch:
        with self._lock:
            batch = self._require(batch_id)
            if batch.status is not BatchStatus.CREATED:
                raise BatchNotProcessableError(batch_id)
            return self._store(batch.with_status(BatchStatus.PROCESSING))

    def claim_oldest_created(self) -> Batch | None:
        with self._lock:
            created = [
                b
                for b in self._batches.values()
                if b.status is BatchStatus.CREATED
            ]
            if not created:
                return None
            batch = min(created, key=lambda b: b.created)
            return self._store(batch.with_status(BatchStatus.PROCESSING))

    def fail_timed_out(
        self, older_than: datetime, *, error_message: str
    ) -> list[Batch]:
        with self._lock:
            stuck = [
                b
                for b in self._batches.values()
                if b.status in IN_PROGRESS_STATUSES and b.updated < older_than
            ]
            # Oldest-stuck first across both in-progress statuses (id breaks ties),
            # capped so one sweep can't do unbounded work (see TIMEOUT_SWEEP_LIMIT);
            # the rest clear on the next run. The Firestore backend reads
            # limit-per-status and merges to this same global (updated, id) order.
            stuck.sort(key=lambda b: (b.updated, b.id))
            return [
                self._store(
                    b.with_status(
                        BatchStatus.ERROR, error_message=error_message
                    )
                )
                for b in stuck[:TIMEOUT_SWEEP_LIMIT]
            ]

    def delete(self, user_id: str, batch_id: str) -> None:
        with self._lock:
            self._require(batch_id, user_id=user_id)
            del self._batches[batch_id]

    def check_readiness(self) -> None:
        # The in-memory backend has no composite indexes to be missing, so
        # readiness is always satisfiable — there is nothing to verify. The method
        # exists so the /ready route can probe Firestore and this double through
        # one uniform contract (the Firestore backend queries each index here).
        pass

    def _store(self, batch: Batch) -> Batch:
        """Persist ``batch`` under its id and return it (caller holds the lock)."""
        self._batches[batch.id] = batch
        return batch


__all__ = ["InMemoryBatchRepository"]
