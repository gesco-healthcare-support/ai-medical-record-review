"""Unit tests for the deterministic capitalisation transform (services.house_style).

Pure string work: no DB, no model. Every case here came from the measured offender list in stored
summaries on 2026-07-30 (VITAMIN 24, LASIX 12, LIVER 12, TRANSPLANT 9, KEFLEX 7) or from the two
examples Adrian highlighted in a live export (an employer and an occupation in capitals).
"""

import pytest

from app.services.house_style import sentence_case_caps_runs as recase


@pytest.mark.parametrize(
    "given,expected",
    [
        # A clinical phrase mid-sentence: lowercased, no stray capital introduced.
        ("Reported LIVER TRANSPLANT last year.", "Reported liver transplant last year."),
        # ...and at the start of a point, where it does take a capital.
        (
            "**Diagnoses**: CARPAL TUNNEL SYNDROME on the right.",
            "**Diagnoses**: Carpal tunnel syndrome on the right.",
        ),
        # An acronym inside a run survives; the rest does not.
        (
            "The study was an MRI OF THE LUMBAR SPINE without contrast.",
            "The study was an MRI of the lumbar spine without contrast.",
        ),
        # A run that is ENTIRELY acronyms is left alone.
        ("Studies included EMG NCS ECG results.", "Studies included EMG NCS ECG results."),
        # Lone words of 4+ letters are title-cased, so a drug name reads correctly.
        ("Prescribed VITAMIN D and LASIX daily.", "Prescribed Vitamin D and Lasix daily."),
        # Adrian's two highlighted examples.
        (
            "**Employer**: CEDAR RIDGE LOGISTICS, INC. **Occupation**: GENERAL LABORER.",
            "**Employer**: Cedar Ridge Logistics, Inc. **Occupation**: General laborer.",
        ),
        # A facility name is title-cased, not lowercased: shouting is a lesser error than "sharp
        # imaging medical group".
        ("Imaging at SHARP IMAGING MEDICAL GROUP.", "Imaging at Sharp Imaging Medical Group."),
        # A hyphenated compound is handled as one token rather than cut in half.
        ("FOLLOW-UP in four weeks.", "Follow-up in four weeks."),
    ],
)
def test_recasing(given, expected):
    assert recase(given) == expected


@pytest.mark.parametrize(
    "text",
    [
        "A PR-2 report and an EMG/NCS of the right upper extremity.",
        "Findings at L4-L5 and L5 S1 were noted.",
        "MRI of the left shoulder w/o contrast.",
        "Diagnoses: 1. BMI 42.5, severe obesity equivalent. 2. TFCC tear.",
        "Right wrist flexion was 70 degrees and extension 65 degrees.",
        "",
    ],
)
def test_text_that_must_not_change(text):
    # Acronym compounds, spinal levels, measurements and the BMI diagnosis all have to survive: a
    # transform that mangles "EMG/NCS" or "L4-L5" reads as a typo in a medico-legal document.
    assert recase(text) == text


def test_a_lone_short_capital_is_assumed_to_be_an_acronym():
    # Below four letters, an unknown capitalised token is far more likely an acronym than a shouted
    # word, and the measured offenders were all longer. "TMJ" is not in the allowlist and must survive.
    assert recase("Reported TMJ pain.") == "Reported TMJ pain."


# A client reviewer, 2026-10-20: "sometimes with acronyms it tends to only capitalize the first
# letter instead of the whole thing", reporting "Ptsd" in a delivered summary and naming PTSD, MTU,
# LLC and CA. The same pass changed 11.9% of the capital-letter tokens human writers use in 23,744
# eData summary entries, most of them acronyms it did not know.
@pytest.mark.parametrize(
    "given,expected",
    [
        # The reported sentence's shape: a lone acronym inside ordinary prose.
        (
            "Claimed stress, anxiety, and PTSD on 4-29-2022.",
            "Claimed stress, anxiety, and PTSD on 4-29-2022.",
        ),
        # A company suffix and an unknown short acronym inside a title-cased run.
        (
            "**Employer**: CEDAR RIDGE LOGISTICS, LLC. Seen at MTU OCCUPATIONAL CLINIC.",
            "**Employer**: Cedar Ridge Logistics, LLC. Seen at MTU Occupational Clinic.",
        ),
        # A town and its state: a place, so title case, with the state code kept.
        ("Lives in SAN DIEGO, CA with family.", "Lives in San Diego, CA with family."),
        # A spinal level inside a run used to become "l4-l5".
        ("MRI OF THE LUMBAR SPINE AT L4-L5.", "MRI of the lumbar spine at L4-L5."),
        # An acronym the list does not know: no vowel, so it keeps its capitals in a run too.
        ("Diagnosed with CRPS OF THE RIGHT HAND.", "Diagnosed with CRPS of the right hand."),
        # A digit marks a test or a code, never a shouted word.
        ("Tested for COVID-19 and HGBA1C.", "Tested for COVID-19 and HGBA1C."),
        # Short words written without vowels still recase, and a state code that is also an English
        # word ("IN") is not taken for a state.
        ("TAKES 10 MG DAILY.", "Takes 10 mg daily."),
        ("REPORTS PAIN IN THE KNEE.", "Reports pain in the knee."),
    ],
)
def test_an_acronym_keeps_its_capitals(given, expected):
    assert recase(given) == expected


