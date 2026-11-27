from datetime import date
from pathlib import Path

import pytest

from concall.extract.xbrl import parse_xbrl

FIXTURE = Path(__file__).parent / "fixtures" / "extract" / "xbrl_transcript.xml"


def test_parses_the_real_nse_transcript_xbrl() -> None:
    facts = parse_xbrl(FIXTURE.read_bytes())
    assert facts.nse_symbol == "MAXPOSURE"
    assert facts.bse_code is None  # "000000" means not listed on BSE
    assert facts.isin == "INE0ECC01022"
    assert facts.company_name == "MAXPOSURE LIMITED"
    assert facts.purpose == "Transcripts - earnings or quarterly calls"
    assert facts.is_transcript
    assert facts.call_date == date(2026, 11, 23)
    assert facts.report_date == date(2026, 11, 26)
    assert facts.transcript_link and facts.transcript_link.endswith(".pdf")


def test_namespaces_do_not_matter() -> None:
    xml = b"""<x:xbrl xmlns:x="urn:a" xmlns:c="urn:other-year">
      <c:NSESymbol>TCS</c:NSESymbol><c:PurposeOfDisclosure>Audio recording</c:PurposeOfDisclosure>
      <c:DateOfCallForAudio>2026-10-08</c:DateOfCallForAudio></x:xbrl>"""
    facts = parse_xbrl(xml)
    assert facts.nse_symbol == "TCS"
    assert not facts.is_transcript
    assert facts.call_date == date(2026, 10, 8)


def test_rejects_malformed_and_hostile_xml() -> None:
    with pytest.raises(ValueError):
        parse_xbrl(b"<not-closed>")
    bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><x>&a;</x>'
    with pytest.raises(Exception):  # noqa: B017 - defusedxml refuses entity declarations
        parse_xbrl(bomb)
