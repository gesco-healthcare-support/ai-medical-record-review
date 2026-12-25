"""One-time per-page OCR, stored and reused by every stage.

The pipeline used to OCR the same page up to four times per document (segmentation's classification
escalation, classify, dedup, and summarize's fallback), and threw all of it away on a re-run. This
module extracts each page once into `page_texts` and hands it back by page number.

Two design points worth keeping:

* **Page-keyed, not row-keyed.** `review_rows.source_text` is attached to a row, and a row's identity
  changes the moment a reviewer merges or splits it. Page numbers are stable, so this cache survives
  reviewer edits and re-segmentation - which is what makes it reusable at all.
* **A cache, not a source of truth.** Every entry is reproducible from the PDF. A miss is filled
  transparently, so a caller never has to know whether population has run.

Concurrency: population uses a small thread pool because Tesseract is the slow part. It must stay
modest - `OMP_THREAD_LIMIT=1` in compose is what stops concurrent tesseract processes deadlocking on
a shared CPU, and the box also runs the Vertex pacing work.

Two passes over the same record are normal: the upload queues one (``worker.tasks.ocr_uploaded_document``)
and an Identify started before it finishes runs its own. Each pass reads its pages in a shuffled
order and skips a page the other has stored meanwhile, so between them each page is read about once;
the unique constraint makes any page both happen to read harmless (see ``_store``).
"""

import hashlib
import logging
import os
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from pdf2image.exceptions import PDFPageCountError, PDFSyntaxError
from sqlalchemy import CursorResult, select, update
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.db import get_sessionmaker
from app.errors import OcrUnavailableError
from app.models import Document, PageText
from app.services import pdf_text_layer
from app.services.ocr import extract_pages_with_report
from app.services.page_render import drawn_blank_by_poppler_only
from app.services.pools import drain_pool

logger = logging.getLogger(__name__)

ENGINE_TESSERACT = "tesseract"
# A page no renderer could draw, read from the text the PDF itself carries
# (`services/pdf_text_layer.py`).
ENGINE_PDF_TEXT_LAYER = "pdf-text-layer"


def _extract(pdf_path, page: int) -> tuple[str, bool, str]:
    """Read exactly one page -> (text, ok, engine).

    ``ok`` is False only when extraction ITSELF failed. A successful read of a blank page returns
    ("", True), because that page will never yield words however often it is retried, while a failed
    read may well succeed next time. Callers that surface "unreadable" rows to a reviewer, and any
    comparison between OCR engines, both depend on telling those apart.

    Reads through ``extract_pages_with_report``, NOT ``extract_text_from_selected_pages``. The latter
    catches a per-page Tesseract timeout and continues, so it returns empty text and raises nothing -
    which arrived here as ("", True) and stored a page nobody could read as a legitimately blank one.
    The reporting variant names the pages that failed, and that name is the only thing that keeps the
    errored/blank distinction alive on this path.
    """
    try:
        text, report = extract_pages_with_report(pdf_path, [page])
    except OcrUnavailableError:
        # A MISSING Tesseract or Poppler is a CONFIG failure, and `ocr` raises a distinct type
        # precisely to say so ("A missing Tesseract is a config failure -> fail-fast"). Catching it
        # with everything else erased that distinction one layer above the place that drew it: it
        # became ("", False), identical to a timeout.
        #
        # Harmless while a stored failure was permanent. NOT harmless once failures became retryable
        # (get_page_text re-extracts an errored row, populate_document counts only extract_ok=True as
        # done): with no binary present every page of every document is marked failed, and every later
        # run re-attempts every page against something that cannot succeed. Wasted once became wasted
        # every run.
        #
        # Not hypothetical - a missing Tesseract has produced empty OCR here before and surfaced
        # downstream as a Vertex 400 naming nothing about OCR at all.
        raise
    except Exception:
        # No page content in the log line: this text is PHI-bearing.
        logger.warning("page OCR failed for page %s", page, exc_info=True)
        return "", False, ENGINE_TESSERACT
    read, ok = (text or ""), page not in report["errored"]
    if ok and not read.strip():
        # Nothing was drawn that Tesseract could read. The PDF may still carry this page's
        # own text: see `pdf_text_layer`, which judges whether it is worth having.
        layer = pdf_text_layer.text_for_page(pdf_path, page)
        if layer:
            return layer, True, ENGINE_PDF_TEXT_LAYER
    return read, ok, ENGINE_TESSERACT


