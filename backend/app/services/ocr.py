"""OCR text extraction via Tesseract (pages rasterized by Poppler/pdf2image).

Config failures fail fast: if Tesseract or Poppler is missing, these raise OcrUnavailableError
instead of silently returning "" (an empty extraction previously starved summarization and
surfaced downstream as a cryptic Vertex "Model input cannot be empty" error). A single unreadable
page is still skipped so one bad page does not abort the whole document. TESSERACT_CMD (Windows
installs are often off PATH) is applied lazily on first use so importing this module needs no env.
Ported with main's PR #25 hardening (edd110f).

WHY EVERY PAGE IS RASTERIZED AND OCR'D, EVEN WHEN THE PDF ALREADY CARRIES A TEXT LAYER
---------------------------------------------------------------------------------------
Most of these records are not photographs of paper - they were generated digitally, or a document
system OCR'd them before we received them - so `pypdf`'s `extract_text()` returns something for many
pages, and reading it costs ~0.04s against ~2.0s to rasterize and run Tesseract. Since OCR is roughly
HALF the wall-clock of a segment job (one 297-page record segmented three times on 2026-08-17:
1,463s, then 810s and 715s once its page text was stored), that looks like the largest speed lever in
the pipeline. It is not usable, and it was measured rather than argued.

Measured 2026-08-24 over 35 distinct records on the box, ~1,050 sampled pages, comparing the layer
against Tesseract by WORD RECALL - the share of Tesseract's words that appear in the layer:

* Of the pages carrying a layer, only ~64% match closely. **~18% are missing more than 30% of the
  words Tesseract finds.** The worst records are a fax header stamp over a scanned page: median
  recall 0.013 and 0.027, holding 5% and 2% of OCR's characters.
* **No character floor separates them.** Pages with 900-2000 characters of layer agree 60% of the
  time; pages with 2000+ agree 70%. The curve rises and plateaus well short of safe.
* Measured in BOTH directions to test whether Tesseract is even the right yardstick - on a digital
  PDF the layer is the original and OCR is a lossy re-read, so a disagreement could mean OCR invented
  tokens from scan speckle. It does not: of the disagreeing pages above a 150-char floor, 25.8% are
  the layer genuinely missing content and only 1.5% are OCR noise.
* A per-document calibration gate strict enough to be safe trusts **2 of 35 records**; relaxed to 80%
  agreement it trusts 4. Safe and worthless, or useful and lossy.

So the cost is largely unavoidable, and it does not go away when this pipeline stops paying a vendor
per document - OCR is CPU work that no GPU purchase makes cheaper.

**If you pick this up again, measure word recall in both directions, not character volume.** Character
volume agreed 96-101% on records whose word recall was far worse, and reading volume as agreement is
exactly what made this look like a 50x win. See also `ocr_max_long_edge_px` in config, which records
the other rejected OCR speed lever - capping the DPI was 4.2x faster and lost 6.0% of the characters.
"""

import logging
import math
import re
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from typing import NamedTuple, NotRequired, TypedDict

import numpy as np
import pytesseract
from PIL import ImageOps
from pdf2image import convert_from_path
from pdf2image.exceptions import PDFInfoNotInstalledError, PDFPageCountError
from pypdf import PdfReader

from app.config import get_settings
from app.errors import OcrUnavailableError, PdfUnreadableError
from app.services.page_render import redraw_blank_pages
from app.services.summary_checks import page_hard_to_read

logger = logging.getLogger(__name__)

_configured = False


class _TesseractArgs(TypedDict):
    """The keyword arguments `ocr_image` passes to `pytesseract.image_to_string`. `config` is sent only when
    the page's DPI differs from the base, so a base-DPI call carries no config at all."""

    timeout: int
    config: NotRequired[str]


def _ensure_tesseract() -> None:
    global _configured
    if not _configured:
        cmd = get_settings().tesseract_cmd
        if cmd:
            pytesseract.pytesseract.tesseract_cmd = cmd
        _configured = True


def rendered_dpi(image) -> float | None:
    """The dpi `_rasterize` recorded on an image it rendered, or None when there is none."""
    recorded = (getattr(image, "info", None) or {}).get("dpi")
    if isinstance(recorded, (tuple, list)):  # PIL stores (x_dpi, y_dpi)
        recorded = recorded[0] if recorded else None
    return recorded if isinstance(recorded, (int, float)) else None


def _ocr_image(image, dpi=None) -> str:
    """OCR one page image within a wall-clock timeout (ocr_timeout_seconds).

    A missing Tesseract is a config failure -> OcrUnavailableError (fail-fast). A timeout or a
    tesseract execution error is a per-page failure -> logged and re-raised as a RuntimeError the
    per-page callers skip; pytesseract kills the tesseract subprocess, so a hung/oversized page can
    never block a worker thread forever (the concurrent-OCR deadlock backstop).

    A REDUCED ``dpi`` is declared to Tesseract via --dpi, and that is not cosmetic: Tesseract judges
    x-height from the DPI, so an image rendered below the base must say so or recognition degrades.
    Falls back to the value ``_rasterize`` recorded on the image, so no caller threads it through.

    At the base DPI the flag is deliberately OMITTED rather than passed as `--dpi 200`. Measured
    2026-08-19: passing it changed the text of a page whose resolution had not changed at all, which
    would have silently altered ~90% of stored OCR output for no measured gain. Declaring the DPI is a
    correction owed only where the resolution was actually lowered.
    """
    _ensure_tesseract()
    settings = get_settings()
    if dpi is None:
        dpi = rendered_dpi(image)
    kwargs: _TesseractArgs = {"timeout": settings.ocr_timeout_seconds}
    if dpi and int(round(float(dpi))) != int(settings.ocr_base_dpi):
        kwargs["config"] = f"--dpi {int(round(float(dpi)))}"
    try:
        text = pytesseract.image_to_string(image, **kwargs)
        if text.strip():
            return text
        return (
            _single_block_fallback(image, kwargs)
            or _black_and_white_fallback(image, kwargs)
            or text
        )
    except pytesseract.TesseractNotFoundError as exc:
        raise OcrUnavailableError(f"Tesseract not found: {exc}") from exc
    except RuntimeError as exc:
        logger.warning("OCR failed for a page (timeout or tesseract error): %s", exc)
        raise


