"""Facts from the SEBI XBRL filing that accompanies a disclosure.

The XBRL is the exchange's structured record of the filing: it states the purpose
("Transcripts - earnings or quarterly calls"), the call date and a link to the transcript,
so it beats guessing from titles. Element namespaces change with each taxonomy year, so
elements are matched by local name only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from defusedxml import ElementTree

_MISSING = {"", "000000", "0", "NOTLISTED", "NA", "N.A.", "-"}

_FIELDS = {
    "NSESymbol": "nse_symbol",
    "ScripCode": "bse_code",
    "ISIN": "isin",
    "NameOfTheCompany": "company_name",
    "PurposeOfDisclosure": "purpose",
    "DateOfReport": "report_date",
    "WeblinkOfTranscripts": "transcript_link",
}


@dataclass(slots=True)
class XbrlFacts:
    nse_symbol: str | None = None
    bse_code: str | None = None
    isin: str | None = None
    company_name: str | None = None
    purpose: str | None = None
    call_date: date | None = None
    report_date: date | None = None
    transcript_link: str | None = None

    @property
    def is_transcript(self) -> bool:
        return bool(self.purpose and "transcript" in self.purpose.lower())


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def parse_xbrl(data: bytes) -> XbrlFacts:
    """Parse an XBRL instance. Raises `ValueError` if it isn't well-formed XML."""
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError as exc:
        raise ValueError(f"invalid XBRL: {exc}") from exc

    facts = XbrlFacts()
    for el in root.iter():
        name = _local(el.tag)
        value = (el.text or "").strip()
        if value in _MISSING:
            continue
        attr = _FIELDS.get(name)
        if attr == "report_date":
            facts.report_date = _date(value)
        elif attr and getattr(facts, attr) is None:
            setattr(facts, attr, value)
        elif name.startswith("DateOfCall") or name in {"DateOfEarningsCall", "DateOfMeeting"}:
            facts.call_date = facts.call_date or _date(value)
    return facts
