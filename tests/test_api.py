import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from docpointer.api import FORM_OVERHEAD_BYTES, SECURITY_HEADERS, ApiError, UploadSlots, create_app, page_csp
from docpointer.config import Settings
from docpointer.store import Store
from docpointer.types import ExtractionError

URL = "/v1/extractions"
FIELDS = [{"name": "total", "kind": "money"}]
META = {"id": "receipt", "title": "Receipt", "note": "A note", "fields": FIELDS, "truth": {"total": "9.99"}}


def fake_check_file(data: bytes, settings: Settings) -> str:
    if data.startswith(b"text"):
        raise ExtractionError("unsupported_file", "Use a PDF, PNG or JPEG file.")
    if data.startswith(b"long"):
        raise ExtractionError("too_many_pages", "The PDF has too many pages.")
    if data.startswith(b"bug"):
        raise ValueError("secret")
    return "image/png"


@pytest.fixture
def samples(tmp_path: Path) -> Path:
    folder = tmp_path / "receipt"
    folder.mkdir()
    (folder / "document.png").write_bytes(b"sample")
    (folder / "meta.json").write_text(json.dumps(META))
    (folder / "saved.json").write_text(json.dumps({**META, "result": {}}))
    return tmp_path


def open_client(settings: Settings, samples: Path) -> TestClient:
    return TestClient(create_app(settings, fake_check_file, samples), client=("10.0.0.1", 1))


@pytest.fixture
def client(settings: Settings, samples: Path) -> Iterator[TestClient]:
    with open_client(settings, samples) as client:
        yield client


def post(
    client: TestClient,
    document: bytes | None = b"doc",
    fields: Any = FIELDS,
    sample_id: str | None = None,
    headers: dict[str, str] | None = None,
) -> Any:
    # A part with the file name None is a plain form value.
    parts: dict[str, Any] = {"fields": (None, fields if isinstance(fields, str) else json.dumps(fields))}
    if sample_id is not None:
        parts["sample_id"] = (None, sample_id)
    if document is not None:
        parts["file"] = ("a.png", document)
    return client.post(URL, files=parts, headers=headers)


def code(response: Any) -> tuple[int, str]:
    body = response.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    return response.status_code, body["error"]["code"]


def test_submit_and_read(client: TestClient, store: Store) -> None:
    response = post(client)
    assert response.status_code == 202
    assert response.json()["state"] == "queued"
    url = f"{URL}/{response.json()['id']}"
    assert client.get(url).json() == {
        "id": response.json()["id"], "state": "queued", "attempts": 0, "result": None, "error": None
    }  # fmt: skip

    job = store.claim()
    assert job and job.document == b"doc" and job.fields[0].name == "total"
    store.fail(job, "no_text", "The OCR found no text.")
    failed = client.get(url).json()
    assert (failed["state"], failed["attempts"]) == ("failed", 1)
    assert failed["error"] == {"code": "no_text", "message": "The OCR found no text."}


def test_sample_document(client: TestClient, store: Store) -> None:
    assert post(client, None, sample_id="receipt").status_code == 202
    job = store.claim()
    assert job and job.document == b"sample"


@pytest.mark.parametrize(
    "fields",
    [
        "not json",
        "{}",
        [],
        [{"name": ""}],
        [{"name": " "}],
        [{"name": "a"}, {"name": "a "}],
        [{"name": "a", "kind": "other"}],
        [{"name": "x" * 61}],
        [{"name": str(n)} for n in range(4)],
    ],
)
def test_bad_fields(client: TestClient, fields: Any) -> None:
    assert code(post(client, fields=fields)) == (400, "bad_fields")


def test_bad_requests(client: TestClient) -> None:
    assert code(post(client, sample_id="receipt")) == (400, "bad_request")
    assert code(post(client, None)) == (400, "bad_request")
    assert code(post(client, None, sample_id="other")) == (404, "unknown_sample")
    assert code(post(client, None, sample_id="../receipt")) == (404, "unknown_sample")
    assert code(post(client, headers={"Idempotency-Key": "k" * 201})) == (400, "bad_request")
    assert code(client.post(URL, json={})) == (400, "bad_fields")
    assert code(post(client, b"text")) == (415, "unsupported_file")
    assert code(post(client, b"long")) == (413, "too_many_pages")
    assert code(client.get(f"{URL}/not-a-uuid")) == (404, "not_found")
    assert code(client.get(f"{URL}/00000000-0000-4000-8000-000000000000")) == (404, "not_found")
    assert code(client.get("/docs")) == (404, "not_found")
    assert code(client.get("/openapi.json")) == (404, "not_found")
    assert code(client.delete(URL)) == (405, "method_not_allowed")