# A reviewer, 2026-12-28, on one spine record's summaries: "Medical abbreviations were lowercased
# or treated as words ("tlif", "Cnii-xii", "Perrla, eomi", "Silt") ... Keep medical abbreviations in
# capitals, or spell them out." Each of these reproduced on the deployed pass.
@pytest.mark.parametrize(
    "given,expected",
    [
        # The reported sentences, in the shape they reached him.
        (
            "CN II-XII intact. PERRLA and EOMI. SILT in all dermatomes.",
            "CN II-XII intact. PERRLA and EOMI. SILT in all dermatomes.",
        ),
        (
            "Status post L4-5 TLIF with instrumentation.",
            "Status post L4-5 TLIF with instrumentation.",
        ),
        # A compound whose halves are an allowlisted acronym and a single letter.
        ("Labs: U/L ratio normal, PT/INR stable.", "Labs: U/L ratio normal, PT/INR stable."),
        # Inside a RUN, where the lone-short-token rule cannot reach it: the single letter
        # is what carries "U/L", since "U" is a vowel and "L" alone is not the token.
        ("U/L RATIO WAS NORMAL.", "U/L ratio was normal."),
        # Abbreviations the live records print in capitals and never in lower case.
        ("AAROM OF THE SHOULDER was limited.", "AAROM of the shoulder was limited."),
        ("ORDERED DME FOR HOME USE.", "Ordered DME for home use."),
        ("PICC LINE PLACED without complication.", "PICC line placed without complication."),
    ],
)
def test_a_medical_abbreviation_keeps_its_capitals(given, expected):
    assert recase(given) == expected


def test_a_slash_compound_still_answers_for_the_whole_token():
    # GUARD. "MG" is a unit, and a slash compound is DEFINITIVE, so the unit keeps recasing even
    # though "DL" on its own would qualify.
    assert recase("TAKES 10 MG/DL DAILY.") == "Takes 10 mg/dl daily."


def test_a_hyphen_compound_may_only_add():
    # GUARD. "ST" is a short word, so it cannot qualify; letting the hyphen compound ANSWER would
    # lowercase an ECG finding the no-vowel test already keeps.
    assert recase("ST-T WAVE CHANGES were noted.") == "ST-T wave changes were noted."


def test_an_ordinary_word_printed_in_capitals_is_still_recased():
    # The rule that reads the live records could have been "keep anything the record prints only in
    # capitals". Measured, that would have kept LEG, FOOT, HAND, HEART and NOTES, because a form
    # heading prints them and the prose never does. Only abbreviations are allowlisted.
    assert recase("PAIN IN THE LEG AND FOOT.") == "Pain in the leg and foot."
    assert recase("REVIEWED THE PROGRESS NOTES.") == "Reviewed the progress notes."


def test_the_number_in_a_measurement_is_never_touched():
    # The whole point of the ROM rule is that the value is copied exactly; the transform must not be
    # the thing that changes it.
    given = "**Physical Examination**: LEFT ANKLE DORSIFLEXION was reduced at 5 degrees."
    out = recase(given)
    assert "5 degrees" in out
    assert "Left ankle dorsiflexion" in out


# --- one paragraph --------------------------------------------------------------------------
# Adam Flake, 2026-09-24: "some strange formatting happening in the 06/18/26 PT evaluation report".
# The delivered body broke the one-paragraph rule with line breaks and headings that introduced
# nothing; the reviewer's own correction ran the content together inline with those headings gone.
from app.services.house_style import one_paragraph  # noqa: E402

