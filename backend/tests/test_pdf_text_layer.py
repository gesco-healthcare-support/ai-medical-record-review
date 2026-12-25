"""A page no renderer can read falls back to the text the PDF itself carries
(`services/pdf_text_layer.py`, wired into `services/page_text.py`).

Reported 2026-12-23 on our model: a record could not summarize 15 of its 23 documents, pages 91 to
147, all clinical. The pages are scans their sender OCR'd - the picture of the paper plus the words
over it in invisible render mode - and their content stream is malformed, so every renderer skips
the picture and draws white while the text still parses. Tesseract reads a white page, the row is
stored with no text, and summarize refuses it before any model sees it.

Measured on the live box the same day: of 676 pages stored as read with no text, 317 carry 40 or
more characters of their own, 295 carry nothing either. So the fallback must fire on the first
group and leave the second exactly as it is.

These tests pin when the layer is consulted, when it is refused, that a page Tesseract COULD read
never reaches it, that the engine is recorded, and that the one-time re-read now finds such a page.
Synthetic text only; the OCR is stubbed because Tesseract and Poppler are not installed here.
"""

import uuid

import pymupdf
import pytest
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.db import get_sessionmaker
from app.models import Document, PageText, User
from app.services import page_text as pt
from app.services import pdf_text_layer
from tests.conftest import unique_test_email

_LETTER = {"width": 612, "height": 792}

# Comfortably over the 40-character floor and plainly readable as words.
_REAL = (
    "SYNTHETIC ORTHOPEDIC CLINIC",
    "PROGRESS NOTE",
    "The patient returns today reporting steady improvement in the left shoulder.",
)


def _pdf(tmp_path, *kinds: str) -> str:
    """A synthetic PDF, one page per kind: "text", "short", "garbled" or "blank"."""
    doc = pymupdf.open()
    for kind in kinds:
        page = doc.new_page(**_LETTER)
        if kind == "text":
            for i, line in enumerate(_REAL):
                page.insert_text((72, 100 + 28 * i), line, fontsize=14)
        elif kind == "short":
            page.insert_text((72, 100), "Page 4 of 9", fontsize=14)
        elif kind == "garbled":
            page.insert_text((72, 100), "xkq zzzt vbgh mmkk ttvv zzxq bbnn qqwx " * 4, fontsize=9)
    path = tmp_path / f"{uuid.uuid4().hex}.pdf"
    doc.save(str(path))
    return str(path)


# --- what the layer gives back -----------------------------------------------------------------


def test_a_page_whose_pdf_carries_text_gives_that_text(tmp_path):
    """DEMONSTRATES the fallback: the sender's own text, for a page no camera could read."""
    layer = pdf_text_layer.text_for_page(_pdf(tmp_path, "text"), 1)
    assert "PROGRESS NOTE" in layer
    assert "left shoulder" in layer


def test_a_page_carrying_only_a_running_header_is_refused(tmp_path):
    """GUARD: a page number is not the document, so the page stays blank.

    No separate character floor does this - `page_hard_to_read` wants 60 letters, which a
    header cannot reach. A floor was tried and removed as code no mutation could kill.
    """
    assert pdf_text_layer.text_for_page(_pdf(tmp_path, "short"), 1) == ""


def test_a_layer_that_does_not_read_as_text_is_refused(tmp_path):
    """GUARD: a sender's OCR layer can be garbage, and a garbled summary is worse than a refusal.

    The same judgement the black-and-white pass uses on its own read
    (`summary_checks.page_hard_to_read`).
    """
    assert pdf_text_layer.text_for_page(_pdf(tmp_path, "garbled"), 1) == ""


def test_a_page_with_nothing_on_it_gives_nothing(tmp_path):
    """GUARD: a film, photograph or separator sheet is left exactly as it was."""
    assert pdf_text_layer.text_for_page(_pdf(tmp_path, "blank"), 1) == ""


@pytest.mark.parametrize("page", [0, -1, 2])
def test_a_page_outside_the_pdf_gives_nothing_quietly(tmp_path, caplog, page):
    """GUARD: a page the file does not hold is answered, not raised - and WITHOUT a warning.

    `has_text` is asked about pages freely, so an out-of-range page is an ordinary question, not a
    fault. Letting the exception handler catch it answers the same "" but logs a warning every
    time, which is how a log fills with noise nobody can act on.
    """
    with caplog.at_level("WARNING", logger=pdf_text_layer.logger.name):
        assert pdf_text_layer.text_for_page(_pdf(tmp_path, "text"), page) == ""
    assert caplog.records == []


def test_a_file_that_will_not_open_gives_nothing_and_does_not_raise(tmp_path):
    """GUARD: this runs inside a read that already succeeded; it must never fail a job."""
    broken = tmp_path / "not-a.pdf"
    broken.write_bytes(b"this is not a PDF")
    assert pdf_text_layer.text_for_page(str(broken), 1) == ""
    assert pdf_text_layer.text_for_page(str(tmp_path / "absent.pdf"), 1) == ""


def test_has_text_answers_the_same_question(tmp_path):
    """DEMONSTRATES the selector the one-time re-read uses."""
    path = _pdf(tmp_path, "text", "blank")
    assert pdf_text_layer.has_text(path, 1) is True
    assert pdf_text_layer.has_text(path, 2) is False


# --- when the read consults it -----------------------------------------------------------------


