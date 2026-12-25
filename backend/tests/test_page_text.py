"""The per-page OCR store: extract once, reuse everywhere, and keep the errored/blank distinction.

The point of the store is that the pipeline used to OCR the same page up to four times per document
and threw all of it away on a re-run. These tests pin the two properties that make it worth having -
a stored page is never re-extracted, and a page that FAILED is distinguishable from one that is
genuinely blank - because losing either silently turns the store into a slower version of what it
replaced.
"""

import uuid

import pytest
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.db import get_sessionmaker
from app.errors import OcrUnavailableError
from app.models import Document, PageText, User
from app.services import ocr
from app.services import page_text as pt
from tests.conftest import unique_test_email


def _doc(pages: int = 3) -> str:
    with get_sessionmaker()() as session:
        user = User(
            email=unique_test_email(),
            name="PageText",
            password=MrrPasswordHelper().hash("Str0ng#pw1"),
            active=True,
        )
        session.add(user)
        session.flush()
        document = Document(
            id=str(uuid.uuid4()),
            user_id=user.id,
            original_filename="synthetic.pdf",
            # The path every test here reads: a reading pass stores a page only while the record's
            # file is the one it reads (page_text._still_reads; tests/test_upload_edit.py).
            stored_path="/x.pdf",
            sha256="0" * 64,
            page_count=pages,
        )
        session.add(document)
        session.commit()
        return document.id


def test_population_stores_every_page_and_is_idempotent(monkeypatch):
    """WHEN a document is populated twice, THE SYSTEM SHALL extract each page exactly once.

    Idempotency is what lets the segment job call this unconditionally: a re-segment, a resumed run
    and a manual re-click must all pay for the pages nobody has read yet, and nothing else.
    """
    calls = []
    monkeypatch.setattr(
        pt,
        "_extract",
        lambda path, page: (calls.append(page), (f"page {page} text", True, pt.ENGINE_TESSERACT))[
            1
        ],
    )
    doc_id = _doc(pages=4)

    with get_sessionmaker()() as session:
        assert pt.populate_document(session, doc_id, "/x.pdf", 4) == 4
    assert sorted(calls) == [1, 2, 3, 4]

    with get_sessionmaker()() as session:
        assert pt.populate_document(session, doc_id, "/x.pdf", 4) == 0  # nothing left to do
    assert sorted(calls) == [1, 2, 3, 4]  # and nothing re-extracted


def test_a_stored_page_is_never_re_extracted(monkeypatch):
    """The whole point: a reader hits the store, not Tesseract."""
    monkeypatch.setattr(
        pt, "_extract", lambda path, page: ("stored body", True, pt.ENGINE_TESSERACT)
    )
    doc_id = _doc(pages=1)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 1)

    def explode(path, page):
        raise AssertionError("re-extracted a page that was already stored")

    monkeypatch.setattr(pt, "_extract", explode)
    with get_sessionmaker()() as session:
        assert pt.get_page_text(session, doc_id, 1, pdf_path="/x.pdf") == "stored body"


def test_a_blank_page_is_stored_as_readable_but_empty(monkeypatch):
    """A film or separator sheet reads cleanly and carries no text. It must be recorded as OK, or a
    reviewer is told a page is unreadable when it is simply blank - and retrying it forever is waste."""
    monkeypatch.setattr(pt, "_extract", lambda path, page: ("", True, pt.ENGINE_TESSERACT))
    doc_id = _doc(pages=1)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 1)
        row = session.scalar(select(PageText).where(PageText.document_id == doc_id))
        assert row.extract_ok is True
        assert row.char_count == 0


def test_a_failed_page_is_recorded_as_failed_and_retried_on_read(monkeypatch):
    """WHEN extraction itself fails, THE SYSTEM SHALL record it as failed and retry it on a later read.

    A cached failure must not become permanent: an errored page is often a transient Tesseract timeout,
    which is exactly why the direct extraction path retries it too.
    """
    monkeypatch.setattr(pt, "_extract", lambda path, page: ("", False, pt.ENGINE_TESSERACT))
    doc_id = _doc(pages=1)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 1)
        row = session.scalar(select(PageText).where(PageText.document_id == doc_id))
        assert row.extract_ok is False

    # Later the page reads fine; the stored failure is replaced rather than served from cache.
    monkeypatch.setattr(pt, "_extract", lambda path, page: ("recovered", True, pt.ENGINE_TESSERACT))
    with get_sessionmaker()() as session:
        text, report = pt.get_row_text_with_report(session, doc_id, [1], pdf_path="/x.pdf")
        assert text == "recovered"
        assert report["errored"] == []
        assert report["blank"] == []


