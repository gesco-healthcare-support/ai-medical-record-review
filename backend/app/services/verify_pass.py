"""Boundary verification merge pass: computed suspicion + a two-page check per suspect (ported).

Suspicion is COMPUTED from the rows (the model's self-reported confidence was measured useless);
each suspect boundary gets one cheap two-image "does a new document start here?" check. By default
a refuted boundary becomes a MERGE SUGGESTION (a wrong auto-merge hides a document, the worst error
class). An unverifiable suspect KEEPS its boundary.
"""

import io
import logging
from concurrent.futures import ThreadPoolExecutor

from pdf2image import convert_from_path

from app.config import get_settings
from app.services.llm import ImagePart, Part, TextPart, provider_for_stage
from app.services.ocr import extract_text_from_image, render_dpi
from app.services.page_render import redraw_blank_pages
from app.services.pools import PoolTimeout, drain_pool
from app.worker.failures import JobCancelled

logger = logging.getLogger(__name__)

_VERIFY_SYSTEM = (
    "You review the segmentation of a scanned workers' compensation medical record. "
    "Given two adjacent segments with their metadata and page images, decide whether "
    "the second segment is part of the first document or a separate document."
)

# Rows this short next to another boundary are the measured scatter signature; these
# (plus same-category+date pairs) keep priority when the suspect net hits its cap.
SHORT_ROW_PAGES = 2
# How many of the suspect fragment's own pages to show (fragments are 1-2 pages by selection).
FRAGMENT_PAGE_CAP = 2
# Boundary-page OCR excerpts are clipped so the prompt stays small.
BOUNDARY_TEXT_CHARS = 1200


# The largest image a verify page is rendered to: the page size of the OCR's render ceiling
# (`ocr.MAX_RENDER_MEGAPIXELS` at 200 dpi) at this pass's 120 dpi. So the same pages are held here
# as there - only a page declared absurdly large; every real page renders exactly as before.
_MAX_IMAGE_MEGAPIXELS = 54


def _page_image(pdf_path, page, dpi=120):
    """Rasterize one page ONCE; the caller reuses it for both PNG evidence and OCR."""
    dpi = render_dpi(pdf_path, dpi, page, page, max_megapixels=_MAX_IMAGE_MEGAPIXELS)
    drawn = convert_from_path(pdf_path, first_page=page, last_page=page, dpi=dpi)
    # A page Poppler drew pure white is drawn again with MuPDF (see `page_render`).
    return redraw_blank_pages(pdf_path, drawn, page, dpi)[0]


