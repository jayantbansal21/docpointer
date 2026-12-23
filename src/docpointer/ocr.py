"""Reads the words of a page with RapidOCR. This runs on our server and calls no outside service."""

import logging
import math
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import numpy as np
from PIL import Image

from .types import Box, ExtractionError, Word

# "Total:$45.10" is one word for the OCR, but a label and a value for a reader.
_LABEL_AND_VALUE = re.compile(r"^(.*[^\W\d_].*?:)([^\s/\\].*)$")
# Chinese and Japanese. The OCR returns each character of such a line as one word, digits included.
CJK = re.compile(r"[\u3000-\u30ff\u3400-\u9fff\uff00-\uffef]")
_DATE_PART = re.compile(r"\d{1,4}年?|\d{4}年\d{1,2}月?|\d{4}年\d{1,2}月\d{1,2}日?")
_engine_lock = threading.Lock()

# Measured on 45 pages: a page with the correct side up had a mean score of 0.91 or more.
# The same page upside down had 0.66. A tilt of 4 degrees mixed the rows of a table.
_UPRIGHT_SCORE = 0.8
_MAX_TILT = 1.5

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
    """Read the words of each page. A turned or tilted page in `images` is replaced by a straight page."""
    words: list[Word] = []
    for number, image in enumerate(images, start=1):
        image, pieces = _read_page(image, threads)
        images[number - 1] = image
        for piece in _in_reading_order(pieces):
            box = Box(
                x0=_fraction(piece.x0, image.width),
                y0=_fraction(piece.y0, image.height),
                x1=_fraction(piece.x1, image.width),
                y1=_fraction(piece.y1, image.height),
            )
            words.append(Word(id=len(words) + 1, text=piece.text, page=number, box=box, score=piece.score))
    return words


def _read_page(image: Image.Image, threads: int) -> tuple[Image.Image, list[_Piece]]:
    output = _ocr(image, threads)
    if not output.txts:  # a blank page has a placeholder in word_results
        return image, []
    if _is_sideways(output):
        # The OCR turns a tall text line to the left. A good score shows that this side is correct.
        good = _mean_score(output) >= _UPRIGHT_SCORE
        image = image.transpose(Image.Transpose.ROTATE_90 if good else Image.Transpose.ROTATE_270)
        output = _ocr(image, threads)
    elif _mean_score(output) < _UPRIGHT_SCORE:
        turned = image.transpose(Image.Transpose.ROTATE_180)
        other = _ocr(turned, threads)
        if other.txts and _mean_score(other) > _mean_score(output) + 0.1:
            image, output = turned, other
    if not output.txts:
        return image, []
    tilt = _tilt(output)
    if abs(tilt) < _MAX_TILT:
        return image, _pieces(output, lambda x, y: (x, y))
    straight = image.rotate(tilt, Image.Resampling.BICUBIC, expand=True, fillcolor="white")
    cos, sin = math.cos(math.radians(tilt)), math.sin(math.radians(tilt))

    def move(x: float, y: float) -> tuple[float, float]:
        x, y = x - image.width / 2, y - image.height / 2
        return cos * x + sin * y + straight.width / 2, cos * y - sin * x + straight.height / 2

    return straight, _pieces(output, move)


def _ocr(image: Image.Image, threads: int) -> Any:
    bgr = np.asarray(image)[:, :, ::-1]
    with _engine_lock:
        # use_cls=False: the rotation step turned short numbers upside down in the OCR trial.
        engine = _engine(threads)
        try:
            return engine(bgr, return_word_box=True, use_cls=False)
        except Exception as error:  # for example, a page that is 10000 pixels wide and 10 pixels high
            raise ExtractionError("broken_file", "The OCR cannot read a page of this shape.") from error


def _mean_score(output: Any) -> float:
    return float(np.average(output.scores, weights=[len(t) + 1 for t in output.txts]))


def _sides(output: Any) -> tuple[Any, Any]:
    """The top edge of each text line as (x, y), and the height of each line."""
    boxes = np.asarray(output.boxes, dtype=float)
    return boxes[:, 1] - boxes[:, 0], np.hypot(*(boxes[:, 3] - boxes[:, 0]).T)


def _is_sideways(output: Any) -> bool:
    top, height = _sides(output)
    long = np.array([len(t) >= 3 for t in output.txts])
    return bool(long.any() and (height > np.hypot(*top.T))[long].mean() > 0.5)


def _tilt(output: Any) -> float:
    """The angle of the text in degrees. Long lines count more, because their angle is more exact."""
    top, height = _sides(output)
    width = np.hypot(*top.T)
    lines = width > 3 * height
    if lines.sum() < 3:
        return 0.0
    angles = np.degrees(np.arctan2(top[lines, 1], top[lines, 0]))
    order = np.argsort(angles)
    sums = np.cumsum(width[lines][order])
    return float(angles[order][np.searchsorted(sums, sums[-1] / 2)])


def _pieces(output: Any, move: Callable[[float, float], tuple[float, float]]) -> list[_Piece]:
    pieces: list[_Piece] = []
    for region in output.word_results or []:
        found: list[_Piece] = []
        for text, score, corners in region:
            if not text.strip():
                continue
            points = [move(float(x), float(y)) for x, y in corners]
            xs, ys = [x for x, _ in points], [y for _, y in points]
            found.append(_Piece(text.strip(), min(xs), min(ys), max(xs), max(ys), round(float(score), 4)))
        if any(CJK.search(piece.text) for piece in found):
            found = _join_characters(found)
        for piece in found:
            pieces.extend(_split_label(piece))
    return pieces


def _join_characters(pieces: list[_Piece]) -> list[_Piece]:
    """Join the digits and the Latin letters of a Chinese or Japanese line. A date becomes one word."""
    joined: list[_Piece] = []
    for piece in pieces:
        last = joined[-1] if joined else None
        near = last is not None and piece.x0 - last.x1 < 0.4 * (piece.y1 - piece.y0)
        date = last is not None and _DATE_PART.fullmatch(last.text + piece.text)
        split = last is None or last.text == ":" or (CJK.search(last.text + piece.text) and not date)
        if last is None or not near or split:
            joined.append(piece)
            continue
        joined[-1] = _Piece(
            last.text + piece.text, last.x0, min(last.y0, piece.y0), piece.x1, max(last.y1, piece.y1),
            min(last.score, piece.score),
        )  # fmt: skip
    return joined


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