# A page the default layout pass read as EMPTY is read again as one block of text (--psm 6), and
# that second reading is kept only when it holds at least this many words of three or more letters.
#
# Why: Tesseract's default page segmentation (--psm 3) finds no text blocks at all on some grey,
# speckled form scans and returns nothing, while --psm 6 reads the same page. Reviewer feedback
# 2026-10-05: a handwritten intake questionnaire was "refused outright" - eight pages read as empty,
# so summarize_row raised EmptyExtractionError and no model, Gemini or ours, ever saw the pages.
#
# Measured on the test box 2026-10-05, every page stored with empty text (13 pages, 5 records):
# the eight questionnaire pages gave 24-89 words, two pages of other records 12 and 49, and the
# genuinely blank ones 0 or 1-5 stray tokens. The floor keeps those last ones blank, which preserves
# the rule that a page read cleanly with no words stays silent rather than reaching a model.
#
# Only a page that read EMPTY is retried, so every page that produces text today is unchanged -
# the same reason the base-DPI path omits --dpi (see _ocr_image).
_FALLBACK_MIN_WORDS = 5
_FALLBACK_WORD = re.compile(r"[A-Za-z]{3,}")


def _single_block_fallback(image, kwargs: _TesseractArgs) -> str:
    """Re-read an empty page as one block of text; "" unless it finds enough real words."""
    config = " ".join(part for part in (kwargs.get("config", ""), "--psm 6") if part)
    text = pytesseract.image_to_string(image, timeout=kwargs["timeout"], config=config)
    if len(_FALLBACK_WORD.findall(text)) < _FALLBACK_MIN_WORDS:
        return ""
    logger.info("OCR layout pass found no text; single-block pass read %d chars", len(text))
    return text


# A page both passes above read as EMPTY is read once more in BLACK AND WHITE, as one block, and
# kept only when it reads as text that Tesseract itself is fairly sure of.
#
# Why: a page photographed with a phone - grey paper, soft light, the form a little askew - reads
# as nothing to Tesseract in colour, layout or single-block. A reviewer, 2026-12-15 (both models): a
# work status report from such a photo was refused with "No readable text was found" before any
# model saw it, twice. Measured read-only on the live box the next day:
#
# * that page read 0 words in colour, 0 as one block and 0 at a stretched contrast; stretched and
#   then cut at a FIXED grey level (`_BLACK_AND_WHITE_CUT`) it read 132. A cut chosen per page
#   (Otsu's method) read 0 on it: its pale photo splits the page between paper and shadow, not
#   ink. So the cut is fixed.
# * on the box's other pages stored with no text, the same pass also turns dark scans and shadows
#   into junk that still looks like words (`summary_checks.page_hard_to_read` passed 21 such pages
#   of 110 read). Tesseract's own confidence tells them apart: every read whose words are mostly
#   real words scored 45 or more (the reported page 49), the junk 41 or less but one five-word page
#   (46). So a read is kept only at a mean word confidence of `_BW_MIN_CONFIDENCE` or more: 89
#   pages stored blank today would read, 0 real ones are refused, and a dark photograph that reads
#   as junk (one more refused summary, confidence 27) stays blank, as it is today.
# * typed pages the colour pass reads score 69-94 in black and white, so the floor never sits near
#   ordinary text.
_CONTRAST_CUTOFF = 2
_BLACK_AND_WHITE_CUT = 150
_BW_MIN_CONFIDENCE = 45


def black_and_white(image):
    """``image`` with its contrast stretched and cut into black ink on white paper."""
    gray = ImageOps.autocontrast(image.convert("L"), cutoff=_CONTRAST_CUTOFF)
    # A lookup table, one entry per grey level: up to the cut is ink, above it paper.
    return gray.point([0] * (_BLACK_AND_WHITE_CUT + 1) + [255] * (255 - _BLACK_AND_WHITE_CUT))


def _word_confidence(image, kwargs: _TesseractArgs, config: str) -> float:
    """Tesseract's mean confidence (0-100) over the words of three or more letters it reads. Its
    layout entries (page, block, line: confidence -1) carry no text, so they are never counted."""
    data = pytesseract.image_to_data(
        image, timeout=kwargs["timeout"], config=config, output_type=pytesseract.Output.DICT
    )
    scores = [
        float(score)
        for word, score in zip(data["text"], data["conf"], strict=True)
        if _FALLBACK_WORD.search(word or "")
    ]
    return sum(scores) / len(scores) if scores else 0.0