def _png_bytes(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _boundary_text(a_last_image, b_first_image):
    """OCR the two boundary pages into a prompt block, or "" when OCR yields nothing.

    Text is enrichment, not a gate: any OCR failure degrades to the image-only oracle.
    """
    try:
        a_tail = extract_text_from_image(a_last_image).strip()[-BOUNDARY_TEXT_CHARS:]
        b_head = extract_text_from_image(b_first_image).strip()[:BOUNDARY_TEXT_CHARS]
    except Exception as exc:
        logger.warning("verify boundary OCR failed, continuing image-only: %s", exc)
        return ""
    if not a_tail and not b_head:
        return ""
    return (
        "\n\nOCR text from the boundary pages (may contain recognition errors).\n"
        "END of document A's last page:\n"
        f"{a_tail or '(no text recognized)'}\n"
        "START of segment B's first page:\n"
        f"{b_head or '(no text recognized)'}\n"
        "A sentence, list, or table cut mid-flow at the end of A and resuming in B, or "
        "pagination such as 'Page 3 of 5' followed by 'Page 4 of 5', is strong "
        "continuation evidence."
    )


def _row_line(name, row):
    return (
        f"{name}: pages {row['start']}-{row['end']}, category {row['category']}, "
        f"date {row['date']}, title: {row.get('title') or '-'}"
    )


def _same_document(pdf_path, prev_row, row):
    """Rich yes/no check: is `row` a continuation of `prev_row`'s document? Any failure resolves
    to False (keep the boundary): merging on missing evidence would hide a document."""
    settings = get_settings()
    fragment_end = min(row["end"], row["start"] + FRAGMENT_PAGE_CAP - 1)
    try:
        a_last = _page_image(pdf_path, prev_row["end"])
        fragment_images = [
            _page_image(pdf_path, page) for page in range(row["start"], fragment_end + 1)
        ]
        prompt = (
            _row_line("Document A", prev_row)
            + "\n"
            + _row_line("Segment B", row)
            + "\n\n"
            + "The first image is the LAST page of document A. The following image(s) are "
            f"segment B (pages {row['start']}-{fragment_end}). Segment B may be the "
            "continuation of document A - remaining report pages, attachments, lab tables, "
            "signature/stamp/certification pages, terms or branding pages, or blank "
            "separator pages - OR it may begin a separate document.\n"
            "Answer YES only when the evidence clearly shows continuation: continued "
            "pagination, a sentence or table that flows across the boundary, the same "
            "author and visit continuing, or an attachment the report explicitly "
            "references. Sharing a document type, date, or letterhead is NOT enough - "
            "these records routinely contain same-day batches of separate short "
            "documents. If the evidence is unclear, answer NO."
        )
        if settings.verify_use_text:
            prompt += _boundary_text(a_last, fragment_images[0])
        # IMAGES FIRST, prompt LAST - a deliberate change of order, not a preservation. The prompt
        # refers to the images positionally ("The first image is the LAST page of document A"), and
        # a reader that has already seen them resolves those references against something instead
        # of forward into nothing.
        #
        # CONSEQUENCE, and it must not be quoted past this line: the oracle's measured 57.4%
        # precision / 49.0% recall were taken PROMPT-FIRST. This change invalidates them. Re-measure
        # before citing either number again.
        parts: list[Part] = [ImagePart(data=_png_bytes(a_last), mime_type="image/png")]
        for image in fragment_images:
            parts.append(ImagePart(data=_png_bytes(image), mime_type="image/png"))
        parts.append(TextPart(prompt))
        # BOTH halves resolve through `verify`. A bare `get_provider()` resolves the TRANSPORT
        # through backend_for("summarize") while the model below resolves through
        # backend_for("verify") - so moving only `verify` would send the pod's model name over the
        # Gemini transport, and moving only summarize would do the reverse.
        response = provider_for_stage("verify").generate_choice(
            # Resolved for the backend answering this stage, not read from verify_model - which
            # derives from genai_model, the setting four other stages still read.
            model=settings.model_for_stage("verify"),
            system=_VERIFY_SYSTEM,
            parts=parts,
            # The seam emits Gemini's native enum mode for `choices` - the same `text/x.enum` plus
            # the uppercased {"type": "STRING", "enum": [...]} this hand-rolled - so the constraint
            # is unchanged on Gemini and is finally expressible on every other backend.
            choices=["YES", "NO"],
            temperature=0.0,
            # No max_output_tokens: this call has never had one, and the seam sends the field only
            # when it is set, so omitting it keeps the call uncapped exactly as before.
            stage="verify",
        )
    except JobCancelled:
        # NOT a model failure - the reviewer pressed Stop. The provider raises this out of its own
        # cancellable sleep as a cooperative signal meant to unwind to _run's handler - Gemini via
        # the `generate_with_retry` it wraps, vLLM directly -
        # and JobCancelled subclasses Exception, so the broad catch below swallowed it: the
        # log blamed the model for a deliberate user action, in exactly the place an operator
        # looks to ask whether Vertex was rejecting calls, and this boundary silently went
        # unverified. Same fix as `llm_classify`, which is where the shape was first found.
        raise
    except Exception as exc:
        logger.warning("verify oracle failed at page %s: %s", row["start"], exc)
        return False
    return (response.text or "").strip() == "YES"


def suspect_indices(rows, cap=None, triggered_only=None):
    """Row indices worth one verification call, ascending, at most ``cap`` of them.

    Two nets. The WIDE one (default) makes every adjacent boundary a candidate and lets the measured
    triggers keep priority when the cap bites. The NARROW one checks only the triggered rows.

    The cap was meant to bound the wide net and does not - 200 against roughly 88 boundaries per
    record never binds - so ``triggered_only`` is what actually expresses "the triggered set,
    whatever size it is". Measured on 28 reviewer-corrected records: the wide net scores 57.4%
    precision at 49.0% recall, the narrow one 60.2% at 45.6% from 31% fewer calls.

    THOSE FOUR FIGURES PRE-DATE THE IMAGES-FIRST REORDERING in `_same_document` above and have not
    been re-measured since. What survives is the SHAPE of the trade - the narrow net buys precision
    by giving up recall, on 31% fewer calls - not the levels. Re-measure before quoting any of them
    as current.
    """
    settings = get_settings()
    if cap is None:
        cap = settings.verify_suspect_cap
    if triggered_only is None:
        triggered_only = settings.verify_triggered_only
    triggered, rest = [], []
    for i in range(1, len(rows)):
        row, prev = rows[i], rows[i - 1]
        same_cat_date = (
            row["category"] == prev["category"]
            and row["date"] == prev["date"]
            and row["date"] not in ("", "-")
        )
        short = (row["end"] - row["start"] + 1) <= SHORT_ROW_PAGES
        (triggered if same_cat_date or short else rest).append(i)
    candidates = triggered if triggered_only else triggered + rest
    return sorted(candidates[: max(cap, 0)])


def _same_known_date(prev, row):
    """Do two rows carry the same date, and is it a real one? A shared '-' is no date."""
    date = str(row.get("date") or "").strip()
    return date not in ("", "-") and str(prev.get("date") or "").strip() == date


# A diagnostic study (3) is always its own entry (the senior reviewer, 2026-10-28), and a lab
# result (14) beside another category was rejected as a hint far more often than applied.
_DIAGNOSTIC_CATEGORY = "3"
_LAB_CATEGORY = "14"


def _kept_apart(prev, row):
    """Is this a boundary no merge hint may cross: a diagnostic on either side, or one lab?

    Two labs (14 | 14) stay askable - reviewers split those about evenly.
    """
    categories = (str(prev.get("category") or "").strip(), str(row.get("category") or "").strip())
    return _DIAGNOSTIC_CATEGORY in categories or categories.count(_LAB_CATEGORY) == 1


def _apply_verdicts(rows, same_doc, auto):
    """Turn boundary verdicts into rows: absorb a refuted row when ``auto``, otherwise mark it.

    ``same_doc`` maps a row's ``start`` to the oracle's verdict, and only refuted boundaries appear
    with ``True``. An unverified boundary - one the pool never got to - is simply absent, so it keeps
    its split. That is deliberate: never an auto-merge on missing evidence.

    The survivor is re-read from ``out`` as it grows rather than indexed out of ``rows``, which is
    what makes a run of consecutive refutations collapse into ONE row instead of each absorbing only
    its immediate predecessor. Indexing the input instead would leave overlapping rows rather than a
    tiling of the document.

    Returns ``(rows, affected)``. The caller names ``affected`` differently per mode, because
    "merged away" and "suggested" are not the same claim about what happened.
    """
    out, affected = [], 0
    for row in rows:
        refuted = bool(out) and same_doc.get(row["start"]) is True
        if refuted and auto:
            previous = out[-1]
            previous["end"] = row["end"]
            if str(row["flag"]).strip().lower() == "x":
                previous["flag"] = "x"
            affected += 1
            continue
        row = dict(row)
        if refuted:
            row["suggest_merge"] = True
            affected += 1
        out.append(row)
    return out, affected


def verify_and_merge(
    pdf_path,
    rows,
    progress=None,
    workers=None,
    auto=False,
    pool_timeout=None,
    triggered_only=None,
):
    """Verify suspect boundaries; refuted ones become MERGE SUGGESTIONS by default (auto=False).
    Returns (rows, stats). Merging preserves tiling. The boundary-check pool is bounded by
    pool_timeout (size-aware, from the last row's page); a stall leaves the outstanding boundaries
    UNVERIFIED, which keeps their splits - never an auto-merge on missing evidence, never a hang.

    ``triggered_only`` selects the net, and exists so a CALLER can pin it rather than inheriting
    whatever the box is set to. `None` keeps the setting, which is what production wants: the flag
    is in the compose env block precisely so it can be flipped and measured without a rebuild.

    A measurement harness wants the opposite. `VERIFY_TRIGGERED_ONLY` was built to be flipped on a
    live box, and the boundary A/B calls this function on BOTH arms - so flipping it would have
    silently narrowed the net under a comparison whose whole job is to hold everything but the
    prompt constant, and the run would have looked entirely normal. Passing it explicitly there is
    what makes the flag safe to flip (#209).
    """
    settings = get_settings()
    if workers is None:
        workers = settings.classify_workers
    if pool_timeout is None:
        pool_timeout = settings.pool_timeout(rows[-1]["end"] if rows else 0)

    def report(current, total):
        if progress is not None:
            progress("verifying", current, total)

    suspects = suspect_indices(rows, triggered_only=triggered_only)
    # `visit_merge_hints`: a hint across two dates is mostly wrong (on 283 finished records 19-23%
    # right against 54% on one date), so the model is not asked about such a boundary at all. Nor
    # about one beside a diagnostic study or a single lab result: on two records reviewers finished
    # with these hints, 8 of the 11 they rejected were such a boundary, against 1 of the 13 applied.
    dropped = None
    if settings.visit_merge_hints:
        same_date = [i for i in suspects if _same_known_date(rows[i - 1], rows[i])]
        kept = [i for i in same_date if not _kept_apart(rows[i - 1], rows[i])]
        dropped = {
            "dropped_cross_date": len(suspects) - len(same_date),
            "dropped_diagnostic_or_lab": len(same_date) - len(kept),
        }
        suspects = kept
    report(0, len(suspects))
    same_doc = {}
    if suspects:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_same_document, pdf_path, rows[i - 1], rows[i]): i for i in suspects
            }
            done = 0
            try:
                for future in drain_pool(futures, pool_timeout):
                    same_doc[rows[futures[future]]["start"]] = future.result()
                    done += 1
                    report(done, len(suspects))
            except PoolTimeout as pt:
                logger.warning(
                    "verify pass timed out after %ss; %d boundary check(s) left unverified "
                    "(splits kept)",
                    pool_timeout,
                    len(pt.unfinished),
                )

    out, affected = _apply_verdicts(rows, same_doc, auto)
    key = "merged_away" if auto else "suggested"
    stats = {"suspects": len(suspects), key: affected}
    if dropped is not None:
        stats.update(dropped)
    return out, stats
