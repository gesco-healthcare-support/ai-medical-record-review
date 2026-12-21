"""A title never ships a placeholder where a name should be.

A reviewer, 2026-12-21, on our own model: "It couldn't seem to read the last name, but it clearly
shows under the signature typed" - the card read "CYNTHIA [ILLEGIBLE], D.C. ...". TITLE_PROMPT
already forbids both the fragment and transcribing a signature, and the Gemini box obeys it (not one
of its 27,060 stored titles holds a placeholder), so the answer is not more prompt: it is that the
record names its own doctor elsewhere 96.7% of the time, and that where it does not, the author goes
rather than a half name. See `summarize_engine.named_from_the_record`.
"""

import pytest

from app.services import summarize_engine as se

_REPORTED = "CYNTHIA [ILLEGIBLE], D.C. FOUNDATION MEDICAL GROUP, INC. PROGRESS REPORT (PR-2)"
_HER_OTHER_REPORT = "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. FOUNDATION MEDICAL GROUP, INC. PR-2"
_NAMED = "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. FOUNDATION MEDICAL GROUP, INC. PROGRESS REPORT (PR-2)"


def _pass(titles, locked=None):
    return se.named_from_the_record(titles, locked)


# --- what counts as a name nobody could read ----------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "CYNTHIA [ILLEGIBLE], D.C. CLINIC. PR-2",
        "CYNTHIA (ILLEGIBLE), D.C. CLINIC. PR-2",
        "CYNTHIA [NAME ILLEGIBLE], D.C. CLINIC. PR-2",
        "CYNTHIA ILLEGIBLE, D.C. CLINIC. PR-2",
        "CYNTHIA [UNREADABLE], D.C. CLINIC. PR-2",
        "CYNTHIA [NOT LEGIBLE], D.C. CLINIC. PR-2",
        "CYNTHIA [INDECIPHERABLE], D.C. CLINIC. PR-2",
    ],
)
def test_the_shapes_a_model_writes_for_a_name_it_cannot_read(title):
    assert se.holds_an_unreadable_name(title)


@pytest.mark.parametrize(
    "title",
    [
        "JOHN DOE, M.D. CITY CLINIC. OFFICE VISIT.",
        "JANE ROE, M.D. LEGIBLE IMAGING. MRI OF THE KNEE",  # the word inside another
        "",
    ],
)
def test_what_is_not_a_placeholder(title):
    assert not se.holds_an_unreadable_name(title)


# --- the pass -----------------------------------------------------------------------------------


def test_the_reported_title_takes_the_name_the_record_gives_it():
    """DEMONSTRATES the report."""
    assert _pass([_REPORTED, _HER_OTHER_REPORT])[0] == _NAMED


def test_the_author_goes_where_the_record_never_names_her():
    """DEMONSTRATES: a lone first name is not how the office writes a name (30 of 3,894 typed
    author names are one word), and TITLE_PROMPT asks for the author to be omitted instead."""
    assert _pass([_REPORTED])[0] == "FOUNDATION MEDICAL GROUP, INC. PROGRESS REPORT (PR-2)"


def test_two_people_of_that_first_name_in_one_record_is_not_a_guess():
    """GUARD: 3.3% of first-name groups in a record are two people - there the pass says nothing."""
    titles = [
        "CYNTHIA [ILLEGIBLE], D.C. CLINIC. PR-2",
        "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. CLINIC. PR-2",
        "CYNTHIA NGUYEN, D.C. OTHER CLINIC. PR-2",
    ]
    assert _pass(titles)[0] == "CLINIC. PR-2"


def test_a_name_is_not_borrowed_across_credentials():
    """GUARD: the physical therapist and the chiropractor are two people."""
    titles = ["CYNTHIA [ILLEGIBLE], D.C. CLINIC. PR-2", "CYNTHIA SANCHEZ, P.T. CLINIC. THERAPY"]
    assert _pass(titles)[0] == "CLINIC. PR-2"


def test_a_reviewers_own_title_is_never_rewritten():
    """GUARD: a locked title is the reviewer's, placeholder or not."""
    titles = [_REPORTED, _HER_OTHER_REPORT]
    assert _pass(titles, [True, False])[0] == _REPORTED