def _black_and_white_fallback(image, kwargs: _TesseractArgs) -> str:
    """Re-read an empty page in black and white, as one block; "" unless it reads as text and
    Tesseract is sure enough of its words."""
    config = " ".join(part for part in (kwargs.get("config", ""), "--psm 6") if part)
    page = black_and_white(image)
    text = pytesseract.image_to_string(page, timeout=kwargs["timeout"], config=config)
    if len(_FALLBACK_WORD.findall(text)) < _FALLBACK_MIN_WORDS or page_hard_to_read(text):
        return ""
    confidence = _word_confidence(page, kwargs, config)
    if confidence < _BW_MIN_CONFIDENCE:
        logger.info(
            "OCR black-and-white pass unsure (confidence %.0f); page left blank", confidence
        )
        return ""
    logger.info(
        "OCR found no text in colour; black-and-white pass read %d chars (confidence %.0f)",
        len(text),
        confidence,
    )
    return text


@lru_cache(maxsize=64)
def _page_sizes_pt(pdf_path) -> tuple[tuple[float, float], ...]:
    """Width and height of every page's media box (what Poppler renders) in points, cached per file.

    One parse per document rather than per page: an upload is immutable, and a fresh PdfReader on a
    335-page file costs enough that doing it per page would add tens of seconds to a full population.
    An unreadable box is not fatal - callers keep the DPI they would have used.
    """
    try:
        reader = PdfReader(pdf_path)
        return tuple((float(p.mediabox.width), float(p.mediabox.height)) for p in reader.pages)
    except Exception as exc:
        logger.warning("could not read page sizes, keeping the requested DPI: %s", exc)
        return ()


@lru_cache(maxsize=64)
def _page_long_edges_pt(pdf_path) -> tuple[float, ...]:
    """Long edge of every page in points, cached per file (see `_page_sizes_pt`)."""
    return tuple(max(width, height) for width, height in _page_sizes_pt(pdf_path))


# --- the largest page a render may make -----------------------------------------------------------
#
# A PDF declares the size of each page, and every render here multiplies that size by a dpi. A page
# declared absurdly large renders absurdly large: a scan whose file says its sheet is 154 x 200
# inches comes out of the 200 dpi OCR render at 30,800 x 40,000 px, 1,232 megapixels - 3.7 GB at
# three bytes a pixel, held again by every program the page passes through (Poppler's bitmap, the
# image pdf2image decodes, the file Tesseract is handed and Tesseract's own copy). On 2026-11-13
# such a record ran the live box's 15 GB out of memory twice, reading the upload and then on
# Identify; the kernel killed both, and the reviewer's record froze. And it read nothing for it:
# Tesseract's page coordinates are 16-bit, so it cannot read an image over 32,767 px on a side.
#
# So one page's render is held to MAX_RENDER_MEGAPIXELS, and to a side Tesseract can read. The dpi
# is lowered only as far as that needs - never raised - and a lowered dpi is declared to Tesseract
# like any render below the base (`_ocr_image`).
#
# The ceiling sits far above any real page. Measured read-only on the live box 2026-11-16, the
# declared size of every page of every record (787 records, 137,235 pages), rendered at 200 dpi:
#
#   up to 25 Mpx    135,032 pages   letter, legal, ledger, ordinary scans
#   25 - 75 Mpx       2,113 pages
#   75 - 150 Mpx         57 pages
#   over 150 Mpx         33 pages   one of 152 Mpx (now rendered at 198 dpi instead of 200); the
#                                   other 32 in the two records whose pages reach 1,232 Mpx
#
# The measurement on `ocr_max_long_edge_px` in config showed that capping real large pages costs
# words. This does not cap them: every page up to 48 inches on its long side - the size that
# measurement was about - renders exactly as before (48 x 48 inches is 92 Mpx), and the pages it
# does lower are pages that read nothing and took the box down.
MAX_RENDER_MEGAPIXELS = 150
# Tesseract refuses an image over 32,767 px on a side; a little margin below it.
MAX_RENDER_SIDE_PX = 32_000

# Pages above this many megapixels are rendered and read ONE AT A TIME in a process. The OCR pass
# reads PAGE_TEXT_WORKERS pages at once (six on the live box), and six pages at the ceiling would
# hold about 10 GB between them. Below the line, nothing waits: on the live box only 90 pages in 8
# records (the two lowest rows of the table above) lie above it.
LARGE_RENDER_MEGAPIXELS = 75
# Re-entrant, so a reader that holds it may call another that takes it.
_LARGE_RENDER_LOCK = threading.RLock()


def _ceiling_dpi(size_pt: tuple[float, float], dpi: int, max_megapixels: float) -> int:
    """``dpi``, lowered as far as a page of ``size_pt`` needs to render within ``max_megapixels``
    and `MAX_RENDER_SIDE_PX`. Never raised."""
    width, height = size_pt
    if width <= 0 or height <= 0:
        return dpi
    by_area = 72 * math.sqrt(max_megapixels * 1_000_000 / (width * height))
    by_side = 72 * MAX_RENDER_SIDE_PX / max(width, height)
    return max(1, min(int(dpi), int(by_area), int(by_side)))


