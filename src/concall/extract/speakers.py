"""Split clean transcript lines into speaker turns, with roles and sections.

Two label styles occur in real filings:
  inline  "Srinivasan Vaidyanathan: Okay. Thank you..."  /  "Moderator:" on its own line
  bare    "Rishi Basu" alone on a line, the speech in the next paragraph (no colon)

Capitalised text followed by a colon is common in speech too ("Key highlights: ..."), so a
label only counts when the name is known (participant list, the moderator's introductions or
hand-overs), is a generic label (Moderator, Operator...), or recurs as a label.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from concall.domain.models import Section, SpeakerRole, Turn

_HONORIFICS = {"mr", "ms", "mrs", "dr", "shri", "smt", "sir", "madam", "prof", "miss"}
_MODERATOR_NAMES = {"moderator", "operator", "coordinator", "conference operator"}
_GENERIC_NAMES = {
    "participant",
    "unidentified participant",
    "unidentified analyst",
    "unidentified speaker",
    "unidentified company representative",
    "management",
    "analyst",
    "speaker",
    "audience",
    "participant from the audience",
    "audience member",
}
# Words that make a "Label:" look like prose or a heading, never a person.
_NOT_NAME_WORDS = {
    "note",
    "disclaimer",
    "sub",
    "subject",
    "ref",
    "date",
    "time",
    "email",
    "e-mail",
    "tel",
    "fax",
    "website",
    "web",
    "weblink",
    "cin",
    "isin",
    "encl",
    "enclosure",
    "duration",
    "event",
    "limited",
    "ltd",
    "bank",
    "call",
    "conference",
    "transcript",
    "earnings",
    "participants",
    "journalists",
    "analysts",
    "page",
    "quarter",
    "results",
    "investor",
    "investors",
    "presentation",
    "highlights",
    "outlook",
    "guidance",
    "revenue",
    "margin",
    "margins",
    "segment",
    "total",
    "key",
    "summary",
    "agenda",
    "corporate",
    "media",
    "dear",
    "regd",
    "office",
    "registered",
    "for",
    "the",
    "and",
    "of",
    "q&a",
    "question",
    "answer",
    "questions",
    "answers",
    "thank",
    "thanks",
    "okay",
    "yes",
    "no",
    "so",
    "now",
    "first",
    "second",
    "third",
    "chairman",
    "director",
    "officer",
    "head",
    "president",
    "managing",
    "chief",
    "executive",
    "financial",
    "relations",
    "vice",
}
_PARTICLES = {"de", "da", "van", "von", "bin", "al", "del", "la", "le", "di", "du"}
_TOKEN = re.compile(r"^(?:[A-Z][a-zA-Z'’\-]*\.?|[A-Z]\.(?:[A-Z]\.)*)$")

_INLINE = re.compile(r"^(?P<label>[^:]{1,80}?)\s*:\s*(?P<rest>.*)$")
_AFFILIATION = re.compile(r"^(?P<name>.+?)\s*(?:[–—-]\s+(?P<aff1>.+)|\((?P<aff2>[^)]+)\))$")

# Participant lists: "MANAGEMENT: MR. X - CFO - BANK" or "Corporate Participants" then
# "Name" / "Title" pairs.
_PARTICIPANTS_HEAD = re.compile(
    r"^(?:management|corporate participants?|company participants?|participants? from (?:the )?"
    r"(?:company|management)|speakers?|panel(?:ists)?|executives?)\s*:?\s*(?P<rest>.*)$",
    re.I,
)
_ANALYST_HEAD = re.compile(
    r"^(?:analysts?|journalists|participants|investors?)\s*:?\s*(?P<rest>.*)$", re.I
)
_MODERATOR_HEAD = re.compile(r"^moderators?\s*:", re.I)
_HONORIFIC_NAME = re.compile(
    r"\b(?:MR|MS|MRS|DR|SHRI|SMT)\.?\s+(?P<name>[A-Z][A-Za-z.'’]*(?:\s+[A-Z][A-Za-z.'’]*){0,4}?)"
    r"\s*(?=[–—:,-]|$|\s{2,})",
    re.I,
)
_DESIGNATION = re.compile(
    r"\b(?:officer|director|chairman|chairperson|head|president|ceo|cfo|coo|cto|manager|founder|"
    r"executive|relations|secretary|partner|controller|treasurer|lead)\b",
    re.I,
)

_NAME_RX = r"(?P<name>[A-Z][\w.'’-]*(?:\s+[A-Z][\w.'’-]*){0,3})"
_HONOR_RX = r"(?:(?:Mr|Ms|Mrs|Dr|Shri)\.?\s+)?"
_FIRM_RX = (
    r"(?:\s+(?:from|of|with)\s+(?P<firm>(?:[^.?!]|\.(?=\S))+?))?"
    r"\s*(?:[.?!,]|\s+[Pp]lease\b|\s+and\b|$)"
)
_INTRO = re.compile(
    r"\b(?:question|questions|query),?\s+(?:which\s+)?(?:is\s+|comes\s+|will\s+be\s+)?(?:from|by)\s+"
    r"(?:the\s+line\s+of\s+)?"
    + _HONOR_RX
    + _NAME_RX
    + _FIRM_RX
    # In-person meets: "We can start with Kapil of Nomura."
    + r"|\b(?:start|begin|continue)\s+with\s+"
    + _HONOR_RX
    + _NAME_RX.replace("name", "name2")
    + _FIRM_RX.replace("firm", "firm2")
)
_HANDOVER = re.compile(
    r"\b(?:hand|handing|pass|passing|turn|turning)\s+(?:the\s+)?(?:conference|call|floor|line|"
    r"session|proceedings|mic)?\s*(?:back\s+)?over\s+to\s+(?:our\s+)?"
    + _HONOR_RX
    + _NAME_RX
    + r"(?:,|\s+from\s+(?P<firm>[^.,]+)|\.|\s|$)"
)
_BROKER = re.compile(
    r"securities|capital|research|broking|markets|investments?|advisors?|equities|"
    r"wealth|asset management|institutional|stock ?brok",
    re.I,
)
_QA_PHRASE = re.compile(
    r"question[- ]and[- ]answer|q\s*&\s*a\s+session|first question|begin (?:the |with the )?"
    r"(?:question|q\s*&\s*a)|open (?:the |up the )?(?:floor|line|lines|call|session) (?:for|to) "
    r"(?:the )?(?:questions|q\s*&\s*a)|take (?:the )?first question|move (?:on )?to (?:the )?"
    r"(?:q\s*&\s*a|question)",
    re.I,
)
_QA_START_ANY = re.compile(
    r"\b(?:we can|we could|let's|let us|we will now|we'll now|we shall now|we now|now we|"
    r"i will now|i'll now|we would now)\s+(?:begin|start|open|move|go|take|proceed)\b[^.?!]{0,60}?"
    r"\b(?:q\s*&\s*a|questions?|question-and-answer)",
    re.I,
)
_POSSESSIVE_REMARKS = re.compile(
    r"^(?P<name>.+?)['’]s\s+(?:opening|closing|concluding|initial)\s+(?:remarks|comments|address)$",
    re.I,
)
_GREETING = re.compile(r"ladies and gentlemen|good (?:morning|afternoon|evening|day)\b", re.I)


def name_key(name: str) -> str:
    tokens = re.sub(r"[.,'’]", " ", name).lower().split()
    return " ".join(t for t in tokens if t not in _HONORIFICS)


def same_person(a: str, b: str) -> bool:
    ka, kb = name_key(a).split(), name_key(b).split()
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    sa, sb = {t for t in ka if len(t) > 1}, {t for t in kb if len(t) > 1}
    if not sa or not sb:
        return False
    shared = sa & sb
    return (sa <= sb or sb <= sa) and any(len(t) >= 4 for t in shared)


def _name_like(label: str, *, max_tokens: int = 6) -> bool:
    tokens = label.split()
    if not 1 <= len(tokens) <= max_tokens or any(ch.isdigit() for ch in label):
        return False
    words = [t.strip(".,").lower() for t in tokens]
    if any(w in _NOT_NAME_WORDS for w in words):
        return False
    if tokens[-1].endswith(("'s", "’s")):
        return False  # "Dr. Reddy's:" is a company heading, not a person
    letters = [t for t in tokens if any(c.isalpha() for c in t)]
    # ALL-CAPS multi-word labels are participant-list headings ("MANAGEMENT: MR. X"), not turns.
    if len(letters) > 1 and all(t.isupper() for t in letters) and sum(len(t) for t in letters) > 6:
        return False
    return all(_TOKEN.match(t) or t.lower() in _PARTICLES for t in tokens)


def _display(label: str) -> str:
    label = re.sub(r"\s+", " ", label).strip(" .")
    if label.isupper() and len(label) > 4:
        label = label.title()
    return label


@dataclass(slots=True)
class _Roster:
    management: dict[str, str | None] = field(default_factory=dict)  # name -> title
    analysts: dict[str, str | None] = field(default_factory=dict)  # name -> firm
    participant_lines: set[int] = field(default_factory=set)  # indexes inside the lists

    def find(self, name: str) -> tuple[SpeakerRole, str | None] | None:
        for known, firm in self.analysts.items():
            if same_person(name, known):
                return SpeakerRole.ANALYST, firm
        for known, title in self.management.items():
            if same_person(name, known):
                return SpeakerRole.MANAGEMENT, title
        return None

    def knows(self, name: str) -> bool:
        return self.find(name) is not None


def _clean_firm(firm: str | None) -> str | None:
    if not firm:
        return None
    firm = re.sub(r"\s+[Pp]lease\b.*$", "", firm).strip(" .,;")
    firm = re.sub(r"^the\s+", "", firm, flags=re.I)
    return firm or None


_HONORIFIC_START = re.compile(r"\b(?:MR|MS|MRS|DR|SHRI|SMT)\.?\s+(?=[A-Z])", re.I)
_SMALL_WORDS = {"and", "of", "the", "for", "in", "at", "to"}


def _tidy(text: str) -> str:
    """Participant lists are often in capitals; make names and titles readable."""
    text = re.sub(r"\s+", " ", text).strip(" –—:,-")
    if text.isupper():
        words = text.title().split()
        text = " ".join(
            w.lower() if i and w.lower() in _SMALL_WORDS else w for i, w in enumerate(words)
        )
    return text


def _clean_name(name: str) -> str:
    """Cut a captured name at sentence punctuation: "Anindya. Anindya’s" -> "Anindya"."""
    out: list[str] = []
    for token in name.split():
        if token.endswith(("’s", "'s")):
            break
        if token.endswith(".") and len(token) > 3 and token[:-1].lower() not in _HONORIFICS:
            out.append(token[:-1])
            break
        out.append(token)
    return " ".join(out)


def _parse_people(entries: list[str], role: SpeakerRole, roster: _Roster) -> None:
    target = roster.management if role is SpeakerRole.MANAGEMENT else roster.analysts
    joined = " ".join(e for e in entries if e)
    starts = [m.start() for m in _HONORIFIC_START.finditer(joined)]
    if starts:
        # "MR. X - MANAGING DIRECTOR AND CEO - HDFC BANK LIMITED MR. Y - CFO - ..."
        for a, b in zip(starts, [*starts[1:], len(joined)], strict=True):
            segment = _HONORIFIC_START.sub("", joined[a:b], count=1)
            parts = [p.strip() for p in re.split(r"\s+[–—-]\s+|:|,|\s[–—]", segment) if p.strip()]
            if not parts or not _name_like(_tidy(parts[0]), max_tokens=5):
                continue
            title_parts = [p for p in parts[1:] if not re.search(r"\b(?:limited|ltd)\b", p, re.I)]
            target.setdefault(_tidy(parts[0]), _tidy(", ".join(title_parts)) or None)
        return
    # "Dilip Shanghvi" / "Chairman, Sun Pharmaceutical Industries Ltd." pairs.
    lines = [e for e in entries if e]
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if not (_name_like(line, max_tokens=4) and len(line.split()) >= 2):
            continue
        if role is SpeakerRole.MANAGEMENT and _DESIGNATION.search(nxt):
            target.setdefault(_tidy(line), nxt)
        elif role is SpeakerRole.ANALYST:
            target.setdefault(_tidy(line), None if _name_like(nxt) else nxt or None)


def _read_participants(lines: list[tuple[int, str]], roster: _Roster) -> None:
    """Names from the participant lists at the top of the transcript."""
    mode: SpeakerRole | None = None
    groups: list[tuple[SpeakerRole, list[str]]] = []
    for i, (_, line) in enumerate(lines[:400]):
        if not line:
            if mode is not None:
                groups[-1][1].append("")
            continue
        if mode is None and _GREETING.search(line):
            break
        head = _PARTICIPANTS_HEAD.match(line)
        analyst_head = _ANALYST_HEAD.match(line)
        if _MODERATOR_HEAD.match(line) and mode is not None and line.isupper():
            mode = None
            roster.participant_lines.add(i)
            continue
        if head and (line.isupper() or not head.group("rest") or head.group("rest").isupper()):
            mode, line = SpeakerRole.MANAGEMENT, head.group("rest")
            groups.append((mode, []))
        elif analyst_head and (line.isupper() or not analyst_head.group("rest")):
            mode, line = SpeakerRole.ANALYST, analyst_head.group("rest")
            groups.append((mode, []))
        elif mode is None:
            continue
        elif _GREETING.search(line) or (
            (lab := _INLINE.match(line)) and not line.isupper() and _name_like(lab["label"])
        ):
            break  # the call itself has started
        roster.participant_lines.add(i)
        groups[-1][1].append(line)
    for role, entries in groups:
        _parse_people(entries, role, roster)


def _read_mentions(full_text: str, roster: _Roster) -> None:
    """Analysts from the moderator's introductions; management from hand-overs."""
    for m in _INTRO.finditer(full_text):
        name = m.group("name") or m.group("name2")
        firm = m.group("firm") or m.group("firm2")
        if m.group("name2") and not firm:
            continue  # "start with the outlook" - only trust this form when a firm is named
        name = _clean_name(name)
        if _name_like(name, max_tokens=4) and name_key(name) not in _MODERATOR_NAMES:
            firm = _clean_firm(firm)
            known = next((k for k in roster.analysts if same_person(k, name)), None)
            if known is None:
                roster.analysts[_display(name)] = firm
            elif roster.analysts[known] is None and firm:
                roster.analysts[known] = firm
    for m in _HANDOVER.finditer(full_text):
        name = _clean_name(m.group("name"))
        if not _name_like(name, max_tokens=4) or roster.knows(name):
            continue
        firm = _clean_firm(m.group("firm"))
        if firm and _BROKER.search(firm):
            roster.analysts.setdefault(_display(name), firm)  # a brokerage hosting the call
        else:
            roster.management.setdefault(_display(name), None)


