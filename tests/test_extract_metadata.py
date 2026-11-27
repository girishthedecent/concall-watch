from datetime import date

import pytest

from concall.extract.metadata import extract_metadata, find_dates


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("October 08, 2026,19:00 hrs IST", date(2026, 10, 8)),
        ("held on 27th October 2026 in respect", date(2026, 10, 27)),
        ("Event Date/Time : 20/11/2026, 11.00 Hrs", date(2026, 11, 20)),
        ("06:30 pm October 30, 2026", date(2026, 10, 30)),
        ("November 5, 2026", date(2026, 11, 5)),
    ],
)
def test_find_dates(text: str, expected: date) -> None:
    assert find_dates(text)[0][1] == expected


def test_held_on_sentence_beats_cover_letter_date() -> None:
    cover = "October 29, 2026\nSub: Transcript of the Earnings call conducted on October 23, 2026"
    meta = extract_metadata(title="", cover=cover, opening="")
    assert meta.call_date == date(2026, 10, 23)
    assert meta.quarter == "Q2 FY27"


def test_period_end_is_not_the_call_date() -> None:
    title = "ICICI Bank Limited\nEarnings conference call - Quarter ended September 30, 2026\nOctober 17, 2026"
    meta = extract_metadata(title=title, cover="", opening="")
    assert meta.call_date == date(2026, 10, 17)
    assert meta.quarter == "Q2 FY27"
    assert meta.company_hint == "ICICI Bank Limited"


def test_printed_quarter_wins_and_mismatch_is_flagged() -> None:
    meta = extract_metadata(
        title="“HDFC Bank Limited\nQ3 FY27 Earnings Call”\nOctober 17, 2026", cover="", opening=""
    )
    assert meta.quarter == "Q3 FY27"
    assert meta.warnings


def test_quarter_from_date_when_not_printed() -> None:
    meta = extract_metadata(title="Acme Limited\nJanuary 20, 2027", cover="", opening="")
    assert meta.quarter == "Q3 FY27"


def test_nothing_found() -> None:
    meta = extract_metadata(title="", cover="", opening="")
    assert (meta.call_date, meta.quarter, meta.company_hint) == (None, None, None)


def test_quarter_mentioned_in_the_speech_doesnt_beat_the_call_date() -> None:
    meta = extract_metadata(
        "XYZ Limited\nEarnings Conference Call\nOctober 17, 2026",
        "",
        "Compared to Q1 FY27, revenue grew 4%.",
    )
    assert meta.quarter == "Q2 FY27"
    assert meta.warnings == []


def test_fiscal_year_ranges_name_the_year_they_end_in() -> None:
    meta = extract_metadata("Q2 FY2026-27 Earnings Call", "", "")
    assert meta.quarter == "Q2 FY27"


def test_company_name_is_the_capitalised_run_before_limited() -> None:
    meta = extract_metadata(
        "Transcript of the Earnings Conference Call of HDFC Bank Limited", "", ""
    )
    assert meta.company_hint == "HDFC Bank Limited"
