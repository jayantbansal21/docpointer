import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import UUID

import psycopg
import pytest

from docpointer.config import Settings
from docpointer.store import Job, JobView, JsonFormatter, Store
from docpointer.types import ExtractionError, ExtractionResult, FieldSpec, Usage
from docpointer.worker import PipelineCrash, Worker

FIELDS = [FieldSpec(name="total")]
PRIVATE_TEXT = "private-document-text"


def fake_run(
    data: bytes, fields: list[FieldSpec], settings: Settings, before_paid: Callable[[], None]
) -> ExtractionResult:
    """Run in the child process. The document is an order: "<command> <argument>"."""
    command, _, argument = data.decode().partition(" ")
    if command == "paid":
        before_paid()
        command = argument
    if command == "hang":
        time.sleep(60)
    if command == "sleep":
        time.sleep(float(argument))
    if command == "die":
        os._exit(1)
    if command == "abort":
        signal.signal(signal.SIGABRT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGABRT)
    if command == "slow_file":
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        time.sleep(60)
    if command == "bug":
        raise ValueError(PRIVATE_TEXT)
    if command == "permanent":
        raise ExtractionError("no_text", "The OCR found no text.")
    if command == "flaky":  # fails until the marker file has two lines
        marker = Path(argument)
        lines = marker.read_text().count("\n") if marker.exists() else 0
        if lines < 2:
            marker.write_text("x\n" * (lines + 1))
            raise ExtractionError("model_unavailable", "The model does not answer.", retryable=True)
    if command == "always_down":
        raise ExtractionError("model_unavailable", "The model does not answer.", retryable=True)
    model = "\ud800" if command == "surrogate" else "fake"
    cost = float("nan") if command == "nan" else 0.5
    usage = Usage(model=model, input_tokens=11, output_tokens=7, cost_usd=cost)
    return ExtractionResult(pages=[], words=[], fields=[], timings_ms={"ocr": 3}, usage=usage)


@pytest.fixture
def worker(settings: Settings, store: Store) -> Iterator[Worker]:
    worker = Worker(settings, store, pipeline="test_worker:fake_run")
    yield worker
    worker.close()


def submit(store: Store, order: str) -> UUID:
    return store.submit("10.0.0.1", order.encode(), FIELDS)[0]


def view(store: Store, job_id: UUID) -> JobView:
    found = store.get(job_id)
    assert found
    return found


def wait_for_state(store: Store, job_id: UUID, state: str, seconds: float = 20) -> JobView:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if (found := view(store, job_id)).state == state:
            return found
        time.sleep(0.05)
    raise AssertionError(f"The job did not reach the state {state}: {found.state}")


def test_success(worker: Worker, store: Store) -> None:
    job_id = submit(store, "ok")
    assert worker.run_once()
    assert not worker.run_once()
    done = view(store, job_id)
    assert (done.state, done.attempts) == ("done", 1)
    assert done.result and done.result["usage"]["input_tokens"] == 11


def test_retry_then_success(worker: Worker, store: Store, tmp_path: Path) -> None:
    job_id = submit(store, f"flaky {tmp_path / 'marker'}")
    worker.run_once()
    assert view(store, job_id).state == "queued"
    worker.run_once()
    worker.run_once()
    done = view(store, job_id)
    assert (done.state, done.attempts, done.error_code) == ("done", 3, None)


def test_retry_waits(settings: Settings, store: Store, db: psycopg.Connection) -> None:
    worker = Worker(settings.model_copy(update={"retry_base_s": 100}), store, "test_worker:fake_run")
    submit(store, "always_down")
    for low, high in ((50, 150), (100, 300)):
        assert worker.run_once()
        assert not worker.run_once()
        row = db.execute("SELECT extract(epoch FROM available_at - now())::float8 FROM jobs").fetchone()
        assert row and low - 5 < row[0] <= high
        db.execute("UPDATE jobs SET available_at = now()")
    worker.close()


