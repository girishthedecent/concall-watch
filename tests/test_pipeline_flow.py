"""End-to-end through the pipeline with fake exchange downloads and the scripted LLM:
record -> process (download, dedup, extract) -> summarize -> REST + WebSocket."""

from __future__ import annotations

import hashlib
import textwrap
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from concall.api.app import create_app
from concall.core.config import Settings
from concall.domain.models import Announcement, CallStatus, Exchange, FilingKind
from concall.domain.periods import IST
from concall.pipeline.runtime import Runtime
from concall.pipeline.worker import Worker
from concall.summarize.llm import build_llm_client
from concall.summarize.llm.mock import MockProvider

ROOT = Path(__file__).resolve().parents[1]

SPEECH = (
    "Thank you and good evening everyone. Our deposits grew by 18.8 percent year on year this quarter, "
    "which reflects the strength of our branch franchise across the country. Net interest margin was "
    "steady and we remain confident about the trajectory of loan growth in the coming quarters. "
)


def make_transcript_pdf(path: Path) -> None:
    lines = [
        "Example Bank Limited",
        "Q2 FY27 Earnings Conference Call",
        "October 17, 2026",
        "",
        "Moderator: Ladies and gentlemen, good day and welcome to the Example Bank earnings conference "
        "call for the quarter ended September 30, 2026. I now hand the conference over to Mr. Ravi Kumar, "
        "Chief Financial Officer. Thank you and over to you, sir.",
    ]
    for i in range(14):
        lines.append(f"Ravi Kumar: {SPEECH * 2} Point {i}.")
    lines.append(
        "Moderator: We will now begin the question-and-answer session. The first question is "
        "from the line of Asha Mehta from Alpha Securities. Please go ahead."
    )
    for i in range(6):
        lines.append(
            f"Asha Mehta: Could you explain what drove deposit growth this quarter and whether it "
            f"is sustainable over the next year? Question {i}."
        )
        lines.append(f"Ravi Kumar: {SPEECH} Answer {i}.")
    doc = pymupdf.open()
    page, y = doc.new_page(), 60
    for paragraph in lines:
        for row in [*textwrap.wrap(paragraph, 95), ""]:
            if y > 780:
                page, y = doc.new_page(), 60
            page.insert_text((50, y), row, fontsize=9)
            y += 13
    doc.save(path)


@dataclass(frozen=True)
class FakeFile:
    url: str
    final_url: str
    sha256: str
    path: Path
    size: int
    content_type: str


class FakeDownloader:
    """Serves the same transcript PDF for any URL (as NSE and BSE would for one call)."""

    def __init__(self, pdf: Path) -> None:
        self.pdf = pdf
        self.fetched: list[str] = []

    async def fetch(self, url: str) -> FakeFile:
        self.fetched.append(url)
        data = self.pdf.read_bytes()
        return FakeFile(
            url, url, hashlib.sha256(data).hexdigest(), self.pdf, len(data), "application/pdf"
        )


def ann(exchange: Exchange, ref: str, kind: FilingKind, url: str | None, when: str) -> Announcement:
    return Announcement(
        exchange=exchange,
        exchange_ref=ref,
        company_name="HDFC Bank Limited",
        headline=f"{kind.value} of earnings call",
        category="Analysts/Institutional Investor Meet",
        filed_at=datetime.fromisoformat(when).replace(tzinfo=IST),
        kind=kind,
        nse_symbol="HDFCBANK" if exchange is Exchange.NSE else None,
        bse_code="500180" if exchange is Exchange.BSE else None,
        attachment_url=url,
    )


@pytest.fixture
def runtime(tmp_path: Path) -> Runtime:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        companies_file=ROOT / "companies.yaml",
        llm_mock=True,
        bse_enabled=False,
        gemini_api_keys=[],
        llm_models=["mock"],
    )
    rt = Runtime(settings, llm=build_llm_client(settings, MockProvider()))
    pdf = tmp_path / "transcript.pdf"
    make_transcript_pdf(pdf)
    rt.service.downloader = FakeDownloader(pdf)  # type: ignore[assignment]
    return rt


async def drain(rt: Runtime) -> None:
    worker = Worker("test", rt.queue, rt.service)
    while (job := await rt.queue.claim()) is not None:
        await worker.handle(job)