def test_a_tesseract_timeout_is_recorded_as_failed_not_blank(monkeypatch):
    """WHEN Tesseract times out on a page, THE SYSTEM SHALL record extract_ok=False.

    This test deliberately does NOT stub `pt._extract`, which every other test in this file does.
    That is exactly why the defect it pins survived: `_extract`'s own body is where the failure signal
    was lost, so stubbing it proves the CONTRACT while leaving the IMPLEMENTATION free to report
    ok=True for a page nobody managed to read. Stub below it - at the Tesseract call - and the real
    extraction path runs.
    """

    def timed_out(image, timeout=0, config=""):
        raise RuntimeError("Tesseract process timeout")

    monkeypatch.setattr(ocr.pytesseract, "image_to_string", timed_out)
    monkeypatch.setattr(ocr, "_rasterize", lambda *a, **k: [object()])
    monkeypatch.setattr(ocr, "_configured", True)  # skip _ensure_tesseract's settings read

    text, ok, engine = pt._extract("/nonexistent/synthetic.pdf", 1)
    assert text == ""
    assert ok is False, "a timed-out page must not be indistinguishable from a genuinely blank one"


def test_get_page_text_retries_a_page_stored_as_failed(monkeypatch):
    """WHEN a page stored with extract_ok=False is read with a pdf_path, THE SYSTEM SHALL re-extract.

    `get_row_text_with_report` already retries; this is the plain single-page read, which served the
    cached empty string forever instead. A cached failure must not become permanent on ANY read path.
    """
    monkeypatch.setattr(pt, "_extract", lambda path, page: ("", False, pt.ENGINE_TESSERACT))
    doc_id = _doc(pages=1)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 1)

    monkeypatch.setattr(pt, "_extract", lambda path, page: ("recovered", True, pt.ENGINE_TESSERACT))
    with get_sessionmaker()() as session:
        assert pt.get_page_text(session, doc_id, 1, pdf_path="/x.pdf") == "recovered"
        row = session.scalar(select(PageText).where(PageText.document_id == doc_id))
        assert row.extract_ok is True
        assert row.char_count == len("recovered")


def test_populate_reattempts_a_page_stored_as_failed(monkeypatch):
    """WHEN population runs again over a page stored as failed, THE SYSTEM SHALL re-attempt it.

    `have` counted every stored page regardless of outcome, so one transient timeout removed a page
    from every future population of that document - the failure became permanent by omission.
    """
    monkeypatch.setattr(pt, "_extract", lambda path, page: ("", False, pt.ENGINE_TESSERACT))
    doc_id = _doc(pages=2)
    with get_sessionmaker()() as session:
        assert pt.populate_document(session, doc_id, "/x.pdf", 2) == 2

    monkeypatch.setattr(
        pt, "_extract", lambda path, page: (f"body{page}", True, pt.ENGINE_TESSERACT)
    )
    with get_sessionmaker()() as session:
        assert pt.populate_document(session, doc_id, "/x.pdf", 2) == 2, (
            "failed pages must be retried"
        )
        rows = session.scalars(
            select(PageText).where(PageText.document_id == doc_id).order_by(PageText.page)
        ).all()
        assert [r.text for r in rows] == ["body1", "body2"]
        assert all(r.extract_ok for r in rows)


def test_the_row_report_separates_errored_from_blank(monkeypatch):
    """The contract the duplicate check depends on. Collapsing these is how a dedup run that could not
    read a fifth of a document once presented as a clean one."""
    outcomes = {
        1: ("real text", True, pt.ENGINE_TESSERACT),
        2: ("", True, pt.ENGINE_TESSERACT),
        3: ("", False, pt.ENGINE_TESSERACT),
    }
    monkeypatch.setattr(pt, "_extract", lambda path, page: outcomes[page])
    doc_id = _doc(pages=3)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 3)

    # pdf_path omitted so the errored page is NOT retried and its stored state is what is reported.
    with get_sessionmaker()() as session:
        text, report = pt.get_row_text_with_report(session, doc_id, [1, 2, 3])
    assert "real text" in text
    assert report["blank"] == [2]
    assert report["errored"] == [3]
    assert report["pages"] == [1, 2, 3]


