import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator

import pytest

from docpointer.config import Settings
from docpointer.reader import PNG_START, DocumentReader, ReaderCrash
from docpointer.types import Document, ExtractionError

SETTINGS = Settings(
    _env_file=None, openai_api_key="secret-key", database_url="postgresql://secret-db", job_memory_mb=0
)


def fake_read(data: bytes, settings: Settings) -> Document:
    """Run in the reader process. The document is an order."""
    order = data.decode()
    if order == "secrets":
        seen = {
            "settings": settings.openai_api_key.get_secret_value() + settings.database_url,
            "env": dict(os.environ),
        }
        raise ExtractionError("seen", json.dumps(seen))
    if order == "abort":
        signal.signal(signal.SIGABRT, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGABRT)
    if order == "slow":
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        time.sleep(60)
    if order == "die":
        os._exit(1)
    if order == "bug":
        raise ValueError("private-document-text")
    images = {"many": [PNG_START] * 4, "not_png": [b"\x80\x04pickle"]}.get(order, [PNG_START + b"1"])
    return Document(pages=[], words=[], images=images, timings_ms={"ocr": 1})


@pytest.fixture
def reader() -> Iterator[DocumentReader]:
    reader = DocumentReader(SETTINGS, "test_reader:fake_read")
    yield reader
    reader.close()


def test_each_document_gets_a_new_process(reader: DocumentReader) -> None:
    for _ in range(2):
        assert reader.read(b"ok", SETTINGS).images == [PNG_START + b"1"]


@pytest.mark.parametrize(("order", "text"), [("abort", "cannot open"), ("slow", "too long")])
def test_a_file_that_stops_the_process(reader: DocumentReader, order: str, text: str) -> None:
    with pytest.raises(ExtractionError, match=text) as caught:
        reader.read(order.encode(), SETTINGS)
    assert caught.value.code == "broken_file"


@pytest.mark.parametrize("order", ["die", "bug", "many", "not_png"])
def test_a_wrong_reply_is_not_used(reader: DocumentReader, order: str) -> None:
    with pytest.raises(ReaderCrash) as caught:
        reader.read(order.encode(), SETTINGS)
    assert "private" not in str(caught.value)


def test_the_reader_has_no_secret(reader: DocumentReader, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OPENAI_API_KEY", "DATABASE_URL", "PGPASSWORD", "RAILWAY_TOKEN", "NEW_SECRET"):
        monkeypatch.setenv(name, "secret-env")
    with pytest.raises(ExtractionError) as caught:
        reader.read(b"secrets", SETTINGS)
    seen = json.loads(caught.value.message)
    assert seen["settings"] == ""
    assert "secret" not in str(seen["env"]) and "PATH" in seen["env"]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux has /proc")
def test_another_process_cannot_read_a_locked_process() -> None:
    code = (
        "import sys\nfrom docpointer.hardening import lock_memory\n"
        "if sys.argv[1] == 'lock': lock_memory()\nprint('ready', flush=True)\nsys.stdin.read()"
    )
    for mode, blocked in (("open", False), ("lock", True)):
        command = [sys.executable, "-c", code, mode]
        env = {**os.environ, "PYTHONPATH": "src"}
        with subprocess.Popen(  # noqa: S603
            command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as process:
            assert process.stdout and process.stdout.readline() == "ready\n"
            try:
                open(f"/proc/{process.pid}/environ", "rb").close()
                assert not blocked or os.getuid() == 0
            except PermissionError:
                assert blocked
            process.kill()
