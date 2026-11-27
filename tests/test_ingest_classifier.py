"""Classifier table built from real NSE/BSE filings seen in Oct-Nov 2026."""

import pytest

from concall.domain.models import FilingKind as K
from concall.ingest.classifier import classify, is_concall_related

NSE_CAT = "Analysts/Institutional Investor Meet/Con. Call Updates"
XBRL_CAT = "Analyst/Investor Meet Para A-XBRL"
BSE_SUB_OUT = "Announcement under Regulation 30 (LODR)-Analyst / Investor Meet - Outcome"
BSE_SUB_INT = "Announcement under Regulation 30 (LODR)-Analyst / Investor Meet - Intimation"

CASES = [
    # transcripts
    (
        (
            "Transcript",
            NSE_CAT,
            "HDFCBANK_23102026224657_SEintimationTranscriptofearningscall17oct2026.pdf",
        ),
        K.TRANSCRIPT,
    ),
    (("Transcript", NSE_CAT, "OMINFRAL_26112026150304_transcript.pdf"), K.TRANSCRIPT),
    (
        ("Transcript", NSE_CAT, "PRECAMS_26112026145226_PCL_-_Transcript_Audio_Call_-_Q2.pdf"),
        K.TRANSCRIPT,
    ),
    (
        (
            "Transcript",
            NSE_CAT,
            "DRREDDY_29102026225525_SE_Intimation_Transcript_of_earning_call_recordings_signed.pdf",
        ),
        K.TRANSCRIPT,
    ),
    (
        (
            "'Earnings Call Transcript'.",
            "Updates",
            "Infosys_28102026173824_SE_filing_Earnings_call_transcript.pdf",
        ),
        K.TRANSCRIPT,
    ),
    (
        (
            "transcript of the call with media and of earnings call with analysts and investors on the financial results for the quarter",
            NSE_CAT,
        ),
        K.TRANSCRIPT,
    ),
    (("Transcript of M&M Analyst Meet Q2F27", NSE_CAT), K.TRANSCRIPT),
    (
        (
            "Revised Transcript of Analyst and Institutional Earning Call dated November 18, 2026",
            NSE_CAT,
        ),
        K.TRANSCRIPT,
    ),
    (
        (
            "Transcript of Earning Conference Call held on Monday, November 23rd, 2026 at 04:30. P.M. (IST).",
            NSE_CAT,
        ),
        K.TRANSCRIPT,
    ),
    (("Transcripts - earnings or quarterly calls", XBRL_CAT), K.TRANSCRIPT),
    (("Transcripts - earnings or quarterly calls",), K.TRANSCRIPT),
    (
        (
            "Transcript of Earnings Call in relation to the unaudited standalone and consolidated financial results of the HDFC Bank Limited",
            BSE_SUB_OUT,
        ),
        K.TRANSCRIPT,
    ),
    # audio
    (
        (
            "Link of Recording",
            NSE_CAT,
            "HDFCBANK_17102026220738_SEintimation-RECORDING-17oct2026.pdf",
        ),
        K.AUDIO,
    ),
    (
        (
            "Link of Audio-Video recording of M&M Analyst Meet Q2FY27 Earnings Conference Call",
            NSE_CAT,
        ),
        K.AUDIO,
    ),
    (
        ("Audio Recording of the investors' call held on 27th October 2026.", "General Updates"),
        K.AUDIO,
    ),
    (
        (
            "link of audio recording of the call with media and of earnings call with analysts and investors",
            NSE_CAT,
        ),
        K.AUDIO,
    ),
    (
        (
            "Audio Recording of Earnings Call in relation to the unaudited standalone and consolidated financial results",
            BSE_SUB_OUT,
        ),
        K.AUDIO,
    ),
    # schedules
    (
        ("Schedule of meet", NSE_CAT, "TCS_CORPCS_09112026171125_SEIntimation_signed.pdf"),
        K.SCHEDULE,
    ),
    (("Intimation of schedule of Analyst / Institutional Investors Meeting", NSE_CAT), K.SCHEDULE),
    (("Schedule of Analyst Meet Q2F27", NSE_CAT), K.SCHEDULE),
    (
        ("Investor meet", NSE_CAT, "AmitDodani_05112026191034_UpcomingAnalystMeet12112026.pdf"),
        K.SCHEDULE,
    ),
    (
        (
            "Earnings call on financial results for the quarter and six months ended September 30, 2026.",
            NSE_CAT,
        ),
        K.SCHEDULE,
    ),
    (("Schedule of Analysts or Institutional Investors Meet", XBRL_CAT), K.SCHEDULE),
    # notices of an upcoming webcast/audio conference are schedules, not recordings
    (("Intimation of Earnings Call and Webcast", NSE_CAT), K.SCHEDULE),
    (("Schedule of Analyst Meet - the call will be webcast live", NSE_CAT), K.SCHEDULE),
    (("Intimation of Investor Call (audio and video conference)", NSE_CAT), K.SCHEDULE),
    (("Intimation - audio recording of the earnings call", NSE_CAT), K.AUDIO),
    (
        (
            "Intimation of Schedule of Analyst/Institutional Investor Meetings under Regulation 30 of the SEBI",
            BSE_SUB_INT,
        ),
        K.SCHEDULE,
    ),
    (
        (
            "Pursuant to Regulation 30 of SEBI, please be informed of the Analyst /Institutional Investor meet",
            NSE_CAT,
            "LATENTVIEW_26112026120357_SE_Intimation_Analyst_Meet_Nov_26_Signed.pdf",
        ),
        K.SCHEDULE,
    ),
    # presentations
    (("Presentation", NSE_CAT, "NSEAKUMS10_26112026075522_AKUMSSEINTIMATION.pdf"), K.PRESENTATION),
    (("Presentation to be made at the Earnings Call", BSE_SUB_INT), K.PRESENTATION),
    (("Investor Presentation", "Investor Presentation"), K.PRESENTATION),
    # other
    (
        (
            "cancellation of investor meet",
            NSE_CAT,
            "SSKL_26112026142338_CL_CANCELLATION_OF_MEETING.pdf",
        ),
        K.OTHER,
    ),
    (
        (
            "Participation in Investor Meeting",
            NSE_CAT,
            "AmitDodani_18112026185406_ConclusionofAnalystMeet18112026.pdf",
        ),
        K.OTHER,
    ),
    (
        (
            "Analyst/Institutional Investor Meet",
            NSE_CAT,
            "DIXON_26112026111744_InvestorMeetOutcome26112026.pdf",
        ),
        K.OTHER,
    ),
    (("Outcome of Board Meeting held on November 05, 2026.", "Outcome of Board Meeting"), K.OTHER),
    (("Notice of Postal Ballot", "Shareholders meeting"), K.OTHER),
    (
        (
            "Re-appointment of Dr. (Mr.) Harsh Kumar Bhanwala as an Independent Director of the Bank",
            "Company Update / Change in Directorate",
        ),
        K.OTHER,
    ),
    (("",), K.OTHER),
]


