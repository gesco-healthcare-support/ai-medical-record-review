# backend/tests

The backend's pytest suite. Tests drive the real FastAPI app over an in-process HTTP client, the
real services and the real worker task functions, against a throwaway Postgres and Redis from
`docker-compose.dev.yml`. Model calls, OCR and other external services are replaced with stand-ins,
and every record, name and account is synthetic. The folder is flat: one file per area, plus the
shared `conftest.py`.

## Files

| File | What it tests |
| --- | --- |
| `__init__.py` | Makes the folder a package. |
| `conftest.py` | Shared setup, not tests: finds the test database from the Compose files and refuses the app database, gives each parallel worker its own database, Redis database and account prefix, hashes test passwords at argon2's cheapest cost, deletes test accounts around every test, and provides the `client`, `seeded_user` and `lanes()` helpers. |
| `test_ab_stats.py` | The aggregation used by the segmentation boundary A/B script (`scripts/eval/ab_stats.py`). |
| `test_admin_api.py` | The `/api/admin` routes: categories, prompts, reprocess, admin-only access. |
| `test_admin_record_access.py` | An admin opening and fixing another reviewer's record: the ownership guard, the `owner` list filter, audit attribution, owner-only delete, the accounts list. |
| `test_admin_uploads_and_assigns.py` | An admin uploading (single and split) into another reviewer's account and assigning a record to someone: admins only, the duplicate confirmation checked against the receiving account, audit attribution, and the queue lane a moved record's jobs use. |
| `test_audit_title_guard.py` | An audit's title correction that drops the document type, adds OCR garble or brings in the patient's name is not applied - at generation and, for a stored one, on the Summaries tab and at export - while its real corrections still are; a generated title that is garbled falls back to the row title and one that is only an author takes the row title as its document type. |
| `test_auth_gate.py` | The deny-by-default authentication gate and its public-path allowlist. |
| `test_auth_integration.py` | Login, logout, the registration rules and the password-reset routes, against the database. |
| `test_auto_visit_merge.py` | One visit's pieces merged automatically: the rule and its bridge guard, the setting, the reviewer's copy merged while the machine's keeps the pieces, and the pieces sent for Split back. |
| `test_backend_provenance.py` | Which model backend answered a call is recorded beside which model did. |
| `test_backfill_doi.py` | Scope resolution of the injury-date backfill script (`scripts/backfill_doi.py`). |
| `test_bundle_cover.py` | The list page placed in front of a combined bundle PDF. |
| `test_cancel.py` | The cancel channel: the Redis flag, the per-process current job, and the worker's cooperative stop. |
| `test_cancel_escapes_model_calls.py` | A reviewer's Stop unwinds through every model-call site instead of being caught as a model failure. |
| `test_catalog.py` | Category and prompt catalog accessors, seeding and row validation, on an in-memory SQLite session. |
| `test_classification.py` | The categorization model call uses the classify model by default and honours an override. |
| `test_classify_prompt_ab.py` | The categorization prompt A/B script's control arm. |
| `test_cli.py` | The admin command-line tool (`app/cli.py`): granting, revoking and listing admins. Its `queue unstarted` command is tested in `test_team_queue.py`, its `pages reread-blank` in `test_page_render.py`. |
| `test_config_bounds.py` | Settings with a lower bound (for example `GENAI_MAX_RETRIES` at least 1) refuse to boot below it. |
| `test_docs_reference_drift.py` | The reference pages give every setting, route, migration, compose service, frontend page and CI job a row of its own. |
| `test_docs_guides.py` | Every file is named in its folder's README, every path and symbol a doc cites exists, every CLAUDE.md stays at 200 lines or fewer. |
| `test_compose_passthrough.py` | Settings that must be settable from `.env` are named in `docker-compose.yml`, documented in `.env.example`, and share their defaults with `app/config.py`. |
| `test_conftest_db_selection.py` | `conftest.py`'s own port and password pairing and its per-worker isolation. |
| `test_date_in_source.py` | The eval check of whether a row's date appears in its pages. |
| `test_date_label_check.py` | The eval check of labelled encounter dates. |
| `test_date_vs_human_entries.py` | The eval comparison of dates against human-written reports. |
| `test_condensed_transcript.py` | A deposition printed four pages to a sheet: grid detection, quarter numbering, markers and notices. |
| `test_db.py` | The session factory's flags, which the thread pools depend on. |
| `test_date_order.py` | A row's date with day and month swapped is put back from the first page's month-name date: every shape it reads, every case that keeps its date, the wiring. |
| `test_admission_dates.py` | A hospital paper with no date of service and no signed date takes its admission date: when a row moves, every case that keeps its date, the wiring. |
| `test_claim_forms.py` | A health insurance claim form is filed General from its pages whatever its title says, and a bill inside a report leaves the report alone. |
| `test_evaluator_letters.py` | A letter to the evaluator filed 12 or 13 near the front of a record is filed General and titled ADVOCACY LETTER: the three signals, what stays (the evaluator's own report, later rows, other categories), the eight pages read, an unreadable page, both models. |
| `test_date_entries.py` | "One entry per date": which neighbouring rows merge, what stays apart, labs unticked. |
| `test_dedup_copy_inside.py` | A copy behind other pages: where its excerpt starts, the second look after the first asking found nothing for it, and every other member and request unchanged. |
| `test_dedup.py` | The duplicate-clustering service and its thresholds. |
| `test_deposition_pages.py` | Deposition page grouping: the transcript-page offset, marker labels and the audit guard. |
| `test_deposition_pages_request.py` | What the transcript page-number read sends, and how it handles a truncated reply. |
| `test_deposition_tail.py` | A deposition's short closing-paperwork row suggested as a merge: which titles, the page limit, hints only, the setting. |
| `test_deposition_titles.py` | A deposition's title: the deponent and the volume only, the volume from the transcript's cover, the export of a stored title, and the record-level name passes leaving it alone. |
| `test_documents_api.py` | The `/api/documents` routes against the database. |
| `test_download_delivery.py` | The delivery status a page can ask about for each prepared download. |
| `test_downloads.py` | Prepared exports: stored on the server, fetched by the browser, deleted on expiry. |
| `test_auto_evaluation_merge.py` | A QME/AME evaluation's pieces merged into it in the reviewer's copy: the merge, Split back's spans, the setting, the order with the visit merge, the editor's `merged_pieces`. |
| `test_evaluation_pieces.py` | A QME/AME evaluation's pieces suggested as merges: which rows, where the walk stops, suggestions only, the setting. |
| `test_eval_corpus.py` | The eval corpus rule: one row per distinct PDF for anything pooled across records. |
| `test_extraction.py` | Header extraction and how it reports a partial OCR read. |
| `test_failures.py` | The failure taxonomy and control signals behind resumable summarizing. |
| `test_fairness.py` | The identify cap: when one reviewer's job steps aside for another who is waiting, and that it never livelocks. |
| `test_files.py` | The upload filename sanitizer. |
| `test_form_boxes.py` | A form's check boxes from its pixels: finding boxes, their ink, their labels. |
| `test_gemini_heavy_pages.py` | A cut of the record too heavy for one Gemini request (segmentation window, injury-date and deposition reads) is sent as page images instead of being refused. |
| `test_genai_client.py` | The Gemini client bounds every request with an HTTP timeout. |
| `test_genai_metrics.py` | Per-attempt model call accounting, which never breaks the caller. |
| `test_genai_retry.py` | The retry seam: the default thinking setting applied to every call, and retry behaviour. |
| `test_house_style.py` | The deterministic capitalisation transform applied to summaries. |
| `test_job_health.py` | How the job-health script classifies terminal states. |
| `test_jobs.py` | The job service (one active job per document, enqueue routing, per-user lanes) and the worker state machine. |
| `test_linked_pdf.py` | The linked-PDF export builder. |
| `test_patient_dob.py` | The date of birth the record prints wins over the header call's answer; an answer that is not a date, or that its pages do not print, is dropped. |
| `test_pdf_join.py` | A record whose form fields are broken is still joined - the linked PDF, the zip that holds it, and a record put together from received files. |
| `test_llm_openai.py` | The OpenAI provider: payload shape, patient-data constraints, retries, startup guards. |
| `test_llm_preflight.py` | The startup check of the vLLM server version, and when it refuses to boot. |
| `test_llm_provider.py` | The provider abstraction changes nothing on the Gemini path. |
| `test_llm_vllm.py` | The vLLM provider: where it deliberately differs from OpenAI, and its retries. |
| `test_main.py` | The application can start; its startup sweeps (prepared downloads, staged received files) run and never stop it serving. |
| `test_manual_check_reason.py` | Why a summary carries the manual check (`manualCheckReason`): an evaluator's report, a work-status report, another document the identification step marked, or a summary cut short; none without the check. |
| `test_models_methods.py` | Model helper methods (progress, active job, listing, row conversion), in memory. |
| `test_ocr.py` | OCR bounds and per-page resilience. |
| `test_ocr_cap_word_recall.py` | The eval instrument for word recall under a capped OCR render. |
| `test_openai_config_guards.py` | Startup guards for the OpenAI provider settings. |
| `test_pacing.py` | Adaptive pacing of model calls: request and token meters and the controller. |
| `test_outside_vendor.py` | Records for an outside vendor (the office's ask, 2026-12-10): one stays with its uploader - not in the team queue, not seen by another reviewer, marked in the uploader's list, the audit row saying so - while in house (chosen or not sent) goes to the queue as before; an unknown choice refused; an admin's upload for a reviewer staying in that account; the uploader deleting one; Edit upload showing the choice and moving a record out of the queue and back, a started record staying with its reviewer, a form that sends no choice leaving it; and the billing sheet's title (OUTSIDE VENDOR, else IN-HOUSE, the old E-DATA and LEONARDO values included) |
| `test_page_render.py` | A page Poppler draws pure white is drawn again with MuPDF (the reported malformed-page shape included), nothing Poppler drew with ink is touched, the three places a page is drawn, and `pages reread-blank`. |
| `test_pdf_text_layer.py` | A page no renderer can read falls back to the text the PDF carries: when it is used and when it is refused (a running header, not readable as text, nothing there, a page outside the file - which is answered without a warning - a file that will not open), that a page Tesseract read never reaches it, that an errored page stays a failure, the engine recorded, and the widened `pages reread-blank`. |
| `test_page_text.py` | The per-page OCR text store: extract once, reuse, keep errored and blank pages distinct; two passes over one record share the pages. |
| `test_previous_reviews.py` | Entries reviewed before: the page-content rule (a new page, an excluded earlier entry, no readable page, a partial match, another patient), the record finished last, the summarize run's hook and its best-effort failure, the patient-ID change and the listing, the fold, and the yellow in the Word letter and the linked PDF. |
| `test_same_format_titles.py` | A record's therapy notes of one format (the labels at the top of their first page) get one document type and one facility: the format read from the header block, too few labels or another form no format; the reported record's three wordings made one with the clinic added; a tie to the wording written with its discipline, then the first; another document's type kept; a physical-therapy progress note never made a daily note; other forms, disciplines, categories, an author-less title and an unread page left alone; a reviewer's title never rewritten, its wording and facility counting; no facility added from two, or from an address; the pass run only with the formats; and the Summaries tab and the export both reading the stored first pages |
| `test_stamp_dates.py` | A form's date is the day it was signed or served, not a fax, received, printed or bill stamp: the four reported shapes, and the seven places the pass abstains. |
| `test_study_dates.py` | A study or a lab takes the day it was done, not the day it was reported, when its first page labels both; the senior reviewer's error log of 2026-12-17. |
| `test_summary_checks.py` | The page reasons of the Summaries tab's "Needs a look": a page not read, blank, almost without letters or garbled is hard to read, a row is when at least half its pages are; a "k of n" numbering that stops short or skips, the missing pages nowhere in the record, has pages missing (complete, starting after 1, an unlabelled page, one labelled page, a huge total or pages found elsewhere do not); every summary of the record marked, the worker's end-of-run hook, a failure never costing the run, the listing's `pageChecks` |
| `test_pages_received.py` | Pages received follows the office count the uploader typed (never the worked-out one): a typed Pages received winning, the header saving itself without freezing it, the letter's and the memo's count, and the prefill leaving it alone. |
| `test_patient_ids.py` | The patient ID: read from the file name in any order, never guessed from two, typed and cleaned, the combined upload's order, set and cleared by hand, counted across accounts, and the migration's frozen rule and backfill. |
| `test_upload_ocr.py` | The reading of a record's pages at upload: the untracked `ocr` queue, its job, and segment workers reading it (also while they wait for the model server). |
| `test_password.py` | The Flask-Security-compatible password hashing, including its production cost. |
| `test_pdf_slice.py` | Gemini's PDF slices: byte-identical to a fresh cut, and the record opened once, not once per slice. |
| `test_pool_wiring.py` | Thread-pool timeouts in the pipeline, and that every key in `.env.example` is named in `docker-compose.yml`. |
| `test_pools.py` | Bounded draining of thread pools. |
| `test_prompt_content.py` | Required wording in the prompts. |
| `test_provenance.py` | Per-call model tiering and prompt provenance recorded on jobs and summaries. |
| `test_rasterise.py` | The shared PDF rasteriser: render resolution and the page cap. |
| `test_render_ceiling.py` | The largest page a render may make (a page declared 154 x 200 inches, a strip too long for Tesseract, the check-box and verify renders), real pages kept as asked, and huge pages read one at a time. |
| `test_repair_dedup_status.py` | Which documents the status-repair script touches. |
| `test_testimony.py` | A deposition's summary is written from its testimony only: the span from the first page of questions and answers to the last (front matter, certificate, errata and exhibits cut; colloquy inside kept; two transcripts in one row; too little testimony or nothing outside left whole; condensed and unnumbered markers), the source text, the notices of pages cut away, the body's text and page images end to end, other categories untouched. |
| `test_billing_sheet.py` | The office's billing sheet: what is counted (every page but the internal email and the envelope), a page of testimony and a transcript's run from its first question to its last (the gap and the minimum run), a report quoting a few questions left out, a condensed transcript counting four a sheet in both counts; what is printed (the typed fields, SUPP for a supplemental report's and LATE MEDS for late meds' date of service, a typed count over the worked-out one, blanks while the pages are read, a long value made to fit, one page); the billing fields typed at upload (`POST /api/documents/combine`: stored, SUPP needing no appointment, every refusal); the doctors list; the sheet read, edited and audited by field name (`GET`/`PUT .../billing`), a doctor no longer on the list kept; the PDF refused while the pages are read unless both counts are typed, then named after the record (`GET .../billing-sheet`); another account refused. |
| `test_deadlines.py` | When a record's report is due (`Document.due_on`): the appointment date, or 40 days after the records were received for SUPP and late meds, none without the dates; the rule agrees with the billing sheet's; GET /api/documents carries `visit_type` and `due_on` |
| `test_unreadable_name.py` | A title never ships a placeholder where a name should be: it is taken from the rest of the record, or the author is dropped. |
| `test_upload_edit.py` | Edit upload: the form filled from what the record was uploaded with, a file's first page shown; the fields changed at once (late meds from a regular visit - its date gone, due 40 days after it was received -, a name fixed and the record renamed, nothing for an unchanged save, the earlier reviews read again for a new patient ID, every field the record cannot hold refused with nothing changed); the files put in a new order, a file added and one removed - the PDF rebuilt from its own pages, the text of every page already read moved with it, the previous file deleted, the reading queued -, a kind changed alone keeping the file, the files locked once identification started while the fields still save, a form older than the record's files refused, the same file twice refused; who may edit (the uploader, the reviewer who took the record, an admin - not another reviewer in the queue), a record not made with the upload form; and a reading under way storing nothing once the file changed |
| `test_team_queue.py` | The team queue: a record put together from received files goes into it (not an admin's upload for a named reviewer, not a single PDF), is listed for every reviewer and not in its uploader's own list, may be opened by anyone and deleted by its uploader alone, is taken by starting Identify (the caller's lane, the audit row), closed to the others once taken, the second of two pressing at once told who has it, and taken out by an admin's Assign; the records nobody started (`queue unstarted`: only those never identified, without rows, not Completed, not placed by an admin, not already queued or in error) listed without being moved, moved at their upload time and audited under the admin, only the owners named, a second run moving nothing, a record started meanwhile left alone, and `--apply` refused without an active admin |
| `test_received_files.py` | Each received file staged on its own (`POST /api/documents/combine/files`): its token, pages, fingerprint and the kind the model reads from its first page (from the PDF's text, else OCR) - the model's answer, an unsure one flagged, the keyword rules and a flag when the model is off or answers outside the kinds, no call for a page with no text, the `extract` stage's model and transport; a scanned image (JPEG, PNG, multi-page TIFF, BMP) taken as PDF pages; a password-protected PDF named as such; an unreadable file refused and not kept; a first-page preview held to its size and to its own account; removed by `DELETE`, swept after six hours, used only by its own account and deleted once the record is made. A record put together from the staged files (`POST /api/documents/combine`): the file name, the office's order of kinds, the order kept as sent, every file's kind and pages, the required patient details, appointment date and sender (the billing sheet's own fields are `test_billing_sheet.py`'s), the same file twice refused, an unreadable file refusing everything, no job started, an admin uploading for a reviewer; one file stored as it is (never joined) and each part keeping its file's fingerprint; a file the office already has named when added (another reviewer's record, a part of a queued record, the uploader's own, a scanned image, the newest five) and uploaded anyway (counted in the audit row); and the raw download (`GET .../raw`). |
| `test_reporting.py` | Assembly of the Word export. |
| `test_row_checks.py` | The category half of "Needs a look": a treating report titled only "progress note", "follow-up" or "progress report", a model-placed row in 1, 2, 4, 10, 11 or 13 and a study whose pages print no findings each get their reason and its category; a rule-decided row, a therapy or primary treating physician's title, a model-placed row in another category, a study with an impression and a study with a page not read (or failed) get none; the editor's rows carry it, a save does not store it, a re-file drops it |
| `test_rows_property.py` | Property-based tests (Hypothesis) of row validation. |
| `test_segment_engine.py` | Segmentation's injury-date stage. |
| `test_segment_engine_request.py` | What a segmentation window call sends. |
| `test_segment_thinking.py` | Segmentation keeps model thinking on while other calls default it off. |
| `test_summarize_engine.py` | Summarizing one row: the preamble, temperature and related settings. |
| `test_summary_doi.py` | The isolated injury-date read. |
| `test_summary_doi_request.py` | What the injury-date read sends, and how it handles a truncated reply. |
| `test_summary_verify.py` | The summary faithfulness check. |
| `test_user_manager.py` | The password rule: length, a number, a symbol. |
| `test_verify_pass.py` | Which boundaries the segmentation verify pass sends to the model. |
| `test_audit_lower_case.py` | The audit's rewrite never ships in lower case where the draft was cased normally (`_lost_its_capitals`); the senior reviewer's error log of 2026-12-17. |
| `test_title_colons_places.py` | A summary title has no colon between its elements, the comma closing an all-comma author line becomes its period, and a city never stands on its own (one inside a facility's name stays); the senior reviewer's error log of 2026-12-17. |
| `test_title_qualifications.py` | A summary title keeps a facility, not a board certification, a surgical specialty or a role; a second credential and a department stay. The senior reviewer's error log of 2026-12-17. |
| `test_title_bars.py` | A summary title has no bar (it becomes the period) and its author's credential never runs into the next element (closed in the spelling reviewers type; PA-C and the like only get the period); a credential already closed, a second credential, a state before its ZIP code or a facility before the comma are left alone, and the generation, Summaries tab and export surfaces, with a reviewer's own title kept as typed. |
| `test_title_dashes.py` | A summary title has no spaced dash: one standing for the period becomes it, an author after it moves in front, a facility's site goes (a practice's own name, a department or a document stays), the document type loses nothing; a line without one is untouched, and the generation, Summaries tab and export surfaces, with a reviewer's own title kept as typed. |
| `test_title_cleanup.py` | A summary title carries no date, no address and no license number: each rule, what it must leave alone, and the generation, audit, Summaries tab and export surfaces, with a reviewer's own title kept as typed. |
| `test_title_from_the_report_page.py` | A visit row that ends on an RFA or a work status: the rule finding the report's last page, the title call reading it, and the summarize run handing it down. |
| `test_title_prompt_rules.py` | What `TITLE_PROMPT` tells the model: which name is the author (never the patient or a laboratory's director), which place is the facility (never a specialty or a site code), how much of a heading to take, and how a procedure and a laboratory report are named. |
| `test_title_priority_type.py` | A category 1 or 2 title naming a form the row holds takes its report's document type: the rule, the row's priority piece, the audit's title, the seeding and the summarize run handing it down. |
| `test_title_from_the_visit_page.py` | A visit row that opens on an RFA or a work status: the rule finding the visit's page, the title call reading it, and the summarize run, Re-draft and bundle summaries handing it down. |
| `test_visit_merge.py` | One visit's same-date, same-provider draft rows merged before review: the candidates, the call, the merge, the setting. |
| `test_visit_details.py` | What a summary must report: the examination's normal findings, the checklist of what the visit documents, a permanent and stationary report's six statements, the prior history and the studies, the work status, one figure per side - and the two paired places in the audit that would otherwise undo them. |
| `test_copied_exactly.py` | The four errors that read as faithful: a planned or completed step reported as performed, a normal measurement called reduced, a finding the chart updated in place, and a value, grade or qualifier copied loosely - with the two audit rules that pair with them. |
| `test_visit_split.py` | A page of several dated visits: the visit marks, the split, one summary per visit stored, resumed, re-drafted and exported. |
| `test_study_split.py` | A diagnostic report of several studies, of one date or several: the study marks, the split by date and study, each study's own title and audit, stored and listed on the cover page. |
| `test_window_ownership.py` | Where the seam between two segmentation windows sits on our model: edge, middle, and the realigned re-ask. |
| `test_windows.py` | Window packing for segmentation: the byte budget and the page cap. |

## Running the suite

From the repository root, start the test Postgres and Redis, then from `backend/` install, migrate
and run:

```bash
docker compose -p mrrtest -f docker-compose.dev.yml up -d --wait postgres redis
cd backend
uv sync --extra docs
DATABASE_URL=postgresql+psycopg://mrr:mrr_dev_only@localhost:5432/mrr SECRET_KEY=dev-only-secret SECURITY_PASSWORD_SALT=dev-only-salt uv run alembic upgrade head
uv run pytest -q
```

CI runs `uv run pytest -n 3 --dist loadfile --cov=app --cov-branch --cov-report=xml --cov-report=term-missing`
and fails below 90% branch-aware coverage. Every test, even a pure one, needs the Postgres above,
because the automatic cleanup fixture in `conftest.py` queries the users table around each test.

Full instructions, the error messages and their fixes:
[How to run the tests](../../docs/how-to/run-the-tests.md). CI details:
[CI and merge gates](../../docs/reference/ci-and-merge-gates.md).