def _still_reads(session, document_id: str, pdf_path) -> bool:
    """Whether the record's file is still ``pdf_path``, holding the record's row (FOR SHARE) until
    the caller's transaction ends.

    An upload's files can be changed after it was made (``services/upload_edit.py``): its PDF is
    rebuilt under a new path and the pages already read move to their new numbers, under the
    record's row lock. A reading that began before that reads the OLD file, and its page 12 may be
    page 30 now. The shared lock orders the two: a page stored first is moved with the others; a
    page read after the change is not stored at all. A record deleted meanwhile reads False too."""
    current = session.scalar(
        select(Document.stored_path).where(Document.id == document_id).with_for_update(read=True)
    )
    return current is not None and current == str(pdf_path)


def _store(
    session,
    document_id: str,
    page: int,
    text: str,
    ok: bool = True,
    pdf_path=None,
    engine: str = ENGINE_TESSERACT,
) -> bool:
    """Insert one page, tolerating a concurrent writer. False when nothing could be stored because
    the record's file is no longer ``pdf_path`` (``_still_reads``; checked only when given).

    The unique constraint on (document_id, page) is the real guard: two workers can populate the same
    document at once (a re-segment while a dedup is finishing), and losing that race is harmless -
    the other writer stored the same text.

    One case is NOT harmless: the existing row may be a stored FAILURE while this call carries a
    successful read - which is exactly what a retry of a timed-out page looks like. Discarding that
    would make the failure permanent, so a success replaces an unsuccessful row.
    """
    if pdf_path is not None and not _still_reads(session, document_id, pdf_path):
        session.rollback()
        return False
    session.add(
        PageText(
            document_id=document_id,
            page=page,
            text=text,
            ocr_engine=engine,
            extract_ok=ok,
            char_count=len(text),
        )
    )
    try:
        session.commit()
        return True
    except IntegrityError:
        session.rollback()
    if not ok:
        return True  # a failure never overwrites whatever is already stored
    if pdf_path is not None and not _still_reads(session, document_id, pdf_path):
        session.rollback()
        return False
    existing = session.scalar(
        select(PageText).where(PageText.document_id == document_id, PageText.page == page)
    )
    if existing is not None and not existing.extract_ok:
        existing.text, existing.extract_ok, existing.char_count = text, True, len(text)
        existing.ocr_engine = engine
    session.commit()
    return True


def get_page_text(session, document_id: str, page: int, pdf_path=None) -> str:
    """The text of one page, from the store; OCR'd and stored on a miss when `pdf_path` is given.

    A page stored as ERRORED is re-attempted when a path is given, the same way
    ``get_row_text_with_report`` does it. This path used to serve the cached empty string forever, so a
    single transient Tesseract timeout dropped that page from every stage reading through here - with
    no error to notice, because an unreadable page and a blank one looked identical.
    """
    row = session.scalar(
        select(PageText).where(PageText.document_id == document_id, PageText.page == page)
    )
    if row is not None and (row.extract_ok or pdf_path is None):
        return row.text or ""
    if pdf_path is None:
        return ""
    text, ok, engine = _extract(pdf_path, page)
    if row is None:
        _store(session, document_id, page, text, ok, engine=engine)
    elif ok:  # a fresh failure leaves the stored failure as it stands
        row.text, row.extract_ok, row.char_count = text, ok, len(text)
        row.ocr_engine = engine
        session.commit()
    return text


def get_pages_text(
    session, document_id: str, pages, pdf_path=None, mark_pages: bool = False
) -> str:
    """Text for several pages, in ascending page order, joined as one string.

    ``mark_pages`` prefixes each page with ``Page <n>:`` - the same convention as
    ``ocr.extract_text_from_selected_pages``, which depositions rely on to produce one summary line
    per page. Off by default for the same reason it is there: those markers would otherwise reach
    every category's model input, and the duplicate check feeds this text into similarity scoring
    where a shared ``Page 1: Page 2:`` vocabulary makes unrelated documents look alike.
    """
    wanted = sorted({int(p) for p in pages})
    if not wanted:
        return ""
    found = {
        r.page: (r.text or "")
        for r in session.scalars(
            select(PageText).where(PageText.document_id == document_id, PageText.page.in_(wanted))
        )
    }
    missing = [p for p in wanted if p not in found]
    if missing and pdf_path is not None:
        for page in missing:
            found[page] = get_page_text(session, document_id, page, pdf_path=pdf_path)
    out = []
    for page in wanted:
        text = found.get(page, "")
        out.append(f"Page {page}:\n{text}\n" if mark_pages else text)
    return "".join(out)


