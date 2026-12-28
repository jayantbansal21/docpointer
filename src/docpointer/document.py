"""Open a file and read its words. All native code that sees the bytes of a stranger runs here."""

import io
import signal
import time

from .config import Settings
from .files import load_pages, preview
from .ocr import read_words
from .types import Document


def read_document(data: bytes, settings: Settings) -> Document:
    start = time.perf_counter()
    # A small PDF can need minutes. Python cannot stop native code, so the alarm ends the whole process.
    signal.alarm(settings.file_timeout_s)
    try:
        images = load_pages(data, settings)
    finally:
        signal.alarm(0)
    opened = time.perf_counter()
    words = read_words(images, settings.ocr_threads)  # this also makes the page images straight
    pages = [preview(image, number) for number, image in enumerate(images, start=1)]
    encoded = []
    for image in images:
        raw = io.BytesIO()
        image.save(raw, "PNG")
        encoded.append(raw.getvalue())
    timings = {"file": round((opened - start) * 1000), "ocr": round((time.perf_counter() - opened) * 1000)}
    return Document(pages=pages, words=words, images=encoded, timings_ms=timings)