@dataclass(slots=True)
class _Label:
    name: str
    affiliation: str | None
    rest: str
    # Structure alone makes it a speaker: "X’s opening remarks:", or a full name followed by a
    # colon on a line of its own (prose doesn't put "Tara Ganatra:" alone on a line).
    strong: bool = False


def _inline_label(line: str) -> _Label | None:
    m = _INLINE.match(line)
    if not m:
        return None
    label = m.group("label").strip()
    possessive = _POSSESSIVE_REMARKS.match(label)
    if possessive:
        label = possessive.group("name")
    affiliation = None
    am = _AFFILIATION.match(label)
    if am and _name_like(am.group("name")):
        label, affiliation = am.group("name"), (am.group("aff1") or am.group("aff2"))
    # Some transcripts print every label in capitals ("RAKESH SHARMA: Thank you"). Such a label
    # looks like a participant-list heading, so it only counts when the name is known or recurs.
    caps = False
    if not (_name_like(label) or name_key(label) in _MODERATOR_NAMES | _GENERIC_NAMES):
        if not (label.isupper() and _name_like(label.title())):
            return None
        caps = True
    rest = m.group("rest").strip()
    strong = not caps and (bool(possessive) or (not rest and len(name_key(label).split()) >= 2))
    return _Label(_display(label), affiliation, rest, strong)