def _sizes_in(pdf_path, first_page=None, last_page=None) -> tuple[tuple[float, float], ...]:
    """The declared sizes of pages first_page..last_page; every page when no page is given; ()
    when they cannot be read or the pages are out of range."""
    sizes = _page_sizes_pt(pdf_path)
    if first_page is None:
        return sizes
    last = first_page if last_page is None else last_page
    if first_page < 1 or last > len(sizes):
        return ()
    return sizes[first_page - 1 : last]


def render_dpi(
    pdf_path, dpi, first_page=None, last_page=None, max_megapixels=MAX_RENDER_MEGAPIXELS
) -> int:
    """The dpi to render pages first_page..last_page at (every page when none is given): ``dpi``,
    lowered only for a page whose declared size would render past the ceilings above. An ordinary
    page renders exactly as asked, and a page whose size cannot be read keeps ``dpi``."""
    sizes = _sizes_in(pdf_path, first_page, last_page)
    return min((_ceiling_dpi(size, int(dpi), max_megapixels) for size in sizes), default=int(dpi))


def _render_megapixels(pdf_path, page, dpi) -> float:
    """How large page ``page`` renders at ``dpi``; 0 when its size cannot be read."""
    sizes = _sizes_in(pdf_path, page, page)
    if not sizes:
        return 0.0
    width, height = sizes[0]
    return width * height * (dpi / 72) ** 2 / 1_000_000


@contextmanager
def one_large_page_at_a_time(pdf_path, page, dpi=None) -> Iterator[None]:
    """Hold `_LARGE_RENDER_LOCK` while page ``page`` is rendered and read, when it renders above
    `LARGE_RENDER_MEGAPIXELS`; otherwise take nothing. ``dpi`` is what the caller asks
    `_rasterize` for (None = the OCR default), so the size is the one the render will make."""
    asked = _dpi_for_page(pdf_path, page) if dpi is None else dpi
    megapixels = _render_megapixels(pdf_path, page, render_dpi(pdf_path, asked, page, page))
    if megapixels <= LARGE_RENDER_MEGAPIXELS:
        yield
        return
    with _LARGE_RENDER_LOCK:
        logger.info("page %s renders at %.0f Mpx: read one such page at a time", page, megapixels)
        yield


def _dpi_for_page(pdf_path, page) -> int:
    """DPI for one page: the base, optionally lowered to keep the render within ocr_max_long_edge_px.

    CAP-ONLY - the DPI is never raised, so an ordinary page renders exactly as it always did.

    The cap is DISABLED by default (ocr_max_long_edge_px = 0) on measurement, not on principle. Capping
    a 2700pt page to 3500px made OCR 4.2x faster and lost 6.0% of its characters; see the note on the
    setting for why a higher cap did not recover them, and what would have to be measured to enable it.
    """
    settings = get_settings()
    base = int(settings.ocr_base_dpi)
    cap = int(settings.ocr_max_long_edge_px)
    if cap <= 0 or page is None:
        return base  # capping off, or a whole-document call where one DPI serves every page
    edges = _page_long_edges_pt(pdf_path)
    if not edges or page < 1 or page > len(edges) or edges[page - 1] <= 0:
        return base
    return max(1, min(base, int(cap * 72 / edges[page - 1])))


def _rasterize(pdf_path, **kwargs):
    """Rasterize pages, separating a missing Poppler from a PDF that cannot be opened.

    Picks the DPI when the caller did not (see ``_dpi_for_page``) and records it on every image, so
    ``_ocr_image`` can declare the same value to Tesseract without any call site threading it through.

    A caller's DPI, chosen or passed, is then held to the render ceiling (`render_dpi`): a page
    declared absurdly large renders smaller, every other page exactly as asked.
    """
    first, last = kwargs.get("first_page"), kwargs.get("last_page")
    kwargs.setdefault("dpi", _dpi_for_page(pdf_path, first))
    kwargs["dpi"] = dpi = render_dpi(pdf_path, kwargs["dpi"], first, last)
    try:
        images = convert_from_path(pdf_path, **kwargs)
    except PDFInfoNotInstalledError as exc:
        # The binary really is absent: a server problem, identical on every document.
        raise OcrUnavailableError(f"Poppler (pdf2image) unavailable: {exc}") from exc
    except PDFPageCountError as exc:
        # NOT a config problem, though it was reported as one until #201. `pdfinfo` raises this
        # whenever it cannot read a page count - a corrupt or encrypted upload, a truncated file, a
        # deleted path, an unmounted volume - all of which happen on a perfectly healthy install.
        # Labelling it "Poppler unavailable" sends the operator to check a binary that is fine.
        raise PdfUnreadableError(f"cannot read the PDF ({pdf_path}): {exc}") from exc
    # A page Poppler drew pure white is drawn again with MuPDF (`page_render`): Poppler gives up on
    # some malformed pages without raising, and the OCR then stored them as read with no text.
    images = redraw_blank_pages(pdf_path, images, first or 1, dpi)
    for image in images:
        image.info["dpi"] = (dpi, dpi)
    return images


def extract_text_from_image(image) -> str:
    """OCR one already-rasterized page image (PIL)."""
    return _ocr_image(image)


FRONT_MATTER_MARKER = "Front matter (before transcript page 1, no page number):"