def test_pages_are_joined_in_page_order_with_optional_markers(monkeypatch):
    """Depositions need `Page N:` markers to produce one summary line per page; every other category
    must NOT see them, or the markers reach the model input and the duplicate check's similarity
    scoring gains a shared vocabulary that makes unrelated documents look alike."""
    monkeypatch.setattr(
        pt, "_extract", lambda path, page: (f"body{page}", True, pt.ENGINE_TESSERACT)
    )
    doc_id = _doc(pages=3)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 3)

    with get_sessionmaker()() as session:
        plain = pt.get_pages_text(session, doc_id, [3, 1, 2])
        marked = pt.get_pages_text(session, doc_id, [1, 2], mark_pages=True)
    assert plain == "body1body2body3"  # ascending, regardless of the order asked for
    assert marked == "Page 1:\nbody1\nPage 2:\nbody2\n"


def test_the_row_text_joins_stored_pages_in_ascending_order_with_no_separator(monkeypatch):
    """Pins the EXACT joined string, by equality, for three pages that all carry distinct text.

    Written because nothing else could fail on a join mistake. The only other multi-page store-hit
    test asserts `"real text" in text` - a substring check, which passes whatever the order is and
    whatever sits between the pages. The equality assertions elsewhere in this file cover a single
    page, two empty cases, and one two-page case where one page is empty, so none of them can see a
    reordering, a stray separator or a duplicated page either.

    That matters because `get_row_text_with_report` feeds the duplicate check's similarity scoring
    and the summarize input: a silently reordered or doubled page changes both. The pages are asked
    for out of order deliberately, so ascending output is pinned rather than assumed.
    """
    monkeypatch.setattr(
        pt, "_extract", lambda path, page: (f"body{page}", True, pt.ENGINE_TESSERACT)
    )
    doc_id = _doc(pages=3)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 3)

    with get_sessionmaker()() as session:
        text, report = pt.get_row_text_with_report(session, doc_id, [3, 1, 2])

    assert text == "body1body2body3"
    assert report["pages"] == [1, 2, 3]
    assert report["errored"] == []
    assert report["blank"] == []


@pytest.mark.parametrize("pages", [[], None])
def test_no_pages_requested_is_not_an_error(pages):
    doc_id = _doc(pages=1)
    with get_sessionmaker()() as session:
        assert pt.get_pages_text(session, doc_id, pages or []) == ""
        text, report = pt.get_row_text_with_report(session, doc_id, pages or [])
        assert text == ""
        assert report["pages"] == []


def test_a_missing_tesseract_fails_fast_instead_of_marking_every_page_failed(monkeypatch):
    """WHEN Tesseract is MISSING, THE SYSTEM SHALL raise rather than record a per-page failure.

    The sibling test above pins the opposite case, and the PAIR is the point: a TIMEOUT is per-page and
    retryable, a MISSING BINARY is config and can never succeed. `ocr` draws that line deliberately and
    raises `OcrUnavailableError` to carry it; `_extract` caught it with everything else and flattened
    both to ("", False).

    That was survivable while a stored failure was permanent. It stopped being survivable when #131
    made failures RETRYABLE: with no binary present, every page of every document is marked failed and
    every later run re-attempts every page against something that cannot work. Stubbed below `_extract`
    for the same reason as the timeout test - the flattening happens inside its body, so stubbing
    `_extract` itself would prove nothing about it.
    """

    def not_installed(image, timeout=0, config=""):
        raise ocr.pytesseract.TesseractNotFoundError()

    monkeypatch.setattr(ocr.pytesseract, "image_to_string", not_installed)
    monkeypatch.setattr(ocr, "_rasterize", lambda *a, **k: [object()])
    monkeypatch.setattr(ocr, "_configured", True)  # skip _ensure_tesseract's settings read

    with pytest.raises(OcrUnavailableError):
        pt._extract("/nonexistent/synthetic.pdf", 1)