@pytest.fixture
def ocr_reads(monkeypatch):
    """Stub the OCR: give it what each page should come back as."""

    def _set(by_page: dict[int, str], errored: tuple[int, ...] = ()):
        def fake(_path, pages, **_kwargs):
            page = pages[0]
            return by_page.get(page, ""), {"pages": list(pages), "errored": list(errored)}

        monkeypatch.setattr(pt, "extract_pages_with_report", fake)

    return _set


def test_the_layer_is_used_only_when_the_ocr_read_nothing(tmp_path, ocr_reads):
    """DEMONSTRATES the fallback firing, and GUARDS that it never overrides a real read.

    Page 1 and page 2 both carry the same text in the PDF. Tesseract reads page 1 and reads
    nothing on page 2, so only page 2 is answered from the layer.
    """
    path = _pdf(tmp_path, "text", "text")
    ocr_reads({1: "what Tesseract saw"})
    assert pt._extract(path, 1) == ("what Tesseract saw", True, pt.ENGINE_TESSERACT)
    text, ok, engine = pt._extract(path, 2)
    assert (ok, engine) == (True, pt.ENGINE_PDF_TEXT_LAYER)
    assert "PROGRESS NOTE" in text


def test_a_page_that_errored_is_not_answered_from_the_layer(tmp_path, ocr_reads):
    """GUARD: an errored page is retried later, and a failure must stay a failure.

    Answering it from the layer would store it as a successful read and stop the retry - the very
    thing `_extract`'s ``ok`` exists to keep apart.
    """
    ocr_reads({}, errored=(1,))
    assert pt._extract(_pdf(tmp_path, "text"), 1) == ("", False, pt.ENGINE_TESSERACT)


def test_a_page_blank_in_the_pdf_too_stays_blank(tmp_path, ocr_reads):
    """GUARD: the 295 pages on the live box that carry nothing either are untouched."""
    ocr_reads({})
    assert pt._extract(_pdf(tmp_path, "blank"), 1) == ("", True, pt.ENGINE_TESSERACT)


# --- what gets stored --------------------------------------------------------------------------


def _record(path: str, pages: int) -> str:
    with get_sessionmaker()() as session:
        user = User(
            email=unique_test_email(),
            name="Text layer",
            password=MrrPasswordHelper().hash("Str0ng#pw1"),
            active=True,
        )
        session.add(user)
        session.flush()
        document = Document(
            id=str(uuid.uuid4()),
            user_id=user.id,
            original_filename="synthetic.pdf",
            stored_path=path,
            sha256="0" * 64,
            page_count=pages,
        )
        session.add(document)
        session.commit()
        return document.id


def _stored(document_id: str, page: int) -> PageText | None:
    with get_sessionmaker()() as session:
        return session.scalar(
            select(PageText).where(PageText.document_id == document_id, PageText.page == page)
        )


def test_a_page_read_from_the_layer_records_that_engine(tmp_path, ocr_reads):
    """DEMONSTRATES the provenance: which engine produced a page is a measured variable, and a
    layer read is not a Tesseract read (`models.PageText`)."""
    path = _pdf(tmp_path, "text")
    document_id = _record(path, 1)
    ocr_reads({})
    with get_sessionmaker()() as session:
        text = pt.get_page_text(session, document_id, 1, path)
    assert "PROGRESS NOTE" in text
    row = _stored(document_id, 1)
    assert row is not None
    assert (row.ocr_engine, row.extract_ok) == (pt.ENGINE_PDF_TEXT_LAYER, True)
    assert row.char_count == len(text)


def test_an_ordinary_read_still_records_tesseract(tmp_path, ocr_reads):
    """GUARD: every page read today keeps the engine it has."""
    path = _pdf(tmp_path, "text")
    document_id = _record(path, 1)
    ocr_reads({1: "what Tesseract saw"})
    with get_sessionmaker()() as session:
        pt.get_page_text(session, document_id, 1, path)
    row = _stored(document_id, 1)
    assert row is not None
    assert row.ocr_engine == pt.ENGINE_TESSERACT


# --- the pages stored blank before this ----------------------------------------------------------


def test_the_one_time_reread_finds_a_page_only_the_layer_can_read(tmp_path, monkeypatch, ocr_reads):
    """DEMONSTRATES the widened selection: a page stored blank that NO renderer draws, whose text
    the PDF carries, is now worth reading again - the reported record's shape.

    `drawn_blank_by_poppler_only` is False throughout, so the renderer arm selects nothing and only
    the layer can choose these pages.
    """
    monkeypatch.setattr(pt, "drawn_blank_by_poppler_only", lambda _path, _page: False)
    path = _pdf(tmp_path, "text", "blank")
    document_id = _record(path, 2)
    with get_sessionmaker()() as session:
        for page in (1, 2):
            session.add(
                PageText(document_id=document_id, page=page, text="", extract_ok=True, char_count=0)
            )
        session.commit()
    ocr_reads({})
    with get_sessionmaker()() as session:
        [found] = pt.reread_blank_pages(session, [document_id])
    assert (found.blank, found.rereadable, found.stored) == (2, [1], 0)

    with get_sessionmaker()() as session:
        [applied] = pt.reread_blank_pages(session, [document_id], apply=True)
    assert applied.stored == 1
    row = _stored(document_id, 1)
    assert row is not None
    assert "PROGRESS NOTE" in row.text
    assert row.ocr_engine == pt.ENGINE_PDF_TEXT_LAYER
    blank = _stored(document_id, 2)
    assert blank is not None
    assert (blank.text, blank.char_count) == ("", 0)
