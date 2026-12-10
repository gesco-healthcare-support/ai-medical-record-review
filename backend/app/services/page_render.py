"""A page Poppler draws pure white is drawn again with MuPDF.

Every page the app reads, or shows a model, is drawn by Poppler (`pdf2image`): the OCR
(`ocr._rasterize`, and through it the check-box reader), the page images of the summary, title and
injury-date calls (`rasterise.page_image_parts`) and the verify pass (`verify_pass._page_image`).
Poppler gives up on some malformed pages and draws them PURE WHITE without raising anything, so the
OCR stored the page as read with no text, and every summary of a row made of such pages was refused
("No readable text was found") before any model saw it.

REPORTED 2026-12-09: a 297-page record could not summarize 27 of its 54 documents. Pages 216-294
carry real text (387 to 1,794 characters each in the PDF's own text layer), but each page's content
stream opens with a malformed operator ("q1" where "q 1" belongs) before drawing a form XObject.
Poppler drew all 79 pure white; MuPDF reports the syntax error, skips it and draws the page.
Identification still worked because Gemini reads the record's PDF itself rather than its pictures.

MEASURED, read-only on the live box (2026-12-10): of 191,615 stored pages, 782 were stored as read
with no text. Of those, 89 pages in 4 records are this case - Poppler draws them white and MuPDF
draws ink (79 of them the reported record). The rest stay as they are: a page both renderers draw
white is blank whatever draws it, and a page Poppler draws with ink is not touched here at all.

THE RULE. Only an image in which every pixel is pure white is drawn again, at the same resolution,
and MuPDF's drawing replaces it only when it shows something. Every page Poppler draws with any ink
- every page read today - is returned exactly as Poppler drew it. A page white in both is returned
as Poppler drew it, so a blank separator sheet costs one extra quick render and nothing else.

PAGES STORED BEFORE THIS. A page read as blank is stored as read and never read again, so the fix
reaches new reads only. `drawn_blank_by_poppler_only` finds such a stored page cheaply, and
`page_text.reread_blank_pages` (the CLI's `pages reread-blank`) reads it again.
"""

import logging
import threading
from collections.abc import Sequence
from typing import Any

import pymupdf
from pdf2image import convert_from_path
from PIL import Image

logger = logging.getLogger(__name__)

# PyMuPDF does not promise thread safety, and these callers run in thread pools (the OCR pool, the
# summarize pool). The redraw is rare - only for pages Poppler drew pure white - so holding one
# lock around it costs nothing measurable and keeps MuPDF single-threaded here.
_mupdf_lock = threading.Lock()

_WHITE = 255


def is_blank(image: Image.Image) -> bool:
    """True when every pixel of every band of `image` is pure white; False for anything that is
    not an image whose pixels can be measured."""
    try:
        # One (low, high) pair for a one-band image, a tuple of pairs for a multi-band one.
        extrema: Any = image.getextrema()
        bands: Any = extrema if isinstance(extrema[0], tuple) else (extrema,)
        return bool(bands) and all(int(low) >= _WHITE for low, _high in bands)
    except (AttributeError, TypeError, ValueError, IndexError):
        return False


def _drawn_by_mupdf(doc: pymupdf.Document, page: int, dpi: float, like: Image.Image) -> Image.Image:
    """Page `page` (1-based) of `doc` drawn by MuPDF at `dpi`, in the mode of `like`."""
    zoom = float(dpi) / 72.0
    pixmap = doc[page - 1].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    return image if like.mode == "RGB" else image.convert(like.mode)


def redraw_blank_pages(
    pdf_path, images: Sequence[Image.Image], first_page: int, dpi: float
) -> list[Image.Image]:
    """`images` as Poppler drew pages ``first_page``, ``first_page + 1``, ... at `dpi`, with each
    pure-white one replaced by MuPDF's drawing of the same page when that drawing shows ink.

    Never raises: a file or page MuPDF cannot open or draw keeps Poppler's image, so a failure
    here can only leave a page as it was before this existed."""
    out = list(images)
    blank = [i for i, image in enumerate(out) if is_blank(image)]
    if not blank:
        return out
    with _mupdf_lock:
        try:
            doc = pymupdf.open(pdf_path, filetype="pdf")
        except Exception as exc:  # noqa: BLE001 - see the docstring: never worse than before
            logger.warning(
                "MuPDF could not open the record to redraw a blank page: %s", type(exc).__name__
            )
            return out
        try:
            for i in blank:
                page = int(first_page) + i
                try:
                    redrawn = _drawn_by_mupdf(doc, page, dpi, out[i])
                except Exception as exc:  # noqa: BLE001 - keep Poppler's image
                    logger.warning(
                        "MuPDF could not draw page %s either: %s", page, type(exc).__name__
                    )
                    continue
                if is_blank(redrawn):
                    continue
                logger.info("page %s was drawn blank by Poppler; MuPDF's drawing is used", page)
                out[i] = redrawn
        finally:
            doc.close()
    return out


# A low resolution is enough to tell ink from none, and keeps the look at a stored page cheap.
_LOOK_DPI = 36


def drawn_blank_by_poppler_only(pdf_path, page: int) -> bool:
    """Does Poppler draw page `page` pure white while MuPDF draws it with ink? A quick look at low
    resolution, for finding pages stored as blank before the redraw existed. Raises what Poppler
    raises for a file it cannot open."""
    drawn = convert_from_path(
        pdf_path, first_page=page, last_page=page, dpi=_LOOK_DPI, grayscale=True
    )
    # `redraw_blank_pages` hands back the very image Poppler drew unless it replaced a white one.
    return bool(drawn) and redraw_blank_pages(pdf_path, drawn, page, _LOOK_DPI)[0] is not drawn[0]
