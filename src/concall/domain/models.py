"""Plain domain types passed between stages. No I/O here.

Stage contracts:
  ingest  -> `Announcement` (one exchange disclosure, already classified with a `FilingKind`)
  extract -> `Transcript`   (clean text split into speaker turns, plus metadata found in it)
  summarize consumes a `Transcript` and returns `summarize.schema.CallSummary`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any


class Exchange(StrEnum):
    NSE = "NSE"
    BSE = "BSE"


class FilingKind(StrEnum):
    TRANSCRIPT = "transcript"  # the call transcript itself (PDF, or XBRL pointing at one)
    AUDIO = "audio"  # recording link: the call happened, transcript not out yet
    SCHEDULE = "schedule"  # intimation of an upcoming call / meet
    PRESENTATION = "presentation"  # investor deck
    OTHER = "other"  # anything else under the concall categories


class CallStatus(StrEnum):
    AWAITING_TRANSCRIPT = "awaiting_transcript"  # only the audio recording is filed so far
    QUEUED = "queued"  # transcript filing found, not processed yet
    EXTRACTING = "extracting"
    SUMMARIZING = "summarizing"
    READY = "ready"
    LINK_ONLY = "link_only"  # the filing only points at a web page we can't read a PDF from
    FAILED = "failed"


class SpeakerRole(StrEnum):
    MODERATOR = "moderator"
    MANAGEMENT = "management"
    ANALYST = "analyst"
    UNKNOWN = "unknown"


class Section(StrEnum):
    PREAMBLE = "preamble"  # participant lists, disclaimers before the call starts
    PREPARED_REMARKS = "prepared_remarks"
    QA = "qa"


@dataclass(slots=True)
class Announcement:
    """One disclosure as an exchange published it, normalised across NSE/BSE/RSS/XBRL."""

    exchange: Exchange
    exchange_ref: str  # stable id on that exchange (seq_id, NEWSID, URL...)
    company_name: str
    headline: str  # the human text that describes the filing
    category: str  # exchange category / subject
    filed_at: datetime  # timezone-aware (IST)
    kind: FilingKind
    nse_symbol: str | None = None
    bse_code: str | None = None
    isin: str | None = None
    attachment_url: str | None = None
    xbrl_url: str | None = None
    call_date: date | None = None  # when the exchange metadata states it (XBRL)
    transcript_link: str | None = None  # XBRL WeblinkOfTranscripts, if any
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Turn:
    speaker: str
    role: SpeakerRole
    text: str
    section: Section
    affiliation: str | None = None  # analyst's firm or management title, when stated
    page: int | None = None  # page the turn starts on (1-based)


@dataclass(slots=True)
class Transcript:
    text: str  # cleaned full text, speaker-labelled ("Name: ..." per turn)
    turns: list[Turn]
    page_count: int
    word_count: int
    ocr_pages: list[int] = field(default_factory=list)
    links: list[str] = field(default_factory=list)  # hyperlinks found in the PDF
    call_date: date | None = None
    quarter: str | None = None  # "Q2 FY27"
    company_hint: str | None = None  # company name as printed in the transcript
    warnings: list[str] = field(default_factory=list)

    @property
    def looks_like_transcript(self) -> bool:
        """A real transcript has a conversation; a cover letter has one block of prose."""
        speakers = {t.speaker for t in self.turns if t.role is not SpeakerRole.UNKNOWN}
        return len(self.turns) >= 6 and len(speakers) >= 2 and self.word_count >= 1500
