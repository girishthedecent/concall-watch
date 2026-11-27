"""BSE announcements API (per scrip code, date range).

BSE's CDN rejects non-browser TLS handshakes with 403 whatever the headers, so this source is
built on `BrowserTlsTransport` (see `ingest.factory`). The API pages its results; we follow
pages until the stated total, a short page, or a hard cap.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from concall.core.errors import UpstreamError
from concall.core.http import PoliteClient
from concall.domain.models import Announcement, Exchange
from concall.domain.periods import IST
from concall.ingest.classifier import classify, is_concall_related
from concall.ingest.companies import CompanyRef

log = logging.getLogger(__name__)

BSE_HEADERS = {
    "Referer": "https://www.bseindia.com/",
    "Origin": "https://www.bseindia.com",
    "Accept": "application/json, text/plain, */*",
}


def parse_bse_datetime(value: str | None) -> datetime | None:
    """BSE prints IST wall time as '2026-10-23T22:50:38.977' (fraction optional)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.strip()).replace(tzinfo=IST)
    except ValueError:
        return None


def _total_rows(payload: dict[str, Any]) -> int | None:
    # The total sits in a second table, e.g. {"Table1": [{"ROWCNT": 21}]}.
    for key, value in payload.items():
        if key == "Table" or not isinstance(value, list) or not value:
            continue
        first = value[0]
        if isinstance(first, dict):
            for k, v in first.items():
                if k.upper() in {"ROWCNT", "ROWCOUNT", "TOTALROWS", "TOTAL"} and str(v).isdigit():
                    return int(v)
    return None


@dataclass
class BseSource:
    client: PoliteClient
    api_base: str
    attachment_base: str
    max_pages: int = 10

    async def fetch(self, company: CompanyRef, start: date, end: date) -> list[Announcement]:
        if not company.bse_code:
            return []
        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        first_page_size = 0
        for page in range(1, self.max_pages + 1):
            payload = await self._page(company.bse_code, start, end, page)
            batch = payload.get("Table") or []
            # An empty page ends it; so does a page we've already seen (paging ignored).
            if not batch or str(batch[0].get("NEWSID")) in seen_ids:
                break
            rows.extend(batch)
            seen_ids.update(str(r.get("NEWSID")) for r in batch)
            if page == 1:
                first_page_size = len(batch)
            total = _total_rows(payload)
            if total is not None:
                if len(rows) >= total:
                    break
            elif len(batch) < first_page_size:
                break
        else:
            log.warning("BSE paging cap reached", extra={"scrip": company.bse_code})
        return self.parse(rows, company)

    async def _page(self, scrip: str, start: date, end: date, page: int) -> dict[str, Any]:
        resp = await self.client.get(
            f"{self.api_base}/AnnSubCategoryGetData/w",
            params={
                "pageno": page,
                "strCat": -1,
                "strPrevDate": start.strftime("%Y%m%d"),
                "strScrip": scrip,
                "strSearch": "P",
                "strToDate": end.strftime("%Y%m%d"),
                "strType": "C",
                "subcategory": -1,
            },
            headers=BSE_HEADERS,
        )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise UpstreamError("BSE", f"non-JSON response for scrip {scrip}") from exc
        if not isinstance(payload, dict):
            raise UpstreamError("BSE", f"unexpected response shape for scrip {scrip}")
        return payload

    def parse(self, rows: list[dict[str, Any]], company: CompanyRef) -> list[Announcement]:
        out: list[Announcement] = []
        seen: set[str] = set()
        for row in rows:
            headline = (row.get("HEADLINE") or row.get("NEWSSUB") or "").strip()
            subject = (row.get("NEWSSUB") or "").strip()
            category = " / ".join(
                p
                for p in (
                    (row.get("CATEGORYNAME") or "").strip(),
                    (row.get("SUBCATNAME") or "").strip(),
                )
                if p
            )
            if not is_concall_related(headline, subject, row.get("SUBCATNAME")):
                continue
            ref = str(row.get("NEWSID") or "").strip()
            filed_at = parse_bse_datetime(
                row.get("NEWS_DT") or row.get("DissemDT") or row.get("DT_TM")
            )
            if not ref or filed_at is None or ref in seen:
                continue
            seen.add(ref)
            attachment = (row.get("ATTACHMENTNAME") or "").strip()
            out.append(
                Announcement(
                    exchange=Exchange.BSE,
                    exchange_ref=ref,
                    company_name=(row.get("SLONGNAME") or company.name).strip(),
                    headline=headline,
                    category=category,
                    filed_at=filed_at,
                    # The headline is the precise part; NEWSSUB says "Outcome"/"Intimation" for
                    # transcripts and schedules alike, so it only breaks ties.
                    kind=classify(headline, subject),
                    nse_symbol=company.nse_symbol,
                    bse_code=str(row.get("SCRIP_CD") or company.bse_code),
                    isin=company.isin,
                    attachment_url=self.attachment_base + attachment if attachment else None,
                    raw={"source": "bse_api", **row},
                )
            )
        return out
