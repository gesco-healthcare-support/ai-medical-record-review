"""A summary title has no spaced dash in its header line.

A reviewer report of 2026-12-15, on both models: titles "sometimes use dashes instead of
periods/commas" - "<NAME> - <LAB> - TEST RESULTS" next to "<NAME>. <TOWN>. TEST RESULTS." in one
record. Measured read-only on the live box the same day: 1,107 of the 24,527 titles made since
August carried a spaced dash - most inside the facility before its site, the rest inside the
document type or standing for the period - and reviewers typed one into 2 of the 4,402 titles they
retyped. A replay of `without_dashes` over every stored title changed 2,545 and left no spaced dash;
of the 477 a reviewer had retyped, 255 came closer to the reviewer's own, 11 went further (the
reviewer kept a site), and no title a reviewer typed changed.

`tidy_title` runs at generation, on the audit's corrected title, on the Summaries tab and at export,
so a stored title is delivered without its dashes and no re-run is needed. Synthetic titles only.
"""

import pytest

from app.api import documents
from app.models import Summary
from app.services import summarize_engine as se

EN, EM = chr(0x2013), chr(0x2014)


# --- the dash stands for the period ----------------------------------------------------------


def test_the_reported_title_reads_like_its_neighbour():
    """DEMONSTRATES the report: a title written with dashes between its elements takes the
    periods its neighbour has."""
    assert (
        se.tidy_title("JANE ROE - ACME LAB - TEST RESULTS.") == "JANE ROE. ACME LAB. TEST RESULTS."
    )
    assert se.tidy_title("JANE ROE. VALLEY. TEST RESULTS.") == "JANE ROE. VALLEY. TEST RESULTS."


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # right after a bare NAME, CREDENTIAL
        (
            "JANE ROE, M.D. - HARBOR CLINIC. PROGRESS NOTE.",
            "JANE ROE, M.D. HARBOR CLINIC. PROGRESS NOTE.",
        ),
        (
            "JANE ROE, M.D. - HARBOR CLINIC - WEST. PROGRESS NOTE.",
            "JANE ROE, M.D. HARBOR CLINIC. PROGRESS NOTE.",
        ),
        # a title with no period at all
        (
            "JOHN DOE, D.O. - VALLEY IMAGING - MRI OF THE LEFT KNEE",
            "JOHN DOE, D.O. VALLEY IMAGING. MRI OF THE LEFT KNEE",
        ),
        (
            "VALLEY IMAGING - CT OF THE CERVICAL SPINE WITHOUT CONTRAST",
            "VALLEY IMAGING. CT OF THE CERVICAL SPINE WITHOUT CONTRAST",
        ),
        # the facility run into the document type for want of a period
        (
            "JANE ROE, M.D. CMC - AIRPORT PROGRESS NOTE.",
            "JANE ROE, M.D. CMC. AIRPORT PROGRESS NOTE.",
        ),
        (
            "JANE ROE, M.D. VALLEY HEALTH - URGENT CARE.",
            "JANE ROE, M.D. VALLEY HEALTH. URGENT CARE.",
        ),
    ],
)
def test_a_dash_between_elements_becomes_the_period(generated, expected):
    """DEMONSTRATES: a dash where TITLE_PROMPT puts a period becomes it."""
    assert se.tidy_title(generated) == expected


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        (
            "WORK STATUS REPORT - JANE ROE, M.D.",
            "JANE ROE, M.D. WORK STATUS REPORT.",
        ),
        (
            "PROGRESS NOTE - JANE ROE, D.C., L. AC.",
            "JANE ROE, D.C., L. AC. PROGRESS NOTE.",
        ),
        # a middle initial's period splits the line before the dash is read
        (
            "HARBOR SPINE - JANE Q. ROE, M.D.",
            "JANE Q. ROE, M.D. HARBOR SPINE.",
        ),
        # July's titles were not yet in capitals
        (
            "Progress Note - Jane Roe, D.C.",
            "Jane Roe, D.C. Progress Note.",
        ),
    ],
)
def test_an_author_after_the_dash_moves_in_front(generated, expected):
    """DEMONSTRATES: the July shape "<TYPE> - <NAME>, <CREDENTIAL>" takes the format's order."""
    assert se.without_dashes(generated) == expected