_PT_EVAL_SHAPE = (
    "**DOI**: 01/02/2026. **Subjective Findings**: pain 6/10.\n"
    "**Objective Findings**:\n"
    "**Range of Motion**:\n"
    "Lumbar: flexion 50; extension 10\n"
    "Cervical: within limits.\n"
    "- Grip 40 lbs\n"
    "- Pinch 12 lbs\n"
    "**Diagnosis**: lumbar strain.\n"
    "**Assessment**:"
)


def test_a_multi_line_summary_becomes_one_paragraph():
    """DEMONSTRATES the fix on the reported shape: no line break survives, list markers go with
    their break, and each join is punctuated so two items do not run into one clause."""
    flat = one_paragraph(_PT_EVAL_SHAPE)
    assert "\n" not in flat
    assert flat == (
        "**DOI**: 01/02/2026. **Subjective Findings**: pain 6/10. **Range of Motion**: "
        "Lumbar: flexion 50; extension 10; Cervical: within limits. Grip 40 lbs; Pinch 12 lbs. "
        "**Diagnosis**: lumbar strain."
    )


def test_a_heading_that_introduces_nothing_is_removed():
    """DEMONSTRATES the empty-heading half, including one at the very end."""
    flat = one_paragraph(_PT_EVAL_SHAPE)
    assert "**Objective Findings**" not in flat
    assert "**Assessment**" not in flat
    assert one_paragraph("**Plan**: PT. **Work Status**:") == "**Plan**: PT."


@pytest.mark.parametrize(
    "text",
    [
        "**DOI**: 01/02/2026. **Diagnoses**: strain. **Treatment Plan**: PT twice weekly.",
        "A single paragraph with no headings at all.",
        "**Impression**: No acute fracture.",
        "",
    ],
)
def test_a_conforming_summary_passes_through_unchanged(text):
    """GUARD: a summary already in house style is returned byte for byte."""
    assert one_paragraph(text) == text


def _stored(**fields):
    from app.models import Summary

    base = dict(title="A REPORT", text="", row_start=1, row_end=2, row_category="5")
    base.update(fields)
    return Summary(**base)


def test_the_export_flattens_a_summary_stored_before_the_fix():
    """DEMONSTRATES the export half: a multi-line body already on the box ships as one paragraph,
    so stored records do not need re-running."""
    from app.api.documents import _export_title_and_text

    _, text = _export_title_and_text(_stored(text=_PT_EVAL_SHAPE))
    assert "\n" not in text
    assert "**Objective Findings**" not in text


def test_the_export_leaves_a_deposition_and_a_reviewer_edit_alone():
    """GUARD: a deposition is grouped by page on purpose, and a reviewer's own edit is theirs."""
    from app.api.documents import _export_title_and_text

    grouped = "Pages 1-3: testimony.\nPages 4-6: more testimony."
    _, text = _export_title_and_text(_stored(text=grouped, row_category="9"))
    assert text == grouped
    _, text = _export_title_and_text(
        _stored(text="Raw.\nBody.", edited_text="Line one.\nLine two.")
    )
    assert text == "Line one.\nLine two."


# Adrian's review of #396: the first `_EMPTY_LABEL` took ANY bold span at the end for an empty
# heading and deleted the label in front of any bold span. Over 4,570 stored summaries 175 would have
# lost words and 28 a key label. Every one of these must come back unchanged.
@pytest.mark.parametrize(
    "text",
    [
        "Mild degeneration at L4-5. **Return to clinic in 4 weeks.**",
        "**Diagnoses**: Lumbar strain. **Work Status**: **Modified duty.**",
        "**Impression**: **Normal study.**",
        "**Impression**: Normal study.",
    ],
)
def test_bold_content_is_never_taken_for_an_empty_heading(text):
    """GUARD on finding 1: a bold span without a colon is content, and a label followed by bold
    content is not empty."""
    assert one_paragraph(text) == text


def test_a_label_followed_only_by_another_label_is_still_removed():
    """The case the rule exists for survives the tightening: a heading introducing nothing."""
    text = "**Objective Findings**: **Range of Motion**: flexion 40 degrees."
    assert one_paragraph(text) == "**Range of Motion**: flexion 40 degrees."


# #407: a label in front of a label is not always vacuous. A diagnostic summary covering several
# studies opens each with the study's own heading, and removing those ran the studies together.
_TWO_STUDIES = (
    "**MRI of the lumbar spine (05/15/2025):** **Findings**: L4-5 bulge. "
    "**Impression**: Mild degeneration. "
    "**MRI of the cervical spine (05/15/2025):** **Findings**: C5-6 osteophyte. "
    "**Impression**: Mild spondylosis."
)


