"""A summary title has no bar, and its author's credential never runs into the next element.

The senior reviewer, 2026-12-16, on the self-hosted model: titles "messed up" with bars between the
elements ("<NAME>, LAC | <CLINIC> - <SITE> | TREATMENT PROGRESSION") or "missing periods" ("<NAME>,
LAC THERAPY NOTES"). Both were the audit's corrected titles. Measured read-only on the live box
(Gemini) the same day: 3 titles carried a bar and 90 a credential running into a facility or a type,
87 of them the audit's. Reviewers write a credential with its periods (M.D. 1,442 against MD 23);
where they closed such a run-on themselves, dotted 8 times, plain 3. A credential that already
closes its element is not respelled: reviewers keep "PT." as the model wrote it.

`tidy_title` runs at generation, on the audit's corrected title, on the Summaries tab and at export,
so a stored title is delivered clean and no re-run is needed. Synthetic titles only.
"""

import pytest

from app.api import documents
from app.models import Summary
from app.services import summarize_engine as se

# --- bars ---------------------------------------------------------------------------------------


def test_the_reported_title_with_bars_reads_with_periods():
    """DEMONSTRATES the first card: bars between the elements become the format's periods (and the
    clinic's site after its dash goes, as for any facility)."""
    assert se.tidy_title("JANE ROE, LAC | CMC - NORTH SITE | TREATMENT PROGRESSION") == (
        "JANE ROE, L.AC. CMC. TREATMENT PROGRESSION"
    )


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "JANE ROE, M.D. | VALLEY CLINIC | PROGRESS NOTE.",
            "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE.",
        ),
        ("VALLEY CLINIC|PROGRESS NOTE", "VALLEY CLINIC. PROGRESS NOTE"),
        ("VALLEY CLINIC || PROGRESS NOTE", "VALLEY CLINIC. PROGRESS NOTE"),
        ("| VALLEY CLINIC | PROGRESS NOTE |", "VALLEY CLINIC. PROGRESS NOTE"),
        ("VALLEY CLINIC. | PROGRESS NOTE", "VALLEY CLINIC. PROGRESS NOTE"),
    ],
)
def test_a_bar_between_elements_becomes_the_period(line, expected):
    """DEMONSTRATES: every bar is a separator, wherever it sits and however it is spaced."""
    assert se.without_bars(line) == expected


def test_a_line_without_a_bar_is_returned_as_it_came():
    """GUARD: no bar, nothing touched - the very same string."""
    line = "JANE ROE, M.D. VALLEY CLINIC. MRI OF THE LEFT KNEE."
    assert se.without_bars(line) is line


# --- a credential that runs on ------------------------------------------------------------------


