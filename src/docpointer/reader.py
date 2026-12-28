"""Run read_document in its own process, which has no secret.

A hostile file can take control of a PDF or image library. This process has no OpenAI key and no database
address, and it cannot read the memory of the other processes. Its answer is JSON and image bytes, because
a pickle from a hostile document can run code.
"""

import logging
import multiprocessing
import pkgutil
import signal
from collections.abc import Callable
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess

from pydantic import BaseModel

from docpointer.config import Settings
from docpointer.hardening import (
    drop_secret_env,
    end_with_parent,
    limit_memory,
    without_secrets,
)
from docpointer.store import configure_logging, describe_exception
from docpointer.types import Document, ExtractionError, Page, Word

log = logging.getLogger("docpointer.reader")

READ = "docpointer.document:read_document"
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 40 * 1024 * 1024  # a page of 2500 x 2500 pixels has 19 MB without compression
PNG_START = b"\x89PNG\r\n\x1a\n"
# A crash of native code. SIGKILL is not here, because it can be a problem of the server.
CRASH_SIGNALS = {signal.SIGABRT, signal.SIGSEGV, signal.SIGBUS, signal.SIGILL, signal.SIGFPE}


class ReaderCrash(Exception):
    """The reader raised an unknown exception, or its process ended."""


class ReaderReply(BaseModel):
    pages: list[Page] = []
    words: list[Word] = []
    timings_ms: dict[str, int] = {}
    images: int = 0  # this number of messages follows, each with one PNG image
    error: tuple[str, str] | None = None
    crash: str = ""


class DocumentReader:
    """The parent side. Each document gets a new process."""

    def __init__(self, settings: Settings, target: str = READ) -> None:
        self._settings = settings
        self._target = target
        self._process: BaseProcess | None = None
        self._connection: Connection | None = None

    def start(self) -> None:
        """Start the process and wait until its OCR models are ready."""
        self.close()
        context = multiprocessing.get_context("spawn")
        self._connection, child_end = context.Pipe()
        self._process = context.Process(
            target=_serve, args=(child_end, self._target, without_secrets(self._settings)), daemon=True
        )
        self._process.start()
        child_end.close()
        try:
            self._connection.recv_bytes(16)
        except (EOFError, OSError):
            self.close()
            raise ReaderCrash("The reader did not start.") from None

    def read(self, data: bytes, settings: Settings) -> Document:
        if self._connection is None:
            self.start()
        if self._connection is None:
            raise ReaderCrash("There is no reader.")
        try:
            self._connection.send_bytes(data)
            reply = ReaderReply.model_validate_json(self._connection.recv_bytes(MAX_JSON_BYTES))
            if reply.images > settings.max_pages:
                raise ValueError("too many images")
            images = [self._connection.recv_bytes(MAX_IMAGE_BYTES) for _ in range(reply.images)]
            if not all(image.startswith(PNG_START) for image in images):
                raise ValueError("not a PNG image")
        except (EOFError, OSError, ValueError):
            raise self._explain() from None
        finally:
            self.close()  # this also gives its memory back before the OpenAI requests
        if reply.error:
            raise ExtractionError(*reply.error)
        if reply.crash:
            log.error("reader_crash", extra={"data": {"crash": reply.crash}})
            raise ReaderCrash
        return Document(pages=reply.pages, words=reply.words, images=images, timings_ms=reply.timings_ms)

    def _explain(self) -> Exception:
        """Return the reason why there is no valid reply."""
        code = None
        if self._process:
            self._process.join(1)
            code = self._process.exitcode
        if code == -signal.SIGALRM:  # the time limit for the file
            return ExtractionError("broken_file", "The file takes too long to open.")
        log.warning("reader_ended", extra={"data": {"exit_code": code}})
        if code is not None and -code in CRASH_SIGNALS:
            return ExtractionError(
                "broken_file",
                "The server cannot open this file. Save it as a new PDF or as an image, and try again.",
            )
        return ReaderCrash("The reader ended.")

    def close(self) -> None:
        if self._process:
            self._process.kill()
            self._process.join()
        if self._connection:
            self._connection.close()
        self._process = self._connection = None


def _serve(connection: Connection, target: str, settings: Settings) -> None:
    """The process that reads one document."""
    end_with_parent()
    drop_secret_env()
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    configure_logging()
    read: Callable[[bytes, Settings], Document] = pkgutil.resolve_name(target)
    if target == READ:
        from docpointer.ocr import warm_up

        warm_up(settings.ocr_threads)  # the first document does not wait for the models
    limit_memory(settings.job_memory_mb)
    try:
        connection.send_bytes(b"ready")
        data = connection.recv_bytes()
    except (EOFError, OSError):  # the parent ended
        return
    images: list[bytes] = []
    try:
        found = read(data, settings)
        images = found.images
        reply = ReaderReply(
            pages=found.pages, words=found.words, timings_ms=found.timings_ms, images=len(images)
        )
    except ExtractionError as error:
        reply = ReaderReply(error=(error.code, error.message))
    except Exception as error:
        reply = ReaderReply(crash=describe_exception(error))
    connection.send_bytes(reply.model_dump_json().encode())
    for image in images:
        connection.send_bytes(image)
