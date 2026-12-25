# OCR and page text

This page explains how the app turns PDF pages into text: Tesseract over Poppler, the DPI and
timeout rules, the `page_texts` store that extracts each page once, how an errored page differs from
a blank one and when a page is read again, the OpenMP thread limit, and the speed-ups that were
measured and rejected.

## Why it exists

Every stage needs the words on the pages: categorization reads a sub-document's first pages, the
duplicate check compares whole sub-documents, and summarization falls back to page text for
anything it is not given. The records are hundreds to thousands of pages, and reading one page
costs about 2 seconds of rasterising and Tesseract time. Before the store existed the same page was
read up to four times per document (segmentation's categorization, classify, dedup and summarize)
and thrown away on every re-run (`backend/app/services/page_text.py` and `backend/app/models.py`
`PageText` docstrings).

The comments put numbers on it: the OCR pass is roughly half the wall-clock time of a segment job.
One 297-page record segmented three times took 1,463 s, then 810 s and 715 s once its page text was
stored (`backend/app/config.py` comment on `page_text_workers`). That is why the pass now starts at
upload, before anyone presses Identify (below).

## How one page is read

Two system binaries do the work, both installed in the backend image (`backend/Dockerfile`:
`tesseract-ocr`, `poppler-utils`):

- Poppler, through `pdf2image`, renders the page to an image. When Poppler draws a page pure
  white, MuPDF (PyMuPDF) draws it again (`backend/app/services/page_render.py`); see
  [A page Poppler draws white](#a-page-poppler-draws-white).
- Tesseract, through `pytesseract`, reads the image.

```mermaid
flowchart TD
    C["Caller asks for page P"] --> X["page_text._extract(pdf, P)"]
    X --> R["ocr.extract_pages_with_report(pdf, [P])"]
    R --> T["_ocr_page_with_retries: up to 2 attempts"]
    T --> RA["_rasterize(first_page=P, last_page=P)<br/>DPI from _dpi_for_page, held to the render ceiling"]
    RA --> O["_ocr_image: pytesseract.image_to_string<br/>timeout OCR_TIMEOUT_SECONDS"]
    O -->|"text"| OK["(text, ok=True)<br/>blank if the text is empty"]
    O -->|"timeout or Tesseract error twice"| ER["(empty, ok=False)<br/>page reported errored"]
    RA -->|"Tesseract or Poppler missing,<br/>or PDF cannot be opened"| FF["raise OcrUnavailableError<br/>or PdfUnreadableError"]
```

The rules, all in `backend/app/services/ocr.py`:

| Rule | Detail |
| --- | --- |
| Every page is rasterised and OCR'd | Even when the PDF carries a text layer. See [Rejected optimisations](#rejected-optimisations). |
| DPI | `OCR_BASE_DPI` (default 200). That value was pdf2image's own default before it was made explicit. |
| Optional DPI cap | `OCR_MAX_LONG_EDGE_PX` (default 0, which disables it) lowers the DPI of an oversized page so its long edge fits; it never raises the DPI. Page sizes are read once per file and cached. |
| Render ceiling | Every render, whatever DPI was asked for, stays within `MAX_RENDER_MEGAPIXELS` (150) and a side Tesseract can read (`MAX_RENDER_SIDE_PX`, 32,000; it cannot read an image over 32,767 px on a side). `_rasterize` lowers the DPI of a page that would render past either, through `render_dpi`, and never raises it. See [A page declared too large](#a-page-declared-too-large). |
| A page Poppler draws white | An image in which every pixel is pure white is drawn again by MuPDF at the same DPI and mode, and MuPDF's drawing replaces it only when it shows ink (`page_render.redraw_blank_pages`). A page Poppler draws with any ink is returned untouched. See [A page Poppler draws white](#a-page-poppler-draws-white). |
| A page no renderer can read | When the read succeeded and found nothing, the text the PDF itself carries for that page is used, if it reads as text (`pdf_text_layer.text_for_page`). The page records `pdf-text-layer` as its engine. See [A page no renderer can read](#a-page-no-renderer-can-read). |
| One huge page at a time | A page that renders above `LARGE_RENDER_MEGAPIXELS` (75) is rendered and read while holding a lock (`one_large_page_at_a_time`), so a process reads one such page at a time; every other page reads in parallel as before. |
| `--dpi` flag | Passed to Tesseract only when a page was rendered below the base DPI. At the base DPI it is omitted. |
| Empty-page second pass | A page the default layout pass reads as empty is read again as one block of text (`--psm 6`), and that reading is kept only when it holds at least five words of three or more letters (`_FALLBACK_MIN_WORDS`). The default pass finds nothing on some grey, speckled form scans that `--psm 6` reads. A page that produced text is never read twice, and a truly blank page stays blank. |
| Black-and-white third pass | A page both passes read as empty is read once more as one block in black and white (`black_and_white`): its contrast stretched (`ImageOps.autocontrast`, 2% clipped each end) and cut at a fixed grey level (`_BLACK_AND_WHITE_CUT`, 150). The reading is kept only when it holds the five-word floor, reads as text (the Summaries tab's `summary_checks.page_hard_to_read`), and Tesseract's mean confidence in its words (`image_to_data`) is at least `_BW_MIN_CONFIDENCE` (45); otherwise the page stays blank. A page photographed with a phone - grey paper, soft light - reads as nothing in colour and as one block: a reviewer's work status report of 2026-12-15 was refused twice that way, and read 132 words in black and white at confidence 49. A cut chosen per page (Otsu's method) read nothing on it. Measured on the live box's pages stored with no text (2026-12-16): 89 would read; every read whose words are mostly real words scored 45 or more, the junk a dark scan turns into 41 or less; typed pages score 69-94. A page read by an earlier pass never reaches it. |
| Timeout | `OCR_TIMEOUT_SECONDS` (default 120) per image. pytesseract kills the Tesseract subprocess on timeout, so a hung page cannot hold a thread forever. |
| Retries | `extract_pages_with_report(..., retries=1)`: an errored page gets two attempts. A blank page is not an error and is not retried. |
| Fail fast on configuration | A missing Tesseract (`TesseractNotFoundError`) or missing Poppler (`PDFInfoNotInstalledError`) raises `OcrUnavailableError`. Every layer re-raises it rather than degrading to empty text. |
| Unreadable file | `PDFPageCountError` (corrupt, encrypted, truncated or missing file) raises `PdfUnreadableError`, a subclass of `OcrUnavailableError`, so it gets the same fail-fast treatment with a message about the file instead of the server. |
| Result | `(text, report)`, where `report` is `{"pages", "errored", "blank"}` and all three are lists of page numbers. |
| Windows hosts | `TESSERACT_CMD` points pytesseract at a Tesseract that is not on `PATH`. It is applied on first use and deliberately not passed through by `docker-compose.yml`, because a Windows path would break OCR in the Linux containers. |

The job error messages for the two fail-fast errors are listed in
[Errors and messages reference](../reference/errors-and-messages.md).

### A page declared too large

A PDF declares the size of each page, and a render multiplies that size by its DPI. On 2026-11-13 a
reviewer's record on the live box declared pages of 154 x 200 inches: 1,232 megapixels each at
200 dpi, about 3.7 GB of pixels held again by Poppler, pdf2image and Tesseract. The box (15 GB) ran
out of memory twice, reading the upload and then on Identify, and the kernel killed the worker
both times; the record stayed frozen until a later fix let a killed job end (see
[Pipeline and jobs](pipeline-and-jobs.md)). Tesseract would not have read those pages anyway: it
cannot read an image over 32,767 px on a side.

So every render is held to the ceiling above. It sits far above any real page. Measured read-only
on the live box on 2026-11-16, the declared size of every page of every record (787 records,
137,235 pages) at 200 dpi:

| Rendered size | Pages | What changes |
| --- | --- | --- |
| Up to 75 Mpx | 137,145 | Nothing. Every page up to 48 x 36 inches is here. |
| 75 to 150 Mpx | 57 | Same render; read one at a time in a process. |
| Over 150 Mpx | 33 | Rendered at a lower DPI: one page of 152 Mpx (198 dpi instead of 200), and 32 pages in the two records whose pages reach 1,232 Mpx. |

Every page up to 48 inches on its long side keeps its render (48 x 48 inches is 92 Mpx), which is
the size the rejected render cap below was measured on. The check-box read
(`backend/app/services/form_boxes.py`) asks for 200 dpi outright; that goes through `_rasterize`
too, and the boxes are measured at the DPI the page was really rendered at. The verify pass renders
its own page images (`backend/app/services/verify_pass.py` `_page_image`, 120 dpi) and holds them
to the same page size (`_MAX_IMAGE_MEGAPIXELS`, 54 Mpx at 120 dpi).

### A page Poppler draws white

Poppler gives up on some malformed pages without raising anything and draws them pure white. The
OCR then stores the page as read with no text, and summarize refuses every row made of such pages
("No readable text was found") before any model sees them.

Reported 2026-12-09: a 297-page record could not summarize 27 of its 54 documents. Its pages
216-294 hold real text in the PDF, but each page's content stream opens with a malformed operator
(`q1` where `q 1` belongs) before drawing a form XObject. Poppler drew all 79 white; MuPDF reports
the syntax error, skips it and draws the page. Identify still worked on Gemini, which reads the
record's PDF itself rather than page images.

`backend/app/services/page_render.py` redraws such a page with MuPDF, in every place a page is
drawn: the OCR (`ocr._rasterize`, also used by the check-box reader), the page images sent to a
model (`rasterise.page_image_parts`) and the verify pass (`verify_pass._page_image`). Only a
pure-white image is redrawn, and MuPDF's drawing is used only when it has ink, so every page Poppler
draws with any ink is unchanged and a blank sheet stays blank. The redraw holds a lock, because
PyMuPDF does not promise thread safety and the callers run in thread pools; it is rare enough to
cost nothing.

Measured read-only on the live box (2026-12-10): of 191,615 stored pages, 782 were stored as read
with no text, and 89 of them, in 4 records, are this case (79 the reported record).

A page stored before the redraw stays stored blank (see
[When a page is read again](#when-a-page-is-read-again)), and nothing reads it again on its own:
`_load_page` serves a row stored with `extract_ok = true` as it stands, so summarizing again refuses
the row exactly as before. The stored text is refreshed once with the admin CLI (without `--apply`
it only lists, changing nothing):

```bash
docker compose exec api python -m app.cli pages reread-blank
docker compose exec api python -m app.cli pages reread-blank --apply
```

It lists record ids, owners and page counts (never a file name), takes `--document <id or prefix>`
to limit it, and overwrites only a page still stored as read with no text
(`page_text.reread_blank_pages`).

### A page no renderer can read

A page both renderers draw white is not always empty. Some scans carry the picture of the paper
plus the sender's own OCR laid over it in invisible render mode, which is how a scanned PDF becomes
searchable; when the content stream is malformed the renderer skips the picture and draws white
while the text-showing operators still parse. The page is blank to every camera and complete to a
text reader.

Reported 2026-12-23 on our model: a record could not summarize 15 of its 23 documents, pages 91 to
147, every one of them clinical - progress notes, a physical therapy initial evaluation, final
reports. The reviewer said the pages look clear in the preview and open blank in the PDF itself.

`backend/app/services/pdf_text_layer.py` answers such a page from the text the PDF carries, and
only such a page: the read must have SUCCEEDED and found nothing, after Poppler, after the MuPDF
redraw above and after the black-and-white pass. Reading the layer instead of OCR is a measured
mistake and is not what this does - see [Rejected optimisations](#rejected-optimisations) - but
where the drawing yields nothing there is no comparison left to lose, and the row is otherwise
refused before any model sees it.

The layer is refused unless it READS as text (`summary_checks.page_hard_to_read`, the same
judgement the black-and-white pass applies to its own read): a sender's OCR layer can be
garbage, and a garbled summary is worse than an honest refusal. That check wants 60 letters and
half the tokens word-like, so a running header, a stamp or a page number cannot pass it. A page
answered this way records `pdf-text-layer` in `ocr_engine`.

Measured read-only on the live box (2026-12-24): of 676 pages stored as read with no text across
139 records, 317 carry 40 or more characters of their own (208 of them over 1,000, 78 between 200
and 1,000), 63 carry less than that and 295 carry nothing either. Of 244 rows holding no readable
text at all, 210 would gain some - on that box almost all paperwork the reviewer left out of the
review anyway (207 of 210 are General), which is why it was never reported there.

That count used 40 characters as its proxy; the rule that shipped is the stricter readability
check, so the true figure is lower - at least the 286 pages carrying 200 characters or more, and
at most 317. Re-measure it with `pdf_text_layer.text_for_page` itself when convenient.

### Errored versus blank

An empty result has two causes that must stay apart:

- **Errored**: the read itself failed (timeout, Tesseract error). Often transient, so worth
  another attempt later.
- **Blank**: the read succeeded and found no words (a film, a photograph, a separator sheet), even
  after the single-block and black-and-white passes. No number of retries will change it.

`page_text._extract` returns `(text, ok)` where `ok` is false only for an errored page. The
duplicate check reports the difference to the reviewer, and the summarizer names errored pages in a
notice. The code reads pages through the reporting extractor for this reason: the older
`extract_text_from_selected_pages` and `extract_text_from_all_pages` log and skip a failed page, so
it is indistinguishable from a blank one. Those two functions have no production caller; only tests
call them.

## The `page_texts` store

`backend/app/services/page_text.py` keeps one row per page in `page_texts` (`backend/app/models.py`
`PageText`):

| Column | Meaning |
| --- | --- |
| `document_id`, `page` | The key. Unique together (`uq_page_texts_document_page`). |
| `text` | The OCR text. Record content: never logged. |
| `extract_ok` | False when extraction errored; true for a successful read, including a blank page. |
| `ocr_engine` | `tesseract`, or `pdf-text-layer` for a page answered from the text the PDF carries. Recorded so a different engine can be compared page by page. |
| `char_count` | Length of `text`. |
| `created_at` | When the row was first written. |

The full column list is in [Data model reference](../reference/data-model.md). Rows are deleted only
when their document is deleted (ORM cascade on `Document.page_texts`).

Two design points from the module docstring:

- **Keyed by page, not by row.** A review row's identity changes whenever a reviewer merges or
  splits it, so text attached to a row cannot be reused across stages. Page numbers never change,
  so the store survives reviewer edits and re-segmentation.
- **A cache, not a source of truth.** Every entry can be reproduced from the PDF, and a miss is
  filled transparently, so no caller needs to know whether population has run.

### Filling the store: the OCR pass

The pass runs twice for most records, and the second run finds little or nothing left to read:

- **At upload.** Both upload routes queue `ocr_uploaded_document` (`backend/app/worker/tasks.py`)
  on the `ocr` queue (`queues.enqueue_upload_ocr`). It is untracked (no `jobs` row, so it never
  blocks Identify with a 409) and needs no model, so segment workers run it even while they wait for
  a silent model server (see
  [Pipeline and jobs](pipeline-and-jobs.md#the-ocr-queue-reading-pages-at-upload)). A refused queue
  never fails the upload. Measured on the test box: a 5,525-page record spent 46 minutes in this
  pass; done at upload, that time no longer holds a rented model server. The pass steps aside every
  20 pages when a reviewer's job waits on its worker's lanes, and queues the rest of itself first
  in line; the rest reads only what is still missing (step 2 below).
- **At the start of every segment job,** `_populate_page_text` reads whatever is still missing.

Both call `populate_document`:

1. Reports stage `reading` at `0 / page_count` (segment job only).
2. Lists the pages with no row stored as `extract_ok = true`. Pages stored as errored count as
   missing, so they are attempted again.
3. Puts them in an order of this pass's own (`_reading_order`: sorted by a hash keyed with a fresh
   uuid) and submits every missing page to a pool of `PAGE_TEXT_WORKERS` threads
   (default 6). Just before reading a page, a thread checks (on its own short session) whether
   another pass has stored it since this one started, and skips it if so. The threads only OCR;
   each result is stored on the caller's session by the calling thread, because a session is not
   thread-safe.
4. Consumes results in completion order, stores each one, and calls
   `report("reading", done, number_missing)`. That call is what moves the progress bar and what
   lets a Stop be heard during the pass.
5. On any exception, including a Stop, cancels every page still queued before leaving the pool.
   Without that, leaving the `with` block waits for the whole remaining pass (measured: 12.6 s
   against 0.5 s for a stop after 2 of 200 pages).
6. The drain is bounded by `Settings.pool_timeout(page_count)`, which fires just before RQ's own
   job timeout.

The pass is best-effort. Any failure is logged (`page text population failed for <document>`) and
the job carries on, because every reader can extract a missing page on demand. Two exceptions are
re-raised instead: `OcrUnavailableError` (and its subclass `PdfUnreadableError`), because no reader
can fall back when nothing can extract; and `JobCancelled`, because a Stop is not a failure.

**Two passes at once** (an Identify pressed before the upload's reading finished) are normal. In
page order they would march in step and read every page twice; shuffled, with the check before each
read, they share the work. Measured in `backend/tests/test_page_text.py`: two passes over 120 pages
made 240 reads in page order and 130-157 shuffled. A page both happen to read is harmless: the
unique constraint on `(document_id, page)` keeps one row (`_store`).

A document created by the individual-records upload gets the upload pass but no segment-job pass:
its classify job reads each row's first page from the store, or on demand when it is not there yet.

### Reading from the store

| Reader | Used by | Stored OK | Stored errored | Not stored |
| --- | --- | --- | --- | --- |
| `get_page_text(session, document_id, page, pdf_path)` | The segment job's categorization, which reads up to the first three pages of a low-confidence row through a reader that opens its own session per call because it runs on a thread pool; the classify job, which reads each row's first page | Returned | Re-read when `pdf_path` is given; a success replaces the stored failure | Read and stored when `pdf_path` is given |
| `get_row_text_with_report(session, document_id, pages, pdf_path)` | The dedup job, per included row | Returned | Re-read, as above | Read and stored; with no `pdf_path` the page is reported errored |
| `_seed_row_text` in `backend/app/worker/tasks.py` | The summarize job, for a row that has no `source_text` from the duplicate check (category 9 excluded) | Used only when every page of the row is stored OK | Makes the row fall back to a fresh read inside the summarizer | Makes the row fall back to a fresh read inside the summarizer |

`get_row_text_with_report` returns the same `(text, report)` shape as the direct extractor, so the
duplicate check can still tell errored pages from blank ones.

### When a page is read again

| Situation | What happens |
| --- | --- |
| No row for the page, and the caller passed the PDF path | OCR'd and stored. |
| Row stored with `extract_ok = false`, and the caller passed the PDF path | OCR'd again. A success overwrites the stored failure; a new failure leaves it as it was. |
| Row stored with `extract_ok = false`, during any later segment job | Included in the OCR pass again. |
| Row stored with `extract_ok = true` | Never OCR'd again through the store. Nothing in the app deletes `page_texts` rows except deleting the document, so a change to the OCR settings or engine applies only to pages not yet stored. |
| Row stored with `extract_ok = true` and no text, which a second reader can get something from - MuPDF draws it, or the PDF carries its text | Read again only by `python -m app.cli pages reread-blank --apply`; see [A page Poppler draws white](#a-page-poppler-draws-white) and [A page no renderer can read](#a-page-no-renderer-can-read). |
| Two processes store the same page at once | The unique constraint rejects the second insert, which rolls back. If the second writer carried a success and the stored row is a failure, the success replaces it. A failure never overwrites anything. |

### Reads that bypass the store

Some reads OCR the PDF directly and do not write to `page_texts`:

| Reader | Pages | Code |
| --- | --- | --- |
| Header extraction at the end of a segment job | 1 to `min(15, page_count)` | `backend/app/services/extraction.py` `extract_header` |
| Boundary verification in the segment job | The two pages either side of a suspect boundary, rendered at 120 DPI; any OCR failure falls back to the image-only check | `backend/app/services/verify_pass.py` `_boundary_text` |
| Summarize, for a row with no seeded text | The row's pages; depositions (category 9) always, with `Page N:` markers | `backend/app/services/summarize_engine.py` (`extract_pages_with_report`) |
| Summarize, a deposition printed condensed | The row's pages. A sheet holding four transcript pages in a 2x2 grid is cut on its grid lines and each quarter OCR'd on its own, so each transcript page gets its own `Page N:` marker | `backend/app/services/ocr.py` `extract_condensed_transcript` |
| Categorization escalation run outside the worker | Up to the first three pages of the row | `backend/app/services/segment_engine.py` `_escalation_text`, only when no page reader is supplied (the evaluation scripts) |

## The OpenMP thread limit

`docker-compose.yml` sets `OMP_THREAD_LIMIT: "1"` and `OMP_NUM_THREADS: "1"` for every backend
container (`x-backend-env`). Tesseract 5 is built with OpenMP, and concurrent Tesseract processes
deadlocked on the shared CPU without the limit: that was the reproduced "stuck on verifying" hang,
where the verify pass OCRs boundary pages on several threads at once. The comment records the proof:
a six-thread OCR hammer completed 0 of 60 reads without the limit and 60 of 60 with it. The
per-image timeout is the backstop if a Tesseract process hangs anyway.

`backend/scripts/dev/ocr_concurrency_hammer.py` is that proof, runnable inside a worker container;
see [Scripts reference](../reference/scripts.md). The limit is set only by compose, so a process run
directly on a host gets whatever that shell has.

### Why `PAGE_TEXT_WORKERS` is 6

The OCR pass got its own thread setting rather than sharing `CLASSIFY_WORKERS`, because it is pure
Tesseract CPU on a box that also runs the pacing work. The comment in `backend/app/config.py`
records the measurement behind 4 -> 6 (32 sampled pages of a 2,673-page record, in the api
container):

| Threads | 1 | 2 | 4 | 6 | 8 |
| --- | --- | --- | --- | --- | --- |
| Seconds | 60.2 | 30.7 | 17.0 | 12.7 | 10.9 |
| Speed-up | 1.00x | 1.96x | 3.54x | 4.75x | 5.51x |

Output was identical at every setting and no deadlock appeared even at 8. 6 was chosen over 8
because the 8-core box also runs six RQ workers, Postgres, Redis, the API and the frontend; no
contention effect was found in the history of up to four concurrent segment jobs. The value can be
reverted through the environment without a deploy.

## Rejected optimisations

These were measured and turned down. The measurements are recorded in the code so nobody has to
repeat them.

| Idea | Measured result | Where recorded |
| --- | --- | --- |
| Use the PDF's own text layer instead of OCR (about 0.04 s per page against about 2.0 s) | Over 35 records and about 1,050 sampled pages: only about 64% of pages with a layer matched OCR closely, and about 18% were missing more than 30% of the words OCR found. No character count separates good layers from bad. Checked in both directions: 25.8% of disagreeing pages were the layer missing content, 1.5% OCR noise. A per-document gate strict enough to be safe trusted 2 of 35 records. | `backend/app/services/ocr.py` module docstring |
| Cap the render size (`OCR_MAX_LONG_EDGE_PX`) | A 3500 px cap made OCR 4.2x faster and lost 6.0% of characters; 6500 px was 1.7x faster and still lost 3.8%. Measured by word recall with `backend/scripts/eval/ocr_cap_word_recall.py` on a 182-page record: pooled word recall 0.684 at 3500 px and 0.708 at 6500 px, with the slowest pages losing everything. Capping only the expensive pages cannot work, because those are the pages the cap destroys. | `backend/app/config.py` comment on `ocr_max_long_edge_px` |
| Always pass `--dpi 200` to Tesseract | Changed the text of a page whose resolution had not changed; it would have altered about 90% of stored OCR output for no gain. | `backend/app/services/ocr.py` `_ocr_image` |

The lesson both comments draw: measure word recall, in both directions, not character volume.
Character volume agreed within a few percent on records whose word recall was far worse.

## Page images are a separate path

Model calls that need page images (for backends that cannot take a PDF, and some vision reads) use
`backend/app/services/rasterise.py` `page_image_parts`, not OCR. It renders JPEG images at quality
70, with `SUMMARY_IMAGE_DPI` as a ceiling for every caller, and requires the caller to pass a page
cap. A page Poppler draws pure white is drawn again by MuPDF, as for the OCR. It renders one page
at a time on purpose: batching was measured 2.2x faster but about 143 MB
more peak memory per concurrent row. The page sizes it fits the DPI to are read once per file and
cached (`_crop_long_edges`), not once per call: on a 5,077-page record a fresh pypdf parse cost
2.3 s per call, and the injury-date read makes one call per row. See
[Model providers](model-providers.md).

## Before you change it

- Keep the `except OcrUnavailableError` arms ahead of any general `except`. `PdfUnreadableError`
  is a subclass, so reordering would turn a configuration failure into a silently skipped page
  (`ocr.py` `_ocr_page_images`).
- Keep errored and blank apart. Read through `extract_pages_with_report` or the store, never
  through the extractors that skip failed pages.
- A stored failure must stay retryable: `populate_document` counts only `extract_ok = true` pages
  as done, and `_store` lets a success replace a failure, never the reverse.
- Do not touch the session from inside a thread pool; OCR in the threads, store on the caller.
- Changing `OCR_BASE_DPI`, the cap or the engine does not re-read stored pages. There is no code
  path that clears `page_texts` for a document other than deleting it, so plan how you will compare
  or refresh stored text before you change the engine, and record the engine in `ocr_engine`.
- `OCR_TIMEOUT_SECONDS`, `OCR_BASE_DPI` and `OCR_MAX_LONG_EDGE_PX` are not named in
  `docker-compose.yml`, so the containers use the code defaults until compose passes them. See
  [Configuration model](configuration-model.md).
- Measure any speed-up by word recall on real records before enabling it.
- Render a page through `_rasterize`, or pass the DPI through `render_dpi`. A render that skips
  both has no ceiling, and one page declared absurdly large can take the box's memory.
- A new place that draws a page with Poppler passes its images through
  `page_render.redraw_blank_pages`, or a page Poppler gives up on reaches it as a white sheet.

## Related pages

- [Pipeline and jobs](pipeline-and-jobs.md)
- [Duplicate detection](duplicate-detection.md)
- [Summarization](summarization.md)
- [Segmentation](segmentation.md)
- [Configuration reference](../reference/configuration.md)
- [Data model reference](../reference/data-model.md)
- [How to diagnose a stuck or failed job](../how-to/diagnose-a-stuck-or-failed-job.md)

<!-- reviewed: 2026-09-30 -->
