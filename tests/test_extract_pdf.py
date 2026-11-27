from datetime import date
from pathlib import Path

import pymupdf
import pytest

from concall.domain.models import Section, SpeakerRole
from concall.extract.pdf import ExtractionError, extract_pdf

COVER = [
    "October 23, 2026",
    "The Listing Department",
    "National Stock Exchange of India Limited",
    "Dear Sir/ Madam,",
    "Sub: Transcript of the Earnings call held on October 17, 2026",
    "Pursuant to Regulation 30 of the SEBI Listing Regulations, please find enclosed the transcript.",
    "It is also at https://example.com/transcript.pdf",
    "Yours faithfully,",
    "Company Secretary",
]

SPEECH = [
    [
        "Moderator:",
        "Ladies and gentlemen, good day and welcome to the Acme Q2 FY27 Earnings Call.",
        "I now hand the conference over to Mr. Ravi Kumar, Chief Financial Officer.",
        "",
        "Ravi Kumar: Thank you. Revenue grew 12% year-on-year to Rs 1,200 crore and",
        "EBITDA margin was 18.5%. We expect 10% to 12% growth next year.",
    ],
    [
        "Moderator:",
        "We will now begin the question-and-answer session. The first question is from",
        "the line of Neha Shah from Kotak Securities. Please go ahead.",
        "",
        "Neha Shah:",
        "What drove the margin expansion this quarter?",
        "",
        "Ravi Kumar: Lower raw material costs and operating leverage.",
    ],
    [
        "Moderator:",
        "The next question is from the line of Amit Rao from Jefferies. Please go ahead.",
        "",
        "Amit Rao:",
        "Any update on capex?",
        "",
        "Ravi Kumar: Capex will be around Rs 300 crore this year.",
    ],
]


def _write(lines: list[str], page: pymupdf.Page, y: float = 72) -> None:
    for line in lines:
        if line:
            page.insert_text((72, y), line, fontsize=10)
        y += 14


def _make_pdf(path: Path) -> Path:
    doc = pymupdf.open()
    _write(COVER, doc.new_page())
    for n, lines in enumerate(SPEECH, start=1):
        page = doc.new_page()
        _write(["Acme Industries Limited", "October 17, 2026"], page, y=40)
        _write(lines, page, y=100)
        _write([f"Page {n} of {len(SPEECH)}"], page, y=800)
    doc.save(path)
    return path


def test_extracts_a_small_transcript_end_to_end(tmp_path: Path) -> None:
    t = extract_pdf(_make_pdf(tmp_path / "call.pdf"))
    assert t.page_count == 4
    assert t.call_date == date(2026, 10, 17)
    assert t.quarter == "Q2 FY27"
    assert "https://example.com/transcript.pdf" in t.links
    assert "Page 1 of" not in t.text and "Acme Industries Limited" not in t.text
    assert "Dear Sir" not in t.text

    roles = {t.speaker: t.role for t in t.turns if t.speaker}
    assert roles == {
        "Moderator": SpeakerRole.MODERATOR,
        "Ravi Kumar": SpeakerRole.MANAGEMENT,
        "Neha Shah": SpeakerRole.ANALYST,
        "Amit Rao": SpeakerRole.ANALYST,
    }
    neha = next(x for x in t.turns if x.speaker == "Neha Shah")
    assert neha.section is Section.QA and neha.affiliation == "Kotak Securities" and neha.page == 3
    assert "Ravi Kumar: Thank you. Revenue grew 12% year-on-year" in t.text
    # A short synthetic call is a conversation but below the word count of a real one.
    assert not t.looks_like_transcript


def test_cover_letter_only(tmp_path: Path) -> None:
    doc = pymupdf.open()
    _write(COVER, doc.new_page())
    path = tmp_path / "cover.pdf"
    doc.save(path)
    t = extract_pdf(path)
    assert not t.looks_like_transcript
    assert t.call_date == date(2026, 10, 17)
    assert any("cover letter" in w for w in t.warnings)


def test_scanned_page_without_ocr_is_reported(tmp_path: Path) -> None:
    doc = pymupdf.open()
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 50, 50), False)
    pix.clear_with(200)
    page.insert_image(page.rect, pixmap=pix)
    path = tmp_path / "scan.pdf"
    doc.save(path)
    t = extract_pdf(path, ocr=False)
    assert t.ocr_pages == []
    assert any("look scanned" in w for w in t.warnings)


def test_not_a_pdf(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"<html>Access Denied</html>")
    with pytest.raises(ExtractionError):
        extract_pdf(bad)
