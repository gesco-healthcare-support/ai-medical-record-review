"""A page Poppler draws pure white is drawn again with MuPDF (`services/page_render.py`).

Reported 2026-12-09: a 297-page record could not summarize 27 of its 54 documents. Its pages 216-294
open their content stream with a malformed operator ("q1") before drawing a form XObject; Poppler
drew every one pure white, so the OCR stored them as read with no text and summarize refused the
rows. MuPDF draws those pages. These tests pin the redraw, that it touches nothing Poppler drew with
ink, its three call sites, and the command that reads again the pages stored blank before it.

Poppler is not installed where the tests run, so its drawings are stubbed: a pure-white image
stands for a page it gave up on. MuPDF is real, on synthetic PDFs built here - one of them copies
the reported page's shape. Synthetic text only.
"""

import io
import uuid

import pymupdf
import pytest
from PIL import Image
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.cli import main
from app.db import get_sessionmaker
from app.models import Document, PageText, User
from app.services import ocr, page_render, rasterise, verify_pass
from app.services import page_text as pt
from app.services.page_render import drawn_blank_by_poppler_only, is_blank, redraw_blank_pages
from tests.conftest import unique_test_email

_LINES = (
    "SYNTHETIC ORTHOPEDIC CLINIC",
    "OFFICE VISIT NOTE",
    "Chief complaint: low back pain after lifting at work.",
)


_LETTER = {"width": 612, "height": 792}


def _text_page(doc: pymupdf.Document) -> None:
    page = doc.new_page(**_LETTER)
    for i, line in enumerate(_LINES):
        page.insert_text((72, 100 + 28 * i), line, fontsize=14)


def _broken_page(doc: pymupdf.Document) -> None:
    """The reported page's shape: the page's own stream opens with "q1" (no space) and then draws a
    form XObject holding the text. Poppler draws this pure white; MuPDF draws the text."""
    src = pymupdf.open()
    _text_page(src)
    page = doc.new_page(**_LETTER)
    page.show_pdf_page(page.rect, src, 0)
    page.insert_text((0, 0), " ", fontsize=1)  # a font resource, as the real page has
    xobject = doc.xref_get_key(page.xref, "Resources/XObject")[1].split("/")[1].split()[0]
    font = next(f[4] for f in page.get_fonts() if f[4])
    stream = (
        "/Artifact <</MCID 0 >>BDC\n"
        f"q1 0 0 1 0 0 cm  BT /{font} 12 Tf 14 TL ET\n"
        "q\n1 0 0 1 0 0 cm\nq\n"
        f"BT 1 0 0 1 0 0 Tm 14 TL /{font} 12 Tf 14 TL  T* ET\n"
        "Q\nQ\n \nQ\n"
        f"/{xobject.strip('<>')} Do\nEMC\n"
    )
    contents = page.get_contents()
    for xref in contents:
        doc.update_stream(xref, b"")
    doc.update_stream(contents[0], stream.encode())


def _pdf(tmp_path, *kinds: str) -> str:
    """A synthetic PDF, one page per kind: "text", "broken" or "blank"."""
    doc = pymupdf.open()
    for kind in kinds:
        if kind == "text":
            _text_page(doc)
        elif kind == "broken":
            _broken_page(doc)
        else:
            doc.new_page(**_LETTER)
    path = tmp_path / f"{uuid.uuid4().hex}.pdf"
    doc.save(str(path))
    return str(path)


def _white(mode: str = "RGB", size=(612, 792)) -> Image.Image:
    return Image.new(mode, size, "white")


def _inked(mode: str = "RGB") -> Image.Image:
    image = _white(mode)
    image.putpixel((10, 10), (0, 0, 0) if mode == "RGB" else 0)
    return image


# --- telling a blank drawing -------------------------------------------------------------------


def test_a_pure_white_image_is_blank_and_one_dark_pixel_is_not():
    """DEMONSTRATES the test that decides a redraw: every pixel of every band pure white."""
    assert is_blank(_white("RGB"))
    assert is_blank(_white("L"))
    assert not is_blank(_inked("RGB"))
    assert not is_blank(_inked("L"))
    for almost in ((254, 255, 255), (255, 254, 255), (255, 255, 200)):
        assert not is_blank(Image.new("RGB", (40, 40), almost)), almost


