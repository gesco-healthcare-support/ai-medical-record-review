"""A summary title carries no date, no address and no license number.

A reviewer report of 2026-12-09, on both models: a title ending "(4/24/2026)" over a summary dated
the day before, a CT title ending in its study date, a street and city left in the title because no
comma stood between them, and a license number copied from the signature block where the
credential goes. Measured read-only on the live box the same day, over 23,535 summaries: 194 titles
carried a date, 79 a street, and reviewers who retyped such a title took the date out 115 times in
117, the street 63 times in 63 and the license number 38 times in 38 - never putting a credential
in its place. A replay of the rules below over every stored title changed 350; of the 255 of those
a reviewer had retyped, the new title came closer to the reviewer's own in 251, and no title a
reviewer typed changed.

`tidy_title` runs at generation, on the audit's corrected title, on the Summaries tab and at export,
so a stored title is delivered clean without a re-run. Synthetic titles only.
"""

import pytest

from app.api import documents
from app.models import Summary
from app.services import summarize_engine as se

# --- no date ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # the reported shapes: in brackets at the end, and after the document type
        (
            "JANE ROE, M.D. HAND CENTER. WORK STATUS REPORT (4/24/2026)",
            "JANE ROE, M.D. HAND CENTER. WORK STATUS REPORT",
        ),
        (
            "JOHN DOE, D.O. VALLEY HEALTH SYSTEM. CT OF THE LEFT UPPER EXTREMITY WITHOUT CONTRAST "
            + "10/20/2023.",
            "JOHN DOE, D.O. VALLEY HEALTH SYSTEM. CT OF THE LEFT UPPER EXTREMITY WITHOUT CONTRAST.",
        ),
        # with the word that introduced it
        (
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE DATED 01/02/2025",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE (DOS: JANUARY 2, 2025)",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. ACME CLINIC. QUALIFIED MEDICAL EVALUATION OF 1/2/25",
            "JOHN DOE, M.D. ACME CLINIC. QUALIFIED MEDICAL EVALUATION",
        ),
        ("ACME CLINIC. PROGRESS NOTE, DATE OF SERVICE 2025-01-02.", "ACME CLINIC. PROGRESS NOTE."),
        # a range goes whole
        ("ACME THERAPY. DAILY NOTES FROM 1/2/2025 TO 2/3/2025", "ACME THERAPY. DAILY NOTES"),
        ("ACME THERAPY. DAILY NOTES 01-02-2025 - 02-03-2025.", "ACME THERAPY. DAILY NOTES."),
        # every date, wherever it stands
        (
            "ACME IMAGING. MRI OF THE LEFT KNEE (1/2/2025) AND RIGHT KNEE (1/3/2025) "
            + "WITHOUT CONTRAST",
            "ACME IMAGING. MRI OF THE LEFT KNEE AND RIGHT KNEE WITHOUT CONTRAST",
        ),
        (
            "1/2/2025 JANE ROE, M.D. ACME CLINIC. PROGRESS NOTE",
            "JANE ROE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        ("ACME CLINIC. VISIT SUMMARY 2 JAN 2025.", "ACME CLINIC. VISIT SUMMARY."),
        ("ACME CLINIC. MONTHLY THERAPY REPORT, MARCH 2025", "ACME CLINIC. MONTHLY THERAPY REPORT"),
    ],
)
def test_a_date_comes_out_of_the_title(generated, expected):
    """DEMONSTRATES the fix: the date has its own column, and a title never repeats one."""
    assert se.without_dates(generated) == expected
    assert se._usable_title(generated, "ROW TITLE") == expected