def _join(lines: list[str]) -> str:
    out = ""
    for line in lines:
        if not out:
            out = line
        elif out.endswith("-") and len(out) > 1 and out[-2].isalnum():
            out += line  # "year-" + "on-year": a word split across lines keeps its hyphen
        else:
            out += " " + line
    return out


_SENTENCE_END = (".", "?", "!", ":", "”", '"', ")", "…")


@dataclass(slots=True)
class _Draft:
    speaker: str
    affiliation: str | None
    page: int
    paragraphs: list[list[str]] = field(default_factory=lambda: [[]])
    pending_break: bool = False
    keep_lines: bool = False  # the preamble (titles, participant lists) isn't prose

    def add(self, line: str) -> None:
        if not line:
            self.pending_break = bool(self.paragraphs[-1])
            return
        last = self.paragraphs[-1]
        if self.pending_break:
            self.pending_break = False
            # Some PDFs space lines unevenly, so a gap can fall mid-sentence ("year-" / gap /
            # "on-year"). Only start a new paragraph when the previous one ended a sentence.
            continues = not last[-1].endswith(_SENTENCE_END) or line[:1].islower()
            if not continues:
                self.paragraphs.append([])
        self.paragraphs[-1].append(line)

    def text(self) -> str:
        if self.keep_lines:
            return "\n".join(line for p in self.paragraphs for line in p)
        return "\n".join(_join(p) for p in self.paragraphs if p)