async def test_audio_then_transcript_on_both_exchanges(runtime: Runtime) -> None:
    rt = runtime
    await rt.prepare()
    try:
        # The audio recording comes first: the call exists but has no transcript yet.
        await rt.service.record(
            [ann(Exchange.NSE, "a1", FilingKind.AUDIO, "https://x/audio.pdf", "2026-10-17T22:09")]
        )
        async with rt.db.session() as s:
            from sqlalchemy import select

            from concall.db.models import Call, Filing

            calls = list(await s.scalars(select(Call)))
        assert [c.status for c in calls] == [CallStatus.AWAITING_TRANSCRIPT]

        # Then the same transcript on NSE and on BSE.
        await rt.service.record(
            [
                ann(
                    Exchange.NSE,
                    "t1",
                    FilingKind.TRANSCRIPT,
                    "https://nse/t.pdf",
                    "2026-10-23T22:50",
                ),
                ann(
                    Exchange.BSE,
                    "t2",
                    FilingKind.TRANSCRIPT,
                    "https://bse/t.pdf",
                    "2026-10-23T22:51",
                ),
            ]
        )
        # Recording the same filings again changes nothing.
        again = await rt.service.record(
            [
                ann(
                    Exchange.NSE,
                    "t1",
                    FilingKind.TRANSCRIPT,
                    "https://nse/t.pdf",
                    "2026-10-23T22:50",
                )
            ]
        )
        assert again.new == 0
        await drain(rt)

        async with rt.db.session() as s:
            calls = list(await s.scalars(select(Call)))
            filings = {f.exchange_ref: f for f in await s.scalars(select(Filing))}
        assert len(calls) == 1, "audio, NSE and BSE filings are one call"
        call = calls[0]
        assert call.status is CallStatus.READY
        assert call.quarter == "Q2 FY27"
        assert {filings["t1"].outcome, filings["t2"].outcome} == {"linked", "duplicate"}
        summary = call.summary
        assert summary and summary["tldr"] and summary["nse_symbol"] == "HDFCBANK"
        # Every published point is backed by a verbatim quote from the transcript.
        text = call.transcript_text or ""
        for point in summary["tldr"] + summary["management_commentary"]:
            for ev in point["evidence"]:
                assert " ".join(ev["quote"].split()) in " ".join(text.split())
        assert call.summary_md and "## TL;DR" in call.summary_md

        types = [e.type for e in await rt.bus.history()]
        assert types[0] == "call.awaiting_transcript" or "call.awaiting_transcript" in types
        assert types[-1] == "summary.ready"
    finally:
        await rt.stop()


def test_api_and_websocket(runtime: Runtime) -> None:
    app = create_app(runtime.settings, runtime=runtime, run_pipeline=False)
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["success"] is True
        companies = client.get("/api/v1/companies").json()["data"]
        assert {c["nse_symbol"] for c in companies} >= {"HDFCBANK", "TCS", "SUNPHARMA"}

        with client.websocket_connect("/ws?since=0") as ws:
            assert ws.receive_json()["type"] == "hello"
            client.portal.call(
                runtime.service.record,
                [  # type: ignore[union-attr]
                    ann(
                        Exchange.NSE,
                        "t9",
                        FilingKind.TRANSCRIPT,
                        "https://nse/t.pdf",
                        "2026-10-23T22:50",
                    )
                ],
            )
            client.portal.call(drain, runtime)  # type: ignore[union-attr]
            seen = []
            for _ in range(10):  # bounded: a missing event fails instead of hanging
                seen.append(ws.receive_json())
                if seen[-1]["type"] in ("summary.ready", "call.failed"):
                    break
            assert seen[-1]["type"] == "summary.ready", seen
            assert seen[0]["type"] == "filing.detected"
            ready = seen[-1]["data"]
            assert ready["nse_symbol"] == "HDFCBANK" and ready["summary"]["tldr"]

        call_id = seen[-1]["call_id"]
        detail = client.get(f"/api/v1/calls/{call_id}").json()["data"]
        assert detail["status"] == "ready" and detail["filings"][0]["exchange"] == "NSE"
        assert client.get(f"/api/v1/calls/{call_id}/summary.md").text.startswith("# HDFC Bank")
        assert (
            client.get(f"/api/v1/calls/{call_id}/summary.json").json()["company"]
            == "HDFC Bank Limited"
        )

        missing = client.get("/api/v1/calls/999")
        assert missing.status_code == 404
        body = missing.json()
        assert body["success"] is False and body["code"] == "NOT_FOUND" and body["correlation_id"]

        # A late subscriber replays everything it missed.
        with client.websocket_connect("/ws?since=0") as ws:
            replay = [ws.receive_json() for _ in range(3)]
            assert replay[0]["type"] == "filing.detected"


