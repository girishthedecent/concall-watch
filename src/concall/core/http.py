"""A polite HTTP client for the exchanges.

- Paces requests per host (`min_interval`).
- Retries network errors, 429 and 5xx with full-jitter backoff, honouring `Retry-After`.
- Caps download size, and supports conditional GETs (ETag / Last-Modified -> 304).
- Has pluggable transports: plain httpx for NSE, and a client with a browser TLS fingerprint
  for BSE, whose CDN rejects non-browser TLS handshakes with 403 regardless of headers.
"""

from __future__ import annotations

import asyncio
import email.utils
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from concall.core.errors import UpstreamError

log = logging.getLogger(__name__)

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


@dataclass(slots=True)
class HttpResponse:
    status: int
    url: str
    headers: Mapping[str, str]
    content: bytes

    @property
    def text(self) -> str:
        return self.content.decode("utf-8-sig", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


class ResponseTooLarge(Exception):
    def __init__(self, size: int) -> None:
        super().__init__(f"response too large ({size} bytes)")
        self.size = size


class Transport(Protocol):
    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str],
        timeout: float,
        max_bytes: int | None = None,
    ) -> HttpResponse: ...

    async def reset(self) -> None: ...

    async def close(self) -> None: ...


class HttpxTransport:
    def __init__(self, user_agent: str) -> None:
        self._user_agent = user_agent
        self._client = self._new()

    def _new(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": self._user_agent})

    async def get(self, url, *, params, headers, timeout, max_bytes=None):  # type: ignore[no-untyped-def]
        # Streamed, so an oversized body is abandoned instead of being read into memory first.
        async with self._client.stream(
            "GET", url, params=params, headers=dict(headers), timeout=timeout
        ) as r:
            declared = r.headers.get("content-length", "")
            if max_bytes is not None and declared.isdigit() and int(declared) > max_bytes:
                raise ResponseTooLarge(int(declared))
            body = bytearray()
            async for part in r.aiter_bytes():
                body += part
                if max_bytes is not None and len(body) > max_bytes:
                    raise ResponseTooLarge(len(body))
            return HttpResponse(r.status_code, str(r.url), r.headers, bytes(body))

    async def reset(self) -> None:
        await self._client.aclose()
        self._client = self._new()

    async def close(self) -> None:
        await self._client.aclose()


class BrowserTlsTransport:
    """curl_cffi session that presents Chrome's TLS/HTTP2 fingerprint. Used for BSE only."""

    def __init__(self, impersonate: str = "chrome") -> None:
        from curl_cffi.requests import AsyncSession  # imported lazily: optional at runtime

        self._factory: Callable[[], AsyncSession[Any]] = lambda: AsyncSession(
            impersonate=impersonate
        )
        self._session = self._factory()

    async def get(self, url, *, params, headers, timeout, max_bytes=None):  # type: ignore[no-untyped-def]
        # curl_cffi buffers the body; PoliteClient checks its size afterwards.
        r = await self._session.get(url, params=params, headers=dict(headers), timeout=timeout)
        return HttpResponse(r.status_code, str(r.url), dict(r.headers), r.content)

    async def reset(self) -> None:
        await self._session.close()
        self._session = self._factory()

    async def close(self) -> None:
        await self._session.close()


class HostPacer:
    """Keeps at least `min_interval` seconds between the starts of two requests to a host."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    async def wait(self, host: str) -> None:
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            gap = self._last.get(host, 0.0) + self.min_interval - time.monotonic()
            if gap > 0:
                await asyncio.sleep(gap)
            self._last[host] = time.monotonic()


def retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    value = headers.get("retry-after") or headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (ValueError, TypeError):
        return None  # a malformed header: fall back to our own backoff
    if parsed.tzinfo is None:  # "-0000" means UTC
        parsed = parsed.replace(tzinfo=UTC)
    return max(0.0, parsed.timestamp() - time.time())


@dataclass
class PoliteClient:
    transport: Transport
    pacer: HostPacer
    service: str
    timeout: float = 30.0
    max_retries: int = 3
    base_delay: float = 2.0
    max_delay: float = 60.0
    # Called on a 403 before retrying: a CDN may have flagged the session, so start a new one.
    on_forbidden: Callable[[], Awaitable[None]] | None = None
    retry_forbidden: bool = False
    default_headers: dict[str, str] = field(default_factory=dict)

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        ok: tuple[int, ...] = (200,),
        max_bytes: int | None = None,
    ) -> HttpResponse:
        host = urlsplit(url).netloc
        merged = {**self.default_headers, **(headers or {})}
        last_problem = ""
        for attempt in range(self.max_retries + 1):
            await self.pacer.wait(host)
            started = time.monotonic()
            try:
                resp = await self.transport.get(
                    url, params=params, headers=merged, timeout=self.timeout, max_bytes=max_bytes
                )
            except ResponseTooLarge as exc:
                raise UpstreamError(self.service, f"{exc} for {url}", retryable=False) from exc
            except Exception as exc:  # network errors, timeouts, TLS failures
                last_problem = f"{type(exc).__name__}: {exc}"[:300]
                delay = self._backoff(attempt)
            else:
                elapsed_ms = round((time.monotonic() - started) * 1000)
                if resp.status in ok:
                    log.debug(
                        "HTTP ok", extra={"url": url, "status": resp.status, "ms": elapsed_ms}
                    )
                    if max_bytes is not None and len(resp.content) > max_bytes:
                        raise UpstreamError(
                            self.service,
                            f"response too large ({len(resp.content)} bytes)",
                            retryable=False,
                        )
                    return resp
                last_problem = f"HTTP {resp.status}"
                if resp.status == 403 and self.retry_forbidden:
                    if self.on_forbidden:
                        await self.on_forbidden()
                    delay = self._backoff(attempt)
                elif resp.status in RETRYABLE_STATUS:
                    hinted = retry_after_seconds(resp.headers)
                    delay = (
                        min(hinted, self.max_delay)
                        if hinted is not None
                        else self._backoff(attempt)
                    )
                else:
                    raise UpstreamError(
                        self.service, f"{last_problem} for {url}", retryable=resp.status >= 500
                    )
            if attempt < self.max_retries:
                log.warning(
                    "HTTP request failed, retrying",
                    extra={
                        "service": self.service,
                        "url": url,
                        "problem": last_problem,
                        "attempt": attempt + 1,
                        "delay_s": round(delay, 1),
                    },
                )
                await asyncio.sleep(delay)
        raise UpstreamError(
            self.service, f"{last_problem} for {url} after {self.max_retries + 1} attempts"
        )

    def _backoff(self, attempt: int) -> float:
        # Full jitter: clients that failed together don't all come back at the same moment.
        return random.uniform(0, min(self.max_delay, self.base_delay * 2**attempt))

    async def close(self) -> None:
        await self.transport.close()