def test_a_study_heading_in_a_multi_study_summary_is_kept():
    """DEMONSTRATES #407 on the issue's own synthetic input: both study names and dates survive."""
    assert one_paragraph(_TWO_STUDIES) == _TWO_STUDIES


def test_a_study_heading_without_a_date_is_kept_in_front_of_its_findings():
    """DEMONSTRATES the second half: what a study heading introduces is a result heading."""
    text = "**X-ray of the right knee:** **Impression**: No fracture."
    assert one_paragraph(text) == text


def test_a_label_carrying_a_number_is_never_taken_for_empty():
    """A digit is information - a date, a level, a study number - even with a label after it."""
    text = "**Visit 3:** **Range of Motion**: flexion 40 degrees."
    assert one_paragraph(text) == text


def test_the_reported_shape_still_loses_its_empty_headings_when_studies_are_present():
    """DEMONSTRATES both rules together: the multi-line flattening and the vacuous-heading removal
    still run around a study heading - only the heading that carries information is kept."""
    text = "**Objective Findings**:\n**Range of Motion**: flexion 40.\n" + _TWO_STUDIES
    flat = one_paragraph(text)
    assert "\n" not in flat
    assert "**Objective Findings**" not in flat
    assert "**MRI of the lumbar spine (05/15/2025):**" in flat
    assert "**MRI of the cervical spine (05/15/2025):**" in flat


# --- point labels in title case ---------------------------------------------------------------
# The senior reviewer, 2026-11-10: "the sections (Subjective Complaints, Physical Exam, Diagnoses,
# etc), were not being capitalized". All text here is invented.
from app.services.house_style import title_case_labels  # noqa: E402


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        # the reported sections, and the common sentence-case labels measured on the live box
        ("**Subjective complaints**: pain.", "**Subjective Complaints**: pain."),
        ("**Physical exam**: tender.", "**Physical Exam**: tender."),
        ("**diagnoses**: strain.", "**Diagnoses**: strain."),
        ("**History of present illness**: fall.", "**History of Present Illness**: fall."),
        ("**Body part being treated**: knee.", "**Body Part Being Treated**: knee."),
        # the colon inside the bold works the same
        ("**Treatment provided:** massage.", "**Treatment Provided:** massage."),
        # joining words stay small inside, but not at the start of the label or of a phrase in it
        ("**Range of motion**: full.", "**Range of Motion**: full."),
        ("**Condition at discharge**: stable.", "**Condition at Discharge**: stable."),
        ("**of the knee**: x.", "**Of the Knee**: x."),
        ("**Plan (to be continued)**: x.", "**Plan (To Be Continued)**: x."),
        # a slash starts a new word; the second half of a hyphenated word keeps its case
        ("**Assessment/plan**: rest.", "**Assessment/Plan**: rest."),
        ("**Follow-up plan**: in 2 weeks.", "**Follow-up Plan**: in 2 weeks."),
        ("**X-ray findings**: none.", "**X-ray Findings**: none."),
        # a unit after a number keeps its case
        ("**Lesion (5 mm)**: benign.", "**Lesion (5 mm)**: benign."),
        # a possessive is one word
        ("**Patient's goals**: return to work.", "**Patient's Goals**: return to work."),
    ],
)
def test_a_point_label_is_written_in_title_case(given, expected):
    assert title_case_labels(given) == expected


def test_a_word_that_already_carries_a_capital_is_never_touched():
    # an acronym, a name with an inner capital, a study heading, a capitalised joining word
    text = (
        "**MRI of the lumbar spine (05/15/2025):** **Findings**: disc bulge. **HPI**: fall. "
        "**McMurray test**: negative. **Range Of Motion**: full."
    )
    assert title_case_labels(text) == (
        "**MRI of the Lumbar Spine (05/15/2025):** **Findings**: disc bulge. **HPI**: fall. "
        "**McMurray Test**: negative. **Range Of Motion**: full."
    )


def test_only_the_labels_change_and_the_text_after_them_does_not():
    text = "**Work status**: off work until 05/04/2021 per the treating physician."
    assert title_case_labels(text) == (
        "**Work Status**: off work until 05/04/2021 per the treating physician."
    )


def test_a_bold_span_without_a_colon_is_content_and_left_alone():
    text = "**Work Status**: **modified duty.** **no lifting**"
    assert title_case_labels(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "",
        "No labels at all here.",
        "**Subjective Complaints**: pain. **Physical Exam**: tender. **HPI**: fall.",
    ],
)
def test_a_body_already_in_house_style_comes_back_byte_for_byte(text):
    assert title_case_labels(text) == text
