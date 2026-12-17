"""A summary title has no colon between its elements, a comma that closes an all-comma author line
becomes its period, and a city never stands on its own.

The senior reviewer's error log, 2026-12-17: "Summary titles follow the format AUTHOR, CREDENTIAL.
PROVIDER. DOCUMENT TITLE. - periods separate the author, the provider and the title, not commas or
colons", and "Never include city names in the title unless they are part of a full facility name
(e.g., 'Encino Orthopedic Institute'). 'Encino' on its own is a city, not a facility."

Measured read-only on the live box (Gemini) the same day over 26,246 stored titles: 633 change. On
the 244 a reviewer had retyped, the mean similarity to the reviewer's own title rose 0.803 -> 0.827.
A comma after the credential is changed only in a title written all in commas: where the line has
one comma ("<NAME>, M.D., <FACILITY>. <TYPE>") reviewers kept it more often than not.

`tidy_title` runs at generation, on the audit's corrected title, on the Summaries tab and at export,
so a stored title is delivered clean and no re-run is needed. Synthetic titles only.
"""

import pytest

from app.api import documents
from app.models import Summary
from app.services import summarize_engine as se

# --- the reported titles ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (
            "JOHN ROE, ATTORNEY, ROE METZ RANCHO CUCAMONGA: APPLICATION FOR ADJUDICATION OF CLAIM",
            "JOHN ROE, ATTORNEY. ROE METZ RANCHO CUCAMONGA. APPLICATION FOR ADJUDICATION OF CLAIM",
        ),
        (
            "JOHN ROE, M.D., SIMI VALLEY OFFICE, PANEL - QUALIFIED MEDICAL EVALUATION",
            "JOHN ROE, M.D. PANEL QUALIFIED MEDICAL EVALUATION",
        ),
        (
            "JANE ROE. HEALING CLINIC, INC - CALABASAS. DAILY NOTE / BILLING SHEET",
            "JANE ROE. HEALING CLINIC, INC. DAILY NOTE / BILLING SHEET",
        ),
        (
            "JANE ROE, P.T. HEALING CLINIC, INC. - CALABASAS. DAILY NOTE.",
            "JANE ROE, P.T. HEALING CLINIC, INC. DAILY NOTE.",
        ),
        (
            "JOHN ROE, M.D. ENCINO PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2).",
            "JOHN ROE, M.D. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2).",
        ),
    ],
)
def test_the_reported_titles_read_in_the_format(title, expected):
    """DEMONSTRATES the five corrections in the log (names replaced)."""
    assert se.tidy_title(title) == expected


# --- a colon ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "JANE ROE, M.D. VALLEY CLINIC: PROGRESS NOTE",
            "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE",
        ),
        ("VALLEY CLINIC : PROGRESS NOTE", "VALLEY CLINIC. PROGRESS NOTE"),
        ("Valley Clinic: Progress Note", "Valley Clinic. Progress Note"),
        ("VALLEY CLINIC (WEST): MRI", "VALLEY CLINIC (WEST). MRI"),
    ],
)
def test_a_colon_between_elements_becomes_the_period(line, expected):
    """DEMONSTRATES: a colon between two elements is the format's period."""
    assert se.without_colons(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        "RE: JANE ROE",
        "ATTN: CLAIMS",
        "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE",
        "VALLEY CLINIC. TIME 10:30 VISIT",
        "VALLEY CLINIC:PROGRESS NOTE",
        "VALLEY CLINIC, TEL: (555) 555-0100",
        "VALLEY CLINIC FAX: 555-0100",
        "VALLEY CLINIC, PHONE: CALL FIRST",
        "VALLEY CLINIC ROOM: 12",
    ],
)
def test_a_label_a_time_and_a_line_without_a_colon_are_left_alone(line):
    """GUARD: a label that opens the line keeps its colon, so does a telephone or fax label (the
    address clean-up reads it) and a colon before a number, a time has no space after it, and a
    line with no colon between elements is returned as it came."""
    assert se.without_colons(line) == line


# --- a comma after the credential ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "JANE ROE, M.D., VALLEY CLINIC, PROGRESS NOTE",
            "JANE ROE, M.D. VALLEY CLINIC, PROGRESS NOTE",
        ),
        (
            "JANE ROE, MD, VALLEY CLINIC: PROGRESS NOTE",
            "JANE ROE, MD. VALLEY CLINIC: PROGRESS NOTE",
        ),
        (
            "JOHN ROE, ATTORNEY, ROE & DOE, APPLICATION",
            "JOHN ROE, ATTORNEY. ROE & DOE, APPLICATION",
        ),
        ("John Roe, Esq., Roe Law, Letter", "John Roe, Esq. Roe Law, Letter"),
    ],
)
def test_the_comma_closing_an_all_comma_author_line_becomes_its_period(line, expected):
    """DEMONSTRATES: in a line written all in commas, the credential ends its element."""
    assert se.with_credential_ended(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        "JANE ROE, M.D., VALLEY CLINIC. PROGRESS NOTE",
        "JANE ROE, M.D., F.A.C.S., VALLEY CLINIC, PROGRESS NOTE",
        "JANE ROE, M.D., QME, PANEL EVALUATION",
        "JANE ROE, M.D., 123 MAIN ST, SUITE 4",
        "VALLEY ORTHOPEDIC GROUP, M.D., X, Y",
        "JANE ROE, VALLEY CLINIC, PROGRESS NOTE",
        "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE",
        "JOHN DOE, M.D., JANE ROE, D.C. VALLEY CLINIC, OFFICE VISIT",
    ],
)
def test_a_one_comma_line_a_second_credential_and_a_facility_are_left_alone(line):
    """GUARD: one comma only, a second credential, a street number, a facility before the comma, no
    credential, no comma after it, or a second author - each returned as it came."""
    assert se.with_credential_ended(line) == line