def test_file_over_the_limit(client: TestClient, settings: Settings) -> None:
    assert post(client, b"x" * settings.max_file_bytes).status_code == 202
    assert code(post(client, b"x" * (settings.max_file_bytes + 1))) == (413, "file_too_large")


def test_upload_without_a_length_stops_at_the_limit(settings: Settings) -> None:
    limit = settings.max_file_bytes + FORM_OVERHEAD_BYTES
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n'
        for _ in range(100):
            sent += limit // 10
            yield b"x" * (limit // 10)

    async def upload() -> httpx.Response:
        # This transport sends a part only when the API reads it. TestClient reads the whole body first.
        transport = httpx.ASGITransport(create_app(settings, fake_check_file))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"Content-Type": "multipart/form-data; boundary=b"}
            return await client.post(URL, content=body(), headers=headers)

    response = asyncio.run(upload())
    assert code(response) == (413, "file_too_large")
    assert response.headers["connection"] == "close"
    assert sent < 1.2 * limit


def test_ip_limit_and_a_spoofed_proxy_header(client: TestClient) -> None:
    for n in range(5):
        assert post(client, headers={"X-Forwarded-For": f"1.1.1.{n}"}).status_code == 202
    response = post(client, headers={"X-Forwarded-For": "2.2.2.2"})
    assert code(response) == (429, "ip_limit")
    assert 3500 < int(response.headers["retry-after"]) <= 3601


def test_trusted_proxy_counts_from_the_end(settings: Settings, samples: Path) -> None:
    with open_client(settings.model_copy(update={"trusted_proxy_hops": 1}), samples) as client:
        for n in range(5):
            assert post(client, headers={"X-Forwarded-For": f"9.9.9.{n}, 1.1.1.1"}).status_code == 202
        assert code(post(client, headers={"X-Forwarded-For": "8.8.8.8, 1.1.1.1"})) == (429, "ip_limit")
        assert post(client, headers={"X-Forwarded-For": "1.1.1.1, 3.3.3.3"}).status_code == 202


def test_ipv6_visitors_count_by_network(settings: Settings, samples: Path) -> None:
    with open_client(settings.model_copy(update={"trusted_proxy_hops": 1}), samples) as client:
        for n in range(5):
            assert post(client, headers={"X-Forwarded-For": f"2001:db8::{n}"}).status_code == 202
        assert code(post(client, headers={"X-Forwarded-For": "2001:db8::ffff"})) == (429, "ip_limit")
        assert post(client, headers={"X-Forwarded-For": "2001:db8:0:1::1"}).status_code == 202


def test_idempotency_key(client: TestClient, db: psycopg.Connection) -> None:
    key = {"Idempotency-Key": "abc"}
    first = post(client, headers=key)
    for _ in range(10):
        assert post(client, headers=key).json()["id"] == first.json()["id"]
    assert db.execute("SELECT count(*) FROM runs").fetchone() == (1,)
    assert code(post(client, b"different", headers=key)) == (409, "idempotency_conflict")


def test_headers_are_on_every_response(client: TestClient) -> None:
    responses = [
        client.get("/health"),
        client.get("/v1/limits"),
        client.get("/nothing"),
        client.get("/static/nothing.js"),
        post(client, b"bug"),
    ]
    assert [r.status_code for r in responses] == [200, 200, 404, 404, 500]
    for response in responses:
        assert (
            SECURITY_HEADERS.items()
            <= {name: response.headers.get(name) for name in SECURITY_HEADERS}.items()
        )
    assert code(responses[-1]) == (500, "internal_error")
    assert "secret" not in responses[-1].text
    assert "Disallow: /" in client.get("/robots.txt").text