def test_something_that_is_not_an_image_is_never_blank():
    """GUARD: a stand-in image in a caller's test, or anything unmeasurable, is never redrawn."""
    assert not is_blank(object())  # type: ignore[arg-type]
    unmeasurable = type("Fake", (), {"getextrema": lambda self: 7})()
    assert not is_blank(unmeasurable)  # type: ignore[arg-type]


# --- the redraw --------------------------------------------------------------------------------


def test_a_page_poppler_drew_white_is_drawn_by_mupdf(tmp_path):
    """DEMONSTRATES the fix: the white drawing is replaced by MuPDF's drawing of the same page, at
    the same resolution and in the same mode."""
    path = _pdf(tmp_path, "text")
    [image] = redraw_blank_pages(path, [_white("RGB")], 1, 100)
    assert not is_blank(image)
    assert image.mode == "RGB"
    assert image.size == pytest.approx((850, 1100), abs=2)  # 8.5 x 11 in at 100 dpi
    [gray] = redraw_blank_pages(path, [_white("L")], 1, 100)
    assert gray.mode == "L"
    assert not is_blank(gray)


def test_mupdf_draws_the_reported_page_shape(tmp_path):
    """DEMONSTRATES the reported case: the page with the malformed "q1" stream is drawn with ink."""
    path = _pdf(tmp_path, "broken")
    [image] = redraw_blank_pages(path, [_white()], 1, 72)
    assert not is_blank(image)


def test_a_page_poppler_drew_with_ink_is_never_drawn_again(tmp_path, monkeypatch):
    """GUARD: every page Poppler draws with any ink - every page read today - is returned as it is,
    the very same image, and MuPDF is never opened."""
    path = _pdf(tmp_path, "text", "text")
    opened = []
    monkeypatch.setattr(page_render.pymupdf, "open", lambda *a, **k: opened.append(a))
    drawn = [_inked(), _inked("L")]
    out = redraw_blank_pages(path, drawn, 1, 100)
    assert out[0] is drawn[0]
    assert out[1] is drawn[1]
    assert opened == []


def test_a_page_blank_in_both_keeps_poppler_s_drawing(tmp_path):
    """GUARD: a blank sheet stays the image Poppler drew; MuPDF's white drawing is not used."""
    white = _white()
    [image] = redraw_blank_pages(_pdf(tmp_path, "blank"), [white], 1, 72)
    assert image is white


def test_pages_are_counted_from_the_first_page_drawn(tmp_path):
    """GUARD: images for pages 2-3 are matched to pages 2 and 3, not 1 and 2."""
    path = _pdf(tmp_path, "text", "blank", "text")
    first, second = _white(), _white()
    out = redraw_blank_pages(path, [first, second], 2, 72)
    assert out[0] is first  # page 2 is blank in MuPDF too
    assert out[1] is not second
    assert not is_blank(out[1])  # page 3 has text


def test_a_file_mupdf_cannot_open_keeps_poppler_s_drawings(tmp_path):
    """GUARD: the redraw never raises - a failure leaves a page exactly as it was before."""
    white = _white()
    assert redraw_blank_pages(str(tmp_path / "missing.pdf"), [white], 1, 72) == [white]


def test_a_page_mupdf_cannot_draw_keeps_poppler_s_drawing(tmp_path):
    """GUARD: a page number past the end (or any page MuPDF fails on) keeps Poppler's image."""
    white = _white()
    assert redraw_blank_pages(_pdf(tmp_path, "text"), [white], 5, 72) == [white]


# --- the three places a page is drawn ----------------------------------------------------------


def test_the_ocr_reads_the_page_mupdf_drew(tmp_path, monkeypatch):
    """DEMONSTRATES the OCR path (`ocr._rasterize`, which `_read_page` and the check-box reader
    use): the image handed to Tesseract is MuPDF's, carrying the dpi it was drawn at."""
    path = _pdf(tmp_path, "broken")
    monkeypatch.setattr(ocr, "convert_from_path", lambda _p, **_k: [_white()])
    [image] = ocr._rasterize(path, first_page=1, last_page=1, dpi=100)
    assert not is_blank(image)
    assert image.info["dpi"] == (100, 100)


