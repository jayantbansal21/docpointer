"""Data shared by the pipeline, the API, the saved samples and the web page."""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Kind = Literal["text", "money", "date", "number"]
Status = Literal["ok", "check", "not_found"]


class Box(BaseModel):
    """A rectangle on a page. All values are fractions of the page size, from 0 to 1."""

    x0: float
    y0: float
    x1: float
    y1: float


class Word(BaseModel):
    id: int  # unique in the document, starts at 1, in reading order
    text: str
    page: int  # starts at 1
    box: Box
    score: float  # OCR score, 0 to 1


class FieldSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")  # "type" instead of "kind" must not pass

    name: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=200)
    kind: Kind = "text"


class FieldResult(BaseModel):
    name: str
    kind: Kind
    value: str | None  # the OCR text of the selected words, without the marks of the sentence around it
    word_ids: list[int]
    page: int | None
    box: Box | None  # the smallest box around the selected words
    score: float | None  # the lowest OCR score of the selected words
    second_value: str | None  # what the model read from the image; used only for the comparison
    reads_agree: bool = True  # false when the second read differs from the value
    status: Status
    reasons: list[str]  # short sentences for a person, empty when the status is "ok"


class Page(BaseModel):
    number: int
    width: int  # pixels of the preview
    height: int
    preview: str  # "data:image/jpeg;base64,..."


@dataclass(frozen=True)
class Document:
    """What the pipeline knows about a file after the OCR."""

    pages: list[Page]
    words: list[Word]
    images: list[bytes]  # one PNG image for each page, for the second read
    timings_ms: dict[str, int]


class Usage(BaseModel):
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


class ExtractionResult(BaseModel):
    pages: list[Page]
    words: list[Word]
    fields: list[FieldResult]
    timings_ms: dict[str, int]  # "file", "ocr", "select", "second_read" (only the extra wait), "check"
    usage: Usage


class ExtractionError(Exception):
    """A failure with a stable code. The worker tries again only when `retryable` is true."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