async def test_job_attempts_count_from_one_and_park_after_max(runtime: Runtime) -> None:
    rt = runtime
    await rt.prepare()
    try:
        async with rt.db.session() as s:
            await rt.queue.enqueue(s, "process_filing", 42)
        rt.queue.max_attempts = 2
        first = await rt.queue.claim()
        assert first is not None and first.attempts == 1
        assert await rt.queue.claim() is None  # nobody else can take it while it runs
        assert await rt.queue.fail(first, "boom", retryable=True) is True
        async with rt.db.session() as s:
            from sqlalchemy import update

            from concall.db.models import Job

            await s.execute(update(Job).values(run_after=datetime(2000, 1, 1, tzinfo=IST)))
        second = await rt.queue.claim()
        assert second is not None and second.attempts == 2
        assert await rt.queue.fail(second, "boom", retryable=True) is False  # parked as dead
        assert (await rt.queue.counts()).get("dead") == 1
    finally:
        await rt.stop()


async def test_cover_letter_on_both_exchanges_is_one_link_only_call(
    runtime: Runtime, tmp_path: Path
) -> None:
    pdf = tmp_path / "letter.pdf"
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text(
        (50, 80),
        "Dear Sir, the transcript of the earnings call is available on our website.",
        fontsize=9,
    )
    page.insert_link(
        {
            "kind": pymupdf.LINK_URI,
            "from": pymupdf.Rect(50, 70, 400, 90),
            "uri": "https://example.com/investors/calls",
        }
    )
    doc.save(pdf)
    runtime.service.downloader = FakeDownloader(pdf)  # type: ignore[assignment]
    await runtime.prepare()
    try:
        await runtime.service.record(
            [
                ann(
                    Exchange.NSE, "n1", FilingKind.TRANSCRIPT, "https://x/a.pdf", "2026-10-20T10:00"
                ),
                ann(
                    Exchange.BSE, "b1", FilingKind.TRANSCRIPT, "https://y/a.pdf", "2026-10-20T10:05"
                ),
            ]
        )
        await drain(runtime)
        from sqlalchemy import select

        from concall.db.models import Call

        async with runtime.db.session() as s:
            calls = list(await s.scalars(select(Call)))
        assert [(c.status, c.link_only_url) for c in calls] == [
            (CallStatus.LINK_ONLY, "https://example.com/investors/calls")
        ]
        link_events = [e for e in await runtime.bus.history() if e.type == "call.link_only"]
        assert len(link_events) == 1
    finally:
        await runtime.stop()


async def test_a_stale_worker_cannot_overwrite_the_new_owner(runtime: Runtime) -> None:
    rt = runtime
    await rt.prepare()
    try:
        async with rt.db.session() as s:
            await rt.queue.enqueue(s, "summarize_call", 7)
        first = await rt.queue.claim()
        assert first is not None
        # The first worker stalls past the stale cutoff; a second worker re-claims the job.
        rt.queue.stale_after = 0
        second = await rt.queue.claim()
        assert second is not None and second.attempts == first.attempts + 1
        assert await rt.queue.complete(second) is True
        # The first worker finally fails: it no longer owns the job, so nothing changes.
        assert await rt.queue.fail(first, "late failure", retryable=False) is None
        assert (await rt.queue.counts()) == {"done": 1}
    finally:
        await rt.stop()


async def test_second_process_on_the_same_data_is_refused(runtime: Runtime) -> None:
    from concall.pipeline.runtime import QueueBusyError

    await runtime.prepare()
    other = Runtime(runtime.settings, llm=runtime.llm)
    try:
        with pytest.raises(QueueBusyError):
            await other.prepare()
    finally:
        await other.stop()
        await runtime.stop()


async def test_a_job_interrupted_every_time_is_parked(runtime: Runtime) -> None:
    rt = runtime
    await rt.prepare()
    try:
        async with rt.db.session() as s:
            await rt.queue.enqueue(s, "summarize_call", 7)
        rt.queue.max_attempts = 1
        rt.queue.stale_after = 0
        assert await rt.queue.claim() is not None  # this worker "crashes" and never reports
        second = await rt.queue.claim()
        assert second is not None and second.attempts == 2
        await Worker("test", rt.queue, rt.service).handle(second)
        assert (await rt.queue.counts()) == {"dead": 1}
    finally:
        await rt.stop()


async def test_a_failed_job_never_downgrades_a_ready_call(runtime: Runtime) -> None:
    rt = runtime
    await rt.prepare()
    try:
        await rt.service.record(
            [
                ann(
                    Exchange.NSE,
                    "t1",
                    FilingKind.TRANSCRIPT,
                    "https://nse/t.pdf",
                    "2026-10-23T22:50",
                )
            ]
        )
        await drain(rt)
        from sqlalchemy import select

        from concall.db.models import Call

        async with rt.db.session() as s:
            call = (await s.scalars(select(Call))).one()
        assert call.status is CallStatus.READY
        await rt.service.mark_failed("summarize_call", call.id, "late bookkeeping error")
        async with rt.db.session() as s:
            call = (await s.scalars(select(Call))).one()
        assert call.status is CallStatus.READY and call.summary
    finally:
        await rt.stop()
