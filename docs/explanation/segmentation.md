# Segmentation

Segmentation turns one uploaded medical-record PDF into an ordered list of sub-documents ("rows"),
each with a page range, a title, a visit date, a review flag, a category and an injury date. Every
later stage (review, the duplicate check, summarization, export) works on those rows.

## Why it exists

A workers' compensation file arrives as one large scan, often several hundred pages, containing
dozens of separate documents run together: progress notes, imaging reports, therapy visits, claim
forms, depositions, medico-legal evaluations. There are no separator pages and no index.

Before anything can be summarized, the file has to be cut into those documents. Everything
downstream depends on the cut. If two documents are merged into one row, the second one is never
shown to the reviewer as a document of its own and never gets its own summary.

The cut is harder than it looks:

- Printed page numbers restart and repeat, because the bundle was assembled from many sources.
- Scanners insert blank pages and separator sheets.
- Fax cover sheets, transmittal letters and routing slips travel with the document they belong to.
- A long report can embed pages that look like a different document: lab tables, a copied letter,
  a work-status form.

## Where it runs

Segmentation is the `segment` job kind. It runs on the `segment` queue, which is served by the
`segment-worker` containers. Those run the classifier image (`mrr-backend-classifier`, the one with
torch), because the same job also categorizes every row. See
[Pipeline and jobs](pipeline-and-jobs.md) for how jobs are queued, cancelled and recovered.

The worker entry point is `backend/app/worker/tasks.py` `segment_document()`. It first fills the
per-page text store (see [OCR and page text](ocr-and-page-text.md)), then calls
`backend/app/services/segment_engine.py` `run_segmentation()`, then stores the rows. The engine
module is deliberately database-free: page text reaches it through an optional `page_text_fn`
callback rather than an import, so the eval harnesses can run it outside the worker.

## The flow at a glance

```mermaid
flowchart TD
    A["PDF + page count"] --> B["Pack overlapping windows<br/>(byte budget + page cap)"]
    B --> C["One structured model call per window<br/>(segment_window_workers threads)"]
    C --> D["Ownership merge at the seams<br/>ends re-derived so rows tile 1..N"]
    D --> E["Categorize every row<br/>(classify_workers threads)"]
    E --> F{"verify_merge?"}
    F -->|yes| G["Verify suspect boundaries<br/>refuted ones get suggest_merge"]
    F -->|no| H
    G --> H["Injury-date read per row<br/>(doi_workers threads)"]
    H --> I["Rows returned to the worker<br/>stored as SegmentRow + ReviewRow"]
```

The engine reports progress under the stage names `segmenting`, `categorizing`, `verifying` and
`injury-dates`, in that order (the worker reports `reading` before them while it fills the page
text store).

## What the model is told

The prompt lives in `backend/app/services/gemini.py` as `SEGMENTATION_SYSTEM` and
`SEGMENTATION_PROMPT`. Read the constants for the exact wording; it is summarized here, not copied.

The system text gives the model a role: an expert medical-records clerk who splits scanned
workers' compensation files into their component documents and reports exact page ranges and
metadata.

The prompt then gives six sets of instructions:

1. **What counts as one document.** One document by one author or facility for one encounter,
   report or form: the unit a records reviewer would summarize as a single item. Most documents are
   short (one to three pages), because the most common mistake is lumping several short documents
   together. The window is described as a continuous excerpt that may start and end mid-document.
2. **How to count pages.** "Page N" is the N-th page of the file it was given, counted from 1.
   Printed page numbers are to be ignored, because they restart throughout a bundle.
3. **Coverage.** Every page belongs to exactly one document; records are in order, do not overlap
   and leave no gaps. A partial document at either edge is still reported. Blank pages never form
   their own record: a blank page attaches to the document before it, and blank pages before the
   first document attach to the first document.
4. **Where a document starts.** At its first physical page, including any cover sheet, transmittal
   letter or routing slip that travels with it. Strong start signals are a new letterhead or form
   header together with a new title, the first page of a form, or a new visit date or author within
   a run of same-type documents (consecutive progress notes are separate records). Not starts:
   "page N of M" continuation pages, attached lab tables, signature pages, a letterhead change
   inside one report, and the stamp, branding, disclaimer and distribution-list pages that often
   open or close a document. A long QME/PQME/AME evaluation that quotes many other records stays one
   record; a distinct supplemental report is its own record. Documents are not merged merely
   because they share a type and a date.
5. **What to record for each document**, as three fields:
   - `t`, the title: the document's own title or header wording (it may sit next to a label such
     as "Notes"), otherwise the document type. Commas are replaced with a dash. A title of the form
     "X vs Y" is reported as "Deposition".
   - `d`, the visit or encounter date of this document as MM/DD/YYYY (it may be near the signature
     at the end), ignoring fax, print and re-send dates, and never the date of injury.
   - `m`, the manual-check flag: `x` for substantial handwriting, checkbox forms, work-status
     reports and QME/PQME/AME reports, otherwise `-`.
6. **The answer format**, with a short example and "Return ONLY the JSON array". The format is
   also enforced by a response schema (below), so the prompt's example is a format reference, not
   the enforcement.