def test_the_model_is_shown_the_page_mupdf_drew(tmp_path, monkeypatch):
    """DEMONSTRATES the model-image path (`rasterise.page_image_parts`: summaries, titles, injury
    dates): the JPEG sent is not a white sheet."""
    path = _pdf(tmp_path, "broken")
    rasterise._edges_cache.clear()
    monkeypatch.setattr(rasterise, "convert_from_path", lambda _p, **_k: [_white()])
    [part] = rasterise.page_image_parts(path, 1, 1, 1)
    assert not is_blank(Image.open(io.BytesIO(part.data)).convert("L"))


def test_the_verify_pass_sees_the_page_mupdf_drew(tmp_path, monkeypatch):
    """DEMONSTRATES the verify pass (`verify_pass._page_image`)."""
    path = _pdf(tmp_path, "broken")
    monkeypatch.setattr(verify_pass, "convert_from_path", lambda _p, **_k: [_white()])
    assert not is_blank(verify_pass._page_image(path, 1))


# --- pages stored blank before the redraw: `pages reread-blank` --------------------------------


def test_the_quick_look_finds_a_page_only_poppler_draws_blank(tmp_path, monkeypatch):
    """DEMONSTRATES `drawn_blank_by_poppler_only`: Poppler white and MuPDF ink."""
    path = _pdf(tmp_path, "broken", "blank")
    monkeypatch.setattr(page_render, "convert_from_path", lambda _p, **_k: [_white("L")])
    assert drawn_blank_by_poppler_only(path, 1)
    assert not drawn_blank_by_poppler_only(path, 2)  # blank in both
    monkeypatch.setattr(page_render, "convert_from_path", lambda _p, **_k: [_inked("L")])
    assert not drawn_blank_by_poppler_only(path, 1)  # Poppler draws it: nothing to redo


def _record(path: str, stored: dict[int, str]) -> str:
    """A record whose pages are stored as given: page -> text ("" = read with no text)."""
    with get_sessionmaker()() as session:
        user = User(
            email=unique_test_email(),
            name="Blank pages",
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
            page_count=len(stored),
        )
        session.add(document)
        session.flush()
        for page, text in stored.items():
            session.add(
                PageText(
                    document_id=document.id,
                    page=page,
                    text=text,
                    extract_ok=True,
                    char_count=len(text),
                )
            )
        session.commit()
        return document.id


def _texts(document_id: str) -> dict[int, str]:
    with get_sessionmaker()() as session:
        rows = session.scalars(select(PageText).where(PageText.document_id == document_id))
        return {row.page: row.text for row in rows}


@pytest.fixture
def poppler_draws_white(monkeypatch):
    """Poppler gives up on every page; the re-read's OCR answers with the page's number."""
    monkeypatch.setattr(page_render, "convert_from_path", lambda _p, **_k: [_white("L")])
    monkeypatch.setattr(
        pt, "_extract", lambda _path, page: (f"text of page {page}", True, pt.ENGINE_TESSERACT)
    )


def test_a_dry_run_lists_the_pages_and_changes_nothing(tmp_path, poppler_draws_white):
    """DEMONSTRATES the listing: of the pages stored blank, those MuPDF draws; nothing stored."""
    path = _pdf(tmp_path, "text", "broken", "blank")
    document_id = _record(path, {1: "already read", 2: "", 3: ""})
    with get_sessionmaker()() as session:
        [found] = pt.reread_blank_pages(session, [document_id])
    assert (found.blank, found.rereadable, found.stored, found.skipped) == (2, [2], 0, None)
    assert _texts(document_id) == {1: "already read", 2: "", 3: ""}