def test_the_ocr_pool_size_comes_from_config_and_compose_agrees():
    """WHEN the OCR pass runs, THE SYSTEM SHALL size its pool from `page_text_workers`.

    Two things pinned, and the second is the one that bites. `populate_document` must take the pool
    size from config rather than a literal - and `docker-compose.yml` passes PAGE_TEXT_WORKERS
    explicitly, so a container reads the COMPOSE default and never the config one. Editing config
    alone changes nothing on a deployed box. `DUPE_SIMILARITY_OVERRIDE` was that exact bug in this
    tree - config said 0.99, compose said 0.90, and production served 0.90 from #81 - and it now has
    a guard of its own in `test_dedup.py`. This keeps the two in step for this setting.
    """
    import re
    from pathlib import Path

    from app.config import get_settings

    compose = Path(__file__).resolve().parents[2] / "docker-compose.yml"
    text = compose.read_text(encoding="utf-8")
    match = re.search(r"PAGE_TEXT_WORKERS:\s*\$\{PAGE_TEXT_WORKERS:-(\d+)\}", text)
    assert match, "docker-compose.yml no longer passes PAGE_TEXT_WORKERS"
    assert int(match.group(1)) == get_settings().page_text_workers, (
        "docker-compose.yml and config.py disagree on the OCR pool size, so a deployed container "
        "would use the compose value and ignore the code default"
    )


def test_population_uses_the_configured_pool_size(monkeypatch):
    """The pool is sized from the setting, not from a literal in the function."""
    seen = {}
    real_pool = pt.ThreadPoolExecutor

    class _Spy(real_pool):
        def __init__(self, max_workers=None, **kw):
            seen["max_workers"] = max_workers
            super().__init__(max_workers=max_workers, **kw)

    monkeypatch.setattr(pt, "ThreadPoolExecutor", _Spy)
    monkeypatch.setattr(pt, "_extract", lambda path, page: ("body", True, pt.ENGINE_TESSERACT))
    monkeypatch.setattr(pt.get_settings(), "page_text_workers", 5, raising=False)

    doc_id = _doc(pages=3)
    with get_sessionmaker()() as session:
        pt.populate_document(session, doc_id, "/x.pdf", 3)
    assert seen["max_workers"] == 5


def test_population_reports_progress_as_pages_land(monkeypatch):
    """DEMONSTRATES the bug: on origin/main `progress` does not exist and nothing is reported.

    Cooperative cancellation is observed only inside the job's `report`, and there are no model calls
    during OCR - so with the whole pass inside one blocking `pool.map`, nothing wrote progress and
    nothing polled the stop flag for its entire duration. On this repo's own measurement that is
    ~700s for a 297-page record: the bar read "reading 0 / N" and Stop did nothing, pushing the
    reviewer to Force stop, which SIGKILLs the work-horse for what should have been a cooperative
    stop.
    """
    monkeypatch.setattr(
        pt, "_extract", lambda path, page: (f"page {page}", True, pt.ENGINE_TESSERACT)
    )
    doc_id = _doc(pages=5)
    seen = []

    with get_sessionmaker()() as session:
        added = pt.populate_document(
            session, doc_id, "/x.pdf", 5, workers=2, progress=lambda *a: seen.append(a)
        )

    assert added == 5
    assert len(seen) == 5, "one report per page, so the bar moves during the pass"
    assert {stage for stage, _, _ in seen} == {"reading"}
    # Monotonic and complete, whatever order the pool finishes in.
    assert [current for _, current, _ in seen] == [1, 2, 3, 4, 5]
    assert {total for _, _, total in seen} == {5}


