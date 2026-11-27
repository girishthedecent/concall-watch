"""Builds the HTTP clients and sources from Settings.

One `HostPacer` is shared by every client in the process, so the per-host request gap holds
even when the RSS poller, the API reconciler and the downloader hit the same host at once.
"""

from __future__ import annotations

from dataclasses import dataclass

from concall.core.config import Settings
from concall.core.http import BrowserTlsTransport, HostPacer, HttpxTransport, PoliteClient
from concall.ingest.bse import BseSource
from concall.ingest.companies import CompanyRegistry
from concall.ingest.downloader import Downloader
from concall.ingest.nse import NseApiSource, NseRssSource


def nse_client(settings: Settings, pacer: HostPacer) -> PoliteClient:
    return PoliteClient(
        transport=HttpxTransport(settings.user_agent),
        pacer=pacer,
        service="NSE",
        timeout=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
    )


def bse_client(settings: Settings, pacer: HostPacer) -> PoliteClient:
    transport = BrowserTlsTransport()
    return PoliteClient(
        transport=transport,
        pacer=pacer,
        service="BSE",
        timeout=settings.http_timeout_seconds,
        max_retries=settings.http_max_retries,
        # A 403 from BSE's CDN usually means the session got flagged; a fresh one recovers.
        retry_forbidden=True,
        on_forbidden=transport.reset,
    )


def files_client(settings: Settings, pacer: HostPacer) -> PoliteClient:
    """Plain client for PDFs/XBRL on nsearchives and company websites."""
    return PoliteClient(
        transport=HttpxTransport(settings.user_agent),
        pacer=pacer,
        service="download",
        timeout=max(settings.http_timeout_seconds, 60.0),
        max_retries=settings.http_max_retries,
    )


@dataclass
class IngestClients:
    pacer: HostPacer
    nse: PoliteClient
    files: PoliteClient
    bse: PoliteClient | None

    async def close(self) -> None:
        for client in (self.nse, self.files, self.bse):
            if client is not None:
                await client.close()


def build_clients(settings: Settings) -> IngestClients:
    pacer = HostPacer(settings.min_request_interval_seconds)
    return IngestClients(
        pacer=pacer,
        nse=nse_client(settings, pacer),
        files=files_client(settings, pacer),
        bse=bse_client(settings, pacer) if settings.bse_enabled else None,
    )


@dataclass
class Sources:
    rss: NseRssSource | None
    nse_api: NseApiSource | None
    bse: BseSource | None
    downloader: Downloader


def build_sources(settings: Settings, registry: CompanyRegistry, clients: IngestClients) -> Sources:
    nse_on = settings.nse_enabled
    return Sources(
        rss=NseRssSource(clients.nse, registry, settings.nse_rss_url) if nse_on else None,
        nse_api=NseApiSource(clients.nse, settings.nse_api_base) if nse_on else None,
        bse=(
            BseSource(clients.bse, settings.bse_api_base, settings.bse_attachment_base)
            if clients.bse is not None
            else None
        ),
        downloader=Downloader(
            files_dir=settings.files_dir,
            plain=clients.files,
            bse=clients.bse,
            max_bytes=settings.max_pdf_bytes,
        ),
    )
