"""A hospital paper with no date of service and no signed date takes its admission date.

The senior reviewer's order, 2026-12-09, for every kind of report: the date of service; else the
date beside the author's signature or name; else the admission date; else the discharge date. A
reviewer had found one stay's discharge papers dated by the admission date on one row and the
discharge date on the next. `services/admission_dates.py` re-dates a row only when its pages leave
no doubt; every other case keeps its date.

Synthetic page text throughout; the names and dates are invented.
"""

from app.services import admission_dates
from app.services.admission_dates import admission_date, date_unsigned_hospital_papers

_PAPER = (
    "Discharge Instructions\n"
    "Patient: Sample, Pat\n"
    "Admission Date: 11/01/2026\n"
    "Discharge Date: 11/05/2026\n"
    "Follow up with your doctor in one week. Keep the wound dry.\n"
)
_SECOND_PAGE = "Take your medicine as prescribed. Call if the fever returns.\n"


def _row(date="11/05/2026", category="100", start=1, end=2):
    return {"start": start, "end": end, "date": date, "category": category, "title": "Discharge"}


def _pages(*texts):
    return lambda page: texts[page - 1] if 1 <= page <= len(texts) else ""


# --- the rule ---------------------------------------------------------------------------------


def test_an_unsigned_paper_dated_by_its_discharge_takes_the_admission_date():
    """DEMONSTRATES: no date of service, no signed date - the third step, the admission date."""
    assert admission_date(_row(), _pages(_PAPER, _SECOND_PAGE)) == "11/01/2026"


def test_a_discharge_summary_follows_the_same_order():
    """DEMONSTRATES: the order is for every kind of report, a discharge summary too."""
    assert admission_date(_row(category="16"), _pages(_PAPER, _SECOND_PAGE)) == "11/01/2026"


def test_a_two_digit_year_takes_its_century_from_the_rows_date():
    """DEMONSTRATES: the date written back always has four digits."""
    paper = "ADMIT DATE: 11/01/26  DISCH DATE: 11/05/26\nDischarge medications reviewed.\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) == "11/01/2026"


def test_a_stay_across_new_year_keeps_the_admissions_own_year():
    """DEMONSTRATES: a two-digit admission year is not pushed past its discharge."""
    paper = "Admitted: 12/30/25\nDischarged: 01/02/26\nResume your diet.\n"
    assert admission_date(_row(date="01/02/2026"), _pages(paper, _SECOND_PAGE)) == "12/30/2025"


def test_dates_written_with_the_months_name_are_read():
    """DEMONSTRATES: "November 1, 2026" counts as well as 11/01/2026."""
    paper = "Admitted: November 1, 2026\nDischarged: November 5, 2026\nRest at home.\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) == "11/01/2026"


def test_lowercase_page_text_is_read():
    """DEMONSTRATES: the labels are matched whatever case the page was read in."""
    assert admission_date(_row(), _pages(_PAPER.lower(), _SECOND_PAGE)) == "11/01/2026"


def test_the_rows_are_re_dated_and_counted():
    """DEMONSTRATES: only the row that qualifies moves; the rows given are not changed."""
    rows = [_row(), _row(date="10/02/2026", start=3, end=3)]
    out, moved = date_unsigned_hospital_papers(rows, _pages(_PAPER, _SECOND_PAGE, "Another note\n"))
    assert moved == 1
    assert [r["date"] for r in out] == ["11/01/2026", "10/02/2026"]
    assert rows[0]["date"] == "11/05/2026"


# --- what keeps its date ------------------------------------------------------------------------


def test_a_date_of_service_keeps_the_rows_date():
    """GUARD: the first step - a labelled date of service decides, not this rule. (A day other than
    the discharge, so only the date-of-service check can leave the row.)"""
    paper = _PAPER + "Date of Service: 11/03/2026\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) is None


def test_a_date_of_service_on_a_later_page_keeps_the_rows_date():
    """GUARD: any page of the row may carry the date of service."""
    assert admission_date(_row(), _pages(_PAPER, "DOS: 11/04/2026\n")) is None


def test_the_day_of_a_procedure_keeps_the_rows_date():
    """GUARD: a surgery, procedure or study date is that document's date of service."""
    paper = _PAPER + "Date of Procedure: 11/02/2026\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) is None


_ADMITTED_AND_ADVICE = (
    "Admission Date: 11/01/2026\n"
    "Follow up with your doctor in one week. Keep the wound dry and clean.\n"
)


def test_a_discharge_date_beside_a_signature_keeps_the_rows_date():
    """GUARD: the second step - the date the paper was signed decides. The discharge label's own
    date, with the signature word after it or before it."""
    after = _ADMITTED_AND_ADVICE + "Discharge Date: 11/05/2026 Electronically signed by Sample MD\n"
    before = _ADMITTED_AND_ADVICE + "Signed by Sample Doctor, MD. Discharge Date: 11/05/2026\n"
    unsigned = _ADMITTED_AND_ADVICE + "Discharge Date: 11/05/2026\n"
    assert admission_date(_row(), _pages(after, _SECOND_PAGE)) is None
    assert admission_date(_row(), _pages(before, _SECOND_PAGE)) is None
    assert admission_date(_row(), _pages(unsigned, _SECOND_PAGE)) == "11/01/2026"


