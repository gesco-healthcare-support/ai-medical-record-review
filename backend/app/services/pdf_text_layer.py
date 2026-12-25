"""The text a PDF carries for a page that no renderer can draw.

Every page is drawn and OCR'd rather than read from the PDF's own text layer, and that is a
measured decision, not an oversight: `ocr.py`'s header records why the layer is not a substitute
for Tesseract - over ~1,050 sampled pages, 18% of the pages carrying a layer were missing more than
30% of the words Tesseract finds, and no character floor separates the good from the bad.

This is the other question, and the answer differs. When the drawn page yields NOTHING - not a word
after Poppler, after MuPDF (`page_render.redraw_blank_pages`) and after the black-and-white pass
(`ocr.black_and_white`) - there is no comparison left to lose. The row is refused before any model
sees it ("No readable text was found in this document, so there was nothing to summarize"), so the
choice is the layer or nothing at all.

REPORTED 2026-12-23, on our model: a record could not summarize 15 of its 23 documents, pages 91
to 147, every one of them clinical - progress notes, a physical therapy initial evaluation, final
reports. The reviewer said the pages look clear in the preview but open blank in the PDF itself.

WHY A PAGE DRAWS WHITE AND STILL CARRIES TEXT. These are scans whose sender OCR'd them: the picture
of the paper is drawn, and the words are laid over it in invisible render mode (`Tr 3`), which is
how a scanned PDF becomes searchable. When the content stream is malformed - MuPDF reports
"unknown keyword: 'q623'" and "'DoQq'", operators run together without their separating space -
the renderer skips the picture and draws white, while the text-showing operators still parse. So
the page is blank to every camera and complete to a text reader, which is exactly what the reviewer
described.

MEASURED, read-only on the live box (2026-12-24): of 676 pages stored as read with no text across
139 records, 317 carry 40 or more characters of their own text (208 of them over 1,000), 63 carry a
trace below that floor and 295 carry nothing either - genuinely blank film, photographs and
separator sheets, which this leaves alone. At row level 244 rows hold no readable text at all and
210 of them would gain some. On that box they are almost all paperwork the reviewer left out of the
review anyway (207 of 210 are General), which is why it was never reported there; the reported
record is one where the same defect fell across a block of clinical pages instead.

THE RULE. The layer is used only for a page a successful read left empty, and only when it READS
as text - `summary_checks.page_hard_to_read`, the same judgement the black-and-white pass uses to
decide whether its own read is trustworthy. That check wants 60 letters and half the tokens
word-like, so it carries the floor too: a running header, a stamp or a page number cannot pass it.
An explicit character floor was tried here and removed - a mutation showed it could never reject
anything the readability check accepts. A sender's OCR layer can be garbage, and a garbled summary
is worse than an honest refusal. The page records `pdf-text-layer` as its engine, because which
engine produced a page is a measured variable (`models.PageText`) and a layer read is not a
Tesseract read.
"""

import logging

import pymupdf

from app.services.summary_checks import page_hard_to_read

logger = logging.getLogger(__name__)


def text_for_page(pdf_path, page_number: int) -> str:
    """The text the PDF carries for ``page_number`` (1-based), or "" when there is none worth
    having: it does not read as text, or the file will not open.

    Never raises. A page this cannot read is simply a page that stays blank, which is what it
    already was - so a failure here must not turn a readable record into a failed job.
    """
    try:
        with pymupdf.open(pdf_path) as pdf:
            if page_number < 1 or page_number > pdf.page_count:
                return ""
            # "text" names the plain-text extractor; the bare call is overloaded and can
            # give a list or a dict depending on the option, which pyright rightly refuses.
            layer = str(pdf[page_number - 1].get_text("text") or "").strip()
    except Exception:
        # No page content in the log line: this text is PHI-bearing.
        logger.warning("could not read the text layer of page %s", page_number, exc_info=True)
        return ""
    if page_hard_to_read(layer):
        return ""
    return layer


def has_text(pdf_path, page_number: int) -> bool:
    """Whether `text_for_page` would give this page something - for choosing which stored blank
    pages are worth reading again (`page_text.reread_blank_pages`)."""
    return bool(text_for_page(pdf_path, page_number))
