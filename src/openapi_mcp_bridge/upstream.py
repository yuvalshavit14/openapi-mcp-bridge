"""HTTP calls to the upstream API: request building, limits, timeouts and retries."""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx

from .config import LimitsConfig, RetryConfig
from .spec import Operation

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class UpstreamError(Exception):
    """The call failed without a usable HTTP response (timeout, too large, network)."""


class RequestTooLarge(UpstreamError):
    pass


class ResponseTooLarge(UpstreamError):
    pass


@dataclass(frozen=True)
class UpstreamResponse:
    status: int
    content_type: str
    body: Any  # parsed JSON when the response is JSON, otherwise text
    attempts: int
    elapsed_ms: int
    size_bytes: int

    @property
    def ok(self) -> bool:
        return self.status < 400


@dataclass(frozen=True)
class PreparedRequest:
    method: str
    url: str
    params: list[tuple[str, str]]
    headers: dict[str, str]
    content: bytes | None


def prepare_request(op: Operation, args: Mapping[str, Any], base_url: str) -> PreparedRequest:
    """Map validated tool arguments onto an HTTP request for `op`."""
    path = op.path
    params: list[tuple[str, str]] = []
    headers: dict[str, str] = {"Accept": "application/json"}
    for p in op.parameters:
        if p.name not in args:
            continue
        value = args[p.name]
        if p.location == "path":
            # safe="" so a value like "../admin" cannot change the path.
            path = path.replace("{" + p.name + "}", quote(_scalar(value), safe=""))
        elif p.location == "query":
            values = value if isinstance(value, list) else [value]
            params.extend((p.name, _scalar(v)) for v in values)
        elif p.location == "header":
            headers[p.name] = _scalar(value)

    content = None
    if op.body_schema is not None and "body" in args:
        content = json.dumps(args["body"], separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"

    return PreparedRequest(op.method, base_url + path, params, headers, content)


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


class UpstreamClient:
    def __init__(
        self,
        base_url: str,
        *,
        auth_headers: Mapping[str, str] | None = None,
        limits: LimitsConfig | None = None,
        retries: RetryConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.limits = limits or LimitsConfig()
        self.retries = retries or RetryConfig()
        self._auth_headers = dict(auth_headers or {})
        self._sleep = sleep
        self._jitter = jitter
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self.limits.timeout_seconds),
            follow_redirects=False,  # a redirect could carry credentials to another host
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def call(self, op: Operation, args: Mapping[str, Any]) -> UpstreamResponse:
        req = prepare_request(op, args, self.base_url)
        size = len(req.content or b"") + len(req.url) + sum(len(k) + len(v) for k, v in req.params)
        if size > self.limits.max_request_bytes:
            raise RequestTooLarge(
                f"request is {size} bytes, limit is {self.limits.max_request_bytes}"
            )

        # Auth headers are applied last so a declared header parameter cannot override them.
        headers = {**req.headers, **self._auth_headers}
        started = time.monotonic()
        attempt = 0
        while True:
            attempt += 1
            try:
                status, content_type, raw, retry_after = await self._send_once(req, headers)
            except httpx.TransportError as exc:
                if attempt < self.retries.max_attempts and self._can_retry_error(req.method, exc):
                    await self._sleep(self._backoff(attempt, None))
                    continue
                raise UpstreamError(_describe_transport_error(exc, attempt)) from None
            except httpx.RequestError as exc:  # decoding errors and the like; not retryable
                raise UpstreamError(_describe_transport_error(exc, attempt)) from None

            if (
                status in RETRYABLE_STATUS
                and attempt < self.retries.max_attempts
                and (status == 429 or req.method in IDEMPOTENT_METHODS)
            ):
                await self._sleep(self._backoff(attempt, retry_after))
                continue

            return UpstreamResponse(
                status=status,
                content_type=content_type,
                body=_decode(raw, content_type),
                attempts=attempt,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                size_bytes=len(raw),
            )

    async def _send_once(
        self, req: PreparedRequest, headers: dict[str, str]
    ) -> tuple[int, str, bytes, str | None]:
        """One HTTP round trip. Returns (status, content type, body, Retry-After)."""
        limit = self.limits.max_response_bytes
        async with self._client.stream(
            req.method, req.url, params=req.params, headers=headers, content=req.content
        ) as resp:
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > limit:
                raise ResponseTooLarge(f"response is {declared} bytes, limit is {limit}")
            chunks = bytearray()
            async for chunk in resp.aiter_bytes():
                chunks += chunk
                if len(chunks) > limit:
                    raise ResponseTooLarge(f"response exceeded {limit} bytes")
            return (
                resp.status_code,
                resp.headers.get("content-type", ""),
                bytes(chunks),
                resp.headers.get("retry-after"),
            )

    def _can_retry_error(self, method: str, exc: httpx.TransportError) -> bool:
        # A failed connect means the request never left; safe to retry for any method.
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        return method in IDEMPOTENT_METHODS

    def _backoff(self, attempt: int, retry_after: str | None) -> float:
        cap = self.retries.backoff_max_seconds
        hinted = _parse_retry_after(retry_after)
        if hinted is not None:
            return min(hinted, cap)
        # Exponential backoff with full jitter.
        ceiling = min(cap, self.retries.backoff_base_seconds * (2 ** (attempt - 1)))
        return ceiling * self._jitter()


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, when.timestamp() - time.time())


def _decode(raw: bytes, content_type: str) -> Any:
    text = raw.decode("utf-8", errors="replace")
    if "json" in content_type.lower() and text.strip():
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return text


def _describe_transport_error(exc: httpx.RequestError, attempts: int) -> str:
    kind = "timed out" if isinstance(exc, httpx.TimeoutException) else "failed"
    # Deliberately not including str(exc): it can echo URLs, and URLs can carry query secrets.
    return f"upstream request {kind} after {attempts} attempt(s) ({type(exc).__name__})"
