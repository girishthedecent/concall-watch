"""Indian fiscal periods. FY runs April-March and is named by the year it ends in
(April 2026 - March 2027 is FY27). Q1 = Apr-Jun, Q2 = Jul-Sep, Q3 = Oct-Dec, Q4 = Jan-Mar.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), "IST")

_MONTHS = {
    m: i
    for i, names in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for m in names
}


def quarter_of(day: date) -> str:
    """The fiscal quarter a date falls in: 2026-09-30 -> 'Q2 FY27'."""
    fy = day.year + 1 if day.month >= 4 else day.year
    q = ((day.month - 4) % 12) // 3 + 1
    return f"Q{q} FY{fy % 100:02d}"


def reported_quarter(call_day: date) -> str:
    """The quarter an earnings call on `call_day` reports on: the last one that ended before it.

    Calls happen 1-8 weeks after quarter end, so a call on 2026-10-17 discusses Q2 FY27
    (Jul-Sep 2026), and one on 2027-01-20 discusses Q3 FY27.
    """
    first_of_month = call_day.replace(day=1)
    quarter_start_month = ((call_day.month - 1) // 3) * 3 + 1  # calendar quarter start
    last_quarter_end = first_of_month.replace(month=quarter_start_month) - timedelta(days=1)
    return quarter_of(last_quarter_end)


_ENDED_PREFIX = r"(?:quarter|half[- ]year|period|months)\s+ended\s+(?:on\s+)?"
_ENDED = re.compile(
    # "quarter ended 30th September, 2026" | "quarter ended September 30, 2026"
    rf"{_ENDED_PREFIX}(\d{{1,2}})(?:st|nd|rd|th)?\s+([A-Za-z]{{3,9}}),?\s+(\d{{4}})"
    rf"|{_ENDED_PREFIX}([A-Za-z]{{3,9}})\s+(\d{{1,2}}),?\s+(\d{{4}})",
    re.IGNORECASE,
)
# "Q2 FY27", "Q2FY2027", and ranges like "Q2 FY2026-27", which name the year they end in.
_QFY = re.compile(
    r"\bQ([1-4])\s*[-' ]?\s*FY\s*'?(\d{2,4})(?:\s*[-–/]\s*'?(\d{2,4}))?\b", re.IGNORECASE
)


def parse_day(day: str, month: str, year: str) -> date | None:
    m = _MONTHS.get(month.lower())
    if not m:
        return None
    try:
        return date(int(year), m, int(day))
    except ValueError:
        return None


def quarter_from_text(text: str) -> str | None:
    """Find the reported quarter in prose: 'quarter ended September 30, 2026' or 'Q2 FY27'."""
    m = _QFY.search(text)
    if m:
        year = int(m.group(3) or m.group(2)) % 100
        return f"Q{m.group(1)} FY{year:02d}"
    m = _ENDED.search(text)
    if m:
        if m.group(1):
            ended = parse_day(m.group(1), m.group(2), m.group(3))
        else:
            ended = parse_day(m.group(5), m.group(4), m.group(6))
        if ended:
            return quarter_of(ended)
    return None


def now_ist() -> datetime:
    return datetime.now(IST)
