"""What the pages behind a summary say about it (`app/services/summary_checks.py`), for the
Summaries tab's generic "Needs a look" flag.

DEMONSTRATES: a row whose pages mostly did not read as text is hard to read; a row whose own page
numbering skips or stops short, the missing pages nowhere in the record, has pages missing; both are
stored on every summary of the record when a summarize run ends, and the listing sends them.
GUARDS: a row that reads well, a numbering that is complete, starts after page 1, has an unlabelled
page, a huge total, or whose missing pages are elsewhere in the record; a failure never costs the
run.
"""

import uuid

import pytest
from sqlalchemy import select

from app.db import get_sessionmaker
from app.models import Document, Job, PageText, Summary, User
from app.services import summary_checks
from app.services.summary_checks import (
    HARD_TO_READ,
    PAGES_MISSING,
    hard_to_read,
    mark_page_checks,
    page_hard_to_read,
    pages_missing,
)
from app.worker import tasks
from tests.conftest import unique_test_email

_PROSE = (
    "The patient was seen today for follow up of the lower back. She reports the pain is better "
    "with the home exercises and the medication. Examination shows a normal gait and full range."
)
_GARBLED = "~~ |l1 ,: ;; rn' 7Zx vvq ## 0O0 :: lI| xxkkq ..,, " * 6


def _numbered(page: int, total: int) -> str:
    return f"Page {page} of {total}\n{_PROSE}"


# --- one page, one row ----------------------------------------------------------------------------


def test_a_page_that_reads_as_prose_is_not_hard_to_read():
    assert not page_hard_to_read(_PROSE)


@pytest.mark.parametrize(
    "text",
    [None, "", "Signature: ____", _GARBLED],
    ids=["not read", "blank", "almost no letters", "garbled"],
)
def test_a_page_that_did_not_read_as_text_is_hard_to_read(text):
    assert page_hard_to_read(text)


def test_a_row_is_hard_to_read_when_at_least_half_its_pages_are():
    assert hard_to_read([_PROSE, _GARBLED])
    assert hard_to_read([None])
    assert not hard_to_read([_PROSE, _PROSE, _GARBLED])
    assert not hard_to_read([])


def test_a_numbering_that_stops_short_with_the_rest_nowhere_is_pages_missing():
    row = [_numbered(1, 3), _numbered(2, 3)]
    assert pages_missing(row, {3: {1, 2}})


def test_a_numbering_that_skips_a_page_is_pages_missing():
    row = [_numbered(1, 4), _numbered(2, 4), _numbered(4, 4)]
    assert pages_missing(row, {4: {1, 2, 4}})


def test_a_missing_page_found_elsewhere_in_the_record_is_not_missing():
    """GUARD: the page is in the record, in another row - a boundary question, not a gap."""
    row = [_numbered(1, 3), _numbered(2, 3)]
    assert not pages_missing(row, {3: {1, 2, 3}})


@pytest.mark.parametrize(
    "row",
    [
        [_numbered(1, 2), _numbered(2, 2)],  # complete
        [_numbered(2, 3), _numbered(3, 3)],  # starts after page 1: a first page is often unnumbered
        [_numbered(1, 4), _PROSE, _numbered(2, 4)],  # a page without the label: it may be page 3
        [_numbered(1, 3)],  # one labelled page proves no numbering
        [_numbered(1, 90), _numbered(2, 90)],  # a fax or Bates counter, not a document's own
        [_PROSE, _PROSE],  # no labels at all
    ],
    ids=["complete", "starts after 1", "unlabelled page", "one page", "huge total", "no labels"],
)
def test_a_numbering_that_proves_nothing_missing_is_left_alone(row):
    assert not pages_missing(row, {})


# --- a record -------------------------------------------------------------------------------------


def _record(session, pages: dict[int, str | None], spans: list[tuple[int, int]]) -> str:
    """A record with page texts (None: a page whose reading failed) and one summary per span."""
    user = User(email=unique_test_email(), name="Checks", password="x", active=True)
    session.add(user)
    session.flush()
    doc_id = str(uuid.uuid4())
    session.add(
        Document(
            id=doc_id,
            user_id=user.id,
            original_filename="synthetic.pdf",
            stored_path="/nonexistent/synthetic.pdf",
            sha256="0" * 64,
            page_count=max(pages),
        )
    )
    session.flush()
    for page, text in pages.items():
        session.add(
            PageText(
                document_id=doc_id,
                page=page,
                text=text or "",
                char_count=len(text or ""),
                extract_ok=text is not None,
            )
        )
    job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
    session.add(job)
    session.flush()
    for idx, (start, end) in enumerate(spans):
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=idx,
                title=f"ENTRY {idx}",
                date="01/02/2026",
                text="A synthetic summary.",
                row_start=start,
                row_end=end,
                row_category="1",
            )
        )
    session.commit()
    return doc_id


