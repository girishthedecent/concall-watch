"""Small fakes for the ingest tests: a scripted transport instead of a mocking library."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from concall.core.http import HostPacer, HttpResponse, PoliteClient

FIXTURES = Path(__file__).parent / "fixtures" / "ingest"

Reply = HttpResponse | Exception | Callable[[str, Mapping[str, Any] | None], HttpResponse]


def response(
    status: int = 200,
    content: bytes | str = b"",
    headers: dict[str, str] | None = None,
    url: str = "https://example.test/",
) -> HttpResponse:
    body = content.encode() if isinstance(content, str) else content
    return HttpResponse(status, url, headers or {}, body)


@dataclass
class FakeTransport:
    """Replies in order; a callable reply is called with (url, params)."""

    replies: list[Reply] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any] | None, dict[str, str]]] = field(default_factory=list)
    resets: int = 0

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None,
        headers: Mapping[str, str],
        timeout: float,
        max_bytes: int | None = None,
    ) -> HttpResponse:
        self.calls.append((url, dict(params) if params else None, dict(headers)))
        if not self.replies:
            raise AssertionError(f"unexpected request to {url}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply(url, params)
        return reply

    async def reset(self) -> None:
        self.resets += 1

    async def close(self) -> None:
        pass


def client(transport: FakeTransport, **kwargs: Any) -> PoliteClient:
    defaults: dict[str, Any] = {
        "service": "test",
        "max_retries": 2,
        "base_delay": 0.001,
        "max_delay": 0.01,
    }
    defaults.update(kwargs)
    return PoliteClient(transport=transport, pacer=HostPacer(0), **defaults)
