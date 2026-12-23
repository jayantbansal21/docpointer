from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import psycopg
import pytest

from docpointer.config import Settings
from docpointer.store import IdempotencyConflict, LimitReached, Store
from docpointer.types import ExtractionResult, FieldSpec, Usage

FIELDS = [FieldSpec(name="total", kind="money")]
RESULT = ExtractionResult(
    pages=[], words=[], fields=[], timings_ms={"ocr": 1},
    usage=Usage(model="fake", input_tokens=1, output_tokens=1, cost_usd=0),
)  # fmt: skip


def end_lease(db: psycopg.Connection) -> None:
    db.execute("UPDATE jobs SET available_at = now() - interval '1 second'")


def count(db: psycopg.Connection, table: str) -> int:
    row = db.execute(f"SELECT count(*) FROM {table}").fetchone()  # noqa: S608
    assert row
    return int(row[0])


def submit_at_once(submit: Callable[[int], tuple[UUID, str]], calls: int) -> tuple[list[UUID], list[str]]:
    """Return the job ids and the codes of the refused calls."""

    def call(number: int) -> UUID | str:
        try:
            return submit(number)[0]
        except LimitReached as error:
            return error.code

    with ThreadPoolExecutor(calls) as pool:
        answers = list(pool.map(call, range(calls)))
    return [a for a in answers if isinstance(a, UUID)], [a for a in answers if isinstance(a, str)]


def test_two_workers_never_get_the_same_job(store: Store) -> None:
    ids = {store.submit(f"10.0.0.{n}", b"doc", FIELDS)[0] for n in range(6)}
    with ThreadPoolExecutor(10) as pool:
        jobs = [job for job in pool.map(lambda _: store.claim(), range(10)) if job]
    assert len(jobs) == 6
    assert {job.id for job in jobs} == ids


def test_a_stale_worker_cannot_overwrite_a_newer_one(store: Store, db: psycopg.Connection) -> None:
    job_id, _ = store.submit("10.0.0.1", b"doc", FIELDS)
    old = store.claim()
    assert old and store.claim() is None  # the lease holds
    end_lease(db)
    new = store.claim()
    assert new and new.id == old.id and new.attempt == 2

    assert not store.fail(old, "internal_error", "stale")
    assert not store.finish(old, RESULT)
    assert not store.retry(old, 0)
    assert not store.release(old)
    assert store.finish(new, RESULT)
    assert not store.finish(old, RESULT)
    view = store.get(job_id)
    assert view and view.state == "done" and view.error_code is None


def test_a_job_that_loses_every_worker_fails(store: Store, db: psycopg.Connection) -> None:
    job_id, _ = store.submit("10.0.0.1", b"doc", FIELDS)
    for _ in range(3):
        assert store.claim()
        end_lease(db)
    assert store.claim() is None
    assert store.sweep() == (1, 0)
    view = store.get(job_id)
    assert view and (view.state, view.error_code, view.attempts) == ("failed", "internal_error", 3)


def test_release_does_not_use_up_an_attempt(store: Store) -> None:
    store.submit("10.0.0.1", b"doc", FIELDS)
    first = store.claim()
    assert first and store.release(first)
    second = store.claim()
    assert second and second.attempt == 1 and second.lease_token != first.lease_token


def test_document_goes_at_the_end_and_result_goes_after_its_time(
    store: Store, db: psycopg.Connection
) -> None:
    job_id, _ = store.submit("10.0.0.1", b"doc", FIELDS)
    job = store.claim()
    assert job and job.document == b"doc"
    store.finish(job, RESULT)
    assert db.execute("SELECT document FROM jobs").fetchone() == (None,)
    assert store.sweep() == (0, 0)

    db.execute("UPDATE jobs SET expires_at = now()")
    assert store.get(job_id) is None  # also before the sweep
    assert store.sweep() == (0, 1)
    assert count(db, "jobs") == 0
    assert count(db, "runs") == 1  # the daily limit still counts this run


def test_old_runs_leave_the_table(store: Store, db: psycopg.Connection) -> None:
    db.execute(
        "INSERT INTO runs (client_hash, created_at) VALUES ('a', now() - interval '25 hours'), ('a', now())"
    )
    store.sweep()
    assert count(db, "runs") == 1


def test_ip_limit_holds_for_concurrent_requests(store: Store) -> None:
    ids, refused = submit_at_once(lambda _: store.submit("10.0.0.1", b"doc", FIELDS), 10)
    assert len(ids) == 5
    assert set(refused) == {"ip_limit"}


def test_queue_limit_holds_for_concurrent_requests(store: Store) -> None:
    ids, refused = submit_at_once(lambda n: store.submit(f"10.0.0.{n}", b"doc", FIELDS), 10)
    assert len(ids) == 6
    assert set(refused) == {"queue_full"}