@pytest.mark.parametrize(
    "title",
    [
        "MRI OF THE L4-5 LUMBAR SPINE",
        "X-RAY OF THE C5-6 LEVEL",
        "JANE ROE, M.D. ACME ORTHOPEDICS. WORK STATUS REPORT NO. 12345",
        "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)",
        # a year alone, a month and day with no year, a fraction - none is a whole date
        "ACME CLINIC. 2025 ANNUAL EVALUATION",
        "ACME CLINIC. FOLLOW-UP 1/2 OF TREATMENT",
        "ACME CLINIC. PROGRESS NOTE 10/20",
        # no such day
        "ACME CLINIC. FORM 13/45/2025",
        "A TITLE CARRYING NO DATE",
    ],
)
def test_a_title_with_no_date_is_returned_unchanged(title):
    """GUARD: only a whole date - day, month and year - is taken; everything else stays byte for
    byte, and the same string is returned."""
    assert se.without_dates(title) is title


def test_a_stored_title_keeps_its_decoration_when_its_date_goes():
    """GUARD: the review markers and the page suffix stay where they were."""
    stored = (
        "[ManualCheck] JOHN DOE, M.D. ACME. MRI OF THE KNEE 10/20/2023 [Diagnostic Study] "
        + "(Pages 3-4)"
    )
    assert se.without_dates(stored) == (
        "[ManualCheck] JOHN DOE, M.D. ACME. MRI OF THE KNEE [Diagnostic Study] (Pages 3-4)"
    )


def test_a_dashed_day_month_year_is_a_date_too():
    """DEMONSTRATES: "21-JAN-2026" at the end of a Concentra report's own title (the senior
    reviewer's error log, 2026-12-17: "The date of service belongs in the date field, not the
    title")."""
    assert se.tidy_title("JOHN NEAL, M.D. VALLEY CLINIC. PROGRESS REPORT, 21-JAN-2026.") == (
        "JOHN NEAL, M.D. VALLEY CLINIC. PROGRESS REPORT."
    )
    assert se.tidy_title("JOHN NEAL, M.D. PROGRESS REPORT JAN-21-2026") == (
        "JOHN NEAL, M.D. PROGRESS REPORT"
    )


def test_a_spine_level_and_a_form_number_are_not_dates():
    """GUARD: the dashed form must not eat what only looks like one."""
    for title in (
        "JOHN NEAL, M.D. MRI OF THE L4-5 LEVEL",
        "JOHN NEAL, M.D. VALLEY CLINIC. DWC-1 CLAIM FORM",
    ):
        assert se.tidy_title(title) == title


