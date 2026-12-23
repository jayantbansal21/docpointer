"""One request to OpenAI with a strict JSON answer."""

import json
from typing import Any

import openai
from openai import OpenAI

from .config import Settings
from .types import ExtractionError, FieldSpec, Usage

_BUDGET_CODES = ("insufficient_quota", "spend_limit_exceeded")


def ask(
    name: str,
    instructions: str,
    content: list[Any],
    answer: dict[str, object],
    count: int,
    settings: Settings,
    client: OpenAI | None = None,
) -> tuple[list[Any], Usage]:
    """Return one answer for each of the `count` fields. `answer` is the JSON schema of one answer."""
    if client is None:
        key = settings.openai_api_key.get_secret_value()
        if not key:
            raise ExtractionError("model_not_configured", "The server has no OpenAI key.")
        # The job queue does the retries.
        client = OpenAI(api_key=key, timeout=settings.openai_timeout_s, max_retries=0)

    ids = [f"f{i}" for i in range(1, count + 1)]
    schema: dict[str, object] = {
        "type": "object",
        "properties": {i: answer for i in ids},
        "required": ids,
        "additionalProperties": False,
    }
    messages: Any = [{"role": "user", "content": content}]
    options: dict[str, Any] = {}
    if settings.openai_reasoning_effort:
        options["reasoning"] = {"effort": settings.openai_reasoning_effort}
    try:
        response = client.responses.create(
            model=settings.openai_model,
            instructions=instructions,
            input=messages,
            text={"format": {"type": "json_schema", "name": name, "strict": True, "schema": schema}},
            max_output_tokens=4000,
            store=False,
            **options,
        )
    except openai.OpenAIError as error:
        raise translate_error(error) from error
    except ValueError as error:  # the answer is not JSON
        raise bad_answer() from error
    if response.status != "completed":
        raise ExtractionError("model_bad_answer", "The model did not complete its answer.")
    try:
        found = json.loads(response.output_text)
        answers = [found[i] for i in ids]
    except (ValueError, KeyError, TypeError) as error:  # a refusal gives an empty text
        raise bad_answer() from error
    return answers, _usage(response.usage, settings)


def list_fields(fields: list[FieldSpec]) -> str:
    """The fields as compact JSON. A field without a description does not send an empty one."""
    listed = [
        {"id": f"f{i}", "name": f.name, "kind": f.kind}
        | ({"description": f.description} if f.description else {})
        for i, f in enumerate(fields, start=1)
    ]
    return f"FIELDS\n{json.dumps(listed, ensure_ascii=False, separators=(',', ':'))}"


def bad_answer() -> ExtractionError:
    return ExtractionError("model_bad_answer", "The model gave an answer that is not valid.")


def translate_error(error: openai.OpenAIError) -> ExtractionError:
    if isinstance(error, openai.RateLimitError):
        if any(code in (error.code or "") for code in _BUDGET_CODES):
            return ExtractionError("model_budget_reached", "The demo used its model budget.")
        return ExtractionError("model_rate_limited", "The model is busy.", retryable=True)
    if isinstance(error, openai.APIConnectionError | openai.InternalServerError):
        return ExtractionError("model_unavailable", "The model did not answer.", retryable=True)
    if isinstance(error, openai.AuthenticationError | openai.PermissionDeniedError | openai.NotFoundError):
        return ExtractionError("model_not_configured", "The server cannot use the model.")
    return ExtractionError("model_bad_answer", "The model did not accept the request.")


def _usage(usage: Any, settings: Settings) -> Usage:
    tokens_in = usage.input_tokens if usage else 0
    tokens_out = usage.output_tokens if usage else 0
    cost = tokens_in * settings.price_input_per_million + tokens_out * settings.price_output_per_million
    return Usage(
        model=settings.openai_model,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        cost_usd=round(cost / 1_000_000, 6),
    )
