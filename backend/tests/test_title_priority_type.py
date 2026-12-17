"""A visit row titled as a form it holds is titled as its report instead.

The senior reviewer's error log, 2026-12-17: a row holding a primary treating physician's progress
report and its work status was titled as the work status - "it should prioritize certain titles
when applicable, such as Primary Treating Physician's Progress Report, or just Progress Report. Or
in the case of category 2, Doctor's First Report ... or Initial Evaluation."
`visit_merge.priority_piece_title` finds the row's priority draft piece, `seed_title_pages` hands
its title down as ``priority_title``, and `summarize_engine.with_priority_type` (through
`_row_title`, at generation and on the audit's corrected title) puts its document type in a title
that names a lesser form.

DEMONSTRATES: the reported case, a doctor's first report, an initial evaluation, a PR-4, the
audit's title, the seeding from the newest draft and its wiring into a summarize run.
GUARDS: a title that already names a report, a priority title that names a form too or no document,
a row of one piece, a row of another category, no priority piece. Synthetic rows only; no model
call.
"""

import pytest

from app.db import get_sessionmaker
from app.services import jobs
from app.services import summarize_engine as se
from app.services import visit_merge
from tests.test_title_from_the_visit_page import _capturing, _document, _piece, _row

_PR2 = "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)"
_AUTHOR = "JANE ROE, M.D. VALLEY ORTHOPEDICS"


# --- the type ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "priority", "expected"),
    [
        # the reported case
        (f"{_AUTHOR}. WORK ACTIVITY STATUS REPORT", "PR-2 Progress Report", f"{_AUTHOR}. {_PR2}"),
        (f"{_AUTHOR}. REQUEST FOR AUTHORIZATION", _PR2, f"{_AUTHOR}. {_PR2}"),
        (
            f"{_AUTHOR}. WORK STATUS",
            "Doctor's First Report of Occupational Injury or Illness",
            f"{_AUTHOR}. DOCTOR'S FIRST REPORT OF OCCUPATIONAL INJURY OR ILLNESS",
        ),
        (
            f"{_AUTHOR}. PRESCRIPTION",
            "Initial Evaluation",
            f"{_AUTHOR}. INITIAL EVALUATION",
        ),
        (
            f"{_AUTHOR}. PATIENT HISTORY FORM",
            "Permanent and Stationary Report (PR-4)",
            f"{_AUTHOR}. PERMANENT AND STATIONARY REPORT (PR-4)",
        ),
        # no author: the type alone
        ("WORK STATUS REPORT", _PR2, _PR2),
        # the piece's own author is not carried over
        (f"{_AUTHOR}. WORK STATUS", "PR-2 Progress Report - Kim Lee, M.D.", f"{_AUTHOR}. {_PR2}"),
    ],
    ids=[
        "work status",
        "rfa",
        "dfr",
        "initial evaluation",
        "pr-4",
        "no author",
        "piece author after",
    ],
)
def test_a_form_type_becomes_the_reports(title, priority, expected):
    """DEMONSTRATES: the form's type is replaced; the author and facility stay."""
    assert se.with_priority_type(title, priority) == expected


@pytest.mark.parametrize(
    ("title", "priority"),
    [
        (f"{_AUTHOR}. {_PR2}", "Work Status Report"),  # the title already names the report
        (f"{_AUTHOR}. CHART NOTE", _PR2),  # not a form
        (f"{_AUTHOR}. WORK STATUS", "PR-2 and Work Status Report"),  # names a form too
        (f"{_AUTHOR}. WORK STATUS", "Chart Note"),  # not a priority document
        (f"{_AUTHOR}. WORK STATUS", None),  # no priority piece
        (f"{_AUTHOR}. WORK STATUS", ""),
        (_AUTHOR, _PR2),  # the author alone
        (f"{_AUTHOR}. WORK STATUS", "Kim Lee, M.D., PR-2 Progress Report"),  # two authors
    ],
    ids=[
        "already a report",
        "not a form",
        "priority names a form",
        "not priority",
        "none",
        "empty",
        "author only",
        "piece names an author",
    ],
)
def test_every_other_title_is_kept(title, priority):
    """GUARDS: only a form's type is replaced, and only by a priority document's."""
    assert se.with_priority_type(title, priority) == title


