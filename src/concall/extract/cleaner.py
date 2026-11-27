"""Turn raw PDF page lines into clean transcript lines.

Removes what is layout, not speech: the exchange cover letter, running headers/footers, page
numbers and digital-signature stamps. Content is never paraphrased or reordered; a line is
either kept as printed (whitespace and ligatures normalised) or dropped as noise.

Blank strings ("") in the line lists mark paragraph breaks and are preserved.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field

# Some PDF fonts map the "ff" ligature to U+01AF ("OƯicer" for "Officer"); NFKC can't know.
_FONT_FIXES = {"Ư": "ff", "­": "", "​": "", "﻿": ""}

_SIGNATURE = [
    re.compile(r"^digitally signed by\b", re.I),
    re.compile(r"^date:\s*\d{4}[.\-/]\d{2}[.\-/]\d{2}", re.I),
    re.compile(r"^\d{4}\.\d{2}\.\d{2}\s+\d{1,2}:\d{2}:\d{2}"),
    re.compile(r"^\d{1,2}:\d{2}:\d{2}\s*[+-]\d{2}'?\d{2}'?$"),
    re.compile(r"^[+-]\d{2}'\d{2}'$"),
]
_PAGE_WORDS = re.compile(r"^page\s*\d{1,3}(?:\s*(?:of|/)\s*\d{1,3})?$", re.I)
_BARE_PAGE_NO = re.compile(r"^[-–]?\s*\d{1,3}\s*[-–]?(?:\s*(?:of|/)\s*\d{1,3})?$")
# "Name:" alone or "Name: speech" - never treated as a running header even if it recurs.
_LABEL_LIKE = re.compile(r"^[A-Z][\w.'’\- ]{0,60}:\s*$")

# A page is the exchange cover letter when it reads like one. Two markers avoid tripping on a
# transcript page that merely mentions "Regulation 30" or a company secretary.
_COVER_MARKERS = [
    r"dear sir",
    r"dear madam",
    r"listing department",
    r"corporate relations department",
    r"department of corporate services",
    r"dept\.? of corporate services",
    r"regulation 30",
    r"listing obligations",
    r"yours faithfully",
    r"yours truly",
    r"yours sincerely",
    r"thanking you",
    r"kindly take",
    r"take the same on (?:your )?record",
    r"scrip code",
    r"scrip symbol",
    r"stock code",
    r"bandra[- ]kurla",
    r"dalal street",
    r"phiroze jeejeebhoy",
    r"exchange plaza",
]
_COVER_RE = [re.compile(p, re.I) for p in _COVER_MARKERS]
# Also on a letter, but just as common in a transcript's participant list ("Mr. X - Company
# Secretary and Compliance Officer"), so they add to the count but can't make a cover alone.
_WEAK_COVER_RE = [re.compile(p, re.I) for p in (r"company secretary", r"compliance officer")]
_TRANSCRIPT_START = re.compile(
    r"^(?:moderator|operator)\s*:?|ladies and gentlemen|good (?:morning|afternoon|evening|day)",
    re.I,
)

# Some filings bundle more than one call (e.g. a press/media call, then the analyst call).
_MEDIA_TITLE = re.compile(
    r"\b(?:media|press)\s+(?:conference\s+)?call\b|\bpress conference\b"
    r"|\bcall with (?:the )?media\b",
    re.I,
)
_EARNINGS_TITLE = re.compile(
    r"\bearnings\s+(?:conference\s+)?call\b|\bresults?\s+conference\s+call\b|\banalysts?'?\s+meet\b"
    r"|\binvestors?'?\s+(?:conference\s+)?call\b",
    re.I,
)

TOP_ZONE = 5
BOTTOM_ZONE = 4
TITLE_LINES = 18


@dataclass(slots=True)
class CleanPage:
    number: int  # 1-based page number in the PDF
    lines: list[str]


@dataclass(slots=True)
class CleanDocument:
    pages: list[CleanPage]
    cover_text: str = ""  # the dropped cover letter, kept for metadata (dates, company)
    title_text: str = ""  # top of the first transcript page, before header removal
    cover_only: bool = False  # every page looked like a cover letter
    removed: Counter[str] = field(default_factory=Counter)
    warnings: list[str] = field(default_factory=list)

    def lines(self) -> list[tuple[int, str]]:
        return [(p.number, line) for p in self.pages for line in p.lines]


def normalize_line(line: str) -> str:
    for bad, good in _FONT_FIXES.items():
        line = line.replace(bad, good)
    line = unicodedata.normalize("NFKC", line)
    return re.sub(r"\s+", " ", line).strip()


def _key(line: str) -> str:
    """Comparison key for running headers: digits vary per page ("Page 3 of 22")."""
    key = re.sub(r"\d+", "#", line.lower())
    key = re.sub(r"[“”\"'’]", "", key)
    return re.sub(r"\s+", " ", key).strip()


def _nonblank(lines: list[str]) -> list[int]:
    return [i for i, line in enumerate(lines) if line]


def _zones(idx: list[int]) -> tuple[list[int], list[int]]:
    """Top and bottom candidate lines. On a short page the zones shrink so they never cover
    the speech in the middle (the last page of a call may hold three lines)."""
    top = idx[: min(TOP_ZONE, len(idx) // 2)]
    bottom = idx[len(idx) - min(BOTTOM_ZONE, len(idx) // 3) :]
    return top, bottom


def _is_cover(lines: list[str]) -> bool:
    text = "\n".join(lines)
    # A cover letter doesn't greet "ladies and gentlemen": if the page does, the transcript
    # has started on it, so it takes more letter markers to call it a cover page.
    started = any(_TRANSCRIPT_START.search(line) for line in lines[:60] if line)
    hits_needed = 4 if started else 2
    strong = sum(1 for rx in _COVER_RE if rx.search(text))
    weak = sum(1 for rx in _WEAK_COVER_RE if rx.search(text))
    return strong >= 1 and strong + weak >= hits_needed


def _strip_signatures(lines: list[str], removed: Counter[str]) -> list[str]:
    out = []
    for line in lines:
        if line and any(rx.search(line) for rx in _SIGNATURE):
            removed["signature"] += 1
            continue
        out.append(line)
    return out


def _select_call(pages: list[CleanPage], warnings: list[str]) -> list[CleanPage]:
    """When a filing bundles a media call with the earnings call, keep the earnings call."""

    def title_of(page: CleanPage) -> str:
        return "\n".join(page.lines[i] for i in _nonblank(page.lines)[:12])

    media = [i for i, p in enumerate(pages) if _MEDIA_TITLE.search(title_of(p))]
    if not media:
        return pages
    first_media = media[0]
    earnings_after = [
        i
        for i, p in enumerate(pages)
        if i > first_media
        and _EARNINGS_TITLE.search(title_of(p))
        and not _MEDIA_TITLE.search(title_of(p))
    ]
    if earnings_after:
        start = earnings_after[0]
        warnings.append(
            f"Filing contains several calls: a media call (pages {pages[first_media].number}–"
            f"{pages[start - 1].number}) and the earnings call (from page {pages[start].number}); "
            "only the earnings call is used."
        )
        return pages[start:]
    earnings_before = [
        i for i, p in enumerate(pages[:first_media]) if _EARNINGS_TITLE.search(title_of(p))
    ]
    if earnings_before:
        warnings.append(
            f"Filing contains several calls: the earnings call, then a media call from page "
            f"{pages[first_media].number}; only the earnings call is used."
        )
        return pages[:first_media]
    warnings.append("Filing looks like a media/press call rather than an earnings call.")
    return pages


def _running_lines(pages: list[CleanPage]) -> set[str]:
    """Keys of lines that recur in the top/bottom zone of many pages: headers and footers."""
    if len(pages) < 3:
        return set()
    counts: Counter[str] = Counter()
    # Where on the page each key sat: ("top", 0) is the first line, ("bottom", 0) the last.
    slots: dict[str, Counter[tuple[str, int]]] = {}
    for page in pages:
        idx = _nonblank(page.lines)
        seen: set[str] = set()
        top, bottom = _zones(idx)
        places = [("top", r, i) for r, i in enumerate(top)]
        places += [("bottom", r, i) for r, i in enumerate(reversed(bottom))]
        for side, rank, i in places:
            line = page.lines[i]
            key = _key(line)
            if not key or len(key) > 200 or _LABEL_LIKE.match(line):
                continue
            slots.setdefault(key, Counter())[(side, rank)] += 1
            if key not in seen:
                seen.add(key)
                counts[key] += 1
    threshold = max(2, math.ceil(0.4 * len(pages)))
    running = set()
    for key, n in counts.items():
        if n < threshold:
            continue
        # A header sits in the same place on every page. A speaker's name that happens to
        # open many pages (bare-name transcripts) lands at varying positions: keep it.
        _, best = slots[key].most_common(1)[0]
        if best >= 0.6 * n:
            running.add(key)
    return running


def _drop_layout_noise(page: CleanPage, running: set[str], removed: Counter[str]) -> list[str]:
    idx = _nonblank(page.lines)
    top, bottom = _zones(idx)
    zone = set(top + bottom)
    out: list[str] = []
    for i, line in enumerate(page.lines):
        if not line:
            out.append(line)
            continue
        if _PAGE_WORDS.match(line):
            removed["page_number"] += 1
            continue
        if i in zone and _BARE_PAGE_NO.match(line):
            removed["page_number"] += 1
            continue
        if i in zone and _key(line) in running:
            removed["header_footer"] += 1
            continue
        out.append(line)
    return out


def _collapse_blanks(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        if not line and (not out or not out[-1]):
            continue
        out.append(line)
    while out and not out[-1]:
        out.pop()
    return out


def clean_pages(raw_pages: list[list[str]]) -> CleanDocument:
    """Clean every page. `raw_pages[i]` holds page i+1's lines in reading order."""
    removed: Counter[str] = Counter()
    warnings: list[str] = []
    pages = [
        CleanPage(n, _strip_signatures([normalize_line(x) for x in lines], removed))
        for n, lines in enumerate(raw_pages, start=1)
    ]

    cover: list[CleanPage] = []
    for page in pages:
        if _is_cover(page.lines):
            cover.append(page)
        else:
            break
    body = pages[len(cover) :]
    cover_only = not body
    if cover_only:
        body, cover = pages, []
    cover_text = "\n".join(line for p in cover for line in p.lines if line)
    removed["cover_page"] += len(cover)

    body = _select_call(body, warnings)
    first = body[0] if body else None
    title_text = (
        "\n".join(first.lines[i] for i in _nonblank(first.lines)[:TITLE_LINES]) if first else ""
    )

    running = _running_lines(body)
    cleaned = [
        CleanPage(p.number, _collapse_blanks(_drop_layout_noise(p, running, removed))) for p in body
    ]
    return CleanDocument(
        pages=cleaned,
        cover_text=cover_text,
        title_text=title_text,
        cover_only=cover_only,
        removed=removed,
        warnings=warnings,
    )
