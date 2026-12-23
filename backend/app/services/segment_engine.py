"""Sliding-window segmentation engine: scanned PDF -> categorized sub-document rows (ported).

Windows are byte-budgeted and OVERLAP; each seam page is decided by the window that saw the page
before it (ownership), so no document is cut at a window edge. Output rows always TILE the PDF.
This is the segment worker's core; it runs on the P4 `segment` (torch/classifier) worker tier.
"""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

from app.config import get_settings
from app.errors import OcrUnavailableError, PipelineTimeoutError
from app.services.admission_dates import date_unsigned_hospital_papers
from app.services.date_order import date_swapped_rows
from app.services.stamp_dates import date_forms_by_their_own_date
from app.services.study_dates import date_studies_by_their_study_date
from app.services.claim_forms import CLAIM_FORM_TITLE, is_a_claim_form
from app.services.evaluator_letters import (
    LETTER_CHARS,
    LETTER_PAGES,
    LETTER_TITLE,
    greets_a_doctor,
    is_letter_to_the_evaluator,
    may_be_a_letter,
)
from app.services.classification import classify
from app.services.deposition_tail import hint_deposition_paperwork
from app.services.gemini import (
    SEGMENT_RESPONSE_SCHEMA,
    SEGMENTATION_PROMPT,
    SEGMENTATION_SYSTEM,
    parse_segment_item,
)
from app.services.llm import Part, TextPart, provider_for_stage
from app.services.ocr import extract_pages_with_report
from app.services.pools import PoolTimeout, drain_pool
from app.services.rasterise import page_image_parts, pdf_or_page_images
from app.services.summary_doi import extract_injury_date
from app.services.taxonomy import DEFAULT_ID
from app.services.verify_pass import verify_and_merge
from app.services.evaluation_pieces import mark_evaluation_pieces
from app.services.visit_merge import hint_visit_pieces, merge_visit_pieces
from app.services.windows import byte_budgeted_windows
from app.worker.failures import JobCancelled

logger = logging.getLogger(__name__)


# Sampling, preserved to the value from the pre-seam call. Segmentation is the ONLY stage in this
# pipeline that sets either, which is exactly why the seam carries them as optional rather than
# demanding them - see llm/base.py. The thinking budget that used to sit beside these is now
# resolved by `thinking_for("segment")` inside the Gemini provider, from the `stage` argument below;
# passing any other stage string would silently swap it for gemini_thinking_budget of 0.
_TOP_P = 0.95
_TOP_K = 40


# Large enough that the page cap is always the binding constraint, for a backend where raw PDF
# bytes are not sent at all. Not `inf`: the packing arithmetic adds to it, and a float infinity
# there would make every comparison true in a way that reads as a bug to the next person.
_NO_BYTE_BUDGET = 1 << 40  # 1 TiB


def _window_page_cap(settings):
    """Pages per window, which is a DIFFERENT number per backend once rasterisation is involved.

    Gemini takes the PDF, so `window_max_pages` is the only bound it needs. vLLM turns every page
    into an image and the pod refuses above its `--limit-mm-per-prompt`, so the window must ALSO be
    capped at what that deployment mirrors in `vllm_segment_max_pages`. The byte budget beside it
    bounds REQUEST SIZE and says nothing at all about image count.

    `min` rather than a straight swap, so neither bound can be escaped by the other being generous.
    """
    if settings.backend_for("segment") == "vllm":
        return min(settings.window_max_pages, settings.vllm_segment_max_pages)
    return settings.window_max_pages


def _window_byte_budget(settings) -> int:
    """The packing budget for one window, per backend.

    THE BUDGET MEASURES RAW PDF BYTES, and that is a GEMINI fact. Vertex receives the pages
    inline and caps the request, which is the whole reason `window_budget_mb` exists.

    There is NO per-page ceiling any more, on either backend. Gemini's used to raise on a page over
    14 MB, which refused the whole record: on 2026-11-11 a 223-page record failed Identify three
    times over one 14.2 MB page. Such a page now gets a window of its own (it is over the budget)
    and `_window_parts` sends it as an image, because no PDF that heavy fits one request.

    vLLM cannot carry a PDF at all - `_window_parts` rasterises every page to a lean JPEG - so
    the raw size of the source page is never sent anywhere, and a budget measured in those bytes
    bounds nothing on that path. It is not merely useless there: on 2026-09-21 it refused a
    141-page record outright because one page was 12.7 MB, on a backend that would have rendered
    that page to the same ~1024px image as every other. What DOES bound the request there is the
    image count, and `_window_page_cap` already enforces it.

    So vLLM packs by page count alone. The budget is not merely raised - raising it is chasing a
    number that describes a different transport, and the next heavy scan moves it again.
    """
    if settings.backend_for("segment") == "vllm":
        return _NO_BYTE_BUDGET
    return int(settings.window_budget_mb * 1024 * 1024)