def test_retries_end_at_max_attempts(worker: Worker, store: Store) -> None:
    job_id = submit(store, "always_down")
    while worker.run_once():
        pass
    failed = view(store, job_id)
    assert (failed.state, failed.attempts, failed.error_code) == ("failed", 3, "model_unavailable")


def test_permanent_failure_has_one_attempt(worker: Worker, store: Store, db: psycopg.Connection) -> None:
    job_id = submit(store, "permanent")
    worker.run_once()
    failed = view(store, job_id)
    assert (failed.state, failed.attempts, failed.error_code) == ("failed", 1, "no_text")
    assert db.execute("SELECT document FROM jobs").fetchone() == (None,)


def test_unknown_exception_shows_no_detail(
    worker: Worker, store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "docpointer")
    job_id = submit(store, "bug")
    worker.run_once()
    failed = view(store, job_id)
    assert (failed.state, failed.error_code) == ("failed", "internal_error")
    assert PRIVATE_TEXT not in str(failed)
    lines = [JsonFormatter().format(record) for record in caplog.records]
    assert "ValueError" in lines[-1] and PRIVATE_TEXT not in "".join(lines)


def test_log_line_of_a_job(worker: Worker, store: Store, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, "docpointer")
    job_id = submit(store, "ok")
    worker.run_once()
    entry = json.loads(JsonFormatter().format(caplog.records[-1]))
    assert entry["event"] == "job_done"
    assert entry["job_id"] == str(job_id)
    assert (entry["attempt"], entry["output_tokens"], entry["cost_usd"]) == (1, 7, 0.5)
    assert entry["timings_ms"] == {"ocr": 3}


@pytest.mark.parametrize(
    ("order", "code"),
    [
        ("hang", "timeout"),
        ("die", "internal_error"),
        ("slow_file", "broken_file"),
        ("abort", "broken_file"),
        ("paid abort", "internal_error"),
    ],
)
def test_worker_survives_a_bad_pipeline(worker: Worker, store: Store, order: str, code: str) -> None:
    bad = submit(store, order)
    good = submit(store, "ok")
    started = time.monotonic()
    worker.run_once()
    assert time.monotonic() - started < 10
    assert (view(store, bad).state, view(store, bad).error_code) == ("failed", code)
    worker.run_once()
    assert view(store, good).state == "done"


def test_worker_that_is_killed_loses_no_job(settings: Settings, store: Store, db: psycopg.Connection) -> None:
    job_id = submit(store, "sleep 1.5")
    code = (
        "from docpointer.config import Settings; from docpointer.store import Store\n"
        "from docpointer.worker import Worker\n"
        "import sys\n"
        "if __name__ == '__main__':\n"
        "    settings = Settings(_env_file=None, database_url=sys.argv[1], job_timeout_s=2)\n"
        "    store = Store(settings); store.open()\n"
        "    Worker(settings, store, 'test_worker:fake_run').run_forever()\n"
    )
    path = os.pathsep.join(["src", "tests"])
    process = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", code, settings.database_url], env={**os.environ, "PYTHONPATH": path}
    )
    wait_for_state(store, job_id, "running")
    process.send_signal(signal.SIGKILL)
    process.wait()

    assert store.claim() is None  # the lease of the dead worker still holds
    db.execute("UPDATE jobs SET available_at = now()")
    worker = Worker(settings, store, "test_worker:fake_run")
    worker.run_once()
    worker.close()
    done = view(store, job_id)
    assert (done.state, done.attempts) == ("done", 2)


@pytest.mark.parametrize(("order", "state", "attempts"), [("sleep 1", "done", 1), ("hang", "queued", 0)])
def test_stop_finishes_or_releases_the_job(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch, order: str, state: str, attempts: int
) -> None:
    monkeypatch.setattr("docpointer.worker.STOP_GRACE_S", 3)
    worker = Worker(settings.model_copy(update={"job_timeout_s": 30}), store, "test_worker:fake_run")
    job_id = submit(store, order)
    thread = threading.Thread(target=worker.run_forever)
    thread.start()
    wait_for_state(store, job_id, "running")
    worker.stop()
    thread.join(10)
    assert not thread.is_alive()
    assert (view(store, job_id).state, view(store, job_id).attempts) == (state, attempts)


