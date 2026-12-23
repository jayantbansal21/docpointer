"""Load test: a real API process, real workers and a real Postgres, with a fake pipeline.

It never calls OpenAI: the pipeline only sleeps. It uses its own database, `docpointer_load`.
Run it from the project folder: python eval/load_test.py [--help]
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from statistics import quantiles
from tempfile import TemporaryDirectory

import httpx
import psycopg
from psycopg.conninfo import make_conninfo

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from docpointer.api import create_app, serve
from docpointer.config import Settings
from docpointer.migrate import migrate
from docpointer.store import Store, configure_logging
from docpointer.types import ExtractionResult, FieldSpec, Usage
from docpointer.worker import Worker

DATABASE = "docpointer_load"
PORT = 8765
BASE_URL = f"http://127.0.0.1:{PORT}"
WORK_S = 0.3
RUN_FILE = "LOAD_TEST_RUN_FILE"  # each pipeline run adds the document to this file


def load_settings() -> Settings:
    # _env_file=None: this test never reads the OpenAI key.
    server = Settings(_env_file=None).database_url
    return Settings(
        _env_file=None,
        openai_api_key="",
        database_url=make_conninfo(server, dbname=DATABASE),
        trusted_proxy_hops=1,  # each fake visitor has its own X-Forwarded-For
        runs_per_day=1_000_000,
        job_timeout_s=5,
    )


def fake_check_file(data: bytes, settings: Settings) -> str:
    return "image/png"


def fake_run(
    data: bytes, fields: list[FieldSpec], settings: Settings, before_paid: Callable[[], None]
) -> ExtractionResult:
    time.sleep(WORK_S)
    with open(os.environ[RUN_FILE], "ab", buffering=0) as file:
        file.write(data[:36] + b"\n")
    usage = Usage(model="fake", input_tokens=0, output_tokens=0, cost_usd=0)
    return ExtractionResult(pages=[], words=[], fields=[], timings_ms={}, usage=usage)


def run_api() -> None:
    configure_logging()
    serve(create_app(load_settings(), fake_check_file), "127.0.0.1", PORT)


def run_worker() -> None:
    configure_logging()
    settings = load_settings()
    store = Store(settings, max_connections=2)
    worker = Worker(settings, store, "load_test:fake_run")
    signal.signal(signal.SIGTERM, lambda *_: worker.stop())
    store.open()
    worker.run_forever()
    store.close()


@dataclass
class Answer:
    nonce: str
    outcome: str
    submit_ms: float = 0
    total_ms: float = 0


class Client:
    """Many visitors. Each visitor sends one document, and tries again if the queue is full."""

    def __init__(self, padding: bytes) -> None:
        self.http = httpx.Client(base_url=BASE_URL, limits=httpx.Limits(max_connections=200), timeout=30)
        self.padding = padding
        self.statuses: Counter[str] = Counter()
        self.lock = threading.Lock()

    def visit(self, number: int) -> Answer:
        nonce = f"{number:036d}"
        ip = f"10.{number >> 16 & 255}.{number >> 8 & 255}.{number & 255}"
        while True:
            started = time.perf_counter()
            response = self.http.post(
                "/v1/extractions",
                files={
                    "file": ("a.png", nonce.encode() + self.padding),
                    "fields": (None, '[{"name": "total"}]'),
                },
                headers={"X-Forwarded-For": ip},
            )
            submit_ms = (time.perf_counter() - started) * 1000
            name = "202" if response.status_code == 202 else response.json()["error"]["code"]
            with self.lock:
                self.statuses[f"{response.status_code} {name}" if name != "202" else name] += 1
            if response.status_code == 202:
                break
            if name != "queue_full":
                return Answer(nonce, f"refused: {name}", submit_ms)
            time.sleep(0.5)
        job_id = response.json()["id"]
        while time.perf_counter() - started < 120:
            state = self.http.get(f"/v1/extractions/{job_id}").json()["state"]
            if state in ("done", "failed"):
                return Answer(nonce, state, submit_ms, (time.perf_counter() - started) * 1000)
            time.sleep(0.1)
        return Answer(nonce, "lost", submit_ms)


def percentiles(values: list[float]) -> str:
    cuts = quantiles(values, n=100)
    return f"p50 {cuts[49]:.0f} ms, p95 {cuts[94]:.0f} ms"


def create_database() -> None:
    with psycopg.connect(Settings(_env_file=None).database_url, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {DATABASE}")
    migrate(load_settings().database_url)


def wait_until_ready() -> None:
    for _ in range(100):
        try:
            if httpx.get(f"{BASE_URL}/ready").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise RuntimeError("The API did not start. Is the port in use?")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("role", nargs="?", choices=["test", "api", "worker"], default="test")
    parser.add_argument("--jobs", type=int, default=300)
    parser.add_argument("--clients", type=int, default=40, help="visitors at the same time")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--file-kb", type=int, default=500)
    parser.add_argument("--kill-worker", action="store_true", help="kill one worker during the test")
    args = parser.parse_args()
    if args.role != "test":
        (run_api if args.role == "api" else run_worker)()
        return 0

    create_database()
    with TemporaryDirectory() as folder:
        run_file = Path(folder) / "runs.txt"
        run_file.touch()
        env = {**os.environ, RUN_FILE: str(run_file)}
        with open(Path(folder) / "log.jsonl", "w+") as log:
            processes = [
                subprocess.Popen([sys.executable, __file__, role], env=env, stdout=log)  # noqa: S603
                for role in ["api", *["worker"] * args.workers]
            ]
            try:
                wait_until_ready()
                client = Client(bytes(args.file_kb * 1024))
                if args.kill_worker:
                    threading.Timer(3, processes[-1].kill).start()
                started = time.perf_counter()
                with ThreadPoolExecutor(args.clients) as pool:
                    answers = list(pool.map(client.visit, range(args.jobs)))
                duration = time.perf_counter() - started
            finally:
                for process in processes:
                    process.terminate()
                for process in processes:
                    process.wait(15)
            log.seek(0)
            events = Counter(json.loads(line)["event"] for line in log)
        runs = Counter(run_file.read_text().split())

    accepted = [a for a in answers if not a.outcome.startswith("refused")]
    done = [a for a in answers if a.outcome == "done"]
    never_ran = [a.nonce for a in accepted if a.nonce not in runs]
    repeated = sum(times - 1 for times in runs.values())
    print(f"{args.jobs} visitors, {args.clients} at the same time, {args.workers} workers, {args.file_kb} KB")
    print(f"answers to POST:      {dict(client.statuses)}")
    print(f"accepted / done:      {len(accepted)} / {len(done)} in {duration:.1f} s")
    print(f"accepted POST:        {percentiles([a.submit_ms for a in accepted])}")
    print(f"POST to result:       {percentiles([a.total_ms for a in done])}")
    print(f"lost jobs:            {len(accepted) - len(done)} (never ran: {len(never_ran)})")
    print(f"repeated runs:        {repeated}")
    print(f"log events:           {dict(events)}")
    clean = len(done) == args.jobs and not never_ran and (args.kill_worker or repeated == 0)
    print("PASS" if clean else "FAIL")
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
