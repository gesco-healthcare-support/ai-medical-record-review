"""A form's date is the day it was signed or served, never the day someone stamped it.

The senior reviewer reported the same mistake five times across his logs of 2026-12-18, 12-21 and
2026-12-22, on both models: a Request for Authorization dated from an insurer's received stamp, a
second from a bill header, a third from a fax transmission date, and a Work Activity Status Report
from its fax date. His changelog states it as one rule.

The pass is deterministic, on stored page text, after segmentation; these tests pin when it fires
and - more of them - when it abstains, because a wrong date it writes is a date a reviewer has to
find.
"""

import pytest

from app.services import segment_engine
from app.services.stamp_dates import date_forms_by_their_own_date, own_date


def _pages(*texts):
    """A page_text_fn over pages numbered from 1."""
    by_page = {i + 1: t for i, t in enumerate(texts)}
    return lambda page: by_page.get(page, "")


def _row(date, category="10", start=1, end=1):
    return {"start": start, "end": end, "category": category, "date": date}


# --- DEMONSTRATES: the four reported shapes -----------------------------------------------------


def test_an_rfa_dated_by_an_insurers_received_stamp_takes_its_signature_date():
    # "The RFA's signature date (p. 123) is 08/14/2026; 09/15/2026 is the insurer's received stamp
    # ('SCIF RECD DATE'). Take the DOS from the signature date on the form, never a received or
    # bill stamp." The stamp prints a whole word between its keyword and its date.
    page = (
        "REQUEST FOR AUTHORIZATION\nRequesting Physician Signature Date: 08/14/2026\n"
        "SCIF RECD DATE 09/15/2026\n"
    )
    assert own_date(_row("09/15/2026"), _pages(page)) == "08/14/2026"


def test_an_rfa_dated_by_a_bill_header_takes_its_signature_date():
    page = "REQUEST FOR AUTHORIZATION\nSigned on 09/16/2026\nBill Date 09/17/2026\n"
    assert own_date(_row("09/17/2026"), _pages(page)) == "09/16/2026"


def test_a_form_dated_by_its_fax_header_takes_its_service_date():
    # "DOS = the form's Service Date, not the fax header or transmission date."
    page = "WORK ACTIVITY STATUS REPORT\nService Date: 11/18/2021\nFAX DATE 11/24/2021\n"
    assert own_date(_row("11/24/2021", category="1"), _pages(page)) == "11/18/2021"


def test_a_transmission_date_is_a_stamp_too():
    page = "AUTHORIZATION\nDate of Service 04/01/2026\nTransmission Date 04/06/2026\n"
    assert own_date(_row("04/06/2026"), _pages(page)) == "04/01/2026"


@pytest.mark.parametrize(
    "stamp", ("Received 05/20/2026", "Printed on 05/20/2026", "Scanned Date 05/20/2026")
)
def test_every_kind_of_stamp_is_recognised(stamp):
    page = f"REQUEST FOR AUTHORIZATION\nSignature Date 05/02/2026\n{stamp}\n"
    assert own_date(_row("05/20/2026"), _pages(page)) == "05/02/2026"


def test_a_two_digit_year_takes_the_rows_century():
    page = "AUTHORIZATION\nDate of Service 04/01/26\nFaxed 04/06/26\n"
    assert own_date(_row("04/06/2026"), _pages(page)) == "04/01/2026"


def test_a_four_digit_year_on_the_page_beats_the_rows():
    # The page knows its own year; the row's century is only the fallback. A form served in
    # December and received in January crosses a year end, and taking the row's would silently
    # move the date twelve months.
    page = "AUTHORIZATION\nDate of Service 12/28/2025\nReceived 01/06/2026\n"
    assert own_date(_row("01/06/2026"), _pages(page)) == "12/28/2025"


def test_a_row_exactly_at_the_length_limit_still_moves():
    page = "AUTHORIZATION\nSignature Date 03/01/2026\nFaxed 04/02/2026\n"
    row = _row("04/02/2026", start=1, end=8)
    assert own_date(row, _pages(page)) == "03/01/2026"


# --- DEMONSTRATES: it only ever moves a row OFF a stamp -----------------------------------------


def test_a_row_already_on_the_forms_own_date_is_left_alone():
    page = "REQUEST FOR AUTHORIZATION\nSignature Date: 08/14/2026\nRECEIVED 09/15/2026\n"
    assert own_date(_row("08/14/2026"), _pages(page)) is None


def test_a_row_on_neither_date_is_left_alone():
    page = "REQUEST FOR AUTHORIZATION\nSignature Date: 08/14/2026\nRECEIVED 09/15/2026\n"
    assert own_date(_row("07/01/2026"), _pages(page)) is None


def test_a_row_with_no_date_is_left_alone():
    page = "REQUEST FOR AUTHORIZATION\nSignature Date: 08/14/2026\nRECEIVED 09/15/2026\n"
    assert own_date(_row(""), _pages(page)) is None
    assert own_date(_row("-"), _pages(page)) is None


# --- DEMONSTRATES: where it abstains ------------------------------------------------------------


def test_a_form_faxed_the_day_of_the_visit_is_left_alone():
    # The same day on both labels: nothing says the row took it from the stamp.
    page = "PROGRESS NOTE\nDate of Visit: 03/05/2026\nPrinted on: 03/05/2026\n"
    assert own_date(_row("03/05/2026", category="1"), _pages(page)) is None