def test_a_stop_during_the_ocr_pass_returns_without_draining_the_queue(monkeypatch):
    """DEMONSTRATES the other half, and it has to be TIMED to demonstrate anything.

    `report` raises JobCancelled on a stop, but every page is submitted to the pool up front and
    leaving the `with` block calls shutdown(wait=True) - cancel_futures defaults to False. So a
    version that merely lets the exception out still runs the ENTIRE remaining pass first: the stop
    is heard promptly and the job returns minutes later, which is the thing being fixed.

    An earlier version of this test asserted only `pytest.raises(JobCancelled)` and a stored count.
    Both hold whether or not the pool drains, because it stubbed `_extract` with an instant lambda
    and the drain is free when every page takes no time.

    Measured as WORK DONE, not wall-clock. `_extract` runs in the pool, so counting its calls says
    directly whether the queued pages were cancelled or drained - which is the guarantee.

    The readers are HELD, not slowed. This used to give each page a 30ms sleep and claimed no runner
    load could change the answer; on 2026-09-22 a loaded laptop read 60 of 60, because the stop fires
    only after the caller has STORED four pages through the database, and storing four took longer
    than reading sixty. Now every page after the first `free` waits until the pool SHUTS DOWN - which
    `populate_document` only reaches after its `except` block has cancelled the queue - so the readers
    are held through the cancel however slow the caller is: a cancelling pool reads about a dozen, a
    draining one reads all sixty, and load moves neither. (Releasing them in the stop callback instead,
    as a first version did, left a gap between the release and the cancel; a 10ms pause there made
    correct code read 60 of 60 - found in review of #388.)

    It used to time a full pass and require the stopped one to be a fraction of it. That flaked
    twice on GitHub Actions (PR #235 2026-09-01, PR #298 2026-09-11) at the SAME 0.243s stopped
    pass. The stopped path is dominated by FIXED overhead - pool setup, shutdown, the session - which
    does not scale with page count, so a loaded runner inflates the numerator while the denominator
    stays near theoretical. Widening the ratio only moves the next failure; 0.243/0.460 is already
    53%, so even a /2 budget would have failed.

    A STORED-COUNT assertion cannot replace it, which is why this counts reads instead. Extraction
    happens in the threads but storage happens in the caller's loop, and the cancel raises out of
    `progress` INSIDE that loop - so drained pages are extracted and never stored, and the stored
    count is the same either way. That is what the earlier version of this test found.
    """
    import threading

    from app.worker.failures import JobCancelled

    pages, workers, free = 60, 4, 8
    reads: list[int] = []
    stopped = threading.Event()

    def extract(path, page):
        reads.append(page)
        if page > free:
            # Bounded, so a regression that never reaches shutdown fails slowly instead of hanging.
            # The bound is PER HELD PAGE: at worst ~52 pages / 4 workers x 5s, about 65s.
            stopped.wait(timeout=5)
        return f"p{page}", True, pt.ENGINE_TESSERACT

    class ReleasingPool(pt.ThreadPoolExecutor):
        """The pool `populate_document` builds, releasing the held readers only at shutdown - after
        the `except` block has cancelled whatever was still queued."""

        def shutdown(self, *args, **kwargs):
            stopped.set()
            return super().shutdown(*args, **kwargs)

    monkeypatch.setattr(pt, "_extract", extract)
    monkeypatch.setattr(pt, "ThreadPoolExecutor", ReleasingPool)

    # The control, in the same test: a full pass reads every page. Without this the assertion below
    # could pass on a version that never reads anything at all. Nothing is held here.
    stopped.set()
    baseline_doc = _doc(pages=pages)
    with get_sessionmaker()() as session:
        pt.populate_document(session, baseline_doc, "/x.pdf", pages, workers=workers)
    assert len(reads) == pages, "a full pass must read every page - the control is broken"

    reads.clear()
    stopped.clear()

    def stop_after_four(stage, current, total):
        # Only raises. The readers are released by the pool's shutdown, after the cancel.
        if current >= 4:
            raise JobCancelled(current, total)

    doc_id = _doc(pages=pages)
    with get_sessionmaker()() as session, pytest.raises(JobCancelled):
        pt.populate_document(
            session, doc_id, "/x.pdf", pages, workers=workers, progress=stop_after_four
        )

    # The few already running on the workers still finish, so this is a bound, not an exact count -
    # but a drained pool reads all 60, so the two outcomes are never close.
    assert len(reads) < pages / 2, (
        f"the stop read {len(reads)} of {pages} pages - the queued pages were still drained on the "
        "way out of the pool instead of being cancelled"
    )
    # Pages already read stay stored - the pass is idempotent, so a later run resumes. The few in
    # flight on the workers finish, so this is a range, not an exact count.
    with get_sessionmaker()() as session:
        stored = session.scalars(select(PageText.page).where(PageText.document_id == doc_id)).all()
    assert 0 < len(stored) < pages, "a stop must not store the whole document, nor discard the work"


def test_population_without_progress_still_works(monkeypatch):
    """GUARDS the default: `progress` is optional, so every other caller is unaffected."""
    monkeypatch.setattr(
        pt, "_extract", lambda path, page: (f"page {page}", True, pt.ENGINE_TESSERACT)
    )
    doc_id = _doc(pages=3)
    with get_sessionmaker()() as session:
        assert pt.populate_document(session, doc_id, "/x.pdf", 3) == 3


