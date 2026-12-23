"""Take jobs from Postgres and run the pipeline. Run it with: python -m docpointer.worker"""

import contextlib
import logging
import multiprocessing
import pkgutil
import random
import re
import resource
import signal
import sys
import time
from collections.abc import Callable
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from pathlib import Path

import psycopg
from pydantic import BaseModel

from docpointer.config import Settings, get_settings
from docpointer.store import Job, Store, configure_logging, describe_exception
from docpointer.types import ExtractionError, ExtractionResult, FieldSpec

log = logging.getLogger("docpointer.worker")  # with "python -m", __name__ is "__main__"

Pipeline = Callable[[bytes, list[FieldSpec], Settings, Callable[[], None]], ExtractionResult]

PIPELINE = "docpointer.pipeline:run"
POLL_S = 0.5
SWEEP_S = 30
START_TIMEOUT_S = 60
CRASH_WAIT_S = 5
MAX_START_FAILURES = 5
# Docker sends SIGKILL 10 seconds after SIGTERM. The release of the job must fit before that.
STOP_GRACE_S = 7
# A crash of native code. SIGKILL is not here, because it can be a problem of the server.
CRASH_SIGNALS = {signal.SIGABRT, signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGFPE}
PAID = b"paid"  # the child sends it before the first paid request
SAVE_RETRY_S = 10  # less than the margin of the lease


class PipelineCrash(Exception):
    """The pipeline raised an unknown exception, or its process ended."""


class JobTimeout(Exception):
    """The pipeline used all of job_timeout_s."""


class Stopped(Exception):
    """The worker must stop, and the job did not finish in the grace time."""


class Reply(BaseModel):
    """The message from the child. It is JSON, because a pickle from a hostile document can run code."""

    result: ExtractionResult | None = None
    error: tuple[str, str, bool] | None = None
    crash: str = ""


class PipelineProcess:
    """A child process that is ready before its job arrives. Each job gets a new process.

    The pipeline runs native code (OCR, PDF). Python cannot stop a thread that hangs there, but it can kill
    a process. A crash of the native code also ends only the child.
    """

    def __init__(self, settings: Settings, pipeline: str = PIPELINE) -> None:
        self._settings = settings
        self._pipeline = pipeline
        self._process: BaseProcess | None = None
        self._connection: Connection | None = None
        self.paid = False  # the present job sent a paid request, or can send one

    def start(self) -> None:
        """Start the child if there is none. The start time does not count as job time."""
        if self._process and self._process.is_alive():
            return
        self.kill()
        context = multiprocessing.get_context("spawn")
        self._connection, child_end = context.Pipe()
        self._process = context.Process(
            target=_child, args=(child_end, self._pipeline, self._settings), daemon=True
        )
        self._process.start()
        child_end.close()
        try:
            if not self._connection.poll(START_TIMEOUT_S):
                self.kill()  # a process that is not ready must not get a job
                raise PipelineCrash("The pipeline process did not start in time.")
            self._connection.recv_bytes()
        except (EOFError, OSError):
            self.kill()
            raise PipelineCrash("The pipeline process did not start.") from None

    def run(
        self, document: bytes, fields: list[FieldSpec], should_stop: Callable[[], bool] = lambda: False
    ) -> ExtractionResult:
        self.paid = False
        self.start()
        if self._connection is None:
            raise PipelineCrash("There is no pipeline process.")
        try:
            self._connection.send((document, fields))
            deadline = time.monotonic() + self._settings.job_timeout_s
            self._wait(self._connection, deadline, should_stop)
            message = self._connection.recv_bytes()
            if message == PAID:
                self.paid = True
                self._wait(self._connection, deadline, should_stop)
                message = self._connection.recv_bytes()
            reply = Reply.model_validate_json(message)
        except (EOFError, OSError, ValueError):  # ValueError: the reply is not valid
            code = self._exit_code()
            self.kill()
            if code == -signal.SIGALRM:  # the time limit for the file in the pipeline
                raise ExtractionError("broken_file", "The file takes too long to open.") from None
            if code is not None and -code in CRASH_SIGNALS and not self.paid:
                # Before the paid step, only the PDF, image and OCR libraries run native code.
                log.warning("file_crash", extra={"data": {"exit_code": code}})
                raise ExtractionError(
                    "broken_file",
                    "The server cannot open this file. Save it as a new PDF or as an image, and try again.",
                ) from None
            raise PipelineCrash(f"The pipeline process ended with the code {code}.") from None
        if reply.error:
            raise ExtractionError(*reply.error)
        if reply.result is None:
            raise PipelineCrash(reply.crash)
        return reply.result

    def _exit_code(self) -> int | None:
        if self._process is None:
            return None
        self._process.join(1)
        return self._process.exitcode

    def _wait(self, connection: Connection, deadline: float, should_stop: Callable[[], bool]) -> None:
        stop_at: float | None = None
        while not connection.poll(0.1):
            now = time.monotonic()
            if stop_at is None and should_stop():
                stop_at = now + STOP_GRACE_S
            if now >= deadline:
                self.kill()
                raise JobTimeout
            if stop_at is not None and now >= stop_at:
                self.kill()
                raise Stopped

    def kill(self) -> None:
        if self._process:
            self._process.kill()
            self._process.join()
        if self._connection:
            self._connection.close()
        self._process = self._connection = None


def _child(connection: Connection, pipeline: str, settings: Settings) -> None:
    # Ctrl-C reaches the whole process group. Only the parent decides when the child stops.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    configure_logging()
    run: Pipeline = pkgutil.resolve_name(pipeline)
    if pipeline == PIPELINE:
        from docpointer.ocr import warm_up

        warm_up(settings.ocr_threads)  # the first job does not wait for the models
    limit_memory(settings.job_memory_mb)
    connection.send_bytes(b"ready")
    # The pipe closes when the parent ends. Then this process ends too.
    with contextlib.suppress(EOFError, OSError):
        while True:
            document, fields = connection.recv()
            reply = _reply(run, document, fields, settings, lambda: connection.send_bytes(PAID))
            connection.send_bytes(reply)