# --- a place on its own -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            "JANE ROE, M.D. VALLEY CLINIC. ENCINO. PROGRESS NOTE",
            "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE",
        ),
        ("JANE ROE, M.D. ENCINO. PROGRESS NOTE", "JANE ROE, M.D. PROGRESS NOTE"),
        (
            "JANE ROE, M.D. VALLEY CLINIC - VAN NUYS. PROGRESS NOTE",
            "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE",
        ),
        (
            "JANE ROE, M.D. VALLEY CLINIC, SHERMAN OAKS. PROGRESS NOTE",
            "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE",
        ),
        ("JANE ROE, M.D. SIMI VALLEY OFFICE. QME REPORT", "JANE ROE, M.D. QME REPORT"),
        ("JANE ROE, M.D. LOS ANGELES PROGRESS REPORT", "JANE ROE, M.D. PROGRESS REPORT"),
        (
            "JANE ROE, M.D. VALLEY CLINIC. ENCINO INITIAL EVALUATION",
            "JANE ROE, M.D. VALLEY CLINIC. INITIAL EVALUATION",
        ),
        (
            "JANE ROE, M.D., ENCINO OFFICE, VALLEY CLINIC. NOTE",
            "JANE ROE, M.D., VALLEY CLINIC. NOTE",
        ),
    ],
)
def test_a_place_on_its_own_goes(line, expected):
    """DEMONSTRATES each shape: an element, a dash suffix, a comma piece, an office, a run-in."""
    assert se.without_places(line) == expected


@pytest.mark.parametrize(
    "line",
    [
        "JANE ROE, M.D. SANTA MONICA ORTHOPAEDIC GROUP. PROGRESS NOTE.",
        "JANE ROE, M.D. ENCINO ORTHOPEDIC INSTITUTE. PROGRESS REPORT",
        "JANE ROE, M.D. ENCINO PHYSICAL THERAPY. DAILY NOTE",
        "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE",
        "ENCINO",
        "JANE ROE, M.D. ENCINO",
        "BURBANK RADIOLOGY. MRI OF THE KNEE",
        "JANE ROE, M.D. VALLEY CLINIC. ORANGE COUNTY ORTHOPEDIC REPORT",
    ],
)
def test_a_place_in_a_facilitys_name_stays(line):
    """GUARD: a place inside a facility's name, a run-in that does not open a document type, and a
    line that is only a place (or ends on one with nothing else) are left alone."""
    assert se.without_places(line) == line


def test_a_panel_evaluation_reads_as_one_type():
    """DEMONSTRATES: "PANEL - <EVALUATION>" is the panel's evaluation, not two types."""
    assert se.tidy_title("JANE ROE, M.D. PANEL - QUALIFIED MEDICAL EVALUATION") == (
        "JANE ROE, M.D. PANEL QUALIFIED MEDICAL EVALUATION"
    )


# --- where the clean-up runs --------------------------------------------------------------------

_STORED = "[ManualCheck] JANE ROE, M.D. VALLEY CLINIC: ENCINO. PROGRESS NOTE (Pages 7-8)"


def test_the_decoration_of_a_stored_title_is_kept():
    """GUARD: the clean-up works on the core between the decorations."""
    assert (
        se.tidy_title(_STORED)
        == "[ManualCheck] JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE (Pages 7-8)"
    )


def test_the_summaries_tab_and_the_export_read_a_stored_title_clean():
    """DEMONSTRATES the tab and the export: a stored title shows in the format."""
    summary = Summary(
        title="JANE ROE, M.D. VALLEY CLINIC: ENCINO. PROGRESS NOTE",
        verified_title=None,
        edited_title=None,
        row_category="1",
    )
    assert documents._tab_title(summary) == "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE"
    assert (
        se.presentable_title(_STORED, category="1") == "JANE ROE, M.D. VALLEY CLINIC. PROGRESS NOTE"
    )


def test_a_generated_title_is_stored_clean():
    """DEMONSTRATES the generation half: `_usable_title` runs the same clean-up."""
    assert se._usable_title("Jane Roe, M.D. Encino Progress Report", "ROW") == (
        "JANE ROE, M.D. PROGRESS REPORT"
    )


def test_a_reviewers_own_title_is_left_as_typed():
    """GUARD: a title a reviewer typed is theirs, on the tab and at export."""
    typed = "JANE ROE, M.D. VALLEY CLINIC: ENCINO. PROGRESS NOTE"
    assert se.presentable_title(typed, reviewer_edited=True) == typed
    summary = Summary(title="X", edited_title=typed, verified_title=None, row_category="1")
    assert documents._tab_title(summary) == typed
