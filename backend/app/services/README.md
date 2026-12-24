# backend/app/services - the pipeline

The work itself: reading pages, finding and categorizing sub-documents, checking duplicates,
writing and auditing summaries, building exports, and calling models. Routes (`app/api/`) and job
functions (`app/worker/tasks.py`) call into these modules; the modules never import FastAPI.

## Modules by stage

| stage | module | what it does |
| --- | --- | --- |
| Upload | `pdf.py` | Page count, file size, and a page range cut out as its own PDF from a reader opened once per record (pypdf). |
| | `files.py` | Filesystem-safe filename helper. |
| | `aggregate.py` | Merges several already-split PDFs into one record and computes each source's page range. |
| | `received_files.py` | Keeps each file a record arrived in, as it is added, in the uploader's staging folder (swept after `STAGED_HOURS`), turns a scanned image into PDF pages, counts its pages, and has the `extract` stage's model read its first page (the PDF's text, else OCR) to say what kind of file it is (`read_kind`; keyword rules, `guess_kind`, when the model gives no answer within `KIND_WAIT_SECONDS`); a first-page preview (`first_page_png`, and `page_png` for a page inside a record); joins the files (advocacy letter, declaration, medical index, medical records, proof of service, internal email, envelope - the office's order) into one PDF with PyMuPDF in the order given, refusing an unreadable file, and stores ONE file as it is (`Part.sha256` keeps each file's fingerprint); names the record `Last_First-ID-MMDDYYYY.pdf`; `PARTIES` (who sent the records). |
| | `upload_edit.py` | Edit upload: a record's files as it was put together from them (`current_parts`), whether they can still change (`files_locked`: not once a job runs or identification has left rows or summaries), the record's PDF rebuilt from its own pages in a new order with files added or removed (`rebuild`), the text of the pages already read moved with them (`move_page_texts`). |
| | `team_queue.py` | The records nobody has started - outside the team queue, still `uploaded`, never identified, no rows, not Completed, not placed by an admin (`never_started`) - put into the queue at their upload time, each re-checked as it is moved and audited under the admin (`put_in_queue`). Used by `python -m app.cli queue unstarted`. |
| | `patient_ids.py` | The patient's ID read from the upload's file name (or typed and cleaned), and how many other records carry it. |
| Page text | `page_text.py` | Extracts each page's text once (text layer or OCR), stores it in `page_texts`, and reuses it in every stage. Filled at upload (the `ocr` queue) and again at Identify for anything missing; two passes at once share the pages. |
| | `ocr.py` | Tesseract OCR over pages rasterized by Poppler; reads a condensed deposition sheet a quarter at a time. |
| | `page_render.py` | A page Poppler draws pure white is drawn again with MuPDF, for the OCR, the page images sent to a model and the verify pass; finds pages stored blank before that. |
| | `pdf_text_layer.py` | A page no renderer can read, answered from the text the PDF itself carries (`text_for_page`), when it reaches 40 characters and reads as text; and which stored blank pages that makes worth reading again (`has_text`). |
| | `rasterise.py` | Renders pages to images for backends that cannot take an inline PDF, and for a Gemini PDF cut too heavy for one request. |
| Segmentation | `segment_engine.py` | Runs identification: windows, the model call per window, the merge, categorizing, the verify pass, the visit merge, a hospital paper's date, injury dates. |
| | `windows.py` | Packs pages into overlapping windows by byte budget and page cap. |
| | `gemini.py` | The segmentation prompt, response schema and tolerant row parsing. |
| | `verify_pass.py` | Checks suspect boundaries and marks merge suggestions for the reviewer. |
| | `deposition_tail.py` | Suggests as a merge a deposition's closing paperwork cut off as a short row of its own (`VISIT_MERGE_HINTS`, off by default). |
| | `evaluation_pieces.py` | Finds the rows that continue a QME/AME evaluation cut at its records review, marks them as suggested merges (`SUGGEST_EVALUATION_PIECES`) and merges them into the evaluation in the reviewer's copy (`AUTO_MERGE_EVALUATION_PIECES`), both on by default. |
| | `visit_merge.py` | One visit's same-date pieces: merged when the model confirms one provider (`MERGE_VISIT_PIECES`), merged with no model call for the reviewer's copy (`AUTO_MERGE_VISIT_PIECES`), or hinted (`VISIT_MERGE_HINTS`); all off by default. Also the pages a summary title is read from when a visit row opens or ends on an RFA or a work status, and the report whose document type a visit row titled as such a form takes (`seed_title_pages`). |
| | `claim_forms.py` | A health insurance claim form (CMS-1500, UB-04) read from the page rather than from its title, so a bill titled as a treatment note is still filed General. |
| | `evaluator_letters.py` | Tells a letter to the evaluator (an advocacy or interrogatory letter) from the evaluator's report: such a row filed 12 or 13 near the front of the record is filed General and titled ADVOCACY LETTER. |
| | `date_order.py` | Puts back a row's date whose day and month were read the wrong way round, against the date its first page prints by the month's name. |
| | `study_dates.py` | Dates a study or a lab by the day it was done, not the day it was reported, when its first page labels both. |
| | `admission_dates.py` | Dates a hospital paper with no date of service and no signed date by its admission date, not its discharge date (the senior reviewer's order). |
| | `stamp_dates.py` | Takes a short form off a fax, received, printed or bill stamp and onto the date the form gives as its own. |
| | `summary_doi.py` | Reads each row's date of injury; formats the DOI prefix for summaries. |
| | `deposition_pages.py` | Finds a deposition transcript's own printed page numbers. |
| Categorization | `classification.py` | The cascade: title rules, then an embedding model and a constrained LLM call that must agree. |
| | `taxonomy.py`, `seed_catalog.py` | The category constants; used only while the `categories` table is empty. |
| | `catalog.py` | Reads the editable catalog (categories and prompts) from the database, with the constants as fallback. |
| Review | `rows.py` | Validates reviewer-edited rows. |
| | `row_checks.py` | Why a saved row's category needs a look (a bare visit title, a model-placed category reviewers often change, a study with no findings on its pages), for the workbench's "Needs a look" filter. |
| | `date_entries.py` | "One entry per date" for a Kaiser or hospital record: merges neighbouring same-date rows (diagnostics, operative reports, labs and allergy or immunization rows apart) and unticks the labs. |
| | `extraction.py` | Reads the report header fields from a record's first pages. |
| Duplicates | `dedup.py` | Groups included rows that look like copies, gates them by date and title/category, and asks a model to confirm. |
| Summaries | `summarize_engine.py` | Summarizes one row: prompt assembly, the body, title and audit calls, notices, provenance. |
| | `form_boxes.py` | A form's check boxes found and judged from the page pixels, each with its printed label. |
| | `prompts.py` | The per-category summary prompts in code (an admin-edited database row overrides one). |
| | `summary_verify.py` | The audit: checks a draft against its source and returns corrections, subject to guards. Its house rule 6 is paired with `summarize_engine._document_date_block`. |
| | `house_style.py` | Deterministic formatting fixes applied after the model writes. |
| | `previous_reviews.py` | Marks the entries an earlier-finished record of the same patient already summarized (by page text), for the yellow highlight in the downloads, and numbers a patient's records for the download file names. |
| | `title_places.py` | The place names a document title must not carry on their own (Southern California's cities and the Los Angeles neighborhoods printed as a city), read by the title clean-up's `without_places`. |
| | `title_formats.py` | Which of a record's documents share one format - the labels printed at the top of their first page - so their therapy-note titles get one document type and one facility. |
| | `summary_checks.py` | What the pages behind each summary say about it - a scan hard to read, pages that seem missing - stored when a summarize run ends, for the Summaries tab's "Needs a look" flag. |
| Exports | `reporting.py` | The Word review letter and memo (python-docx). |
| | `linked_pdf.py` | The letter followed by the source record, with links to each entry's pages. |
| | `patient_dob.py` | The patient's date of birth: the date the record itself prints most often beside a date-of-birth label, over every page, else the header call's answer when that is a date its own pages print. |
| | `pdf_join.py` | Joining a PDF whose form fields point at objects the file does not hold: the fields are drawn into the pages rather than the join failing. |
| | `bundles.py` | Category-filtered bundle PDF with a cover page, and the bundle summary. |
| | `testimony.py` | What a page of deposition testimony is and a transcript's span of it: the billing sheet's deposition page count, and the pages a deposition's summary is written from (`testimony_span`). |
| | `billing_sheet.py` | The office's billing sheet (the "super bill") for a record put together from received files: the choices it offers (`VISIT_TYPES`; the title always says `REVIEWED_BY`, IN-HOUSE), the office count (every page received but the internal email and the envelope) and the deposition pages (testimony only, found from the stored page text before Identify - `testimony.testimony_runs`; a condensed sheet counts four), the office count at once and the deposition pages once every counted page is read (`reading`; the condensed check kept in Redis); a count typed on the sheet wins (`sheet_for`); the one-page PDF, drawn after the office's own form (`render`); the sheet put on top of a copy of the record for its raw download, which the record itself never holds (`put_on_top`). |
| | `downloads.py` | Parks a built export behind a short-lived token and tracks how its download ended; places a download built for one GET (the raw PDF with its billing sheet on top, `built_path`) and deletes it once sent. |
| Jobs | `jobs.py` | Creates jobs, enforces one active job per record, enqueues on the owner's lane, owns the status maps. |
| | `provenance.py` | Fingerprints the prompt text that produced a stored row or job. |
| | `audit.py` | Writes `audit_log` rows (ids and action names only). |
| | `pools.py` | Drains a `ThreadPoolExecutor` with a deadline. |
| Models | [`llm/`](llm/README.md) | The provider seam: backends, pacing, preflight. |
| | `genai_client.py`, `genai_retry.py`, `genai_metrics.py` | The Gemini client, its retry and deadline wrapper, and per-model call counters. |

Explanations: [Segmentation](../../../docs/explanation/segmentation.md),
[Categorization](../../../docs/explanation/categorization.md),
[Duplicate detection](../../../docs/explanation/duplicate-detection.md),
[Summarization](../../../docs/explanation/summarization.md),
[Exports and downloads](../../../docs/explanation/exports-and-downloads.md),
[OCR and page text](../../../docs/explanation/ocr-and-page-text.md),
[Model providers](../../../docs/explanation/model-providers.md).

## Tests

Most modules have a `backend/tests/test_<module>.py`. Run one area with, for example:

```bash
cd backend
uv run pytest -q tests/test_classification.py tests/test_segment_engine.py
```

<!-- reviewed: 2026-09-30 -->