def page_marker(page_number: int, page_label_offset: int = 0) -> str:
    """The ``Page <n>:`` line that opens a marked page, or the front-matter line (#259).

    A deposition is labelled with the transcript's OWN printed numbers (``page_label_offset``, from
    `deposition_pages.transcript_page_offset`), and `_deposition_pages_block` tells the model those
    markers ARE the printed numbers and to cite them exactly. A page that comes BEFORE the
    transcript's page 1 - a cover, caption or appearance page - has no printed number, and the offset
    derivation already skips such pages for exactly that reason. Shifting it anyway labelled it
    ``Page 0:`` (or below), a number that does not exist in the transcript, under an instruction to
    cite it. So a label at or below zero becomes a marker that says what the page is instead.

    Record pages start at 1, so with no offset this never fires: every non-deposition caller gets the
    marker it always got.
    """
    label = page_number + page_label_offset
    return f"Page {label}:" if label > 0 else FRONT_MATTER_MARKER


def _ocr_page_images(images, page_number: int, page_label_offset: int, mark_pages: bool) -> str:
    """OCR every image rasterized from one record page, concatenated.

    The ``except`` ORDER here is load-bearing and must not be reordered: ``PdfUnreadableError``
    subclasses ``OcrUnavailableError`` (app/errors.py), so the fail-fast arm has to come first.
    Swapping them would turn a configuration failure into a silently skipped page, which is the
    exact outcome the fail-fast arm exists to prevent. The ``raise`` propagates out of this helper
    to the same caller it reached before the extraction.
    """
    text = ""
    for page_image in images:
        try:
            page_text = _ocr_image(page_image)
        except OcrUnavailableError:
            raise  # Tesseract missing: fail fast
        except Exception as exc:
            logger.warning("OCR skipped page %s: %s", page_number, exc)  # timeout/bad page
            continue
        # Same marker shape as extract_text_from_all_pages, so both extractors read alike.
        marker = page_marker(page_number, page_label_offset)
        text += f"{marker}\n{page_text}\n" if mark_pages else page_text
    return text


def extract_text_from_selected_pages(
    pdf_path, selected_pages, *, mark_pages: bool = False, page_label_offset: int = 0
) -> str:
    """OCR ``selected_pages`` into one string.

    ``mark_pages`` prefixes each page with ``Page <n>:``. Depositions need it: they are summarized in
    page groups, and a model handed concatenated text cannot see where a page ends. Off by default,
    because those markers would otherwise reach every category's model input, and because the
    duplicate check feeds this text into similarity scoring where a shared ``Page 1: Page 2: ...``
    vocabulary would make unrelated documents look alike.

    ``page_label_offset`` is ADDED to the record page number in the marker, so a deposition can be
    labelled with the transcript's OWN printed page numbers instead of positions in our scanned file
    (see services/deposition_pages). Default 0 keeps the marker at the absolute record page, which is
    what every existing caller expects. The offset is applied ONLY to the label - `selected_pages`,
    the rasterizing and the log lines all stay on real record pages, so a skipped page is still
    reported by the number that identifies it in the file.
    """
    extracted_text = ""
    for page_number in sorted(set(selected_pages)):
        with one_large_page_at_a_time(pdf_path, page_number):
            try:
                images = _rasterize(pdf_path, first_page=page_number, last_page=page_number)
            except OcrUnavailableError:
                raise  # config failure: fail fast rather than silently return partial/empty text
            except Exception as exc:
                logger.warning("could not rasterize page %s: %s", page_number, exc)  # skip it
                continue
            extracted_text += _ocr_page_images(images, page_number, page_label_offset, mark_pages)
    return extracted_text


def _read_page(pdf_path, page_number: int) -> str:
    """Rasterize and OCR one record page, as one page."""
    with one_large_page_at_a_time(pdf_path, page_number):
        images = _rasterize(pdf_path, first_page=page_number, last_page=page_number)
        return "".join(_ocr_image(image) for image in images)


def _ocr_page_with_retries(pdf_path, page_number: int, retries: int, read=_read_page):
    """OCR one page, retrying only ERRORS. Returns ``(text, failure)``; exactly one is None.

    ``OcrUnavailableError`` is re-raised rather than retried and rather than reported as a failure:
    it means Tesseract or Poppler is missing, so no number of attempts can succeed and every other
    page would fail identically. Note ``PdfUnreadableError`` subclasses it, so this arm catches
    both - it must stay ahead of the general handler below it.

    A blank page is NOT a failure here. It returns ("", None), and the caller decides whether an
    empty read means blank; only errors are retried, because a film or separator sheet is
    legitimately textless and retrying it just costs time.

    ``read`` is what one attempt does. A condensed deposition reads a sheet as its four transcript
    pages (`_read_sheet`), and passes that here so both readers share one retry rule.
    """
    page_text, failed = None, None
    for _ in range(max(1, retries + 1)):
        try:
            page_text = read(pdf_path, page_number)
            failed = None
            break
        except OcrUnavailableError:
            raise  # config failure (no Tesseract/Poppler): fail fast, never retry
        except Exception as exc:
            failed = exc
    return page_text, failed