def test_a_name_and_more_after_the_dash_is_not_taken_for_an_author():
    """GUARD: "<NAME>, <WORD> ..." after the dash moves nothing in front unless it is only a name
    and credentials - an author opening the line stays first."""
    out = se.without_dashes("JANE ROE, D.P.M., CMC - AIRPORT, INITIAL PODIATRY EVALUATION")
    assert out.startswith("JANE ROE, D.P.M., CMC. ")
    assert out.endswith("AIRPORT, INITIAL PODIATRY EVALUATION")
    # nothing opens the line as an author, and the piece after the dash is more than a name and a
    # credential: it stays where it is
    assert se.without_dashes("HARBOR CLINIC - JANE ROE, INITIAL PODIATRY EVALUATION") == (
        "HARBOR CLINIC. JANE ROE, INITIAL PODIATRY EVALUATION"
    )


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # a credential that reads like a document word (QME) still makes a bare author
        ("JANE ROE, M.D., QME - VALLEY ORTHOPEDICS", "JANE ROE, M.D., QME. VALLEY ORTHOPEDICS"),
        # a credential without periods leaves the author and the facility in one element
        (
            "JANE ROE, MD - HARBOR CLINIC. PROGRESS NOTE.",
            "JANE ROE, MD. HARBOR CLINIC. PROGRESS NOTE.",
        ),
    ],
)
def test_a_dash_after_a_bare_author_becomes_the_period(generated, expected):
    """DEMONSTRATES: the dash after "NAME, CREDENTIAL" parts the author from the facility."""
    assert se.without_dashes(generated) == expected


def test_a_first_element_with_no_author_loses_nothing():
    """GUARD: with no "NAME, CREDENTIAL" to anchor it, a dash in the first element becomes the
    period - it may part a name from a facility or a facility from its site, so nothing goes."""
    out = se.without_dashes("HARBOR SPINE - JANE Q. ROE. PROGRESS NOTE.")
    assert "-" not in out
    for word in ("HARBOR", "SPINE", "JANE", "Q.", "ROE", "PROGRESS", "NOTE"):
        assert word in out
    assert se.without_dashes("ROE, JANE - HARBOR. ACUPUNCTURE TREATMENT RECORD.") == (
        "ROE, JANE. HARBOR. ACUPUNCTURE TREATMENT RECORD."
    )