The prompt ends with a tiebreak: when the model genuinely cannot tell whether a page starts a new
document or continues the previous one, it must start a new record. See
[Why recall matters most](#why-recall-matters-most).

Two things are deliberately not asked for:

- **No injury date.** It used to be a field of this call. A window covers many documents, so a
  date read from a window spread onto neighbouring documents that state none. It is now read once
  per row, in isolation, at the end (see [Injury dates, read last](#injury-dates-read-last)).
- **No confidence rating.** A per-row confidence field was trialled and removed: on the two most
  error-dense test cases the model answered "high" on 231 of 232 rows, including every known
  near-miss (comment under `SEGMENT_RESPONSE_SCHEMA`). Suspicion is computed from the rows instead,
  by the verify pass.

## Windows: packing a large record into calls

One call cannot carry a whole record, so the record is split into overlapping windows by
`backend/app/services/windows.py` `byte_budgeted_windows()`. Two independent bounds apply, because
they limit different things:

| Bound | Limits | Why a single bound is not enough |
| --- | --- | --- |
| Byte budget (`window_budget_mb`, default 12.5) | Request size | Vertex caps an inline request near 20 MB after base64. Page density varies roughly 60-260 KB per page, so a page count cannot bound size: a dense 100-page chunk reached 24 MB. |
| Page cap (`window_max_pages`, default 100) | Request duration | A byte-light record packs a huge page count into one budget-sized call. One 241-page record fit a single 12.5 MB window, needed 179 s against a 120 s deadline, and failed every attempt. |

The page-cap value comes from a duration curve measured on the server (80 pages 20.2 s, 120 pages
39.9 s, 160 pages 54.5 s, 200 pages 106.3 s, 241 pages 179.0 s, per the comment on
`window_max_pages` in `backend/app/config.py`). Production windows of 180-188 pages had started
erroring, so 100 sits clearly below the failure onset. `max_pages` has no default in
`byte_budgeted_windows()` on purpose: a caller that skips the cap is the failure it exists to
prevent.

How packing works:

1. Each page's size is measured by writing it as its own single-page PDF
   (`page_raw_sizes()`). A multi-page window is slightly smaller than the sum, so packing against
   the budget stays conservative.
2. Starting at page `s`, the window extends one page at a time while the next page still fits the
   byte budget and the window is under the page cap.
3. A page that is larger than the byte budget on its own simply gets a window of its own, and no
   page is ever refused for its size. This used to fail on the budget, and a 141-page record with
   one 12.7 MB page was refused outright; later a per-page ceiling for Gemini refused a 223-page
   record over one 14.2 MB page (2026-11-11). Such a page now travels as an image (see the payload
   below).
4. The next window starts `overlap` pages before the previous window's end, so the model always has
   context on both sides of a seam. The effective overlap is capped at a third of the window
   (minimum 1) by `next_window_start()`, and the start always advances by at least one page. With
   a fixed overlap, dense regions packed 30-45 page windows and the step collapsed to a 2-4 page
   crawl, so the same pages were judged by many windows and false splits accumulated (measured on
   a test case, per the docstring).

The bounds depend on the backend answering the `segment` stage (`_window_byte_budget()` and
`_window_page_cap()` in `segment_engine.py`):

| Backend | Byte budget | Page cap |
| --- | --- | --- |
| Gemini | `window_budget_mb` | `window_max_pages` |
| vLLM | none in practice (1 TiB) | `min(window_max_pages, vllm_segment_max_pages)` |

On vLLM the raw PDF bytes are never sent (every page is rasterised to an image), so a budget in raw
bytes bounds nothing there. What does bound that request is the image count the pod accepts, which
`vllm_segment_max_pages` (default 30) mirrors.

Every setting named here is listed with its environment variable in the
[configuration reference](../reference/configuration.md).

## One call per window

`_window_rows()` makes one structured call per window through the provider seam, with both the
transport and the model resolved for the `segment` stage (`provider_for_stage("segment")` and
`Settings.model_for_stage("segment")`). See [Model providers](model-providers.md) for the seam and
[Model calls by stage](../reference/model-calls-by-stage.md) for every call's parameters.

**Payload.** The window goes first and the prompt last. The payload's shape depends on the backend
(`_window_parts()`):

- **Gemini** receives the window as one inline PDF. The Files API is not used: it existed only on
  the non-BAA Developer endpoint and was removed with the Vertex port. The window is cut by
  `backend/app/services/pdf.py` `slice_pdf()` from a reader opened once per record, not once per
  window: on a 5,077-page record a fresh pypdf reader cost 2.2-2.4 s per cut, with identical bytes.
  A window heavier than one request can carry (`GEMINI_INLINE_PDF_LIMIT`, 14 MiB; Vertex caps a
  request near 20 MB after base64) is sent as the labelled images vLLM gets instead
  (`rasterise.pdf_or_page_images()`). Because the byte budget sits below that limit, only a single
  page too heavy on its own ever reaches it, and it travels alone.
- **vLLM** cannot take a PDF, so each page becomes a JPEG, preceded by a `Page N` text label
  (1-based within the window) and one preamble that says a label is a position only.
  `backend/app/services/rasterise.py` `page_image_parts()` builds these parts. Loose images carry no
  position, so without labels the model had to count them, and a count that slips by one puts a
  boundary on the wrong page. The docstring of `_window_parts()` records the measurement: against
  reviewer-kept boundaries on three corrected records, exact agreement rose from 68.2% to 80.1%
  and misplaced boundaries fell from 45 to 7. The prompt text itself was left untouched, so its
  fingerprint and the quality baseline stay comparable.

**Call parameters.**

- `generate_structured` with `SEGMENTATION_SYSTEM`, the prompt, and `SEGMENT_RESPONSE_SCHEMA`.
- `temperature=0.0`, `top_p=0.95`, `top_k=40`. Segmentation is the only stage that sets `top_p`
  and `top_k`.
- `stage="segment"`, which on Gemini selects `segment_thinking_budget` (default -1, dynamic
  thinking). Thinking stays on because an A/B showed thinking-off regresses document F1 by
  over-segmenting (docstring of `Settings.thinking_for()`).
- No output-token cap is passed on Gemini. On vLLM the reply is capped at
  `VLLM_SEGMENT_MAX_OUTPUT_TOKENS` (default 8,192), over three times the largest legitimate
  answer: a window holds at most one document per page, and our model never started more than 30
  in any 30 pages, with titles of at most 189 characters.

**Schema.** An array of objects with `s` (first page), `e` (last page), `t`, `d` and `m`, all
required; `m` is constrained to `x` or `-`. An `id` property is also declared and never read: it is
kept so the Gemini request stays byte-identical to the one the seam replaced (comment on
`SEGMENT_RESPONSE_SCHEMA`).

**Parsing.** Markdown code fences are stripped and the reply is parsed as JSON. Each element goes
through `parse_segment_item()`, which accepts `title` as an alias for `t`, defaults a missing `d` or
`m` to `-`, and coerces page numbers to integers. An element that raises `KeyError`, `TypeError` or
`ValueError` is skipped so one bad element does not abort the window. Window-relative pages become
absolute pages (`s + window_start - 1`). Each row gets `injury_date = "-"` as a placeholder and its
`flag` from `m`.

**Concurrency and failure.** Windows are independent, so they run on a pool of
`segment_window_workers` threads (default 3); the provider's pacer caps the aggregate request rate.
Results are placed by window index so the merge sees them in order. Any window that raises fails
the whole job: a lost window is lost coverage, and a silently shorter document is worse than a
visible failure.

**An unusable reply is asked again, in halves** (#383). A reply cut off at the cap, not valid
JSON, or not a JSON list raises `_UnusableWindowReply`, and `_window_rows()` asks the same pages
as two overlapping halves (`_rows_from_halves()`): the first half ends in the middle, the second
starts `min(WINDOW_OVERLAP, pages // 4)` pages earlier, the first half owns starts up to and
including the second half's first page, and the second owns the rest - the window ownership rule
one level down. A half that is unusable too is split again. A window of 4 pages or fewer that
stays unusable still fails the job, so nothing is dropped silently. A plain retry would not help:
at temperature 0 the reply is deterministic, and on our model one 30-page window answered with
189,446 characters that never closed its list, byte-identical on a second run. A window that
answers is asked exactly once, on every backend. If the window pool exceeds its time budget, the job fails with a timeout error
(see [Timeouts](#timeouts) and [Errors and messages](../reference/errors-and-messages.md)).

## Seams: which window decides a boundary

Windows overlap, so pages near a seam are judged twice. `merge_window_rows()` keeps exactly one
answer per page using an ownership rule: window `k` owns row starts in `(start_k, start_(k+1)]`,
and the last window owns everything through the last page. The first window also keeps its row at
page 1.

The effect is that a document start on page `p` is always decided by a window that saw page `p - 1`
as well as page `p`. A boundary is a judgement about two adjacent pages, so the window that can see
both is the one that decides it; no document is cut at a window edge.

The one exception is a seam with no overlap. A page too heavy to share a window travels alone, so
its window overlaps neither neighbour. A window never owns a start on a page it did not see
(`_ownership_caps()` caps each window at its own last page): the heavy page's start is decided by
its own window, and the next page's by the window after it. Before 2026-11-11 the edge rule handed
both to a window that never saw the page, so both starts were dropped and the heavy page silently
joined the previous document. Each seam now costs at most a split the reviewer joins.

A worked example with two windows, pages 1-90 and 61-150:

| Row start on page | Decided by | Reason |
| --- | --- | --- |
| 1 to 61 | window 1 | window 1 owns `(0, 61]`; page 61 is window 2's first page, and only window 1 also saw page 60 |
| 62 to 150 | window 2 | window 2 owns `(61, 150]`; it saw each such page and the page before it |

After ownership filtering:

1. Rows are sorted by start page. If two rows share a start page, only the first is kept.
2. If no row starts on page 1, a row for page 1 is inserted with title `-`, date `-` and flag `x`,
   so the front pages are never uncovered.
3. **Every row's end is re-derived** as the next row's start minus one, and the last row ends on
   the last page. The ends the model reported are discarded.

So the output always tiles pages 1..N exactly, with no gaps and no overlaps, whatever the model
returned. Only the start pages carry the model's judgement.

### Where the seam sits on our model

`VLLM_SEGMENT_OWNERSHIP` (default `edge`, the rule above) changes the seam on our model only;
Gemini always uses `edge`.

- `middle`: window `k` owns starts up to the middle of its overlap with window `k+1`
  (`_ownership_caps()`), so a start inside the overlap is decided by the window that sees pages on
  both sides of it, not by the window whose first pages it is.
- `realign`: `middle`, plus one extra call where two neighbouring windows disagree about which
  pages start a document inside their overlap (its first and last page excluded). The later window
  is asked again from the last start the earlier window found in the first half of the overlap
  (`_realigned()`), left to right, at most once per seam. A failed re-ask keeps the first answer.

Why: a window must answer with a row starting at its own page 1, so a window that begins inside a
document answers as if it began one. On a run of identical two-page forms that puts every boundary
after it one page off: on 2026-09-28 a reviewer moved 67 of 117 boundaries of a 375-page record by
exactly one page on our model, five of six windows that began on a form's second page having taken
it for a first. On the 27-record exam (2026-10-15) the base model missed 11.9% of documents that
start within two pages of the window owning them, against about 5.5% further in, and the trained
adapter made twice the false splits there. Gemini showed no such effect. `middle` alone cannot
repair a window that kept the wrong rhythm through the half it owns, which is what `realign` is
for. Neither is the default until measured on the exam.

## Categorizing each row

Each row is then categorized by `_categorize()`: the category cascade runs on the title first and,
only when that is inconclusive, again on the text of the row's first pages (up to three pages,
12,000 characters). A low-confidence answer, or an `x` from the model's manual-check field, leaves
the row flagged `x`. Rows are independent, so they run on `classify_workers` threads (default 4).

If that pool runs out of time, the unfinished rows are not lost: each gets category `100`, flag
`x` and method `timeout`, and the job continues.

The cascade, the escalation and the `method` values are explained in
[Categorization](categorization.md).

## The verify pass: suggestions, never merges

The tiebreak deliberately over-splits, so some boundaries are false splits. The verify pass
(`backend/app/services/verify_pass.py` `verify_and_merge()`) looks for likely false splits and
marks them for the reviewer. It runs only when `verify_merge` is true (the default) and after
categorization, because it uses the categories to choose what to check.

**Choosing suspects (`suspect_indices()`).** Suspicion is computed from the rows, never asked of
the model. A boundary is *triggered* when the row has the same category and the same known date as
the row before it, or when the row is at most two pages long (`SHORT_ROW_PAGES`). Two nets exist:

| Net | Setting | Boundaries checked |
| --- | --- | --- |
| Wide (default) | `verify_triggered_only=false` | Every boundary, triggered ones first |
| Narrow | `verify_triggered_only=true` | Triggered boundaries only |

Either list is truncated to `verify_suspect_cap` (default 200). The docstring notes the cap does
not bind in practice (roughly 88 boundaries per record), which is why the narrow net exists as a
separate switch.

**Checking one boundary (`_same_document()`).** For each suspect row B and the row A before it:

1. Render A's last page and up to two of B's pages (`FRAGMENT_PAGE_CAP`) as PNG at 120 dpi
   (lower only for a page declared absurdly large: `_MAX_IMAGE_MEGAPIXELS`; see
   [OCR and page text](ocr-and-page-text.md#a-page-declared-too-large)).
2. Send the images first and the prompt last. The prompt refers to the images by position ("The
   first image is the LAST page of document A"), so the model should see them before reading those
   references.
3. The prompt carries each row's pages, category, date and title, and the rule: answer YES only for
   clear continuation evidence (continued pagination, a sentence or table flowing across the
   boundary, the same author and visit continuing, an attachment the report references); sharing a
   type, date or letterhead is not enough; unclear means NO.
4. When `verify_use_text` is true (the default), OCR text is appended: the last 1,200 characters of
   A's last page and the first 1,200 of B's first page. OCR failure falls back to images only.
5. The answer is constrained to `YES` or `NO` (`generate_choice`, stage `verify`, model
   `verify_model`, which defaults to `genai_model`).

Only an exact `YES` counts as "same document". Any error keeps the boundary, and a boundary the pool
did not reach before its deadline is simply left unverified and kept. Merging on missing evidence
would hide a document.

**Applying verdicts (`_apply_verdicts()`).** Production calls the pass with `auto=False`: every
refuted boundary sets `suggest_merge = true` on row B, and no row is removed. The review editor then
shows a "Likely same doc - merge?" button on each such row and an "Apply N suggested merges" button
for all of them (see [The frontend workbench](frontend-workbench.md)). An `auto=True` mode exists
that absorbs refuted rows into the previous one (collapsing a run of refutations into one row and
carrying an `x` flag over); production does not use it.

The engine logs `verify pass: {'suspects': n, 'suggested': k}` for every run.

**Hints that follow the reviewers' joins (`VISIT_MERGE_HINTS`, off by default).** When
`visit_merge_hints` is true, these things change, and none of them ever merges a row:

- the verify pass asks the model only about a boundary between two rows of the SAME known date; a
  boundary across two dates, or with a date missing, is not sent and gets no hint, and the log adds
  `'dropped_cross_date': n`. On 283 finished records a hint was right 54% of the time on one date
  against 19-23% across dates;
- nor does it ask about a boundary with a diagnostic study (category 3) on either side, or with a
  lab result (category 14) on exactly one side (`verify_pass._kept_apart()`, logged as
  `'dropped_diagnostic_or_lab': n`). Two labs (14 | 14) are still asked; reviewers split those
  about evenly. The senior reviewer's rule is that diagnostics are always separate, and on two
  records reviewers finished with these hints, 8 of the 11 verify-pass hints they rejected were such
  a boundary, against 1 of the 13 they applied;
- every boundary between one visit's pieces gets `suggest_merge` with no model call
  (`visit_merge.hint_visit_pieces()`, logged as `visit merge hints: m`). The pieces are the visit
  merge's candidates (described below) plus a PR-4's (`visit_merge.hint_candidate_indices()`): a
  category 2 row next to a 1 or another 2 of the same date, or next to an RFA or a work status.
  A boundary below an RFA or a work status is hinted only when that row is itself hinted into the
  visit above it, so applying the hints never makes a row that opens on the form (see "A merged row
  never opens on an RFA or a work status" below) - with one exception: a work status right before
  a PR-2 or a PR-4 of its date is hinted. The senior reviewer's error log, 2026-12-17, asked for a
  merge flag on a work status slip and the first report after it, and on a work status report
  and the progress report after it; on the live box, where such a work status follows no visit
  of its date, reviewers joined it into the PR-2 274 times of 321 and into the PR-4 22 of 40. An
  RFA before its visit stays unhinted (joined 73 times of 188). A hint only: the merges below
  keep the rule. Not 1 | 5 or 2 | 5, which reviewers join
  9-26% of the time, and not two rows of category 8, 9, 10, 13, 14 or 15, where Gemini's drafts
  and ours disagree or the rate is low. Measured on the
  reviewers' finished records, the PR-4 pairs added 179 hints on Gemini's drafts (283 records),
  134 of them joined (75%, against 77% for the visit rule on the same records), and 29 on our
  model's (21 records), 19 joined (66%, against 93%). Not when `merge_visit_pieces` is on, which
  merges the visit pieces instead; its own candidates do not include a PR-4;
- a deposition's closing paperwork cut off as a short row of its own gets `suggest_merge` with no
  model call (`backend/app/services/deposition_tail.py` `hint_deposition_paperwork()`, logged as
  `deposition paperwork hints: m`): a row of at most 6 pages directly after a category 9 row whose
  title names deposition paperwork (certificate, errata, signature, stipulation, procedure,
  reporter, read and sign, correction sheet, witness, index, exhibit, attestation, jurat, oath).
  Reviewers joined such rows back 15 of 16 times on Gemini's drafts and 2 of 2 on ours; a short row
  after a deposition with any other title only 12 of 57 and 1 of 10, so only the titled rows get a
  hint.

Measured against what reviewers joined (a hint is right when the reviewer joined that boundary away;
"covers" is the share of all their joins the hints point at), today against with the setting: a
Kaiser printout 26% right and 58% covered against 65% and 83%; one reviewer's 1,885-page record 67%
and 3% against 97% and 84%; Gemini's drafts of three reviewers' finished records 35-41% and 21-27%
against 55-71% and 57-60%. With so many right hints the "Apply N suggested merges" button becomes
worth using, but it also applies the few wrong ones, and a wrong merge hides a document.

> **Note:** The oracle's measured figures (wide net 57.4% precision at 49.0% recall, narrow net
> 60.2% at 45.6% on 31% fewer calls, over 28 reviewer-corrected records) were taken before the
> images-first reordering and have not been re-measured. The code comments say only the shape of
> the trade survives: the narrow net buys precision with recall. Do not quote the levels as current.

## An evaluation's pieces, merged into it (on by default)

When `suggest_evaluation_pieces` (`SUGGEST_EVALUATION_PIECES`; the default since 2026-12-11, off
until then - so on the live box none of these suggestions had been offered) or
`auto_merge_evaluation_pieces` (`AUTO_MERGE_EVALUATION_PIECES`, the default since 2026-12-14) is
true, a pass runs after the verify pass (`backend/app/services/evaluation_pieces.py`
`mark_evaluation_pieces()`).
The senior reviewer, 2026-11-02: "for QME/AME reports (or any report that has a Medical Record
Review as part of the report), the segmentation is splitting the individual summaries as different
entries, despite just being a summary as part of the larger report." It came back on 2026-11-05 with
a record cut into some thirty pieces across three evaluations. The prompt already says to keep an
evaluation whole, but a window that starts inside its records review sees a run of dated summaries
of other records, each looking like a document.

**A piece.** From each category 12 or 13 row the pass walks forward over the following boundaries
while the page label runs on across the cut: the label printed in the page's first or last four
lines ("Page 7", "Page 7 of 40", "7 of 40") is one more than the page before's, under the same total
when both state one. Each row it crosses is a piece, whatever its category: a summary of an earlier
evaluation inside the records review is filed 12 or 13 itself, and the walk goes on through it. The
walk stops at the first cut where the label does not run on - the next document starts its own
numbering or carries none. A page number quoted in the body is not a label.

**Its own numbering.** A walk starts only when the evaluation's numbering begins with it: the first
label among its first three pages is no higher than that page's place (its first page 1, its second
1 or 2, its third 1 to 3). A fax transmission or Bates numbers stamp every document in the bundle
and would run on through all of them.

The first version (#656) also required evaluator wording (QME, AME, medical-legal) on both pages of
every cut, and stopped at the next 12 or 13 row. A records review rarely names the evaluator on its
pages, so it found few of the pieces (below).

**A report numbered "N T".** Some evaluations number their pages with a bare footer: two numbers
alone on one of the page's last lines, the page and the report's total ("37 72"). That footer also
says where the report ends: page N of T puts its first page N - 1 pages back and its last T - N
pages on. When at least three pages agree on one first page (the evaluation's row's first page, or
one of the two after it when the cover is unnumbered) and one total, the end lies inside the record,
and a page within two of the end carries the footer too, every row starting inside those pages is a
piece (`_numbered_extent`), even where the OCR missed the footer on a page. A reviewer, 2026-12-11,
on a psychiatric QME whose records summary was cut into 27 rows of earlier dates: "instead of
breaking down keep it together under cat. 13 - they have page numbers and heading to recognize".
The walk above found none of them: the footer is "37 72", not "Page 37", and its OCR dropped on a
few pages. Only the bare footer at the bottom counts: read from the first lines as well, or from
"Page N of T" labels, the extent marked 77 ticked documents reviewers kept on the live box - a fax
or Bates stamp numbering the whole bundle from the evaluation on.

**Marked in segmentation.** A piece gets `suggest_merge`, the flag the verify pass sets, and a
mark (`evaluation_piece`) that lives only until the draft is stored. No boundary moves in
segmentation, nothing already suggested is cleared, and there is no model call: it reads the
stored page text. With no page text it does nothing.

**Merged in the reviewer's copy.** The senior reviewer, 2026-12-14: "the QME/AME review of
records should always be merged together with the rest of the report, so yes it can be
automatic." With `AUTO_MERGE_EVALUATION_PIECES` on (the default), when the draft is stored
(`backend/app/worker/tasks.py` `_reviewer_rows()`) each evaluation and the marked pieces right
after it become one row in `review_rows` (`evaluation_pieces.auto_merge_evaluation_pieces()`):
the evaluation's category, title, date and classification, its start and its own merge hint,
the last piece's end, flagged if any of them was. `segment_rows` keep every piece, so every
measurement of the draft stays honest and the editor can offer Split back: when the record is
read, `_auto_merged_pieces()` in `backend/app/api/documents.py` rebuilds the spans from the
pieces (`evaluation_pieces.merged_evaluation_pieces()`: an evaluation row followed by rows
carrying `suggest_merge`, ending at any of them), and a review row whose pages still match one is
sent with `merged_pieces`. The mark's hover says the pieces of one QME/AME report were merged.
The evaluation is merged before one visit's pieces (`AUTO_MERGE_VISIT_PIECES`): a visit dated
inside its records review is part of the report. Off, the pieces stay rows of their own with the
suggestion on them, merged with one click each.

**Measured**, read-only on the live box (2026-11-05): the newest draft of 502 records holding a
category 12/13 row, against the reviewer's final rows. A draft start strictly inside a final 12/13
row is a piece the reviewer merged into the evaluation: 382 of them. The pass marks 325 rows: 267 of
those pieces (70%; 97 of the 131 on exported records), 43 rows reviewers kept as unticked rows of
their own, 3 they merged into something else, and 12 they kept as ticked documents (6 in one
record). The first version marked 108: 69 pieces (18%), 31 unticked, 8 ticked. Its own measurement
(67 of 80) had counted only cuts whose pages carried the evaluator wording, so it overstated what it
found. On the 2026-11-05 email's record the pass marks all 33 pieces of the three evaluations and
nothing else. Without the "its own numbering" check the walk found 294 pieces but marked 73 ticked
documents, most in records stamped page by page across every document. Most pieces it still misses
sit at a cut where a page has no label (the footer was not read, or the review is unnumbered);
bridging one unlabelled page found 10 more and was left out for the rules it adds. Such cuts rose
in October: merged pieces inside evaluations were 1-2 a month July to September and 75 in October.

Measured again 2026-12-11 on the finished records, with the bare footer: of the 700 draft starts
reviewers had merged into an evaluation, the walk marks 494 and the footer 27 more - all in the
reviewer's record above, all merged - for 521; among the other rows it marks, reviewers kept 54 as
unticked rows of their own, 4 as ticked documents and merged 3 elsewhere. The pass was then turned
on by default: the senior reviewer had said of one visit's pieces (2026-12-09) "we can let the user
decide ... something in the 'Needs Look' tab too", and these are suggestions of the same kind.
Asked directly on 2026-12-14, the senior reviewer said the merge itself can be automatic, so
since then the reviewer gets those 521 pieces already merged, and the 4 ticked documents and 3
rows merged elsewhere behind Split back.

The engine logs `evaluation pieces: {'evaluation_pieces': n}` when the pass runs, and the segment
job `auto evaluation merge: {'evaluations': n, 'merged': m}` when the reviewer's copy is written.

## Merging one visit's pieces (off by default)

When `merge_visit_pieces` is true (`MERGE_VISIT_PIECES`, default false), a second boundary pass
runs after the verify pass and before the injury dates
(`backend/app/services/visit_merge.py` `merge_visit_pieces()`). It applies the reviewers' answer of
2026-10-28 - "for visits you can always merge them if it's from the same doctor", an RFA or a work
status of the same doctor and date included, "Diagnostics are always separate" - to the draft, so
the reviewer does not merge a visit's pieces by hand. On one reviewer's 1,885-page record on our
model, 122 of 148 row edits were such merges. The export folds these entries anyway
(see [Summarization](summarization.md)); this pass makes the review page show one row too.

**Candidates (`candidate_indices()`).** Two adjacent rows with the same known date where both are
visit documents of one category (1 and 1, or 5 and 5), or one is a visit document and the other
joins a visit: a category-10 row whose title names a Request for Authorization, or a row whose title
names a work status, whatever its category. The title patterns are the export fold's own. Never a
diagnostic study (category 3), never two dates, and never a category-1 row next to a category-5 row:
the fold leaves that pair apart too, since nothing has measured how often it is one visit.

**A merged row never opens on an RFA or a work status (`_runs_start_with_a_visit()`).** A boundary
whose upper row is an RFA or a work status is a candidate only when that row is itself a candidate
with the visit above it - a PR-2 cut around its own RFA page is still one row, opening on the PR-2.
An RFA or a work status BEFORE its visit stays its own row; the export fold still puts it into that
visit's entry with the report leading. The senior reviewer, 2026-11-24, on our model: an RFA and the
History and Physical after it, one date, merged into one category-1 row, "would only summarize it as
a Category 10" until he split them, and "Usually it would correctly summarize it as a Category 1".
A summary reads the row's pages in order, and the category 1 prompt lists a Request for
Authorization among its document types, so a row that opens on the form is summarized as the form.
On Gemini the body was right, but the summary's title is read from the first page: measured
read-only on the live box the same day (795 records), the title named the work status or the RFA on
111 of 296 visit rows that open on one, against 41 of 547 that open on the visit, and reviewers
retitled 44% against 22%. The same rule holds for the merge below, the automatic merge and the
hints. A hand merge in the workbench makes such a pair the visit's row as well
([The review workbench](frontend-workbench.md)), and the title call reads the visit's page of a
row that still opens on a form, and the report's last page of a row that ends on one
([Summarization](summarization.md)).

**The check (`_same_author()`).** One `verify`-stage call per candidate, through the provider seam:
the first and last page of each row as images, then the rows' metadata and the question whether the
same doctor or provider wrote or signed both. The same clinic, date or form is not enough. Only an
exact `YES` merges; any error, an unclear reply, or a boundary the pool did not reach before its
deadline keeps the split.

**The merge.** The merged row keeps the visit document's category, title and classification, starts
where the first piece starts and ends where the second ends, and carries the review flag `x` when
either piece had it. A run of confirmed boundaries collapses into one row. The engine logs
`visit merge: {'candidates': n, 'merged': k}` and one line per merge with the two page ranges.

> **Note:** Not measured. It changes what segmentation decides, and a wrong merge hides a document,
> so it ships off and is turned on per box after a measurement there.

## Merging one visit's pieces automatically, with Split back (off by default)

When `auto_merge_visit_pieces` is true (`AUTO_MERGE_VISIT_PIECES`, default false), the same
candidates are merged with NO model call, when the reviewer's copy of the draft is written
(`backend/app/worker/tasks.py` `_store_segment_rows()`, `visit_merge.auto_merge_visit_pieces()`).
The senior reviewer, 2026-11-05, on whether the suggested merges for one visit's pieces may be
applied automatically: "I would say yes, it is fairly rare that they are wrong so it would save a
lot of time." It cannot be on together with `merge_visit_pieces`; the app refuses to start.

**What it merges (`auto_merge_runs()`).** The candidates above, chained into runs, never a PR-4
pair or a deposition's paperwork (those stay hints). A run never holds a category-1 visit and a
category-5 visit: a work status or an RFA between the two goes with the category-1 side, the export
fold's order, and only after it, since a run starts with a visit document. So `1 | work status | 5`
becomes `1+work status`, `5`, and `5 | work status | 1` becomes `5`, `work status`, `1`; the fold
still puts that work status with the category-1 visit. On the live copy reviewers kept the therapy
note apart in 5 of 10 such runs. The merged row is built like the model-checked merge's: the
visit document's category, title and classification, the first piece's start and merge hint, the
last piece's end, flag `x` when any piece had it. The worker logs
`auto visit merge: {'runs': n, 'merged': k}` and one line per run with its pages and number of
pieces.

**Only the reviewer's copy.** `review_rows` get the merged rows; `segment_rows` keep every piece,
so every measurement of the draft stays a measurement of the machine, and nothing has to be stored
to undo a merge. Hints for a merged-away boundary are not shown, because that boundary is no longer
a row.

**Split back.** When the record is read, `_auto_merged_pieces()` in
`backend/app/api/documents.py` recomputes the runs from the newest segment job's `segment_rows` by
the same rule, and a review row whose pages still match a run is sent with `merged_pieces`. The
editor marks it "Merged from N pieces" with a Split back button that puts the pieces back in its
place ([The review workbench](frontend-workbench.md)). Once the reviewer changes that row's pages,
the pieces no longer match and nothing is offered.

**Measured wrong** (the reviewer had kept the two apart): our model's drafts 28 of 420 merges
(6.7%), in 10 of 21 records, 13 of them on one Kaiser record where one entry per day now wants them
merged; Gemini's drafts 273 of 1,198 (23%), on records finished before the 2026-10-28 rule, when
reviewers merged less. That is why a wrong merge has to be visible and undone in one click.

## A hospital paper's date (admission, not discharge)

After the merges and before the injury dates, `backend/app/services/admission_dates.py`
`date_unsigned_hospital_papers()` re-dates a row by its admission date when its pages show it has
no date of service and no signed date - the senior reviewer's order of 2026-12-09, for every kind of
report: "if there is a Date of Service (DOS) we should take that date, otherwise we should look for
a date next to a doctor signature ... then third priority comes admit date, then discharge date". It
reads the stored page text (`page_text_fn`), makes no model call, and runs on both backends.

A row moves only when all of these hold: its first page labels exactly one admission date and one
later discharge date; no date anywhere on its pages follows a date-of-service label (date of
service, DOS, visit, exam, evaluation, encounter or appointment date, date seen, or the date of a
surgery, operation, procedure, study or collection); neither date sits beside a signature word
(signed, signature, e-signed, authenticated, attested, verified, finalized, dictated, transcribed,
cosigned); the row's date is the discharge date and that date is printed only right after its
"discharge" label; the row is not a diagnostic study, an operative report or a lab result (3, 8,
14); and it is at most 20 pages. Anything less certain keeps the model's date. The engine logs
`admission dates: n`.

**Why a rule and not the prompt.** Measured read-only on the live box: where one of the two dates
sits beside a signature, the draft already takes that date (117 of 120 rows signed on admission, 74
of 77 signed on discharge), so one stay's papers signed on different days rightly differ. The error
is the third step: on November and December drafts, of 414 rows with both dates and no date of
service, 74 with neither date beside a signature took the discharge date, 58 of them where nothing
but the discharge label prints that date. Telling the model the order in the segmentation prompt
did not fix it: on the production windows of those records, two runs of today's wording took the
admission date 37 and 36 times and the discharge date 35 and 38, and the reviewer's order 30 and
44. Over every stored draft the rule moves 63 rows of 3,418 whose first page names both dates: 40
General paperwork, 19 discharge summaries and 4 visits.

## A date read with day and month swapped

Right after the admission dates, `backend/app/services/date_order.py` `date_swapped_rows()`
puts back a row's date whose day and month were read the wrong way round. The senior reviewer's
error log, 2026-12-17, on our model: a page headed "Date of Visit: 03-Sep-2024" was dated
03/09/2024 - "Dates written as DD-Mon-YYYY must be parsed with the month name." A row moves only
when its date is MM/DD/YYYY with both numbers 12 or less and different, its first page prints a
date by the month's name whose day is the row's month and whose month is the row's day in the
same year, and the row's own date is printed nowhere on its first page, in figures or by name.
No model call; both backends; the engine logs the count beside the admission dates'. On the
live box Gemini's drafts carried such a swap on 2 of 1,238 rows whose first page prints a
day-month-name date: the rule is for our model.

Last of the four, `backend/app/services/stamp_dates.py` `date_forms_by_their_own_date()` takes a
row OFF a stamp. The senior reviewer reported the same mistake five times across his logs of
2026-12-18, 12-21 and 12-22, on both models: a Request for Authorization dated from an insurer's
received stamp ("SCIF RECD DATE"), a second from a bill header, a third from a fax transmission
date, and a Work Activity Status Report from its fax date. His changelog states it as one rule -
"Never use a fax header, print, received or transmission date as the date of service. For an RFA,
use the signature date on the form."

A row moves only when all of these hold: its first page labels exactly ONE own-date (a date of
service, visit, exam or encounter date, a signature date, or the date it was served) and exactly
ONE different stamp date (fax, received, printed, entered, scanned, transmitted, bill); the row's
date IS that stamp date; the stamp date is printed nowhere on any page of the row except as a
stamp's own date; and the row is at most eight pages. Categories 3 and 14 are left to
`study_dates`, which runs first and settles them from the same labels. No model call; both
backends; the engine logs the count beside the other three.

Two of the reported cases are deliberately out of its reach. A charting note dated from the print
date in its page FOOTER prints only "Date:" there, with no stamp word, and treating a bare "Date:"
as a stamp would reach half the records on the box. A page that labels both a visit date and a
signature date makes the pass abstain rather than choose between them, because the reviewer's own
order (2026-12-09) puts the date of service first and the signed date second, and deciding which
label is which is what the model is for.

## Injury dates, read last

After verification, each row's injury date is read once, in isolation, by
`backend/app/services/summary_doi.py` `extract_injury_date()` on a pool of `doi_workers` threads
(default 4). The call sends only that row's first pages (at most ten), so the model has no
neighbouring documents to copy a date from.

It runs last because the read is defined by a page range, and it must run after every step that
could change a range. It replaced two earlier reads that never reconciled: one inside the window
call (which spread one document's date onto its neighbours) and one at summarize time (whose value
won, so a reviewer's correction was discarded). The row is now the single source of the injury
date. A failed read, or a pool timeout, leaves `-`, which means "states none".
[Summarization](summarization.md) explains how the date is used downstream.

## Timeouts

Every pool drain in the engine is bounded by one size-aware budget,
`Settings.pool_timeout(total_pages)`:

```text
pool_timeout = max(1, max(job_timeout, pages * job_timeout_per_page) - future_timeout_margin_seconds)
```

With the defaults (3,600 s, 20 s per page, 120 s margin) a 100-page record gets 3,480 s and a
1,000-page record 19,880 s. Each pool gets that budget from the moment it starts draining
(`backend/app/services/pools.py` `drain_pool()`). What an unfinished item means differs by pool:

| Pool | On timeout |
| --- | --- |
| Windows | The job fails: lost coverage is not recoverable. |
| Categorization | Unfinished rows become `100`, flag `x`, method `timeout`; the job continues. |
| Verify | Unfinished boundaries stay unverified and keep their split. |
| Injury dates | Unfinished rows keep `-`. |

## What gets stored

The engine returns row dicts with `start`, `end`, `title`, `date`, `injury_date`, `flag`,
`category`, `method` and, when the verify pass ran, `suggest_merge`. The worker then
(`_store_segment_rows()`):

1. Copies every existing `ReviewRow` of the document to `replaced_review_rows`, tagged with this
   job, then deletes them.
2. Writes each row twice from one shared dict: an immutable `SegmentRow` tied to this job, and an
   editable `ReviewRow` that the reviewer changes. Writing both from one dict keeps the two copies
   from drifting.
3. Sets each `ReviewRow.include` from the category's `summarize_default` in the live catalog.

Re-running segmentation therefore replaces the document's rows and every reviewer correction on
them in the editor. The replaced rows are kept in `replaced_review_rows`, one generation per
re-segment, so the corrections remain available as ground truth and training data. The worker counts the corrections it is about to destroy and, if there were any, writes a
`segment.rows_replaced` audit row after the new rows exist. The `fresh` flag on
`POST /api/documents/{id}/segment/start` is accepted and currently does nothing: segmentation keeps
no checkpoints, so every run recomputes every window.

After the rows are stored the job also extracts the report header, best-effort; see
[Pipeline and jobs](pipeline-and-jobs.md). The tables are described in the
[data model reference](../reference/data-model.md).

## Why recall matters most

The two segmentation errors do not cost the same:

- **An over-split** (one document cut into two rows) is visible. The reviewer sees both rows and
  merges them with one click, and the verify pass has probably already suggested it.
- **An under-split** (two documents in one row) is invisible. The second document is never listed,
  never summarized, and nothing downstream surfaces it.

So the design is biased toward the visible, fixable error at every step: the prompt's tiebreak
says "start a new record", the verify pass only ever suggests merges, a failed or unfinished
verification keeps the split, and a lost window fails the job rather than returning a shorter
document.

The measurement that matters is boundary recall against hand-labelled ground truth. In the
2026-07-08 bake-off on a 227-page case with 51 hand-labelled documents (run on `gemini-2.5-flash`,
`experiments/a1-segmentation/CASE3-BAKEOFF-RESULTS.md`), the windowed method found every boundary
(recall 1.00) at precision 0.69. The prompt has changed since then, so treat those numbers as the
historical baseline, not the current level. Any change to the prompt or the schema needs a new
measurement, not an opinion.

## Design decisions and their reasons

- **Temperature 0, a schema-enforced JSON reply and a tolerant parser.** The first Gemini
  segmentation ran at temperature 1.5 with a self-contradictory in-prompt JSON example and a parser
  that aborted the whole batch on one malformed element. Fixing those three defects, rather than
  abandoning the model, is what made model segmentation usable (historical record:
  `legacy/docs/decisions/0004-segmentation-b1-fixes.md`).
- **Overlapping windows with ownership, instead of fixed chunks.** Fixed page chunks give the model
  no context across a chunk edge (the chunk-boundary problem the 0004 decision record deferred).
  Overlap gives every seam context, and ownership decides each boundary exactly once.
- **Alternatives measured and rejected.** The bake-off above compared the windowed method with a
  pairwise check of every adjacent page (226 calls, lower F1), an "accumulate pages until the
  document ends" method (recall 0.86) and a binary-search range probe (recall 0.65). The windowed
  method matched the best recall at two calls.
- **No self-reported confidence.** It was measured to carry no signal (231 of 232 "high").
- **Dynamic thinking kept on for segmentation**, because thinking-off over-segments.
- **Page labels on the vLLM path**, because image position has to be stated when there is no PDF
  container; measured, and the prompt left unchanged to keep the baseline comparable.
- **A heavy page gets its own window** rather than failing the record.
- **vLLM packs by page count only**, because a raw-byte budget describes a transport that path does
  not use.
- **Verify suggests, never auto-merges**, because a wrong auto-merge hides a document, the worst
  error class.
- **The prompt version is computed, not hand-bumped.** `PROMPT_VERSION` in `gemini.py` stays at `3`
  as a historical stamp. A hand-bumped constant went unbumped through about a dozen prompt changes,
  so jobs now carry a fingerprint computed from `SEGMENTATION_SYSTEM` and `SEGMENTATION_PROMPT`
  (`backend/app/services/provenance.py` `job_prompt_fingerprint()`).

## Before you change it

- **Measure first.** A prompt, schema or window change needs a before/after measurement against
  reviewer-corrected or hand-labelled boundaries. The harnesses are in `backend/scripts/eval/`
  (`segmentation_boundary_ab.py`, `segmentation_cap_ab.py`, `window_duration_curve.py`); see the
  [scripts reference](../reference/scripts.md).
- **Keep `stage="segment"` on the call, and resolve transport and model through the same stage.**
  Another stage string silently selects a different thinking budget, and a bare `get_provider()`
  resolves the transport for `summarize` while the model resolves for `segment`.
- **Rebuild the classifier image.** `segment_engine.py`, `windows.py`, `verify_pass.py`,
  `visit_merge.py` and `classification.py` run on `segment-worker`, which uses `mrr-backend-classifier`. Building only
  `api` leaves the worker on the old code. See [Deploy to the server](../how-to/deploy-to-the-server.md).
- **Window settings are environment-tunable without a rebuild.** `WINDOW_BUDGET_MB`,
  `WINDOW_MAX_PAGES`, `WINDOW_OVERLAP` and `SEGMENT_WINDOW_WORKERS` are passed through
  `docker-compose.yml`; a setting reaches a container only when compose names it (see
  [The configuration model](configuration-model.md)).
- **Re-segmenting destroys reviewer corrections** for that document (audited, not prevented).
- **Tests:** `backend/tests/test_windows.py`, `test_segment_engine.py`,
  `test_segment_engine_request.py`, `test_segment_thinking.py`, `test_verify_pass.py` and
  `test_visit_merge.py`. See
  [Run the tests](../how-to/run-the-tests.md).

## Related pages

- [Categorization](categorization.md) - the cascade that runs on every row.
- [Duplicate detection](duplicate-detection.md) - the reviewer-started check that follows review.
- [OCR and page text](ocr-and-page-text.md) - where escalation and verify text come from.
- [Pipeline and jobs](pipeline-and-jobs.md) - the job around this engine.
- [Model calls by stage](../reference/model-calls-by-stage.md) and
  [Model providers](model-providers.md).
- [Job and document states](../reference/job-and-document-states.md).
- [Configuration reference](../reference/configuration.md).

<!-- reviewed: 2026-09-30 -->
