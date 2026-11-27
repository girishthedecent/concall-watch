"""Downloads filing attachments into a content-addressed store.

Files are stored by sha256 (`files/ab/abcdef....pdf`), so the same transcript filed on NSE and
BSE is kept once, and the hash is what the pipeline uses to spot that duplicate.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from concall.core.errors import UpstreamError
from concall.core.http import PoliteClient

_EXTENSIONS = {".pdf", ".xml", ".html", ".htm", ".zip", ".txt"}


@dataclass(frozen=True, slots=True)
class DownloadedFile:
    url: str
    final_url: str
    sha256: str
    path: Path
    size: int
    content_type: str | None


def _expects_pdf(url: str, content_type: str | None) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf") or "pdf" in (content_type or "").lower()


def _extension(url: str, content: bytes) -> str:
    if content.startswith(b"%PDF"):
        return ".pdf"
    suffix = Path(urlsplit(url).path).suffix.lower()
    return suffix if suffix in _EXTENSIONS else ".bin"


def _write_atomic(path: Path, content: bytes) -> None:
    if path.exists():  # same hash, same bytes: nothing to do
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".part-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@dataclass
class Downloader:
    files_dir: Path
    plain: PoliteClient
    bse: PoliteClient | None
    max_bytes: int

    def _client_for(self, url: str) -> PoliteClient:
        host = urlsplit(url).netloc.lower()
        if self.bse is not None and (host == "bseindia.com" or host.endswith(".bseindia.com")):
            return self.bse
        return self.plain

    async def fetch(self, url: str) -> DownloadedFile:
        client = self._client_for(url)
        headers = {"Referer": "https://www.bseindia.com/"} if client is self.bse else None
        try:
            resp = await client.get(url, headers=headers, max_bytes=self.max_bytes)
        except UpstreamError as exc:
            # BSE moves attachments from AttachLive/ to AttachHis/ after a few weeks, but the
            # announcement keeps the old name: look in the archive before giving up.
            archived = url.replace("/AttachLive/", "/AttachHis/")
            if archived == url or "HTTP 404" not in str(exc):
                raise
            resp = await client.get(archived, headers=headers, max_bytes=self.max_bytes)
        content = resp.content
        content_type = resp.headers.get("content-type")
        if not content:
            raise UpstreamError("download", f"empty response for {url}", retryable=True)
        if _expects_pdf(url, content_type) and not content.startswith(b"%PDF"):
            # Exchanges answer missing files with an HTML page and status 200.
            raise UpstreamError(
                "download", f"expected a PDF but got {content[:40]!r} from {url}", retryable=False
            )
        sha = hashlib.sha256(content).hexdigest()
        path = self.files_dir / sha[:2] / f"{sha}{_extension(resp.url or url, content)}"
        await asyncio.to_thread(_write_atomic, path, content)
        return DownloadedFile(url, resp.url or url, sha, path, len(content), content_type)