def split_turns(lines: list[tuple[int, str]]) -> tuple[list[Turn], list[str]]:
    """Build turns from (page, line) pairs. Returns the turns and any warnings."""
    warnings: list[str] = []
    roster = _Roster()
    _read_participants(lines, roster)
    _read_mentions(" ".join(line for _, line in lines if line), roster)

    # Pass 1: how often each candidate label occurs, to accept recurring unknown names.
    inline_counts: Counter[str] = Counter()
    bare_counts: Counter[str] = Counter()
    for i, (_, line) in enumerate(lines):
        if not line or i in roster.participant_lines:
            continue
        label = _inline_label(line)
        if label:
            inline_counts[name_key(label.name)] += 1
        elif _bare_candidate(lines, i):
            bare_counts[name_key(line)] += 1

    def accepted(name: str, counts: Counter[str], *, bare: bool = False) -> bool:
        key = name_key(name)
        if key in _MODERATOR_NAMES or key in _GENERIC_NAMES:
            return True
        if roster.knows(name):
            return True
        # A lone capitalised word on its own line is usually a slide heading ("Frontier").
        return counts[key] >= 2 and (not bare or len(key.split()) >= 2)

    # Pass 2: walk the lines and cut turns at accepted labels.
    drafts: list[_Draft] = []
    preamble = _Draft("", None, lines[0][0] if lines else 1, keep_lines=True)
    current = preamble
    for i, (page, line) in enumerate(lines):
        in_lists = i in roster.participant_lines
        label = None if in_lists or not line else _inline_label(line)
        if label and (label.strong or accepted(label.name, inline_counts)):
            current = _Draft(label.name, label.affiliation, page)
            drafts.append(current)
            if label.rest:
                current.add(label.rest)
            continue
        if (
            line
            and _bare_candidate(lines, i)
            and (not in_lists or name_key(line) in _MODERATOR_NAMES)
            and accepted(line, bare_counts, bare=True)
        ):
            current = _Draft(_display(line), None, page)
            drafts.append(current)
            continue
        current.add(line)

    turns = _build_turns(drafts, roster)
    qa_start = _resolve_roles_and_sections(turns, roster)
    if qa_start is None and turns:
        warnings.append("No question-and-answer section detected.")

    pre_text = preamble.text()
    if pre_text:
        turns.insert(
            0, Turn("", SpeakerRole.UNKNOWN, pre_text, Section.PREAMBLE, None, preamble.page)
        )
    if len({t.speaker for t in turns if t.speaker}) < 2:
        warnings.append("Fewer than two speakers found; this may not be a call transcript.")
    return turns, warnings