@pytest.mark.parametrize(("texts", "expected"), CASES)
def test_ingest_classify_real_filings(texts: tuple[str, ...], expected: K) -> None:
    assert classify(*texts) is expected


def test_ingest_future_transcript_is_not_a_transcript() -> None:
    text = (
        "Intimation of earnings call; the transcript will be uploaded on the website of the Company"
    )
    assert classify(text, NSE_CAT) is K.SCHEDULE


def test_ingest_transcript_needs_call_context() -> None:
    # A transcript of shareholder proceedings is not an earnings-call transcript.
    assert classify("Transcript of AGM proceedings", "Shareholders meeting") is K.OTHER


@pytest.mark.parametrize(
    ("texts", "related"),
    [
        (("Transcript", NSE_CAT), True),
        (("'Earnings Call Transcript'.", "Updates"), True),
        (
            (
                "Audio Recording of the investors' call held on 27th October 2026.",
                "General Updates",
            ),
            True,
        ),
        (("Declaration of NAV",), False),
        (("Outcome of Board Meeting held on October 23, 2026.", "Outcome of Board Meeting"), False),
        (("Copy of Newspaper Publication",), False),
    ],
)
def test_ingest_is_concall_related(texts: tuple[str, ...], related: bool) -> None:
    assert is_concall_related(*texts) is related
