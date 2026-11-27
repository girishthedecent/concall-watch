"""Map -> ground -> reduce -> verify.

  map     each chunk -> ChunkNotes (facts, Q&A, tone), in parallel
  ground  quotes aligned to the source, speakers taken from the transcript, numbers checked;
          anything that fails is dropped and counted
  reduce  the verified notes (not the transcript) -> a summary whose points cite note ids
  verify  citations must exist and every number in a point must appear in the notes it cites;
          points that fail are dropped and counted

So every published point traces back to a verbatim transcript quote.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from concall.core.errors import PipelineError
from concall.domain.models import SpeakerRole, Transcript, Turn
from concall.summarize import prompts
from concall.summarize.chunker import Chunk, chunk_turns
from concall.summarize.grounding import (
    Alignment,
    NormalisedChunk,
    normalise,
    numbers_in,
    unsupported_numbers,
)
from concall.summarize.llm.client import LlmClient, LlmStats, json_schema_for
from concall.summarize.prompts import extract_notes, write_summary
from concall.summarize.render import render_markdown
from concall.summarize.schema import (
    CallSummary,
    ChunkNotes,
    Evidence,
    KeyMetric,
    Point,
    Provenance,
    QAItem,
    ReduceOutput,
    SegmentNote,
    SourceRef,
    Tone,
    TranscriptInfo,
)

log = logging.getLogger(__name__)

MIN_GROUNDED_NOTES = 5
_MAP_SCHEMA = json.dumps(json_schema_for(ChunkNotes), sort_keys=True)


@dataclass(slots=True)
class CallMeta:
    company: str
    nse_symbol: str | None = None
    scrip_code: str | None = None
    isin: str | None = None
    sector: str | None = None
    quarter: str | None = None
    call_date: str | None = None
    sources: list[SourceRef] = field(default_factory=list)
    transcript_sha256: str | None = None


@dataclass(slots=True)
class Note:
    id: str
    kind: str  # fact category, or "tone"
    statement: str
    quote: str  # verbatim source text
    speaker: str
    role: str
    affiliation: str | None
    page: int | None
    segment: str | None = None
    metric: str | None = None
    value: str | None = None
    period: str | None = None
    polarity: int | None = None

    @property
    def evidence(self) -> Evidence:
        return Evidence(quote=self.quote, speaker=self.speaker, role=self.role, page=self.page)

    @property
    def support_text(self) -> str:
        return " ".join(x for x in (self.statement, self.value or "", self.quote) if x)

    @property
    def point_support(self) -> str:
        return self.support_text


@dataclass(slots=True)
class QANote:
    id: str
    question: str
    answer: str
    question_quote: Alignment
    answer_quote: Alignment
    asked_by: str
    firm: str | None
    answered_by: list[str]
    importance: int
    support_text: str  # both quotes and the source around them: checks the notable_qa rewrite
    answer_text: str  # only the source around the answer

    @property
    def point_support(self) -> str:
        # A summary point citing this note is shown with management's answer as evidence, so
        # its numbers must come from the answer side: an analyst's "25% growth?" doesn't count.
        return self.answer_text

    @property
    def evidence(self) -> Evidence:
        """Cited from a summary point, a Q&A note is backed by management's answer."""
        turn = self.answer_quote.turn
        return Evidence(
            quote=self.answer_quote.quote,
            speaker=", ".join(self.answered_by) or "Unknown",
            role=turn.role.value if turn else "unknown",
            page=turn.page if turn else None,
        )


@dataclass
class SummaryResult:
    summary: CallSummary
    markdown: str
    stats: LlmStats