def test_a_row_read_from_an_empty_store_persists_the_page_that_failed(monkeypatch):
    """The link #236 assumed was missing, pinned end to end at this layer.

    #236 reasoned that a document whose `populate_document` never ran leaves an empty store, so a
    row reusing the duplicate check's `source_text` could never name the pages lost while that text
    was produced - nothing having recorded them.

    It records them here. `get_row_text_with_report` extracts on a miss and STORES the outcome
    including a failure (`extract_ok=False`), which is what the summarize worker later reads to seed
    `row["unreadable_pages"]`. So the fact travels with the store rather than needing to be carried
    on the row, and dedup does not depend on `populate_document` having run first.

    Pinned because the chain is three hops long across three modules and nothing else asserts the
    first one: the other row-report test populates the store up front, so it never exercises a miss.
    """
    outcomes = {
        1: ("real text", True, pt.ENGINE_TESSERACT),
        2: ("", False, pt.ENGINE_TESSERACT),
    }
    monkeypatch.setattr(pt, "_extract", lambda path, page: outcomes[page])
    doc_id = _doc(pages=2)

    with get_sessionmaker()() as session:
        # Nothing populated: this is the state the issue describes.
        assert session.scalars(select(PageText).where(PageText.document_id == doc_id)).all() == []
        text, report = pt.get_row_text_with_report(session, doc_id, [1, 2], pdf_path="/x.pdf")

    assert text == "real text"
    assert report["errored"] == [2]

    with get_sessionmaker()() as session:
        stored = {
            r.page: r.extract_ok
            for r in session.scalars(select(PageText).where(PageText.document_id == doc_id))
        }
    assert stored == {1: True, 2: False}, (
        "the failure must be recorded, or the pages lost while dedup produced a row's text are "
        "unrecoverable by the time that row is summarized"
    )


# ---------------------------------------------------------------------------------------------
# THE STORAGE RULES, AND THE ARM THE STUBS HIDE.
#
# Every test above stubs `pt._extract` wholesale, so its own body - the one place that decides
# whether a page counts as failed - has never run. The rest of this section covers the precedence
# rule the store enforces: A FAILURE NEVER OVERWRITES A STORED SUCCESS.


def _stored(doc_id, page):
    """The PageText row for one page, or None."""
    with get_sessionmaker()() as session:
        return session.scalar(
            select(PageText).where(PageText.document_id == doc_id, PageText.page == page)
        )


def test_a_config_failure_propagates_while_any_other_failure_is_recorded(monkeypatch):
    """IF OCR is unavailable, THEN `_extract` SHALL raise; any other failure SHALL return ("", False).

    Both arms in one test because they are one decision, and the decision is the whole reason this
    function does not simply call `extract_text_from_selected_pages`. A missing binary marks EVERY
    page of EVERY document failed, and failures are retryable - so swallowing it turns one wasted
    run into a wasted run forever, against something that cannot succeed.
    """

    def unavailable(_path, _pages):
        raise OcrUnavailableError("tesseract is not installed")

    monkeypatch.setattr(pt, "extract_pages_with_report", unavailable)
    with pytest.raises(OcrUnavailableError):
        pt._extract("/x.pdf", 3)

    def corrupt(_path, _pages):
        raise ValueError("the page object is corrupt")

    monkeypatch.setattr(pt, "extract_pages_with_report", corrupt)
    assert pt._extract("/x.pdf", 3) == ("", False, pt.ENGINE_TESSERACT)


def test_a_failed_extraction_never_overwrites_text_already_stored():
    """WHERE a page already has readable text, a later FAILED read SHALL leave it untouched.

    The precedence rule this module exists to enforce. A transient timeout on a page that was read
    successfully last week must not blank it - nothing downstream could tell the difference between
    a page that is empty and one that was emptied.
    """
    doc_id = _doc()
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 1, "the good text", ok=True)
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 1, "", ok=False)

    row = _stored(doc_id, 1)
    assert row.text == "the good text"
    assert row.extract_ok is True


def test_a_later_success_does_replace_a_stored_failure():
    """WHERE a page is stored as FAILED, a later successful read SHALL replace it.

    The other direction, and the reason the rule above is precedence rather than immutability: a
    stored failure is exactly what a retry is for. Without this the first timeout would be permanent
    and every later run would re-OCR a page it could never improve.
    """
    doc_id = _doc()
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 2, "", ok=False)
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 2, "recovered body", ok=True)

    row = _stored(doc_id, 2)
    assert row.text == "recovered body"
    assert row.extract_ok is True
    assert row.char_count == len("recovered body")


