"""NSE RSS / NSE API / BSE parsing against real (trimmed) exchange responses."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest
from _ingest_fakes import FIXTURES, FakeTransport, client, response

from concall.domain.models import Exchange, FilingKind
from concall.domain.periods import IST
from concall.ingest.bse import BseSource, parse_bse_datetime
from concall.ingest.companies import CompanyRef, CompanyRegistry, normalize_name
from concall.ingest.nse import NseApiSource, NseRssSource, clean_nse_text, parse_nse_datetime

ROOT = Path(__file__).resolve().parents[1]


# registry


def test_ingest_registry_loads_companies_yaml() -> None:
    reg = CompanyRegistry.load(ROOT / "companies.yaml")
    assert len(reg) >= 8
    assert reg.by_symbol("hdfcbank") is reg.by_bse_code("500180") is reg.by_isin("INE040A01018")
    assert reg.by_bse_code(500180) is not None  # BSE returns SCRIP_CD as an int
    mm = reg.by_symbol("M&M")
    assert mm is not None
    assert reg.match_name("Mahindra & Mahindra Limited") is mm
    assert reg.match_name("MAHINDRA AND MAHINDRA LTD") is mm
    assert reg.match_name("Dr. Reddy's Laboratories Limited") is reg.by_symbol("DRREDDY")
    assert reg.match_name("Dr Reddys Laboratories Ltd") is reg.by_symbol("DRREDDY")
    assert reg.match_name("Trent Limited") is None
    assert reg.match_name(None) is None


def test_ingest_normalize_name() -> None:
    assert normalize_name("Sai Silks (Kalamandir) Limited") == "sai silks kalamandir"
    assert normalize_name("Dr. Reddy’s Laboratories Ltd.") == "dr reddys laboratories"


# NSE helpers


def test_ingest_nse_text_and_dates() -> None:
    assert (
        clean_nse_text("HDFC Bank Limited has informed the Exchange about Transcript")
        == "Transcript"
    )
    assert (
        clean_nse_text(
            "Infosys Limited has informed the Exchange regarding 'Earnings Call Transcript'."
        )
        == "Earnings Call Transcript"
    )
    assert clean_nse_text("Plain text") == "Plain text"
    dt = parse_nse_datetime("23-Oct-2026 22:50:22")
    assert dt is not None and dt.tzinfo is IST and (dt.day, dt.hour) == (23, 22)
    assert parse_nse_datetime("garbage") is None
    b = parse_bse_datetime("2026-10-23T22:50:38.977")
    assert b is not None and b.tzinfo is IST and b.minute == 50


# NSE RSS

RSS_COMPANIES = [
    CompanyRef("Greenleaf Envirotech Limited", "GREENLEAF"),
    CompanyRef("Maxposure Limited", "MAXPOSURE"),
    CompanyRef("Trent Limited", "TRENT", bse_code="500251"),
    CompanyRef("Unihealth Hospitals Limited", "UNIHEALTH"),
    CompanyRef("Precision Camshafts Limited", "PRECAM"),
    CompanyRef("Sai Silks (Kalamandir) Limited", "SSKL"),
    CompanyRef("Dixon Technologies (India) Limited", "DIXON"),
]


@dataclass
class FakeXbrl:
    nse_symbol: str | None = "MAXPOSURE"
    bse_code: str | None = "000000"
    isin: str | None = "INE0ECC01022"
    company_name: str | None = "MAXPOSURE LIMITED"
    purpose: str | None = "Transcripts - earnings or quarterly calls"
    call_date: date | None = date(2026, 11, 23)
    report_date: date | None = date(2026, 11, 26)
    transcript_link: str | None = "https://maxposuremedia.com/Transcript-H1-FY27.pdf"


def _rss_source(transport: FakeTransport, parser=None) -> NseRssSource:  # type: ignore[no-untyped-def]
    return NseRssSource(
        client(transport),
        CompanyRegistry(RSS_COMPANIES),
        "https://rss.test/feed.xml",
        xbrl_parser=parser,
    )


def test_ingest_rss_parse_keeps_tracked_concall_items() -> None:
    src = _rss_source(FakeTransport())
    items, seen = src.parse_feed((FIXTURES / "nse_rss.xml").read_bytes())
    assert seen > 40
    kinds = {(a.nse_symbol, a.kind) for a in items}
    assert ("GREENLEAF", FilingKind.TRANSCRIPT) in kinds
    assert (
        "PRECAM",
        FilingKind.TRANSCRIPT,
    ) in kinds  # "Transcript_Audio_Call" is still a transcript
    assert ("UNIHEALTH", FilingKind.AUDIO) in kinds
    assert ("TRENT", FilingKind.SCHEDULE) in kinds
    assert ("SSKL", FilingKind.OTHER) in kinds  # cancellation
    assert ("DIXON", FilingKind.OTHER) in kinds  # meet outcome note
    assert all(a.exchange is Exchange.NSE and a.filed_at.tzinfo is IST for a in items)
    green = next(a for a in items if a.nse_symbol == "GREENLEAF")
    assert green.headline == "Transcript"
    assert green.attachment_url and green.attachment_url.endswith(".pdf")
    assert green.exchange_ref == green.attachment_url.rsplit("/", 1)[-1]
    trent = next(a for a in items if a.nse_symbol == "TRENT")
    assert trent.bse_code == "500251"


async def test_ingest_rss_poll_enriches_xbrl_transcripts() -> None:
    xbrl_requests: list[str] = []

    def reply(url: str, params: object) -> object:
        if url.endswith("feed.xml"):
            return response(200, (FIXTURES / "nse_rss.xml").read_bytes(), {"etag": '"v2"'}, url)
        xbrl_requests.append(url)
        return response(200, (FIXTURES / "xbrl_transcript.xml").read_bytes(), url=url)

    transport = FakeTransport([reply] * 10)
    poll = await _rss_source(transport, parser=lambda _b: FakeXbrl()).poll()
    assert poll.etag == '"v2"' and not poll.not_modified
    xbrl = [a for a in poll.announcements if a.xbrl_url]
    max_x = next(a for a in xbrl if a.nse_symbol == "MAXPOSURE")
    assert max_x.kind is FilingKind.TRANSCRIPT
    assert max_x.call_date == date(2026, 11, 23)
    assert max_x.transcript_link and max_x.transcript_link.startswith("https://maxposuremedia.com/")
    assert max_x.bse_code is None  # "000000" means not listed on BSE
    assert max_x.attachment_url is None
    # Only TRANSCRIPT/AUDIO XBRL is fetched: the SSKL schedule XBRL is not.
    assert len(xbrl_requests) == 1


async def test_ingest_rss_poll_with_real_xbrl_parser() -> None:
    pytest.importorskip("concall.extract.xbrl")

    def reply(url: str, params: object) -> object:
        if url.endswith("feed.xml"):
            return response(200, (FIXTURES / "nse_rss.xml").read_bytes(), url=url)
        return response(200, (FIXTURES / "xbrl_transcript.xml").read_bytes(), url=url)

    poll = await _rss_source(FakeTransport([reply] * 10)).poll()
    max_x = next(a for a in poll.announcements if a.nse_symbol == "MAXPOSURE" and a.xbrl_url)
    assert max_x.kind is FilingKind.TRANSCRIPT
    assert max_x.call_date == date(2026, 11, 23)


async def test_ingest_rss_xbrl_failure_keeps_announcement() -> None:
    def reply(url: str, params: object) -> object:
        if url.endswith("feed.xml"):
            return response(200, (FIXTURES / "nse_rss.xml").read_bytes(), url=url)
        return response(404, b"missing", url=url)

    poll = await _rss_source(FakeTransport([reply] * 10), parser=lambda _b: FakeXbrl()).poll()
    max_x = next(a for a in poll.announcements if a.nse_symbol == "MAXPOSURE" and a.xbrl_url)
    assert max_x.kind is FilingKind.TRANSCRIPT and max_x.call_date is None


async def test_ingest_rss_conditional_get() -> None:
    transport = FakeTransport([response(304, b"")])
    poll = await _rss_source(transport).poll(
        etag='"v1"', last_modified="Thu, 26 Nov 2026 10:00:00 GMT"
    )
    assert poll.not_modified and poll.announcements == [] and poll.etag == '"v1"'
    headers = transport.calls[0][2]
    assert headers["If-None-Match"] == '"v1"' and "If-Modified-Since" in headers


# NSE API


def _api_rows(name: str) -> list[dict[str, object]]:
    return json.loads((FIXTURES / name).read_text())


def _company(symbol: str) -> CompanyRef:
    reg = CompanyRegistry.load(ROOT / "companies.yaml")
    c = reg.by_symbol(symbol)
    assert c is not None
    return c


def test_ingest_nse_api_infosys_transcript_under_updates() -> None:
    anns = NseApiSource(client(FakeTransport()), "https://api.test").parse(
        _api_rows("nse_api_infy.json"), _company("INFY")
    )
    transcripts = [a for a in anns if a.kind is FilingKind.TRANSCRIPT]
    assert len(transcripts) == 1
    t = transcripts[0]
    assert t.category == "Updates"
    assert t.attachment_url and "Earnings_call_transcript" in t.attachment_url
    assert t.exchange_ref == t.attachment_url.rsplit("/", 1)[-1]  # same id the RSS gives
    assert t.isin == "INE009A01021"
    # Board outcome / record date rows are dropped by the concall pre-filter.
    assert all("Record date" not in a.headline for a in anns)


def test_ingest_nse_api_mm_noise() -> None:
    anns = NseApiSource(client(FakeTransport()), "https://api.test").parse(
        _api_rows("nse_api_mm.json"), _company("M&M")
    )
    by_kind: dict[FilingKind, int] = {}
    for a in anns:
        by_kind[a.kind] = by_kind.get(a.kind, 0) + 1
    assert by_kind[FilingKind.TRANSCRIPT] == 1
    assert by_kind[FilingKind.AUDIO] == 1
    assert by_kind[FilingKind.OTHER] >= 5  # "Participation in Investor Meeting" xN
    t = next(a for a in anns if a.kind is FilingKind.TRANSCRIPT)
    assert "Q2F27" in t.headline


@pytest.mark.parametrize(
    ("fixture", "symbol", "transcripts", "audio"),
    [
        ("nse_api_icici.json", "ICICIBANK", 1, 1),
        ("nse_api_tcs.json", "TCS", 1, 1),
        ("nse_api_maruti.json", "MARUTI", 1, 1),
    ],
)
def test_ingest_nse_api_counts(fixture: str, symbol: str, transcripts: int, audio: int) -> None:
    anns = NseApiSource(client(FakeTransport()), "https://api.test").parse(
        _api_rows(fixture), _company(symbol)
    )
    assert sum(a.kind is FilingKind.TRANSCRIPT for a in anns) == transcripts
    assert sum(a.kind is FilingKind.AUDIO for a in anns) == audio


async def test_ingest_nse_api_fetch_params() -> None:
    transport = FakeTransport([response(200, (FIXTURES / "nse_api_mm.json").read_bytes())])
    src = NseApiSource(client(transport), "https://api.test")
    anns = await src.fetch(_company("M&M"), date(2026, 10, 1), date(2026, 11, 26))
    url, params, _ = transport.calls[0]
    assert url == "https://api.test/corporate-announcements"
    assert params == {
        "index": "equities",
        "symbol": "M&M",
        "from_date": "01-10-2026",
        "to_date": "26-11-2026",
    }
    assert anns


# BSE


def _bse_source(transport: FakeTransport) -> BseSource:
    return BseSource(
        client(transport), "https://bse.test/api", "https://bse.test/AttachLive/", max_pages=5
    )


def test_ingest_bse_parse_hdfc_rows() -> None:
    rows = json.loads((FIXTURES / "bse_hdfc_rows.json").read_text())
    anns = _bse_source(FakeTransport()).parse(rows, _company("HDFCBANK"))
    kinds = sorted(a.kind.value for a in anns)
    assert kinds == ["audio", "presentation", "schedule", "transcript"]
    t = next(a for a in anns if a.kind is FilingKind.TRANSCRIPT)
    assert t.exchange is Exchange.BSE
    assert (
        t.attachment_url == "https://bse.test/AttachLive/d7e45614-ae12-4bb9-b92d-623b3a63f166.pdf"
    )
    assert t.exchange_ref == "fd8f06cf-fd65-4a93-944c-e6463ce1eda6"
    assert t.bse_code == "500180" and t.nse_symbol == "HDFCBANK"
    assert t.filed_at.tzinfo is IST and t.filed_at.date() == date(2026, 10, 23)
    assert t.category == "Company Update / Analyst / Investor Meet"


async def test_ingest_bse_fetch_paginates_by_total() -> None:
    rows = json.loads((FIXTURES / "bse_hdfc_rows.json").read_text())
    page1, page2 = rows[:12], rows[12:]
    transport = FakeTransport(
        [
            response(200, json.dumps({"Table": page1, "Table1": [{"ROWCNT": len(rows)}]})),
            response(200, json.dumps({"Table": page2, "Table1": [{"ROWCNT": len(rows)}]})),
        ]
    )
    anns = await _bse_source(transport).fetch(
        _company("HDFCBANK"), date(2026, 10, 15), date(2026, 11, 26)
    )
    assert len(transport.calls) == 2
    assert [c[1]["pageno"] for c in transport.calls if c[1]] == [1, 2]
    params = transport.calls[0][1]
    assert params and params["strScrip"] == "500180" and params["strPrevDate"] == "20261015"
    assert transport.calls[0][2]["Referer"] == "https://www.bseindia.com/"
    assert len(anns) == 4


async def test_ingest_bse_fetch_stops_on_short_or_repeated_page() -> None:
    rows = json.loads((FIXTURES / "bse_hdfc_rows.json").read_text())
    # No total: a full first page asks for page 2; a repeat of page 1 means paging is ignored.
    transport = FakeTransport(
        [
            response(200, json.dumps({"Table": rows})),
            response(200, json.dumps({"Table": rows})),
        ]
    )
    anns = await _bse_source(transport).fetch(
        _company("HDFCBANK"), date(2026, 10, 15), date(2026, 11, 26)
    )
    assert len(transport.calls) == 2 and len(anns) == 4

    transport = FakeTransport(
        [
            response(200, json.dumps({"Table": rows[:10]})),
            response(200, json.dumps({"Table": rows[10:15]})),
        ]
    )
    await _bse_source(transport).fetch(_company("HDFCBANK"), date(2026, 10, 15), date(2026, 11, 26))
    assert len(transport.calls) == 2  # page 2 was short -> stop


async def test_ingest_bse_company_without_code() -> None:
    anns = await _bse_source(FakeTransport()).fetch(
        CompanyRef("X", "X"), date(2026, 1, 1), date(2026, 1, 2)
    )
    assert anns == []
