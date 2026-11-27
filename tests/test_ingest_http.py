"""PoliteClient retries/pacing and the content-addressed downloader."""

from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path

import httpx
import pytest
from _ingest_fakes import FakeTransport, client, response

from concall.core.errors import UpstreamError
from concall.core.http import HostPacer, PoliteClient, retry_after_seconds
from concall.ingest.downloader import Downloader

PDF = b"%PDF-1.7\n" + b"x" * 200


async def test_ingest_http_retries_503_then_succeeds() -> None:
    transport = FakeTransport([response(503), response(200, b"ok")])
    resp = await client(transport).get("https://a.test/x")
    assert resp.content == b"ok" and len(transport.calls) == 2


async def test_ingest_http_retries_network_errors() -> None:
    transport = FakeTransport([httpx.ConnectError("boom"), response(200, b"ok")])
    assert (await client(transport).get("https://a.test/x")).status == 200


async def test_ingest_http_honours_retry_after() -> None:
    transport = FakeTransport(
        [response(429, headers={"retry-after": "0.05"}), response(200, b"ok")]
    )
    started = time.monotonic()
    await client(transport, base_delay=0.0, max_delay=1.0).get("https://a.test/x")
    assert time.monotonic() - started >= 0.045


async def test_ingest_http_does_not_retry_404() -> None:
    transport = FakeTransport([response(404), response(200)])
    with pytest.raises(UpstreamError) as err:
        await client(transport).get("https://a.test/x")
    assert len(transport.calls) == 1 and not err.value.retryable


async def test_ingest_http_gives_up_after_max_retries() -> None:
    transport = FakeTransport([response(502)] * 3)
    with pytest.raises(UpstreamError) as err:
        await client(transport, max_retries=2).get("https://a.test/x")
    assert len(transport.calls) == 3 and err.value.retryable


async def test_ingest_http_403_resets_session_when_allowed() -> None:
    transport = FakeTransport([response(403), response(200, b"ok")])
    c = client(transport, retry_forbidden=True, on_forbidden=transport.reset)
    assert (await c.get("https://bse.test/api")).content == b"ok"
    assert transport.resets == 1

    transport = FakeTransport([response(403)])
    with pytest.raises(UpstreamError):
        await client(transport).get("https://nse.test/api")  # 403 not retried by default
    assert len(transport.calls) == 1


async def test_ingest_http_accepts_304_when_asked() -> None:
    transport = FakeTransport([response(304)])
    assert (await client(transport).get("https://a.test/x", ok=(200, 304))).status == 304


async def test_ingest_http_pacer_spaces_requests_per_host() -> None:
    transport = FakeTransport([response(200)] * 3)
    c = PoliteClient(transport=transport, pacer=HostPacer(0.05), service="t")
    started = time.monotonic()
    await c.get("https://a.test/1")
    await c.get("https://a.test/2")
    await c.get("https://b.test/1")  # other host: no wait
    assert 0.045 <= time.monotonic() - started < 0.5


def test_ingest_retry_after_parsing() -> None:
    assert retry_after_seconds({"retry-after": "3"}) == 3.0
    assert retry_after_seconds({}) is None
    assert retry_after_seconds({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0.0


# downloader


def _downloader(
    tmp_path: Path, plain: FakeTransport, bse: FakeTransport | None = None, max_bytes: int = 10_000
) -> Downloader:
    return Downloader(tmp_path, client(plain), client(bse) if bse else None, max_bytes)


async def test_ingest_download_is_content_addressed(tmp_path: Path) -> None:
    plain = FakeTransport(
        [
            response(200, PDF, {"content-type": "application/pdf"}, "https://n.test/a.pdf"),
            response(200, PDF, {"content-type": "application/pdf"}, "https://n.test/b.pdf"),
        ]
    )
    d = _downloader(tmp_path, plain)
    a = await d.fetch("https://n.test/a.pdf")
    b = await d.fetch("https://n.test/b.pdf")
    sha = hashlib.sha256(PDF).hexdigest()
    assert a.sha256 == b.sha256 == sha
    assert a.path == tmp_path / sha[:2] / f"{sha}.pdf"
    assert a.size == len(PDF)
    assert await asyncio.to_thread(a.path.read_bytes) == PDF
    assert not await asyncio.to_thread(lambda: list(tmp_path.rglob(".part-*")))


async def test_ingest_download_routes_bse_hosts(tmp_path: Path) -> None:
    plain, bse = FakeTransport(), FakeTransport([response(200, PDF)])
    f = await _downloader(tmp_path, plain, bse).fetch(
        "https://www.bseindia.com/xml-data/corpfiling/AttachLive/x.pdf"
    )
    assert f.sha256 and len(bse.calls) == 1 and not plain.calls
    assert bse.calls[0][2]["Referer"] == "https://www.bseindia.com/"


async def test_ingest_download_rejects_html_instead_of_pdf(tmp_path: Path) -> None:
    plain = FakeTransport([response(200, b"<html>Not found</html>", {"content-type": "text/html"})])
    with pytest.raises(UpstreamError) as err:
        await _downloader(tmp_path, plain).fetch("https://n.test/missing.pdf")
    assert not err.value.retryable


async def test_ingest_download_size_cap(tmp_path: Path) -> None:
    plain = FakeTransport([response(200, PDF)])
    with pytest.raises(UpstreamError):
        await _downloader(tmp_path, plain, max_bytes=50).fetch("https://n.test/big.pdf")


async def test_ingest_download_keeps_non_pdf_types(tmp_path: Path) -> None:
    plain = FakeTransport(
        [response(200, b"<xml/>", {"content-type": "application/xml"}, "https://n.test/f.xml")]
    )
    f = await _downloader(tmp_path, plain).fetch("https://n.test/f.xml")
    assert f.path.suffix == ".xml"


async def test_bse_attachment_falls_back_to_the_archive(tmp_path) -> None:
    """BSE moves old attachments from AttachLive/ to AttachHis/; the announcement keeps the old URL."""
    from concall.core.http import HostPacer, HttpResponse, PoliteClient
    from concall.ingest.downloader import Downloader

    class Bse:
        def __init__(self) -> None:
            self.urls: list[str] = []

        async def get(self, url, *, params, headers, timeout, max_bytes=None):  # type: ignore[no-untyped-def]
            self.urls.append(url)
            if "/AttachLive/" in url:
                return HttpResponse(404, url, {}, b"not here")
            return HttpResponse(200, url, {"content-type": "application/pdf"}, b"%PDF-1.7 archived")

        async def reset(self) -> None: ...

        async def close(self) -> None: ...

    transport = Bse()
    client = PoliteClient(transport=transport, pacer=HostPacer(0), service="BSE", max_retries=0)
    downloader = Downloader(files_dir=tmp_path, plain=client, bse=client, max_bytes=10_000)
    file = await downloader.fetch("https://www.bseindia.com/xml-data/corpfiling/AttachLive/a.pdf")
    assert transport.urls[-1].endswith("/AttachHis/a.pdf")
    assert file.path.read_bytes().startswith(b"%PDF")


def test_malformed_retry_after_falls_back_to_backoff() -> None:
    assert retry_after_seconds({"retry-after": "abc"}) is None
    assert retry_after_seconds({"retry-after": "120s"}) is None
    assert retry_after_seconds({"retry-after": "Thu, 01 Jan 1970 00:00:00 -0000"}) == 0.0
