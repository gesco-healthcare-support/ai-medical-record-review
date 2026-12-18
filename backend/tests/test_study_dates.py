"""A study or a lab is dated by the day it was done, not the day it was reported.

The senior reviewer's error log, 2026-12-17: three MRI reports in three records, each dated by the
report and approval date printed under the study date it should have taken. Measured on the live
box (2026-12-18): of the rows whose first page labels both, the 215 drafts that took the study date
were never moved to the report date by a reviewer, and of the 192 that took the report date a
reviewer moved 34 to the study date and none the other way.

`services/study_dates.py` re-dates a row only when its first page labels exactly one of each and
the row carries the report date; every other case keeps its date.

Synthetic page text throughout; the dates are invented.
"""

import pytest

from app.services.study_dates import date_studies_by_their_study_date, study_date

_MRI = (
    "MRI OF THE RIGHT SHOULDER WITHOUT CONTRAST\n"
    "Patient: Sample, Pat\n"
    "Study date: Aug 25, 2023     Report date: Aug 26, 2023\n"
    "IMPRESSION: Mild supraspinatus tendinosis.\n"
)
_SECOND_PAGE = "Electronically signed by the radiologist.\n"


def _row(date="08/26/2023", category="3", start=1, end=2):
    return {"start": start, "end": end, "date": date, "category": category, "title": "MRI"}


def _pages(*texts):
    return lambda page: texts[page - 1] if 1 <= page <= len(texts) else ""


# --- the rule ---------------------------------------------------------------------------------


def test_a_study_dated_by_its_report_takes_the_study_date():
    """DEMONSTRATES: the reported shape - "Study date" and "Report date" on the first page."""
    assert study_date(_row(), _pages(_MRI, _SECOND_PAGE)) == "08/25/2023"


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        # DEMONSTRATES: the other wordings of the same two dates
        ("Date of exam: 08/25/2023   Dictated: 08/26/2023", "08/25/2023"),
        ("Exam date: 08/25/2023   Transcribed on 08/26/2023", "08/25/2023"),
        ("Procedure date 08/25/2023  Approved date 08/26/2023", "08/25/2023"),
        ("Date of service: 8/25/23   Report date: 8/26/23", "08/25/2023"),
        # a lab: the specimen's day is the day of service
        ("Collected: 08/25/2023   Resulted: 08/26/2023", "08/25/2023"),
    ],
)
def test_the_labels_the_reports_print(line, expected):
    page = f"RADIOLOGY REPORT\n{line}\nIMPRESSION: Normal.\n"
    assert study_date(_row(), _pages(page)) == expected


def test_a_lab_result_follows_the_same_rule():
    """DEMONSTRATES: category 14, where the collection date is the date of service."""
    page = "LABORATORY REPORT\nCollection date: 08/25/2023\nReport date: 08/26/2023\n"
    assert study_date(_row(category="14"), _pages(page)) == "08/25/2023"


def test_every_row_the_rule_answers_for_is_re_dated():
    rows = [_row(), _row(start=3, end=3), _row(date="08/25/2023", start=5, end=5)]
    pages = _pages(_MRI, _SECOND_PAGE, _MRI, "", _MRI)
    out, moved = date_studies_by_their_study_date(rows, pages)
    assert moved == 2
    assert [row["date"] for row in out] == ["08/25/2023", "08/25/2023", "08/25/2023"]
    assert rows[0]["date"] == "08/26/2023", "the caller's own row dicts are not mutated"


# --- what the rule leaves alone ---------------------------------------------------------------


def test_a_visit_note_is_not_re_dated():
    """GUARD: only a study and a lab. A visit's date of service is the day of the visit."""
    page = "PROGRESS NOTE\nDate of service: 08/25/2023\nReport date: 08/26/2023\n"
    assert study_date(_row(category="1"), _pages(page)) is None


def test_a_row_already_on_the_study_date_is_left_alone():
    """GUARD: nothing to put right."""
    assert study_date(_row(date="08/25/2023"), _pages(_MRI)) is None


def test_a_row_on_a_third_date_is_left_alone():
    """GUARD: the row's date is neither of the two, so the page does not explain it."""
    assert study_date(_row(date="09/01/2023"), _pages(_MRI)) is None


def test_two_study_dates_on_the_page_leave_the_row_alone():
    """GUARD: a page naming two different study dates names no single day to take."""
    page = "IMAGING\nStudy date: 08/25/2023\nStudy date: 08/20/2023\nReport date: 08/26/2023\n"
    assert study_date(_row(), _pages(page)) is None


def test_a_page_with_no_report_date_leaves_the_row_alone():
    page = "MRI\nStudy date: 08/25/2023\nIMPRESSION: Normal.\n"
    assert study_date(_row(), _pages(page)) is None


def test_a_page_with_no_study_date_leaves_the_row_alone():
    page = "MRI\nReport date: 08/26/2023\nIMPRESSION: Normal.\n"
    assert study_date(_row(), _pages(page)) is None


def test_one_date_under_both_labels_leaves_the_row_alone():
    """GUARD: a study read and reported the same day needs no rule."""
    page = "MRI\nStudy date: 08/26/2023\nReport date: 08/26/2023\n"
    assert study_date(_row(), _pages(page)) is None


def test_a_row_with_no_date_of_its_own_is_left_alone():
    assert study_date(_row(date="-"), _pages(_MRI)) is None


def test_a_row_whose_first_page_was_never_read_is_left_alone():
    assert study_date(_row(), _pages("")) is None


def test_only_the_first_page_is_read():
    """GUARD: the dates come from the report's header, not from a later page of the packet."""
    later = "Study date: 01/01/2020   Report date: 08/26/2023\n"
    assert study_date(_row(), _pages("MRI header with no dates\n", later)) is None


# --- the pipeline runs it ---------------------------------------------------------------------


def test_run_segmentation_re_dates_a_study(monkeypatch):
    """DEMONSTRATES the wiring: the rule runs inside segmentation, on the stored page text, after
    the row boundaries are settled and before the injury dates."""
    import app.services.segment_engine as se

    monkeypatch.setattr(se, "extract_injury_date", lambda *a, **k: "-")
    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 2)])
    monkeypatch.setattr(
        se,
        "_window_rows",
        lambda pdf_path, ws, we: [
            dict(start=1, end=2, title="MRI", date="08/26/2023", injury_date="-", flag="-")
        ],
    )

    # `_categorize` fills the row IN PLACE; the pool ignores its return value.
    def categorize(pdf_path, row, *_a, **_kw):
        row["category"] = "3"
        return row

    monkeypatch.setattr(se, "_categorize", categorize)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False, raising=False)

    rows = se.run_segmentation("/x.pdf", total_pages=2, page_text_fn=_pages(_MRI, _SECOND_PAGE))
    assert [row["date"] for row in rows] == ["08/25/2023"]
