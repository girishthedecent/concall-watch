"""Companies and calls: browse what's been processed, read summaries, trigger backfills."""

from __future__ import annotations

import re
from typing import Annotated

from fastapi import APIRouter, Path, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from concall.api.deps import RuntimeDep
from concall.api.schemas import (
    BackfillIn,
    CallBrief,
    CallDetail,
    CompanyOut,
    Envelope,
    FilingOut,
    ok,
)
from concall.core.errors import BadRequestError, NotFoundError
from concall.db.models import Call, Company
from concall.domain.models import CallStatus
from concall.domain.periods import now_ist, reported_quarter
from concall.pipeline import jobs, store

router = APIRouter(prefix="/api/v1", tags=["calls"])

# Bounded so a huge id is a 404, not an integer overflow in the database driver.
CallId = Annotated[int, Path(ge=1, le=2**63 - 1)]
_QUARTER = re.compile(r"Q([1-4]) FY(\d{2})")


def _period(call: Call) -> tuple[int, int, int]:
    """Sort key for "latest call": fiscal year, quarter, then id."""
    quarter = call.quarter or (reported_quarter(call.call_date) if call.call_date else "")
    m = _QUARTER.fullmatch(quarter)
    return (int(m.group(2)), int(m.group(1)), call.id) if m else (0, 0, call.id)


@router.get("/companies", response_model=Envelope[list[CompanyOut]])
async def list_companies(rt: RuntimeDep) -> Envelope[list[CompanyOut]]:
    async with rt.db.session() as session:
        companies = list(
            await session.scalars(select(Company).order_by(Company.sector, Company.name))
        )
        calls = list(await session.scalars(select(Call)))
    # The newest quarter wins, even when its call has no date yet (awaiting, link-only).
    latest: dict[int, Call] = {}
    for call in calls:
        best = latest.get(call.company_id)
        if best is None or _period(call) > _period(best):
            latest[call.company_id] = call
    return ok(
        [
            CompanyOut(
                nse_symbol=c.nse_symbol,
                bse_code=c.bse_code,
                name=c.name,
                sector=c.sector,
                latest=CallBrief.of(latest[c.id], c) if c.id in latest else None,
            )
            for c in companies
        ]
    )


@router.get("/calls", response_model=Envelope[list[CallBrief]])
async def list_calls(
    rt: RuntimeDep,
    symbol: str | None = None,
    status: Annotated[CallStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Envelope[list[CallBrief]]:
    query = select(Call).options(selectinload(Call.company)).join(Company)
    if symbol:
        query = query.where(Company.nse_symbol == symbol.upper())
    if status:
        query = query.where(Call.status == status)
    query = query.order_by(Call.updated_at.desc()).limit(limit)
    async with rt.db.session() as session:
        calls = list(await session.scalars(query))
    return ok([CallBrief.of(c, c.company) for c in calls])


async def _call(rt: RuntimeDep, call_id: CallId) -> Call:
    async with rt.db.session() as session:
        call = await store.get_call(session, call_id)
    if call is None:
        raise NotFoundError(f"call {call_id} not found")
    return call


@router.get("/calls/{call_id}", response_model=Envelope[CallDetail])
async def get_call(rt: RuntimeDep, call_id: CallId) -> Envelope[CallDetail]:
    call = await _call(rt, call_id)
    brief = CallBrief.of(call, call.company)
    return ok(
        CallDetail(
            **brief.model_dump(),
            transcript_url=call.transcript_url,
            page_count=call.page_count,
            word_count=call.word_count,
            filings=[FilingOut.of(f) for f in sorted(call.filings, key=lambda f: f.filed_at)],
            summary=call.summary,
        )
    )


@router.get("/calls/{call_id}/summary.json", response_class=JSONResponse)
async def summary_json(rt: RuntimeDep, call_id: CallId) -> JSONResponse:
    """The summary document itself (no envelope), for downstream services and downloads."""
    call = await _call(rt, call_id)
    if not call.summary:
        raise NotFoundError("summary not ready")
    return JSONResponse(call.summary)


@router.get("/calls/{call_id}/summary.md", response_class=PlainTextResponse)
async def summary_markdown(rt: RuntimeDep, call_id: CallId) -> PlainTextResponse:
    call = await _call(rt, call_id)
    if not call.summary_md:
        raise NotFoundError("summary not ready")
    return PlainTextResponse(call.summary_md, media_type="text/markdown; charset=utf-8")


@router.get("/calls/{call_id}/transcript.txt", response_class=PlainTextResponse)
async def transcript_text(rt: RuntimeDep, call_id: CallId) -> PlainTextResponse:
    call = await _call(rt, call_id)
    if not call.transcript_text:
        raise NotFoundError("no transcript stored for this call")
    return PlainTextResponse(call.transcript_text)


@router.post(
    "/calls/{call_id}/resummarize", status_code=202, response_model=Envelope[dict[str, int]]
)
async def resummarize(rt: RuntimeDep, call_id: CallId) -> Envelope[dict[str, int]]:
    async with rt.db.session() as session:
        call = await store.get_call(session, call_id)
        if call is None:
            raise NotFoundError(f"call {call_id} not found")
        if call.transcript_sha256 is None:
            raise BadRequestError("this call has no transcript to summarise")
        call.summary, call.summary_md, call.status = None, None, CallStatus.QUEUED
        await rt.queue.enqueue(session, jobs.SUMMARIZE_CALL, call.id)
    return ok({"call_id": call_id})


@router.post("/companies/{symbol}/backfill", response_model=Envelope[dict[str, int]])
async def backfill(rt: RuntimeDep, symbol: str, body: BackfillIn) -> Envelope[dict[str, int]]:
    """Pull a company's concall filings for a past window; new transcripts get queued."""
    end = body.end or now_ist().date()
    if body.start > end or (end - body.start).days > 400:
        raise BadRequestError("window must be 1-400 days with start before end")
    try:
        result = await rt.watcher.backfill(symbol.upper(), body.start, end)
    except KeyError as exc:
        raise NotFoundError(f"{symbol} is not a tracked company") from exc
    return ok(result)


__all__ = ["FilingOut", "router"]
