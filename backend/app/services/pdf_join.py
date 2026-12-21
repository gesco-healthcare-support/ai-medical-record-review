"""Joining PDFs, when a file's form fields are broken.

A record that reaches us as a filled-in form - an e-billed CMS-1500, a fillable work status slip -
carries its typed values in AcroForm WIDGETS. PyMuPDF copies those widgets when it joins the file to
another document, and to copy one it loads the object the field's /Parent points at. Where that
object is not in the file, the whole join dies:

    pymupdf.mupdf.FzErrorFormat: code=7: cannot find object in xref (1886 0 R)
      File "/app/app/services/linked_pdf.py", line 273, in build_linked_pdf
        combined.insert_pdf(source_doc)  # full source appended

That is what the senior reviewer saw on 2026-12-21 as "Export failed" on Download all (.zip) while
Word and the memo downloaded: those two do not touch the record's own pages, the linked PDF does,
and the zip holds the linked PDF. The live box's api log carried nine of those tracebacks, all on
one record, over five days - no other export route failed once.

MEASURED, read-only on the live box (2026-12-21), over every record's stored file: 1,143 records,
46 of them forms, and exactly ONE fails to join today - the record reported. So the repair below is
reached by one record in a thousand, and the join every other record already does is untouched: the
plain attempt runs first and only a failure costs anything.

On the reported record (44 pages, 245 widgets, 141 of them holding a value):

    today                   FAILED FzErrorFormat
    widgets=False     ok, 28 of 40 sampled values still readable as page text
    bake then insert  ok, 39 of 40                                           <- what we do
    clean then insert ok, 28 of 40

`Document.bake` draws each form field into the page it sits on, so the typed values become ordinary
page content and there are no widgets left to copy. That keeps the twelve values that live ONLY in
the field - the ones `widgets=False` drops - which on a billing form is the billed amount, the
dates of service and the codes. Dropping the fields is kept as a last resort, because a page with
nothing on it is worse than a page whose form is not fillable any more.

PyMuPDF copies the pages BEFORE it copies the widgets, so a failed join leaves its pages in the
target: every attempt here rolls back to the page count it started with, or the record would appear
twice in the deliverable. It also keeps the map of what it has already copied from that source, and
a second attempt that reuses the map writes references to the objects the roll-back has just
removed, so the map goes with the pages.
"""

from __future__ import annotations

import logging

import pymupdf

logger = logging.getLogger(__name__)

# What `insert_pages` returns, so a caller (and a test) can tell which path ran.
PLAIN = "plain"
BAKED = "baked"
WITHOUT_FIELDS = "without form fields"


def insert_pages(target: pymupdf.Document, source: pymupdf.Document, **kwargs) -> str:
    """Append ``source``'s pages to ``target`` (``pymupdf.Document.insert_pdf``), repairing a
    source whose form fields are broken. Returns which path ran: `PLAIN`, `BAKED` or
    `WITHOUT_FIELDS`.

    ``kwargs`` go straight to ``insert_pdf`` (``from_page`` / ``to_page`` and the rest). Where the
    repair runs, ``source`` is baked IN PLACE: its pages keep every value they show, its form
    fields stop being fillable, and the file on disk is not touched. Callers insert and close, so
    nothing downstream sees the difference; one caller inserts the same source several times, and
    baking it once is what we want there.

    The exception of the FIRST attempt is raised when no path works: it is the real cause, and the
    repairs are what we tried about it."""
    before = target.page_count
    try:
        target.insert_pdf(source, **kwargs)
        return PLAIN
    except Exception as exc:  # noqa: BLE001 - any failure to join is worth repairing
        first = exc
        _roll_back(target, source, before)
    logger.warning(
        "joining a PDF of %d pages failed (%s); repairing its form fields",
        source.page_count,
        type(first).__name__,
    )

    if kwargs.get("widgets", True):
        try:
            source.bake(annots=False, widgets=True)
        except Exception as exc:  # noqa: BLE001 - fall through to dropping the fields
            logger.warning("could not draw the form fields into the pages: %s", type(exc).__name__)
        else:
            try:
                target.insert_pdf(source, **kwargs)
                return BAKED
            except Exception as exc:  # noqa: BLE001
                logger.warning("joining it still failed after that: %s", type(exc).__name__)
                _roll_back(target, source, before)

        try:
            target.insert_pdf(source, **{**kwargs, "widgets": False})
            return WITHOUT_FIELDS
        except Exception:  # noqa: BLE001 - the first exception is the one to report
            _roll_back(target, source, before)

    raise first


def _roll_back(target: pymupdf.Document, source: pymupdf.Document, before: int) -> None:
    """Undo whatever a failed attempt left in ``target``: the pages it had already copied (they are
    copied before the form fields are) and the map of what it copied them from."""
    try:
        if target.page_count > before:
            target.delete_pages(from_page=before, to_page=target.page_count - 1)
        target.Graftmaps.pop(source._graft_id, None)  # noqa: SLF001 - see the note above
    except Exception as exc:  # noqa: BLE001 - nothing better to do; the caller still sees a raise
        logger.warning("could not undo a failed join: %s", type(exc).__name__)