def test_page_policy_allows_only_the_code_of_the_page() -> None:
    policy = page_csp("<style>a{}</style><script>alert(1)</script>")
    parts = policy.split("; ")
    assert "script-src 'sha256-bhHHL3z2vDgxUt0W3dWQOrprscmda2Y5pLsLg4GF+pI='" in parts
    assert any(part.startswith("style-src 'sha256-") for part in parts)
    assert "unsafe" not in policy
    assert "script-src 'none'" in page_csp("<p>no code</p>")


def test_samples_and_limits(client: TestClient) -> None:
    listed = {"id": "receipt", "title": "Receipt", "note": "A note", "fields": FIELDS}
    assert client.get("/v1/samples").json() == [listed]
    assert client.get("/v1/samples/receipt").json()["truth"] == {"total": "9.99"}
    assert code(client.get("/v1/samples/other")) == (404, "unknown_sample")
    assert client.get("/v1/limits").json() == {
        "max_file_bytes": 1000, "max_pages": 3, "max_fields": 3,
        "runs_per_ip_per_hour": 5, "runs_per_day": 8, "result_ttl_s": 3600,
    }  # fmt: skip


def test_ready_only_with_a_database(client: TestClient, settings: Settings, samples: Path) -> None:
    assert client.get("/ready").status_code == 200
    assert client.head("/health").status_code == client.head("/ready").status_code == 200
    broken = settings.model_copy(update={"database_url": "postgresql://nobody@127.0.0.1:1/nothing"})
    with open_client(broken, samples) as offline:
        assert offline.get("/health").status_code == 200
        assert code(offline.get("/ready")) == (503, "unavailable")


def test_only_the_allowed_origin_can_read_an_answer(settings, store):
    allowed = settings.model_copy(update={"allowed_origin": "https://name.github.io"})
    with TestClient(create_app(allowed)) as client:
        good = client.get("/health", headers={"Origin": "https://name.github.io"})
        bad = client.get("/health", headers={"Origin": "https://other.example"})
    assert good.headers["access-control-allow-origin"] == "https://name.github.io"
    assert "access-control-allow-origin" not in bad.headers


def test_upload_slots(settings: Settings) -> None:
    slots = UploadSlots(settings.model_copy(update={"uploads_per_ip": 1, "max_uploads": 2}))
    with slots.take("a"):
        with pytest.raises(ApiError), slots.take("a"):
            pass
        with slots.take("b"), pytest.raises(ApiError), slots.take("c"):
            pass
    with slots.take("a"):
        pass


def test_slow_upload_stops(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"upload_timeout_s": 0.05}), check_file=lambda *_: "")
    sent: list[Any] = []

    async def receive() -> Any:
        await asyncio.sleep(10)

    async def send(message: Any) -> None:
        sent.append(message)

    headers = [(b"content-type", b"multipart/form-data; boundary=x")]
    scope = {
        "type": "http", "method": "POST", "path": URL, "raw_path": URL.encode(), "query_string": b"",
        "headers": headers, "client": ("1.2.3.4", 1), "server": ("x", 80), "scheme": "http",
        "http_version": "1.1", "root_path": "",
    }  # fmt: skip
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 408


def test_second_upload_of_one_client_waits(settings: Settings) -> None:
    app = create_app(settings.model_copy(update={"uploads_per_ip": 0}), check_file=lambda *_: "")
    with TestClient(app) as client:
        response = post(client)
    assert code(response) == (429, "queue_full")
    assert response.headers["retry-after"] == "10"


def test_unknown_error_has_the_cors_header(settings: Settings) -> None:
    def bug(*_: object) -> str:
        raise KeyError

    origin = "https://name.github.io"
    app = create_app(settings.model_copy(update={"allowed_origin": origin}), check_file=bug)
    with TestClient(app) as client:
        response = post(client, headers={"Origin": origin})
        preflight = client.options(
            URL,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "idempotency-key",
            },
        )
    assert response.status_code == 500
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["access-control-expose-headers"] == "Retry-After"
    assert preflight.status_code == 200


def test_a_final_slash_gives_no_redirect_and_an_unknown_key_is_an_error(client: TestClient) -> None:
    assert client.post("/v1/extractions/", follow_redirects=False).status_code == 404
    form = {"sample_id": "receipt", "fields": '[{"name": "total", "type": "money"}]'}
    assert code(client.post("/v1/extractions", data=form)) == (400, "bad_fields")
