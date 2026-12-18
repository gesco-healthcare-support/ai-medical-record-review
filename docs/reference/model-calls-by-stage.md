# Model calls by stage reference

For each of the eight model stages: the call site, provider entry point, model setting and default,
thinking setting, output cap, request shape, reply parsing, and what happens when the call fails.

Source of truth: `backend/app/config.py` (`Settings.model_for()`, `Settings.model_for_stage()`,
`Settings.thinking_for()`, `Settings.vllm_thinking_for()`), `backend/app/services/llm/`, and the
call sites named in each section. The routing and retry machinery is explained in
[Model providers](../explanation/model-providers.md); every setting is in the
[Configuration reference](configuration.md).

## Summary

| Stage | Call site | Provider entry point | Model on Gemini (default) | Thinking on Gemini | Max output tokens | Reply |
| --- | --- | --- | --- | --- | --- | --- |
| `summarize` body | `backend/app/services/summarize_engine.py` `_generate_body()` -> `_generate()` | `get_provider().generate_text` | `SUMMARY_BODY_MODEL` (<- `SUMMARY_MODEL`, `gemini-3.5-flash`) | `SUMMARY_THINKING_BUDGET` (-1) | `SUMMARY_MAX_OUTPUT_TOKENS` (8192); one re-ask at x `SUMMARY_TRUNCATION_RETRY_MULTIPLIER` | Free text |
| `summarize` title | `summarize_engine.summarize_row()` -> `_generate()` | `get_provider().generate_text` | `SUMMARY_TITLE_MODEL` (`gemini-2.5-flash`) | `SUMMARY_THINKING_BUDGET` (-1) | `SUMMARY_MAX_OUTPUT_TOKENS` (8192) | Free text |
| `summarize` audit | `backend/app/services/summary_verify.py` `verify_summary()` | `get_provider().generate_structured` | `AUDIT_MODEL` (`gemini-2.5-flash`) | `SUMMARY_THINKING_BUDGET` (-1) | Argument, else `AUDIT_MAX_OUTPUT_TOKENS`, else `SUMMARY_MAX_OUTPUT_TOKENS` | JSON |
| `segment` | `backend/app/services/segment_engine.py` `_window_rows()` | `provider_for_stage("segment").generate_structured` | `GENAI_MODEL` (`gemini-2.5-flash` on Vertex) | `SEGMENT_THINKING_BUDGET` (-1) | not set | JSON array |
| `extract` | `backend/app/services/extraction.py` `extract_header()` | `provider_for_stage("extract").generate_structured` | `GENAI_MODEL` | `GEMINI_THINKING_BUDGET` (0) | not set | JSON |
| `extract` (received file) | `backend/app/services/received_files.py` `read_kind()` | `provider_for_stage("extract").generate_structured` | `GENAI_MODEL` | `GEMINI_THINKING_BUDGET` (0) | not set | JSON |
| `dedup` | `backend/app/services/dedup.py` `confirm_cluster()` | `provider_for_stage("dedup").generate_structured` | `CLASSIFY_MODEL` (`gemini-2.5-flash-lite`) | `GEMINI_THINKING_BUDGET` (0) | 256 (hardcoded) | JSON |
| `classify` | `backend/app/services/classification.py` `llm_classify()` | `provider_for_stage("classify").generate_choice` | `CLASSIFY_MODEL` (`gemini-2.5-flash-lite`) | `GEMINI_THINKING_BUDGET` (0) | not set | One category id |
| `verify` | `backend/app/services/verify_pass.py` `_same_document()` | `provider_for_stage("verify").generate_choice` | `VERIFY_MODEL` (<- `GENAI_MODEL`) | `GEMINI_THINKING_BUDGET` (0) | not set | `YES` or `NO` |
| `verify` (visit merge) | `backend/app/services/visit_merge.py` `_same_author()` | `provider_for_stage("verify").generate_choice` | `VERIFY_MODEL` (<- `GENAI_MODEL`) | `GEMINI_THINKING_BUDGET` (0) | not set | `YES` or `NO` |
| `doi` | `backend/app/services/summary_doi.py` `extract_injury_date()` | `provider_for_stage("doi").generate_text` | `GENAI_MODEL` | `SUMMARY_THINKING_BUDGET` (-1) | `DOI_MAX_OUTPUT_TOKENS` (2048) | Free text |
| `deposition` | `backend/app/services/deposition_pages.py` `transcript_page_offset()` | `provider_for_stage("deposition").generate_structured` | `GENAI_MODEL` | `SUMMARY_THINKING_BUDGET` (-1) | `DEPOSITION_MAX_OUTPUT_TOKENS` (2048) | JSON |

