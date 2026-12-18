"""A summary title keeps a facility, not a board certification, a specialty or a role.

The senior reviewer's error log, 2026-12-17, on one surgeon's fifteen reports in one record: the
board line, the practice's tagline and the specialty were all read into the title where the facility
goes, and his name was printed twice. "Board certifications and specialty descriptions are not
credentials or facilities"; "the author's name should appear once".

MEASURED read-only on the live box (2026-12-18) over the 4,640 summary titles a reviewer has
retyped, each rule scored on its own against what they typed:

    board, academy or fellowship   113 titles change   43 closer to the reviewer, 8 further
    role, not a credential          39                 13 closer, 3 further
    a surgical specialty element    55                 16 closer, 5 further - narrowed to a whole
                                   element naming surgery, because reviewers keep "<NAME>, M.D.,
                                   ORTHOPAEDIC SURGEON" and keep "PHYSICAL MEDICINE AND
                                   REHABILITATION"

The log's fourth point, the author named twice, is NOT here: scored on its own it moved 5 titles
closer to a reviewer's own and 8 further, so the corpus refuses it. A practice named after its own
doctor ("<NAME>, D.C. CHIROPRACTIC CORPORATION") is the facility, and the one acupuncturist whose
letterhead prints the name twice had seven titles a reviewer retyped and left doubled. A facility
that is ONLY the author's name is still dropped, by the older `_without_own_practice`.

What the same log asked for and the corpus refused: dropping a second credential. Reviewers keep
them - DPT 67 times, PTA 64, QME 28, FAAOS 10 - so no rule touches those.

Synthetic titles only.
"""

import pytest

from app.services import summarize_engine as se

# --- a board certification, an academy, a fellowship ------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # DEMONSTRATES: the reported shape - the board line where the facility goes
        (
            "EDWIN HALE, M.D. CERTIFIED DIPLOMATE AMERICAN BOARD OF ORTHOPEDIC SURGERY. "
            "FOLLOW-UP REPORT OF A PRIMARY TREATING PHYSICIAN.",
            "EDWIN HALE, M.D. FOLLOW-UP REPORT OF A PRIMARY TREATING PHYSICIAN.",
        ),
        # the same line as a comma piece of the author's own element
        (
            "EDWIN HALE, M.D., CERTIFIED DIPLOMATE AMERICAN BOARD OF ORTHOPEDIC SURGERY. "
            "VALLEY CLINIC. FOLLOW-UP REPORT.",
            "EDWIN HALE, M.D. VALLEY CLINIC. FOLLOW-UP REPORT.",
        ),
        # an academy
        (
            "FRANK HEATH, M.D. AMERICAN ACADEMY OF ORTHOPAEDIC SURGEONS. "
            "SUPPLEMENTAL TO PANEL QUALIFIED MEDICAL EVALUATION.",
            "FRANK HEATH, M.D. SUPPLEMENTAL TO PANEL QUALIFIED MEDICAL EVALUATION.",
        ),
        # "board certified ..." run into the document type behind a comma
        (
            "KEVIN PRATT, M.D. BOARD CERTIFIED ORTHOPEDIC SURGEON, "
            "PRIMARY TREATING PHYSICIAN'S SUPPLEMENTAL REPORT.",
            "KEVIN PRATT, M.D. PRIMARY TREATING PHYSICIAN'S SUPPLEMENTAL REPORT.",
        ),
        (
            "PAULA REED, M.D. DIPLOMATE, AMERICAN BOARD OF ANESTHESIOLOGY, "
            "FELLOWSHIP-TRAINED IN PAIN MEDICINE. PAIN CONSULTATION.",
            "PAULA REED, M.D. PAIN CONSULTATION.",
        ),
    ],
)
def test_a_board_certification_is_not_a_facility(generated, expected):
    assert se.tidy_title(generated) == expected


# --- a surgical specialty ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # DEMONSTRATES: the specialty where the facility goes, on twelve of one record's titles
        (
            "EDWIN HALE, M.D. ORTHOPEDIC SURGERY, SPINE SURGERY. DISABILITY STATUS.",
            "EDWIN HALE, M.D. DISABILITY STATUS.",
        ),
        (
            "RONALD GALE, M.D. ORTHOPAEDIC SURGEON. VALLEY OCC-MED GROUP. "
            "CONSULTING PHYSICIAN'S INITIAL EVALUATION REPORT.",
            "RONALD GALE, M.D. VALLEY OCC-MED GROUP. "
            "CONSULTING PHYSICIAN'S INITIAL EVALUATION REPORT.",
        ),
        # the practice's tagline, joined by an ampersand or a dash
        (
            "EDWIN HALE, M.D. DISORDERS & SURGERY OF THE SPINE. FOLLOW-UP REPORT.",
            "EDWIN HALE, M.D. FOLLOW-UP REPORT.",
        ),
        (
            "EDWIN HALE, M.D. DISORDERS - SURGERY OF THE SPINE. FOLLOW-UP REPORT.",
            "EDWIN HALE, M.D. FOLLOW-UP REPORT.",
        ),
    ],
)
def test_a_specialty_is_not_a_facility(generated, expected):
    assert se.tidy_title(generated) == expected


