"""Jobs and limits in Postgres, and the JSON log format that the API and the worker share."""

import hashlib
import hmac
import json
import logging
import sys
import traceback
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg_pool import ConnectionPool
from pydantic import TypeAdapter

from docpointer.config import Settings
from docpointer.types import ExtractionResult, FieldSpec

FIELD_LIST = TypeAdapter(list[FieldSpec])

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
QUEUE_RETRY_S = 10
# The worker stops a job at job_timeout_s. The lease is longer, so it ends only when the worker is gone.
LEASE_MARGIN_S = 15
SUBMIT_LOCK_ID = 7_310_002
# The pipeline finds these errors before it sends a paid request.
UNPAID_ERRORS = {
    "unsupported_file", "file_too_large", "too_many_pages", "image_too_large", "broken_file", "no_text",
    "too_much_text", "model_not_configured",
}  # fmt: skip
# Unpaid runs use the worker too, so one address can have this many times the limit of runs in total.
UNPAID_FACTOR = 3


class LimitReached(Exception):
    def __init__(self, code: str, message: str, retry_after_s: int) -> None:
        super().__init__(code)
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s


class IdempotencyConflict(Exception):
    """The client used the same key for a different request."""


@dataclass(frozen=True)
class Job:
    """A job that a worker holds. Each write needs the lease token of the claim."""

    id: UUID
    attempt: int
    lease_token: UUID
    document: bytes
    fields: list[FieldSpec]
    age_s: float


@dataclass(frozen=True)
class JobView:
    id: UUID
    state: str
    attempts: int
    result: dict[str, Any] | None
    error_code: str | None
    error_message: str | None