def limit_memory(megabytes: int) -> None:
    """Limit the memory that a job can add. A hostile file then ends one job, and not the whole container.

    Linux counts reserved memory too. The libraries reserve some for each processor of the host, so the limit
    starts from the present value.
    """
    if megabytes and sys.platform == "linux":
        status = Path("/proc/self/status").read_text()
        present = int(re.search(r"^VmData:\s+(\d+) kB", status, re.M)[1]) * 1024  # type: ignore[index]
        resource.setrlimit(resource.RLIMIT_DATA, (present + megabytes * 1024 * 1024,) * 2)


def _reply(
    run: Pipeline,
    document: bytes,
    fields: list[FieldSpec],
    settings: Settings,
    before_paid: Callable[[], None],
) -> bytes:
    try:
        # The JSON step is in the "try", because a value from the model can contain invalid Unicode.
        return Reply(result=run(document, fields, settings, before_paid)).model_dump_json().encode()
    except ExtractionError as error:
        reply = Reply(error=(error.code, error.message, error.retryable))
    except Exception as error:
        reply = Reply(crash=describe_exception(error))
    return reply.model_dump_json().encode()


class Worker:
    def __init__(self, settings: Settings, store: Store, pipeline: str = PIPELINE) -> None:
        self._settings = settings
        self._store = store
        self._pipeline = PipelineProcess(settings, pipeline)
        self._next_sweep = 0.0
        self._stopping = False

    def stop(self) -> None:
        self._stopping = True

    def run_forever(self) -> None:
        log.info("worker_started")
        failures = 0
        try:
            while not self._stopping:
                try:
                    found = self.run_once()
                    failures = 0
                    if found:
                        continue
                except psycopg.Error:
                    # If a result was not saved, the lease ends and the job runs again.
                    log.exception("database_error")
                except PipelineCrash as error:
                    log.error("pipeline_not_started", extra={"data": {"crash": str(error)}})
                    failures += 1
                    if failures >= MAX_START_FAILURES:
                        raise  # the host starts the container again
                    time.sleep(CRASH_WAIT_S)
                time.sleep(POLL_S)
        finally:
            self.close()
            log.info("worker_stopped")

    def close(self) -> None:
        self._pipeline.kill()

    def run_once(self) -> bool:
        """Do one job. Return False if no job is ready."""
        if time.monotonic() >= self._next_sweep:
            lost, expired = self._store.sweep()
            self._next_sweep = time.monotonic() + SWEEP_S
            if lost or expired:
                log.info("sweep", extra={"data": {"lost_jobs": lost, "expired_jobs": expired}})
        # The child must be ready before the claim, because the claim starts the lease.
        self._pipeline.start()
        if self._stopping:  # the start can take seconds
            return False
        job = self._store.claim()
        if job is None:
            return False
        try:
            self._process(job)
        finally:
            # A used process keeps memory and can be damaged. A new one also keeps the documents apart.
            self._pipeline.kill()
        return True

    def _process(self, job: Job) -> None:
        started = time.monotonic()
        data: dict[str, object] = {
            "job_id": job.id,
            "attempt": job.attempt,
            "age_ms": round(job.age_s * 1000),
        }
        try:
            result = self._pipeline.run(job.document, job.fields, lambda: self._stopping)
        except Stopped:
            outcome, held = "job_released", self._store.release(job)
        except JobTimeout:
            outcome, held = "job_failed", self._fail(job, "timeout", "The job took too long.")
            data["code"] = "timeout"
        except ExtractionError as error:
            data["code"] = error.code
            if error.retryable and job.attempt < self._settings.max_attempts:
                jitter = random.uniform(0.5, 1.5)  # noqa: S311
                delay_s = self._settings.retry_base_s * 2 ** (job.attempt - 1) * jitter
                data["retry_in_ms"] = round(delay_s * 1000)
                outcome, held = "job_retry", self._store.retry(job, delay_s)
            else:
                outcome, held = "job_failed", self._fail(job, error.code, error.message)
        except PipelineCrash as error:
            data |= {"code": "internal_error", "crash": str(error)}
            outcome, held = (
                "job_failed",
                self._fail(job, "internal_error", "An internal error occurred."),
            )
        else:
            outcome, held = "job_done", self._finish(job, result)
            data |= {"timings_ms": result.timings_ms, **result.usage.model_dump()}
        data["run_ms"] = round((time.monotonic() - started) * 1000)
        log.info(outcome if held else "job_lease_lost", extra={"data": data})

    def _fail(self, job: Job, code: str, message: str) -> bool:
        # An earlier attempt of this job can have a paid request.
        return self._store.fail(job, code, message, paid=self._pipeline.paid or job.attempt > 1)

    def _finish(self, job: Job, result: ExtractionResult) -> bool:
        """Save the result. A short stop of the database must not lose a result that cost money."""
        deadline = time.monotonic() + SAVE_RETRY_S
        while True:
            try:
                return self._store.finish(job, result)
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)


def main() -> None:
    configure_logging()
    settings = get_settings()
    store = Store(settings, max_connections=2)
    worker = Worker(settings, store)
    signal.signal(signal.SIGTERM, lambda *_: worker.stop())
    signal.signal(signal.SIGINT, lambda *_: worker.stop())
    store.open()
    try:
        worker.run_forever()
    finally:
        store.close()


if __name__ == "__main__":
    main()