def test_apply_stores_the_text_of_the_pages_mupdf_draws(tmp_path, poppler_draws_white):
    """DEMONSTRATES the repair: the page MuPDF draws now holds its text; a page blank in both and a
    page already read are left as they were."""
    path = _pdf(tmp_path, "text", "broken", "blank")
    document_id = _record(path, {1: "already read", 2: "", 3: ""})
    with get_sessionmaker()() as session:
        [found] = pt.reread_blank_pages(session, [document_id], apply=True)
    assert found.stored == 1
    assert _texts(document_id) == {1: "already read", 2: "text of page 2", 3: ""}


def test_a_page_that_still_reads_nothing_is_not_stored(tmp_path, poppler_draws_white, monkeypatch):
    """GUARD: only a read that found text replaces the stored blank."""
    monkeypatch.setattr(pt, "_extract", lambda _path, _page: ("   ", True, pt.ENGINE_TESSERACT))
    document_id = _record(_pdf(tmp_path, "broken"), {1: ""})
    with get_sessionmaker()() as session:
        [found] = pt.reread_blank_pages(session, [document_id], apply=True)
    assert found.stored == 0
    assert _texts(document_id) == {1: ""}


def test_nothing_is_stored_once_the_record_holds_another_file(
    tmp_path, poppler_draws_white, monkeypatch
):
    """GUARD: an Edit upload that rebuilt the file meanwhile wins (`_still_reads`)."""
    monkeypatch.setattr(pt, "_still_reads", lambda *_a: False)
    document_id = _record(_pdf(tmp_path, "broken"), {1: ""})
    with get_sessionmaker()() as session:
        [found] = pt.reread_blank_pages(session, [document_id], apply=True)
    assert found.stored == 0
    assert _texts(document_id) == {1: ""}


def test_a_page_another_reader_filled_meanwhile_is_left_as_it_is(
    tmp_path, poppler_draws_white, monkeypatch
):
    """GUARD: only a page STILL stored as read with no text is overwritten, and only such a write
    is counted."""
    document_id = _record(_pdf(tmp_path, "broken"), {1: ""})

    def read_while_another_reader_stores(_path, page):
        with get_sessionmaker()() as other:
            row = other.scalar(
                select(PageText).where(PageText.document_id == document_id, PageText.page == page)
            )
            assert row is not None
            row.text, row.char_count = "read meanwhile", len("read meanwhile")
            other.commit()
        return f"text of page {page}", True, pt.ENGINE_TESSERACT

    monkeypatch.setattr(pt, "_extract", read_while_another_reader_stores)
    with get_sessionmaker()() as session:
        [found] = pt.reread_blank_pages(session, [document_id], apply=True)
    assert found.stored == 0
    assert _texts(document_id) == {1: "read meanwhile"}


def test_a_missing_file_is_passed_over_and_said(tmp_path, poppler_draws_white):
    """GUARD: one record whose file is gone does not stop the run."""
    document_id = _record(str(tmp_path / "gone.pdf"), {1: ""})
    with get_sessionmaker()() as session:
        [found] = pt.reread_blank_pages(session, [document_id], apply=True)
    assert found.skipped == "file missing"
    assert found.stored == 0


def test_the_command_lists_then_reads_again(tmp_path, poppler_draws_white, capsys):
    """DEMONSTRATES `python -m app.cli pages reread-blank`: ids, owners and counts, never a file
    name; nothing changes without --apply."""
    document_id = _record(_pdf(tmp_path, "broken", "blank"), {1: "", 2: ""})
    assert main(["pages", "reread-blank", "--document", document_id[:12]]) == 0
    listing = capsys.readouterr().out
    assert f"{document_id[:8]}" in listing
    assert "1 of 2 blank page(s)" in listing
    assert "Dry run" in listing
    assert "synthetic.pdf" not in listing
    assert _texts(document_id) == {1: "", 2: ""}
    assert main(["pages", "reread-blank", "--document", document_id, "--apply"]) == 0
    assert "Stored text for 1 page(s) on 1 record(s)." in capsys.readouterr().out
    assert _texts(document_id)[1] == "text of page 1"


def test_a_document_that_names_no_single_record_changes_nothing(capsys):
    """GUARD: a --document matching no record (or several) exits 1 before reading anything."""
    assert main(["pages", "reread-blank", "--document", "no-such-record"]) == 1
    assert "matches 0 records" in capsys.readouterr().err