def populate_document(
    session, document_id: str, pdf_path, total_pages: int, workers=None, progress=None
) -> int:
    """OCR every page of a document that is not already stored. Returns how many pages were added.

    Called by the reading job queued at upload (``worker.tasks.ocr_uploaded_document``, no model
    needed) and again at the start of the segment job, before segmentation, so every later stage
    finds the text already there. Idempotent: a second call stores nothing, and two calls running at
    once share the pages between them (see the shuffle below).

    ``progress`` is the job's ``report(stage, current, total)``, and it is what makes this pass
    interruptible. Without it the whole pass was ONE blocking ``pool.map`` with no progress write and
    no cancel poll: cooperative cancellation is observed only inside ``report``, and there are no
    model calls during OCR, so nothing read the stop flag for the duration. On the repo's own
    measurement that is ~700s for a 297-page record and tens of minutes for a 2,673-page one, during
    which the bar read "reading 0 / N" and Stop did nothing - pushing the reviewer to Force stop,
    which SIGKILLs the work-horse for what should have been a cooperative stop. Every other long
    stage already threads ``report`` through; this one did not.

    Results are consumed as they COMPLETE rather than via ``pool.map``, which yields in submission
    order and so would stall reporting behind one slow page.

    A cancel travels by raising out of ``progress``, and the loop CANCELS THE QUEUED PAGES on the way
    out. That is not a tidiness detail: every page is submitted up front, so leaving the ``with``
    block calls ``shutdown(wait=True)`` and would run the entire remaining pass before the stop
    propagated - measured at 12.6s to return from a 200-page pass stopped after 2 pages, versus 0.5s
    once the queued futures are cancelled. Pages already stored stay stored and the pass is
    idempotent, so a later run resumes rather than restarting.

    Drained through ``pools.drain_pool``, which is the house helper for this shape, so the deadline
    the bare ``as_completed`` lacked comes with it - ``settings.pool_timeout`` is sized to fire just
    before RQ's SIGKILL, so it cannot cut short a record that succeeds today. On that deadline it
    raises ``PoolTimeout``, which the caller's best-effort handler treats like any other failure
    here: the pages already stored are kept and every reader falls back to extracting on demand.
    """
    if workers is None:
        workers = get_settings().page_text_workers
    # scalars() over a single column yields the VALUES, not rows - so this is a set of page numbers.
    #
    # extract_ok pages ONLY. Counting a stored FAILURE as done removed that page from every future
    # population of the document, so one transient timeout became permanent by omission - the page was
    # never missing, so nothing ever looked at it again.
    have = set(
        session.scalars(
            select(PageText.page).where(
                PageText.document_id == document_id, PageText.extract_ok.is_(True)
            )
        )
    )
    missing = [p for p in range(1, int(total_pages) + 1) if p not in have]
    if not missing:
        return 0
    # SHUFFLED, because another pass may be reading this record right now (the upload's own reading
    # job and an Identify started before it finished). In page order the two would march in step,
    # each reading the page the other is reading, and read almost every page twice; in different
    # orders they rarely meet, and `_read_unless_stored` skips what the other already stored.
    missing = _reading_order(missing)

    # OCR off-session in the pool, then store on the caller's session: a Session is not thread-safe,
    # so the threads must not touch it. This is the same rule the summarize pool follows.
    stored = done = 0
    total = len(missing)
    try:
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = [
                pool.submit(_read_unless_stored, document_id, pdf_path, page) for page in missing
            ]
            try:
                for future in drain_pool(futures, get_settings().pool_timeout(int(total_pages))):
                    page, text, ok, engine = future.result()
                    # None: another pass stored this page while this one ran.
                    if text is not None:
                        if not _store(session, document_id, page, text, ok, pdf_path, engine):
                            raise _FileReplaced
                        stored += 1
                    done += 1
                    if progress is not None:
                        # Raises JobCancelled on a stop, and is itself rate-limited by the caller.
                        progress("reading", done, total)
            except BaseException:
                # WITHOUT THIS THE STOP DOES NOT STOP. Every page is submitted up front, and leaving
                # the `with` block calls shutdown(wait=True) - cancel_futures defaults to False - so
                # the exception is raised promptly and then blocks until the ENTIRE remaining pass
                # has OCR'd anyway. Measured on 200 pages at 0.25s each over 4 workers: a full pass
                # took 12.6s, and a stop after 2 pages also returned in 12.6s having stored 2.
                # Scaled to a real record that is the whole ~700s pass, which is exactly what making
                # this interruptible was for.
                #
                # Cancelling drops only the QUEUED pages. The few already running on the workers
                # still finish, which is right - their work is real and the pass is idempotent, so a
                # later run picks up whatever was not reached.
                for pending in futures:
                    pending.cancel()
                raise
    except _FileReplaced:
        # The record's files were changed (services/upload_edit.py) while this pass read the old
        # file: what it reads now is not the record's. The reading queued with the change reads
        # the new file.
        logger.info(
            "document %s: its file changed while its pages were read; this pass stopped after "
            "%d page(s)",
            document_id,
            stored,
        )
        return stored
    logger.info("stored OCR text for %d page(s) of document %s", stored, document_id)
    return stored