def test_the_reported_run_on_credential_gets_its_periods():
    """DEMONSTRATES the second card: the credential running into the document type is closed, in
    the dotted spelling reviewers write."""
    assert se.tidy_title("JANE ROE, LAC THERAPY NOTES") == "JANE ROE, L.AC. THERAPY NOTES"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("JANE ROE, MD VALLEY CLINIC. NOTE", "JANE ROE, M.D. VALLEY CLINIC. NOTE"),
        ("JANE ROE, DC VALLEY CLINIC. NOTE", "JANE ROE, D.C. VALLEY CLINIC. NOTE"),
        ("JANE ROE, DO VALLEY CLINIC. NOTE", "JANE ROE, D.O. VALLEY CLINIC. NOTE"),
        ("JANE ROE, PT VALLEY CLINIC. NOTE", "JANE ROE, P.T. VALLEY CLINIC. NOTE"),
        ("JANE ROE, DPM VALLEY CLINIC. NOTE", "JANE ROE, D.P.M. VALLEY CLINIC. NOTE"),
        ("JANE ROE, PA VALLEY CLINIC. NOTE", "JANE ROE, P.A. VALLEY CLINIC. NOTE"),
        ("JANE ROE, M.D VALLEY CLINIC. NOTE", "JANE ROE, M.D. VALLEY CLINIC. NOTE"),
        (
            "JANE ROE, MD EMG/NCS OF THE UPPER EXTREMITIES",
            "JANE ROE, M.D. EMG/NCS OF THE UPPER EXTREMITIES",
        ),
    ],
)
def test_a_run_on_credential_is_closed_in_its_house_spelling(line, expected):
    """DEMONSTRATES: each credential in the house list, and a half-dotted one, is written with its
    periods when it runs into the next element."""
    assert se.with_credential_closed(line) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("JANE ROE, PA-C VALLEY CLINIC. NOTE", "JANE ROE, PA-C. VALLEY CLINIC. NOTE"),
        ("JANE ROE, FNP-C VALLEY CLINIC. NOTE", "JANE ROE, FNP-C. VALLEY CLINIC. NOTE"),
        ("JANE ROE, OTD VALLEY CLINIC. NOTE", "JANE ROE, OTD. VALLEY CLINIC. NOTE"),
        ("JANE ROE, PA-C JOHN DOE, M.D. NOTE", "JANE ROE, PA-C. JOHN DOE, M.D. NOTE"),
    ],
)
def test_a_credential_written_plain_keeps_its_spelling_and_gets_the_period(line, expected):
    """DEMONSTRATES: a credential reviewers write without inner periods is only closed."""
    assert se.with_credential_closed(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        # already closed: THIS function leaves it, and `with_credentials_spelled` writes the
        # house spelling afterwards (2026-12-29) - the two are tested apart on purpose
        "JANE ROE, MD. VALLEY CLINIC. NOTE",
        "JANE ROE, PT. VALLEY CLINIC. NOTE",
        "JANE ROE, LAC. VALLEY CLINIC. NOTE",
        "JANE ROE, M.D. VALLEY CLINIC. NOTE",
        # a second credential or degree after the first is not the next element
        "JANE ROE, MD QME. VALLEY CLINIC. NOTE",
        "JANE ROE, OTD OTR/L. VALLEY CLINIC. NOTE",
        "JANE ROE, MD PHD. VALLEY CLINIC. NOTE",
        "JANE ROE, PT DPT. VALLEY CLINIC. NOTE",
        "JANE ROE, PT PA-C. VALLEY CLINIC. NOTE",
        # closed by a comma, or nothing after it
        "JANE ROE, MD, PHD. VALLEY CLINIC. NOTE",
        "JANE ROE, MD",
        "JANE ROE, MD ",
        # not a person's credential
        "KING OF PRUSSIA, PA 19406 VALLEY CLINIC",
        "CENTRAL PHYSICAL THERAPY, PT NOTE",
        "VALLEY MEDICAL GROUP, MD NOTE",
        "JANE ROE, ESQ. LETTER",
        "JANE ROE, MD/PHD. VALLEY CLINIC. NOTE",
        "JANE, MD VALLEY CLINIC",
        # a title not in capitals is not the reviewer-facing form this rule writes
        "jane roe, md valley clinic",
        # no author at all
        "MRI OF THE LEFT KNEE",
        "",
    ],
)
def test_a_credential_that_does_not_run_on_is_left_alone(line):
    """GUARD: only a credential running into the next element changes."""
    assert se.with_credential_closed(line) == line


# --- where the titles are read ------------------------------------------------------------------

_STORED = "[ManualCheck] JANE ROE, LAC | ACUPUNCTURE NOTE (Pages 7-8)"


def test_the_decoration_of_a_stored_title_is_kept():
    """GUARD: the clean-up works on the core between the decorations."""
    assert se.tidy_title(_STORED) == ("[ManualCheck] JANE ROE, L.AC. ACUPUNCTURE NOTE (Pages 7-8)")


def test_the_summaries_tab_reads_an_audited_title_clean():
    """DEMONSTRATES the tab half: the audit's stored title shows without its bar or run-on."""
    summary = Summary(
        title="JANE ROE, L.AC. VALLEY CLINIC. NOTE",
        verified_title="JANE ROE, LAC THERAPY NOTES",
        edited_title=None,
        row_category="5",
    )
    assert documents._tab_title(summary) == "JANE ROE, L.AC. THERAPY NOTES"


def test_the_export_reads_a_stored_title_clean():
    """DEMONSTRATES the export half."""
    assert se.presentable_title(_STORED, category="5") == "JANE ROE, L.AC. ACUPUNCTURE NOTE"


def test_a_generated_title_is_stored_clean():
    """DEMONSTRATES the generation half: `_usable_title` runs the same clean-up, the audit's
    corrected title included."""
    assert se._usable_title("Jane Roe, LAc | Acupuncture Note.", "ROW") == (
        "JANE ROE, L.AC. ACUPUNCTURE NOTE."
    )
    assert se._usable_title("JANE ROE, LAC THERAPY NOTES", "ROW", source="audit") == (
        "JANE ROE, L.AC. THERAPY NOTES"
    )


def test_a_reviewers_own_title_is_left_as_typed():
    """GUARD: a title a reviewer typed is theirs, on the tab and at export."""
    typed = "JANE ROE, LAC | THERAPY NOTES"
    assert se.presentable_title(typed, reviewer_edited=True) == typed
    summary = Summary(title="X", edited_title=typed, verified_title=None, row_category="5")
    assert documents._tab_title(summary) == typed
