"""Reads the words of a page with RapidOCR. This runs on our server and calls no outside service."""

import logging
import os
import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import numpy as np
from PIL import Image

from .types import Box, Word

# "Total:$45.10" is one word for the OCR, but a label and a value for a reader.
_LABEL_AND_VALUE = re.compile(r"^(.*[^\W\d_].*?:)([^\s/\\].*)$")
_engine_lock = threading.Lock()

# In a test on macOS, the full page size used 2.0 GB of memory. This size used 0.7 GB.
# The result was almost the same.
_ENGINE_OPTIONS = {
    "Det.limit_type": "max",
    "Det.limit_side_len": 1280,
    "Rec.rec_batch_num": 1,
    "Global.max_side_len": 4000,  # the recognition step still uses the full page
}

# ONNX Runtime sends usage events to Microsoft by default. It reads this value when it loads.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")


@dataclass
class _Piece:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    score: float

    @property
    def middle(self) -> float:
        return (self.y0 + self.y1) / 2


@lru_cache(maxsize=1)
def _engine(threads: int) -> Any:
    from rapidocr import RapidOCR

    engine = RapidOCR(params={**_ENGINE_OPTIONS, "EngineConfig.onnxruntime.intra_op_num_threads": threads})
    logging.getLogger("RapidOCR").setLevel(logging.ERROR)
    return engine


def warm_up(threads: int = -1) -> None:
    """Load the models before the first job, so that job is not slow."""
    _engine(threads)


def read_words(images: list[Image.Image], threads: int = -1) -> list[Word]:
    words: list[Word] = []
    for number, image in enumerate(images, start=1):
        for piece in _in_reading_order(_read_page(image, threads)):
            box = Box(
                x0=_fraction(piece.x0, image.width),
                y0=_fraction(piece.y0, image.height),
                x1=_fraction(piece.x1, image.width),
                y1=_fraction(piece.y1, image.height),
            )
            words.append(Word(id=len(words) + 1, text=piece.text, page=number, box=box, score=piece.score))
    return words


def _read_page(image: Image.Image, threads: int) -> list[_Piece]:
    bgr = np.asarray(image)[:, :, ::-1]
    with _engine_lock:
        # use_cls=False: the rotation step turned short numbers upside down in the OCR trial.
        output = _engine(threads)(bgr, return_word_box=True, use_cls=False)
    pieces: list[_Piece] = []
    if not output.txts:  # a blank page has a placeholder in word_results
        return pieces
    for region in output.word_results or []:
        for text, score, corners in region:
            if not text.strip():
                continue
            xs = [float(x) for x, _ in corners]
            ys = [float(y) for _, y in corners]
            piece = _Piece(text.strip(), min(xs), min(ys), max(xs), max(ys), round(float(score), 4))
            pieces.extend(_split_label(piece))
    return pieces


def _split_label(piece: _Piece) -> list[_Piece]:
    match = _LABEL_AND_VALUE.match(piece.text)
    if not match:
        return [piece]
    label, value = match.groups()
    # The OCR gives no box for each character, so the split point is an estimate.
    middle = piece.x0 + (piece.x1 - piece.x0) * len(label) / len(piece.text)
    return [
        _Piece(label, piece.x0, piece.y0, middle, piece.y1, piece.score),
        _Piece(value, middle, piece.y0, piece.x1, piece.y1, piece.score),
    ]


def _in_reading_order(pieces: list[_Piece]) -> list[_Piece]:
    """Sort by line, then from left to right."""
    lines: list[list[_Piece]] = []
    for piece in sorted(pieces, key=lambda p: p.middle):
        if lines:
            last = lines[-1][-1]
            height = min(last.y1 - last.y0, piece.y1 - piece.y0)
            if piece.middle - last.middle < 0.4 * height:
                lines[-1].append(piece)
                continue
        lines.append([piece])
    return [piece for line in lines for piece in sorted(line, key=lambda p: p.x0)]


def _fraction(value: float, size: int) -> float:
    return round(min(max(value / size, 0.0), 1.0), 5)