# --- the facility's site goes ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        ("JANE ROE, M.D. CMC - AIRPORT. PROGRESS NOTE.", "JANE ROE, M.D. CMC. PROGRESS NOTE."),
        (
            "JANE ROE, P.T. VALLEY PHYSICAL THERAPY - OCEANSIDE. DAILY NOTE.",
            "JANE ROE, P.T. VALLEY PHYSICAL THERAPY. DAILY NOTE.",
        ),
        (
            "JANE ROE, M.D. CMC - LOS ANGELES - MAIN ST. PROGRESS REPORT.",
            "JANE ROE, M.D. CMC. PROGRESS REPORT.",
        ),
        # inside the author's element, after a facility named there
        (
            "JANE ROE, M.D., HARBOR HOSPITAL - WEST. PROGRESS NOTE.",
            "JANE ROE, M.D., HARBOR HOSPITAL. PROGRESS NOTE.",
        ),
        # a listed system's site goes even when it reads like a centre
        (
            "JANE ROE, M.D. CMC - AIRPORT MEDICAL CENTER. PROGRESS NOTE.",
            "JANE ROE, M.D. CMC. PROGRESS NOTE.",
        ),
    ],
)
def test_the_facilitys_site_after_its_dash_goes(generated, expected):
    """DEMONSTRATES: of the 284 such titles reviewers retyped, 273 lost what came after the dash."""
    assert se.tidy_title(generated) == expected


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # a practice's own name after the dash: one word in front closes up, two read on
        (
            "JANE ROE, M.D. HARBOR - COUNTY MEDICAL CENTER. X-RAY OF THE KNEE.",
            "JANE ROE, M.D. HARBOR-COUNTY MEDICAL CENTER. X-RAY OF THE KNEE.",
        ),
        (
            "JANE ROE, M.D. LAKE VIEW - COUNTY MEDICAL CENTER. X-RAY OF THE KNEE.",
            "JANE ROE, M.D. LAKE VIEW COUNTY MEDICAL CENTER. X-RAY OF THE KNEE.",
        ),
        (
            "JANE ROE, M.D. MARLOW - BENTON ORTHOPEDIC GROUP. PROGRESS NOTE.",
            "JANE ROE, M.D. MARLOW-BENTON ORTHOPEDIC GROUP. PROGRESS NOTE.",
        ),
        # a department reads on
        (
            "JANE ROE, D.C. VALLEY HEALTH - CHIROPRACTIC. ENCOUNTER NOTE.",
            "JANE ROE, D.C. VALLEY HEALTH CHIROPRACTIC. ENCOUNTER NOTE.",
        ),
        # a document named after the dash is no site: a comma, nothing lost
        (
            "JANE ROE, M.D. HARBOR CLINIC - INTAKE FORM. PROGRESS NOTE.",
            "JANE ROE, M.D. HARBOR CLINIC, INTAKE FORM. PROGRESS NOTE.",
        ),
    ],
)
def test_what_is_no_site_stays_in_the_facility(generated, expected):
    """GUARD: a practice's own name, a department or a document after the dash is kept."""
    assert se.tidy_title(generated) == expected


# --- the document type loses nothing ---------------------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        (
            "JANE ROE, P.T. VALLEY CLINIC. PHYSICAL THERAPY - DAILY NOTE.",
            "JANE ROE, P.T. VALLEY CLINIC. PHYSICAL THERAPY DAILY NOTE.",
        ),
        (
            "JANE ROE, D.C. VALLEY CLINIC. CHIROPRACTIC - DAILY SOAP NOTE.",
            "JANE ROE, D.C. VALLEY CLINIC. CHIROPRACTIC DAILY SOAP NOTE.",
        ),
        (
            "JANE ROE, L.AC. HARBOR HEALTHCARE. VISIT NOTE - ACUPUNCTURE.",
            "JANE ROE, L.AC. HARBOR HEALTHCARE. ACUPUNCTURE VISIT NOTE.",
        ),
        (
            "JANE ROE, L.AC. HARBOR HEALTHCARE. ACUPUNCTURE VISIT NOTE - ACUPUNCTURE.",
            "JANE ROE, L.AC. HARBOR HEALTHCARE. ACUPUNCTURE VISIT NOTE.",
        ),
        (
            "JANE ROE, M.D. HARBOR IMAGING. X-RAY OF THE CHEST - PA AND LATERAL.",
            "JANE ROE, M.D. HARBOR IMAGING. X-RAY OF THE CHEST, PA AND LATERAL.",
        ),
        (
            "JANE ROE, OTR/L. HAND CLINIC. OCCUPATIONAL THERAPY DAILY NOTE - RIGHT ELBOW.",
            "JANE ROE, OTR/L. HAND CLINIC. OCCUPATIONAL THERAPY DAILY NOTE, RIGHT ELBOW.",
        ),
        ("PHYSICAL THERAPY - DAILY NOTE", "PHYSICAL THERAPY DAILY NOTE"),
    ],
)
def test_a_dash_inside_the_document_type_is_read_as_one_type(generated, expected):
    """DEMONSTRATES: a discipline in front reads on, one after moves in front, anything else
    follows a comma - every word of the type is kept."""
    assert se.tidy_title(generated) == expected


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        (
            "JANE ROE, P.T. PHYSICAL THERAPY - DAILY NOTE.",
            "JANE ROE, P.T. PHYSICAL THERAPY DAILY NOTE.",
        ),
        (
            "JANE ROE, M.D. ENCOUNTER SUMMARY - PROGRESS NOTE.",
            "JANE ROE, M.D. ENCOUNTER SUMMARY, PROGRESS NOTE.",
        ),
    ],
)
def test_a_type_right_after_the_author_is_no_facility(generated, expected):
    """GUARD: only a piece that reads as a facility is taken for one run into the type - a
    discipline or a document type before the dash stays in the type."""
    assert se.tidy_title(generated) == expected


