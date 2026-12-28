import json
from types import SimpleNamespace
from typing import Any

import pytest

from docpointer import pipeline
from docpointer.config import Settings
from docpointer.second_read import read_values
from docpointer.types import Box, Document, ExtractionError, FieldSpec, Usage, Word

SETTINGS = Settings(_env_file=None)
FIELDS = [FieldSpec(name="total", kind="money"), FieldSpec(name="tip", kind="money")]
PAGE = b"\x89PNG page"


def client(answer: object) -> Any:
    requests: list[dict[str, Any]] = []

    def create(**request: Any) -> Any:
        requests.append(request)
        return SimpleNamespace(status="completed", output_text=json.dumps(answer), usage=None)

    return SimpleNamespace(responses=SimpleNamespace(create=create), requests=requests)


def test_values_come_from_all_page_images():
    fake = client({"f1": " $9.00 ", "f2": ""})
    assert read_values([PAGE, PAGE], FIELDS, SETTINGS, fake)[0] == ["$9.00", None]
    content = fake.requests[0]["input"][0]["content"]
    assert [part["type"] for part in content] == ["input_text", "input_image", "input_image"]
    assert content[1]["image_url"] == "data:image/png;base64,iVBORyBwYWdl"
    assert fake.requests[0]["store"] is False


def test_answer_with_a_wrong_type():
    with pytest.raises(ExtractionError, match="not valid"):
        read_values([PAGE], FIELDS, SETTINGS, client({"f1": 9, "f2": None}))


def fake_steps(monkeypatch: pytest.MonkeyPatch, second: Any) -> None:
    word = Word(id=1, text="$9.00", page=1, box=Box(x0=0.1, y0=0.1, x1=0.2, y1=0.2), score=0.99)
    usage = Usage(model="m", input_tokens=10, output_tokens=1, cost_usd=0.001)
    document = Document(pages=[], words=[word], images=[PAGE], timings_ms={"ocr": 1})
    monkeypatch.setattr("docpointer.document.read_document", lambda *_: document)
    monkeypatch.setattr(pipeline, "select_words", lambda *_: ([[1], []], usage))
    monkeypatch.setattr(pipeline, "read_values", second)


def test_pipeline_compares_the_two_reads(monkeypatch: pytest.MonkeyPatch):
    usage = Usage(model="m", input_tokens=20, output_tokens=2, cost_usd=0.002)
    fake_steps(monkeypatch, lambda *_: (["$8.00", None], usage))
    result = pipeline.run(b"", FIELDS, SETTINGS)
    assert [f.status for f in result.fields] == ["check", "not_found"]
    assert (result.usage.input_tokens, result.usage.cost_usd) == (30, 0.003)


def test_no_result_without_the_second_read(monkeypatch: pytest.MonkeyPatch):
    def fail(*_: Any) -> Any:
        raise ExtractionError("model_unavailable", "x", retryable=True)

    fake_steps(monkeypatch, fail)
    with pytest.raises(ExtractionError) as caught:
        pipeline.run(b"", FIELDS, SETTINGS)
    assert caught.value.retryable