# --- no address --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # the reported shape: the city after the street, with no comma between them
        (
            "JANE ROE, D.C. 4240 OAK AVENUE SPRINGFIELD, DOCTOR'S FIRST REPORT OF OCCUPATIONAL "
            + "INJURY OR ILLNESS",
            "JANE ROE, D.C. DOCTOR'S FIRST REPORT OF OCCUPATIONAL INJURY OR ILLNESS",
        ),
        (
            "JANE ROE, D.C. 1234 OAK AVE SPRINGFIELD. PROGRESS NOTE.",
            "JANE ROE, D.C. PROGRESS NOTE.",
        ),
        # a direction's own period no longer cuts the street in two
        (
            "JANE ROE, M.D. 1234 E. OAK GROVE DR. SUITE 5, SPRINGFIELD, CA 92501. PROGRESS NOTE",
            "JANE ROE, M.D. PROGRESS NOTE",
        ),
        (
            "JANE ROE, M.D. 1234 E. OAK E. PINE AVE. #100 SPRING FIELD CA 92501, PROGRESS REPORT.",
            "JANE ROE, M.D. PROGRESS REPORT.",
        ),
        # a direction after the street's suffix
        ("JANE ROE, L.AC. 1234 WEST OAK AVE S. TREATMENT NOTE.", "JANE ROE, L.AC. TREATMENT NOTE."),
        # the ZIP running into the document type
        (
            "JANE ROE, L.AC. SPRINGFIELD, CA 92501 TREATMENT NOTE.",
            "JANE ROE, L.AC. TREATMENT NOTE.",
        ),
        (
            "JOHN DOE, M.D. ACME MEDICAL GROUP, CA 92501 PROGRESS NOTE",
            "JOHN DOE, M.D. ACME MEDICAL GROUP. PROGRESS NOTE",
        ),
        # a street printed without its suffix, a city and a state after it
        (
            "JANE ROE, L.AC. 1234 S MAIN UNIT B, SPRINGFIELD, CA 92501 TREATMENT NOTE.",
            "JANE ROE, L.AC. TREATMENT NOTE.",
        ),
        (
            "JOHN DOE, M.D. 1999 CENTURY PARK EAST, SPRINGFIELD, CALIFORNIA 90067 ORTHOPEDIC "
            + "MEDICAL EVALUATION",
            "JOHN DOE, M.D. ORTHOPEDIC MEDICAL EVALUATION",
        ),
        (
            "JANE ROE, L.AC. 1234 E. OAK GROVE, SPRINGFIELD, CA 92501-1234 ACUPUNCTURE NOTE.",
            "JANE ROE, L.AC. ACUPUNCTURE NOTE.",
        ),
        # the state glued to the next element with no ZIP, after a street and its city
        (
            "JANE ROE, D.C. 1234 N. ELM AVENUE, SPRINGFIELD, CA VALLEY CHIROPRACTIC PROGRESS NOTE",
            "JANE ROE, D.C. VALLEY CHIROPRACTIC PROGRESS NOTE",
        ),
        (
            "JANE ROE, D.C. 1234 OAK DRIVE NORTH SPRINGFIELD, CA. ACUPUNCTURE TREATMENT.",
            "JANE ROE, D.C. ACUPUNCTURE TREATMENT.",
        ),
        # a suite with the city after it, before the state
        (
            "JANE ROE, D.C, SUITE 100 SPRINGFIELD, CA 92501 PROGRESS NOTE.",
            "JANE ROE, D.C. PROGRESS NOTE.",
        ),
        # a ZIP misread by a digit, after the street
        (
            "JOHN DOE, M.D. ACME HAND CARE. 1234 OAK BLVD #100 SPRINGFIELD, CA 9150. "
            + "PROGRESS NOTE.",
            "JOHN DOE, M.D. ACME HAND CARE. PROGRESS NOTE.",
        ),
        # a street whose own name reads like a facility
        (
            "JOHN DOE, M.D. 1234 MEDICAL CENTER DRIVE SUITE # 200. PROGRESS NOTE",
            "JOHN DOE, M.D. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D., 1234 MEDICAL CENTER DRIVE, PROGRESS NOTE",
            "JOHN DOE, M.D. PROGRESS NOTE",
        ),
    ],
)
def test_an_address_the_piece_rules_missed_comes_out(generated, expected):
    """DEMONSTRATES the fix: the address shapes found on the live box, each ends with the author's
    element closed by its own period."""
    assert se.without_address(generated) == expected
    assert se._usable_title(generated, "ROW TITLE") == expected


@pytest.mark.parametrize(
    "title",
    [
        # a facility whose name opens on a number
        "JOHN DOE, M.D. 168 ACUPUNCTURE CENTER. ACUPUNCTURE PROGRESS NOTE.",
        "JOHN DOE, M.D. 1 STOP MEDICAL. PROGRESS NOTE",
        # a middle initial is not a direction
        "JOHN E. SMITH, M.D. ACME CLINIC. PROGRESS NOTE",
        # a street followed by a facility in one piece is not cut: it would take the facility too
        "JOHN DOE, M.D. 1234 MAIN ST VALLEY MEDICAL CLINIC. PROGRESS NOTE",
        # a lab test that opens on the state's abbreviation
        "ACME LABORATORY, CA 19-9 TUMOR MARKER",
        "MRI OF THE L4-5 LUMBAR SPINE",
    ],
)
def test_what_is_not_an_address_stays(title):
    """GUARD: no street number, suite, or city and state - no cut."""
    assert se.without_address(title) == title


