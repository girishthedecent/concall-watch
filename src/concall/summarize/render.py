"""Markdown rendering of a CallSummary. Derived from the JSON only, so the two never disagree."""

from __future__ import annotations

from concall.summarize.schema import CallSummary, Evidence, Point

TONE_BAR = {-2: "▁", -1: "▂", 0: "▄", 1: "▆", 2: "█"}


class _Footnotes:
    """Numbers each distinct quote once and lists them at the end."""

    def __init__(self) -> None:
        self.items: list[Evidence] = []
        self._index: dict[str, int] = {}

    def refs(self, evidence: list[Evidence]) -> str:
        nums = []
        for ev in evidence:
            if ev.quote not in self._index:
                self.items.append(ev)
                self._index[ev.quote] = len(self.items)
            nums.append(self._index[ev.quote])
        return "".join(f"[^{n}]" for n in dict.fromkeys(nums))


def _bullets(points: list[Point], notes: _Footnotes) -> list[str]:
    return [f"- {p.text} {notes.refs(p.evidence)}" for p in points] or [
        "- _Nothing reported on the call._"
    ]


def render_markdown(s: CallSummary) -> str:
    notes = _Footnotes()
    ids = " · ".join(
        x
        for x in (
            f"NSE: {s.nse_symbol}" if s.nse_symbol else "",
            f"BSE: {s.scrip_code}" if s.scrip_code else "",
            s.sector or "",
        )
        if x
    )
    out = [
        f"# {s.company} — {s.quarter or 'Earnings call'}",
        "",
        f"**Call date:** {s.call_date or 'unknown'}  ",
        f"**{ids}**  " if ids else "",
        "**Sources:** " + ", ".join(f"[{src.exchange}]({src.url})" for src in s.sources)
        if s.sources
        else "",
        "",
        "## TL;DR",
        *_bullets(s.tldr, notes),
    ]
    if s.tone:
        out += [
            "",
            f"**Management tone:** {s.tone.label} ({s.tone.score:+d} on a −2…+2 scale) "
            f"{TONE_BAR[s.tone.score]} — {s.tone.rationale} {notes.refs(s.tone.evidence)}",
        ]
    out += ["", "## Key numbers", ""]
    if s.key_metrics:
        out += ["| Metric | Value | Period | Context |", "|---|---|---|---|"]
        for m in s.key_metrics:
            cells = [m.metric, m.value, m.period or "", f"{m.context} {notes.refs(m.evidence)}"]
            out.append("| " + " | ".join(c.replace("|", "/") for c in cells) + " |")
    else:
        out.append("_No specific figures were called out._")

    out += ["", "## Management commentary", *_bullets(s.management_commentary, notes)]
    out += ["", "## Guidance & outlook", *_bullets(s.guidance, notes)]
    out += ["", "## Segment performance"]
    out += [
        f"- **{seg.segment}:** {seg.notes} {notes.refs(seg.evidence)}"
        for seg in s.segment_performance
    ] or ["- _No segment-level discussion._"]
    out += ["", "## Notable Q&A"]
    for i, qa in enumerate(s.notable_qa, 1):
        asker = qa.asked_by + (f" ({qa.firm})" if qa.firm else "")
        out += [
            "",
            f"**{i}. {qa.question}** — _{asker}_ {notes.refs(qa.evidence[:1])}",
            "",
            f"> {qa.answer} — _{', '.join(qa.answered_by)}_ {notes.refs(qa.evidence[1:])}",
        ]
    if not s.notable_qa:
        out.append("- _No Q&A captured._")
    out += ["", "## Risks & concerns", *_bullets(s.risks, notes)]

    out += ["", "---", "", "### Evidence (verbatim from the transcript)", ""]
    for n, ev in enumerate(notes.items, 1):
        page = f", p. {ev.page}" if ev.page else ""
        out.append(f'[^{n}]: "{ev.quote}" — {ev.speaker} ({ev.role}{page})')

    p = s.provenance
    out += [
        "",
        f"<sub>Generated {p.generated_at} · models: {', '.join(p.models_used)} · "
        f"{p.chunks} chunks, {p.notes_grounded} grounded notes "
        f"({p.notes_dropped} dropped by verification, {p.items_dropped} summary points dropped) · "
        f"transcript {s.transcript.pages} pages / {s.transcript.words:,} words</sub>",
    ]
    return "\n".join(line for line in out if line is not None) + "\n"
