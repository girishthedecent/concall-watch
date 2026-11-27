"""Response shapes. Every JSON response is `{"success": true, "data": ...}` or
`{"success": false, "message", "code", "correlation_id"}`."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel

from concall.db.models import Call, Company, Filing


class Envelope[T](BaseModel):
    success: bool = True
    data: T


def ok[T](data: T) -> Envelope[T]:
    return Envelope(data=data)


class ErrorBody(BaseModel):
    success: bool = False
    message: str
    code: str
    correlation_id: str
    details: Any = None


def _http(url: str | None) -> str | None:
    """Third-party links (XBRL weblinks) are passed on only if they're plain http(s)."""
    return url if url and url.lower().startswith(("http://", "https://")) else None


class CallBrief(BaseModel):
    id: int
    company: str
    nse_symbol: str
    bse_code: str | None
    sector: str | None
    status: str
    quarter: str | None
    call_date: date | None
    tone_score: float | None
    headline: str | None  # first TL;DR point, for lists
    link_only_url: str | None
    error: str | None
    updated_at: datetime
    summarized_at: datetime | None

    @classmethod
    def of(cls, call: Call, company: Company) -> CallBrief:
        tldr = (call.summary or {}).get("tldr") or []
        return cls(
            id=call.id,
            company=company.name,
            nse_symbol=company.nse_symbol,
            bse_code=company.bse_code,
            sector=company.sector,
            status=call.status.value,
            quarter=call.quarter,
            call_date=call.call_date,
            tone_score=call.tone_score,
            headline=tldr[0]["text"] if tldr else None,
            link_only_url=_http(call.link_only_url),
            error=call.error,
            updated_at=call.updated_at,
            summarized_at=call.summarized_at,
        )


class FilingOut(BaseModel):
    id: int
    exchange: str
    kind: str
    headline: str
    category: str
    filed_at: datetime
    url: str | None
    xbrl_url: str | None
    outcome: str

    @classmethod
    def of(cls, f: Filing) -> FilingOut:
        return cls(
            id=f.id,
            exchange=f.exchange.value,
            kind=f.kind.value,
            headline=f.headline,
            category=f.category,
            filed_at=f.filed_at,
            url=_http(f.attachment_url) or _http(f.transcript_link),
            xbrl_url=f.xbrl_url,
            outcome=f.outcome,
        )


class CallDetail(CallBrief):
    transcript_url: str | None
    page_count: int | None
    word_count: int | None
    filings: list[FilingOut]
    summary: dict[str, Any] | None


class CompanyOut(BaseModel):
    nse_symbol: str
    bse_code: str | None
    name: str
    sector: str | None
    latest: CallBrief | None


class BackfillIn(BaseModel):
    start: date
    end: date | None = None