def test_a_facility_named_before_its_city_and_zip_keeps_its_name():
    """GUARD: only the city, state and ZIP go; the facility in front of them stays."""
    assert se.without_address(
        "JOHN DOE, M.D. 24 HOUR CARE, SPRINGFIELD, CA 92501. PROGRESS NOTE"
    ) == ("JOHN DOE, M.D. 24 HOUR CARE. PROGRESS NOTE")


# --- no license number -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # the reported shape: the license where the credential goes
        (
            "JANE ROE, LIC. AC12345. ACME MEDICAL. ACUPUNCTURE TREATMENT NOTE.",
            "JANE ROE. ACME MEDICAL. ACUPUNCTURE TREATMENT NOTE.",
        ),
        ("JANE ROE, STATE LIC, 12345. ACME ACUPUNCTURE. NOTE", "JANE ROE. ACME ACUPUNCTURE. NOTE"),
        (
            "JANE ROE, LIC NO.: AC12345. ACME WORK HEALTH. WORK STATUS.",
            "JANE ROE. ACME WORK HEALTH. WORK STATUS.",
        ),
        (
            "JOHN DOE, STATE BAR NO. 123456. LAW OFFICES OF JOHN DOE. LETTER",
            "JOHN DOE. LAW OFFICES OF JOHN DOE. LETTER",
        ),
        ("JOHN DOE, BAR# 123456. ACME LAW GROUP. LETTER", "JOHN DOE. ACME LAW GROUP. LETTER"),
        # a slot holding only the license word, or only the code
        ("JANE ROE, STATE LIC. ACME ACUPUNCTURE. NOTE", "JANE ROE. ACME ACUPUNCTURE. NOTE"),
        ("JANE ROE, AC12345. ACME ACUPUNCTURE. NOTE", "JANE ROE. ACME ACUPUNCTURE. NOTE"),
        # the facility after the number is not made the credential
        (
            "JANE ROE, LICENSE #12345, ACME PHYSICAL THERAPY SERVICES. DAILY NOTE.",
            "JANE ROE. ACME PHYSICAL THERAPY SERVICES. DAILY NOTE.",
        ),
        # a credential that stays, and an empty bracket that goes
        ("JANE ROE, L.AC., LIC. 12345. ACME CLINIC. NOTE", "JANE ROE, L.AC. ACME CLINIC. NOTE"),
        (
            "JANE ROE, P.T. (LIC: 12345). ACME PHYSICAL THERAPY. DAILY NOTE.",
            "JANE ROE, P.T. ACME PHYSICAL THERAPY. DAILY NOTE.",
        ),
        ("JOHN DOE, M.D., NPI 1234567890. ACME CLINIC. NOTE", "JOHN DOE, M.D. ACME CLINIC. NOTE"),
        (
            "LICENSE #12345. ACME THERAPY SERVICES. DAILY NOTE.",
            "ACME THERAPY SERVICES. DAILY NOTE.",
        ),
    ],
)
def test_a_license_number_comes_out_of_the_title(generated, expected):
    """DEMONSTRATES the fix: the number and the word naming it go, and nothing is put in their
    place - as every reviewer who retyped such a title did."""
    assert se.without_license_numbers(generated) == expected
    assert se._usable_title(generated, "ROW TITLE") == expected


def test_a_street_after_the_license_word_is_an_address_not_a_license():
    """GUARD: "STATE LIC, 1234 <STREET> AVE" - the number opens a street; the street goes as an
    address, not its number as a license and its name left behind."""
    title = "JANE ROE, STATE LIC, 1234 WEST OAK AVE S. TREATMENT NOTE."
    assert se.without_license_numbers(title) == "JANE ROE. 1234 WEST OAK AVE S. TREATMENT NOTE."
    assert se.tidy_title(title) == "JANE ROE. TREATMENT NOTE."


@pytest.mark.parametrize(
    "title",
    [
        "DRIVER LICENSE COPY",
        "JANE ROE, LICENSED CLINICAL SOCIAL WORKER. ACME. EVALUATION",
        "JANE ROE, L.AC. ACME ACUPUNCTURE. TREATMENT NOTE",
        "PUBLIC HEALTH DEPARTMENT 123. LETTER",
    ],
)
def test_a_title_with_no_license_number_is_returned_unchanged(title):
    """GUARD: a credential, a document about a license, and a word ending in LIC stay."""
    assert se.without_license_numbers(title) is title