On vLLM every non-summarize stage uses `VLLM_MODEL`, and the summarize triple defaults to
`VLLM_MODEL` unless set explicitly. vLLM thinking is off for every stage unless the stage is named in
`VLLM_THINKING_STAGES`. OpenAI serves the summarize stage only; it sends no thinking setting.

`GENAI_MODEL` defaults to `gemini-2.5-flash` when `GOOGLE_GENAI_USE_VERTEXAI` is true and to
`gemini-flash-latest` otherwise.

## Common to every call

| Aspect | Behaviour | Source |
| --- | --- | --- |
| Temperature | 0.0 for every call except the summary body, which uses `SUMMARY_TEMPERATURE` (default 0.0) | Each call site |
| Attempts | `GENAI_MAX_RETRIES` (8) per logical call, full-jitter backoff between attempts | `genai_retry.generate_with_retry()`, `OpenAIProvider._call()`, `VLLMProvider._call()` |
| Pacing | `pacing.acquire()` before every attempt, one 300 s budget per logical call | `backend/app/services/llm/pacing.py` |
| Metrics | Every attempt counted in Redis `vertex:metrics:<model>` | `backend/app/services/genai_metrics.py` |
| Gemini deadline | `max(GENAI_HTTP_TIMEOUT_MS, estimated tokens x GENAI_TIMEOUT_PER_1K_TOKENS_MS / 1000)`; one retry at x `GENAI_DEADLINE_RETRY_MULTIPLIER` after a 504 | `genai_retry.generate_with_retry()` |
| Cancellation | Backoff sleeps raise `JobCancelled` when the job is cancelled; every call site that catches exceptions re-raises `JobCancelled` | `_cancellable_sleep()` in each provider module |
| Truncation | `LLMResponse.truncated` is true on a Gemini `MAX_TOKENS` or an OpenAI/vLLM `length` finish | `backend/app/services/llm/base.py` `LLMResponse` |

## summarize

