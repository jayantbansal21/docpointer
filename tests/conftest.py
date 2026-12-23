"""The tests use a real Postgres, in their own database `docpointer_test`."""

from collections.abc import Iterator

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from docpointer.config import Settings
from docpointer.migrate import migrate
from docpointer.store import Store

TEST_DATABASE = "docpointer_test"


@pytest.fixture(scope="session")
def database_url() -> str:
    # _env_file=None keeps the secrets of the developer out of the tests.
    server = Settings(_env_file=None).database_url
    with psycopg.connect(server, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {TEST_DATABASE} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {TEST_DATABASE}")
    url = make_conninfo(server, dbname=TEST_DATABASE)
    assert migrate(url) == ["001_init.sql", "002_unpaid_runs.sql"]
    assert migrate(url) == []
    return url


@pytest.fixture
def db(database_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute("TRUNCATE jobs, runs")
        yield conn


@pytest.fixture
def settings(db: psycopg.Connection, database_url: str) -> Settings:
    return Settings(
        _env_file=None,
        openai_api_key="",
        database_url=database_url,
        max_file_bytes=1000,
        max_fields=3,
        runs_per_ip_per_hour=5,
        runs_per_day=8,
        max_queued_jobs=6,
        trusted_proxy_hops=0,
        job_timeout_s=2,
        max_attempts=3,
        active_jobs_per_ip=100,
        retry_base_s=0,
        result_ttl_s=3600,
    )


@pytest.fixture
def store(settings: Settings) -> Iterator[Store]:
    store = Store(settings)
    store.open()
    yield store
    store.close()