def extract_pages_with_report(
    pdf_path,
    selected_pages,
    *,
    retries: int = 1,
    mark_pages: bool = False,
    page_label_offset: int = 0,
):
    """OCR ``selected_pages``, retrying pages that ERRORED, and report what each page did.

    Returns ``(text, report)`` where report is ``{"pages", "errored", "blank"}``. All three are
    LISTS of page numbers: ``pages`` is what was attempted, ``errored`` those whose rasterize/OCR
    raised on every attempt, ``blank`` those that read cleanly but carried no text.

    ``pages`` was a COUNT here and a LIST in `page_text.get_row_text_with_report`, whose docstring
    asserted the two contracts matched "exactly" (#210). Nothing read the field, so nothing was
    broken - but a docstring that states the false thing is worse than one that says nothing: the
    next caller writes `for page in report["pages"]` and gets a silent iteration over an integer or
    a TypeError depending on which of the two functions they happened to call. A list is the right
    shape of the two, because it is the shape of its siblings and `len()` recovers the count.

    The distinction is the whole point. ``extract_text_from_selected_pages`` collapses both into a
    silent skip, so a row that produced no text is indistinguishable from a row nobody tried to read
    - which is how a dedup run that could not read a fifth of a document presented as a clean one.
    An errored page may be a transient Tesseract timeout worth one more attempt; a film,
    photograph or separator sheet is legitimately textless and no number of retries will yield
    words, so only the errors are retried.

    ``mark_pages`` / ``page_label_offset`` mean exactly what they mean on
    ``extract_text_from_selected_pages``, and exist here so a caller that needs the report does not
    have to give up page markers to get it - summarize reads depositions through this path, and a
    transcript model handed concatenated text cannot see where a page ends. The ``blank`` test reads
    the RAW page text, never the marked string: a marker is text, so testing after prefixing would
    report every page as non-blank and quietly empty that list.
    """
    pages = sorted(set(selected_pages))
    text, errored, blank = "", [], []
    for page_number in pages:
        page_text, failed = _ocr_page_with_retries(pdf_path, page_number, retries)
        if failed is not None:
            logger.warning(
                "OCR gave up on page %s after %d attempt(s): %s", page_number, retries + 1, failed
            )
            errored.append(page_number)
            continue
        if not (page_text or "").strip():
            blank.append(page_number)
        if mark_pages:
            text += f"{page_marker(page_number, page_label_offset)}\n{page_text or ''}\n"
        else:
            text += page_text or ""
    return text, {"pages": pages, "errored": errored, "blank": blank}


# --- condensed deposition transcripts -------------------------------------------------------------
#
# A CONDENSED transcript (the "Min-U-Script" layout and its imitators) prints FOUR transcript pages
# on one scanned sheet, in a 2x2 grid read down the left column and then down the right: top-left N,
# bottom-left N+1, top-right N+2, bottom-right N+3. Each quarter carries its own "Page N" label,
# except the transcript's first page, which is its cover.
#
# Read as one page, a condensed sheet loses both things the deposition summary depends on.
# Tesseract's layout pass takes the grid's four blocks row by row, so the text comes back in the
# order 1, 3, 2, 4 with nothing between the pages, and the whole sheet gets ONE "Page N:" marker.
# Measured 2026-10-08 on the record a reviewer reported (eleven sheets holding forty transcript
# pages): that order on every sheet, so the model was handed eleven "pages" and asked to group them
# in tens. Worse, the printed-number read (`deposition_pages.transcript_page_offset`) expects one
# printed number per scanned page, finds four, and on that record its reply was cut off every time,
# so the deposition was never summarized at all.
#
# Each quarter read on its own gives the transcript page back. Same record, same 200 dpi render:
# all forty page labels read correctly, the cover being the one quarter with no label, and the
# text kept the same word recall as the whole-sheet read (0.90-0.96 against the sheet's own text
# layer). The cost is the quarter reads themselves, about four seconds a sheet, paid only by a
# sheet that IS condensed: an ordinary transcript page has no grid and is read exactly as before.

# A grid line is a row (or column) at least this dark - the share of its pixels darker than mid
# grey - in BOTH halves of the sheet. Measured at the 200 dpi OCR render on all eleven sheets of
# the record above: the grid's own lines read 0.84-0.88, and nothing else on any sheet (testimony,
# the reporter's signature lines, a cover sheet's single rule) reached 0.45. "Both halves" is what
# keeps a line drawn across one quarter, a signature line, from passing for the grid.
_GRID_LINE_DARKNESS = 0.6
# The grid's middle lines are looked for in the middle of the sheet only, where they always sit.
_GRID_MIDDLE_BAND = (0.35, 0.65)
# The frame above and below the grid is the nearest full line at least this far from the middle
# one. Cropping to it keeps the running header and the reporter's footer out of the quarters.
_GRID_FRAME_GAP = 0.25
# A line holding ONLY a page label, anchored at both ends: "page 12" inside testimony is content,
# not a label. Looked for anywhere in the quarter, because Tesseract does not put the label first
# (it came back as anything from the 1st to the 17th line on the measured sheets).
_QUARTER_LABEL = re.compile(r"^\W*Page\s+(\d{1,4})\W*$", re.MULTILINE)
# Where each quarter - top-left, bottom-left, top-right, bottom-right - falls in reading order, for
# the two orders a condensed transcript can use. Down-then-across is what the measured record
# printed; across-then-down is accepted too. A sheet that fits neither is read as one page.
_QUARTER_ORDERS = ((0, 1, 2, 3), (0, 2, 1, 3))
# At least this many quarters must agree on the sheet's numbering - the same evidence rule as
# `deposition_pages._MIN_AGREEING`, for the same reason: one label alone could be a misread.
_MIN_AGREEING_QUARTERS = 2

UNNUMBERED_MARKER = "Unnumbered page (not a transcript page, no page number):"


