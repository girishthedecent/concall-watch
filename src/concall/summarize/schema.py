"""Schemas for the three steps.

ChunkNotes    what the model extracts from one chunk (map step)
ReduceOutput  how the model arranges the verified notes into a summary (reduce step);
              every item cites note ids, never raw text
CallSummary   the published summary; every item carries the verbatim quotes behind it
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

SCHEMA_VERSION = "1.0"

# Map step

FactCategory = Literal["commentary", "guidance", "segment", "metric", "risk"]


class ExtractedFact(BaseModel):
    category: FactCategory = Field(
        description=(
            "commentary = management's view of the quarter or business; guidance = forward-looking "
            "statement, target or plan; segment = how one business/vertical/geography did; "
            "metric = a specific number reported for a period; risk = a headwind, concern or "
            "uncertainty raised by anyone on the call."
        )
    )
    statement: str = Field(description="One self-contained sentence stating the fact faithfully.")
    quote: str = Field(
        description="A short passage (one or two sentences) copied character-for-character from "
        "the transcript that proves the statement. Never paraphrase or join separate passages."
    )
    segment: str | None = Field(
        default=None, description="Business segment / vertical / geography, if any."
    )
    metric: str | None = Field(
        default=None,
        description="Metric name for metric/guidance facts, e.g. 'Net interest margin'.",
    )
    value: str | None = Field(
        default=None,
        description="The value exactly as stated, with units, e.g. '3.4%', '₹1,240 crore'.",
    )
    period: str | None = Field(
        default=None, description="Period the value refers to, e.g. 'Q2 FY27', 'H1', 'FY28'."
    )


class ExtractedQA(BaseModel):
    question: str = Field(description="The analyst's question, summarised in one or two sentences.")
    answer: str = Field(
        description="Management's answer, summarised faithfully in one to three sentences."
    )
    question_quote: str = Field(description="Verbatim passage from the analyst's question.")
    answer_quote: str = Field(description="Verbatim passage from management's answer.")
    importance: int = Field(
        ge=1, le=5, description="5 = sharp question that moves the investment view."
    )


class ToneNote(BaseModel):
    polarity: int = Field(
        ge=-2, le=2, description="-2 very negative … 0 neutral … +2 very positive"
    )
    observation: str = Field(
        description="What this passage says about management's confidence or caution."
    )
    quote: str = Field(description="Verbatim passage supporting the observation.")


class ChunkNotes(BaseModel):
    facts: list[ExtractedFact]
    qa: list[ExtractedQA] = Field(default_factory=list)
    tone: list[ToneNote] = Field(default_factory=list)


# Reduce step


class CitedPoint(BaseModel):
    text: str
    evidence: list[str] = Field(description="Ids of the notes (F12, T3…) that support this point.")


class CitedSegment(BaseModel):
    segment: str
    notes: str
    evidence: list[str]


class CitedMetric(BaseModel):
    metric: str
    value: str
    period: str | None = None
    context: str = Field(description="One short clause of context (growth, comparison, driver).")
    evidence: list[str]


class ChosenQA(BaseModel):
    qa_id: str = Field(description="Id of the Q&A note (Q4…).")
    question: str
    answer: str


class ToneVerdict(BaseModel):
    score: int = Field(ge=-2, le=2)
    label: Literal["very cautious", "cautious", "balanced", "confident", "very confident"]
    rationale: str
    evidence: list[str]


class ReduceOutput(BaseModel):
    tldr: list[CitedPoint] = Field(description="3–5 points a busy analyst can read in 20 seconds.")
    management_commentary: list[CitedPoint]
    guidance: list[CitedPoint]
    segment_performance: list[CitedSegment]
    key_metrics: list[CitedMetric]
    notable_qa: list[ChosenQA]
    risks: list[CitedPoint]
    tone: ToneVerdict


# Published summary


class Evidence(BaseModel):
    quote: str
    speaker: str
    role: str
    page: int | None = None


class Point(BaseModel):
    text: str
    evidence: list[Evidence]


class SegmentNote(BaseModel):
    segment: str
    notes: str
    evidence: list[Evidence]


class KeyMetric(BaseModel):
    metric: str
    value: str
    period: str | None = None
    context: str
    evidence: list[Evidence]


class QAItem(BaseModel):
    question: str
    answer: str
    asked_by: str
    firm: str | None = None
    answered_by: list[str]
    evidence: list[Evidence]


class Tone(BaseModel):
    score: int = Field(ge=-2, le=2)
    label: str
    rationale: str
    evidence: list[Evidence]


class SourceRef(BaseModel):
    exchange: str
    url: str
    filed_at: str | None = None
    reference: str | None = None


class TranscriptInfo(BaseModel):
    pages: int
    words: int
    sha256: str | None = None
    ocr_pages: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class Provenance(BaseModel):
    schema_version: str = SCHEMA_VERSION
    prompt_versions: dict[str, str]
    models_used: list[str]
    llm_calls: int
    tokens_in: int
    tokens_out: int
    chunks: int
    notes_extracted: int
    notes_grounded: int
    notes_dropped: int
    items_dropped: int
    generated_at: str
    duration_s: float


class CallSummary(BaseModel):
    company: str
    nse_symbol: str | None
    scrip_code: str | None
    isin: str | None = None
    sector: str | None = None
    quarter: str | None
    call_date: str | None
    source: str | None
    source_url: str | None
    sources: list[SourceRef] = Field(default_factory=list)
    tldr: list[Point]
    management_commentary: list[Point]
    guidance: list[Point]
    segment_performance: list[SegmentNote]
    key_metrics: list[KeyMetric]
    notable_qa: list[QAItem]
    risks: list[Point]
    tone: Tone | None
    transcript: TranscriptInfo
    provenance: Provenance