def test_an_unstored_page_with_no_pdf_reads_as_empty_rather_than_raising():
    """WHERE nothing is stored and no PDF is available, THE SYSTEM SHALL answer an empty string.

    Callers without a `pdf_path` are asking "what do we already know about this page" - a question
    with a legitimate empty answer, not an error.
    """
    doc_id = _doc()

    with get_sessionmaker()() as session:
        assert pt.get_page_text(session, doc_id, 5) == ""

    assert _stored(doc_id, 5) is None, "a read must not create a row"


def test_a_first_read_of_a_page_stores_what_it_extracted(monkeypatch):
    """WHEN a page is read for the first time with a PDF available, THE SYSTEM SHALL store the text.

    The store is what makes every later stage cheap: dedup, summarization and export all read the
    same page and only the first of them pays for OCR.
    """
    doc_id = _doc()
    monkeypatch.setattr(
        pt, "_extract", lambda _path, page: (f"fresh body {page}", True, pt.ENGINE_TESSERACT)
    )

    with get_sessionmaker()() as session:
        assert pt.get_page_text(session, doc_id, 1, pdf_path="/x.pdf") == "fresh body 1"

    row = _stored(doc_id, 1)
    assert row.text == "fresh body 1"
    assert row.extract_ok is True


def test_pages_absent_from_the_store_are_extracted_when_a_pdf_is_available(monkeypatch):
    """WHERE some pages are stored and others are not, THE SYSTEM SHALL extract only the missing ones.

    Asserted by making the extractor's output distinguishable from the stored text: a test that
    only checked the joined length would pass against code that re-extracted everything, which is
    the expensive mistake this branch exists to avoid.
    """
    doc_id = _doc()
    extracted = []

    def fake_extract(_path, page):
        extracted.append(page)
        return f"extracted {page}", True, pt.ENGINE_TESSERACT

    monkeypatch.setattr(pt, "_extract", fake_extract)
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 1, "stored one", ok=True)

    with get_sessionmaker()() as session:
        out = pt.get_pages_text(session, doc_id, [1, 2], pdf_path="/x.pdf")

    assert out == "stored oneextracted 2"
    assert extracted == [2], "a stored page was re-extracted"


def test_a_page_with_nothing_stored_and_no_pdf_is_reported_as_errored():
    """WHERE a page has no stored text and no PDF to read it from, THE SYSTEM SHALL report it errored.

    The one case the row loader cannot express, because it is a skip rather than a value. It must
    not be reported BLANK: blank means "read cleanly and holds no words", and treating an unread
    page as blank is how a record that was never OCR'd looks identical to one that is genuinely
    empty.
    """
    doc_id = _doc()

    with get_sessionmaker()() as session:
        text, report = pt.get_row_text_with_report(session, doc_id, [1, 2])

    assert text == ""
    assert report["errored"] == [1, 2]
    assert report["blank"] == [], "an unread page must never be counted as blank"


def test_storing_a_success_over_an_existing_success_is_idempotent():
    """WHERE a page is already stored as readable, storing it again SHALL leave the row alone.

    Two stages can race to populate the same page - the dedup pass and a summarize run both read
    through here. The insert loses to the unique constraint, and the recovery path deliberately
    repairs only a row marked FAILED. Rewriting a good row would churn `char_count` and the engine
    stamp for no gain, and would make the winner of a race observable in the data.
    """
    doc_id = _doc()
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 3, "first body", ok=True)
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 3, "second body", ok=True)

    row = _stored(doc_id, 3)
    assert row.text == "first body"
    assert row.char_count == len("first body")


def test_a_fresh_failure_leaves_a_stored_failure_as_it_stands(monkeypatch):
    """WHERE a page is stored as FAILED and fails again, THE SYSTEM SHALL leave the stored row alone.

    The retry already happened - `get_page_text` re-extracted because the row was marked failed.
    Writing the new failure back would rewrite the row on every read of an unreadable page, on a
    table the whole pipeline reads through.
    """
    doc_id = _doc()
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 4, "partial text", ok=False)
    monkeypatch.setattr(pt, "_extract", lambda _path, _page: ("", False, pt.ENGINE_TESSERACT))

    with get_sessionmaker()() as session:
        assert pt.get_page_text(session, doc_id, 4, pdf_path="/x.pdf") == ""

    row = _stored(doc_id, 4)
    assert row.text == "partial text", "the stored failure was overwritten by a fresh one"
    assert row.extract_ok is False


