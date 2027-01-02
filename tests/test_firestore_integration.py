"""Opt-in integration tests for FirestoreBatchRepository against the emulator.

The unit suite (``test_firestore_repository.py``) drives the repository against a
hand-written fake whose ``transactional`` decorator is a no-op and whose
transaction applies writes immediately. That exercises the repository's *logic*
but cannot model Firestore's transaction *isolation*, so the atomicity the design
relies on — a duplicate-name create race, a double-claim race — goes unverified
there (a regression that dropped ``@self._transactional`` would still pass).

These tests close that gap against a real Firestore transaction engine, the local
emulator. They are **opt-in**: the whole module is skipped unless
``FIRESTORE_EMULATOR_HOST`` is set (so the default, cloud-free suite and its
coverage gate are unaffected). To run them:

    gcloud emulators firestore start --host-port=localhost:8080
    FIRESTORE_EMULATOR_HOST=localhost:8080 pytest tests/test_firestore_integration.py

``google-cloud-firestore`` (a hard dependency of the package) is imported lazily
inside the fixture, so merely collecting this module never requires a live client.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterator

import pytest

from mf_ai_service.domain import Batch, BatchStatus
from mf_ai_service.repository import (
    BatchNotConfirmableError,
    BatchNotFoundError,
    BatchNotProcessableError,
    DuplicateBatchNameError,
    FirestoreBatchRepository,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("FIRESTORE_EMULATOR_HOST"),
    reason="Firestore emulator not running (set FIRESTORE_EMULATOR_HOST to enable)",
)

# Concurrency for the race tests. Kept modest (not the unit suite's 16): real
# Firestore transactions retry on contention, and a swarm on the emulator can
# exhaust those retries and surface a transport abort instead of the domain error
# under test. A handful still forces genuine overlap while staying well inside the
# transaction's retry budget.
_RACERS = 5


@pytest.fixture
def repo() -> Iterator[FirestoreBatchRepository]:
    """A repository on a throwaway collection in the emulator, cleaned up after."""
    from google.cloud import firestore

    client = firestore.Client(
        project="demo-mf-ai-service", database="(default)"
    )
    collection = f"itest_batches_{uuid.uuid4().hex}"
    try:
        yield FirestoreBatchRepository(client, collection=collection)
    finally:
        for doc in client.collection(collection).stream():
            doc.reference.delete()


def test_emulator_round_trip(repo: FirestoreBatchRepository) -> None:
    # Confirms the wiring: a batch created against the real emulator reads back,
    # advances status, and deletes — the same contract the fake stands in for.
    batch = repo.create(Batch(user_id="u1", name="b1"))
    assert repo.get("u1", batch.id).name == "b1"
    repo.update_status(batch.id, BatchStatus.CREATED)
    assert repo.get("u1", batch.id).status is BatchStatus.CREATED
    repo.delete("u1", batch.id)
    with pytest.raises(BatchNotFoundError):
        repo.get("u1", batch.id)


# --- real query + cursor semantics -------------------------------------------
#
# The unit suite drives list_for_user through the hand-written fake, which
# *reimplements* order_by + the exclusive start_after({"created", "id"}) cursor.
# These run the same paging against real Firestore, so a divergence between the
# fake's cursor logic and the real backend's (which only shows up here, not under
# the fake) is caught. The emulator does not require the composite index the
# README lists for production, so no index setup is needed.


def test_list_for_user_paginates_newest_first(
    repo: FirestoreBatchRepository,
) -> None:
    from datetime import UTC, datetime, timedelta

    base = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(5):
        repo.create(
            Batch(user_id="u1", name=f"b{i}", created=base + timedelta(hours=i))
        )
    # Newest first: b4, b3, b2, b1, b0 — paged two at a time via start_after.
    page1 = repo.list_for_user("u1", limit=2)
    assert [b.name for b in page1] == ["b4", "b3"]
    page2 = repo.list_for_user(
        "u1", limit=2, after=(page1[-1].created, page1[-1].id)
    )
    assert [b.name for b in page2] == ["b2", "b1"]
    page3 = repo.list_for_user(
        "u1", limit=2, after=(page2[-1].created, page2[-1].id)
    )
    assert [b.name for b in page3] == ["b0"]
    # A cursor past the end yields an empty page, not an error.
    assert (
        repo.list_for_user(
            "u1", limit=2, after=(page3[-1].created, page3[-1].id)
        )
        == []
    )


def test_list_for_user_cursor_tiebreaks_on_equal_created(
    repo: FirestoreBatchRepository,
) -> None:
    # The subtle half of the cursor: batches sharing a `created` timestamp page by
    # the id-ascending tiebreak, so the (created DESC, id ASC) composite cursor must
    # neither skip nor repeat one. Drive it against real start_after rather than the
    # fake's approximation. With equal `created`, the full order is purely id ASC.
    from datetime import UTC, datetime

    same = datetime(2026, 1, 1, tzinfo=UTC)
    created_ids = {
        repo.create(Batch(user_id="u1", name=f"b{i}", created=same)).id
        for i in range(5)
    }
    seen: list[str] = []
    after: tuple[datetime, str] | None = None
    while True:
        page = repo.list_for_user("u1", limit=2, after=after)
        if not page:
            break
        seen.extend(b.id for b in page)
        after = (page[-1].created, page[-1].id)
    # Each batch returned exactly once, in ascending id order (the tiebreak).
    assert seen == sorted(created_ids)


def test_concurrent_create_same_name_lets_exactly_one_win(
    repo: FirestoreBatchRepository,
) -> None:
    # The real guarantee the fake can't prove: the create transaction's
    # check-then-write is atomic, so simultaneous creates of one (user, name)
    # resolve to exactly one winner and the rest to DuplicateBatchNameError —
    # never two rows sharing a name.
    barrier = threading.Barrier(_RACERS)
    successes: list[Batch] = []
    conflicts: list[DuplicateBatchNameError] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            created = repo.create(Batch(user_id="u1", name="dup"))
        except DuplicateBatchNameError as exc:
            with guard:
                conflicts.append(exc)
        else:
            with guard:
                successes.append(created)

    threads = [threading.Thread(target=worker) for _ in range(_RACERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(successes) == 1
    assert len(conflicts) == _RACERS - 1
    assert len(repo.list_for_user("u1")) == 1


def test_concurrent_claim_for_processing_lets_exactly_one_win(
    repo: FirestoreBatchRepository,
) -> None:
    # The claim transaction's read-status-then-flip is atomic, so two /process
    # workers racing for one 'created' batch can't both win: exactly one gets it,
    # the rest see BatchNotProcessableError.
    batch = repo.create(Batch(user_id="u1", name="b1"))
    repo.update_status(batch.id, BatchStatus.CREATED)

    barrier = threading.Barrier(_RACERS)
    claimed: list[Batch] = []
    rejected: list[BatchNotProcessableError] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            got = repo.claim_for_processing(batch.id)
        except BatchNotProcessableError as exc:
            with guard:
                rejected.append(exc)
        else:
            with guard:
                claimed.append(got)

    threads = [threading.Thread(target=worker) for _ in range(_RACERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(claimed) == 1
    assert len(rejected) == _RACERS - 1
    assert repo.get("u1", batch.id).status is BatchStatus.PROCESSING


def test_concurrent_confirm_upload_lets_exactly_one_win(
    repo: FirestoreBatchRepository,
) -> None:
    # The confirm transaction's check-then-flip (creating -> created) is atomic, so
    # two clients confirming the same batch's uploads at once can't both win:
    # exactly one flips it to 'created', the rest see BatchNotConfirmableError
    # (never a double-confirm that re-stamps an already-created batch). The same
    # isolation guarantee as the create/claim races, for the upload-confirm step.
    batch = repo.create(Batch(user_id="u1", name="b1"))  # born 'creating'

    barrier = threading.Barrier(_RACERS)
    confirmed: list[Batch] = []
    rejected: list[BatchNotConfirmableError] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            got = repo.confirm_upload("u1", batch.id)
        except BatchNotConfirmableError as exc:
            with guard:
                rejected.append(exc)
        else:
            with guard:
                confirmed.append(got)

    threads = [threading.Thread(target=worker) for _ in range(_RACERS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(confirmed) == 1
    assert len(rejected) == _RACERS - 1
    assert repo.get("u1", batch.id).status is BatchStatus.CREATED


def test_concurrent_claim_oldest_created_claims_each_once(
    repo: FirestoreBatchRepository,
) -> None:
    # claim_oldest_created selects its target with a QUERY inside the transaction
    # (not a point read like claim_for_processing), so its atomicity rests on
    # Firestore's in-transaction query isolation — a path the fake, whose
    # transaction is a no-op, cannot model. Seed as many 'created' batches as
    # racers and release the workers together: each batch must be claimed exactly
    # once (no two workers get the same one, none dropped). A losing transaction
    # aborts and retries, re-reading the next oldest.
    #
    # Deliberately fewer racers than the single-batch races above (_RACERS): those
    # resolve in a couple of attempts (the losers just see the batch is no longer
    # claimable), whereas here a worker can lose to each earlier winner in turn, so
    # worst-case retries grow with the racer count — keep it well under Firestore's
    # per-transaction retry budget so the test stays deterministic.
    from datetime import UTC, datetime, timedelta

    racers = 3
    base = datetime(2026, 1, 1, tzinfo=UTC)
    ids = set()
    for i in range(racers):
        created = repo.create(
            Batch(user_id="u1", name=f"b{i}", created=base + timedelta(seconds=i))
        )
        repo.update_status(created.id, BatchStatus.CREATED)
        ids.add(created.id)

    barrier = threading.Barrier(racers)
    claimed: list[Batch] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait()
        got = repo.claim_oldest_created()
        if got is not None:
            with guard:
                claimed.append(got)

    threads = [threading.Thread(target=worker) for _ in range(racers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    claimed_ids = [b.id for b in claimed]
    # No batch claimed twice (the atomicity guarantee), and every one was claimed.
    assert len(claimed_ids) == len(set(claimed_ids))
    assert set(claimed_ids) == ids
    assert all(
        repo.get("u1", batch_id).status is BatchStatus.PROCESSING
        for batch_id in ids
    )


def test_fail_timed_out_sweeps_stuck_in_progress_batches(
    repo: FirestoreBatchRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sweep's phase-1 candidate queries (status == s AND updated < cutoff,
    # ordered by updated) and its per-doc _fail_one transactions run against real
    # Firestore here, not the fake — so the real query shape and the transactional
    # flip are exercised end to end. (The emulator does not require the production
    # (status, updated) composite index, so no index setup is needed.)
    from datetime import UTC, datetime, timedelta

    old = datetime(2026, 1, 1, tzinfo=UTC)
    # Pin the clock so each flip stamps `updated` to `old` (update_status reads the
    # module-level _now at call time; re-stamping 'creating' via update_status is
    # how the creating batch gets an old `updated` too).
    monkeypatch.setattr("mf_ai_service.domain.batch._now", lambda: old)
    creating = repo.create(Batch(user_id="u1", name="c"))
    repo.update_status(creating.id, BatchStatus.CREATING)  # re-stamp updated=old
    processing = repo.create(Batch(user_id="u2", name="p"))
    repo.update_status(processing.id, BatchStatus.PROCESSING)
    # A recent in-progress batch (updated after the cutoff) must be left alone.
    recent = old + timedelta(hours=2)
    monkeypatch.setattr("mf_ai_service.domain.batch._now", lambda: recent)
    fresh = repo.create(Batch(user_id="u1", name="r"))
    repo.update_status(fresh.id, BatchStatus.PROCESSING)

    cutoff = old + timedelta(hours=1)
    timed_out = repo.fail_timed_out(cutoff, error_message="timed out")

    assert {b.id for b in timed_out} == {creating.id, processing.id}
    assert all(b.status is BatchStatus.ERROR for b in timed_out)
    assert repo.get("u1", creating.id).status is BatchStatus.ERROR
    assert repo.get("u2", processing.id).status is BatchStatus.ERROR
    assert repo.get("u1", fresh.id).status is BatchStatus.PROCESSING  # untouched


def test_fail_timed_out_skips_batch_that_recovered_mid_sweep(
    repo: FirestoreBatchRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Real per-doc isolation: a batch that leaves the in-progress state between the
    # candidate query and its flip must be skipped by _fail_one's transactional
    # re-check, so a job that finished in that window is never clobbered back to
    # 'error'. Verified here against real Firestore transactions (the unit suite
    # drives the same race against the no-op fake transaction).
    from datetime import UTC, datetime, timedelta

    old = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr("mf_ai_service.domain.batch._now", lambda: old)
    stuck = repo.create(Batch(user_id="u1", name="stuck"))
    repo.update_status(stuck.id, BatchStatus.PROCESSING)
    recovered = repo.create(Batch(user_id="u1", name="recovered"))
    repo.update_status(recovered.id, BatchStatus.PROCESSING)

    # Simulate the race: `recovered` finishes (→ processed) in the window before
    # its flip. Wrap _fail_one so the first touch of `recovered` drives it to
    # processed, then delegates to the real (transactional) flip.
    real_fail_one = repo._fail_one

    def racing_fail_one(batch_id: str, *, error_message: str) -> Batch | None:
        if batch_id == recovered.id:
            repo.update_status(recovered.id, BatchStatus.PROCESSED)
        return real_fail_one(batch_id, error_message=error_message)

    monkeypatch.setattr(repo, "_fail_one", racing_fail_one)

    cutoff = old + timedelta(hours=1)
    timed_out = repo.fail_timed_out(cutoff, error_message="timed out")

    # Only the genuinely-stuck batch is timed out; the recovered one is left as it
    # finished.
    assert {b.id for b in timed_out} == {stuck.id}
    assert repo.get("u1", recovered.id).status is BatchStatus.PROCESSED