def _bare_candidate(lines: list[tuple[int, str]], i: int) -> bool:
    """A short name alone on its line, starting a paragraph, with text after it."""
    page, line = lines[i]
    if ":" in line or line.endswith((".", ",", "?", "!", ";")) or len(line) > 50:
        return False
    if not (_name_like(line, max_tokens=5) or name_key(line) in _MODERATOR_NAMES):
        return False
    prev_page, prev = lines[i - 1] if i > 0 else (page, "")
    starts_paragraph = not prev or prev_page != page
    nxt = next((ln for _, ln in lines[i + 1 : i + 3] if ln), "")
    return starts_paragraph and bool(nxt)


def _canonical_names(speakers: list[str], roster: _Roster) -> dict[str, str]:
    """Map short labels to the one fuller name they unambiguously refer to ("Anindya" ->
    "Anindya Banerjee"), so one person isn't counted as two speakers."""
    pool = {*speakers, *roster.management, *roster.analysts}
    mapping: dict[str, str] = {}
    for speaker in set(speakers):
        size = len(name_key(speaker).split())
        longer = {p for p in pool if len(name_key(p).split()) > size and same_person(speaker, p)}
        if len({name_key(p) for p in longer}) == 1:
            mapping[speaker] = max(longer, key=lambda p: (p in speakers, len(p)))
    return mapping