def test_a_type_already_named_keeps_its_dash_inside_it():
    """GUARD: a line whose first piece already names the document ("..., PROGRESS REPORT -
    PR-2") is not split into a second type element."""
    out = se.tidy_title("JANE ROE, M.D., PRIMARY TREATING PHYSICIAN PROGRESS REPORT - PR-2")
    assert " - " not in out
    assert out.count("PROGRESS REPORT") == 1


# --- what is left alone ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "JANE ROE, M.D. HARBOR CLINIC. FOLLOW-UP X-RAY OF THE KNEE.",
        "JANE ROE, M.D. KERLAN-BENTON CLINIC. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2).",
        "JANE ROE, M.D. HARBOR CLINIC. MRI OF THE L4-5 LEVEL.",
        "JANE ROE, M.D. HARBOR CLINIC. PROGRESS NOTE.",
        "",
    ],
)
def test_a_title_with_no_spaced_dash_is_returned_byte_for_byte(title):
    """GUARD: a hyphen inside a word is no spaced dash, and a line without one is untouched."""
    assert se.without_dashes(title) is title


@pytest.mark.parametrize("dash", [EN, EM, "--"])
def test_an_en_or_em_dash_is_read_like_a_hyphen(dash):
    """DEMONSTRATES: the model's other dashes are spaced dashes too."""
    assert se.tidy_title(f"JANE ROE, M.D. CMC {dash} AIRPORT. PROGRESS NOTE.") == (
        "JANE ROE, M.D. CMC. PROGRESS NOTE."
    )


def test_a_stored_title_keeps_its_decoration():
    """GUARD: the review markers and the page suffix stay where they were."""
    stored = "[ManualCheck] JANE ROE, M.D. CMC - AIRPORT. PROGRESS NOTE. (Pages 3-4)"
    assert se.tidy_title(stored) == "[ManualCheck] JANE ROE, M.D. CMC. PROGRESS NOTE. (Pages 3-4)"


# --- every place a title is shown ------------------------------------------------------------

_STORED = "[ManualCheck] JANE ROE - ACME LAB - TEST RESULTS. (Pages 7-8)"


def test_the_export_drops_the_dashes_of_a_stored_title():
    """DEMONSTRATES the export half: a stored title is delivered without its dashes."""
    assert se.presentable_title(_STORED, category="14") == "JANE ROE. ACME LAB. TEST RESULTS."


def test_the_summaries_tab_drops_the_dashes_of_a_stored_title():
    """DEMONSTRATES the Summaries tab half, decoration kept for the client to strip."""
    summary = Summary(title=_STORED, edited_title=None, verified_title=None, row_category="14")
    assert documents._tab_title(summary) == (
        "[ManualCheck] JANE ROE. ACME LAB. TEST RESULTS. (Pages 7-8)"
    )


def test_a_generated_title_is_stored_without_its_dashes():
    """DEMONSTRATES the generation half: `_usable_title` runs the same clean-up."""
    assert se._usable_title("Jane Roe, M.D. CMC - Airport. Progress Note.", "ROW") == (
        "JANE ROE, M.D. CMC. PROGRESS NOTE."
    )


def test_a_reviewers_own_title_keeps_its_dashes():
    """GUARD: a title a reviewer typed is theirs, on the tab and at export."""
    typed = "JANE ROE, M.D. CMC - AIRPORT. PROGRESS NOTE."
    assert se.presentable_title(typed, reviewer_edited=True) == typed
    summary = Summary(title="X", edited_title=typed, verified_title=None, row_category="1")
    assert documents._tab_title(summary) == typed
