"""Database reads and writes used by the pipeline. Keeps SQL out of the orchestration code."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from concall.db.models import Call, Company, Document, Filing, SourceState
from concall.domain.models import Announcement, CallStatus

# Calls that already have (or are getting) a transcript: a second filing for them is a duplicate.
HAS_TRANSCRIPT = (
    CallStatus.QUEUED,
    CallStatus.EXTRACTING,
    CallStatus.SUMMARIZING,
    CallStatus.READY,
)


async def upsert_companies(session: AsyncSession, companies: list[dict[str, Any]]) -> None:
    existing = {c.nse_symbol: c for c in await session.scalars(select(Company))}
    for data in companies:
        row = existing.get(data["nse_symbol"])
        if row is None:
            session.add(Company(**data))
        else:
            for key, value in data.items():
                setattr(row, key, value)


async def find_company(session: AsyncSession, ann: Announcement) -> Company | None:
    if ann.nse_symbol:
        row = await session.scalar(select(Company).where(Company.nse_symbol == ann.nse_symbol))
        if row:
            return row
    if ann.bse_code:
        row = await session.scalar(select(Company).where(Company.bse_code == ann.bse_code))
        if row:
            return row
    if ann.isin:
        return await session.scalar(select(Company).where(Company.isin == ann.isin))
    return None


async def filing_exists(session: AsyncSession, ann: Announcement) -> bool:
    found = await session.scalar(
        select(Filing.id).where(
            Filing.exchange == ann.exchange, Filing.exchange_ref == ann.exchange_ref
        )
    )
    return found is not None


def new_filing(ann: Announcement, company: Company) -> Filing:
    return Filing(
        exchange=ann.exchange,
        exchange_ref=ann.exchange_ref,
        company_id=company.id,
        kind=ann.kind,
        headline=ann.headline,
        category=ann.category,
        filed_at=ann.filed_at,
        attachment_url=ann.attachment_url,
        xbrl_url=ann.xbrl_url,
        transcript_link=ann.transcript_link,
        call_date=ann.call_date,
        raw=ann.raw,
    )


async def get_filing(session: AsyncSession, filing_id: int) -> Filing | None:
    return await session.scalar(
        select(Filing).options(selectinload(Filing.company)).where(Filing.id == filing_id)
    )


async def get_call(session: AsyncSession, call_id: int) -> Call | None:
    return await session.scalar(
        select(Call)
        .options(selectinload(Call.company), selectinload(Call.filings))
        .where(Call.id == call_id)
    )


async def call_by_sha(session: AsyncSession, sha256: str) -> Call | None:
    return await session.scalar(select(Call).where(Call.transcript_sha256 == sha256).limit(1))


async def call_by_date(session: AsyncSession, company_id: int, call_date: date) -> Call | None:
    return await session.scalar(
        select(Call)
        .where(Call.company_id == company_id, Call.call_date == call_date)
        .order_by(Call.id)
        .limit(1)
    )


async def open_call_in_quarter(
    session: AsyncSession, company_id: int, quarter: str | None
) -> Call | None:
    """A call for this quarter still without a transcript: audio-only or link-only so far."""
    query = select(Call).where(
        Call.company_id == company_id,
        Call.status.in_((CallStatus.AWAITING_TRANSCRIPT, CallStatus.LINK_ONLY)),
    )
    if quarter:
        query = query.where(Call.quarter == quarter)
    return await session.scalar(query.order_by(Call.id.desc()).limit(1))


async def transcript_call_in_quarter(
    session: AsyncSession, company_id: int, quarter: str
) -> Call | None:
    return await session.scalar(
        select(Call)
        .where(
            Call.company_id == company_id, Call.quarter == quarter, Call.status.in_(HAS_TRANSCRIPT)
        )
        .order_by(Call.id.desc())
        .limit(1)
    )


async def record_document(
    session: AsyncSession, *, url: str, sha256: str, path: str, size: int, content_type: str | None
) -> None:
    row = await session.scalar(select(Document).where(Document.url == url))
    if row is None:
        session.add(
            Document(url=url, sha256=sha256, path=path, size=size, content_type=content_type)
        )
    else:
        row.sha256, row.path, row.size, row.content_type = sha256, path, size, content_type


async def document_path(session: AsyncSession, sha256: str) -> str | None:
    return await session.scalar(select(Document.path).where(Document.sha256 == sha256).limit(1))


async def source_state(session: AsyncSession, name: str) -> SourceState:
    row = await session.get(SourceState, name)
    if row is None:
        row = SourceState(name=name, consecutive_failures=0)
        session.add(row)
    return row
