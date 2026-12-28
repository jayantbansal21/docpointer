"""The complete extraction: file check, OCR, word selection, second read, value checks."""

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from .build import build_fields
from .config import Settings
from .second_read import read_values
from .select import select_words
from .types import Document, ExtractionError, ExtractionResult, FieldSpec, Usage


def run(
    data: bytes,
    fields: list[FieldSpec],
    settings: Settings,
    before_paid: Callable[[], None] = lambda: None,
    read: Callable[[bytes, Settings], Document] | None = None,
) -> ExtractionResult:
    """Extract the fields. `before_paid` runs one time, directly before the first paid request.

    The worker gives a `read` that opens the file in a process without secrets. Without `read`, this process
    opens the file. Do that only with your own files.
    """
    if read is None:
        from .document import read_document  # it loads the OCR libraries

        read = read_document
    document = read(data, settings)
    words, timings = document.words, dict(document.timings_ms)
    start = time.perf_counter()

    def mark(step: str) -> None:
        nonlocal start
        now = time.perf_counter()
        timings[step] = round((now - start) * 1000)
        start = now

    if not words:
        raise ExtractionError("no_text", "The OCR found no text in this file.")
    if len(words) > settings.max_words:
        raise ExtractionError("too_much_text", f"The file has more than {settings.max_words} words.")
    before_paid()
    with ThreadPoolExecutor(max_workers=1) as pool:
        second_read = pool.submit(read_values, document.images, fields, settings)
        selected, usage = select_words(words, fields, settings)
        mark("select")
        second, second_usage = second_read.result()
        mark("second_read")
    results = build_fields(words, fields, selected, second, settings.check_below_score)
    mark("check")
    return ExtractionResult(
        pages=document.pages, words=words, fields=results, timings_ms=timings, usage=_sum(usage, second_usage)
    )


def _sum(a: Usage, b: Usage) -> Usage:
    return Usage(
        model=a.model,
        input_tokens=a.input_tokens + b.input_tokens,
        output_tokens=a.output_tokens + b.output_tokens,
        cost_usd=round(a.cost_usd + b.cost_usd, 6),
    )
