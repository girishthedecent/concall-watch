"""Decide what an exchange disclosure is, from its text alone.

Exchanges file transcripts, audio links, schedules and decks under the same category, with
free-text descriptions that vary by company ("Transcript", "Transcript of M&M Analyst Meet
Q2F27", "'Earnings Call Transcript'" filed under "Updates"). The rules run in priority order;
the first that matches wins.

TRANSCRIPT favours precision: a false positive costs a download, but the pipeline still checks
the PDF really is a conversation before summarising it.
"""

from __future__ import annotations

import re

from concall.domain.models import FilingKind

# Calls of any flavour an analyst would care about.
_CALL_WORDS = (
    r"con\.?\s?-?calls?|concalls?|conference\s+calls?|earnings?\s+(?:conference\s+)?calls?"
    r"|quarterly\s+calls?|investors?['’]?\s+calls?|analysts?\b|investors?\s+meet|institutional\s+investor"
    r"|calls?\s+with\s+(?:media|analysts|investors)"
)
_CONCALL = re.compile(rf"{_CALL_WORDS}|transcripts?\b", re.I)

_CANCELLED = re.compile(r"\bcancel(?:l?ed|lation)\b|\bpostpone", re.I)
# Disclosures that mention "meeting" but have nothing to do with a call.
_UNRELATED = re.compile(
    r"board\s+meeting|shareholders?\s+meeting|postal\s+ballot|\bagm\b|\begm\b|dividend|record\s+date"
    r"|financial\s+results\s+for\s+the\s+period",
    re.I,
)
_TRANSCRIPT = re.compile(r"\btranscripts?\b", re.I)
# "the transcript will be uploaded" in a schedule intimation is not a transcript yet.
_FUTURE_TRANSCRIPT = re.compile(
    r"transcripts?\s+(?:\w+\s+){0,3}(?:will|shall)\s+be\s+(?:made\s+available|uploaded|hosted|placed)",
    re.I,
)
_TRANSCRIPT_CONTEXT = re.compile(rf"{_CALL_WORDS}|\bmeet\b|^\s*transcripts?\W*$", re.I)
_AUDIO = re.compile(r"\baudio\b|\brecordings?\b|\bwebcast\b|audio[-\s]?visual|\bvideo\b", re.I)
# Wording that only fits a recording that already exists. A notice of an upcoming call often
# says "webcast" or "audio conference" too, and that is a schedule, not a recording.
_RECORDING = re.compile(
    r"\brecordings?\b|\baudio\s+(?:file|link|clip)s?\b|link\s+(?:to|of|for)\s+(?:the\s+)?audio"
    r"|\baudio\s+of\b",
    re.I,
)
_NOTICE = re.compile(
    r"\bintimation|\bschedul|\bupcoming\b|\bwill\s+be\b|\bto\s+be\s+held\b|\bshall\s+be\b", re.I
)
_PRESENTATION = re.compile(r"\bpresentations?\b", re.I)
# Notes sent after a meeting took place (no transcript in them).
_AFTER_MEET = re.compile(
    r"\bparticipation\s+in\b|\boutcome\b|\bconclu(?:ded|sion)\b|\bheld\s+on\b.*\bmeet", re.I
)
_SCHEDULE = re.compile(
    r"\bschedule|\bintimation|\bupcoming\b|\bto\s+be\s+held\b|\bwill\s+be\s+held\b"
    rf"|\bmeet(?:ing)?s?\b|{_CALL_WORDS}",
    re.I,
)


_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")


def _prepare(texts: tuple[str | None, ...]) -> list[str]:
    # File names carry hints too ("..._InvestorMeetOutcome26112026.pdf"); underscores, camel
    # case and glued dates hide the word breaks the patterns rely on.
    return [_CAMEL.sub(" ", re.sub(r"[_+]", " ", t)) for t in texts if t]


def is_concall_related(*texts: str | None) -> bool:
    """Cheap pre-filter: does any text talk about calls, analyst meets or transcripts?"""
    return any(_CONCALL.search(t) for t in _prepare(texts))


def classify(*texts: str | None) -> FilingKind:
    """Classify a disclosure from its headline, category, description and attachment name."""
    parts = _prepare(texts)
    blob = " | ".join(parts)
    if not blob:
        return FilingKind.OTHER
    if _CANCELLED.search(blob):
        return FilingKind.OTHER
    if (
        any(_TRANSCRIPT.search(p) for p in parts)
        and not _FUTURE_TRANSCRIPT.search(blob)
        and any(_TRANSCRIPT_CONTEXT.search(p) for p in parts)
    ):
        return FilingKind.TRANSCRIPT
    if _UNRELATED.search(blob) and not _CONCALL.search(blob):
        return FilingKind.OTHER
    if _AUDIO.search(blob) and (_RECORDING.search(blob) if _NOTICE.search(blob) else True):
        return FilingKind.AUDIO
    if _PRESENTATION.search(blob):
        return FilingKind.PRESENTATION
    if _AFTER_MEET.search(blob) or _UNRELATED.search(blob):
        return FilingKind.OTHER
    if _SCHEDULE.search(blob):
        return FilingKind.SCHEDULE
    return FilingKind.OTHER