def _window_parts(pdf_path, window_start, window_end, settings) -> list[Part]:
    """The window payload, which is a different SHAPE per backend rather than a different value.

    vLLM cannot carry an inline PDF at all: `llm/vllm.py` converts parts through
    `llm/openai.py::_to_messages`, which raises TypeError on a DocumentPart because chat completions
    has no such part. So the window is rasterised to one image per page there. Gemini keeps the exact
    PDF bytes it has always been sent - unless the window is too heavy for one request (in practice
    one scanned page over 14 MB, sent alone): then it gets the vLLM payload, labelled images, rather
    than the whole record failing. See `rasterise.pdf_or_page_images`.

    THE IMAGES ARE LABELLED AND THE PDF IS NOT, because only one of the two carries a page
    position. A PDF part has discrete pages, so Gemini's answer to "which page is this" comes
    from the container. Loose JPEGs carry no position at all, so the model had to COUNT them -
    and SEGMENTATION_PROMPT forbids the only other positional signal on the page: "Ignore page
    numbers printed on the pages", because scanned bundles restart and repeat their printed
    numbering. Counting was therefore the model's ONLY route to a page number, and a count that
    slips by one is a boundary in the wrong place.

    MEASURED ON THE BOX over every reviewer-corrected document, our boundaries against the ones
    the reviewer kept - the only ground truth available, since a boundary they left alone is one
    they accepted:

        arm       boundaries    MOVED by the reviewer     deleted outright
        gemini          5934      37   (0.62 per 100)      678   (11.4%)
        vllm            1369      84   (6.14 per 100)      175   (12.8%)

    A TENFOLD difference in MISPLACEMENT while over-splitting is unchanged, which is the shape
    that identifies this: the model was finding the right documents and numbering them wrong.
    82% of those moves are exactly one page. This was reported as fragmentation, and the rate
    that would show fragmentation does not: 37.4% of our rows are single-page against 38.1% of
    the human ground truth's 1158 rows, so that metric cannot separate the two arms at all.

    A/B against the same reviewers' boundaries, three corrected records, two repeats each:

        record            arm         boundaries   exact match   off by 1-2
        c4e34e39 100pg    bare                24         43.8%            8
                          labelled            15         56.2%            5
        826c394e 152pg    bare                72         70.1%           20
                          labelled            58         82.1%            0
        9f96c0e1 194pg    bare                70         72.1%           17
                          labelled            71         83.8%            2

    Pooled, exact agreement 68.2% -> 80.1% and misplacement 45 -> 7. The third record is the
    control that matters: labelling produced MORE boundaries there and still agreed with the
    reviewer more often, so this is not "labels make it split less". Both repeats of all six
    arms came back byte-identical, so none of the gap is run-to-run variance.

    The labels are 1-based WITHIN THE WINDOW, which is already what SEGMENTATION_PROMPT means by
    "the N-th page of THIS file" and already what `_window_rows` assumes when it adds
    `window_start - 1`. So THE PROMPT IS UNTOUCHED - its fingerprint does not move, and the
    segmentation quality baseline stays comparable across this change.
    """
    if settings.backend_for("segment") == "vllm":
        return page_image_parts(
            pdf_path,
            window_start,
            window_end,
            settings.vllm_segment_max_pages,
            label_pages=True,
        )
    # The same bytes as a fresh PdfWriter cut, from a reader opened once per record (pdf._readers).
    return pdf_or_page_images(pdf_path, window_start, window_end, label_pages=True)


class _UnusableWindowReply(ValueError):
    """A window's reply arrived but cannot be used: cut off at the cap, or not a JSON list."""


# The smallest window the fallback below will split further. Below it a window that still cannot be
# answered fails the job, exactly as every window did before the fallback existed.
_SPLIT_MIN_PAGES = 4


def _window_rows(pdf_path, window_start, window_end):
    """Segment pages [window_start, window_end]; absolute-page rows.

    One call, and when its reply is unusable the same pages asked again as two overlapping halves
    (#383). An unusable reply used to fail the WHOLE document: one window's JSON broke and the
    record was lost. And retrying it unchanged cannot help - at temperature 0 the reply is
    deterministic, reproduced byte-identical on our model (189,446 characters, 14,683 lines, a
    runaway that never closed its list). Halving changes the request, so the model is asked a
    different question, and nothing is dropped: every page is still asked about. The fallback only
    runs where the old code raised, so a window that answers is untouched on every backend.
    """
    try:
        return _ask_window(pdf_path, window_start, window_end)
    except _UnusableWindowReply as unusable:
        return _rows_from_halves(pdf_path, window_start, window_end, unusable)