class Store:
    def __init__(self, settings: Settings, max_connections: int = 10) -> None:
        self._settings = settings
        self._pool = ConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=max_connections,
            timeout=5,
            open=False,
            configure=_configure,
            check=ConnectionPool.check_connection,
        )

    def open(self) -> None:
        self._pool.open()

    def close(self) -> None:
        self._pool.close()

    def ping(self) -> None:
        """Raise psycopg.Error if the database does not answer or has no schema."""
        with self._pool.connection(timeout=2) as conn:
            conn.execute("SELECT 1 FROM jobs LIMIT 1")

    def submit(
        self, client: str, document: bytes, fields: list[FieldSpec], idempotency_key: str | None = None
    ) -> tuple[UUID, str]:
        """Add a job and return its id and state. A repeated key returns the first job, if it did not fail."""
        fields_json = FIELD_LIST.dump_json(fields)
        request_hash = hashlib.sha256(hashlib.sha256(document).digest() + fields_json).digest()
        with self._pool.connection() as conn:
            client_hash = _client_hash(conn, client)
            # One submit at a time. Without the lock, two requests can both see the last free place.
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (SUBMIT_LOCK_ID,))
            if idempotency_key is not None:
                conn.execute(
                    "DELETE FROM jobs "
                    "WHERE client_hash = %s AND idempotency_key = %s "
                    "AND (expires_at <= now() OR (state = 'failed' AND request_hash = %s))",
                    (client_hash, idempotency_key, request_hash),
                )
                known = conn.execute(
                    "SELECT id, state, request_hash FROM jobs "
                    "WHERE client_hash = %s AND idempotency_key = %s",
                    (client_hash, idempotency_key),
                ).fetchone()
                if known:
                    if known[2] != request_hash:
                        raise IdempotencyConflict
                    return known[0], known[1]
            self._check_limits(conn, client_hash)
            job_id = uuid4()
            conn.execute("INSERT INTO runs (client_hash, job_id) VALUES (%s, %s)", (client_hash, job_id))
            conn.execute(
                "INSERT INTO jobs (id, client_hash, idempotency_key, request_hash, document, fields) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (job_id, client_hash, idempotency_key, request_hash, document, fields_json.decode()),
            )
        return job_id, "queued"

    def _check_limits(self, conn: psycopg.Connection, client_hash: bytes) -> None:
        settings = self._settings
        limit = settings.runs_per_ip_per_hour
        for all_runs, count in ((False, limit), (True, limit * UNPAID_FACTOR)):
            per_ip = conn.execute(
                "SELECT created_at FROM runs WHERE client_hash = %s AND created_at > now() - %s "
                "AND (paid OR %s) ORDER BY created_at DESC LIMIT %s",
                (client_hash, HOUR, all_runs, count),
            ).fetchall()
            if len(per_ip) >= count:
                raise LimitReached("ip_limit", "You reached the limit for one hour.", _wait_s(per_ip, HOUR))
        per_day = conn.execute(
            "SELECT created_at FROM runs WHERE paid AND created_at > now() - %s "
            "ORDER BY created_at DESC LIMIT %s",
            (DAY, settings.runs_per_day),
        ).fetchall()
        if len(per_day) >= settings.runs_per_day:
            raise LimitReached(
                "daily_limit", "The demo reached its limit for one day.", _wait_s(per_day, DAY)
            )
        own = conn.execute(
            "SELECT count(*) FROM jobs WHERE state IN ('queued', 'running') AND client_hash = %s",
            (client_hash,),
        ).fetchone()
        if own and own[0] >= settings.active_jobs_per_ip:
            raise LimitReached("queue_full", "Wait until your other runs finish.", QUEUE_RETRY_S)
        active = conn.execute("SELECT count(*) FROM jobs WHERE state IN ('queued', 'running')").fetchone()
        if active and active[0] >= settings.max_queued_jobs:
            raise LimitReached("queue_full", "Too many jobs wait. Try again soon.", QUEUE_RETRY_S)

    def get(self, job_id: UUID) -> JobView | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT id, state, attempts, result, error_code, error_message FROM jobs "
                "WHERE id = %s AND (expires_at IS NULL OR expires_at > now())",
                (job_id,),
            ).fetchone()
        return JobView(*row) if row else None

    def claim(self) -> Job | None:
        """Take the job that waits longest, or a job whose lease ended."""
        with self._pool.connection() as conn:
            row = conn.execute(
                """
                UPDATE jobs
                SET state = 'running', attempts = attempts + 1, lease_token = gen_random_uuid(),
                    available_at = now() + make_interval(secs => %s)
                WHERE id = (
                    SELECT id FROM jobs
                    WHERE state IN ('queued', 'running') AND available_at <= now() AND attempts < %s
                    ORDER BY available_at
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, attempts, lease_token, document, fields::text,
                          extract(epoch FROM now() - created_at)::float8
                """,
                (self._settings.job_timeout_s + LEASE_MARGIN_S, self._settings.max_attempts),
            ).fetchone()
        if row is None:
            return None
        return Job(row[0], row[1], row[2], row[3], FIELD_LIST.validate_json(row[4]), row[5])

    # The methods below return False if a different worker holds the job now. Then they change nothing.

    def finish(self, job: Job, result: ExtractionResult) -> bool:
        return self._update_held(
            job,
            "state = 'done', result = %s, document = NULL, expires_at = now() + make_interval(secs => %s)",
            (result.model_dump_json(), self._settings.result_ttl_s),
        )

    def fail(self, job: Job, code: str, message: str, paid: bool = True) -> bool:
        """Save the error. A job that sent no paid request does not count as a live run."""
        failed = self._update_held(
            job,
            "state = 'failed', error_code = %s, error_message = %s, document = NULL, "
            "expires_at = now() + make_interval(secs => %s)",
            (code, message, self._settings.result_ttl_s),
        )
        if failed and (not paid or code in UNPAID_ERRORS):
            with self._pool.connection() as conn:
                conn.execute("UPDATE runs SET paid = false WHERE job_id = %s", (job.id,))
        return failed

    def retry(self, job: Job, delay_s: float) -> bool:
        return self._update_held(
            job, "state = 'queued', available_at = now() + make_interval(secs => %s)", (delay_s,)
        )

    def release(self, job: Job) -> bool:
        """Give the job back. A stop of the worker does not use up an attempt."""
        return self._update_held(job, "state = 'queued', available_at = now(), attempts = attempts - 1", ())

    def _update_held(self, job: Job, changes: str, values: tuple[object, ...]) -> bool:
        query = f"UPDATE jobs SET {changes}, lease_token = NULL WHERE id = %s AND lease_token = %s"  # noqa: S608
        with self._pool.connection() as conn:
            return conn.execute(query.encode(), (*values, job.id, job.lease_token)).rowcount == 1

    def sweep(self) -> tuple[int, int]:
        """Fail the jobs that lost their last worker and delete old rows. Return both counts."""
        with self._pool.connection() as conn:
            lost = conn.execute(
                "UPDATE jobs SET state = 'failed', error_code = 'internal_error', lease_token = NULL, "
                "error_message = 'The job stopped too many times.', document = NULL, "
                "expires_at = now() + make_interval(secs => %s) "
                "WHERE state IN ('queued', 'running') AND available_at <= now() AND attempts >= %s",
                (self._settings.result_ttl_s, self._settings.max_attempts),
            ).rowcount
            expired = conn.execute("DELETE FROM jobs WHERE expires_at <= now()").rowcount
            conn.execute("DELETE FROM runs WHERE created_at <= now() - %s", (DAY,))
        return lost, expired


def _configure(conn: psycopg.Connection) -> None:
    conn.execute("SET statement_timeout = '10s'")
    conn.commit()


def _client_hash(conn: psycopg.Connection, client: str) -> bytes:
    row = conn.execute("SELECT key FROM client_key").fetchone()
    if row is None:
        raise RuntimeError("The table client_key is empty.")
    return hmac.digest(str(row[0]).encode(), client.encode(), "sha256")


def _wait_s(newest_first: list[tuple[Any, ...]], window: timedelta) -> int:
    """Return the seconds until the oldest of these runs leaves the window."""
    if not newest_first:  # the limit is 0
        return int(window.total_seconds())
    left: timedelta = newest_first[-1][0] + window - datetime.now(UTC)
    return max(1, int(left.total_seconds()) + 1)


class JsonFormatter(logging.Formatter):
    """One JSON object for each line. An exception message can contain document text, so it stays out."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "event": record.getMessage(),
        }
        entry.update(getattr(record, "data", {}))
        if record.exc_info and record.exc_info[1]:
            entry["exception"] = describe_exception(record.exc_info[1])
        return json.dumps(entry, default=str)


def describe_exception(error: BaseException) -> str:
    """Return the type and the code lines, without the message."""
    frames = traceback.extract_tb(error.__traceback__)[-6:]
    return " > ".join([*(f"{f.filename}:{f.lineno} {f.name}" for f in frames), type(error).__qualname__])


def configure_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    logging.getLogger("docpointer").setLevel(logging.INFO)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
