import json
from types import SimpleNamespace
from typing import Any

import httpx2
import openai
import pytest

from docpointer.config import Settings
from docpointer.select import build_input, select_words
from docpointer.types import Box, ExtractionError, FieldSpec, Word

SETTINGS = Settings(_env_file=None, price_input_per_million=1, price_output_per_million=10)
FIELDS = [FieldSpec(name="total", kind="money"), FieldSpec(name="due date", kind="date")]
WORDS = [
    Word(id=1, text="Total", page=1, box=Box(x0=0.1, y0=0.1, x1=0.2, y1=0.12), score=1),
    Word(id=2, text='$9"', page=1, box=Box(x0=0.8, y0=0.1, x1=0.9, y1=0.12), score=1),
    Word(id=3, text="Tax", page=1, box=Box(x0=0.1, y0=0.2, x1=0.2, y1=0.22), score=1),
    Word(id=4, text="End", page=2, box=Box(x0=0.1, y0=0.2, x1=0.2, y1=0.22), score=1),
]


class FakeClient:
    def __init__(self, text: str = "", status: str = "completed", error: Exception | None = None) -> None:
        self.responses = self
        self.text, self.status, self.error = text, status, error
        self.request: dict[str, Any] = {}

    def create(self, **request: Any) -> Any:
        self.request = request
        if self.error:
            raise self.error
        usage = SimpleNamespace(input_tokens=1000, output_tokens=100)
        return SimpleNamespace(status=self.status, output_text=self.text, usage=usage)


def failure(client: FakeClient) -> ExtractionError:
    with pytest.raises(ExtractionError) as caught:
        select_words(WORDS, FIELDS, SETTINGS, client)  # type: ignore[arg-type]
    return caught.value


def api_error(kind: type[openai.APIStatusError], status: int, code: str | None = None) -> Exception:
    response = httpx2.Response(status, request=httpx2.Request("POST", "https://example.test"))
    return kind("x", response=response, body={"code": code})


def test_good_answer():
    client = FakeClient('{"f1": [2], "f2": []}')
    selected, usage = select_words(WORDS, FIELDS, SETTINGS, client)  # type: ignore[arg-type]
    assert selected == [[2], []]
    assert usage.cost_usd == 0.002
    assert client.request["store"] is False
    schema = client.request["text"]["format"]["schema"]
    assert schema["required"] == ["f1", "f2"]
    assert schema["additionalProperties"] is False


def test_input_shows_lines_positions_and_quoted_text():
    text = build_input(WORDS, FIELDS)
    assert text.endswith(
        '[page 1]\ny=10 | x=10: 1"Total" | x=80: 2"$9\\""\ny=20 | x=10: 3"Tax"\n[page 2]\ny=20 | x=10: 4"End"'
    )
    assert json.loads(text.split("\n")[1])[1]["name"] == "due date"


@pytest.mark.parametrize(
    "answer", ["", "[]", '{"f1": [1]}', '{"f1": ["2"], "f2": []}', '{"f1": 2, "f2": []}']
)
def test_answer_that_is_not_valid(answer: str):
    assert failure(FakeClient(answer)).code == "model_bad_answer"


def test_incomplete_answer():
    assert failure(FakeClient("{}", status="incomplete")).code == "model_bad_answer"


def test_no_key():
    with pytest.raises(ExtractionError) as caught:
        select_words(WORDS, FIELDS, SETTINGS)
    assert caught.value.code == "model_not_configured"


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (api_error(openai.RateLimitError, 429), "model_rate_limited", True),
        (api_error(openai.RateLimitError, 429, "insufficient_quota"), "model_budget_reached", False),
        (
            api_error(openai.RateLimitError, 429, "project_spend_limit_exceeded"),
            "model_budget_reached",
            False,
        ),
        (api_error(openai.InternalServerError, 503), "model_unavailable", True),
        (openai.APITimeoutError(request=httpx2.Request("POST", "https://x.test")), "model_unavailable", True),
        (api_error(openai.AuthenticationError, 401), "model_not_configured", False),
        (api_error(openai.BadRequestError, 400), "model_bad_answer", False),
    ],
)
def test_openai_errors(error: Exception, code: str, retryable: bool):
    result = failure(FakeClient(error=error))
    assert (result.code, result.retryable) == (code, retryable)