def _checks(session, doc_id: str) -> list:
    return [
        s.page_checks
        for s in session.scalars(
            select(Summary).where(Summary.document_id == doc_id).order_by(Summary.idx)
        ).all()
    ]


def test_every_summary_of_the_record_gets_what_its_pages_say():
    with get_sessionmaker()() as session:
        doc_id = _record(
            session,
            {
                1: _PROSE,
                2: _PROSE,
                3: _GARBLED,
                4: None,
                5: _numbered(1, 3),
                6: _numbered(2, 3),
            },
            [(1, 2), (3, 4), (5, 6), (7, 7)],
        )
        document = session.get(Document, doc_id)
        flagged = mark_page_checks(session, document)
        session.commit()

        assert flagged == 3
        assert _checks(session, doc_id) == [
            [],
            [HARD_TO_READ],
            [PAGES_MISSING],
            [HARD_TO_READ],  # page 7 was never read
        ]


def test_a_record_without_summaries_is_left_alone():
    with get_sessionmaker()() as session:
        doc_id = _record(session, {1: _PROSE}, [])
        assert mark_page_checks(session, session.get(Document, doc_id)) == 0


def test_the_end_of_a_summarize_run_marks_the_record():
    """DEMONSTRATES the worker's hook, which both ends of a run call."""
    with get_sessionmaker()() as session:
        doc_id = _record(session, {1: _GARBLED}, [(1, 1)])
        tasks._mark_page_checks(session, doc_id)
        session.expire_all()
        assert _checks(session, doc_id) == [[HARD_TO_READ]]


def _summarize(monkeypatch, doc_id: str) -> None:
    """One summarize job on the record, the model call stubbed."""
    import app.services.summarize_engine as se
    from app.services import jobs
    from app.worker.tasks import summarize_document

    monkeypatch.setattr(
        se,
        "summarize_row",
        lambda pdf_path, row, model=None, prompt=None, standalone_studies=None, **_kw: {
            "summaryTitle": "ENTRY",
            "summaryDate": "01/02/2026",
            "summaryText": "A synthetic summary.",
            "manualCheck": "",
            "sourceText": "x",
        },
    )
    with get_sessionmaker()() as session:
        job_id = jobs.create_job(session, doc_id, "summarize", model="m", prompt_version="1").id
    summarize_document(job_id)
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).state == "done"


def test_a_summarize_run_marks_its_summaries_when_it_ends(monkeypatch, tmp_path):
    """DEMONSTRATES both ends of a run: one that summarizes, and one with nothing left to do."""
    from app.config import get_settings
    from app.models import ReviewRow

    monkeypatch.setattr(get_settings(), "upload_folder", str(tmp_path))
    with get_sessionmaker()() as session:
        doc_id = _record(session, {1: _PROSE, 2: _GARBLED}, [])
        for idx, page in enumerate((1, 2)):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=page,
                    end=page,
                    category="1",
                    title="A",
                    date="01/02/2026",
                    injury_date="-",
                    flag="-",
                    include=True,
                )
            )
        session.commit()

    _summarize(monkeypatch, doc_id)
    with get_sessionmaker()() as session:
        assert _checks(session, doc_id) == [[], [HARD_TO_READ]]
        for summary in session.scalars(select(Summary).where(Summary.document_id == doc_id)):
            summary.page_checks = None
        session.commit()

    _summarize(monkeypatch, doc_id)  # nothing left to summarize: the record is marked again
    with get_sessionmaker()() as session:
        assert _checks(session, doc_id) == [[], [HARD_TO_READ]]


def test_a_failed_check_never_costs_the_run(monkeypatch):
    """GUARD: the summaries are stored already; the flag is best effort."""

    def broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(summary_checks, "mark_page_checks", broken)
    with get_sessionmaker()() as session:
        doc_id = _record(session, {1: _GARBLED}, [(1, 1)])
        tasks._mark_page_checks(session, doc_id)
        session.expire_all()
        assert _checks(session, doc_id) == [None]


@pytest.mark.parametrize(
    ("stored", "sent"),
    [([HARD_TO_READ], [HARD_TO_READ]), ([], []), (None, [])],
    ids=["a reason", "none", "not checked"],
)
def test_the_listing_sends_what_the_pages_say(stored, sent):
    summary = Summary(
        idx=0,
        title="ENTRY",
        date="-",
        text="Body.",
        row_start=1,
        row_end=1,
        row_category="1",
        page_checks=stored,
    )
    assert summary.listing()["pageChecks"] == sent