def test_an_admission_date_beside_a_signature_keeps_the_rows_date():
    """GUARD: a signature on either date means the model's reading of the signature stands - the
    signature word before the date or after it."""
    before = "Dictated 11/01/2026 by Sample Doctor, MD\n"
    after = "11/01/2026 14:02 Electronically signed by Sample Doctor, MD\n"
    assert admission_date(_row(), _pages(_PAPER, before)) is None
    assert admission_date(_row(), _pages(_PAPER, after)) is None


def test_a_discharge_date_printed_on_its_own_keeps_the_rows_date():
    """GUARD: the date in a note's own heading, or beside a name, may be the paper's date."""
    heading = "11/05/2026 Nursing discharge note\nPatient left the unit in stable condition.\n"
    assert admission_date(_row(), _pages(_PAPER, heading)) is None


def test_the_same_date_under_another_label_near_the_discharge_keeps_the_rows_date():
    """GUARD: only the date a discharge label reads counts as the label's - the same day printed
    a few characters later under another label may be the paper's own date."""
    paper = "Admit: 11/01/2026 Disch: 11/05/2026 Rpt: 11/05/2026\nKeep the wound dry.\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) is None
    alone = "Admit: 11/01/2026 Disch: 11/05/2026\nKeep the wound dry.\n"
    assert admission_date(_row(), _pages(alone, _SECOND_PAGE)) == "11/01/2026"


def test_a_row_already_on_the_admission_date_is_left_alone():
    """GUARD: nothing to do."""
    assert admission_date(_row(date="11/01/2026"), _pages(_PAPER, _SECOND_PAGE)) is None


def test_a_row_dated_by_another_day_is_left_alone():
    """GUARD: a daily note inside the stay keeps its own date."""
    assert admission_date(_row(date="11/03/2026"), _pages(_PAPER, _SECOND_PAGE)) is None


def test_a_row_with_no_date_is_left_alone():
    """GUARD: "-" or anything not MM/DD/YYYY is not touched."""
    assert admission_date(_row(date="-"), _pages(_PAPER, _SECOND_PAGE)) is None


def test_a_first_page_without_both_labels_is_left_alone():
    """GUARD: the admission and the discharge date must both be labelled on the first page."""
    paper = "Discharge Date: 11/05/2026\nFollow up in one week.\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) is None
    assert admission_date(_row(), _pages(_SECOND_PAGE, _PAPER)) is None


def test_two_different_admission_dates_are_left_alone():
    """GUARD: a page naming two stays does not say which admission is this paper's."""
    paper = _PAPER + "Admission Date: 09/14/2026\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) is None


def test_an_admission_not_before_the_discharge_is_left_alone():
    """GUARD: dates the wrong way round are a misread, not a stay."""
    paper = "Admission Date: 11/09/2026\nDischarge Date: 11/05/2026\n"
    assert admission_date(_row(), _pages(paper, _SECOND_PAGE)) is None


def test_a_study_an_operation_or_a_test_is_left_alone():
    """GUARD: 3, 8 and 14 are dated by the day the study, operation or test was done."""
    for category in ("3", "8", "14"):
        assert admission_date(_row(category=category), _pages(_PAPER, _SECOND_PAGE)) is None


def test_a_row_longer_than_the_measured_length_is_left_alone():
    """GUARD: only rows up to the length that was measured."""
    pages = [_PAPER] + [_SECOND_PAGE] * 30
    row = _row(end=admission_dates._MAX_PAGES + 1)
    assert admission_date(row, _pages(*pages)) is None
    assert admission_date(_row(end=admission_dates._MAX_PAGES), _pages(*pages)) == "11/01/2026"


# --- the wiring ---------------------------------------------------------------------------------


def _segment(monkeypatch, page_text_fn):
    import app.services.segment_engine as se

    monkeypatch.setattr(se, "extract_injury_date", lambda *a, **k: "-")
    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 3)])
    monkeypatch.setattr(
        se,
        "_window_rows",
        lambda *_a: [_row(), {**_row(date="11/03/2026", start=3, end=3), "title": "Note"}],
    )
    monkeypatch.setattr(se, "_categorize", lambda pdf_path, row, *_a, **_kw: row)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False)
    return se.run_segmentation("/x.pdf", total_pages=3, page_text_fn=page_text_fn)


def test_segmentation_applies_the_order_on_the_stored_page_text(monkeypatch):
    """DEMONSTRATES the wiring: the row segmentation dated by the discharge leaves with the
    admission date; the other row keeps its own."""
    rows = _segment(monkeypatch, _pages(_PAPER, _SECOND_PAGE, "Progress note\n"))
    assert [r["date"] for r in rows] == ["11/01/2026", "11/03/2026"]


def test_segmentation_without_page_text_keeps_the_models_dates(monkeypatch):
    """GUARD: with no stored page text there is nothing to read, so nothing moves."""
    rows = _segment(monkeypatch, None)
    assert [r["date"] for r in rows] == ["11/05/2026", "11/03/2026"]
