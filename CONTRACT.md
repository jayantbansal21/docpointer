# Shared contract

Types: `src/docpointer/types.py`. Settings: `src/docpointer/config.py`.

## Pipeline (`src/docpointer/pipeline.py`)

`run(data: bytes, fields: list[FieldSpec], settings: Settings) -> ExtractionResult`
Synchronous. Raises `ExtractionError(code, message, retryable)`.
Codes: `unsupported_file`, `file_too_large`, `too_many_pages`, `image_too_large`, `broken_file`, `no_text`, `too_much_text` (permanent);
`model_unavailable`, `model_rate_limited` (retryable); `model_not_configured`, `model_budget_reached`, `model_bad_answer` (permanent).
`check_file(data: bytes, settings: Settings) -> str` in `src/docpointer/files.py` returns the media type or raises, and is fast. The API calls it before it accepts a job. It does not open a PDF, so a damaged PDF or one with too many pages gives a failed job and not a 4xx answer.

OpenAI gets two requests for each job, at the same time: the word list (it returns word numbers) and the page
images (it returns values). The second answer is `second_value`. It never becomes the value. A difference gives
`reads_agree: false` and the status `check`. A field with `value: null` can also have the status `check`, when only the second read found it.

Other job codes: `timeout`, `internal_error`.

## HTTP

`POST /v1/extractions`, multipart: `file` OR `sample_id`, and `fields` (JSON list of FieldSpec). Optional header `Idempotency-Key`.
-> `202 {"id": "<uuid>", "state": "queued"}`. The same key returns the first job. If that job failed, the key starts a new one. Error body everywhere: `{"error": {"code": "...", "message": "..."}}`.
Status: 400 `bad_request` or `bad_fields`, `broken_file` for a damaged image, 404 `unknown_sample` or `not_found`, 405 `method_not_allowed`, 409 `idempotency_conflict` for the same key with a different request, 408 `upload_timeout`, 413 too large, 415 wrong type, 429 with `Retry-After` for a limit (`ip_limit`, `daily_limit`, `queue_full`), `queue_full` also means too many uploads at the same time, 500 `internal_error` for an unexpected error, 503 `unavailable` when the database does not answer.
`GET /v1/extractions/{id}` -> `{"id", "state": "queued|running|done|failed", "attempts", "result": ExtractionResult|null, "error": {"code","message"}|null}`. 404 after the result expires.
`GET /v1/samples` -> `[{"id","title","note","fields":[FieldSpec]}]`
`GET /v1/samples/{id}` -> the content of `saved.json` below.
`GET /v1/limits` -> `{"max_file_bytes","max_pages","max_fields","runs_per_ip_per_hour","runs_per_day","result_ttl_s"}`
`GET /health` process is alive. `GET /ready` database answers. `GET /` the web page. `/static/*`.

## Samples (`samples/<id>/`)

`document.png` or `document.pdf`, `meta.json` = `{"id","title","note","fields":[FieldSpec],"truth":{"<field>": "<text as printed>"|null}}`, and `saved.json` =
`{"id","title","note","fields","truth","result": ExtractionResult,"typed":{"model","fields":[{"name","value","correct":bool}]},"pointed_correct":{"<field>":bool},"recorded_at"}`.
Ids: `noisy-scan`, `clean-invoice`, `blurry-invoice`, `receipt`. `saved.json` comes from one real pipeline run, never by hand. `typed.fields[].value` is the `second_value` of that run.