def test_a_reviewers_spelling_is_the_one_taken():
    titles = [
        _REPORTED,
        "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. CLINIC. PR-2",
        "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. FOUNDATION MEDICAL GROUP, INC. PR-2",
    ]
    assert _pass(titles, [False, True, False])[0] == _NAMED


def test_a_placeholder_in_the_facility_is_taken_out():
    assert _pass(["JANE SMITH, M.D. [ILLEGIBLE]. MRI OF THE KNEE"])[0] == (
        "JANE SMITH, M.D. MRI OF THE KNEE"
    )


def test_a_facility_keeps_what_can_be_read_of_it():
    assert _pass(["JANE SMITH, M.D. VALLEY CLINIC [ILLEGIBLE]. MRI OF THE KNEE"])[0] == (
        "JANE SMITH, M.D. VALLEY CLINIC. MRI OF THE KNEE"
    )


def test_an_illegible_document_is_still_an_illegible_document():
    """GUARD: the document type is left alone - the reviewers have a category for a document that
    cannot be read, and that is what its title says."""
    title = "JANE SMITH, M.D. VALLEY CLINIC. ILLEGIBLE HANDWRITTEN NOTES."
    assert _pass([title])[0] == title


def test_a_line_that_is_nothing_but_a_placeholder_is_left_for_a_reviewer_to_see():
    """GUARD: never an empty title."""
    assert _pass(["[ILLEGIBLE]"])[0] == "[ILLEGIBLE]"
    assert _pass(["CYNTHIA [ILLEGIBLE], D.C."])[0] == "CYNTHIA [ILLEGIBLE], D.C."


def test_titles_without_one_are_returned_as_they_came():
    """GUARD: the pass is reached by every record, and must cost the others nothing."""
    titles = ["JOHN DOE, M.D. CITY CLINIC. OFFICE VISIT.", "DEPOSITION OF JANE ROE"]
    assert _pass(titles) is titles


# --- through the record pass ---------------------------------------------------------------------


def test_the_record_pass_names_her_and_then_spells_her_one_way():
    """DEMONSTRATES: it runs first, so the named title joins its provider's group like any other."""
    titles = [_REPORTED, "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. FOUNDATION MEDICAL GROUP, INC. PR-2"]

    out = se.consistent_titles(titles, ["1", "1"])

    assert out[0].startswith("CYNTHIA SANCHEZ-RODRIGUEZ, D.C.")
    assert "[ILLEGIBLE]" not in out[0]


def test_the_record_pass_drops_the_author_when_nothing_names_her():
    out = se.consistent_titles([_REPORTED, "JOHN DOE, M.D. CITY CLINIC. OFFICE VISIT."], ["1", "1"])

    assert out[0] == "FOUNDATION MEDICAL GROUP, INC. PROGRESS REPORT (PR-2)"


def test_a_placeholder_that_parses_as_a_surname_is_not_taken_for_one():
    """GUARD: "CYNTHIA ILLEGIBLE, D.C." parses as a name, and counted as one it would make the
    record look like two people - and then the pass would abstain on the very title it is for."""
    titles = [
        "CYNTHIA ILLEGIBLE, D.C. CLINIC. PR-2",
        "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. CLINIC. PR-2",
    ]

    assert _pass(titles)[0] == "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. CLINIC. PR-2"


def test_a_facility_in_round_brackets_loses_the_brackets_with_the_word():
    """GUARD: the word alone would leave "VALLEY CLINIC ( )" behind."""
    assert _pass(["JANE SMITH, M.D. VALLEY CLINIC (ILLEGIBLE). MRI OF THE KNEE"])[0] == (
        "JANE SMITH, M.D. VALLEY CLINIC. MRI OF THE KNEE"
    )


def test_the_spelling_a_reviewer_typed_is_the_one_she_is_given():
    """GUARD: between two spellings of one person, the reviewer's own wins - as it does in every
    other pass - rather than the longest."""
    titles = [
        "CYNTHIA [ILLEGIBLE], D.C. CLINIC. PR-2",
        "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. CLINIC. PR-2",
        "CYNTHIA A. SANCHEZ-RODRIGUEZ, D.C. CLINIC. PR-2",
    ]

    assert _pass(titles, [False, True, False])[0] == "CYNTHIA SANCHEZ-RODRIGUEZ, D.C. CLINIC. PR-2"