def test_the_real_command_logs_and_stops_on_sigterm(settings: Settings) -> None:
    env = {**os.environ, "PYTHONPATH": "src", "DATABASE_URL": settings.database_url, "OPENAI_API_KEY": ""}
    command = [sys.executable, "-m", "docpointer.worker"]
    with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, text=True) as process:  # noqa: S603
        assert process.stdout
        assert json.loads(process.stdout.readline())["event"] == "worker_started"
        process.send_signal(signal.SIGTERM)
        assert json.loads(process.stdout.readline())["event"] == "worker_stopped"
        assert process.wait(10) == 0


def test_slow_start_does_not_stop_the_worker(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = Worker(settings, store, "test_worker:fake_run")
    monkeypatch.setattr("docpointer.worker.START_TIMEOUT_S", 0)

    def recover(_: float) -> None:
        monkeypatch.setattr("docpointer.worker.START_TIMEOUT_S", 60)
        if store.get(job_id).state == "done":  # type: ignore[union-attr]
            worker.stop()

    monkeypatch.setattr("docpointer.worker.time.sleep", recover)
    job_id = submit(store, "ok")
    worker.run_forever()
    assert view(store, job_id).state == "done"


def test_invalid_unicode_is_an_error_and_not_a_crash(
    worker: Worker, store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, "docpointer")
    job_id = submit(store, "surrogate")
    worker.run_once()
    assert view(store, job_id).error_code == "internal_error"
    assert "SerializationError" in caplog.records[-1].data["crash"]  # type: ignore[attr-defined]


def test_each_job_gets_a_new_process(worker: Worker, store: Store) -> None:
    children = []
    for _ in range(2):
        submit(store, "ok")
        worker._pipeline.start()
        children.append(worker._pipeline._process)
        worker.run_once()
    assert children[0] is not children[1]


def test_invalid_reply_does_not_stop_the_worker(worker: Worker, store: Store) -> None:
    job_id = submit(store, "nan")
    worker.run_once()
    assert view(store, job_id).error_code == "internal_error"


def test_worker_that_cannot_start_ends(
    settings: Settings, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("docpointer.worker.CRASH_WAIT_S", 0)
    worker = Worker(settings, store, "test_worker:does_not_exist")
    with pytest.raises(PipelineCrash):
        worker.run_forever()


def test_no_new_job_after_a_stop(worker: Worker, store: Store) -> None:
    job_id = submit(store, "ok")
    worker.stop()
    worker.run_once()
    assert view(store, job_id).attempts == 0


def test_a_short_database_stop_does_not_lose_a_result(
    worker: Worker, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = submit(store, "ok")
    real, calls = store.finish, []

    def finish(job: Job, result: ExtractionResult) -> bool:
        calls.append(job.id)
        if len(calls) < 3:
            raise psycopg.OperationalError("The connection is closed.")
        return real(job, result)

    monkeypatch.setattr(store, "finish", finish)
    worker.run_once()
    assert (view(store, job_id).state, len(calls)) == ("done", 3)


@pytest.mark.parametrize("ending", ["die", "hang", "bug"])
@pytest.mark.parametrize("paid", [True, False])
def test_only_a_job_with_a_paid_request_counts(
    worker: Worker, store: Store, db: psycopg.Connection, ending: str, paid: bool
) -> None:
    job_id = submit(store, f"paid {ending}" if paid else ending)
    worker.run_once()
    assert view(store, job_id).state == "failed"
    assert db.execute("SELECT paid FROM runs WHERE job_id = %s", (job_id,)).fetchone() == (paid,)


def test_an_earlier_attempt_can_have_a_paid_request(
    worker: Worker, store: Store, db: psycopg.Connection
) -> None:
    job_id = submit(store, "die")
    db.execute("UPDATE jobs SET attempts = 1 WHERE id = %s", (job_id,))
    db.commit()
    worker.run_once()
    assert db.execute("SELECT paid FROM runs WHERE job_id = %s", (job_id,)).fetchone() == (True,)