class _FileReplaced(Exception):
    """Raised out of a reading pass when the record's file is no longer the one it reads."""


def _reading_order(pages: list[int]) -> list[int]:
    """``pages`` in an order of this pass's own: sorted by a hash keyed with a fresh uuid.

    Any order no other pass shares will do; this one avoids the ``random`` module only because the
    code scanner treats every use of it as a security question, and the order has no security role.
    A plain rotation (each pass starting somewhere else) would NOT do: the pass behind skips through
    what the other has stored, catches up with it, and from then on the two read in step.
    """
    salt = uuid.uuid4().bytes
    return sorted(pages, key=lambda page: hashlib.blake2b(b"%d" % page, key=salt).digest())


def _read_unless_stored(document_id: str, pdf_path, page: int):
    """``(page, text, ok, engine)``, or ``(page, None, False, "")`` when the page was stored
    successfully by
    another pass after this one listed it as missing.

    Runs on a pool thread, so it asks through its OWN short session, never the caller's (a Session is
    not thread-safe). One indexed lookup against a Tesseract read of half a second or more.
    """
    with get_sessionmaker()() as reader:
        already = reader.scalar(
            select(PageText.id).where(
                PageText.document_id == document_id,
                PageText.page == page,
                PageText.extract_ok.is_(True),
            )
        )
    if already is not None:
        return page, None, False, ""
    return (page, *_extract(pdf_path, page))


def _load_page(session, document_id: str, page: int, row, pdf_path):
    """``(text, extract_ok)`` for one page: the stored copy, or a fresh extraction stored on a miss.

    A row stored as FAILED is re-extracted when a path is given, mirroring the retry the direct
    extraction path performs - a cached failure must not become permanent. With no path, the stored
    outcome is returned as-is, failure included, because there is nothing to retry with.

    The caller keeps the one case this cannot express: a page with no stored row AND no path is
    reported errored and contributes nothing to the joined text, which is a `continue`, not a value.
    """
    if row is not None and (row.extract_ok or pdf_path is None):
        return (row.text or ""), row.extract_ok
    text, ok, engine = _extract(pdf_path, page)
    if row is None:
        _store(session, document_id, page, text, ok, engine=engine)
    else:
        row.text, row.extract_ok, row.char_count = text, ok, len(text)
        row.ocr_engine = engine
        session.commit()
    return text, ok


def get_row_text_with_report(session, document_id: str, pages, pdf_path=None):
    """``(text, report)`` for a page range, served from the store, matching the contract of
    ``ocr.extract_pages_with_report``: ``report`` is ``{"pages", "errored", "blank"}``, and all
    three are LISTS of page numbers - ``pages`` is what was asked for.

    The word "exactly" used to appear in that sentence and was not true: this returned a list and
    the direct extractor returned a count (#210). They agree now, and the two docstrings state the
    types rather than asserting agreement, which is the claim that went stale.

    That contract is preserved rather than simplified because the duplicate check reports the
    difference to the reviewer: an ERRORED page may be a transient Tesseract timeout worth another
    attempt, while a blank page is a film, photograph or separator sheet that will never yield words.
    Collapsing them is how a dedup run that could not read a fifth of a document once presented as a
    clean one.

    A page stored as errored IS retried here when a path is given, mirroring the retry the direct
    extraction path performs - a cached failure must not become permanent.
    """
    wanted = sorted({int(p) for p in pages})
    report = {"pages": wanted, "errored": [], "blank": []}
    if not wanted:
        return "", report

    rows = {
        r.page: r
        for r in session.scalars(
            select(PageText).where(PageText.document_id == document_id, PageText.page.in_(wanted))
        )
    }
    parts = []
    for page in wanted:
        row = rows.get(page)
        # Nothing stored and nothing to extract with: report it and contribute no text. This is the
        # only case `_load_page` cannot express, because it is a skip rather than a value.
        if row is None and pdf_path is None:
            report["errored"].append(page)
            continue
        text, ok = _load_page(session, document_id, page, row, pdf_path)
        if not ok:
            report["errored"].append(page)
        elif not text.strip():
            report["blank"].append(page)
        parts.append(text)
    return "".join(parts), report


