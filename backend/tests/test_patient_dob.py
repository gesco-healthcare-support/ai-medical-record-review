"""The patient's date of birth comes from what the record prints (`services/patient_dob.py`).

DEMONSTRATES: the record's own labelled date wins over the header call's answer; the call's answer
is kept only when it is a date it could have read from the pages it was given; a stored value that
is not a date does not survive a re-detect that finds nothing.

GUARD: a date beside no label is not a date of birth; a label that is part of another phrase is
not one either; a record that prints nothing still takes the call's answer.
"""

from types import SimpleNamespace

import pytest

from app.services.extraction import _read_date_of_birth
from app.services.patient_dob import (
    date_of_birth,
    from_the_record,
    labelled_dates,
    printed_in,
    usable,
)

YEAR = 2026


# ----------------------------------------------------------------- what a page prints


@pytest.mark.parametrize(
    "printed",
    [
        "DOB: 01/02/1980",
        "DOB 1/2/80",
        "D.O.B. 01-02-1980",
        "D O B .... 01.02.1980",
        "Date of Birth: 1/2/1980",
        "DATE OF BIRTH 01 / 02 / 1980",
        "Birth Date: 01/02/1980",
        "Birthdate 1/2/1980",
        "Date Born: 01/02/1980",
        "born on 1/2/1980",
        "Date of Birth: January 2, 1980",
        "DOB: Jan. 2, 1980",
        "D.O.B. JANUARY 02 1980",
    ],
)
def test_a_date_of_birth_is_read_however_the_page_prints_it(printed):
    assert from_the_record(f"Patient name here. {printed}. Claim 123.", today_year=YEAR) == (
        "01/02/1980"
    )


@pytest.mark.parametrize(
    "printed",
    [
        "Date of injury 01/02/1980",
        "Seen on 01/02/1980 for a follow-up",
        "He was born and raised here, and on 01/02/1980 he was hurt",
        "DOB of the injury is 01/02/1980",
        "Report date: 01/02/1980",
    ],
)
def test_a_date_that_is_not_beside_a_birth_label_is_not_a_date_of_birth(printed):
    assert from_the_record(printed, today_year=YEAR) == ""


def test_a_label_a_long_way_from_the_date_is_not_read_as_its_label():
    far = "DOB" + " " * 20 + "01/02/1980"
    assert from_the_record(far, today_year=YEAR) == ""


def test_a_form_that_rules_between_the_label_and_the_date_still_reads():
    assert from_the_record("DOB | ....: 01/02/1980", today_year=YEAR) == "01/02/1980"


# ----------------------------------------------------------------- choosing between dates


def test_the_date_the_record_prints_most_often_is_the_one():
    text = "DOB: 05/06/1990 ... DOB 01/02/1980 ... D.O.B. 1/2/80 ... Date of Birth 01-02-1980"
    assert from_the_record(text, today_year=YEAR) == "01/02/1980"


def test_two_dates_printed_as_often_go_to_the_one_the_record_prints_first():
    text = "DOB: 01/02/1980 (the patient) ... later in the file DOB: 05/06/1990 (a dependant)"
    assert from_the_record(text, today_year=YEAR) == "01/02/1980"


def test_how_often_each_date_is_printed_is_counted_per_spelling():
    text = "DOB 1/2/80 and D.O.B. 01-02-1980 and DOB: 5/6/1990"
    assert dict(labelled_dates(text, today_year=YEAR)) == {"01/02/1980": 2, "05/06/1990": 1}


def test_a_record_that_prints_no_date_of_birth_says_so():
    assert from_the_record("Nothing here but a report about a knee.", today_year=YEAR) == ""


# ----------------------------------------------------------------- what is a date at all


@pytest.mark.parametrize("value", ["Not Found", "not provided", "1964", "unknown", "", "  "])
def test_an_answer_that_is_not_a_date_is_not_a_date_of_birth(value):
    assert usable(value, today_year=YEAR) == ""


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1/2/1980", "01/02/1980"),
        ("01/02/1980", "01/02/1980"),
        ("1-2-1980", "01/02/1980"),
        ("1/2/80", "01/02/1980"),
        ("1/2/26", "01/02/2026"),
        ("1/2/27", "01/02/1927"),
    ],
)
def test_a_date_is_stored_as_one_shape(value, expected):
    assert usable(value, today_year=YEAR) == expected


