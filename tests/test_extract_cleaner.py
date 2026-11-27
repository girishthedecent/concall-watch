from concall.extract.cleaner import clean_pages, normalize_line


def _page(n: int, body: list[str]) -> list[str]:
    return ["Acme Industries Limited", "October 17, 2026", "", *body, "", f"Page {n} of 5"]


def test_running_headers_footers_and_page_numbers_are_removed() -> None:
    pages = [
        _page(n, [f"Moderator: line {n} of the call.", "More speech here."]) for n in range(1, 6)
    ]
    doc = clean_pages(pages)
    text = "\n".join(line for _, line in doc.lines())
    assert "Acme Industries Limited" not in text
    assert "October 17, 2026" not in text
    assert "Page" not in text
    assert "Moderator: line 3 of the call." in text
    assert doc.removed["header_footer"] == 10
    assert doc.removed["page_number"] == 5


def test_title_text_keeps_the_header_for_metadata() -> None:
    doc = clean_pages([_page(n, ["Moderator: hello."]) for n in range(1, 4)])
    assert "October 17, 2026" in doc.title_text


def test_a_speaker_name_opening_many_pages_is_not_a_header() -> None:
    # Bare-name transcripts: the CEO's name opens many pages but at different line positions.
    pages = []
    for n in range(1, 7):
        filler = ["Some earlier sentence."] * (n % 3)
        pages.append(
            ["Acme Limited", *filler, "", "Kalpesh Goti", "Thank you for the question.", "", f"{n}"]
        )
    doc = clean_pages(pages)
    text = [line for _, line in doc.lines()]
    assert text.count("Kalpesh Goti") == 6
    assert "Acme Limited" not in text


def test_cover_letter_is_dropped_but_kept_for_metadata() -> None:
    cover = [
        "October 23, 2026",
        "The Listing Department, National Stock Exchange of India Limited",
        "Dear Sir/ Madam,",
        "Sub: Transcript of the Earnings call conducted on October 17, 2026",
        "Pursuant to Regulation 30 of the SEBI (Listing Obligations and Disclosure Requirements)",
        "Yours faithfully,",
    ]
    body = ["Moderator:", "Ladies and gentlemen, good day and welcome."]
    doc = clean_pages([cover, body, body])
    assert doc.pages[0].number == 2
    assert "conducted on October 17, 2026" in doc.cover_text
    assert doc.removed["cover_page"] == 1
    assert not doc.cover_only


def test_cover_only_document_keeps_its_text() -> None:
    cover = ["Dear Sir,", "Regulation 30 disclosure", "Yours faithfully,"]
    doc = clean_pages([cover])
    assert doc.cover_only
    assert doc.pages and "Dear Sir," in doc.pages[0].lines


def test_media_call_is_skipped_in_favour_of_earnings_call() -> None:
    media = ["Infosys Limited", "Media Conference Call", "Rishi Basu", "Welcome, journalists."]
    earnings = [
        "Infosys Limited",
        "Q2 FY27 Earnings Conference Call",
        "Moderator",
        "Welcome, analysts.",
    ]
    doc = clean_pages([media, media, earnings, ["Moderator", "Next question."]])
    assert [p.number for p in doc.pages] == [3, 4]
    assert any("several calls" in w for w in doc.warnings)


def test_signature_stamps_are_removed() -> None:
    doc = clean_pages(
        [["Moderator: hi.", "Digitally signed by A B", "Date: 2026.10.23", "22:41:18 +05'30'"]]
    )
    assert [line for _, line in doc.lines()] == ["Moderator: hi."]


def test_normalize_line_fixes_ligatures_and_spaces() -> None:
    assert normalize_line("Chief  Executive OƯicer  ") == "Chief Executive Officer"
    assert normalize_line("ﬁnancial") == "financial"


def test_participant_list_page_is_not_a_cover_letter() -> None:
    first = [
        "Acme Industries Limited",
        "Q2 FY27 Earnings Conference Call",
        "October 16, 2026",
        "CORPORATE PARTICIPANTS",
        "Mr. A. Rao - Managing Director",
        "Ms. B. Shah - Company Secretary and Compliance Officer",
    ]
    second = ["Moderator: Ladies and gentlemen, good day and welcome to the call."]
    doc = clean_pages([first, second])
    assert doc.removed["cover_page"] == 0
    assert "October 16, 2026" in doc.title_text