Three calls per summary row, and a fourth on a few rows when `SUMMARY_FORM_MARKS` is on (see
[Form check boxes](#form-check-boxes)). The three models are resolved once when the summarize job
is created
(`backend/app/services/jobs.py` `create_job()`), stored as `jobs.model`, `jobs.title_model` and
`jobs.audit_model`, and passed to every row. The backend that answered is stored per row in
`summaries.backend` (`summarize_engine._backend_name()`, which reads `get_provider().name`).

### Body

| Item | Value |
| --- | --- |
| Entry point | `get_provider().generate_text(stage="summarize")` from `summarize_engine._generate()`, called by `_generate_body()` |
| Model | Job's `model`; config source `Settings.model_for("body")` = `SUMMARY_BODY_MODEL`. Gemini default: `SUMMARY_MODEL`, which defaults to `gemini-3.5-flash`. vLLM default: `VLLM_MODEL`. OpenAI: must be set |
| Thinking | Gemini `SUMMARY_THINKING_BUDGET`; vLLM on only if `summarize` is in `VLLM_THINKING_STAGES` |
| System | The category's summary prompt plus per-row blocks (`summarize_engine._build_system_message()`) |
| Parts | With `SUMMARY_MULTIMODAL` true: up to `SUMMARY_IMAGE_MAX_PAGES` page images (JPEG), then `OCR TEXT:` plus the row's OCR text, then a closing instruction. If rasterising fails, or `SUMMARY_MULTIMODAL` is false: the OCR text only |
| Temperature | `SUMMARY_TEMPERATURE` |
| Max output tokens | `SUMMARY_MAX_OUTPUT_TOKENS` |
| Truncated reply | `_retry_if_truncated()` re-asks once at `SUMMARY_MAX_OUTPUT_TOKENS x SUMMARY_TRUNCATION_RETRY_MULTIPLIER` (skipped when the multiplier is 1 or less). A finished retry replaces the body; between two truncated replies the longer is kept; an empty or failed retry keeps the first body |
| Failure | When the call raises an exception whose `code` is 429 (`backend/app/errors.py` `is_rate_limited()`) and `SUMMARY_BODY_FALLBACK_MODEL` is set and differs from the body model, the call is repeated once on the fallback model, logged at WARNING, and the row records the fallback model as its model. Any other exception propagates to the summarize worker, which decides pause or needs-attention (see [Pipeline and jobs](../explanation/pipeline-and-jobs.md)) |
| No call | A row with no OCR text makes no model call: it becomes an unreadable-pages notice or raises `EmptyExtractionError` |

### Form check boxes

Only with `SUMMARY_FORM_MARKS` true and `SUMMARY_MULTIMODAL` true, on a row whose flag is `x` and
which spans at most two pages (`summarize_engine._FORM_MARKS_MAX_PAGES`), and only when the
row's boxes could not be measured from its pixels: `form_boxes.read_check_boxes()` runs first,
with no model call, and when it finds labelled boxes, at least one of them marked, its list is
sent and this call is not made
(see [Summarization](../explanation/summarization.md)). Made before the body call.

| Item | Value |
| --- | --- |
| Entry point | `get_provider().generate_structured(stage="summarize")` from `summarize_engine._form_marks_parts()` |
| Model | The body's model (the job's `model`) |
| Thinking | As the body |
| System | `summarize_engine._FORM_MARKS_SYSTEM` |
| Parts | The row's pages as JPEG images at a 2048px long edge with a 200 dpi ceiling (`_FORM_MARKS_LONG_EDGE_PX`, `_FORM_MARKS_MAX_DPI`), then `_FORM_MARKS_ASK` |
| Temperature | 0.0 |
| Max output tokens | `SUMMARY_MAX_OUTPUT_TOKENS` |
| Schema | `_FORM_MARKS_SCHEMA`: object with `choices`, an array of `{label, marked}` |
| Reply handling | `form_marks_block()` turns the choices into a `FORM CHECK BOXES` text part (marked and not-marked labels), placed in the body call after the OCR text and before the closing instruction; no part when no choice was read. The worker logs `form check-box read (model) on pages <s>-<e>: <n> choice(s), <m> marked` (`(pixels)` when the pixel list was sent instead) |
| Failure | A raised error, a truncated reply or unparseable JSON is logged at WARNING (`form check-box read failed for pages <s>-<e> (<error type>); summarizing without it`) and adds nothing. `JobCancelled` is re-raised. A failed pixel read is logged at WARNING (`form check-box pixel read failed for pages <s>-<e> (<error type>); asking the model`) and this call is made |

### Title

| Item | Value |
| --- | --- |
| Entry point | `get_provider().generate_text(stage="summarize")` from `summarize_engine._generate()` |
| Model | Job's `title_model` (older jobs: `model`); config source `Settings.model_for("title")` = `SUMMARY_TITLE_MODEL`. Gemini default `gemini-2.5-flash`; vLLM default `VLLM_MODEL`; OpenAI: must be set |
| Thinking | As the body |
| System | `summarize_engine.TITLE_PROMPT` |
| Parts | With `SUMMARY_MULTIMODAL` true: the row's FIRST and LAST page images (one when the row is one page; for a visit row that opens on an RFA or a work status piece, the visit's first page in place of the row's, `title_page`; for one that ends on such a piece, the report's last page in place of the row's, `title_last_page`), then `OCR TEXT:` plus the row's OCR text, then `_TITLE_IMAGE_INSTRUCTION`. If rasterising fails, or `SUMMARY_MULTIMODAL` is false: the OCR text only |
| Temperature | 0.0 |
| Max output tokens | `SUMMARY_MAX_OUTPUT_TOKENS` |
| Reply handling | `truncated` is ignored. `_usable_title()` upper-cases the reply, keeps it when it is 1 to 200 characters (`MAX_GENERATED_TITLE`) and otherwise falls back to the row's segmentation title, also upper-cased |
| Failure | Exceptions propagate to the summarize worker |

### Audit

Runs when `SUMMARY_VERIFY` is true (the default of `summarize_row(verify=None)`); callers such as
bundle export pass `verify=False`.

| Item | Value |
| --- | --- |
| Entry point | `get_provider().generate_structured(stage="summarize")` from `summary_verify.verify_summary()` |
| Model | Job's `audit_model` (older jobs: `model`); config source `Settings.model_for("audit")` = `AUDIT_MODEL`. Gemini default `gemini-2.5-flash`; vLLM default `VLLM_MODEL`; OpenAI: must be set |
| Thinking | As the body |
| System | `summary_verify.audit_prompt()`: `VERIFY_PROMPT`, or `VERIFY_PROMPT_FORM_CHOICES` with `SUMMARY_FORM_MARKS` on |
| Parts | One text part: `SOURCE`, the document date when known, `TITLE` when present, `SUMMARY`. A second look (`SUMMARY_AUDIT_PAGE_RECHECK`, only after a first answer that names an unsupported or contradicted statement and keeps less than half of the draft) sends the row's page images first (`page_image_parts`, `SUMMARY_IMAGE_MAX_PAGES`) and opens the text with `PAGE_IMAGES_NOTE`; a Request for Authorization (category 10) is sent them on its first look, under the same setting |
| Temperature | 0.0 |
| Max output tokens | The `max_output_tokens` argument, else `AUDIT_MAX_OUTPUT_TOKENS`, else `SUMMARY_MAX_OUTPUT_TOKENS` |
| Schema | `summary_verify._RESPONSE_SCHEMA`: object with `fixed_text` (string), `fixed_title` (string or null), `issues` (array of `{type, detail}`, `type` one of `unsupported`, `contradiction`, `date`, `laterality`, `vitals`, `pain_descriptor`, `capitalization`, `range_of_motion`, `duplicate_finding`, `prior_visit`). On vLLM, unless `VLLM_AUDIT_ISSUES_FIRST=false`, `_OUR_MODEL_SCHEMA`: the same three fields in the order `issues`, `corrected_title`, `corrected_summary` |
| Reply handling | `json.loads` of the reply text, our-model field names mapped back, then `_verified_reply()` |
| Truncated reply | Logged at WARNING; the original summary is kept, marked unverified and truncated |
| Failure | Any other exception, including a JSON parse error: logged at WARNING, original summary kept unverified. `JobCancelled` is re-raised |
| No call | An empty summary is returned unverified without a call |

## segment

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("segment").generate_structured(stage="segment")` from `segment_engine._window_rows()` |
| Model | `Settings.model_for_stage("segment")`: `GENAI_MODEL` on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `SEGMENT_THINKING_BUDGET` (-1); vLLM on only if `segment` is in `VLLM_THINKING_STAGES` |
| System | `backend/app/services/gemini.py` `SEGMENTATION_SYSTEM` |
| Parts | Gemini: the window's pages as one inline PDF (`DocumentPart`), or as vLLM's labelled images when that PDF is over 14 MiB (`rasterise.pdf_or_page_images`). vLLM: the window's pages as JPEG images, each preceded by a `Page N` text part, capped at `VLLM_SEGMENT_MAX_PAGES`. Then `SEGMENTATION_PROMPT` last |
| Window size | Gemini: packed to `WINDOW_BUDGET_MB` of raw PDF bytes and at most `WINDOW_MAX_PAGES` pages. vLLM: at most `min(WINDOW_MAX_PAGES, VLLM_SEGMENT_MAX_PAGES)` pages, no byte budget. Overlap `WINDOW_OVERLAP` |
| Sampling | Temperature 0.0, `top_p` 0.95, `top_k` 40 (`segment_engine._TOP_P`, `_TOP_K`) |
| Max output tokens | Gemini: not set. vLLM: `VLLM_SEGMENT_MAX_OUTPUT_TOKENS` (8,192) |
| Schema | `gemini.SEGMENT_RESPONSE_SCHEMA`: array of objects with `id`, `s`, `e`, `t`, `d`, `m` (`m` is `x` or `-`); `s`, `e`, `t`, `d`, `m` required |
| Reply handling | Code fences stripped, `json.loads`, each element through `gemini.parse_segment_item()`; an element that fails to parse is skipped. A truncated reply, invalid JSON or a non-list raises `_UnusableWindowReply` |
| Concurrency | `SEGMENT_WINDOW_WORKERS` windows at once |
| Failure | An unusable reply is asked again as two overlapping halves (`_rows_from_halves()`), recursively, down to 4 pages; below that, and for any other exception, it propagates and fails the segment job. A pool that outlives `Settings.pool_timeout()` raises `PipelineTimeoutError` |

## extract

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("extract").generate_structured(stage="extract")` from `extraction.extract_header()` |
| Model | `Settings.model_for_stage("extract")`: `GENAI_MODEL` on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `GEMINI_THINKING_BUDGET` (0); vLLM on only if `extract` is in `VLLM_THINKING_STAGES` |
| System | `extraction._HEADER_SYSTEM`, plus `_LETTER_SYSTEM` when a covering-letter field is asked for (`HEADER_PREFILL_FIELDS`) |
| Parts | One text part: an instruction plus the OCR text of the first pages (callers pass pages 1 to `min(15, page_count)`) |
| Max output tokens | Not set |
| Schema | `extraction._HEADER_SCHEMA`: object with `first_name`, `last_name`, `dob`, `lawfirm`, all strings, all required. Each field `HEADER_PREFILL_FIELDS` names (`attorney_name`, `doctor`, `letter_date`, `pages_received`) is added as a required string from `_LETTER_PROPERTIES`; with the setting empty (the default) the schema is exactly the four |
| Reply handling | `json.loads`; a decode error returns all four fields empty. Missing keys become empty strings. Empty OCR text returns all four empty without a call. A letter field is kept only as stored: `doctor` when it names exactly one `reporting.DOCTORS` entry, `letter_date` as mm/dd/yyyy, `pages_received` as a whole number above 0; otherwise empty. `prefill_letter_fields()` then writes each onto the record only where still empty (`pages_received` only when at most the page count) |
| Failure | Provider exceptions are not caught in `extract_header()`. The segment worker's call (`backend/app/worker/tasks.py`) logs a WARNING and continues; the API route (`backend/app/api/documents.py` `extract_header_route()`) handles `PipelineError` |

### extract: what a received file is

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("extract").generate_structured(stage="extract")` from `received_files.read_kind()`, called by `POST /api/documents/combine/files` (D2b) for each file added to "Upload records" (the answer is used only when the record has several files: one file is the records as it came, but the uploader may still add another) |
| Model | `Settings.model_for_stage("extract")`, as the header read: `GENAI_MODEL` on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `GEMINI_THINKING_BUDGET` (0); vLLM on only if `extract` is in `VLLM_THINKING_STAGES` |
| System | `received_files._KIND_SYSTEM`: the kinds of file a case arrives in, and what is NOT each (a subpoena's proof of service, a clinic's custodian declaration, an earlier QME report are records) |
| Parts | One text part: the file's page count and the text of its first page (the PDF's own text, else one OCR pass), cut at `_KIND_TEXT_CHARS` (6,000) |
| Temperature | 0.0 |
| Max output tokens | Not set |
| Schema | `received_files._KIND_SCHEMA`: object with `kind` (one of `received_files.KINDS`) and `certain` (boolean), both required |
| Reply handling | `json.loads`; a `kind` outside the kinds is not used. `check` (the uploader should look) is set unless `certain` is true |
| Failure | Never raises and never waits more than `KIND_WAIT_SECONDS` (15): any exception (the model server off, a refusal), no answer in time (the call is left to end on its own thread) or an unusable reply falls back to the keyword rules (`guess_kind`) with `check` set, logging only the exception's type. At most `_KIND_CALLS` (4) such calls run at once; with all four still running a file goes to the rules at once. A page with no text asks no model and answers `records`, flagged |
| Measured | Live box, 2026-11-19, the same 1,330 stored first pages of finished records with these instructions: medical records left as records 96%, subpoena paperwork 95%; the case's own advocacy letter 80%, proof of service 81%, declaration and email 74%, medical index 89% (the commonest slip: a letter or an email that lists the records read as the medical index). Keyword rules alone on 16,429 pages: 63-93% on the case's papers, 5% of medical documents and up to 28% of subpoena paperwork misplaced. The upload dialog therefore has every file confirmed by the uploader against its first page |

## dedup

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("dedup").generate_structured(stage="dedup")` from `dedup.confirm_cluster()` |
| Model | Caller's `model`, else `Settings.model_for_stage("dedup")`: `CLASSIFY_MODEL` on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `GEMINI_THINKING_BUDGET` (0); vLLM on only if `dedup` is in `VLLM_THINKING_STAGES` |
| System | `dedup.CONFIRM_PROMPT` |
| Parts | One text part: numbered blocks of title, date and the first 1,500 characters of each member's text (`_EXCERPT_CHARS`). A second look (`_second_look`): when the first leaves two or more members ungrouped and one holds another's opening further in, the same call again with that member read from there, its header saying the excerpt starts part-way in |
| Max output tokens | 256 |
| Schema | `dedup._CONFIRM_SCHEMA`: object with `duplicate_indices`, an array of integers |
| Reply handling | `json.loads`; indices outside 1..N are dropped; fewer than two confirmed members returns an empty list |
| Failure | Any exception, including a parse error: WARNING, and all candidate members are returned (the algorithmic candidate is trusted). `JobCancelled` is re-raised |
| No call | Clusters with fewer than two members; candidates whose similarity is at or above `DUPE_MODEL_OVERRIDE` skip the call in `backend/app/worker/tasks.py` |

## classify

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("classify").generate_choice(stage="classify")` from `classification.llm_classify()` |
| Model | Caller's `model`, else `Settings.model_for_stage("classify")`: `CLASSIFY_MODEL` on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `GEMINI_THINKING_BUDGET` (0); vLLM on only if `classify` is in `VLLM_THINKING_STAGES` |
| System | A fixed instruction to return one category id |
| Parts | One text part: the instruction, the category catalogue text, and the document text |
| Choices | The auto-assignable category ids (`classification._allowed_ids()`) |
| Max output tokens | Not set |
| Reply handling | Stripped text; returned only if it is one of the allowed ids, else `None` |
| Failure | Any exception: WARNING and `None`; `classify()` then decides from the embedding vote alone and flags the row for review. `JobCancelled` is re-raised |
| No call | `classify()` returns before the model when a rule matches the title or the text is empty |

## verify

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("verify").generate_choice(stage="verify")` from `verify_pass._same_document()` |
| Model | `Settings.model_for_stage("verify")`: `VERIFY_MODEL` (default `GENAI_MODEL`) on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `GEMINI_THINKING_BUDGET` (0); vLLM on only if `verify` is in `VLLM_THINKING_STAGES` |
| System | `verify_pass._VERIFY_SYSTEM` |
| Parts | PNG images first: the last page of the previous row, then up to two pages of this row (`FRAGMENT_PAGE_CAP`), rendered at 120 dpi; then the prompt, with OCR text from the two boundary pages when `VERIFY_USE_TEXT` is true |
| Choices | `YES`, `NO` |
| Max output tokens | Not set |
| Reply handling | True only when the stripped reply is `YES` |
| Failure | Any exception: WARNING and `False` (the boundary is kept). `JobCancelled` is re-raised |
| When it runs | At the end of segmentation when `VERIFY_MERGE` is true, on the boundaries `verify_pass.suspect_indices()` selects (`VERIFY_SUSPECT_CAP`, `VERIFY_TRIGGERED_ONLY`), on `CLASSIFY_WORKERS` threads |

### The visit merge's call

The same stage, model and thinking as the verify pass; only the question differs.

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("verify").generate_choice(stage="verify")` from `visit_merge._same_author()` |
| System | `visit_merge._SAME_AUTHOR_SYSTEM` |
| Parts | JPEG images first (`rasterise.page_image_parts`): the first and last page of the previous row, then the first and last page of this row (a one-page row once); then the prompt, which carries each row's pages, category, date and title and asks whether the same doctor or provider wrote or signed both - the same clinic, date or form is not enough |
| Choices | `YES`, `NO` |
| Max output tokens | Not set |
| Reply handling | True only when the stripped reply is `YES` |
| Failure | Any exception: WARNING and `False` (no merge). `JobCancelled` is re-raised |
| When it runs | At the end of segmentation when `MERGE_VISIT_PIECES` is true (off by default), after the verify pass, on the boundaries `visit_merge.candidate_indices()` selects, on `CLASSIFY_WORKERS` threads |

## doi

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("doi").generate_text(stage="doi")` from `summary_doi.extract_injury_date()` |
| Model | Caller's `model`, else `Settings.model_for_stage("doi")`: `GENAI_MODEL` on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `SUMMARY_THINKING_BUDGET` (-1); vLLM on only if `doi` is in `VLLM_THINKING_STAGES` |
| System | None |
| Parts | Gemini: the sub-document's first pages, at most 10 (`summary_doi._MAX_PAGES`), as one inline PDF, or as vLLM's images when that PDF is over 14 MiB. vLLM: the same pages as images at `DOI_IMAGE_LONG_EDGE_PX`. Then `summary_doi._ISOLATION_PROMPT` |
| Max output tokens | `DOI_MAX_OUTPUT_TOKENS` |
| Reply handling | `summary_doi._clean()`: dates normalised to `MM/DD/YY`, a cumulative-trauma range kept as one `CT` item, several items joined with ` & `, `-` when none |
| Truncated reply | Raises `RuntimeError` inside the call's own handler |
| Failure | Any exception, including truncation: WARNING; returns `-` by default, re-raises when called with `strict=True` (`backend/scripts/backfill_doi.py`). `JobCancelled` is re-raised |
| When it runs | Once per sub-document at the end of segmentation, on `DOI_WORKERS` threads (`segment_engine.run_segmentation()`) |

## deposition

| Item | Value |
| --- | --- |
| Entry point | `provider_for_stage("deposition").generate_structured(stage="deposition")` from `deposition_pages.transcript_page_offset()` |
| Model | Caller's `model`, else `Settings.model_for_stage("deposition")`: `GENAI_MODEL` on Gemini, `VLLM_MODEL` on vLLM |
| Thinking | Gemini `SUMMARY_THINKING_BUDGET` (-1); vLLM on only if `deposition` is in `VLLM_THINKING_STAGES` |
| System | None |
| Parts | Gemini: the transcript's first pages, at most 6 (`deposition_pages._MAX_PAGES`), as one inline PDF, or as vLLM's images when that PDF is over 14 MiB. vLLM: the same pages as images at `DEPOSITION_IMAGE_LONG_EDGE_PX`. Then `deposition_pages._PROMPT` |
| Max output tokens | `DEPOSITION_MAX_OUTPUT_TOKENS` |
| Schema | `deposition_pages._SCHEMA`: object with `pages`, an array of `{i, printed}` integers |
| Skipped | For a transcript printed condensed, four pages to a scanned sheet (`ocr.has_condensed_sheets()` finds the grid on one of the row's first six pages). Its page numbers are read from each quarter's OCR instead, with no model call |
| Reply handling | `json.loads`, then `_offset_from()`: the single offset that at least two pages (`_MIN_AGREEING`) agree on, else `None` |
| Truncated reply | Raises `TranscriptPagesUnreadableError`, a `PipelineError`, which propagates |
| Failure | Any other exception: WARNING and `None` (the summary cites no transcript pages). `JobCancelled` is re-raised |
| When it runs | For category 9 rows while the summary system message is built (`summarize_engine._build_system_message()`) |

## Backend-specific request shape

| Aspect | Gemini | OpenAI | vLLM |
| --- | --- | --- | --- |
| Inline PDF (`DocumentPart`) | Sent | Refused (`TypeError`) | Refused (`TypeError`); segment, doi and deposition send images instead |
| `top_k` (segment only) | Sent | Refused (`TypeError`) | Sent in `extra_body` |
| Structured output | `application/json` with the translated schema | `json_schema`, `strict: true` | `json_schema`, no `strict` |
| Choice | `text/x.enum` | `{"choice": enum}` object, unwrapped; an unparseable reply raises `ValueError` | `extra_body.structured_outputs.choice` |
| Strict schema side effect | none | Every property required, `additionalProperties: false` | Same as OpenAI, so the unused segmentation `id` must also be emitted |
| Image token estimate for the pacer | 1300 per image | 2200 per image | 827 per image |

## Related pages

- [Model providers](../explanation/model-providers.md)
- [Configuration reference](configuration.md)
- [Summarization](../explanation/summarization.md)
- [Segmentation](../explanation/segmentation.md)
- [Categorization](../explanation/categorization.md)
- [Duplicate detection](../explanation/duplicate-detection.md)
- [How to switch model backends](../how-to/switch-model-backends.md)

<!-- reviewed: 2026-09-30 -->
