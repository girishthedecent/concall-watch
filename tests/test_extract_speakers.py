from concall.domain.models import Section, SpeakerRole
from concall.extract.speakers import same_person, split_turns


def _lines(*lines: str) -> list[tuple[int, str]]:
    return [(1, line) for line in lines]


INLINE = _lines(
    "MANAGEMENT: MR. SASHIDHAR JAGDISHAN – MANAGING DIRECTOR AND",
    "CHIEF EXECUTIVE OFFICER – HDFC BANK LIMITED",
    "MR. SRINIVASAN VAIDYANATHAN – CHIEF FINANCIAL OFFICER – HDFC BANK LIMITED",
    "",
    "Moderator:",
    "Ladies and gentlemen, good day. I now hand the conference over to Mr. Srinivasan",
    "Vaidyanathan, Chief Financial Officer. Thank you.",
    "",
    "Srinivasan Vaidyanathan: Thank you. Key highlights: deposits grew 18.8% year-",
    "on-year.",
    "",
    "Sashidhar Jagdishan:",
    "Note: this is a forward-looking statement. Total: 15% growth.",
    "",
    "Moderator:",
    "We will now begin the question-and-answer session. The first question is from the line of",
    "Piran Engineer from CITIC Securities. Please go ahead.",
    "",
    "Piran Engineer:",
    "What is the margin outlook?",
    "",
    "Srinivasan Vaidyanathan: We expect stable margins.",
)


def test_inline_labels_roles_and_sections() -> None:
    turns, warnings = split_turns(INLINE)
    speakers = [(t.speaker, t.role, t.section) for t in turns]
    assert speakers[0] == ("", SpeakerRole.UNKNOWN, Section.PREAMBLE)
    assert speakers[1:] == [
        ("Moderator", SpeakerRole.MODERATOR, Section.PREPARED_REMARKS),
        ("Srinivasan Vaidyanathan", SpeakerRole.MANAGEMENT, Section.PREPARED_REMARKS),
        ("Sashidhar Jagdishan", SpeakerRole.MANAGEMENT, Section.PREPARED_REMARKS),
        ("Moderator", SpeakerRole.MODERATOR, Section.QA),
        ("Piran Engineer", SpeakerRole.ANALYST, Section.QA),
        ("Srinivasan Vaidyanathan", SpeakerRole.MANAGEMENT, Section.QA),
    ]
    assert not warnings


def test_false_labels_stay_inside_the_speech() -> None:
    turns, _ = split_turns(INLINE)
    by_speaker: dict[str, str] = {}
    for t in turns:
        by_speaker.setdefault(t.speaker, t.text)
    # "Key highlights:", "Note:" and "Total:" are prose, not speakers.
    assert (
        "Key highlights: deposits grew 18.8% year-on-year." in by_speaker["Srinivasan Vaidyanathan"]
    )
    assert by_speaker["Sashidhar Jagdishan"].startswith("Note: this is")


def test_participant_titles_and_analyst_firms() -> None:
    turns, _ = split_turns(INLINE)
    aff = {t.speaker: t.affiliation for t in turns}
    assert aff["Piran Engineer"] == "CITIC Securities"
    assert aff["Sashidhar Jagdishan"] == "Managing Director and Chief Executive Officer"
    assert aff["Srinivasan Vaidyanathan"] == "Chief Financial Officer"


BARE = _lines(
    "CORPORATE PARTICIPANTS:",
    "Salil Parekh",
    "Chief Executive Officer and Managing Director",
    "",
    "Moderator",
    "Ladies and gentlemen, welcome to the earnings call. I now hand over to Salil Parekh.",
    "",
    "Salil Parekh",
    "Thank you. Revenue grew 1.5% in constant currency.",
    "",
    "Frontier",
    "AI",
    "",
    "Moderator",
    "We will now begin the question-and-answer session. The first question is from the line of",
    "Kumar Rakesh from BNP Paribas. Please go ahead.",
    "",
    "Kumar Rakesh",
    "How is the deal pipeline?",
    "",
    "Salil Parekh",
    "The pipeline is strong.",
)