@pytest.mark.parametrize("value", ["13/02/1980", "01/32/1980", "01/02/1899", "01/02/2027"])
def test_a_date_nobody_could_be_born_on_is_not_one(value):
    assert usable(value, today_year=YEAR) == ""


def test_a_year_nobody_could_be_born_in_is_not_read_off_a_page_either():
    assert from_the_record("DOB: 01/02/1899", today_year=YEAR) == ""


# ----------------------------------------------------------------- is it printed at all


@pytest.mark.parametrize(
    "text",
    [
        "seen 01/02/1980 again",
        "seen 1/2/1980 again",
        "seen 1-2-80 again",
        "seen 1 / 2 / 80 again",
        "seen January 2, 1980 again",
        "seen Jan. 02 1980 again",
        "seen 2 January 1980 again",
    ],
)
def test_a_date_counts_as_printed_however_the_page_spells_it(text):
    assert printed_in("01/02/1980", text) is True


@pytest.mark.parametrize("text", ["", "nothing like it", "01/02/1981", "11/02/1980", "021980"])
def test_a_date_the_text_does_not_print_is_not_printed_in_it(text):
    assert printed_in("01/02/1980", text) is False


def test_nothing_is_not_printed_anywhere():
    assert printed_in("", "01/02/1980") is False


# ----------------------------------------------------------------- the call's own answer


def test_the_call_keeps_a_date_the_pages_it_was_given_print():
    assert _read_date_of_birth("01/02/1980", "the patient, born 1/2/80, was seen") == "01/02/1980"


def test_the_call_loses_a_date_its_pages_do_not_print():
    assert _read_date_of_birth("01/02/1980", "a report with no date of birth on it") == ""


def test_the_call_loses_an_answer_that_is_not_a_date():
    assert _read_date_of_birth("Not Found", "DOB: 01/02/1980") == ""


# ----------------------------------------------------------------- the two together


class _Session:
    """Stands in for the session `get_pages_text` reads the stored page text through."""

    def __init__(self, text):
        self.text = text

    def scalars(self, *_args, **_kwargs):
        raise AssertionError("the pages are served by the patched get_pages_text")


def _document(pages=40):
    return SimpleNamespace(id="doc-1", page_count=pages)


@pytest.fixture
def pages(monkeypatch):
    """Patch the page-text store so these tests are about the rule, not the database."""
    store = {"text": ""}

    def fake(_session, _document_id, wanted, **_kwargs):
        store["asked"] = list(wanted)
        return store["text"]

    monkeypatch.setattr("app.services.patient_dob.get_pages_text", fake)
    return store


def test_the_record_s_own_date_beats_the_call_s_answer(pages):
    pages["text"] = "page 30 of the file. DOB: 01/02/1980."
    assert date_of_birth(_Session(""), _document(), "05/06/1990", today_year=YEAR) == "01/02/1980"


def test_every_page_of_the_record_is_read_not_the_first_fifteen(pages):
    """The window the header call is given is the defect: 123 of the 150 records a reviewer
    corrected print the date only past page 15."""
    pages["text"] = "DOB: 01/02/1980"
    date_of_birth(_Session(""), _document(pages=40), "", today_year=YEAR)
    assert pages["asked"] == list(range(1, 41))


def test_the_call_s_answer_stands_where_the_record_prints_none(pages):
    pages["text"] = "a record that never labels a date of birth"
    assert date_of_birth(_Session(""), _document(), "05/06/1990", today_year=YEAR) == "05/06/1990"


def test_nothing_found_anywhere_is_nothing(pages):
    pages["text"] = "a record that never labels a date of birth"
    assert date_of_birth(_Session(""), _document(), "", today_year=YEAR) == ""


def test_an_answer_that_is_not_a_date_is_not_kept_as_the_fallback(pages):
    pages["text"] = "a record that never labels a date of birth"
    assert date_of_birth(_Session(""), _document(), "Not Found", today_year=YEAR) == ""


def test_a_record_with_no_pages_read_falls_back_to_the_call(pages):
    pages["text"] = ""
    assert (
        date_of_birth(_Session(""), _document(pages=0), "05/06/1990", today_year=YEAR)
        == "05/06/1990"
    )