def test_the_row_title_applies_it_to_categories_1_and_2_only():
    """DEMONSTRATES the hook in `_row_title`, at generation and on the audit's corrected title.
    GUARDS: another category keeps the form's type."""
    title = f"{_AUTHOR}. WORK STATUS REPORT"
    for category in ("1", "2"):
        row = {"category": category, "start": 1, "end": 3, "priority_title": _PR2}
        assert se._row_title(title, row) == f"{_AUTHOR}. {_PR2}"
    row = {"category": "5", "start": 1, "end": 3, "priority_title": _PR2}
    assert se._row_title(title, row) == title
    row = {"category": "1", "start": 1, "end": 3}
    assert se._row_title(title, row) == title


def test_the_audits_title_keeps_the_reports_type():
    """DEMONSTRATES: an audit correction naming the form again comes back as the report."""
    row = {"category": "1", "start": 1, "end": 3, "priority_title": _PR2}
    title = f"{_AUTHOR}. {_PR2}"
    assert se._audited_title(f"{_AUTHOR}. WORK STATUS REPORT", title, row) is None
    corrected = se._audited_title("JANE ROE, M.D. HILL CLINIC. WORK STATUS REPORT", title, row)
    assert corrected == f"JANE ROE, M.D. HILL CLINIC. {_PR2}"


# --- the piece -----------------------------------------------------------------------------------

_REPORT = _piece(1, 4, "1", "PR-2 Progress Report")
_WORK_STATUS = _piece(5, 5, "1", "WORK ACTIVITY STATUS REPORT")
_RFA = _piece(1, 1, "10", "REQUEST FOR AUTHORIZATION")
_STUDY = _piece(6, 6, "3", "MRI OF THE KNEE")


@pytest.mark.parametrize(
    ("pieces", "row", "expected"),
    [
        ([_REPORT, _WORK_STATUS], _row(1, 5), "PR-2 Progress Report"),
        (
            [_RFA, _piece(2, 5, "2", "Doctor's First Report")],
            _row(1, 5, "2"),
            "Doctor's First Report",
        ),
        ([_WORK_STATUS, _REPORT], _row(1, 5), "PR-2 Progress Report"),  # order does not matter
    ],
    ids=["report then form", "dfr after an rfa", "form then report"],
)
def test_the_priority_piece_of_a_visit_row(pieces, row, expected):
    """DEMONSTRATES: the first priority piece inside the row."""
    assert visit_merge.priority_piece_title(row, pieces) == expected


@pytest.mark.parametrize(
    ("pieces", "row"),
    [
        ([_REPORT], _row(1, 4)),  # one piece: the title call saw only the report
        ([_REPORT, _WORK_STATUS], _row(1, 5, "5")),  # a therapy row
        ([_REPORT, _WORK_STATUS], _row(1, 5, "3")),
        ([_WORK_STATUS, _piece(6, 7, "1", "CHART NOTE")], _row(5, 7)),  # no priority piece
        ([_REPORT, _WORK_STATUS], _row(5, 5)),  # the report is outside the row
    ],
    ids=["one piece", "therapy", "study", "no priority piece", "outside the row"],
)
def test_no_priority_piece(pieces, row):
    """GUARDS: a row of one piece, of another category, without a priority piece."""
    assert visit_merge.priority_piece_title(row, pieces) is None


# --- handed down from the database ---------------------------------------------------------------


def test_rows_get_the_priority_title_from_the_newest_draft():
    """DEMONSTRATES `seed_title_pages`: the visit row gets its report's title; the study nothing."""
    doc_id = _document(pieces=(_REPORT, _WORK_STATUS, _STUDY))
    rows = [_row(1, 5), _row(6, 6, "3")]
    with get_sessionmaker()() as session:
        visit_merge.seed_title_pages(session, doc_id, rows)
    assert rows[0]["priority_title"] == "PR-2 Progress Report"
    assert "priority_title" not in rows[1]


def test_a_summarize_run_hands_the_priority_title_down(monkeypatch):
    """DEMONSTRATES the wiring: the run seeds ``priority_title`` before the rows go to the pool."""
    from app.worker.tasks import summarize_document

    seen = []
    monkeypatch.setattr(se, "summarize_row", _capturing(seen))
    doc_id = _document(pieces=(_REPORT, _WORK_STATUS, _STUDY))
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id
    summarize_document(job_id)
    by_start = {row["start"]: row for row in seen}
    assert by_start[1]["priority_title"] == "PR-2 Progress Report"
    assert "priority_title" not in by_start[6]