def test_bare_name_format() -> None:
    turns, _ = split_turns(BARE)
    names = [(t.speaker, t.role) for t in turns if t.speaker]
    assert names == [
        ("Moderator", SpeakerRole.MODERATOR),
        ("Salil Parekh", SpeakerRole.MANAGEMENT),
        ("Moderator", SpeakerRole.MODERATOR),
        ("Kumar Rakesh", SpeakerRole.ANALYST),
        ("Salil Parekh", SpeakerRole.MANAGEMENT),
    ]
    # A one-word slide heading is part of the speech, not a speaker.
    assert "Frontier" in turns[2].text


def test_in_person_meet_host_introduces_analysts() -> None:
    lines = _lines(
        "Divya Gulati:", "Welcome to the analyst meet. Over to Anish.",
        "Anish Shah:", "Thank you, Divya. A strong quarter.",
        "Divya Gulati:", "We can begin with the Q&A session. We can start with Kapil of Nomura.",
        "Kapil:", "How is demand?",
        "Anish Shah:", "Demand is strong.",
        "Divya Gulati:", "Thanks. Gunjan, then Raghu.",
        "Gunjan:", "On tractors?",
        "Anish Shah:", "Flattish.",
        "Gunjan:", "And exports?",
        "Anish Shah:", "Growing.",
    )  # fmt: skip
    turns, _ = split_turns(lines)
    roles = {t.speaker: t.role for t in turns}
    assert roles["Kapil"] is SpeakerRole.ANALYST
    assert roles["Gunjan"] is SpeakerRole.ANALYST
    assert roles["Anish Shah"] is SpeakerRole.MANAGEMENT
    assert turns[2].section is Section.QA and turns[1].section is Section.PREPARED_REMARKS


def test_possessive_remarks_label_and_name_merging() -> None:
    lines = _lines(
        "Moderator:", "I now hand the conference over to Mr. Sandeep Bakhshi. Thank you.",
        "Mr. Bakhshi’s opening remarks:", "Good evening. Over to Anindya.",
        "Anindya’s opening remarks:", "Loan growth was strong.",
        "Moderator:", "The first question is from the line of Kunal Shah from Citi.",
        "Kunal Shah:", "On deposits?",
        "Anindya Banerjee:", "Deposits grew.",
    )  # fmt: skip
    turns, _ = split_turns(lines)
    assert [t.speaker for t in turns] == [
        "Moderator", "Sandeep Bakhshi", "Anindya Banerjee", "Moderator", "Kunal Shah", "Anindya Banerjee",
    ]  # fmt: skip


def test_paragraph_gap_mid_sentence_is_joined() -> None:
    turns, _ = split_turns(
        _lines(
            "Moderator:",
            "Deposits grew by 27.1% year-",
            "",
            "on-year at September",
            "",
            "30, 2026.",
        )
    )
    assert turns[0].text == "Deposits grew by 27.1% year-on-year at September 30, 2026."


def test_no_qa_is_reported() -> None:
    _, warnings = split_turns(
        _lines("Moderator:", "Hello.", "Anish Shah:", "Hi.", "Anish Shah:", "Bye.")
    )
    assert any("question-and-answer" in w for w in warnings)


def test_same_person() -> None:
    assert same_person("Mr. Bakhshi", "Sandeep Bakhshi")
    assert same_person("M. V. Narasimham", "M V Narasimham")
    assert not same_person("Kunal Shah", "Sandeep Shah")


def test_all_caps_labels_of_known_speakers() -> None:
    lines = [
        "MODERATOR: Good day. I now hand over to Mr. Rakesh Sharma. Over to you, sir.",
        "RAKESH SHARMA: Thank you. We had a good quarter across segments.",
        "MODERATOR: The first question is from the line of Kapil Singh from Nomura.",
        "KAPIL SINGH: What is the outlook on margins for the second half?",
        "RAKESH SHARMA: We expect margins to remain stable.",
    ]
    turns, _ = split_turns([(1, line) for line in lines])
    assert [(t.speaker, t.role) for t in turns] == [
        ("Moderator", SpeakerRole.MODERATOR),
        ("Rakesh Sharma", SpeakerRole.MANAGEMENT),
        ("Moderator", SpeakerRole.MODERATOR),
        ("Kapil Singh", SpeakerRole.ANALYST),
        ("Rakesh Sharma", SpeakerRole.MANAGEMENT),
    ]