# --- every surface --------------------------------------------------------------------------------

_STORED = (
    "[ManualCheck] JANE ROE, LIC. AC12345. 4240 OAK AVENUE SPRINGFIELD. ACUPUNCTURE TREATMENT NOTE "
    + "(4/24/2026) (Pages 7-8)"
)


def test_the_export_cleans_a_title_stored_before_this_fix():
    """DEMONSTRATES the export half: a stored title is delivered clean without a re-run."""
    assert se.presentable_title(_STORED, category="5") == "JANE ROE. ACUPUNCTURE TREATMENT NOTE"


def test_the_summaries_tab_cleans_a_title_stored_before_this_fix():
    """DEMONSTRATES the Summaries tab half: the tab runs the same `tidy_title` as the export, and
    keeps the stored title's decoration for the client to strip."""
    summary = Summary(title=_STORED, edited_title=None, verified_title=None, row_category="5")
    assert documents._tab_title(summary) == (
        "[ManualCheck] JANE ROE. ACUPUNCTURE TREATMENT NOTE (Pages 7-8)"
    )


def test_the_audits_corrected_title_is_cleaned_too():
    """DEMONSTRATES: the audit's title goes through `_usable_title` like a generated one."""
    assert se._usable_title("Jane Roe, M.D. Acme Clinic. Progress Note 1/2/2025", "ROW") == (
        "JANE ROE, M.D. ACME CLINIC. PROGRESS NOTE"
    )


def test_a_reviewers_own_title_keeps_its_date_and_license():
    """GUARD: a title a reviewer typed is theirs - only the older address rule touches it, and it
    stays on the Summaries tab exactly as typed."""
    typed = "JANE ROE, LIC. AC12345. ACME CLINIC. PROGRESS NOTE 1/2/2025"
    assert se.presentable_title(typed, reviewer_edited=True) == typed
    summary = Summary(title="X", edited_title=typed, verified_title=None, row_category="5")
    assert documents._tab_title(summary) == typed


# THE AGENCY THAT PRINTS THE FORM IS NOT THE FACILITY (2026-12-24 reviewer log). California prints
# its own name across the top of every DWC form, so the letterhead TITLE_PROMPT sends the model to
# is the state's rather than the clinic's. Measured over the live box's 27,681 stored titles: 59
# change, and of the 12 a reviewer had retyped, 12 read closer to what they typed and none further.
def test_an_agency_standing_where_the_facility_goes_is_dropped():
    """DEMONSTRATES: a facility element that is nothing but the agency printing the form goes."""
    assert (
        se.without_agencies(
            "JANE SMITH, M.D. STATE OF CALIFORNIA DIVISION OF WORKERS' COMPENSATION."
            " PROGRESS REPORT"
        )
        == "JANE SMITH, M.D. PROGRESS REPORT"
    )
    assert (
        se.without_agencies(
            "JANE SMITH, M.D. DEPARTMENT OF INDUSTRIAL RELATIONS. VALLEY CLINIC. PROGRESS REPORT"
        )
        == "JANE SMITH, M.D. VALLEY CLINIC. PROGRESS REPORT"
    )
    # ...and as one comma piece inside the facility element.
    assert (
        se.without_agencies("JANE SMITH, M.D. STATE OF CALIFORNIA, VALLEY CLINIC. PROGRESS REPORT")
        == "JANE SMITH, M.D. VALLEY CLINIC. PROGRESS REPORT"
    )


