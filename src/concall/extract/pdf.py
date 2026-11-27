"""PDF -> `Transcript`.

Reads each page's text lines in reading order (handling two-column pages), falls back to OCR
for scanned pages, then cleans the layout noise and splits the speech into speaker turns.
CPU-bound and synchronous: async callers should run it in a worker thread.
"""

from __future__ import annotations

import re
import statistics
from pathlib import Path
from typing import Any

import pymupdf

from concall.domain.models import Section, Transcript
from concall.extract.cleaner import clean_pages
from concall.extract.metadata import extract_metadata
from concall.extract.ocr import needs_ocr, ocr_available, ocr_textpage
from concall.extract.speakers import split_turns

_URL = re.compile(r"https?://[^\s<>\"')\]]+", re.I)


class ExtractionError(ValueError):
    """The file can't be read as a PDF (corrupt, encrypted, or not a PDF at all)."""


def _reading_order(blocks: list[dict[str, Any]], width: float) -> tuple[list[dict[str, Any]], bool]:
    """Blocks in reading order. A two-column page is read left column first, then right."""

    def chars(group: list[dict[str, Any]]) -> int:
        return sum(len(s["text"]) for b in group for ln in b["lines"] for s in ln["spans"])

    mid = width / 2
    left = [b for b in blocks if b["bbox"][2] < mid - 4]
    right = [b for b in blocks if b["bbox"][0] > mid + 4]
    spanning = [b for b in blocks if b not in left and b not in right]
    total = chars(blocks) or 1
    two_columns = (
        chars(left) > 0.3 * total
        and chars(right) > 0.3 * total
        and chars(spanning) < 0.15 * total
        and sum(len(b["lines"]) for b in left) >= 3
        and sum(len(b["lines"]) for b in right) >= 3
    )
    if not two_columns:
        return blocks, False
    column_top = min(b["bbox"][1] for b in left + right)
    above = [b for b in spanning if b["bbox"][3] <= column_top]
    below = [b for b in spanning if b not in above]

    def by_y(group: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(group, key=lambda b: (b["bbox"][1], b["bbox"][0]))

    return by_y(above) + by_y(left) + [{"column_break": True}] + by_y(right) + by_y(below), True


def _page_lines(page: pymupdf.Page, textpage: Any | None = None) -> list[str]:
    """Text lines of a page; "" marks a paragraph break (blank line or a vertical gap)."""
    # Without TEXT_PRESERVE_IMAGES, "dict" doesn't decode embedded images (10x faster on
    # filings with scanned signatures or logos); image pages are caught by needs_ocr instead.
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
    data = page.get_text("dict", sort=True, textpage=textpage, flags=flags)  # type: ignore[no-untyped-call]
    blocks = [b for b in data["blocks"] if b.get("type") == 0]
    ordered, _ = _reading_order(blocks, page.rect.width)

    rows: list[tuple[float, float, str] | None] = []
    for block in ordered:
        if block.get("column_break"):
            rows.append(None)
            continue
        for line in block["lines"]:
            text = "".join(span["text"] for span in line["spans"])
            rows.append((line["bbox"][1], line["bbox"][3], text))

    heights = [r[1] - r[0] for r in rows if r is not None and r[2].strip()]
    line_height = statistics.median(heights) if heights else 10.0
    out: list[str] = []
    prev_bottom: float | None = None
    for row in rows:
        if row is None:  # switching columns is always a paragraph break
            out.append("")
            prev_bottom = None
            continue
        top, bottom, text = row
        if not text.strip():
            out.append("")
            continue
        # A gap bigger than half a line between consecutive lines separates paragraphs; that
        # is the only paragraph signal in PDFs that don't print blank lines.
        if prev_bottom is not None and top - prev_bottom > 0.5 * line_height:
            out.append("")
        out.append(text)
        prev_bottom = bottom
    return out


def _open(path: Path) -> pymupdf.Document:
    try:
        doc = pymupdf.open(path)  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise ExtractionError(f"cannot open {path.name}: {exc}") from exc
    problem = None
    if not doc.is_pdf:
        problem = "is not a PDF"
    elif doc.needs_pass and not doc.authenticate(""):  # type: ignore[no-untyped-call]
        problem = "is password-protected"
    if problem:
        doc.close()  # type: ignore[no-untyped-call]
        raise ExtractionError(f"{path.name} {problem}")
    return doc


def extract_pdf(path: Path, *, ocr: bool = True) -> Transcript:
    """Extract a clean, speaker-labelled transcript from a PDF file."""
    warnings: list[str] = []
    raw_pages: list[list[str]] = []
    links: list[str] = []
    ocr_pages: list[int] = []
    scanned_without_ocr: list[int] = []

    with _open(path) as doc:
        page_count = doc.page_count
        for page in doc:
            number = page.number + 1
            for link in page.get_links():
                uri = link.get("uri")
                if uri and uri.lower().startswith(("http://", "https://")) and uri not in links:
                    links.append(uri)
            lines = _page_lines(page)
            if needs_ocr(page, "".join(lines)):
                textpage = ocr_textpage(page) if ocr else None
                if textpage is not None:
                    lines = _page_lines(page, textpage)
                    ocr_pages.append(number)
                else:
                    scanned_without_ocr.append(number)
            raw_pages.append(lines)

    if scanned_without_ocr:
        reason = (
            "OCR is disabled"
            if not ocr
            else "tesseract is not installed"
            if not ocr_available()
            else "OCR failed"
        )
        warnings.append(
            f"Pages {', '.join(map(str, scanned_without_ocr))} look scanned (no text layer) "
            f"and were skipped because {reason}."
        )
    if ocr_pages:
        warnings.append(
            f"Text on pages {', '.join(map(str, ocr_pages))} came from OCR and may contain errors."
        )

    clean = clean_pages(raw_pages)
    warnings.extend(clean.warnings)
    turns, turn_warnings = split_turns(clean.lines())
    warnings.extend(turn_warnings)

    opening = "\n".join(t.text for t in turns if t.section is not Section.PREAMBLE)[:4000]
    meta = extract_metadata(clean.title_text, clean.cover_text, opening)
    warnings.extend(meta.warnings)

    # Links printed as text (cover letters often spell the URL out instead of linking it).
    for url in _URL.findall(clean.cover_text + "\n" + "\n".join(t.text for t in turns[:3])):
        url = url.rstrip(".,;")
        if url not in links:
            links.append(url)

    text = "\n\n".join(f"{t.speaker}: {t.text}" if t.speaker else t.text for t in turns)
    transcript = Transcript(
        text=text,
        turns=turns,
        page_count=page_count,
        word_count=len(text.split()),
        ocr_pages=ocr_pages,
        links=links,
        call_date=meta.call_date,
        quarter=meta.quarter,
        company_hint=meta.company_hint,
        warnings=warnings,
    )
    if clean.cover_only or not transcript.looks_like_transcript:
        warnings.append(
            "This looks like a cover letter, not a transcript"
            + (f"; it links to: {', '.join(links[:3])}" if links else "")
            + "."
        )
    return transcript
