"""A visit row that ENDS on a work status or an RFA is titled from the report's own last page.

The summary's title call reads a row's first and last page images. When a work status or an RFA is
attached at the END of a report - a reviewer's merge, "One entry per date", or the automatic visit
merge - the last page is the form, and the title can name the form instead of the report. A
reviewer, 2026-12-14, on a primary treating physician's progress report with its work activity
status report on the last page, titled as the work status: "Ideally it should be titled Primary
Treating Physician's Progress Report." `visit_merge.report_page_before_forms` finds the report's
last page from the machine's draft pieces, `seed_title_pages` hands it down as ``title_last_page``,
and `summarize_engine._title_contents` reads it. The mirror of `test_title_from_the_visit_page.py`.
Synthetic rows only; no model call.
"""

import pytest

from app.db import get_sessionmaker
from app.services import jobs
from app.services import summarize_engine as se
from app.services import visit_merge
from tests.test_title_from_the_visit_page import _capturing, _document, _images, _piece, _row

_REPORT = _piece(1, 4, "1", "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)")
_WORK_STATUS = _piece(5, 5, "1", "WORK ACTIVITY STATUS REPORT")
_RFA = _piece(5, 5, "10", "REQUEST FOR AUTHORIZATION")
_STUDY = _piece(6, 6, "3", "MRI OF THE KNEE")


# --- the rule ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pieces", "row", "expected"),
    [
        ([_REPORT, _WORK_STATUS], _row(1, 5), 4),  # the reported case
        ([_REPORT, _RFA], _row(1, 5), 4),  # an RFA attached at the end
        (
            [_piece(1, 3), _piece(4, 4, "10", "REQUEST FOR AUTHORIZATION"), _WORK_STATUS],
            _row(1, 5),
            3,
        ),  # two forms at the end: the page before the first of them
        ([_REPORT, _WORK_STATUS], _row(1, 5, "2"), 4),  # a PR-4 or an initial report
        ([_REPORT, _WORK_STATUS], _row(1, 5, "5"), 4),  # a therapy note
        (
            [_piece(1, 1, "10", "REQUEST FOR AUTHORIZATION"), _piece(2, 4), _WORK_STATUS],
            _row(1, 5),
            4,
        ),  # a form at each end
        ([_piece(1, 2), _piece(3, 4), _WORK_STATUS], _row(1, 5), 4),  # the report in two pieces
    ],
    ids=["work status", "rfa", "two forms", "pr-4", "therapy", "a form at each end", "two pieces"],
)
def test_a_visit_row_that_ends_on_a_form_is_titled_from_the_report(pieces, row, expected):
    """DEMONSTRATES: the last page of the report before the form(s) at the row's end."""
    assert visit_merge.report_page_before_forms(row, pieces) == expected


@pytest.mark.parametrize(
    ("pieces", "row"),
    [
        ([_REPORT, _piece(5, 5)], _row(1, 5)),  # it ends on the report
        ([_piece(1, 3), _piece(4, 4, "1", "WORK STATUS"), _piece(5, 5)], _row(1, 5)),  # middle
        ([_REPORT, _STUDY], _row(1, 6)),  # a study at the end is not a form
        ([_WORK_STATUS], _row(5, 5)),  # the form alone
        (
            [_piece(4, 4, "10", "REQUEST FOR AUTHORIZATION"), _WORK_STATUS],
            _row(4, 5),
        ),  # forms only
        ([_REPORT, _WORK_STATUS], _row(1, 5, "10")),  # a row the reviewer kept as the RFA
        ([_REPORT, _WORK_STATUS], _row(1, 5, "3")),  # a diagnostic study
        ([_piece(1, 5, "1", "PR-2 AND WORK STATUS")], _row(1, 5)),  # one piece: nothing to go on
        ([], _row(1, 5)),  # no draft
    ],
    ids=[
        "ends on the report",
        "form in the middle",
        "study at the end",
        "form alone",
        "forms only",
        "kept as rfa",
        "study row",
        "one piece",
        "no draft",
    ],
)
def test_every_other_row_keeps_its_last_page(pieces, row):
    """GUARD: the title call's last image moves only for a visit row ending on a form piece."""
    assert visit_merge.report_page_before_forms(row, pieces) is None