def test_daily_limit_holds_for_concurrent_requests(settings: Settings, db: psycopg.Connection) -> None:
    store = Store(settings.model_copy(update={"max_queued_jobs": 100}))
    store.open()
    ids, refused = submit_at_once(lambda n: store.submit(f"10.0.0.{n}", b"doc", FIELDS), 10)
    store.close()
    assert len(ids) == 8
    assert set(refused) == {"daily_limit"}
    assert count(db, "runs") == 8  # a refused request does not count


def test_retry_after_is_the_time_until_the_oldest_run_leaves(store: Store, db: psycopg.Connection) -> None:
    for _ in range(5):
        store.submit("10.0.0.1", b"doc", FIELDS)
    db.execute(
        "UPDATE runs SET created_at = now() - interval '50 minutes' WHERE id = (SELECT min(id) FROM runs)"
    )
    with pytest.raises(LimitReached) as caught:
        store.submit("10.0.0.1", b"doc", FIELDS)
    assert 590 <= caught.value.retry_after_s <= 601


def test_a_limit_of_zero_stops_all_runs(settings: Settings) -> None:
    store = Store(settings.model_copy(update={"runs_per_day": 0}))
    store.open()
    with pytest.raises(LimitReached):
        store.submit("10.0.0.1", b"doc", FIELDS)
    store.close()


def test_concurrent_requests_with_one_key_make_one_job(store: Store, db: psycopg.Connection) -> None:
    ids, refused = submit_at_once(lambda _: store.submit("10.0.0.1", b"doc", FIELDS, "key"), 10)
    assert len(ids) == 10 and len(set(ids)) == 1 and not refused
    assert count(db, "runs") == 1


def test_a_key_belongs_to_one_visitor_and_one_request(store: Store, db: psycopg.Connection) -> None:
    first, _ = store.submit("10.0.0.1", b"doc", FIELDS, "key")
    other, _ = store.submit("10.0.0.2", b"doc", FIELDS, "key")
    assert other != first
    with pytest.raises(IdempotencyConflict):
        store.submit("10.0.0.1", b"other", FIELDS, "key")

    job = store.claim()
    assert job and store.finish(job, RESULT)
    db.execute("UPDATE jobs SET expires_at = now() WHERE state = 'done'")
    again, _ = store.submit("10.0.0.1", b"doc", FIELDS, "key")
    assert again not in (first, other)


def test_the_database_has_no_raw_address(store: Store, db: psycopg.Connection) -> None:
    store.submit("10.0.0.1", b"doc", FIELDS)
    row = db.execute("SELECT client_hash FROM runs").fetchone()
    assert row and len(row[0]) == 32 and b"10.0.0.1" not in row[0]


def test_a_nul_character_from_the_ocr_is_stored(store: Store) -> None:
    job_id, _ = store.submit("10.0.0.1", b"doc", [FieldSpec(name="a\x00b")])
    job = store.claim()
    assert job and job.fields[0].name == "a\x00b"
    assert store.finish(job, RESULT.model_copy(update={"timings_ms": {"a\x00": 1}}))
    view = store.get(job_id)
    assert view and view.result and view.result["timings_ms"] == {"a\x00": 1}


def test_active_jobs_of_one_client(settings: Settings) -> None:
    store = Store(settings.model_copy(update={"active_jobs_per_ip": 1}))
    store.open()
    fields = [FieldSpec(name="total", kind="money")]
    store.submit("a", b"x", fields)
    with pytest.raises(LimitReached, match="queue_full"):
        store.submit("a", b"y", fields)
    store.submit("b", b"x", fields)
    store.close()


def test_a_run_that_fails_before_the_paid_requests_does_not_use_the_limit(store: Store) -> None:
    for _ in range(5):
        store.submit("10.0.0.1", b"doc", FIELDS)
        job = store.claim()
        assert job and store.fail(job, "no_text", "The OCR found no text in this file.")
    store.submit("10.0.0.1", b"doc", FIELDS)


def test_unpaid_runs_have_their_own_limit(store: Store) -> None:
    for _ in range(15):
        store.submit("10.0.0.1", b"doc", FIELDS)
        job = store.claim()
        assert job and store.fail(job, "broken_file", "The file is damaged.")
    with pytest.raises(LimitReached):
        store.submit("10.0.0.1", b"doc", FIELDS)


def test_a_paid_failure_uses_the_limit(store: Store) -> None:
    for _ in range(5):
        store.submit("10.0.0.1", b"doc", FIELDS)
        job = store.claim()
        assert job and store.fail(job, "model_unavailable", "The model did not answer.")
    with pytest.raises(LimitReached):
        store.submit("10.0.0.1", b"doc", FIELDS)


def test_a_key_of_a_failed_job_starts_a_new_job(store: Store) -> None:
    first, _ = store.submit("10.0.0.1", b"doc", FIELDS, "key")
    job = store.claim()
    assert job and store.fail(job, "model_unavailable", "The model did not answer.")
    with pytest.raises(IdempotencyConflict):
        store.submit("10.0.0.1", b"other", FIELDS, "key")
    second, state = store.submit("10.0.0.1", b"doc", FIELDS, "key")
    assert second != first and state == "queued"