class NotesCache:
    """Raw map-step outputs on disk, keyed by a hash of the full request.

    A retried job (or a re-run after a crash) doesn't pay for the same extraction twice.
    Grounding is deterministic, so caching the model's raw notes is safe.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self.directory / f"{key}.json"

    def get(self, key: str) -> ChunkNotes | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            return ChunkNotes.model_validate_json(path.read_text("utf-8"))
        except ValueError:
            return None

    def put(self, key: str, notes: ChunkNotes) -> None:
        tmp = self._path(key).with_suffix(".tmp")
        tmp.write_text(notes.model_dump_json(), "utf-8")
        tmp.replace(self._path(key))


def _speaker_directory(turns: Iterable[Turn]) -> str:
    seen: dict[str, tuple[str, str | None]] = {}
    for t in turns:
        if t.speaker not in seen or (seen[t.speaker][1] is None and t.affiliation):
            seen[t.speaker] = (t.role.value, t.affiliation)
    lines = [f"- {name} — {role}{f', {aff}' if aff else ''}" for name, (role, aff) in seen.items()]
    return "\n".join(lines[:80]) or "- (not identified)"


def _who(turn: Turn | None) -> tuple[str, str, str | None, int | None]:
    if turn is None:
        return "Unknown", SpeakerRole.UNKNOWN.value, None, None
    return turn.speaker, turn.role.value, turn.affiliation, turn.page


class Summarizer:
    def __init__(
        self,
        llm: LlmClient,
        *,
        cache: NotesCache | None = None,
        target_tokens: int = 6000,
        max_tokens: int = 9000,
        min_score: float = 88.0,
    ) -> None:
        self.llm = llm
        self.cache = cache
        self.target_tokens = target_tokens
        self.max_tokens = max_tokens
        self.min_score = min_score

    async def summarize(self, transcript: Transcript, meta: CallMeta) -> SummaryResult:
        started = time.monotonic()
        stats = LlmStats()
        chunks = chunk_turns(
            transcript.turns, target_tokens=self.target_tokens, max_tokens=self.max_tokens
        )
        if not chunks:
            raise PipelineError("transcript has no speaker turns to summarise", retryable=False)
        speakers = _speaker_directory(transcript.turns)

        raw_notes = await asyncio.gather(
            *(self._map(chunk, len(chunks), meta, speakers, stats) for chunk in chunks)
        )

        notes, qas, extracted, dropped = self._ground(chunks, raw_notes)
        log.info(
            "Notes grounded",
            extra={
                "company": meta.company,
                "chunks": len(chunks),
                "extracted": extracted,
                "kept": len(notes) + len(qas),
                "dropped": dropped,
            },
        )
        if len(notes) < MIN_GROUNDED_NOTES:
            raise PipelineError(
                f"only {len(notes)} grounded notes; transcript may be unreadable", retryable=False
            )

        reduced = await self.llm.generate_json(
            task="reduce",
            system=write_summary.SYSTEM,
            prompt=write_summary.build_prompt(
                company=meta.company,
                quarter=meta.quarter,
                call_date=meta.call_date,
                notes=self._notes_listing(notes, qas),
            ),
            schema=ReduceOutput,
            # Thinking tokens count against this budget; at 16k some answers were cut mid-JSON.
            max_output_tokens=32768,
            temperature=0.2,
            thinking="medium",
            stats=stats,
        )
        summary, items_dropped = self._assemble(reduced, notes, qas, meta, transcript)
        if not summary.tldr:
            raise PipelineError("no TL;DR point survived verification", retryable=True)

        tokens_in, tokens_out = stats.tokens
        summary.provenance = Provenance(
            prompt_versions=prompts.PROMPT_VERSIONS,
            models_used=stats.models_used,
            llm_calls=len(stats.calls),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            chunks=len(chunks),
            notes_extracted=extracted,
            notes_grounded=len(notes) + len(qas),
            notes_dropped=dropped,
            items_dropped=items_dropped,
            generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
            duration_s=round(time.monotonic() - started, 1),
        )
        return SummaryResult(summary=summary, markdown=render_markdown(summary), stats=stats)

    async def _map(
        self, chunk: Chunk, parts: int, meta: CallMeta, speakers: str, stats: LlmStats
    ) -> ChunkNotes:
        prompt = extract_notes.build_prompt(
            company=meta.company,
            quarter=meta.quarter,
            call_date=meta.call_date,
            section=chunk.section.value,
            part=chunk.index + 1,
            parts=parts,
            speakers=speakers,
            excerpt=chunk.text,
        )
        # Everything the model sees is in the key, so editing the prompt, the speaker list or a
        # schema description never reuses notes made from the old one.
        request = [extract_notes.VERSION, extract_notes.SYSTEM, prompt, _MAP_SCHEMA]
        key = hashlib.sha256("\n".join(request).encode()).hexdigest()
        if self.cache and (cached := self.cache.get(key)):
            return cached
        notes = await self.llm.generate_json(
            task="map",
            system=extract_notes.SYSTEM,
            prompt=prompt,
            schema=ChunkNotes,
            max_output_tokens=16384,
            temperature=0.1,
            # Extraction is careful reading, not reasoning: low thinking is ~10x faster here.
            thinking="low",
            stats=stats,
        )
        if self.cache:
            self.cache.put(key, notes)
        return notes

    def _ground(
        self, chunks: list[Chunk], raw: list[ChunkNotes]
    ) -> tuple[list[Note], list[QANote], int, int]:
        notes: list[Note] = []
        qas: list[QANote] = []
        seen: set[tuple[str, str, frozenset[str]]] = set()
        extracted = dropped = 0

        def reject(reason: str, detail: str) -> None:
            nonlocal dropped
            dropped += 1
            log.debug("Note dropped", extra={"reason": reason, "detail": detail[:160]})

        for chunk, chunk_notes in zip(chunks, raw, strict=True):
            source = NormalisedChunk(chunk)
            for fact in chunk_notes.facts:
                extracted += 1
                hit = source.align(fact.quote, self.min_score)
                if hit is None:
                    reject("quote not in transcript", fact.quote)
                    continue
                claim = f"{fact.statement} {fact.value or ''}"
                if missing := unsupported_numbers(claim, source.window(hit)):
                    reject(f"numbers not in source: {sorted(missing)}", fact.statement)
                    continue
                # One sentence can carry several facts ("12% growth, and we expect 15% next
                # year"); a repeat is the same kind of fact with the same numbers.
                key = (fact.category, normalise(hit.quote), frozenset(numbers_in(claim)))
                if key in seen:
                    reject("duplicate", fact.statement)
                    continue
                seen.add(key)
                speaker, role, affiliation, page = _who(hit.turn)
                notes.append(
                    Note(
                        id=f"F{len([n for n in notes if n.kind != 'tone']) + 1}",
                        kind=fact.category,
                        statement=fact.statement,
                        quote=hit.quote,
                        speaker=speaker,
                        role=role,
                        affiliation=affiliation,
                        page=page,
                        segment=fact.segment,
                        metric=fact.metric,
                        value=fact.value,
                        period=fact.period,
                    )
                )
            for tone in chunk_notes.tone:
                extracted += 1
                hit = source.align(tone.quote, self.min_score)
                if hit is None:
                    reject("tone quote not in transcript", tone.quote)
                    continue
                if missing := unsupported_numbers(tone.observation, source.window(hit)):
                    reject(f"tone numbers not in source: {sorted(missing)}", tone.observation)
                    continue
                speaker, role, affiliation, page = _who(hit.turn)
                notes.append(
                    Note(
                        id=f"T{len([n for n in notes if n.kind == 'tone']) + 1}",
                        kind="tone",
                        statement=tone.observation,
                        quote=hit.quote,
                        speaker=speaker,
                        role=role,
                        affiliation=affiliation,
                        page=page,
                        polarity=tone.polarity,
                    )
                )
            for qa in chunk_notes.qa:
                extracted += 1
                q_hit = source.align(qa.question_quote, self.min_score)
                a_hit = source.align(qa.answer_quote, self.min_score)
                if q_hit is None or a_hit is None:
                    reject("Q&A quote not in transcript", qa.question)
                    continue
                q_turn, a_turn = q_hit.turn, a_hit.turn
                if q_turn is None or a_turn is None or q_turn.speaker == a_turn.speaker:
                    reject("Q&A question and answer not from different speakers", qa.question)
                    continue
                if q_turn.role is not SpeakerRole.ANALYST or a_turn.role not in (
                    SpeakerRole.MANAGEMENT,
                    SpeakerRole.UNKNOWN,
                ):
                    reject("Q&A not an analyst question answered by management", qa.question)
                    continue
                support = f"{source.window(q_hit)} {source.window(a_hit)}"
                if missing := unsupported_numbers(f"{qa.question} {qa.answer}", support):
                    reject(f"Q&A numbers not in source: {sorted(missing)}", qa.answer)
                    continue
                answered_by = self._answerers(chunk, a_hit)
                qas.append(
                    QANote(
                        id=f"Q{len(qas) + 1}",
                        question=qa.question,
                        answer=qa.answer,
                        question_quote=q_hit,
                        answer_quote=a_hit,
                        asked_by=q_turn.speaker,
                        firm=q_turn.affiliation,
                        answered_by=answered_by,
                        importance=qa.importance,
                        support_text=f"{qa.question} {qa.answer} {support}",
                        answer_text=source.window(a_hit),
                    )
                )
        return notes, qas, extracted, dropped

    @staticmethod
    def _answerers(chunk: Chunk, answer: Alignment) -> list[str]:
        names = [answer.turn.speaker] if answer.turn else []
        return [n for n in dict.fromkeys(names) if n]

    @staticmethod
    def _notes_listing(notes: list[Note], qas: list[QANote]) -> str:
        lines = []
        for n in notes:
            extra = ", ".join(
                f"{k}={v}"
                for k, v in (
                    ("segment", n.segment),
                    ("metric", n.metric),
                    ("value", n.value),
                    ("period", n.period),
                    ("polarity", n.polarity),
                )
                if v not in (None, "")
            )
            who = f"{n.speaker} ({n.role}{', ' + n.affiliation if n.affiliation else ''})"
            details = f" [{extra}]" if extra else ""
            lines.append(f'{n.id} | {n.kind} | {who} | {n.statement}{details} | quote: "{n.quote}"')
        for q in sorted(qas, key=lambda q: -q.importance):
            lines.append(
                f"{q.id} | qa (importance {q.importance}) | asked by {q.asked_by}"
                f"{f' ({q.firm})' if q.firm else ''}, answered by {', '.join(q.answered_by)} | "
                f"Q: {q.question} | A: {q.answer}"
            )
        return "\n".join(lines)

    def _assemble(
        self,
        out: ReduceOutput,
        notes: list[Note],
        qas: list[QANote],
        meta: CallMeta,
        transcript: Transcript,
    ) -> tuple[CallSummary, int]:
        by_id = {n.id: n for n in notes}
        qa_by_id = {q.id: q for q in qas}
        dropped = 0

        citable: dict[str, Note | QANote] = {**by_id, **qa_by_id}

        def cited(ids: list[str], claim: str, section: str) -> list[Note | QANote] | None:
            nonlocal dropped
            keys = dict.fromkeys(i.strip() for i in ids)
            found = [citable[i] for i in keys if i in citable]
            if not found:
                dropped += 1
                log.info(
                    "Summary point dropped: no valid citation",
                    extra={"section": section, "claim": claim[:120]},
                )
                return None
            support = " ".join(n.point_support for n in found)
            if missing := unsupported_numbers(claim, support):
                dropped += 1
                log.info(
                    "Summary point dropped: numbers not in cited notes",
                    extra={"section": section, "missing": sorted(missing), "claim": claim[:120]},
                )
                return None
            return found

        def points(items: list, section: str) -> list[Point]:  # type: ignore[type-arg]
            result = []
            for item in items:
                found = cited(item.evidence, item.text, section)
                if found:
                    result.append(Point(text=item.text, evidence=[n.evidence for n in found]))
            return result

        segments = []
        for seg in out.segment_performance:
            found = cited(seg.evidence, f"{seg.segment} {seg.notes}", "segment")
            if found:
                segments.append(
                    SegmentNote(
                        segment=seg.segment, notes=seg.notes, evidence=[n.evidence for n in found]
                    )
                )

        metrics = []
        for m in out.key_metrics:
            found = cited(m.evidence, f"{m.value} {m.context}", "metric")
            if found:
                metrics.append(
                    KeyMetric(
                        metric=m.metric,
                        value=m.value,
                        period=m.period,
                        context=m.context,
                        evidence=[n.evidence for n in found],
                    )
                )

        qa_items = []
        for chosen in out.notable_qa:
            q = qa_by_id.get(chosen.qa_id.strip())
            if q is None or unsupported_numbers(
                f"{chosen.question} {chosen.answer}", q.support_text
            ):
                dropped += 1
                continue
            qa_items.append(
                QAItem(
                    question=chosen.question,
                    answer=chosen.answer,
                    asked_by=q.asked_by,
                    firm=q.firm,
                    answered_by=q.answered_by,
                    evidence=[
                        Evidence(
                            quote=q.question_quote.quote,
                            speaker=q.asked_by,
                            role=q.question_quote.turn.role.value
                            if q.question_quote.turn
                            else "unknown",
                            page=q.question_quote.turn.page if q.question_quote.turn else None,
                        ),
                        Evidence(
                            quote=q.answer_quote.quote,
                            speaker=", ".join(q.answered_by) or "Unknown",
                            role=q.answer_quote.turn.role.value
                            if q.answer_quote.turn
                            else "unknown",
                            page=q.answer_quote.turn.page if q.answer_quote.turn else None,
                        ),
                    ],
                )
            )

        tone = None
        found = cited(out.tone.evidence, out.tone.rationale, "tone")
        if found:
            tone = Tone(
                score=out.tone.score,
                label=out.tone.label,
                rationale=out.tone.rationale,
                evidence=[n.evidence for n in found],
            )

        primary = meta.sources[0] if meta.sources else None
        summary = CallSummary(
            company=meta.company,
            nse_symbol=meta.nse_symbol,
            scrip_code=meta.scrip_code,
            isin=meta.isin,
            sector=meta.sector,
            quarter=meta.quarter,
            call_date=meta.call_date,
            source=primary.exchange if primary else None,
            source_url=primary.url if primary else None,
            sources=meta.sources,
            tldr=points(out.tldr, "tldr"),
            management_commentary=points(out.management_commentary, "commentary"),
            guidance=points(out.guidance, "guidance"),
            segment_performance=segments,
            key_metrics=metrics,
            notable_qa=qa_items,
            risks=points(out.risks, "risks"),
            tone=tone,
            transcript=TranscriptInfo(
                pages=transcript.page_count,
                words=transcript.word_count,
                sha256=meta.transcript_sha256,
                ocr_pages=transcript.ocr_pages,
                warnings=transcript.warnings,
            ),
            provenance=Provenance(  # filled in properly by the caller
                prompt_versions={},
                models_used=[],
                llm_calls=0,
                tokens_in=0,
                tokens_out=0,
                chunks=0,
                notes_extracted=0,
                notes_grounded=0,
                notes_dropped=0,
                items_dropped=dropped,
                generated_at="",
                duration_s=0,
            ),
        )
        return summary, dropped


def summary_json(summary: CallSummary) -> str:
    return json.dumps(summary.model_dump(mode="json"), ensure_ascii=False, indent=2)
