"""The HTTP API and the web page. Run it with: python -m docpointer.api"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import os
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import uvicorn
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.datastructures import MutableHeaders, UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from docpointer.config import Settings, get_settings
from docpointer.hardening import lock_memory
from docpointer.store import FIELD_LIST, IdempotencyConflict, LimitReached, Store, configure_logging
from docpointer.types import ExtractionError, FieldSpec

log = logging.getLogger("docpointer.api")  # with "python -m", __name__ is "__main__"

CheckFile = Callable[[bytes, Settings], str]

STATIC_DIR = Path(__file__).parent / "static"
SAMPLES_DIR = Path("samples")
SAMPLE_IDS = ("noisy-scan", "clean-invoice", "blurry-invoice", "receipt")
# Room for the field list and the multipart headers.
FORM_OVERHEAD_BYTES = 128 * 1024
MAX_KEY_LENGTH = 200

HTTP_CODES = {400: "bad_request", 404: "not_found", 405: "method_not_allowed"}
FILE_STATUS = {"unsupported_file": 415, "file_too_large": 413, "too_many_pages": 413, "image_too_large": 413}

DEFAULT_CSP = "default-src 'none'; frame-ancestors 'none'"
SECURITY_HEADERS = {
    "Content-Security-Policy": DEFAULT_CSP,
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
    "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-Robots-Tag": "noindex, nofollow",
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers


def error_response(
    status: int, code: str, message: str, headers: dict[str, str] | None = None
) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status, headers)


class Envelope:
    """Add the security headers, log the request, and hide an unknown exception from the client.

    This is plain ASGI code, because the headers must also be on error responses.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        status = 0

        async def send_with_headers(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                if scope["path"].startswith("/v1/"):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        except ClientDisconnect:
            pass
        except Exception:
            log.exception("request_error")
            if status == 0:
                response = error_response(500, "internal_error", "An internal error occurred.")
                await response(scope, receive, send_with_headers)
        run_ms = round((time.monotonic() - started) * 1000)
        data = {"method": scope["method"], "path": scope["path"], "status": status, "run_ms": run_ms}
        log.info("request", extra={"data": data})


def limit_body(request: Request, max_bytes: int) -> Request:
    """Return a request that stops with 413 when the client sends more than max_bytes."""
    too_large = ApiError(413, "file_too_large", "The file is too large.", {"Connection": "close"})
    declared = request.headers.get("content-length", "")
    if declared.isdecimal() and int(declared) > max_bytes:
        raise too_large
    received = 0

    async def receive() -> Message:
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > max_bytes:
            raise too_large
        return message

    return Request(request.scope, receive)


def client_address(request: Request, trusted_hops: int) -> str:
    """Return the address that the limits count.

    Each trusted proxy adds the address of its caller at the end of X-Forwarded-For. A client can write
    only the entries before those, so the code counts from the end.
    """
    peer = request.client.host if request.client else "unknown"
    forwarded = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
    candidate = forwarded[-trusted_hops].strip() if 0 < trusted_hops <= len(forwarded) else peer
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return peer
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        # One visitor usually controls a whole /64 network.
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


class UploadSlots:
    """Limit the uploads at the same time. Without this, unfinished uploads use memory and connections."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._active: Counter[str] = Counter()

    @contextmanager
    def take(self, client: str) -> Iterator[None]:
        full = self._active.total() >= self._settings.max_uploads
        if full or self._active[client] >= self._settings.uploads_per_ip:
            headers = {"Retry-After": "10", "Connection": "close"}
            raise ApiError(429, "queue_full", "Too many uploads at the same time.", headers)
        self._active[client] += 1
        try:
            yield
        finally:
            self._active[client] -= 1
            if not self._active[client]:
                del self._active[client]


def parse_fields(raw: object, max_fields: int) -> list[FieldSpec]:
    if not isinstance(raw, str):
        raise ApiError(400, "bad_fields", "Send the field list as JSON text in 'fields', not as a file.")
    try:
        fields = FIELD_LIST.validate_json(raw)
    except ValidationError as error:
        first = error.errors()[0]
        place = ".".join(str(part) for part in first["loc"])
        raise ApiError(400, "bad_fields", f"Field list: {place} {first['msg']}".replace("  ", " ")) from None
    if not 1 <= len(fields) <= max_fields:
        raise ApiError(400, "bad_fields", f"Send 1 to {max_fields} fields.")
    names = [field.name.strip() for field in fields]
    if "" in names or len(set(names)) != len(names):
        raise ApiError(400, "bad_fields", "Each field needs a unique name.")
    return fields


def page_csp(html: str) -> str:
    """Allow only the inline scripts and styles that are in the page. The page has no other code file."""

    def sources(tag: str) -> str:
        found = re.findall(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>", html, re.DOTALL | re.IGNORECASE)
        hashes = [base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() for s in found if s]
        return " ".join(f"'sha256-{h}'" for h in hashes) or "'none'"

    return (
        f"default-src 'none'; script-src {sources('script')}; style-src {sources('style')}; "
        "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


def _default_check_file(data: bytes, settings: Settings) -> str:
    from docpointer.files import check_file

    return check_file(data, settings)


def create_app(
    settings: Settings, check_file: CheckFile = _default_check_file, samples_dir: Path = SAMPLES_DIR
) -> FastAPI:
    store = Store(settings)
    slots = UploadSlots(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        store.open()
        yield
        store.close()

    # A slash redirect goes to http:// behind a proxy, so there is no redirect.
    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    app.add_middleware(Envelope)  # inside the CORS layer, so that a 500 answer also has the CORS headers
    if settings.allowed_origin:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[settings.allowed_origin],
            allow_methods=["GET", "POST"],
            allow_headers=["Idempotency-Key"],
            expose_headers=["Retry-After"],
        )

    @app.exception_handler(ApiError)
    async def on_api_error(_: Request, error: ApiError) -> Response:
        return error_response(error.status, error.code, error.message, error.headers)

    @app.exception_handler(HTTPException)
    async def on_http_error(_: Request, error: HTTPException) -> Response:
        code = HTTP_CODES.get(error.status_code, "http_error")
        return error_response(error.status_code, code, str(error.detail), dict(error.headers or {}))

    @app.exception_handler(RequestValidationError)
    async def on_bad_path(_: Request, __: RequestValidationError) -> Response:
        return error_response(404, "not_found", "Not found.")  # the job id is the only parameter

    @app.exception_handler(psycopg.OperationalError)
    async def on_database_error(_: Request, error: psycopg.OperationalError) -> Response:
        log.error("database_error", exc_info=error)
        return error_response(503, "unavailable", "The service is not ready. Try again soon.")

    def sample_file(sample_id: str, pattern: str) -> Path:
        # The fixed list of ids also stops a path such as "../..".
        found = sorted((samples_dir / sample_id).glob(pattern)) if sample_id in SAMPLE_IDS else []
        if not found:
            raise ApiError(404, "unknown_sample", "There is no sample with this id.")
        return found[0]

    async def read_document(upload: object, sample_id: object) -> bytes:
        if isinstance(upload, UploadFile) and sample_id is None:
            data = await upload.read()
            if len(data) > settings.max_file_bytes:
                raise ApiError(413, "file_too_large", "The file is too large.")
            try:
                await run_in_threadpool(check_file, data, settings)
            except ExtractionError as error:
                raise ApiError(FILE_STATUS.get(error.code, 400), error.code, error.message) from None
            return data
        if isinstance(sample_id, str) and upload is None:
            return await run_in_threadpool(sample_file(sample_id, "document.*").read_bytes)
        raise ApiError(400, "bad_request", "Send 'file' or 'sample_id', and not both.")

    @app.post("/v1/extractions")
    async def create_extraction(request: Request) -> Response:
        key = request.headers.get("idempotency-key")
        if key is not None and not 1 <= len(key) <= MAX_KEY_LENGTH:
            raise ApiError(400, "bad_request", f"Idempotency-Key needs 1 to {MAX_KEY_LENGTH} characters.")
        limited = limit_body(request, settings.max_file_bytes + FORM_OVERHEAD_BYTES)
        client = client_address(request, settings.trusted_proxy_hops)
        with slots.take(client):  # until the end of submit, because the document is in memory
            try:
                async with (
                    asyncio.timeout(settings.upload_timeout_s),
                    limited.form(max_files=1, max_fields=2, max_part_size=FORM_OVERHEAD_BYTES) as form,
                ):
                    fields = parse_fields(form.get("fields"), settings.max_fields)
                    document = await read_document(form.get("file"), form.get("sample_id"))
            except TimeoutError:
                headers = {"Connection": "close"}
                raise ApiError(408, "upload_timeout", "The upload took too long.", headers) from None
            try:
                job_id, state = await run_in_threadpool(store.submit, client, document, fields, key)
            except LimitReached as error:
                headers = {"Retry-After": str(error.retry_after_s)}
                raise ApiError(429, error.code, error.message, headers) from None
            except IdempotencyConflict:
                message = "This Idempotency-Key belongs to a different request."
                raise ApiError(409, "idempotency_conflict", message) from None
        return JSONResponse({"id": str(job_id), "state": state}, 202)

    @app.get("/v1/extractions/{job_id}")
    def get_extraction(job_id: UUID) -> Response:
        job = store.get(job_id)
        if job is None:
            raise ApiError(404, "not_found", "There is no such job, or its result expired.")
        error = {"code": job.error_code, "message": job.error_message} if job.error_code else None
        return JSONResponse(
            {
                "id": str(job.id),
                "state": job.state,
                "attempts": job.attempts,
                "result": job.result,
                "error": error,
            }
        )

    @app.get("/v1/samples")
    def list_samples() -> list[dict[str, Any]]:
        files = [samples_dir / sample_id / "meta.json" for sample_id in SAMPLE_IDS]
        metas = [json.loads(file.read_bytes()) for file in files if file.is_file()]
        return [{name: meta[name] for name in ("id", "title", "note", "fields")} for meta in metas]

    @app.get("/v1/samples/{sample_id}")
    def get_sample(sample_id: str) -> Response:
        return FileResponse(sample_file(sample_id, "saved.json"), media_type="application/json")

    @app.get("/v1/limits")
    def get_limits() -> dict[str, int]:
        names = ("max_file_bytes", "max_pages", "max_fields", "runs_per_ip_per_hour", "runs_per_day")
        return {name: getattr(settings, name) for name in (*names, "result_ttl_s")}

    @app.api_route("/health", methods=["GET", "HEAD"])  # an uptime monitor can use HEAD
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.api_route("/ready", methods=["GET", "HEAD"])
    def ready() -> Response:
        try:
            store.ping()
        except psycopg.Error:
            return error_response(503, "unavailable", "The database does not answer.")
        return JSONResponse({"status": "ok"})

    @app.get("/robots.txt")
    async def robots() -> Response:
        return PlainTextResponse("User-agent: *\nDisallow: /\n")

    @app.api_route("/", methods=["GET", "HEAD"])
    def index() -> Response:
        page = STATIC_DIR / "index.html"
        if not page.is_file():
            raise ApiError(404, "not_found", "The web page is not installed.")
        html = page.read_text(encoding="utf-8")
        headers = {"Content-Security-Policy": page_csp(html), "Cache-Control": "no-cache"}
        return HTMLResponse(html, headers=headers)

    app.mount("/static", StaticFiles(directory=STATIC_DIR, check_dir=False))
    return app


def serve(app: FastAPI, host: str, port: int) -> None:
    # proxy_headers must be off. Uvicorn trusts X-Forwarded-For from localhost by default.
    uvicorn.run(
        app,
        host=host,
        port=port,
        proxy_headers=False,
        server_header=False,
        access_log=False,
        log_config=None,
        workers=1,  # the upload limits are in the memory of one process
        limit_concurrency=100,
        timeout_graceful_shutdown=5,
    )


def main() -> None:
    lock_memory()
    configure_logging()
    serve(create_app(get_settings()), "0.0.0.0", int(os.environ.get("PORT", "8000")))  # noqa: S104


if __name__ == "__main__":
    main()