def _build_turns(drafts: list[_Draft], roster: _Roster) -> list[Turn]:
    kept = [(d, d.text()) for d in drafts]
    kept = [(d, text) for d, text in kept if text]  # labels that ran straight into the next
    canonical = _canonical_names([d.speaker for d, _ in kept], roster)
    return [
        Turn(
            canonical.get(d.speaker, d.speaker),
            SpeakerRole.UNKNOWN,
            text,
            Section.PREPARED_REMARKS,
            d.affiliation,
            d.page,
        )
        for d, text in kept
    ]


def _known_role(speaker: str, roster: _Roster) -> tuple[SpeakerRole, str | None] | None:
    key = name_key(speaker)
    if key in _MODERATOR_NAMES:
        return SpeakerRole.MODERATOR, None
    if key in {"management", "unidentified company representative"}:
        return SpeakerRole.MANAGEMENT, None
    if key in {"analyst", "unidentified analyst"}:
        return SpeakerRole.ANALYST, None
    return roster.find(speaker)


def _opens_qa(turn: Turn, role: SpeakerRole | None) -> bool:
    if role is SpeakerRole.ANALYST:
        return False
    if role is SpeakerRole.MODERATOR and _QA_PHRASE.search(turn.text):
        return True
    return bool(_QA_START_ANY.search(turn.text) or _INTRO.search(turn.text))


def _resolve_roles_and_sections(turns: list[Turn], roster: _Roster) -> int | None:
    """Give every turn a role and a section. Returns the index where Q&A starts, if any."""
    resolved: dict[str, tuple[SpeakerRole, str | None]] = {}
    for t in turns:
        key = name_key(t.speaker)
        if key not in resolved and (found := _known_role(t.speaker, roster)):
            resolved[key] = found

    def role_of(t: Turn) -> SpeakerRole | None:
        return resolved.get(name_key(t.speaker), (None, None))[0]

    # Q&A starts at the last "let's take questions" before the first known analyst speaks
    # (a CFO may say "we'll open it up for questions" a minute before the host actually does).
    first_analyst = next(
        (i for i, t in enumerate(turns) if role_of(t) is SpeakerRole.ANALYST), None
    )
    openers = [i for i, t in enumerate(turns) if i > 0 and _opens_qa(t, role_of(t))]
    qa_start: int | None
    if first_analyst is not None:
        before = [i for i in openers if i <= first_analyst]
        if before:
            qa_start = before[-1]
        else:
            prev_mod = (
                first_analyst > 0 and role_of(turns[first_analyst - 1]) is SpeakerRole.MODERATOR
            )
            qa_start = first_analyst - 1 if prev_mod else first_analyst
    else:
        qa_start = openers[0] if openers else None

    # Whoever opened Q&A (a moderator, or an IR head at in-person meets) hands the floor to
    # each questioner, so an unknown speaker right after them is asking.
    hosts = {name_key(t.speaker) for t in turns if role_of(t) is SpeakerRole.MODERATOR}
    if qa_start is not None:
        hosts.add(name_key(turns[qa_start].speaker))
    host_text = " ".join(
        t.text
        for i, t in enumerate(turns)
        if qa_start is not None and i >= qa_start and name_key(t.speaker) in hosts
    ).lower()

    for i, t in enumerate(turns):
        key = name_key(t.speaker)
        if key in resolved or key in _GENERIC_NAMES:
            continue
        prev_key = name_key(turns[i - 1].speaker) if i else ""
        prev_role = resolved.get(prev_key, (None, None))[0] if i else None
        if qa_start is None or i < qa_start:
            resolved[key] = (SpeakerRole.MANAGEMENT, None)
        elif prev_key in hosts or re.search(rf"\b{re.escape(key)}\b", host_text):
            resolved[key] = (SpeakerRole.ANALYST, None)
        elif prev_role in (SpeakerRole.ANALYST, SpeakerRole.MANAGEMENT):
            resolved[key] = (SpeakerRole.MANAGEMENT, None)

    for i, t in enumerate(turns):
        role, extra = resolved.get(name_key(t.speaker), (SpeakerRole.UNKNOWN, None))
        t.role = role
        if t.affiliation is None:
            t.affiliation = extra
        t.section = (
            Section.QA if qa_start is not None and i >= qa_start else Section.PREPARED_REMARKS
        )
    return qa_start