def test_a_stamp_day_printed_anywhere_else_is_left_alone():
    # The guard that keeps the pass off a row whose stamp day is also a day of care. The date must
    # appear ONLY as a stamp's own date, on every page of the row.
    page = "NOTE\nDate of Visit: 03/05/2026\nFax Date 04/02/2026\nSeen again 04/02/2026 in clinic\n"
    assert own_date(_row("04/02/2026", category="1"), _pages(page)) is None


def test_the_guard_reads_every_page_of_the_row():
    first = "NOTE\nDate of Visit: 03/05/2026\nFax Date 04/02/2026\n"
    second = "Follow-up appointment 04/02/2026\n"
    row = _row("04/02/2026", category="1", end=2)
    assert own_date(row, _pages(first, second)) is None
    # and with a clean second page it moves, so the test above is about the second page
    assert own_date(row, _pages(first, "nothing here")) == "03/05/2026"


def test_two_different_own_dates_leave_the_row_alone():
    # A visit date and an exam date that disagree: which one the form means is not ours to pick.
    page = "NOTE\nDate of Visit 03/01/2026\nDate of Exam 03/04/2026\nFaxed 04/02/2026\n"
    assert own_date(_row("04/02/2026", category="1"), _pages(page)) is None


def test_two_different_stamps_leave_the_row_alone():
    page = "AUTHORIZATION\nSignature Date 03/01/2026\nFaxed 04/02/2026\nReceived 04/09/2026\n"
    assert own_date(_row("04/02/2026"), _pages(page)) is None


def test_a_form_with_no_stamp_is_left_alone():
    page = "NOTE\nDate of Visit 03/01/2026\n"
    assert own_date(_row("03/01/2026", category="1"), _pages(page)) is None


def test_a_form_with_no_own_date_is_left_alone():
    page = "NOTE\nFaxed 04/02/2026\n"
    assert own_date(_row("04/02/2026", category="1"), _pages(page)) is None


def test_a_long_row_is_left_alone():
    # A report of many pages carries dates of every kind and takes its own from its heading.
    page = "NOTE\nDate of Visit 03/01/2026\nFaxed 04/02/2026\n"
    assert own_date(_row("04/02/2026", category="1", end=20), _pages(page)) is None
    # One page past the limit, so the limit is pinned on both sides.
    assert own_date(_row("04/02/2026", category="1", end=9), _pages(page)) is None


@pytest.mark.parametrize("category", ("3", "14"))
def test_a_study_and_a_lab_are_left_to_the_study_date_pass(category):
    # `study_dates` runs first and owns these two; second-guessing it is how two passes fight.
    # The page is written with a label this pass DOES read, so the category is the only reason it
    # abstains - with "Study Date", which only `study_dates` knows, it would abstain either way.
    page = "MRI OF THE KNEE\nDate of Service 01/02/2026\nReceived 01/09/2026\n"
    assert own_date(_row("01/09/2026", category=category), _pages(page)) is None
    # and the same page on a category this pass does own
    assert own_date(_row("01/09/2026", category="1"), _pages(page)) == "01/02/2026"


def test_a_page_that_was_never_read_leaves_the_row_alone():
    assert own_date(_row("04/02/2026", category="1"), lambda page: "") is None


# --- DEMONSTRATES: the pass over a list of rows -------------------------------------------------


def test_the_pass_returns_the_rows_and_counts_what_moved():
    first = "REQUEST FOR AUTHORIZATION\nSignature Date 08/14/2026\nRECD DATE 09/15/2026\n"
    second = "PROGRESS NOTE\nDate of Visit 05/01/2026\n"
    rows = [
        _row("09/15/2026", start=1, end=1),
        _row("05/01/2026", category="1", start=2, end=2),
    ]
    out, moved = date_forms_by_their_own_date(rows, _pages(first, second))
    assert moved == 1
    assert out[0]["date"] == "08/14/2026"
    assert out[1]["date"] == "05/01/2026"
    # The rows are replaced, not mutated: the caller's list is its own.
    assert rows[0]["date"] == "09/15/2026"


def test_the_pass_keeps_every_other_field():
    page = "REQUEST FOR AUTHORIZATION\nSignature Date 08/14/2026\nRECD DATE 09/15/2026\n"
    row = {**_row("09/15/2026"), "title": "REQUEST FOR AUTHORIZATION", "include": True}
    out, _ = date_forms_by_their_own_date([row], _pages(page))
    assert out[0]["title"] == "REQUEST FOR AUTHORIZATION"
    assert out[0]["include"] is True


# --- DEMONSTRATES: it is wired, and where ------------------------------------------------------


def test_run_segmentation_takes_a_form_off_its_stamp(monkeypatch):
    """DEMONSTRATES the wiring: the rule runs inside segmentation, on the stored page text, after
    the row boundaries are settled and before the injury dates."""
    se = segment_engine

    monkeypatch.setattr(se, "extract_injury_date", lambda *a, **k: "-")
    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 1)])
    monkeypatch.setattr(
        se,
        "_window_rows",
        lambda pdf_path, ws, we: [
            dict(start=1, end=1, title="RFA", date="09/15/2026", injury_date="-", flag="-")
        ],
    )

    # `_categorize` fills the row IN PLACE; the pool ignores its return value.
    def categorize(pdf_path, row, *_a, **_kw):
        row["category"] = "10"
        return row

    monkeypatch.setattr(se, "_categorize", categorize)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False, raising=False)

    page = (
        "REQUEST FOR AUTHORIZATION\nRequesting Physician Signature Date: 08/14/2026\n"
        "SCIF RECD DATE 09/15/2026\n"
    )
    rows = se.run_segmentation("/x.pdf", total_pages=1, page_text_fn=_pages(page))
    assert [row["date"] for row in rows] == ["08/14/2026"]