# --- pages stored as read with no text, read again (the CLI's `pages reread-blank`) -------------


@dataclass
class BlankPages:
    """One record's pages stored as read with no text, and which of them are worth reading
    again."""

    document_id: str
    owner_id: int | None
    blank: int
    # Pages a second renderer draws, or whose text the PDF itself carries.
    rereadable: list[int] = field(default_factory=list)
    stored: int = 0
    # Why the record was passed over: "file missing" or "file unreadable"; None when it was read.
    skipped: str | None = None


def reread_blank_pages(
    session, document_ids: Sequence[str] = (), apply: bool = False
) -> list[BlankPages]:
    """Every record with pages stored as read with no text that a second reader can get something
    from - Poppler draws them pure white but MuPDF draws ink
    (`page_render.drawn_blank_by_poppler_only`),
    or no renderer draws them but the PDF carries their text (`pdf_text_layer.has_text`). With
    `apply`, those pages are read again through `_extract` and what it finds is stored.

    A stored page that reads blank is never read again (see `populate_document`), so a record read
    before the redraw existed keeps its blank pages until this runs. Summarize itself re-reads a row
    whose stored text is blank, so its summaries need no step; the other stages read the store (the
    duplicate check, the hard-to-read check, categorization on our model).

    Only a page still stored as read with no text is overwritten, and only while the record's file
    is the one read (`_still_reads`). Records are committed one at a time. Limited to
    `document_ids` when given. A record whose file is gone or that Poppler cannot open is passed
    over and says so (`skipped`); a missing Poppler or Tesseract still raises, as everywhere."""
    query = (
        select(PageText.document_id, PageText.page)
        .where(PageText.extract_ok.is_(True), PageText.char_count == 0)
        .order_by(PageText.document_id, PageText.page)
    )
    if document_ids:
        query = query.where(PageText.document_id.in_(list(document_ids)))
    pages_of: dict[str, list[int]] = {}
    for document_id, page in session.execute(query).all():
        pages_of.setdefault(document_id, []).append(int(page))
    session.rollback()
    found = []
    for document_id, pages in pages_of.items():
        document = session.get(Document, document_id)
        if document is None:
            continue
        record = BlankPages(document_id, document.user_id, len(pages))
        path = document.stored_path
        session.rollback()
        if not path or not os.path.exists(path):
            record.skipped = "file missing"
            found.append(record)
            continue
        try:
            record.rereadable = [
                page
                for page in pages
                if drawn_blank_by_poppler_only(path, page) or pdf_text_layer.has_text(path, page)
            ]
        except (PDFPageCountError, PDFSyntaxError):
            record.skipped = "file unreadable"
            found.append(record)
            continue
        if record.rereadable and apply:
            record.stored = _store_reread(session, document_id, path, record.rereadable)
        found.append(record)
    return found


def _store_reread(session, document_id: str, path, pages: list[int]) -> int:
    """Read `pages` again and store each that now has text; how many were stored."""
    stored = 0
    for page in pages:
        text, ok, engine = _extract(path, page)
        if not (ok and text.strip()):
            continue
        if not _still_reads(session, document_id, path):
            session.rollback()
            return stored
        changed = session.execute(
            update(PageText)
            .where(
                PageText.document_id == document_id,
                PageText.page == page,
                PageText.extract_ok.is_(True),
                PageText.char_count == 0,
            )
            .values(text=text, char_count=len(text), ocr_engine=engine)
        )
        session.commit()
        stored += 1 if isinstance(changed, CursorResult) and changed.rowcount else 0
    return stored