def test_a_real_facility_that_merely_reads_like_the_agency_is_kept():
    """GUARD: the element has to be nothing BUT the agency."""
    for title in (
        "JANE SMITH, M.D. CALIFORNIA ORTHOPEDIC CLINIC. PROGRESS REPORT",
        "JANE SMITH, M.D. STATE STREET MEDICAL GROUP. PROGRESS REPORT",
        "JANE SMITH, M.D. CALIFORNIA DIVISION OF SPORTS MEDICINE. PROGRESS REPORT",
        "JANE SMITH, M.D. VALLEY CLINIC. PROGRESS REPORT",
    ):
        assert se.without_agencies(title) == title


def test_a_document_the_agency_issues_or_receives_keeps_it():
    """GUARD: on these the agency is who the document is for, and a reviewer keeps it.

    Before this exception the rule moved category 7 and 10 titles the wrong way nine times."""
    for title in (
        "JANE SMITH, M.D. WORKERS' COMPENSATION APPEALS BOARD."
        " APPLICATION FOR ADJUDICATION OF CLAIM",
        "JANE SMITH, M.D. STATE OF CALIFORNIA. DECLARATION OF READINESS TO PROCEED",
        "JANE SMITH, M.D. STATE OF CALIFORNIA. REQUEST FOR AUTHORIZATION",
        "JANE SMITH, M.D. STATE OF CALIFORNIA. FINDINGS AND AWARD",
    ):
        assert se.without_agencies(title) == title


def test_the_author_and_the_document_type_are_never_touched():
    """GUARD: only the middle elements are facility slots, the same line `without_places` draws."""
    # Two elements: the agency sits where the AUTHOR goes, and we cannot tell it is not one.
    assert se.without_agencies("STATE OF CALIFORNIA. PROGRESS REPORT") == (
        "STATE OF CALIFORNIA. PROGRESS REPORT"
    )
    # The last element is the document type by TITLE_PROMPT's contract.
    assert se.without_agencies("JANE SMITH, M.D. VALLEY CLINIC. DWC FORM RFA") == (
        "JANE SMITH, M.D. VALLEY CLINIC. DWC FORM RFA"
    )
    assert se.without_agencies("") == ""
    assert se.without_agencies("   ") == "   "


def test_the_agency_is_dropped_through_tidy_title():
    """DEMONSTRATES: it runs on every generated and delivered title, so stored titles read right."""
    assert se.tidy_title(
        "JANE SMITH, M.D. STATE OF CALIFORNIA DIVISION OF WORKERS' COMPENSATION. "
        "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT"
    ).startswith("JANE SMITH, M.D. PRIMARY TREATING")


def test_a_facility_whose_name_begins_with_the_agency_is_kept():
    """GUARD: a listed name may only be followed by ANOTHER agency name, never by real words."""
    assert (
        se.without_agencies(
            "JANE SMITH, M.D. STATE OF CALIFORNIA REHABILITATION CENTER. PROGRESS REPORT"
        )
        == "JANE SMITH, M.D. STATE OF CALIFORNIA REHABILITATION CENTER. PROGRESS REPORT"
    )
    # ...but two agency names written as one still go.
    assert (
        se.without_agencies(
            "JANE SMITH, M.D. STATE OF CALIFORNIA DEPARTMENT OF INDUSTRIAL RELATIONS. PROGRESS REPORT"
        )
        == "JANE SMITH, M.D. PROGRESS REPORT"
    )


def test_the_agency_in_the_first_or_last_slot_is_left_alone():
    """GUARD: dropping either would take the author or the document type with it.

    The model does sometimes put the letterhead where the type goes, and a title that loses its
    last element says nothing at all about what the document is."""
    author = "STATE OF CALIFORNIA. VALLEY CLINIC. PROGRESS REPORT"
    assert se.without_agencies(author) == author
    last = "JANE SMITH, M.D. VALLEY CLINIC. STATE OF CALIFORNIA"
    assert se.without_agencies(last) == last
    # A line with nothing but a document type is not two elements to rejoin.
    assert se.without_agencies("PROGRESS REPORT") == "PROGRESS REPORT"