def _rows_from_halves(pdf_path, window_start, window_end, unusable):
    """The window re-asked as two halves that overlap, merged by the same ownership rule as windows.

    The second half starts INSIDE the first, so the page where it starts has been seen by the first
    half with its preceding page: the first half owns starts up to and including that page, the
    second owns the starts after it - `merge_window_rows`' rule, applied one level down. Ends are
    re-derived when the windows are merged, so only the starts matter here.
    """
    pages = window_end - window_start + 1
    if pages <= _SPLIT_MIN_PAGES:
        raise unusable
    middle = window_start + pages // 2 - 1
    overlap = max(1, min(get_settings().window_overlap, pages // 4))
    second_start = middle + 1 - overlap
    logger.warning(
        "segmentation window %s-%s gave an unusable reply (%s); asking it as %s-%s and %s-%s",
        window_start,
        window_end,
        unusable,
        window_start,
        middle,
        second_start,
        window_end,
    )
    first = _window_rows(pdf_path, window_start, middle)
    second = _window_rows(pdf_path, second_start, window_end)
    return [r for r in first if r["start"] <= second_start] + [
        r for r in second if r["start"] > second_start
    ]


def _segment_output_cap(settings):
    """Our model's reply cap for one window, or None (Gemini keeps its uncapped, thinking reply)."""
    if settings.backend_for("segment") == "vllm":
        return settings.vllm_segment_max_output_tokens
    return None


def _ask_window(pdf_path, window_start, window_end):
    """One segmentation call for pages [window_start, window_end]; raises `_UnusableWindowReply`."""
    settings = get_settings()
    # Document first, prompt LAST, unchanged from the pre-seam call - and the seam preserves caller
    # order, so this is the order that goes out.
    parts = _window_parts(pdf_path, window_start, window_end, settings)
    parts.append(TextPart(SEGMENTATION_PROMPT))

    # BOTH halves resolve through `segment`. A bare `get_provider()` would resolve the TRANSPORT
    # through backend_for("summarize") while the model below resolved through backend_for("segment")
    # - so moving only `segment` would send the pod's model name over the Gemini transport.
    # The cap goes only to our model: Gemini's call has never carried one and keeps its request.
    cap = _segment_output_cap(settings)
    capped = {} if cap is None else {"max_output_tokens": cap}
    response = provider_for_stage("segment").generate_structured(
        # Resolved for the backend answering this stage rather than read from genai_model, which is
        # shared with extract, doi and deposition - none of which moves when segment does.
        model=settings.model_for_stage("segment"),
        system=SEGMENTATION_SYSTEM,
        parts=parts,
        schema=SEGMENT_RESPONSE_SCHEMA,
        temperature=0.0,
        top_p=_TOP_P,
        top_k=_TOP_K,
        # Selects `thinking_for("segment")`, which is the carve-out keeping dynamic thinking here.
        stage="segment",
        **capped,
    )
    if response.truncated:
        raise _UnusableWindowReply(f"cut off at {response.output_tokens} output tokens")
    clean = (response.text or "").replace("```json", "").replace("```", "").strip()
    try:
        items = json.loads(clean)
    except ValueError as exc:
        raise _UnusableWindowReply(f"not JSON: {exc.__class__.__name__}") from exc
    if not isinstance(items, list):
        raise _UnusableWindowReply(f"a JSON {type(items).__name__}, not a list")
    rows = []
    for item in items:
        try:
            s, e, title, date, manual = parse_segment_item(item)
        except (KeyError, TypeError, ValueError):
            continue  # one malformed element must not abort the window
        rows.append(
            {
                "start": s + window_start - 1,
                "end": e + window_start - 1,
                "title": title,
                "date": date,
                # Filled by the isolated per-sub-document read at the end of run_segmentation;
                # the segmentation call no longer reports one. "-" means "states none".
                "injury_date": "-",
                "flag": manual,
            }
        )
    return sorted(rows, key=lambda r: (r["start"], r["end"]))


def _ownership_caps(windows, total_pages, ownership):
    """The last start each window owns. ``edge``: window k owns starts in (ws_k, ws_{k+1}], so the
    NEXT window decides every start from its own second page on. ``middle``: the line sits in the
    middle of the overlap instead, so each start in it is decided by the window that sees pages on
    both sides of it.

    A WINDOW NEVER OWNS A START ON A PAGE IT DID NOT SEE. Windows overlap, so that binds only at a
    seam with no overlap: beside a page too heavy to share a window (`windows.byte_budgeted_windows`
    sends it alone), whose window neither overlaps the one before it nor the one after. There the
    edge rule handed the heavy page's own start to the window before it, which never saw that page,
    and the start after it likewise - so both were dropped and the heavy page silently joined the
    previous document, which could hide a whole document. The later window, which did see the
    page, decides it instead: at worst a split the reviewer joins, never a missed document."""
    caps = []
    for k, (_ws, we) in enumerate(windows):
        if k == len(windows) - 1:
            caps.append(total_pages)
            continue
        nxt = windows[k + 1][0]
        if ownership in ("middle", "realign"):
            cap = nxt + max(0, (we - nxt + 1) // 2 - 1)
        else:
            cap = nxt
        caps.append(min(cap, we))
    return caps


def _window_ownership(settings):
    """Where the seam between two windows sits: ``vllm_segment_ownership`` on our model, the
    original edge everywhere else - Gemini is untouched."""
    if settings.backend_for("segment") == "vllm":
        return settings.vllm_segment_ownership
    return "edge"


def _starts_between(rows, low, high):
    """The row starts strictly between two pages."""
    return {int(r["start"]) for r in rows if low < int(r["start"]) < high}


def _realigned(pdf_path, windows, reports, total_pages, page_cap, ask=None):
    """Re-ask a window that disagrees with the one before it, starting it on a real document start.

    ``vllm_segment_ownership="realign"``. A window must answer with a row starting at its own first
    page, so a window that begins inside a document answers as if it began one, and on a run of short
    identical forms every boundary after that comes back a page off: on 2026-09-28 one reviewer
    moved 67 of 117 boundaries of a 375-page record by exactly one page, five of six windows that
    began on a form's second page having taken it for a first. The middle line alone cannot repair
    that, because the window keeps the wrong rhythm through the half it owns.

    So where two neighbouring windows disagree about which pages START a document inside their
    overlap (its first and last page excluded - each window has no context on one side there), the
    later window is asked again from the last start the earlier window found in the first half of
    the overlap. Left to right, so a repaired window is what its right-hand neighbour is compared
    with; at most one extra call per seam; a seam the earlier window saw no start in is left alone.
    A failed re-ask keeps the window's first answer - it is already a complete one - except for a
    reviewer's Stop and a missing OCR installation, which propagate.

    Returns ``(windows, reports, asked)``; the caller merges with the middle line.
    """
    ask = ask or _window_rows
    windows, reports, asked = list(windows), list(reports), 0
    for k in range(len(windows) - 1):
        nxt, end = windows[k + 1][0], windows[k][1]
        mine = _starts_between(reports[k], nxt, end)
        if mine == _starts_between(reports[k + 1], nxt, end):
            continue
        middle = nxt + max(0, (end - nxt + 1) // 2 - 1)
        anchors = [s for s in mine if s <= middle]
        if not anchors:
            continue
        start = max(anchors)
        stop = min(total_pages, start + page_cap - 1)
        try:
            reports[k + 1] = ask(pdf_path, start, stop)
        except (OcrUnavailableError, JobCancelled):
            raise
        except Exception as exc:
            logger.warning(
                "realigned window %s-%s failed; its first answer stands: %s", start, stop, exc
            )
            continue
        windows[k + 1] = (start, stop)
        asked += 1
    if asked:
        logger.info("segmentation: %d window(s) re-asked from a document start", asked)
    return windows, reports, asked


def merge_window_rows(window_reports, windows, total_pages, ownership="edge"):
    """Ownership merge: window k owns starts in (cap_{k-1}, cap_k] (see `_ownership_caps`); the last
    window owns through the end. Metadata comes from the owning window's row. Ends are re-derived so
    rows tile.

    ``ownership="middle"`` exists for our model (`vllm_segment_ownership`). A window that begins
    inside a document is answered as if its first page began one - its reply must start a row at
    page 1 - and on a run of short identical forms that puts every following boundary one page off.
    Measured on the 27-record exam (2026-10-15): the base model missed 11.9% of the documents that
    start within two pages of the window that owns them, against ~5.5% further in, and the trained
    adapter made twice the false splits there. The windows overlap, so the previous window has
    already seen those pages with context on both sides; the middle line hands them to it."""
    caps = _ownership_caps(windows, total_pages, ownership)
    surviving = []
    for k, rows in enumerate(window_reports):
        owned_cap = caps[k]
        floor = 0 if k == 0 else caps[k - 1]  # window 0 keeps its first-page row (absolute page 1)
        surviving.extend(r for r in rows if floor < r["start"] <= owned_cap)

    surviving.sort(key=lambda r: r["start"])
    deduped = []
    for row in surviving:
        if deduped and row["start"] == deduped[-1]["start"]:
            continue  # same start seen by two windows: the earlier (owning) row wins
        deduped.append(dict(row))

    if not deduped or deduped[0]["start"] > 1:
        # Never leave front pages uncovered; an explicit low-confidence row is honest.
        deduped.insert(
            0, {"start": 1, "end": 1, "title": "-", "date": "-", "injury_date": "-", "flag": "x"}
        )
    for i, row in enumerate(deduped):
        row["end"] = (deduped[i + 1]["start"] - 1) if i + 1 < len(deduped) else total_pages
    return deduped


# How many of a row's leading pages the low-confidence re-classify may read, and the character
# ceiling on their combined text.
#
# THREE, not one, and the number is measured rather than chosen. Escalating on ONE page makes a
# document's category rest on the single page the boundary happens to point at, and boundaries move:
# the same 463-page PDF (sha256 c8c514fc) segmented twice on the same build, 24 seconds apart, put
# one document's start at page 94 in one run and 93 in the other. Page 93 is the previous document's
# last page. Replayed on the segment worker, 3/3 each:
#
#     title alone .......... 13
#     title + p94 .......... 13     the real first page
#     title + p93 ......... 100     llm+embedding AGREE, so needs_review is False
#     title + p93+94 ...... 100     still wrong, now merely uncertain
#     title + p93+94+95 .... 13     recovered
#
# So a 52-page medico-legal evaluation - the richest category in the taxonomy - was assigned 100,
# which is unchecked for summarization, and the cascade reported high confidence while doing it.
#
# TWO pages is NOT enough, which is why this is a flat page count rather than a "read more when the
# first page looks thin" test. Page 93 holds 425 characters against page 94's 1153; any threshold
# that fires on 425 is satisfied by their 1578 combined, and 1578 characters still answered 100.
#
# The character ceiling bounds the prompt: llm_classify inlines this text whole and truncates
# nothing, and three pages of a dense deposition run far longer than three pages of a form.
_ESCALATION_PAGES = 3
_ESCALATION_CHARS = 12_000


def _escalation_text(
    pdf_path, row, page_text_fn=None, *, pages_read=_ESCALATION_PAGES, chars=_ESCALATION_CHARS
):
    """Combined text of the row's first few pages, for the low-confidence re-classify (and, with
    its own page and character limits, for the letter check).

    Never reads past the row's own end, so the evidence always belongs to the document being
    classified. A page whose text is missing is skipped rather than ending the read - a blank
    scanned backside between two real pages must not truncate the evidence.
    """
    start = int(row["start"])
    end = int(row.get("end") or start)
    pages = list(range(start, min(start + pages_read - 1, end) + 1))
    if page_text_fn is None:
        # Standalone path: one extraction call for the whole span, keeping this module DB-free.
        #
        # Through `extract_pages_with_report` rather than `extract_text_from_selected_pages` (#212),
        # which catches a per-page Tesseract failure and continues - so this returned a short
        # escalation window and raised nothing. PRODUCTION NEVER TAKES THIS BRANCH: the worker
        # always supplies `page_text_fn`. Which is exactly who it could mislead - the eval harnesses
        # in `scripts/eval/` run segmentation outside the worker, so a silently short window changed
        # what the classifier was scored on while the run reported a clean number. Twice this
        # month a measurement defect has inverted a conclusion, so an unattributable one matters.
        text, report = extract_pages_with_report(pdf_path, pages)
        if report["errored"]:
            logger.warning(
                "escalation window for pages %s-%s is SHORT: %d of %d page(s) could not be OCR'd "
                "(%s); a classification scored on this text is scored on part of it",
                start,
                end,
                len(report["errored"]),
                len(report["pages"]),
                report["errored"],
            )
        return text[:chars]
    parts = []
    total = 0
    for page in pages:
        text = page_text_fn(page) or ""
        if not text.strip():
            continue
        parts.append(text)
        total += len(text)
        if total >= chars:
            break
    return "\n".join(parts)[:chars]


def _escalated(pdf_path, row, page_text_fn, result):
    """The title-only ``result`` re-decided on the row's first pages; ``result`` itself when the
    pages cannot be read or carry no text."""
    try:
        page_text = _escalation_text(pdf_path, row, page_text_fn)
        if page_text.strip():
            result = classify(row["title"], page_text=page_text)
    except OcrUnavailableError:
        # Narrow on purpose. The broad catch below is RIGHT for a per-page failure - one
        # unreadable page must not stop a document being categorized on its title alone. It is
        # wrong for a config failure, which fails identically on EVERY row: the whole document
        # would be quietly categorized title-only, and so would every document after it, leaving
        # one WARNING per row and nothing naming the missing binary.
        raise
    except Exception as exc:
        logger.warning("classification escalation OCR failed: %s", exc)
    return result


def _classifies_from_pages():
    """Does this deployment decide rows on their pages first? Only ever on our model
    (`Settings.vllm_classify_from_pages`); Gemini always asks about the title first."""
    settings = get_settings()
    return settings.vllm_classify_from_pages and settings.backend_for("classify") == "vllm"


def _classified_on_pages(pdf_path, row, page_text_fn):
    """One classify call on the row's first pages, the form the fine-tuned model was trained on;
    the title alone when the pages cannot be read or carry no text.

    The title rules still answer first inside ``classify``, so a row a rule decides is unaffected.
    A reviewer's Stop (`JobCancelled`) and a missing OCR binary propagate; any other failure to read
    the pages falls back to the title, as the escalation does.
    """
    try:
        page_text = _escalation_text(pdf_path, row, page_text_fn)
        if page_text.strip():
            return classify(row["title"], page_text=page_text)
    except (OcrUnavailableError, JobCancelled):
        raise
    except Exception as exc:
        logger.warning("classification page read failed: %s", exc)
    return classify(row["title"])


# ON OUR MODEL ONLY: a short row whose first page OPENS as a proof or declaration of service is
# paperwork, whatever title the model gave it.
#
# A proof of service names the document it serves, and the trained adapter (run-v2) titled such
# pages after that document: on one exam record of 2026-10-07 it wrote an evaluation-report title
# over 25 proof-of-service pages the reviewer filed General. Rule 13 claimed the titles and each
# page became a summary to untick. The base model and Gemini titled the same pages "Proof of
# Service". The training labels were not the cause (114 of 118 such pages are titled as proofs of
# service there), so this guards what the categorizer trusts rather than fixing the model.
#
# The cutoff is MEASURED, on the read-only copy of the live box taken 2026-10-07 (312 PDFs, one copy
# each): reviewer rows of one or two pages whose first page carries the phrase within its first 800
# characters - 379 rows, 374 filed General, the other 5 unticked, NONE ticked for summary. Reading
# the whole first page instead reached rows the reviewer ticked (460 rows, 7 ticked), and a row of
# three pages or more is where a real report with a service page in front of it lives, so neither is
# claimed. On the 27-record exam it moves 15 of run-v2's rows, every one the reviewer filed General;
# the base model, run-v1 and Gemini had already filed every such row correctly.
#
# Gated on the backend that WRITES the title (segmentation), because the title is what goes wrong.
# Gemini is untouched, byte for byte, and reads no extra page.
# Matched against the head with its whitespace collapsed to single spaces (after the cutoff is
# taken, so the 800 characters are the measured ones), which keeps the pattern itself simple.
_SERVICE_PAGE = re.compile(
    r"proof of (?:personal |electronic |mail )?service|declaration of service", re.IGNORECASE
)
_SERVICE_PAGE_HEAD = 800
_SERVICE_PAGE_MAX_PAGES = 2

# The SERVER'S DECLARATION, for the service pages whose heading the check above cannot see.
#
# Measured 2026-10-15 on the 27-record exam (run-seg4 + run-cat1): eight one- and two-page proofs of
# service on one record were titled "QME Supplemental Report" or "Evaluation Report", rule 12 or the
# model claimed them, and each became a summary the reviewer filed General. On six of those pages
# the heading is not in the OCR at all, and on the other two it sits past the 800 characters. Every
# one of them carries the declaration a server signs: over the age of eighteen, not a party to the
# action, under penalty of perjury.
#
# So a short row also counts when its first page carries that declaration - the age or not-a-party
# line, together with the oath, a served/true-copy line or the heading anywhere on the page - and
# does NOT mention a request for authorization, which travels with a service page of its own and is
# a document reviewers summarize. On the read-only copy of the live box (reviewer-finished records,
# one- and two-page reviewer rows) this claims 259 rows against the heading's 203: all 259 filed
# General or left unticked, NONE ticked. Without the authorization exclusion it claimed two ticked
# requests for authorization, which is why it is there.
_SERVER_DECLARATION = re.compile(
    r"over the age of (?:18|eighteen)|age of eighteen|not a party to", re.I
)
_SERVICE_OATH = re.compile(
    r"penalty of perjury|true (?:and correct )?cop(?:y|ies)"
    r"|\b(?:i|we) (?:served|caused to be served)|\bserved (?:the|a) (?:following|foregoing|within)",
    re.IGNORECASE,
)
_AUTHORIZATION_PAGE = re.compile(r"request for authori[sz]ation|\brfa\b", re.IGNORECASE)


def _is_service_page(text):
    """The heading opening the page, or the server's declaration anywhere on it (see above)."""
    if _SERVICE_PAGE.search(" ".join(text[:_SERVICE_PAGE_HEAD].split())):
        return True
    flat = " ".join(text.split())
    return (
        bool(_SERVER_DECLARATION.search(flat))
        and bool(_SERVICE_OATH.search(flat) or _SERVICE_PAGE.search(flat))
        and not _AUTHORIZATION_PAGE.search(flat)
    )


def _opens_as_proof_of_service(pdf_path, row, page_text_fn):
    """Is this short row's first page a proof or declaration of service (`_is_service_page`)? Only
    ever asked on our model. A page that cannot be read answers no, so the normal cascade decides; a reviewer's
    Stop and a missing OCR installation propagate, as they do from the escalation."""
    if get_settings().backend_for("segment") != "vllm":
        return False
    start = int(row["start"])
    if int(row.get("end") or start) - start + 1 > _SERVICE_PAGE_MAX_PAGES:
        return False
    try:
        head = _escalation_text(pdf_path, {"start": start, "end": start}, page_text_fn)
    except (OcrUnavailableError, JobCancelled):
        raise
    except Exception as exc:
        logger.warning("service-page check could not read page %s: %s", start, exc)
        return False
    return _is_service_page(head)


def _reads_as_a_letter_to_the_evaluator(pdf_path, row, page_text_fn):
    """Is this row, filed as an evaluation, a letter to the evaluator (`evaluator_letters`)? Asked
    on both models, after the cascade. A page that cannot be read answers no, so the cascade's
    answer stands; a reviewer's Stop and a missing OCR installation propagate, as they do from the
    escalation."""
    if not may_be_a_letter(row):
        return False
    start = int(row["start"])
    try:
        first = _escalation_text(pdf_path, {"start": start, "end": start}, page_text_fn)
        if not greets_a_doctor(first):
            return False
        letter = _escalation_text(
            pdf_path, row, page_text_fn, pages_read=LETTER_PAGES, chars=LETTER_CHARS
        )
    except (OcrUnavailableError, JobCancelled):
        raise
    except Exception as exc:
        logger.warning("letter check could not read page %s: %s", start, type(exc).__name__)
        return False
    return is_letter_to_the_evaluator(first, letter)


def _reads_each_page_once(page_text_fn):
    """``page_text_fn`` with what it has already returned remembered, so the checks that read one
    row's first page read it once between them.

    A page's text does not change while a job runs, and the reader behind this opens its own
    session every call - and re-OCRs a page stored as errored. The memo lives for one row's
    categorization and is dropped with it. ``None`` (the standalone path, which extracts for
    itself) stays None."""
    if page_text_fn is None:
        return None
    seen: dict[int, str] = {}

    def read(page):
        if page not in seen:
            seen[page] = page_text_fn(page)
        return seen[page]

    return read


def _reads_as_a_claim_form(pdf_path, row, page_text_fn):
    """Does EVERY page of this row print a health insurance claim form (`claim_forms`)? Asked on
    both models, after the cascade, and never of a row the cascade already filed General - where
    this rule would leave it anyway, so it costs nothing there.

    The read stops at the first page that is not one, so an ordinary row costs its first page. A
    page that cannot be read, or carries no text at all, answers no and the cascade's answer
    stands; a reviewer's Stop and a missing OCR installation propagate, as they do from the
    escalation."""
    if str(row.get("category")) == DEFAULT_ID:
        return False
    start = int(row["start"])
    end = int(row.get("end") or start)
    for page in range(start, end + 1):
        try:
            text = _escalation_text(pdf_path, {"start": page, "end": page}, page_text_fn)
        except (OcrUnavailableError, JobCancelled):
            raise
        except Exception as exc:
            logger.warning("claim-form check could not read page %s: %s", page, type(exc).__name__)
            return False
        if not is_a_claim_form(text):
            return False
    return True


def _categorize(pdf_path, row, page_text_fn=None):
    """B5 cascade on the title, escalating to the row's first pages when inconclusive; any
    low-confidence result routes the row to human review via the flag.

    ``page_text_fn(page) -> str`` lets the caller supply already-extracted text (the worker passes a
    reader over the `page_texts` store). Without it this OCRs the pages itself, which keeps this
    module DB-free and standalone-runnable - but means they are extracted twice in a full run. In the
    worker every page is already in the store, so widening the escalation from one page to
    ``_ESCALATION_PAGES`` costs extra row reads and prompt tokens, not extra OCR.
    """
    page_text_fn = _reads_each_page_once(page_text_fn)
    if _opens_as_proof_of_service(pdf_path, row, page_text_fn):
        # A rule decided it, so "rules". It read the page rather than the title, so a title the
        # model got wrong still disagrees with the category on screen - see categorization.md.
        row["category"] = DEFAULT_ID
        row["method"] = "rules"
        return row
    if _classifies_from_pages():
        result = _classified_on_pages(pdf_path, row, page_text_fn)
    else:
        result = classify(row["title"])
        if result.needs_review:
            result = _escalated(pdf_path, row, page_text_fn, result)
    row["category"] = result.category
    # Which cascade path decided it, persisted from here on (#188). `result` is the ESCALATED call
    # where one happened, so this is the verdict that stood rather than the title-only one it
    # overruled. It is what separates "both signals agreed this is paperwork" from "a low-confidence
    # guess" inside category 100 - a distinction the category alone cannot carry.
    row["method"] = result.method
    if result.needs_review or row["flag"].strip().lower() == "x":
        row["flag"] = "x"
    if _reads_as_a_claim_form(pdf_path, row, page_text_fn):
        # The pages decided it, so "rules". The title goes with the category: the segmenter read it
        # off whatever it could see, and a bill that says "Daily Patient Treatment Report" on the
        # screen is the complaint this answers - see claim_forms.py.
        row["category"] = DEFAULT_ID
        row["method"] = "rules"
        row["title"] = CLAIM_FORM_TITLE
        return row
    if _reads_as_a_letter_to_the_evaluator(pdf_path, row, page_text_fn):
        # The pages decided it, so "rules"; the title the segmenter took from the letter's subject
        # line named the evaluation, so it goes too - see evaluator_letters.py.
        row["category"] = DEFAULT_ID
        row["method"] = "rules"
        row["title"] = LETTER_TITLE
    return row


def _suggested_merges(rows, settings, page_text_fn):
    """The merge SUGGESTIONS made after the verify pass, with no model call; never a merge."""
    # A merge HINT on every boundary between one visit's pieces (`VISIT_MERGE_HINTS`): the visit
    # merge's candidates and a PR-4's pieces, offered to the reviewer. Not when the pieces are
    # merged instead.
    if settings.visit_merge_hints and not settings.merge_visit_pieces:
        rows, hinted = hint_visit_pieces(rows)
        logger.info("visit merge hints: %d", hinted)

    # A deposition's closing paperwork (certificate, errata, signature page ...) cut off as a short
    # row of its own: a hint to join it back, on the same switch (`deposition_tail`).
    if settings.visit_merge_hints:
        rows, hinted = hint_deposition_paperwork(rows)
        logger.info("deposition paperwork hints: %d", hinted)

    # A QME/AME evaluation cut into pieces, given back as one: the pieces are marked here, on
    # stored page text (the senior reviewer, 2026-11-02), and merged into the evaluation when the
    # reviewer's copy is written (`AUTO_MERGE_EVALUATION_PIECES`, 2026-12-14), else offered as
    # suggestions. After the verify pass, so its own suggestions are never cleared, and with no
    # page text there is nothing to read.
    if (
        settings.suggest_evaluation_pieces or settings.auto_merge_evaluation_pieces
    ) and page_text_fn is not None:
        rows, stats = mark_evaluation_pieces(rows, page_text_fn)
        logger.info("evaluation pieces: %s", stats)
    return rows


def run_segmentation(pdf_path, total_pages, progress=None, page_text_fn=None):
    """PDF -> tiled, categorized sub-document rows, reporting progress per stage.

    progress(stage, current, total) is called around every model interaction; it must never raise.
    ``page_text_fn(page) -> str`` is an optional reader for already-extracted page text; see
    ``_categorize``. Threaded through rather than imported so this module stays DB-free.
    """
    settings = get_settings()
    # Every pool drain is bounded by the size-aware budget, so no as_completed waits forever.
    pool_timeout = settings.pool_timeout(total_pages)

    def report(stage, current, total):
        if progress is not None:
            progress(stage, current, total)

    # The byte budget is a property of the TRANSPORT, so it is resolved per backend. See
    # `_window_byte_budget`.
    windows = byte_budgeted_windows(
        pdf_path,
        total_pages,
        settings.window_overlap,
        _window_byte_budget(settings),
        _window_page_cap(settings),
    )
    # Windows are independent (each builds its own sub-PDF and calls the model), so run them on a
    # small pool - the seam's rate limiter caps the aggregate request rate. Results are placed by
    # window index so the downstream ownership merge still sees them in order.
    report("segmenting", 0, len(windows))
    reports = [None] * len(windows)
    with ThreadPoolExecutor(max_workers=settings.segment_window_workers) as pool:
        futures = {
            pool.submit(_window_rows, pdf_path, ws, we): k for k, (ws, we) in enumerate(windows)
        }
        done = 0
        try:
            for future in drain_pool(futures, pool_timeout):
                reports[futures[future]] = future.result()  # fail loudly; never drop a window
                done += 1
                report("segmenting", done, len(windows))
        except PoolTimeout as pt:
            # A lost window is lost coverage, so a stall here is terminal (friendly message) rather
            # than a silently short document.
            logger.warning(
                "segmentation windows timed out after %ss; %d window(s) unfinished",
                pool_timeout,
                len(pt.unfinished),
            )
            raise PipelineTimeoutError(
                f"segmentation timed out with {len(pt.unfinished)} window(s) unfinished"
            ) from pt

    ownership = _window_ownership(settings)
    if ownership == "realign":
        report("aligning", 0, len(windows))
        windows, reports, _asked = _realigned(
            pdf_path, windows, reports, total_pages, _window_page_cap(settings)
        )
    rows = merge_window_rows(reports, windows, total_pages, ownership=ownership)

    # Rows are independent, so categorize on a small pool. Each worker owns its row (no shared
    # mutation) and classify() opens its own short session for catalog reads (thread-safe).
    report("categorizing", 0, len(rows))
    with ThreadPoolExecutor(max_workers=settings.classify_workers) as pool:
        futures = {pool.submit(_categorize, pdf_path, row, page_text_fn): row for row in rows}
        done = 0
        try:
            for future in drain_pool(futures, pool_timeout):
                future.result()  # a worker failure must fail the job loudly, not vanish
                done += 1
                report("categorizing", done, len(rows))
        except PoolTimeout as pt:
            # A stalled categorization is recoverable: the row still exists, it just lacks a
            # confident category. Default it to the catch-all + review flag and keep going, rather
            # than failing the whole document (a missing category would break the verify/merge).
            for future in pt.unfinished:
                row = futures[future]
                row["category"] = DEFAULT_ID
                row["flag"] = "x"
                # No classify() answer exists for this row, so there is no method to copy. Record
                # the reason explicitly rather than leaving it unset: unset is NULL, which means
                # "segmented before the column existed" and is shown unchanged by the review
                # filter. A row nothing could classify is a different thing and has to look like it.
                row["method"] = "timeout"
            logger.warning(
                "categorization timed out after %ss; %d row(s) defaulted to review",
                pool_timeout,
                len(pt.unfinished),
            )

    if settings.verify_merge:
        rows, stats = verify_and_merge(pdf_path, rows, progress=progress, pool_timeout=pool_timeout)
        logger.info("verify pass: %s", stats)

    rows = _suggested_merges(rows, settings, page_text_fn)

    # One visit's pieces - same date, same provider: a PR-2 cut in two, its RFA, its work status -
    # made one row before the reviewer sees the draft (the reviewers, 2026-10-28). After the
    # categories, which choose the candidates, and before the injury dates, which read a row's
    # pages. Off by default: it changes what segmentation decides, and is turned on per box once
    # measured.
    if settings.merge_visit_pieces:
        rows, stats = merge_visit_pieces(
            pdf_path, rows, progress=progress, pool_timeout=pool_timeout
        )
        logger.info("visit merge: %s", stats)

    # A hospital paper with no date of service and no signed date takes its ADMISSION date, not its
    # discharge date - the senior reviewer's order (2026-12-09). Deterministic, on stored page
    # text; after the merges, which settle each row's pages, and before the injury dates.
    # And a date whose day and month our model read the wrong way round, against the date the
    # first page prints by the month's name (`date_order`, the senior reviewer's error log of
    # 2026-12-17).
    # And a study or a lab whose row took the day it was REPORTED takes the day it was done
    # (`study_dates`, the same log).
    # And a form whose row took a fax, received, printed or bill STAMP takes the date the form
    # gives as its own - its service date or the date it was signed (`stamp_dates`, reported five
    # times across the logs of 2026-12-18, 12-21 and 12-22). Last of the four, so it only ever
    # sees a row the other three have left on a stamp.
    if page_text_fn is not None:
        rows, dated = date_unsigned_hospital_papers(rows, page_text_fn)
        rows, swapped = date_swapped_rows(rows, page_text_fn)
        rows, studies = date_studies_by_their_study_date(rows, page_text_fn)
        rows, stamps = date_forms_by_their_own_date(rows, page_text_fn)
        logger.info(
            "admission dates: %d; day and month put back: %d; study dates: %d; off a stamp: %d",
            dated,
            swapped,
            studies,
            stamps,
        )

    # Injury date, read per sub-document in ISOLATION. This runs LAST and that is load-bearing:
    # verify_and_merge can MERGE rows, and the read is defined by a page range, so reading before the
    # ranges are final would read the wrong pages.
    #
    # It used to be read twice - once as field "i" of the segmentation call, which sees a whole window
    # and so propagates one document's DOI onto neighbours that state none, and again at summarize
    # time. The two never reconciled and the summarize-stage value won, so the review page displayed a
    # date the client never received and a reviewer's correction was silently discarded. One read,
    # here, is what makes the row the single source of truth.
    report("injury-dates", 0, len(rows))
    with ThreadPoolExecutor(max_workers=settings.doi_workers) as pool:
        futures = {
            pool.submit(extract_injury_date, pdf_path, row["start"], row["end"]): row
            for row in rows
        }
        done = 0
        try:
            for future in drain_pool(futures, pool_timeout):
                futures[future]["injury_date"] = future.result()
                done += 1
                report("injury-dates", done, len(rows))
        except PoolTimeout as pt:
            # Recoverable, so follow the CATEGORIZATION precedent rather than the segmentation one: a
            # row with no injury date keeps "-", which means "this document states none" and simply
            # produces no DOI prefix. A lost segmentation window is lost coverage; a lost date is not.
            logger.warning(
                "injury-date reads timed out after %ss; %d row(s) left without one",
                pool_timeout,
                len(pt.unfinished),
            )
    return rows