class TranscriptNumbers(NamedTuple):
    """What `extract_condensed_transcript` found about the transcript's own page numbers."""

    # At least one sheet was read as four transcript pages, so the markers carry printed numbers.
    condensed: bool
    # The printed numbers of the transcript pages that could not be read, for a notice in the same
    # numbering as the summary. None when a failure cannot be stated that way: a whole sheet that
    # could not be read has no known numbers, and no condensed sheet means there are none at all.
    unreadable: list[int] | None


def _middle_line(profile) -> int | None:
    """The index of the grid line nearest the middle of a darkness ``profile``, or None."""
    size = len(profile)
    low, high = int(_GRID_MIDDLE_BAND[0] * size), int(_GRID_MIDDLE_BAND[1] * size)
    hits = np.flatnonzero(profile[low:high] >= _GRID_LINE_DARKNESS) + low
    if not hits.size:
        return None
    return int(hits[np.argmin(np.abs(hits - size / 2))])


def _grid_cuts(image) -> tuple[int, int, int, int] | None:
    """Where a condensed sheet's grid divides it: ``(x, y, top, bottom)``, or None.

    ``x`` and ``y`` are the middle lines; ``top`` and ``bottom`` the frame above and below the grid,
    or the sheet's edge when there is none. Fail-safe: anything that cannot be measured is "no grid",
    which reads the sheet as one page, exactly as before.
    """
    try:
        dark = np.asarray(image.convert("L")) < 128
    except Exception:
        return None
    if dark.ndim != 2 or min(dark.shape) < 50:
        return None
    height, width = dark.shape
    rows = np.minimum(dark[:, : width // 2].mean(axis=1), dark[:, width // 2 :].mean(axis=1))
    cols = np.minimum(dark[: height // 2, :].mean(axis=0), dark[height // 2 :, :].mean(axis=0))
    y, x = _middle_line(rows), _middle_line(cols)
    if x is None or y is None:
        return None
    gap = int(_GRID_FRAME_GAP * height)
    above = np.flatnonzero(rows[: max(0, y - gap)] >= _GRID_LINE_DARKNESS)
    below = np.flatnonzero(rows[y + gap :] >= _GRID_LINE_DARKNESS)
    top = int(above[-1]) if above.size else 0
    bottom = int(below[0]) + y + gap if below.size else height
    return x, y, top, bottom


def _quarter_label(text) -> int | None:
    """The page number a quarter's label prints, or None when it shows none or more than one."""
    labels = {int(found) for found in _QUARTER_LABEL.findall(text or "")}
    return labels.pop() if len(labels) == 1 else None


def _sheet_numbering(labels) -> list[int] | None:
    """The transcript page number of each quarter, from the labels that could be read, or None.

    ``labels`` is per quarter in the fixed order top-left, bottom-left, top-right, bottom-right. Each
    readable label implies where the sheet's numbering starts, under each reading order. The order
    with the MOST labels agreeing wins, and at least `_MIN_AGREEING_QUARTERS` must agree. Refused,
    which reads the sheet as one page: a tie between two starts within an order, and a tie between
    the orders themselves - which is what reading only the two corners gives, since top-left and
    bottom-right are N and N+3 either way and say nothing about the other two.

    "Most" rather than "any": a fully labelled down-then-across sheet (21, 22, 23, 24) also fits
    across-then-down at two quarters (21 and 24), and a rule accepting any fitting order refused it
    as ambiguous. That would have refused nine of the ten numbered sheets on the measured record.
    """
    best, best_agreeing, tied = None, 0, False
    for order in _QUARTER_ORDERS:
        starts = Counter(
            label - position
            for label, position in zip(labels, order, strict=True)
            if label is not None
        )
        ranked = starts.most_common()
        if not ranked:
            continue
        start, agreeing = ranked[0]
        split = len(ranked) > 1 and ranked[1][1] == agreeing
        if agreeing < _MIN_AGREEING_QUARTERS or split or start < 1:
            continue
        if agreeing > best_agreeing:
            best, best_agreeing, tied = [start + position for position in order], agreeing, False
        elif agreeing == best_agreeing:
            tied = True
    return None if tied else best


def _ocr_quarter(image, retries: int) -> str | None:
    """OCR one quarter, retrying errors the way `_ocr_page_with_retries` does; None when it failed."""
    for _ in range(max(1, retries + 1)):
        try:
            return _ocr_image(image)
        except OcrUnavailableError:
            raise
        except Exception as exc:
            logger.warning("OCR failed for a quarter of a condensed transcript sheet: %s", exc)
    return None


def _condensed_quarters(image, retries: int = 1) -> list[tuple[int, str | None]] | None:
    """``[(printed page number, text)]`` for a condensed sheet, in page order, or None.

    None means "read this sheet as one page": it shows no grid, or its quarters' labels do not
    establish a numbering. ``text`` is None for a quarter whose OCR failed. A quarter with no label
    and no words is left out - the empty end of a sheet where the transcript stopped mid-grid.
    """
    cuts = _grid_cuts(image)
    if cuts is None:
        return None
    x, y, top, bottom = cuts
    width = image.size[0]
    boxes = ((0, top, x, y), (0, y, x, bottom), (x, top, width, y), (x, y, width, bottom))
    texts = [_ocr_quarter(image.crop(box), retries) for box in boxes]
    labels = [_quarter_label(text) for text in texts]
    numbers = _sheet_numbering(labels)
    if numbers is None:
        return None
    pages = []
    for number, label, text in sorted(
        zip(numbers, labels, texts, strict=True), key=lambda page: page[0]
    ):
        if text is None:
            pages.append((number, None))
        elif label is not None or text.strip():
            # The label line is dropped: the marker above the page already carries its number.
            pages.append((number, _QUARTER_LABEL.sub("", text)))
    return pages


def _read_sheet(pdf_path, page_number: int):
    """One deposition sheet: its transcript pages when it is condensed, else its text as one page."""
    with one_large_page_at_a_time(pdf_path, page_number):
        images = _rasterize(pdf_path, first_page=page_number, last_page=page_number)
        if len(images) == 1:
            quarters = _condensed_quarters(images[0])
            if quarters is not None:
                return quarters
        return "".join(_ocr_image(image) for image in images)


def has_condensed_sheets(pdf_path, start, end, max_sheets: int = 6) -> bool:
    """Whether a deposition row's first sheets are printed condensed, four pages to a sheet.

    Looks for the grid only, with no OCR, on the same pages and the same bound as the printed-number
    read it stands in front of (`deposition_pages._MAX_PAGES`). A condensed row skips that read: it
    expects one printed number per scanned page, and a condensed sheet prints four.

    Fail-safe: any error is False, which keeps the row on the path it always took. A missing Poppler
    is not swallowed for long - the row's own extraction raises it a moment later.
    """
    try:
        first, last = int(start), min(int(end), int(start) + max_sheets - 1)
        for page_number in range(first, last + 1):
            with one_large_page_at_a_time(pdf_path, page_number):
                images = _rasterize(pdf_path, first_page=page_number, last_page=page_number)
                if any(_grid_cuts(image) is not None for image in images):
                    return True
    except Exception as exc:
        logger.info("condensed-transcript check skipped: %s", exc)
    return False


def extract_condensed_transcript(pdf_path, selected_pages, *, retries: int = 1):
    """`extract_pages_with_report(mark_pages=True)` for a deposition that may be printed condensed.

    Returns ``(text, report, numbers)``. ``report`` has exactly the keys and meaning of
    `extract_pages_with_report`'s, in RECORD pages, and a sheet counts as errored when it, or any of
    its quarters, could not be read. ``numbers`` is a `TranscriptNumbers`.

    A condensed sheet contributes one ``Page N:`` marker per transcript page, N the number printed on
    it. Any other sheet in the row has no transcript page number of its own, so it is marked as front
    matter before the first condensed sheet and as `UNNUMBERED_MARKER` after it - never with a record
    page number, which would read as a transcript page and send a reviewer to the wrong one.

    When no sheet turns out to be condensed the text is exactly what
    ``extract_pages_with_report(mark_pages=True)`` returns with no offset: record-page markers, which
    the caller must then tell the model not to cite.
    """
    pages = sorted(set(selected_pages))
    sheets, errored, blank, unreadable = [], [], [], []
    for page_number in pages:
        sheet, failed = _ocr_page_with_retries(pdf_path, page_number, retries, read=_read_sheet)
        if failed is not None:
            logger.warning(
                "OCR gave up on page %s after %d attempt(s): %s", page_number, retries + 1, failed
            )
            errored.append(page_number)
            continue
        if isinstance(sheet, list):
            lost = [number for number, text in sheet if text is None]
            if lost:
                errored.append(page_number)
                unreadable.extend(lost)
        elif not (sheet or "").strip():
            blank.append(page_number)
        sheets.append((page_number, sheet))

    condensed = any(isinstance(sheet, list) for _, sheet in sheets)
    # A sheet that failed whole has no known transcript numbers, so the notice cannot be stated in
    # them; a sheet that lost only some quarters can. Read sheets are the ones in `sheets`.
    read = {page_number for page_number, _ in sheets}
    statable = condensed and all(page_number in read for page_number in errored)
    numbers = TranscriptNumbers(condensed, sorted(unreadable) if statable else None)
    report = {"pages": pages, "errored": errored, "blank": blank}
    return _marked_transcript(sheets, condensed), report, numbers


def _marked_transcript(sheets, condensed: bool) -> str:
    """The marked text for `extract_condensed_transcript`'s ``(record page, sheet)`` pairs."""
    text, seen_condensed = "", False
    for page_number, sheet in sheets:
        if isinstance(sheet, list):  # `_read_sheet` split it into its pages
            seen_condensed = True
            text += "".join(f"Page {n}:\n{page}\n" for n, page in sheet if page is not None)
            continue
        if not condensed:
            marker = page_marker(page_number)
        else:
            marker = UNNUMBERED_MARKER if seen_condensed else FRONT_MATTER_MARKER
        text += f"{marker}\n{sheet or ''}\n"
    return text


def extract_text_from_all_pages(pdf_path) -> str:
    extracted_text = ""
    try:
        images = _rasterize(pdf_path)
    except OcrUnavailableError:
        raise
    except Exception as exc:
        logger.warning("could not rasterize PDF: %s", exc)
        return extracted_text
    for page_number, page_image in enumerate(images, start=1):
        try:
            text = _ocr_image(page_image)
        except OcrUnavailableError:
            raise  # Tesseract missing: fail fast
        except Exception as exc:
            logger.warning("OCR skipped page %s: %s", page_number, exc)  # timeout/bad page
            text = ""
        extracted_text += f"Page {page_number}:\n{text}\n"
    return extracted_text
