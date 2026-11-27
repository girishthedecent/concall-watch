"""Pipeline orchestration: what happens to a filing between "seen" and "summary streamed".

  record()          new announcements -> filings rows; transcripts get a process job, audio-only
                    filings open an "awaiting transcript" call
  process_filing()  download -> dedup by file hash -> extract -> follow cover-letter links ->
                    match/create the call -> queue the summary
  summarize_call()  re-read the stored PDF -> map/ground/reduce -> store -> publish summary.ready

Every step is idempotent, so a job that crashes halfway can simply run again.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlsplit

from concall.core.errors import PipelineError, UpstreamError
from concall.db.models import Call, Company, Event, Filing
from concall.db.session import Database
from concall.domain.models import Announcement, CallStatus, Exchange, FilingKind, Transcript
from concall.domain.periods import IST, reported_quarter
from concall.extract.pdf import extract_pdf
from concall.ingest.downloader import DownloadedFile, Downloader
from concall.pipeline import events, jobs, store
from concall.pipeline.events import EventBus
from concall.pipeline.jobs import JobQueue
from concall.summarize.schema import SourceRef
from concall.summarize.summarizer import CallMeta, Summarizer

log = logging.getLogger(__name__)

# An XBRL-only filing usually has a PDF twin filed minutes earlier or later. Processing it a bit
# later lets the PDF win, so the XBRL's call date can mark it a duplicate without a download.
XBRL_ONLY_DELAY_S = 600


@dataclass(slots=True)
class RecordResult:
    new: int = 0
    transcripts: int = 0
    skipped_unknown_company: int = 0


def _call_status_event(status: CallStatus) -> str:
    return {
        CallStatus.READY: events.SUMMARY_READY,
        CallStatus.LINK_ONLY: events.CALL_LINK_ONLY,
        CallStatus.FAILED: events.CALL_FAILED,
        CallStatus.AWAITING_TRANSCRIPT: events.CALL_AWAITING_TRANSCRIPT,
    }.get(status, events.CALL_PROCESSING)


def _call_brief(call: Call, company: Company) -> dict[str, object]:
    return {
        "call_id": call.id,
        "company": company.name,
        "nse_symbol": company.nse_symbol,
        "bse_code": company.bse_code,
        "quarter": call.quarter,
        "call_date": call.call_date.isoformat() if call.call_date else None,
        "status": call.status.value,
    }


def _transcript_candidates(transcript: Transcript, filing: Filing) -> list[str]:
    """Links a cover letter points at, best first: PDFs that look like transcripts."""
    links = [*transcript.links, *([filing.transcript_link] if filing.transcript_link else [])]
    seen: list[str] = []
    for link in links:
        if not link or not link.startswith(("http://", "https://")) or link in seen:
            continue
        path = urlsplit(link).path.lower()
        if path in ("", "/") or "mailto:" in link:
            continue  # a bare homepage is never the transcript
        seen.append(link)

    def rank(url: str) -> tuple[int, int]:
        path = urlsplit(url).path.lower()
        return (
            0 if path.endswith(".pdf") else 1,
            0 if re.search(r"transcript|concall|earning", path) else 1,
        )

    return sorted(seen, key=rank)


class PipelineService:
    def __init__(
        self,
        db: Database,
        queue: JobQueue,
        bus: EventBus,
        downloader: Downloader,
        summarizer: Summarizer,
    ) -> None:
        self.db = db
        self.queue = queue
        self.bus = bus
        self.downloader = downloader
        self.summarizer = summarizer
        self._locks: dict[int, asyncio.Lock] = {}
        # The RSS poller, the API reconciler and a backfill can see the same filing at once.
        # Recording one batch at a time keeps "exists? then insert" from racing.
        self._record_lock = asyncio.Lock()

    async def record(self, announcements: list[Announcement]) -> RecordResult:
        result = RecordResult()
        staged: list[Event] = []
        audio: list[int] = []
        async with self._record_lock, self.db.session() as session:
            for ann in announcements:
                if await store.filing_exists(session, ann):
                    continue
                company = await store.find_company(session, ann)
                if company is None:
                    result.skipped_unknown_company += 1
                    continue
                filing = store.new_filing(ann, company)
                session.add(filing)
                await session.flush()
                result.new += 1

                if ann.kind is FilingKind.TRANSCRIPT:
                    result.transcripts += 1
                    delay = XBRL_ONLY_DELAY_S if not ann.attachment_url else 0
                    await self.queue.enqueue(session, jobs.PROCESS_FILING, filing.id, delay_s=delay)
                elif ann.kind is FilingKind.AUDIO:
                    audio.append(filing.id)

                if ann.kind in (FilingKind.TRANSCRIPT, FilingKind.AUDIO):
                    payload: dict[str, object] = {
                        "filing_id": filing.id,
                        "exchange": ann.exchange.value,
                        "kind": ann.kind.value,
                        "company": company.name,
                        "nse_symbol": company.nse_symbol,
                        "headline": ann.headline,
                        "filed_at": ann.filed_at.isoformat(),
                        "url": ann.attachment_url or ann.xbrl_url,
                    }
                    staged.append(self.bus.add(session, events.FILING_DETECTED, payload))
        self.bus.deliver(*staged)
        for filing_id in audio:
            await self._open_awaiting_call(filing_id)
        if result.new:
            log.info(
                "Recorded filings", extra={"new": result.new, "transcripts": result.transcripts}
            )
        return result

    async def _open_awaiting_call(self, filing_id: int) -> None:
        """An audio recording means the call happened; open a call that waits for its transcript."""
        company_id = await self._company_of(filing_id)
        # Under the company lock, like transcript matching, so the two never both create a call.
        async with self._company_lock(company_id), self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            assert filing is not None
            company = filing.company
            day = filing.call_date or filing.filed_at.astimezone(IST).date()
            quarter = reported_quarter(day)
            existing = None
            if filing.call_date:
                existing = await store.call_by_date(session, company.id, filing.call_date)
            # A transcript for this quarter may already be in (filings can arrive out of order).
            existing = (
                existing
                or await store.open_call_in_quarter(session, company.id, quarter)
                or await store.transcript_call_in_quarter(session, company.id, quarter)
            )
            if existing is not None:
                filing.call_id, filing.outcome = existing.id, "linked"
                return
            call = Call(
                company_id=company.id,
                status=CallStatus.AWAITING_TRANSCRIPT,
                quarter=quarter,
                call_date=filing.call_date,
            )
            session.add(call)
            await session.flush()
            filing.call_id, filing.outcome = call.id, "linked"
            event = self.bus.add(
                session, events.CALL_AWAITING_TRANSCRIPT, _call_brief(call, company), call.id
            )
        self.bus.deliver(event)

    async def process_filing(self, filing_id: int) -> None:
        async with self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            if filing is None or filing.outcome != "pending":
                return
            company = filing.company
            # XBRL told us the call date: if that call already has a transcript, we're done.
            existing = (
                await store.call_by_date(session, company.id, filing.call_date)
                if filing.call_date
                else None
            )
            if existing is not None and existing.status in store.HAS_TRANSCRIPT:
                filing.call_id, filing.outcome = existing.id, "duplicate"
                log.info(
                    "Duplicate filing (same call date)",
                    extra={"filing": filing_id, "call": existing.id},
                )
                return
            url = filing.attachment_url or filing.transcript_link
            company_id, filed_at = company.id, filing.filed_at
            snapshot = (filing.exchange, filing.transcript_link)
        if not url:
            await self._set_outcome(filing_id, "not_transcript")
            return

        file = await self._download(url)
        async with self.db.session() as session:
            if (twin := await store.call_by_sha(session, file.sha256)) is not None:
                filing = await store.get_filing(session, filing_id)
                assert filing is not None
                filing.call_id, filing.outcome = twin.id, "duplicate"
                log.info(
                    "Duplicate filing (identical file)",
                    extra={"filing": filing_id, "call": twin.id},
                )
                return

        transcript = await asyncio.to_thread(extract_pdf, Path(file.path))
        if not transcript.looks_like_transcript:
            followed, linked, link_only = await self._follow_cover_letter(
                filing_id, transcript, snapshot
            )
            if followed is None or linked is None:
                await self._link_only_or_reject(filing_id, company_id, filed_at, link_only)
                return
            file, transcript = followed, linked

        await self._attach_transcript(filing_id, file, transcript)

    async def _download(self, url: str) -> DownloadedFile:
        file = await self.downloader.fetch(url)
        async with self.db.session() as session:
            await store.record_document(
                session,
                url=url,
                sha256=file.sha256,
                path=str(file.path),
                size=file.size,
                content_type=file.content_type,
            )
        return file

    async def _follow_cover_letter(
        self, filing_id: int, letter: Transcript, snapshot: tuple[Exchange, str | None]
    ) -> tuple[DownloadedFile | None, Transcript | None, str | None]:
        """A one-page letter saying 'the transcript is at <link>': fetch the link if it's a PDF."""
        async with self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            assert filing is not None
            candidates = _transcript_candidates(letter, filing)
        page_link: str | None = None
        for link in candidates[:3]:
            if not urlsplit(link).path.lower().endswith(".pdf"):
                page_link = page_link or link
                continue
            try:
                file = await self._download(link)
            except (UpstreamError, PipelineError) as exc:
                log.warning(
                    "Linked transcript download failed", extra={"url": link, "error": str(exc)}
                )
                continue
            transcript = await asyncio.to_thread(extract_pdf, Path(file.path))
            if transcript.looks_like_transcript:
                log.info(
                    "Followed cover letter to transcript", extra={"filing": filing_id, "url": link}
                )
                return file, transcript, None
        return None, None, page_link or (candidates[0] if candidates else None)

    async def _link_only_or_reject(
        self, filing_id: int, company_id: int, filed_at: datetime, link: str | None
    ) -> None:
        if link is None:
            # Classified as a transcript, but the PDF isn't one and points nowhere.
            await self._set_outcome(filing_id, "not_transcript")
            log.info("Filing is not a transcript", extra={"filing": filing_id})
            return
        quarter = reported_quarter(filed_at.astimezone(IST).date())
        async with self._company_lock(company_id), self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            assert filing is not None
            # The same letter arrives via NSE and BSE: one call per company and quarter.
            if await store.transcript_call_in_quarter(session, company_id, quarter):
                filing.outcome = "duplicate"
                return
            call = await store.open_call_in_quarter(session, company_id, quarter)
            if call is not None and call.status is CallStatus.LINK_ONLY:
                filing.call_id, filing.outcome = call.id, "duplicate"
                return
            if call is None:
                call = Call(company_id=company_id, status=CallStatus.LINK_ONLY, quarter=quarter)
                session.add(call)
            call.status, call.link_only_url = CallStatus.LINK_ONLY, link
            call.call_date = call.call_date or filing.call_date
            await session.flush()
            filing.call_id, filing.outcome = call.id, "linked"
            brief = {**_call_brief(call, filing.company), "link": link}
            event = self.bus.add(session, events.CALL_LINK_ONLY, brief, call.id)
        self.bus.deliver(event)

    async def _attach_transcript(
        self, filing_id: int, file: DownloadedFile, transcript: Transcript
    ) -> None:
        filed_at = await self._filed_at(filing_id)
        company_id = await self._company_of(filing_id)
        # One company's filings are matched to calls one at a time: two workers handling the NSE
        # and BSE copies at once must not both decide "new call".
        async with self._company_lock(company_id), self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            assert filing is not None
            company = filing.company
            call_date: date | None = filing.call_date or transcript.call_date
            quarter = transcript.quarter or reported_quarter(
                call_date or filed_at.astimezone(IST).date()
            )

            # Re-checked here, inside the transaction that may create the call: identical file,
            # same call date, or (date unknown) a transcript already in for this quarter.
            twin = await store.call_by_sha(session, file.sha256)
            if twin is None and call_date:
                twin = await store.call_by_date(session, company.id, call_date)
            if twin is None and not call_date:
                twin = await store.transcript_call_in_quarter(session, company.id, quarter)
            if twin is not None and (
                twin.status in store.HAS_TRANSCRIPT or twin.transcript_sha256 == file.sha256
            ):
                filing.call_id, filing.outcome = twin.id, "duplicate"
                log.info("Duplicate filing", extra={"filing": filing_id, "call": twin.id})
                return
            # A twin that's still waiting, link-only or failed is this call: give it the transcript
            # rather than opening a second call for the same date.
            call = twin or await store.open_call_in_quarter(session, company.id, quarter)
            if call is None:
                call = Call(company_id=company.id, status=CallStatus.QUEUED)
                session.add(call)
            call.status = CallStatus.QUEUED
            call.quarter, call.call_date = quarter, call_date or call.call_date
            call.transcript_sha256, call.transcript_url = file.sha256, file.url
            call.page_count, call.word_count = transcript.page_count, transcript.word_count
            call.ocr_pages, call.transcript_text = transcript.ocr_pages, transcript.text
            call.link_only_url, call.error = None, None
            await session.flush()
            filing.call_id, filing.outcome = call.id, "linked"
            await self.queue.enqueue(session, jobs.SUMMARIZE_CALL, call.id)
            brief = {**_call_brief(call, company), "stage": "queued for summary"}
            event = self.bus.add(session, events.CALL_PROCESSING, brief, call.id)
        self.bus.deliver(event)

    def _company_lock(self, company_id: int) -> asyncio.Lock:
        return self._locks.setdefault(company_id, asyncio.Lock())

    async def _filed_at(self, filing_id: int) -> datetime:
        async with self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            assert filing is not None
            return filing.filed_at

    async def _company_of(self, filing_id: int) -> int:
        async with self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            assert filing is not None
            return filing.company_id

    async def _set_outcome(self, filing_id: int, outcome: str) -> None:
        async with self.db.session() as session:
            filing = await store.get_filing(session, filing_id)
            if filing is not None:
                filing.outcome = outcome

    async def summarize_call(self, call_id: int) -> None:
        async with self.db.session() as session:
            call = await store.get_call(session, call_id)
            if call is None or call.transcript_sha256 is None:
                return
            if call.status is CallStatus.READY and call.summary:
                return
            call.status = CallStatus.SUMMARIZING
            company = call.company
            path = await store.document_path(session, call.transcript_sha256)
            sources = [
                SourceRef(
                    exchange=f.exchange.value,
                    url=f.attachment_url or f.transcript_link or "",
                    filed_at=f.filed_at.astimezone(IST).isoformat(),
                    reference=f.exchange_ref,
                )
                for f in sorted(call.filings, key=lambda f: f.filed_at)
                if f.outcome in ("linked", "duplicate") and f.kind is FilingKind.TRANSCRIPT
            ]
            meta = CallMeta(
                company=company.name,
                nse_symbol=company.nse_symbol,
                scrip_code=company.bse_code,
                isin=company.isin,
                sector=company.sector,
                quarter=call.quarter,
                call_date=call.call_date.isoformat() if call.call_date else None,
                sources=sources,
                transcript_sha256=call.transcript_sha256,
            )
            if path is None:
                raise PipelineError(
                    "transcript file missing from the document store", retryable=False
                )
            brief = {**_call_brief(call, company), "stage": "summarizing"}
            event = self.bus.add(session, events.CALL_PROCESSING, brief, call_id)
        self.bus.deliver(event)

        transcript = await asyncio.to_thread(extract_pdf, Path(path))
        result = await self.summarizer.summarize(transcript, meta)

        async with self.db.session() as session:
            call = await store.get_call(session, call_id)
            assert call is not None
            call.summary = result.summary.model_dump(mode="json")
            call.summary_md = result.markdown
            call.tone_score = float(result.summary.tone.score) if result.summary.tone else None
            call.status, call.error = CallStatus.READY, None
            call.summarized_at = datetime.now(UTC)
            payload = {
                **_call_brief(call, call.company),
                "summary": call.summary,
                "markdown": result.markdown,
            }
            event = self.bus.add(session, events.SUMMARY_READY, payload, call_id)
        self.bus.deliver(event)

    async def mark_failed(self, kind: str, ref_id: int, error: str) -> None:
        """A job gave up: make the failure visible on the call and on the feed."""
        brief: dict[str, object] = {"error": error[:500]}
        call_id: int | None = None
        async with self.db.session() as session:
            call: Call | None = None
            if kind == jobs.SUMMARIZE_CALL:
                call = await store.get_call(session, ref_id)
            elif (filing := await store.get_filing(session, ref_id)) is not None:
                filing.outcome = "failed"
                brief.update(
                    filing_id=ref_id, company=filing.company.name, url=filing.attachment_url
                )
                if filing.call_id:
                    call = await store.get_call(session, filing.call_id)
            # A call that already has its summary stays ready: the job that failed was a
            # duplicate filing, or bookkeeping after the summary was stored.
            if call is not None and call.status is not CallStatus.READY:
                call.status, call.error = CallStatus.FAILED, error[:2000]
                brief.update(_call_brief(call, call.company))
                call_id = call.id
            event = self.bus.add(session, events.CALL_FAILED, brief, call_id)
        self.bus.deliver(event)
