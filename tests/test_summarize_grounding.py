from concall.domain.models import Section, SpeakerRole, Turn
from concall.summarize.chunker import Chunk, chunk_turns
from concall.summarize.grounding import NormalisedChunk, numbers_in, unsupported_numbers

CFO = Turn(
    "Srinivasan Vaidyanathan", SpeakerRole.MANAGEMENT, "", Section.PREPARED_REMARKS, "CFO", 3
)


def _chunk(*turns: Turn) -> Chunk:
    chunk = Chunk(index=0, section=Section.PREPARED_REMARKS)
    for t in turns:
        chunk.add(t)
    return chunk


def _turn(
    text: str, speaker: str = "Srinivasan Vaidyanathan", role: SpeakerRole = SpeakerRole.MANAGEMENT
) -> Turn:
    return Turn(speaker, role, text, Section.PREPARED_REMARKS, None, 3)


def test_exact_quote_is_found_and_attributed_to_its_turn() -> None:
    chunk = _chunk(
        _turn("Good evening everyone.", "Moderator", SpeakerRole.MODERATOR),
        _turn("Our net interest margin for the quarter was 3.4% on total assets, up from 3.3%."),
    )
    hit = NormalisedChunk(chunk).align(
        "net interest margin for the quarter was 3.4% on total assets", 88
    )
    assert hit is not None
    assert hit.score == 100
    assert hit.turn is not None and hit.turn.speaker == "Srinivasan Vaidyanathan"


def test_near_quote_is_replaced_by_the_exact_source_text() -> None:
    # Models "fix" curly quotes, spacing and small words; the stored quote must be the original.
    chunk = _chunk(_turn("We’ve  seen deposit growth of 18.8 % year-on-year, which is healthy."))
    hit = NormalisedChunk(chunk).align(
        "We've seen deposit growth of 18.8% year on year, which is healthy", 88
    )
    assert hit is not None
    assert hit.quote.startswith("We’ve  seen deposit growth")
    assert hit.quote in chunk.text


def test_invented_quote_is_rejected() -> None:
    chunk = _chunk(_turn("Credit costs were stable at 0.5% and asset quality remains robust."))
    assert (
        NormalisedChunk(chunk).align("We expect margins to expand by 50 basis points next year", 88)
        is None
    )


def test_too_short_quote_proves_nothing() -> None:
    chunk = _chunk(_turn("Revenue grew 12%."))
    assert NormalisedChunk(chunk).align("grew", 88) is None


def test_numbers_must_appear_in_the_evidence() -> None:
    evidence = "Deposits grew 18.8% to ₹27,10,000 crore, and CASA was 34%."
    assert unsupported_numbers("Deposits grew 18.8%", evidence) == set()
    assert unsupported_numbers("Deposits of ₹2710000 crore", evidence) == set()  # commas normalised
    assert unsupported_numbers("CASA ratio improved to 36%", evidence) == {"36"}
    # Period labels and years describe *when*, not *what*; they're not checked.
    assert (
        unsupported_numbers("In Q2 FY27 deposits grew 18.8% as of September 2026", evidence)
        == set()
    )
    # ...but a bare four-digit number is a figure, and a figure must be in the evidence.
    assert unsupported_numbers("capex of Rs 2050 crore", "capex of Rs 1,500 crore") == {"2050"}
    assert unsupported_numbers("raised $5M", "raised $3M") == {"5"}


def test_number_normalisation() -> None:
    assert numbers_in("margin 18.80% vs 1,240.50 and 3") == {"18.8", "1240.5", "3"}


def test_chunks_break_between_turns_and_between_sections() -> None:
    remarks = [_turn("word " * 900) for _ in range(6)]
    qa = [
        Turn("Analyst", SpeakerRole.ANALYST, "question " * 300, Section.QA, "Firm"),
        Turn("CEO", SpeakerRole.MANAGEMENT, "answer " * 600, Section.QA),
    ] * 4
    chunks = chunk_turns(remarks + qa, target_tokens=2000, max_tokens=3000)
    assert all(c.tokens <= 3000 + 50 for c in chunks)
    assert {c.section for c in chunks} == {Section.PREPARED_REMARKS, Section.QA}
    assert all(len({s.turn.section for s in c.spans}) == 1 for c in chunks)
    # Every turn's text is in exactly one chunk and in order.
    joined = "".join(s.turn.text for c in chunks for s in c.spans)
    assert joined == "".join(t.text for t in remarks + qa)


def test_preamble_is_not_summarised() -> None:
    turns = [
        Turn("Disclaimer", SpeakerRole.UNKNOWN, "Safe harbour text " * 10, Section.PREAMBLE),
        _turn("Hello"),
    ]
    chunks = chunk_turns(turns)
    assert len(chunks) == 1 and "Safe harbour" not in chunks[0].text


def test_one_huge_turn_is_split_at_sentences() -> None:
    long = " ".join(f"Sentence number {i} talks about the business." for i in range(2000))
    chunks = chunk_turns([_turn(long)], target_tokens=1000, max_tokens=2000)
    assert len(chunks) > 1
    assert all(c.tokens <= 2100 for c in chunks)


def test_numbers_glued_to_letters_are_read_whole() -> None:
    assert numbers_in("PAT was Rs1,240 crore") == {"1240"}
    assert numbers_in("INR500 crore") == {"500"}
    # A made-up 240 must not be backed by "Rs1,240".
    assert unsupported_numbers("PAT of 240 crore", "PAT was Rs1,240 crore") == {"240"}


def test_glued_period_labels_are_not_figures() -> None:
    assert numbers_in("Q2FY27 and H1FY27 and 9MFY26") == set()
    assert numbers_in("guidance for FY2026-27 and FY26-27, FY27E") == set()
    assert unsupported_numbers("margin of 7%", "In Q2FY27 margin was 18%") == {"7"}


def test_words_that_start_like_months_dont_hide_figures() -> None:
    assert numbers_in("sales decreased 2000 units") == {"2000"}
    assert numbers_in("revenue in September 2026") == set()


def test_quote_starting_inside_a_number_is_widened_to_the_whole_number() -> None:
    chunk = _chunk(_turn("EBITDA margin of 12.5% and revenue of Rs 1,240 crore in the quarter."))
    hit = NormalisedChunk(chunk).align("5% and revenue of Rs 1,240 crore in the quarter", 88)
    assert hit is not None
    assert hit.quote.startswith("12.5% and revenue")


def test_offsets_survive_characters_that_normalise_longer() -> None:
    chunk = _chunk(_turn("Well… so… the year was fine… Our revenue grew 12% in the quarter."))
    hit = NormalisedChunk(chunk).align("Our revenue grew 12% in the quarter", 88)
    assert hit is not None
    assert hit.quote == "Our revenue grew 12% in the quarter"


def test_long_unbroken_turn_still_fits_the_chunk_limit() -> None:
    text = "word " * 20_000  # no sentence or paragraph breaks at all
    chunks = chunk_turns([_turn(text)], target_tokens=1000, max_tokens=1500)
    assert len(chunks) > 1
    assert all(c.tokens <= 1500 for c in chunks)
