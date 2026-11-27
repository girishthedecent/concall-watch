"""Split a transcript into chunks the model can read closely.

Even though Gemini accepts a whole transcript, extraction from one long prompt skims: details
in the middle get dropped. Chunks of ~6k tokens are read thoroughly, keep JSON outputs small,
and let every quote be checked against a small, known span of text.

Chunks break only between speaker turns (an answer stays with its question where possible), and
prepared remarks and Q&A never share a chunk. A single turn longer than the limit is split at
paragraph, then sentence boundaries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from concall.domain.models import Section, SpeakerRole, Turn

CHARS_PER_TOKEN = 4  # close enough for English prose; only used to size chunks


def estimate_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN + 1


@dataclass(slots=True)
class Span:
    """Where one turn sits inside the chunk text."""

    start: int
    end: int
    turn: Turn


@dataclass
class Chunk:
    index: int
    section: Section
    text: str = ""
    spans: list[Span] = field(default_factory=list)

    def add(self, turn: Turn) -> None:
        if self.text:
            self.text += "\n\n"
        label = f"{turn.speaker}: "
        start = len(self.text) + len(label)
        self.text += label + turn.text
        self.spans.append(Span(start, len(self.text), turn))

    def turn_at(self, offset: int) -> Turn | None:
        for span in self.spans:
            if span.start <= offset < span.end:
                return span.turn
        # A match that starts on the speaker label belongs to the turn right after it.
        for span in self.spans:
            if offset < span.start:
                return span.turn
        return None

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.text)


def _split_long(turn: Turn, max_chars: int) -> list[Turn]:
    if len(turn.text) <= max_chars:
        return [turn]
    pieces: list[str] = []
    current = ""
    units: list[str] = []
    for unit in re.split(r"\n+|(?<=[.!?])\s+(?=[A-Z0-9“\"])", turn.text):
        # A run-on block with no sentence break (bad OCR, a long table) is cut at spaces.
        while len(unit) > max_chars:
            cut = unit.rfind(" ", 0, max_chars)
            cut = cut if cut > 0 else max_chars
            units.append(unit[:cut])
            unit = unit[cut:].lstrip()
        units.append(unit)
    for unit in units:
        if not unit:
            continue
        if current and len(current) + len(unit) + 1 > max_chars:
            pieces.append(current)
            current = unit
        else:
            current = f"{current} {unit}".strip() if current else unit
    if current:
        pieces.append(current)
    return [
        Turn(turn.speaker, turn.role, piece, turn.section, turn.affiliation, turn.page)
        for piece in pieces
    ]


def chunk_turns(
    turns: list[Turn], *, target_tokens: int = 6000, max_tokens: int = 9000
) -> list[Chunk]:
    """Group turns into chunks of about `target_tokens`, never above `max_tokens`."""
    body = [t for t in turns if t.section is not Section.PREAMBLE and t.text.strip()]
    target_chars = target_tokens * CHARS_PER_TOKEN
    max_chars = max_tokens * CHARS_PER_TOKEN

    chunks: list[Chunk] = []
    current: Chunk | None = None
    for turn in body:
        for piece in _split_long(turn, max_chars // 2):
            starts_question = (
                piece.role is SpeakerRole.ANALYST
                and current is not None
                and current.spans
                and current.spans[-1].turn.role is not SpeakerRole.ANALYST
            )
            needs_new = (
                current is None
                or piece.section is not current.section
                or len(current.text) + len(piece.text) > max_chars
                # Past the target, prefer to break where a new question begins.
                or (
                    len(current.text) >= target_chars
                    and (starts_question or piece.role is SpeakerRole.MODERATOR)
                )
            )
            if needs_new:
                current = Chunk(index=len(chunks), section=piece.section)
                chunks.append(current)
            assert current is not None
            current.add(piece)
    return chunks