def test_a_second_failure_does_not_promote_a_stored_failure_to_a_success():
    """WHERE a page is stored as FAILED and fails again, its row SHALL still read as failed.

    FOUND BY A MUTATION PROBE, which is why it is here: deleting `_store`'s `if not ok: return`
    guard broke nothing in the test above, because that one stores a failure over a SUCCESS - where
    the repair branch declines anyway and the guard is redundant. The guard only bites on this
    shape: stored failure, fresh failure. Without it the repair branch fires and writes
    `extract_ok=True`, PROMOTING a page that has now failed twice into one recorded as read
    cleanly - and a page marked readable is never retried again.
    """
    doc_id = _doc()
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 6, "first attempt", ok=False)
    with get_sessionmaker()() as session:
        pt._store(session, doc_id, 6, "", ok=False)

    row = _stored(doc_id, 6)
    assert row.extract_ok is False, "a twice-failed page was recorded as successfully read"
    assert row.text == "first attempt"


# --- two passes over one record at once: the upload's reading job and an Identify -------------------


def _rows(doc_id: str) -> list[int]:
    with get_sessionmaker()() as session:
        return list(session.scalars(select(PageText.page).where(PageText.document_id == doc_id)))


def test_a_page_another_pass_stored_meanwhile_is_not_read_again(monkeypatch):
    """WHERE another pass stores a page after this one listed it as missing, THIS pass SHALL skip it.

    The upload queues a reading job and a reviewer may press Identify before it finishes, so two
    passes over one record are normal. One worker thread makes the order deterministic: the first
    page read stores every other page "from the other pass", and nothing after it may be read again.
    """
    doc_id = _doc(pages=6)
    reads = []

    def read_and_let_the_other_pass_finish(_path, page):
        reads.append(page)
        if len(reads) == 1:
            with get_sessionmaker()() as other:
                for p in range(1, 7):
                    if p != page:
                        pt._store(other, doc_id, p, f"page {p} from the other pass", ok=True)
        return f"page {page} text", True, pt.ENGINE_TESSERACT

    monkeypatch.setattr(pt, "_extract", read_and_let_the_other_pass_finish)
    with get_sessionmaker()() as session:
        added = pt.populate_document(session, doc_id, "/x.pdf", 6, workers=1)

    assert len(reads) == 1, f"pages the other pass had stored were read again: {sorted(reads)}"
    assert added == 1
    assert sorted(_rows(doc_id)) == [1, 2, 3, 4, 5, 6]


def test_two_passes_over_one_record_at_once_read_each_page_about_once(monkeypatch):
    """WHEN two passes read the same record at the same time, THE SYSTEM SHALL store every page exactly
    once, raise nothing, and read well under twice the pages.

    In page order the two march in step - each reading the page the other is reading - and read every
    page twice: measured 240 reads of these 120 pages, ten runs out of ten. Shuffled, with a check
    before each read, they share the work: 130-157 reads in ten runs (one 182 under a loaded machine).
    The bound (200) sits between the two. The 40 ms read keeps the store ahead of the readers, as a
    real Tesseract read (~0.5 s) does; with a near-instant read the threads outrun the store and every
    page is "in flight" at once, which no real record looks like.
    """
    import threading
    import time

    doc_id = _doc(pages=120)
    reads = []
    lock = threading.Lock()

    def slow_read(_path, page):
        with lock:
            reads.append(page)
        time.sleep(0.04)
        return f"page {page} text", True, pt.ENGINE_TESSERACT

    monkeypatch.setattr(pt, "_extract", slow_read)
    errors = []
    added = []

    def one_pass():
        try:
            with get_sessionmaker()() as session:
                added.append(pt.populate_document(session, doc_id, "/x.pdf", 120, workers=3))
        except Exception as exc:  # noqa: BLE001 - the test reports any failure of either pass
            errors.append(exc)

    passes = [threading.Thread(target=one_pass) for _ in range(2)]
    for thread in passes:
        thread.start()
    for thread in passes:
        thread.join()

    assert errors == []
    stored = _rows(doc_id)
    assert sorted(stored) == list(range(1, 121)), "a page is missing or stored twice"
    assert sum(added) >= 120, "every page was added by one pass or the other"
    assert len(reads) < 200, (
        f"{len(reads)} reads of 120 pages: the two passes did not share the work"
    )
