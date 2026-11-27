"""NSE sources.

`NseRssSource` polls NSE's public announcements RSS: one request covers the whole market for
roughly the last day, so it is the real-time trigger. `NseApiSource` asks the per-company API
for a date range; it reconciles anything the RSS window missed and powers backfill.

Both need no cookies: the RSS lives on the archive host, and the API host moved from
nseindia.com to nseindia.in, which serves it without the bot-check the old host had.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from defusedxml import ElementTree as SafeET

from concall.core.errors import UpstreamError
from concall.core.http import PoliteClient
from concall.domain.models import Announcement, Exchange, FilingKind
from concall.domain.periods import IST
from concall.ingest.classifier import classify, is_concall_related
from concall.ingest.companies import CompanyRef, CompanyRegistry

log = logging.getLogger(__name__)

XbrlParser = Callable[[bytes], Any]

_INFORMED = re.compile(
    r"^.*?\bhas\s+(?:informed|submitted\s+to)\s+the\s+Exchange\s+(?:about|regarding|that)?\s*",
    re.I | re.S,
)
_SUBJECT = re.compile(r"\|\s*SUBJECT:\s*(.*)$", re.S)


def clean_nse_text(text: str | None) -> str:
    """'HDFC Bank Limited has informed the Exchange about Transcript' -> 'Transcript'."""
    if not text:
        return ""
    cleaned = _INFORMED.sub("", text).strip().strip(" .'\"‘’")
    return cleaned or text.strip()


def parse_nse_datetime(value: str | None) -> datetime | None:
    """NSE prints IST wall time as '23-Oct-2026 22:50:22'."""
    if not value:
        return None
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y"):
        try:
            return datetime.strptime(value.strip(), fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _default_xbrl_parser() -> XbrlParser:
    from concall.extract.xbrl import parse_xbrl  # lazy: extract stage is optional here

    return parse_xbrl


def nse_ref(url: str) -> str:
    """One id for an NSE filing on every feed. The RSS links nsearchives.nseindia.com and the
    API nsearchives.nseindia.in, and only the API has seq_id; the file name is the same on both."""
    return urlsplit(url).path.rsplit("/", 1)[-1] or url


def _is_xbrl_link(url: str) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith(".xml") and "/xbrl/" in path


@dataclass
class RssPoll:
    announcements: list[Announcement]
    etag: str | None
    last_modified: str | None
    not_modified: bool = False
    items_seen: int = 0


@dataclass
class NseRssSource:
    client: PoliteClient
    registry: CompanyRegistry
    url: str
    xbrl_parser: XbrlParser | None = None
    # XBRL is fetched only for kinds where its call date / transcript link is worth a request.
    xbrl_kinds: frozenset[FilingKind] = field(
        default_factory=lambda: frozenset({FilingKind.TRANSCRIPT, FilingKind.AUDIO})
    )

    async def poll(self, etag: str | None = None, last_modified: str | None = None) -> RssPoll:
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        resp = await self.client.get(self.url, headers=headers, ok=(200, 304))
        new_etag = resp.headers.get("etag") or etag
        new_modified = resp.headers.get("last-modified") or last_modified
        if resp.status == 304:
            return RssPoll([], new_etag, new_modified, not_modified=True)

        announcements, seen = self.parse_feed(resp.content)
        for ann in announcements:
            if ann.xbrl_url and ann.kind in self.xbrl_kinds:
                await self._enrich_from_xbrl(ann)
        return RssPoll(announcements, new_etag, new_modified, items_seen=seen)

    def parse(self, content: bytes) -> list[Announcement]:
        return self.parse_feed(content)[0]

    def parse_feed(self, content: bytes) -> tuple[list[Announcement], int]:
        """Tracked, concall-related items of the feed, and how many items it had (no network)."""
        root = SafeET.fromstring(content)
        items = root.findall("./channel/item")
        out: list[Announcement] = []
        for item in items:
            title = (item.findtext("title") or "").strip()
            company = self.registry.match_name(title)
            if company is None:
                continue
            link = (item.findtext("link") or "").strip()
            description = (item.findtext("description") or "").strip()
            m = _SUBJECT.search(description)
            subject = m.group(1).strip() if m else ""
            text = clean_nse_text(_SUBJECT.sub("", description))
            filename = urlsplit(link).path.rsplit("/", 1)[-1]
            if not is_concall_related(subject, text, filename):
                continue
            filed_at = parse_nse_datetime(item.findtext("pubDate"))
            if filed_at is None or not link:
                log.warning("Skipping malformed RSS item", extra={"title": title, "link": link})
                continue
            is_xbrl = _is_xbrl_link(link)
            out.append(
                Announcement(
                    exchange=Exchange.NSE,
                    exchange_ref=nse_ref(link),
                    company_name=company.name,
                    headline=text,
                    category=subject,
                    filed_at=filed_at,
                    kind=classify(text, subject, None if is_xbrl else filename),
                    nse_symbol=company.nse_symbol,
                    bse_code=company.bse_code,
                    isin=company.isin,
                    attachment_url=None if is_xbrl else link,
                    xbrl_url=link if is_xbrl else None,
                    raw={"source": "rss", "title": title, "description": description},
                )
            )
        return out, len(items)

    async def _enrich_from_xbrl(self, ann: Announcement) -> None:
        """XBRL states the call date and the transcript link; worth one extra request."""
        assert ann.xbrl_url
        try:
            resp = await self.client.get(ann.xbrl_url)
            facts = (self.xbrl_parser or _default_xbrl_parser())(resp.content)
        except (UpstreamError, ValueError, SyntaxError) as exc:
            # The description already classified it; missing XBRL only loses metadata.
            log.warning("XBRL fetch/parse failed", extra={"url": ann.xbrl_url, "error": str(exc)})
            return
        apply_xbrl(ann, facts)


def apply_xbrl(ann: Announcement, facts: Any) -> None:
    """Copy what the XBRL states onto the announcement; XBRL wins over guesses from text."""
    ann.nse_symbol = getattr(facts, "nse_symbol", None) or ann.nse_symbol
    bse_code = getattr(facts, "bse_code", None)
    if bse_code and str(bse_code).strip("0"):  # unlisted on BSE is filed as "000000"
        ann.bse_code = str(bse_code)
    ann.isin = getattr(facts, "isin", None) or ann.isin
    ann.call_date = getattr(facts, "call_date", None) or ann.call_date
    ann.transcript_link = getattr(facts, "transcript_link", None) or ann.transcript_link
    purpose = getattr(facts, "purpose", None)
    if purpose:
        ann.kind = classify(purpose)
        ann.raw["xbrl_purpose"] = purpose


@dataclass
class NseApiSource:
    client: PoliteClient
    api_base: str

    async def fetch(self, company: CompanyRef, start: date, end: date) -> list[Announcement]:
        resp = await self.client.get(
            f"{self.api_base}/corporate-announcements",
            params={
                "index": "equities",
                "symbol": company.nse_symbol,
                "from_date": start.strftime("%d-%m-%Y"),
                "to_date": end.strftime("%d-%m-%Y"),
            },
            headers={"Accept": "application/json"},
        )
        try:
            rows = resp.json()
        except ValueError as exc:
            raise UpstreamError("NSE", f"non-JSON response for {company.nse_symbol}") from exc
        if not isinstance(rows, list):
            raise UpstreamError("NSE", f"unexpected response shape for {company.nse_symbol}")
        return self.parse(rows, company)

    def parse(self, rows: list[dict[str, Any]], company: CompanyRef) -> list[Announcement]:
        out: list[Announcement] = []
        for row in rows:
            category = (row.get("desc") or "").strip()
            text = clean_nse_text(row.get("attchmntText"))
            url = (row.get("attchmntFile") or "").strip() or None
            filename = urlsplit(url).path.rsplit("/", 1)[-1] if url else None
            if not is_concall_related(category, text, filename):
                continue
            filed_at = parse_nse_datetime(row.get("an_dt") or row.get("exchdisstime"))
            ref = nse_ref(url) if url else str(row.get("seq_id") or "")
            if filed_at is None or not ref:
                log.warning("Skipping malformed NSE row", extra={"symbol": company.nse_symbol})
                continue
            out.append(
                Announcement(
                    exchange=Exchange.NSE,
                    exchange_ref=ref,
                    company_name=row.get("sm_name") or company.name,
                    headline=text,
                    category=category,
                    filed_at=filed_at,
                    kind=classify(text, category, filename),
                    nse_symbol=row.get("symbol") or company.nse_symbol,
                    bse_code=company.bse_code,
                    isin=row.get("sm_isin") or company.isin,
                    attachment_url=url,
                    raw={"source": "api", **row},
                )
            )
        return out