# --- the title call ----------------------------------------------------------------------------


def test_the_title_call_reads_the_reports_last_page(monkeypatch):
    """DEMONSTRATES: the second image is ``title_last_page``; the first page and the text are
    unchanged."""
    pages = _images(monkeypatch)
    contents = se._title_contents("/x.pdf", {**_row(1, 5), "title_last_page": 4}, "OCR")
    assert pages == [(1, 1, 1), (4, 4, 1)]
    assert contents[:2] == ["IMG1", "IMG4"]
    assert contents[2].text.endswith("OCR")


def test_a_row_with_a_form_at_each_end_reads_the_report_both_ways(monkeypatch):
    """DEMONSTRATES: ``title_page`` and ``title_last_page`` together."""
    pages = _images(monkeypatch)
    se._title_contents("/x.pdf", {**_row(1, 5), "title_page": 2, "title_last_page": 4}, "OCR")
    assert pages == [(2, 2, 1), (4, 4, 1)]


def test_a_one_page_report_before_the_form_is_sent_once(monkeypatch):
    """GUARD: when the report's last page is the row's first, one image, not the same page twice."""
    pages = _images(monkeypatch)
    se._title_contents("/x.pdf", {**_row(1, 2), "title_last_page": 1}, "OCR")
    assert pages == [(1, 1, 1)]


@pytest.mark.parametrize("last", [None, 5, 6, 0, "4"], ids=str)
def test_a_title_last_page_outside_the_row_is_ignored(monkeypatch, last):
    """GUARD: without a usable ``title_last_page`` the call reads the row's last page, as before."""
    pages = _images(monkeypatch)
    row = _row(1, 5) if last is None else {**_row(1, 5), "title_last_page": last}
    se._title_contents("/x.pdf", row, "OCR")
    assert pages == [(1, 1, 1), (5, 5, 1)]


def test_a_title_last_page_before_the_visit_page_is_ignored(monkeypatch):
    """GUARD: a last page before the first one read is not used; the row's own last page is."""
    pages = _images(monkeypatch)
    se._title_contents("/x.pdf", {**_row(1, 5), "title_page": 3, "title_last_page": 2}, "OCR")
    assert pages == [(3, 3, 1), (5, 5, 1)]


# --- handed down from the database ---------------------------------------------------------------


def test_rows_get_the_reports_last_page_from_the_newest_draft():
    """DEMONSTRATES `seed_title_pages`: the row ending on the work status gets the report's last
    page (and no first page: it opens on the report); the study gets nothing."""
    doc_id = _document(pieces=(_REPORT, _WORK_STATUS, _STUDY))
    rows = [_row(1, 5), _row(6, 6, "3")]
    with get_sessionmaker()() as session:
        visit_merge.seed_title_pages(session, doc_id, rows)
    assert rows[0]["title_last_page"] == 4
    assert "title_page" not in rows[0]
    assert "title_last_page" not in rows[1]


def test_a_summarize_run_hands_the_reports_last_page_down(monkeypatch):
    """DEMONSTRATES the wiring: the run seeds ``title_last_page`` before the rows go to the pool."""
    from app.worker.tasks import summarize_document

    seen = []
    monkeypatch.setattr(se, "summarize_row", _capturing(seen))
    doc_id = _document(pieces=(_REPORT, _WORK_STATUS, _STUDY))
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id
    summarize_document(job_id)
    by_start = {row["start"]: row for row in seen}
    assert by_start[1]["title_last_page"] == 4
    assert "title_last_page" not in by_start[6]