# ONE SPELLING FOR A CREDENTIAL (the senior reviewer, 2026-12-29). "I think it looks better to be
# consistent, either with periods or without. It can be a hassle to change it every time manually,
# so we usually don't bother, but I say we keep the periods." The second clause is what settles the
# measurement: in the titles reviewers TYPE the house spelling wins 3,161 to 232 (M.D. 1,674 to 24,
# P.T. 294 to 56), while titles they merely retyped keep whatever the model wrote.
def test_an_author_credential_is_written_the_house_way():
    """DEMONSTRATES: the fifteen house credentials get their periods, closed or not."""
    assert se.with_credentials_spelled("JANE SMITH, PT. VALLEY CLINIC. PROGRESS NOTE") == (
        "JANE SMITH, P.T. VALLEY CLINIC. PROGRESS NOTE"
    )
    assert se.with_credentials_spelled("JANE SMITH, DPT. VALLEY CLINIC. THERAPY NOTE") == (
        "JANE SMITH, D.P.T. VALLEY CLINIC. THERAPY NOTE"
    )
    assert se.with_credentials_spelled("JANE SMITH, NP. VALLEY CLINIC. PROGRESS NOTE") == (
        "JANE SMITH, N.P. VALLEY CLINIC. PROGRESS NOTE"
    )
    # ...and with nothing after it at all.
    assert se.with_credentials_spelled("JANE SMITH, PT") == "JANE SMITH, P.T."


def test_a_credential_already_written_the_house_way_is_untouched():
    """GUARD: no churn on the titles that are already right."""
    for title in (
        "JANE SMITH, M.D. VALLEY CLINIC. PROGRESS NOTE",
        "JANE SMITH, L.AC. VALLEY CLINIC. ACUPUNCTURE NOTE",
        "JANE SMITH, PSY.D. VALLEY CLINIC. REPORT",
    ):
        assert se.with_credentials_spelled(title) == title


def test_a_credential_reviewers_write_plain_keeps_its_spelling():
    """GUARD: only the fifteen with a settled dotted form are respelled."""
    for title in (
        "JANE SMITH, PA-C. VALLEY CLINIC. PROGRESS NOTE",
        "JANE SMITH, OTD. VALLEY CLINIC. THERAPY NOTE",
        "JANE SMITH, FNP-C. VALLEY CLINIC. PROGRESS NOTE",
    ):
        assert se.with_credentials_spelled(title) == title


def test_it_leaves_a_run_on_to_the_rule_that_owns_it():
    """GUARD: `with_credential_closed` has to decide whether what follows is an element at all.

    Respelling first would prejudge that, so a credential with no period and a word after it is
    left alone here - and the two together still produce the house spelling."""
    assert se.with_credentials_spelled("JANE SMITH, MD VALLEY CLINIC. PROGRESS NOTE") == (
        "JANE SMITH, MD VALLEY CLINIC. PROGRESS NOTE"
    )
    assert se.tidy_title("JANE SMITH, MD VALLEY CLINIC. PROGRESS NOTE").startswith(
        "JANE SMITH, M.D. VALLEY CLINIC"
    )
    # A second credential after the first is not the author's own, and is left as written.
    assert se.with_credentials_spelled("JANE SMITH, MD QME. VALLEY CLINIC. REPORT") == (
        "JANE SMITH, MD QME. VALLEY CLINIC. REPORT"
    )


def test_a_facility_before_the_comma_is_not_given_a_credential():
    """GUARD: the same test `with_credential_closed` makes - a practice is not a person."""
    for title in (
        "VALLEY CLINIC, PT. PROGRESS NOTE",
        "PHYSICAL THERAPY ASSOCIATES, PT. THERAPY NOTE",
        "",
    ):
        assert se.with_credentials_spelled(title) == title


def test_the_house_spelling_reaches_a_stored_title():
    """DEMONSTRATES: it runs in tidy_title, so the Summaries tab and the export read right."""
    assert se.tidy_title("JANE SMITH, PT. VALLEY CLINIC. THERAPY NOTE").startswith(
        "JANE SMITH, P.T."
    )