@pytest.mark.parametrize(
    "title",
    [
        # GUARD: a facility that carries a word of its own keeps its name, specialty words and all
        "JANE ROPER, M.D. ARROWHEAD ORTHOPAEDICS. OFFICE VISIT.",
        "JANE ROPER, M.D. PRECISION ORTHOPEDICS AND SPORTS MEDICINE. OFFICE VISIT.",
        "JANE ROPER, M.D. CEDARS-WEST ORTHOPAEDICS. OFFICE VISIT.",
        # GUARD: a department rather than a surgery - reviewers keep both of these
        "BRAD ANDREWS, M.D. PHYSICAL MEDICINE AND REHABILITATION. DOCTOR'S WORK STATUS REPORT.",
        "JOHN LEPP, PA-C. FAMILY MEDICINE. CLINICAL ENCOUNTER SUMMARY.",
        # GUARD: body parts fall outside the vocabulary, so this practice line stays
        "JANE ROPER, D.P.M. PODIATRIC MEDICINE AND SURGERY OF THE FOOT AND ANKLE. OFFICE VISIT.",
        # GUARD: the specialty as the author's own comma piece is how reviewers write it
        "DAVID BARR, M.D., ORTHOPAEDIC SURGEON. OCCSPECIALISTS. PHYSICIAN PROGRESS REPORT.",
        # GUARD: a second credential is kept - the corpus refused that part of the log
        "FRANK HEATH, M.D., FAAOS. VALLEY CLINIC. OFFICE VISIT.",
        "ANDREA DUNN, P.T., D.P.T., O.C.S. KAISER PERMANENTE. PHYSICAL THERAPY NOTE.",
        "BRUCE WARD, O.M.D., L.AC., QME. BELL COMMUNITY MEDICAL GROUP. ENCOUNTER NOTE.",
        # GUARD: the document type is never dropped, whatever it names
        "JANE ROPER, M.D. ORTHOPAEDIC SURGERY CONSULTATION.",
        "JANE ROPER, M.D. VALLEY CLINIC. ORTHOPAEDIC SURGERY.",
        # GUARD: one word is a name, not a specialty line - a department stands as it is written
        "JANE ROPER, M.D. ORTHOPAEDICS. OFFICE VISIT.",
    ],
)
def test_a_facility_a_department_and_a_credential_are_kept(title):
    assert se.tidy_title(title) == title


# --- a role is not a credential ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        # DEMONSTRATES: the patient as the author of their own claim form
        (
            "FRANK RIVERS, EMPLOYEE. WORKERS' COMPENSATION CLAIM FORM (DWC 1).",
            "FRANK RIVERS. WORKERS' COMPENSATION CLAIM FORM (DWC 1).",
        ),
        (
            "DANIEL PAGE, PHYSICIAN. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2).",
            "DANIEL PAGE. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2).",
        ),
        (
            "ROBERT SUMMERS, WORKERS' COMPENSATION ADMINISTRATIVE LAW JUDGE. "
            "WORKERS' COMPENSATION APPEALS BOARD. AWARD.",
            "ROBERT SUMMERS. WORKERS' COMPENSATION APPEALS BOARD. AWARD.",
        ),
    ],
)
def test_a_role_is_not_a_credential(generated, expected):
    assert se.tidy_title(generated) == expected


# --- the rules never empty a title ------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        # GUARD: a line of one element has no facility slot to clean
        "ORTHOPEDIC SURGERY, SPINE SURGERY",
        "CERTIFIED DIPLOMATE AMERICAN BOARD OF ORTHOPEDIC SURGERY",
        # GUARD: author and type alone, with nothing between them
        "EDWIN HALE, M.D. DISABILITY STATUS.",
        "",
    ],
)
def test_a_title_is_never_emptied(title):
    assert se.tidy_title(title) == title


def test_a_title_that_is_only_a_qualification_and_a_type_keeps_both():
    # GUARD: dropping the qualification would leave one element, so the title is left as it came.
    title = "CERTIFIED DIPLOMATE AMERICAN BOARD OF ORTHOPEDIC SURGERY. FOLLOW-UP REPORT."
    assert se.tidy_title(title) == title


def test_a_stored_titles_decoration_is_kept_where_it_was():
    # GUARD: the tag and the page suffix a stored title carries are not part of the header line.
    stored = (
        "[ManualCheck] EDWIN HALE, M.D. ORTHOPEDIC SURGERY, SPINE SURGERY. "
        "DISABILITY STATUS. (Pages 88-90)"
    )
    assert se.tidy_title(stored) == (
        "[ManualCheck] EDWIN HALE, M.D. DISABILITY STATUS. (Pages 88-90)"
    )


def test_a_second_name_and_a_doctors_own_practice_are_kept():
    # GUARD: the log also asked that the author be named once. The corpus refused it (see the
    # module note), so a second person and a practice named after its own doctor are both kept.
    for title in (
        "NICOLE CASS, P.A.C. EDWIN HALE, M.D. FOLLOW-UP REPORT OF A PRIMARY TREATING PHYSICIAN.",
        "MARCO MAJOR, D.C. MARCO MAJOR, D.C. CHIROPRACTIC CORPORATION. "
        "REQUEST FOR AUTHORIZATION FOR MEDICAL TREATMENT.",
    ):
        assert se.tidy_title(title) == title
