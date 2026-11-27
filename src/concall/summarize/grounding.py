"""Grounding checks: the code, not the model, decides what counts as supported.

1. Quote alignment. Each quote the model returns is fuzzy-aligned against the chunk it came
   from. Below the threshold it is treated as invented and the note is dropped. Above it, the
   model's quote is *replaced* by the exact source span, so every quote we publish is verbatim.
2. Attribution. The speaker of a note is the speaker of the turn the aligned span sits in  -
   taken from the transcript structure, never from the model.
3. Numbers. Every number in a statement/value must appear in the source near the quote (or in
   the quote itself). A note claiming "margin 18.2%" whose evidence never says 18.2 is dropped.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from rapidfuzz import fuzz

from concall.domain.models import Turn
from concall.summarize.chunker import Chunk

_TRANSLATE = str.maketrans(
    {
        "‘": "'",
        "’": "'",
        "‚": "'",
        "“": '"',
        "”": '"',
        "„": '"',
        "–": "-",
        "—": "-",
        "‐": "-",
        "‑": "-",
        " ": " ",
        "…": "...",
    }
)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TRANSLATE).lower()
    return re.sub(r"\s+", " ", text).strip()


def _wordish(ch: str) -> bool:
    return ch.isalnum() or ch in "'’%"


def _joined(text: str, i: int) -> bool:
    """True when text[i] is part of a word, or the separator inside a number like 12.5 or 1,240."""
    if _wordish(text[i]):
        return True
    return (
        text[i] in ".,"
        and 0 < i < len(text) - 1
        and text[i - 1].isdigit()
        and text[i + 1].isdigit()
    )


@dataclass(slots=True)
class Alignment:
    quote: str  # exact text from the source
    start: int  # offset in the chunk text
    end: int
    score: float
    turn: Turn | None


class NormalisedChunk:
    """The chunk text normalised, with a map back to original offsets."""

    def __init__(self, chunk: Chunk) -> None:
        self.chunk = chunk
        chars: list[str] = []
        index: list[int] = []
        prev_space = True
        # Normalise one source character at a time so every normalised character maps back to
        # the exact offset it came from (NFKC and the translation can expand a character).
        for i, ch in enumerate(chunk.text):
            c = unicodedata.normalize("NFKC", ch).translate(_TRANSLATE).lower()
            if c.isspace():
                if prev_space:
                    continue
                c = " "
                prev_space = True
            else:
                prev_space = False
            for sub in c:
                chars.append(sub)
                index.append(i)
        self.text = "".join(chars)
        self.index = index

    def align(self, quote: str, min_score: float) -> Alignment | None:
        needle = normalise(quote)
        if len(needle) < 12:
            return None  # too short to prove anything
        exact = self.text.find(needle)
        if exact >= 0:
            start, end, score = exact, exact + len(needle), 100.0
        else:
            result = fuzz.partial_ratio_alignment(needle, self.text, score_cutoff=min_score)
            if result is None:
                return None
            start, end, score = result.dest_start, result.dest_end, result.score
        o_start = self.index[start]
        o_end = self.index[max(start, end - 1)] + 1
        # Fuzzy alignment can clip a character or two at the edges; widen to whole words so a
        # published quote never starts or ends mid-word.
        text = self.chunk.text
        while o_start > 0 and _joined(text, o_start - 1):
            o_start -= 1
        while o_end < len(text) and _joined(text, o_end):
            o_end += 1
        source = text[o_start:o_end].strip()
        return Alignment(source, o_start, o_end, score, self.chunk.turn_at(o_start))

    def window(self, alignment: Alignment, radius: int = 400) -> str:
        """Source text around an aligned quote, for number checks."""
        text = self.chunk.text
        start = max(0, alignment.start - radius)
        end = min(len(text), alignment.end + radius)
        # Don't cut a number in half at the edges: "Rs 1,240" must not leave "40" behind.
        while start > 0 and not text[start - 1].isspace():
            start -= 1
        while end < len(text) and not text[end].isspace():
            end += 1
        return text[start:end]


# Numbers worth checking. Period labels (Q2, FY27, H1, 9M) and bare years are left out: they
# describe *when*, and a model rightly writes "Q2 FY27" where the speaker said "this quarter".
_NUMBER = re.compile(r"(?<![\w.,])(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)")
# "Rs1,240", "INR 500", "US$2bn": the currency is dropped so the figure itself is compared.
_CURRENCY = re.compile(r"(?:\b(?:rs|inr|usd)\.?|us\$|\$|₹)\s*(?=\d)", re.IGNORECASE)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_FY = r"(?:FY|CY)\s*'?\d{2,4}(?:\s*[-/]\s*'?\d{2,4})?E?"
_PERIOD = re.compile(
    # "Q2 FY27", "Q2FY27", "9MFY26", "H1 FY2026-27", "FY27E", or a bare "Q2" / "H1".
    rf"(?<![A-Za-z0-9])(?:(?:Q[1-4]|H[12]|[1-9]M)\s*{_FY}|{_FY}|Q[1-4]|H[12])(?![A-Za-z0-9])"
    # A year only when it's plainly a date ("September 2026", "Oct 17, 2026"): a bare 2050
    # could be ₹2,050 crore of capex and must still be checked.
    rf"|\b{_MONTH}\s+(?:\d{{1,2}}(?:st|nd|rd|th)?,?\s+)?(?:19|20)\d{{2}}\b"
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH},?\s+(?:19|20)\d{{2}}\b",
    re.IGNORECASE,
)


def numbers_in(text: str) -> set[str]:
    cleaned = _PERIOD.sub(" ", _CURRENCY.sub(" ", text))
    found = set()
    for match in _NUMBER.findall(cleaned):
        value = match.replace(",", "")
        if "." in value:
            value = value.rstrip("0").rstrip(".")
        found.add(value)
    return found


def unsupported_numbers(claim: str, evidence: str) -> set[str]:
    """Numbers in `claim` that never appear in `evidence`."""
    return numbers_in(claim) - numbers_in(evidence)
