"""Call date, reported quarter and company name as printed in the filing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from concall.domain.periods import parse_day, quarter_from_text, reported_quarter

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_DAY = r"(\d{1,2})(?:st|nd|rd|th)?"
_DATE_PATTERNS = [
    # October 17, 2026  /  October 08, 2026,19:00
    re.compile(rf"\b({_MONTH})\.?\s+{_DAY},?\s+(\d{{4}})", re.I),
    # 27th October 2026  /  27 October, 2026
    re.compile(rf"\b{_DAY}\s+(?:of\s+)?({_MONTH})\.?,?\s+(\d{{4}})", re.I),
    # 20/11/2026  /  20-11-2026  /  20.11.2026 (day first, as written in India)
    re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b"),
]
# "call held on Friday, November 20, 2026", "Earnings call conducted on October 23, 2026"
_HELD_ON = re.compile(
    r"\b(?:call|conference|meet(?:ing)?|session)s?\b[^.]{0,80}?\b(?:held|conducted|hosted|scheduled)\s+"
    r"(?:on\s+)?(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day,?\s+)?(?P<rest>.{6,40})",
    re.I,
)
_EVENT_DATE = re.compile(r"event\s+date(?:\s*/\s*time)?\s*:?\s*(?P<rest>.{6,40})", re.I)
# A run of capitalised words (and "&") ending in Limited/Ltd. Lowercase words end a run, so
# "Transcript of the call of HDFC Bank Limited" gives "HDFC Bank Limited".
_COMPANY = re.compile(
    r"((?:(?:[A-Z][\w.'’\-]*|&)\s+){1,8}(?:Limited|Ltd\.?))(?:'s|’s)?(?!\w)", re.UNICODE
)
_TITLE_WORDS = {"transcript", "earnings", "conference", "call", "analyst", "analysts", "investor"}


@dataclass(slots=True)
class CallMetadata:
    call_date: date | None
    quarter: str | None
    company_hint: str | None
    warnings: list[str]


def find_dates(text: str) -> list[tuple[int, date]]:
    """Every date in `text`, as (position, date), in order of appearance."""
    found: list[tuple[int, date]] = []
    for i, rx in enumerate(_DATE_PATTERNS):
        for m in rx.finditer(text):
            if i == 0:
                d = parse_day(m.group(2), m.group(1), m.group(3))
            elif i == 1:
                d = parse_day(m.group(1), m.group(2), m.group(3))
            else:
                try:
                    d = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
                except ValueError:
                    d = None
            if d:
                found.append((m.start(), d))
    return sorted(found)


_ENDED_BEFORE = re.compile(r"(?:ended|ending|as (?:on|at)|as of)\s+(?:on\s+)?$", re.I)


def _first_date(text: str) -> date | None:
    """First date that isn't a period end ("quarter ended September 30, 2026")."""
    for pos, d in find_dates(text):
        if not _ENDED_BEFORE.search(text[max(0, pos - 20) : pos]):
            return d
    return None


def _call_date(title: str, cover: str, opening: str) -> date | None:
    # Most specific first: a sentence that says when the call was held.
    for text in (cover, title, opening):
        for rx in (_HELD_ON, _EVENT_DATE):
            for m in rx.finditer(text):
                d = _first_date(m.group("rest"))
                if d:
                    return d
    # Then the date printed under the transcript's title (not the cover letter's own date,
    # which is the filing date, usually days later).
    return _first_date(title)


def _company(title: str, cover: str) -> str | None:
    for text in (title, cover):
        for line in text.splitlines():
            m = _COMPANY.search(line.strip(' “”"'))
            if m and not re.search(
                r"stock exchange|bse limited|exchange of india", m.group(1), re.I
            ):
                words = m.group(1).split()
                while len(words) > 2 and words[0].lower().strip(".:") in _TITLE_WORDS:
                    words.pop(0)
                return " ".join(words)
    return None


def extract_metadata(title: str, cover: str, opening: str) -> CallMetadata:
    """`title` is the top of the first transcript page, `cover` the cover letter (may be
    empty) and `opening` the first few turns of the call."""
    warnings: list[str] = []
    call_date = _call_date(title, cover, opening)
    # A quarter printed in the title or cover letter names the call. One mentioned in the
    # speech may be a comparison ("compared to Q1 FY27"), so it's only used without a date.
    text_quarter = quarter_from_text(title) or quarter_from_text(cover)
    date_quarter = reported_quarter(call_date) if call_date else None
    quarter = text_quarter or date_quarter or quarter_from_text(opening[:1500])
    if text_quarter and date_quarter and text_quarter != date_quarter:
        warnings.append(
            f"Quarter printed in the filing ({text_quarter}) differs from the one implied by the "
            f"call date ({date_quarter}); using the printed one."
        )
    return CallMetadata(call_date, quarter, _company(title, cover), warnings)
