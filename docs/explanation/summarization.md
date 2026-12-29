# Summarization

Summarization turns each reviewed sub-document of a record (a "row": a page range with a category,
a date, a date of injury and a review flag) into one delivered entry: an ALL CAPS header line, a
body, and the provenance and review flags a reviewer needs before the entry ships. It exists because
the deliverable is a medical-legal document: every entry has to say only what its own pages say, in
the house style the reviewers' own reports use, and has to be traceable to the model and prompt
that wrote it.

This page explains how one row is summarized and how the summarize job drives many rows. Job states
and the pause and resume machinery in general live in [Pipeline and jobs](pipeline-and-jobs.md); the
letter the entries end up in lives in [Deliverable layout](deliverable-layout.md).

## Where it runs

The engine is `backend/app/services/summarize_engine.py` `summarize_row()`. It is deliberately
database-free: callers hand it the row, the resolved prompt and the models, and it returns a plain
dictionary. Three callers use it, and they do not call it the same way.

| Caller | Code | Models | Audit | Record-level context |
| --- | --- | --- | --- | --- |
| Summarize job (worker) | `backend/app/worker/tasks.py` `_summarize_work()` | Body, title and audit models pinned on the Job | `SUMMARY_VERIFY` (on by default) | Stored OCR from the row or the page-text store, unreadable pages, embedded-review pages, standalone studies list |
| Single-row re-draft | `backend/app/api/documents.py` `resummarize()` | Body from the request or config; title and audit from live config | `SUMMARY_VERIFY` | The row's stored OCR, standalone studies list; no embedded-review pages, no unreadable-page seed |
| Bundle summarize | `backend/app/services/bundles.py` `bundle_summary_entries()` | Body from the request or config; title and audit from live config | Always off | The row's stored OCR only |

The rest of this page describes the worker path unless it says otherwise.

## How one row is summarized

```mermaid
flowchart TD
    A[Row + resolved prompt + models] --> Z{Category 18?<br/>illegible}
    Z -- yes --> ZZ[Fixed line 'Document was illegible.':<br/>no OCR, no model call]
    Z -- no --> B[Build system message:<br/>preamble for the category + category prompt]
    B --> C[Fingerprint preamble + prompt]
    C --> D[Append per-row blocks:<br/>document date / studies list / deposition page numbers]
    D --> E{Stored OCR text usable?<br/>not a deposition}
    E -- yes --> G[Use stored text]
    E -- no --> F[Re-OCR the pages with the reporting extractor]
    F --> G
    G --> H{Any text?}
    H -- no, some pages errored --> N[Notice-only entry:<br/>no model call]
    H -- no, pages read but blank --> X[EmptyExtractionError]
    H -- yes --> I[Body call: page images + OCR text + instruction<br/>429 fallback, one truncation re-ask]
    I --> J[Title call: first + last page images + OCR text]
    J --> K[House style on the body]
    K --> L{Audit enabled?}
    L -- yes --> M[Audit call + guards]
    L -- no --> O
    M --> O[Append trailing notices]
    O --> P[Output dict with provenance]
```

0. **Illegible.** A row a reviewer put in category 18 returns at once from `_illegible_output()`:
   the body is `ILLEGIBLE_SUMMARY` ("Document was illegible."), the header is the row's own title
   and date, and nothing is read, rendered or sent to a model. `noticeOnly` is false, because it is
   the reviewer's decision rather than a failure, so the job does not end needs_attention.
1. **Models.** The worker passes the three models stored on the Job (`job.model`,
   `job.title_model or job.model`, `job.audit_model or job.model`). A caller that omits one gets it
   from `Settings.model_for()` (`summarize_engine.py` `_resolved_models()`).
2. **Prompt.** The caller passes the category prompt it resolved from the database first. Without
   one, the engine falls back to `backend/app/services/prompts.py` (key `category_NN`, or
   `category_100` when the key is missing).
3. **System message.** `_build_system_message()` joins the shared preamble for this category and the
   category prompt, fingerprints that text, then appends the per-row blocks (see below).
4. **Source text.** `_row_source_text()` reuses stored OCR text or re-reads the pages (see
   [Source text](#source-text-stored-ocr-and-unreadable-pages)).
5. **Empty text.** If nothing was read and some pages errored, the row becomes a notice-only entry
   and no model is called. If the pages read cleanly and hold no words, the engine raises
   `EmptyExtractionError`.
6. **Body, title, house style, audit.** The three model calls and the deterministic passes described
   below.
7. **Trailing notices** are appended after the audit, to both the raw and the audited body.
8. **Output.** `summarize_row` returns the dictionary the worker persists as one `summaries` row via
   `backend/app/worker/tasks.py` `_build_summary()`, or one per visit when the row's pages record
   several dated visits (see [A page of several visits](#a-page-of-several-visits)).

## The system message

### The preamble is assembled per category

The shared rules are separate blocks in `summarize_engine.py`, assembled by `build_preamble()`. They
were split because a single shared block reached 4,927 characters, 81% of the system message for a
one-line laboratory summary, which was being instructed about depositions, range of motion and pain
scales that cannot apply to it (comment above `_FACTUALITY`).

Every category receives the factuality rules (`_FACTUALITY`), the point-scope rule
(`_C_POINT_SCOPE`), the no-billing-codes rule (`_C_CODES`), the bold-labels-only rule (`_F_BOLD`) and
the sentence-case rule (`_F_SENTENCE_CASE`). The rest depend on the category sets defined just above
`build_preamble()`:

| Category | Normal findings (`_C_NORMAL_FINDINGS`, `_C_UPDATED_FINDINGS`) | Verdict (`_C_VERDICT`) | Embedded review (`_C_EMBEDDED_REVIEW`) | Examination blocks | Prior history and studies (`_C_PRIOR_AND_STUDIES`) | Work status (`_C_WORK_STATUS`) | Format |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1, 5, 6 | yes | no | no | yes | no | 1 only | one paragraph |
| 2 | yes | no | no | yes | yes | yes | one paragraph |
| 12, 13 | yes | no | yes | yes | yes | yes | one paragraph |
| 3, 14 | no | yes | no | no | no | no | one paragraph |
| 9 | no | no | no | no | no | no | groups of ten pages |
| 4, 7, 8, 10, 11, 15, 16, 17 | no | no | no | no | no | no | one paragraph |
| 100 | yes | yes | yes | no | no | no | one paragraph |
| Any id not in `_KNOWN_CATEGORIES` | yes | yes | yes | yes | yes | yes | one paragraph |

The **examination blocks** are height and weight (`_C_VITALS`), pain (`_C_PAIN`), range of motion
(`_C_RANGE_OF_MOTION`), the checklist of what a visit documents (`_C_VISIT_DETAILS`), the permanent
and stationary report's six statements (`_C_PERMANENT_AND_STATIONARY`) and the one-figure-per-side
rule (`_C_EACH_SIDE`). They move together: each is a rule about an examination, or about an
encounter that documents one.

- **Default is include.** An id the code does not know (an admin can create one at any time) gets
  every block except the deposition format, so a new category is never silently under-instructed.
- **Copying the visit exactly (2026-12-22).** Four kinds of error in the same changelog that all
  read as FAITHFUL, because the words are on the page in a different tense, a different section, or
  an older value the chart struck through. The rule each one answers sits with its kind:
    - `_FACTUALITY` (every category) keeps PERFORMED at this visit, RECOMMENDED, REQUESTED,
      SCHEDULED and COMPLETED EARLIER apart. The reviewer calls this the most serious of the lot -
      "the summary states something that did not happen" - from a patient who ASKED for repeat
      injections reported as having had them, and a request for the RESULTS of a completed EMG
      reported as an order for a new one. It also says to copy a grade or a qualifier as written
      ("mildly positive", "as current injury"), to add no unit the document does not give, to keep
      SEVERITY apart from TIMING, to spell out an abbreviation a reader could mistake, and not to
      copy a typing error that changes what the document says.
    - `_C_RANGE_OF_MOTION` names the AMA Guides, Fifth Edition as the source of the normal value,
      and forbids calling a measurement reduced when it is not below normal - a motion described as
      painful, with no measurement and no statement that it is limited, is "painful".
    - `_C_UPDATED_FINDINGS` (the examination categories) reports the NEW value where the chart
      updates a finding in place ("++ --> +"), and says a telephone or video visit reports only
      what was found that day, saying the examination was limited.
    - `_C_CODES` widens from billing codes to the numeric code a form gives for a body part: a WCAB
      application lists the parts claimed by the Board's own numbers, which are not billing codes
      and so were not reached.
- **What a visit documents (2026-12-22).** The senior reviewer proofread three records on our model
  and corrected 36 of 41 summaries; his changelog ranks what the summaries left out first, at 26 of
  those 41. They were faithful and short. Four blocks answer it, and all four are deliberately
  written as rules about content that already has a point rather than as new points, because
  `_C_POINT_SCOPE` forbids adding a point the category rules do not name:
    - `_C_VISIT_DETAILS` is a CHECKLIST, run before finishing: the results of studies reviewed at
      the visit with their dates, the improvement the patient reports with its percentage, current
      and newly prescribed medications, past surgeries with their dates, referrals, the follow-up
      interval and the tests planned, and everything a Request for Authorization filed with the
      visit asks for, which belongs in the treatment plan. An item the document does not document
      is not mentioned and gets no heading of its own.
    - `_C_PERMANENT_AND_STATIONARY` names the six things a PR-4 or a permanent and stationary
      report is written to state, including the reasoning behind the apportionment.
    - `_C_PRIOR_AND_STUDIES` gives categories 2, 12 and 13 a "Prior medical history" and a
      "Diagnostic testing" point, with the reviewer's own exception: a review of another doctor's
      records names whose findings it reports and carries the reviewing doctor's comments under a
      "Discussion" point instead.
    - `_C_WORK_STATUS` says to take the work status only from the disability or work status
      section of THIS visit, never from the history or another doctor's opinion, and that an
      employer, a job title and a follow-up instruction are not a work status - nor is "RTC",
      which means return to clinic. Where this visit states none, the point is left out rather
      than written as "not specified".
- **An examination is reported as the document records it (2026-12-22).** `_C_NORMAL_FINDINGS` used
  to omit anything an examination recorded as normal, on the reasoning that a reader assumes what is
  not mentioned was normal (widened 2026-07-31 on tester feedback). The senior reviewer asked three
  times in one log for the opposite - "Exams include the documented normal findings, not only the
  abnormal ones", with a gait, muscle testing, sensation, reflexes and "no scars or bruising" as
  his examples - so the examination half of that block is reversed and a normal finding written as
  an absence is a finding too. The HISTORY and the ASSESSMENT keep the old rule, as do a refused
  test and an inconclusive result, and the model is still forbidden to call a part normal that the
  document does not examine.
- **Each side keeps its own figure (`_C_EACH_SIDE`).** Where the document gives a separate
  measurement, percentage, finding or result per side or per body part, each is reported with the
  side it belongs to; a general statement is not attached to one body part.
- **Category 100 is a known id with unknown content.** It takes the content blocks but not the three
  measurement blocks; whether it should get them is an open question the code records against
  issue #216.
- **A form's check boxes (`SUMMARY_FORM_MARKS`, off by default).** A form prints its choices -
  treatments, body parts, complaints, restrictions - each beside a box, and its OCR text keeps every
  printed choice while losing the marks. The senior reviewer reported on 2026-11-06 that summaries
  of such forms list choices nobody ticked (a therapy SOAP form with two procedures ticked,
  summarized with five). With the setting off nothing below is sent, and every prompt is
  byte-for-byte what it is without the feature. With it on:
    - every category gets `_C_MARKED_CHOICES` (`build_preamble(marked_choices=True)`): report only
      the marked choices, read the marks from the page images, leave out a choice whose mark cannot
      be made out; the closing instruction becomes `_MULTIMODAL_INSTRUCTION_FORMS`, which says the
      same; and the audit is sent `VERIFY_PROMPT_FORM_CHOICES` (see [Audit](#audit));
    - a row flagged for manual check (`m` = `x`) of at most two pages first has its check boxes
      MEASURED, with no model call (`backend/app/services/form_boxes.py`): each page is rendered
      at 200 dpi (lower only for a page declared absurdly large; see
      [OCR and page text](ocr-and-page-text.md#a-page-declared-too-large)), every small thin-lined
      square on it is found, the ink inside it is measured
      (`MARKED_INK`), and the words printed to its right, wrapped lines included, are its label
      (a Tesseract word-position pass). Squares that touch along a line or down a column are cells
      (a field of one square per digit, a grid), not check boxes, and a page whose boxes are
      mostly inked is not read at all. The body is handed a `FORM CHECK BOXES` list of the marked
      and the not-marked choices, after the OCR text and before the closing instruction
      (`_form_marks_parts()`). The list says a choice listed as not marked has an
      empty box and must never be reported, and that a choice not in the list is judged from the
      images: a choice marked by circling it, or printed with a solid square, is not in it;
    - only where the pixels find no box on the row (a form that circles its choices, say), or
      find boxes but not one of them inked (a form marked beside its boxes, or in a faint pen),
      are the boxes read by the model instead, in a call of their own at 2048px, and that list
      says to report only the choices it lists as marked. A read that fails, is cut off or finds
      no choices adds nothing.
- **Why it is measured before it is on: the live box, 2026-11-09 and -10, with the model that
  wrote the reported summary.**
    - The rule alone took the reported row from three unticked procedures to two, in 3 of 3 runs.
    - Asked only which boxes are marked, at the body's 1024px images the model named two unticked
      procedures as ticked (2 of 2 runs); at 2048px it named exactly the ticked ones (2 of 2), but
      a later wording of the same question named them again.
    - The whole feature on 20 summaries a reviewer had trimmed of unticked treatments by hand:
      wrong treatments 33 before, 15 after; treatments the reviewer kept, 26 of 29 still listed;
      7 of 20 summaries fully right.
    - In 12 of the 15 left the box read itself called the box ticked, and on 10 of them four
      reads, two with a stricter question, all agreed. Reading twice does not remove a mistake the
      model makes every time. Six of those were one form template on which every read and the
      reviewer disagree.
    - So the boxes are now measured from the pixels first. On the reported form every box was
      found, the ticked ones measured 0.36-0.39 ink and every empty one 0.000, and every label
      came out whole.
    - Measured as it ships (2026-11-10), on the same 20 trimmed summaries: wrong treatments 33
      before, 10 after; treatments the reviewer kept, 26 of 29 still listed; 10 of 20 fully right.
      On 10 flagged forms a reviewer shipped unedited, 26 of 27 treatments kept, none dropped for
      a box read as empty. Six of the 10 left are one template's "therapeutic activities" box,
      inked like the ticked box beside it (0.25-0.32) though the reviewer removed it: the mark
      is on the page. On every one of the 63 trimmed summaries, where the pixels found a
      treatment's box they agreed with the reviewer on 113 of 126, the other 13 being 8 of those
      inked boxes and 5 more.
    - Those six are RIGHT. Asked, the senior reviewer answered (2026-11-10) that removing
      therapeutic activities was "mostly a convenience thing" - copying one line instead of
      retyping it - and "if it is automated then yes, it is fine to include it when it is
      ticked". So a ticked choice is reported, and against that rule the result is 33 unticked
      treatments before, 4 after, and 16 of 20 summaries fully right. Do not "fix" the box back
      out.
    - The model read stays for a row with no box found: on the four trimmed rows that used it,
      running them without it left four more unticked treatments in and kept nothing more.
- **5 is also told to mark separate visits** (`_F_SEPARATE_VISITS`, in the format section),
  because its pages can be a log of several dated visits, and **3 to mark separate studies**
  (`_F_SEPARATE_STUDIES`), because one report can hold several studies, on several dates or on one -
  see [A page of several visits](#a-page-of-several-visits). No other category gets either, an
  unknown id included.
- **10 is told to report the form's answer** (`_C_RFA_RESPONSE`). The state Request for
  Authorization form ends with a response section for the claims administrator or utilization
  review: boxes for Approved, Denied or modified and Delay (and for a request previously denied or
  liability disputed), a date, an authorization number and a signature. The senior reviewer asked
  on 2026-11-18 that the summary say whether the request was approved or denied when it is filled
  in, rather than filing such a form as a utilization review (15). When a box there is marked, the
  summary ends with a `**Utilization Review**` point naming the marked choice in the form's words
  and the section's date; when none is marked, or the mark cannot be made out, it says nothing.
  The marks are check boxes the OCR text cannot show, so the point is read from the page images,
  and a category 10 audit reads them too (see [Audit](#audit)). Category 10's own points name it as
  point d as well; the block carries it where a deployment's own prompt row shadows `prompts.py`.
  No other category gets it, an unknown id included.
- **10 is told to give the request its own heading** (`_C_RFA_REQUEST`, before the response
  block): what the form asks for - a treatment, test, referral, medication or equipment - goes
  under a `**Service/Good Requested**` point after the diagnoses, never as a plain sentence
  inside or after another point and never without the heading. A reviewer reported on
  2026-12-03 that the request sometimes came out as a sentence after the diagnoses, or with no
  bold heading at all, mostly on Gemini. Category 10's prompt named the point, but all three of
  its examples wrote the request as plain text ("Requested twelve sessions ..."), and a model
  follows an example; the examples now carry the heading. The block says it again where a
  deployment's own prompt row shadows `prompts.py`. No other category gets it.
- **15, 16 and 17 get the minimal preamble on purpose.** A discharge summary (16) would be told by
  `_C_NORMAL_FINDINGS` to omit what is normal, which is most of its content; a job description (17)
  describes a job, not a patient. Their requirements are stated in their own prompts instead.

### The category prompt

The worker resolves one prompt per category before the thread pool starts, because the database
session is not thread-safe (`tasks.py` `_prompts_for_rows()`). Resolution is
`backend/app/services/catalog.py` `get_prompt()`:

1. The category's own row in the `prompts` table (an admin edit, which always wins).
2. The category's own code prompt in `prompts.py`.
3. The general (category 100) row in `prompts` - reached only by a category with no code prompt.
   Category 11 is the one such category, deliberately.
4. The general code prompt.

An admin-saved prompt row therefore shadows the code prompt for that category until it is reverted.
[How to change a summary prompt or rule](../how-to/change-a-summary-prompt-or-rule.md) covers this.

### Per-row blocks

After the fingerprint is taken, `_build_system_message()` appends up to three blocks that carry row
or record data:

| Block | Categories | What it tells the model |
| --- | --- | --- |
| `_document_date_block()` | 1, 2 (`_CURRENT_VISIT_CATEGORIES`) | The document's own date: summarize that encounter, not a recap of earlier visits. Omitted when the date is `-`. |
| `_standalone_studies_block()` | 12, 13 (`_EMBEDDED_REVIEW_CATEGORIES`) | The category-3 studies that are their own included rows elsewhere in the record, so an embedded records review does not restate them. Built from the full included row set, so a resumed run gives the same list. |
| `_deposition_pages_block()` | 9 | Whether the `Page N:` markers are the transcript's own printed numbers, or record positions that must not be cited. |

They go into the system message, not the user content, so the user payload order stays page images,
then OCR text, then the instruction (`_MULTIMODAL_INSTRUCTION`), which is sent last per Google's
context-first guidance.

## Source text: stored OCR and unreadable pages

- **Seeding.** Before the pool starts, `tasks.py` `_seed_row_text()` gives every row its
  `unreadable_pages` (pages whose `page_texts.extract_ok` is false) and, when the page-text store
  holds every page of the row and read each one cleanly, its `source_text`. A row with even one
  errored page is left to re-extract. The duplicate check may already have stored `source_text` on
  the row itself; that is reused too. See [OCR and page text](ocr-and-page-text.md).
- **Depositions never reuse stored text.** Category 9 is re-read with page markers, because page
  boundaries cannot be recovered from concatenated text.
- **Re-extraction wins.** When the engine re-reads pages it uses
  `backend/app/services/ocr.py` `extract_pages_with_report()`, and that run's errored pages replace
  the seeded list. A page that timed out earlier and reads now is not announced.
- **Only an errored page is announced.** A page that read cleanly and holds no words (a film, a
  photograph, a separator sheet) is silent.

### Notices are built in code

A model asked to describe a page it cannot read is the shape that invents content, so every notice
is a fixed sentence from `summarize_engine.py`:

| Case | Function | Result |
| --- | --- | --- |
| Nothing on the row could be read | `unreadable_notice()` via `_unreadable_output()` | The body IS the notice; every model field is NULL; `noticeOnly` is true; no DOI prefix |
| A reviewer marked the row illegible (category 18) | `_illegible_output()` | The body is `ILLEGIBLE_SUMMARY`; every model field is NULL; `noticeOnly` is false; no DOI prefix |
| Some pages could not be read | `partial_unreadable_notice()` | Sentence appended to the summary of the readable pages |
| An excluded records-review block belongs to this evaluation | `embedded_review_notice()` | Sentence appended naming the review's pages |

Trailing notices are appended by `_trailing_notices()` after the audit (the audit checks the body
against the source, and these sentences are not in the source) and after capitalisation (so the
transform never rewrites them). For a deposition the notice cites pages in transcript numbering,
falling back to record pages if any shifted number would be zero or less (`notice_pages()`). For a
condensed transcript it cites the printed numbers of the quarters that could not be read, falling
back to record pages when a whole sheet could not be read, since that sheet's numbers are unknown.

The embedded-review tag exists because an evaluation's embedded records review is split off as its
own row and excluded, which left its pages unmentioned. `tasks.py` `_seed_embedded_review_pages()`
walks back from each excluded row whose title matches a records-review pattern to the nearest
included row, and tags it only if that host is category 12 or 13.

## The three model calls

All three go through `backend/app/services/llm/__init__.py` `get_provider()`, which resolves the
backend for the `summarize` stage. See [Model providers](model-providers.md) and
[Model calls by stage](../reference/model-calls-by-stage.md).

| Call | Prompt | Input | Temperature | Output cap | On failure |
| --- | --- | --- | --- | --- | --- |
| Body | Preamble + category prompt + per-row blocks | Page images (when `SUMMARY_MULTIMODAL`), OCR text, instruction | `SUMMARY_TEMPERATURE` (0.0) | `SUMMARY_MAX_OUTPUT_TOKENS` (8192) | 429 fallback, one truncation re-ask; read in parts when the prompt is too long |
| Title | `TITLE_PROMPT` | First and last page images + OCR text (multimodal on) | 0.0 | `SUMMARY_MAX_OUTPUT_TOKENS` | Rejected answer falls back to the segmentation title; a too-long prompt is retried with the first part of the text |
| Audit | `VERIFY_PROMPT` (`summary_verify.py`) | Source, document date (categories 1 and 2 only), title, body | 0.0 | Argument, else `AUDIT_MAX_OUTPUT_TOKENS`, else the body cap | Fail-safe: body ships unaudited; not attempted for a body written in parts |

The three models are resolved once, when the Job is created (`backend/app/services/jobs.py`
`create_job()`), and stored on it, so a job resumed after a configuration change keeps the models it
started with. Defaults per backend are in [Configuration](../reference/configuration.md).

### Body

`_generate_body()` makes the call, then:

- **429 fallback.** If the call raises a rate-limit error (`errors.is_rate_limited()`, status 429)
  after the retry seam has spent its budget, and `SUMMARY_BODY_FALLBACK_MODEL` is set and differs
  from the body model, the body is asked once of the fallback model. It is a fallback, not a race:
  asking both at once would double load on a pool that is already refusing. The row records the
  model that answered in `model` and the one asked for in `bodyFallbackFrom`. With the shipped
  Gemini defaults the fallback equals the body model, so it only takes effect when the body model is
  changed.
- **Truncation re-ask.** If the reply hit the token cap, `_retry_if_truncated()` re-asks once at
  `SUMMARY_MAX_OUTPUT_TOKENS x SUMMARY_TRUNCATION_RETRY_MULTIPLIER` (a multiplier of 1 or less turns
  it off). A finished reply beats a truncated one; between two truncated replies the longer wins; an
  empty reply never wins; a retry that raises is swallowed because a partial body beats losing the
  row. It runs against whichever model answered - or, with summarize on vLLM and
  `VLLM_SUMMARY_TRUNCATION_MODEL` set, against that model instead (the base model while a summary
  adapter writes: measured 2026-10-20, 12 of the adapter's 13 cut-off exam bodies were loops, so
  re-asking the adapter only loops for longer). The row's `model` names whichever reply ships.
- **Deposition coverage check.** For category 9, `_log_incomplete_deposition()` logs a warning when
  the body cites less than half of the transcript pages it was given. It changes nothing. It exists
  to separate a model that stopped early (reported as finished) from token truncation.

A body that is still truncated after the re-ask is stored, and the row is flagged
`manual_check`.

#### A document too long for one request

`_body_or_parts()` wraps `_generate_body()`. When the model server refuses the prompt as longer than
its context window, the vLLM provider raises `ContextTooLongError` (`backend/app/errors.py`) instead
of a bare 400, and the body is read in parts. vLLM words that refusal two ways - the prompt plus the
reply do not fit ("maximum context length is ..."), or the prompt alone does not ("Input length (...)
exceeds model's maximum context length (...)") - and `_context_too_long()` recognises both:

1. `_text_parts()` cuts the OCR text at line breaks into consecutive pieces that each fill at most
   60% of the window, sized from the refused prompt's own token count when the server states it,
   else from an estimate of 0.5 tokens per character.
2. Each piece is summarized under the same system message, as OCR text alone with an instruction that
   it is part *i* of *n*. Page images are not sent: the document's images would not fit either.
3. The part summaries are summarized once more, under the same system message, into the one body
   that ships. Each call goes through `_generate_body()`, so the 429 fallback and the truncation
   re-ask still apply.

The title call is retried with the first piece when its prompt is refused the same way
(`_title_or_head()`), and the audit is not attempted for a body written in parts
(`_audit_fits()`): its source is the same text that did not fit. Every document that fits keeps its
single call. Measured 2026-10-23: our model's window is 131,072 tokens, and two whole hospital stays of
149 and 253 pages (about 280,000 and 1,060,000 characters of OCR text) failed their rows before this.
Gemini's window is far larger, so in practice only the vLLM path reaches it.

### Title

`TITLE_PROMPT` asks for one ALL CAPS line: `AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE.` The order
was measured against 812 of 813 human-written entries. Diagnostic studies are named by modality,
side, body part and contrast rather than by document class; a deposition is titled
`DEPOSITION OF <NAME>` with no author or facility; absent elements are left out with their
separator; no dates, page numbers or patient name. The model still put the court reporter and the
reporting agency in front of a deponent on about a quarter of the live box's deposition titles, so
the code enforces it too (below), and adds the transcript's volume from its cover - the model named
one in 2 of 174 titles, where reviewers had added it to 9 of the 64 they retyped (2026-11-13).

The author is the name PRINTED on the page - the typed name under or beside the signature, a
physician field on a form, or the letterhead - never a transcription of a handwritten signature;
when no printed name can be read in full the author and credentials are left out. It is also never
the PATIENT, nor the laboratory or medical director a laboratory prints on every report it issues
(2026-12-22: an ECG titled with the patient's name, a laboratory report with its director's).

Three more rules joined the prompt on 2026-12-22, from the reviewer's changelog and the title rows
of his 12-18 and 12-21 logs:

- **The facility is a place, not a practice or an office number.** A SPECIALTY ("ORTHOPEDIC
  SURGERY") names what the provider practises, and a site or clinic CODE in the page header
  ("0319 PHOENIX METRO CENTER", "LAX 8TH STREET", "CMC-COMMERCE") names which office of a chain
  printed the page. The chain's own name goes in the title, on its own.
- **The document type is the document's OWN heading, complete.** A heading that runs onto a second
  line is one heading - "PRIMARY TREATING PHYSICIAN'S MED-LEGAL PERMANENT AND STATIONARY REPORT",
  not "PERMANENT AND STATIONARY REPORT" - and a section label printed inside the document ("WC
  RECHECK", "THERAPY APPOINTMENT DETAIL") is not a heading. A state form's code is not part of its
  title: "REQUEST FOR AUTHORIZATION", not "REQUEST FOR AUTHORIZATION DWC FORM RFA".
- **A procedure and a laboratory report are named.** A procedure takes the procedure's own name
  with its side and level ("RIGHT L3-L4, L4-L5 LUMBAR TRANSFORAMINAL EPIDURAL STEROID INJECTION"),
  never "PROCEDURE NOTE"; a panel of test results printed with reference ranges is titled LAB
  RESULTS, never the test's name and never "LABORATORY REPORT".

One title rule the reviewer asked for is NOT in the prompt: "give the same provider's reports of
the same type identical titles". The title call sees one sub-document at a time and cannot know
what the record's other rows were called, so the record-level passes do it in code
(`consistent_titles()`, [below](#record-level-passes-at-export)). The call is sent
the row's first and last page images (letterhead and signature block) with the OCR text
(`_title_contents()`), because OCR cannot read a signature drawn over a typed name: reviewer
feedback on 2026-10-02 showed titles opening with OCR's fragment of such a name, and with the
letters OCR made of a cursive signature.

A visit row (category 1, 2 or 5) that OPENS on an RFA or a work status - a reviewer merged the form
with the visit after it - is sent the visit's first page in place of the row's
(`row["title_page"]`, found by `visit_merge.visit_page_after_a_form()` from the newest segment
job's pieces and seeded by `visit_merge.seed_title_pages()` in the summarize run, a Re-draft and a
bundle's on-demand summaries). Read from the form's page, the title named the form. Measured
read-only on the live box on 2026-11-24 with the deployed title call (281 such rows, real Gemini
calls): the title named the work status or the RFA on 97 rows from the row's first page and on 12
from the visit's page; the reviewers' own titles named the form on 2 of the 127 they retyped, and
agreed with the new title on 117 of them against 62. Putting the visit's text first as well made
no difference (14). The body is unchanged.

The mirror case: a visit row that ENDS on a work status or an RFA - the form attached after the
report by a reviewer's merge, "One entry per date" or the automatic visit merge - is sent the
report's own last page in place of the row's (`row["title_last_page"]`, the page before the first of
the forms at the row's end, found by `visit_merge.report_page_before_forms()` and seeded with
`title_page`). The senior reviewer, 2026-12-14, on a primary treating physician's progress report
titled as the work activity status report on its last page: "Ideally it should be titled Primary
Treating Physician's Progress Report." The report's own last page carries its signature block, so
the author is read from the report's. Measured read-only on the live box on 2026-12-14 with the
deployed title call (real Gemini calls, same text, temperature 0) on the visit rows ending on such a
form: of the 34 whose stored title named the form, today's call named it again on 18 and, asked once
more, on 14 (Gemini is not repeatable: asked twice the same way, 50 of 92 titles came back
identical), and on 6 from the report's last page; it agreed in kind with the 24 titles reviewers had
retyped on 14 against 8. Of 40 that already named the report, 39 still did either way.

The pages do not settle it: the row's text still holds the form's. So a category 1 or 2 title whose
document type still names a lesser form - a work status, an RFA, a proof of service, billing, a
history or registration form, a prescription, a referral, an x-ray - takes the document type of the
row's priority piece when it has one: the first draft piece that is a PR-2 or PR-4, a doctor's first
report, an initial evaluation, report or consultation, or a permanent and stationary report
(`visit_merge.priority_piece_title()`, seeded as `row["priority_title"]` with the title pages;
`summarize_engine.with_priority_type()`, applied by `_row_title` to the generated title and the
audit's corrected title). The piece's segmentation title is tidied like any title, so a PR-2 gets
the form's printed name; the author and the facility stay, and a piece whose type still names an
author is not used. The senior reviewer's error log,
2026-12-17: "it should prioritize certain titles when applicable, such as Primary Treating
Physician's Progress Report, or just Progress Report. Or in the case of category 2, Doctor's First
Report ... or Initial Evaluation." Measured read-only on the live box the same day over every stored
summary: 93 titles would change; of the 65 a reviewer had retyped, 50 now carry exactly the
reviewer's document type and 60 come closer to the reviewer's title (5 further; mean similarity
0.631 to 0.884); no reviewer kept the form's type. A row titled as a form with no priority piece
keeps its title (88).

The facility is read the same way, from the image as well as the OCR, because a logo or stylised
letterhead is where OCR garbles most; a facility that cannot be read in full as real words is left
out rather than written as a fragment. Reviewer feedback on 2026-10-06 showed a title carrying
letters from an institute's logo beside an entry that named the institute correctly, and a
read-only measurement the next day put 38 of the 45 such one-off facility spellings on this call
(`_TITLE_IMAGE_INSTRUCTION` now names the facility as well as the author).

The 150-character limit in the prompt is a hint only: the call has no response schema and Gemini
does not enforce `maxLength`. `_usable_title()` is the enforcement:

- Every stored title is in **capitals**: the reply is upper-cased before anything else reads it, and
  so is the segmentation-title fallback. The prompt asks for capitals but nothing enforced it, and
  the audit's corrected title was the hole. On our model 39 of 189 audit-corrected titles came back
  in Title Case (Gemini 5 of 1,318), and a reviewer reported it on 2026-10-22: "titles should be
  capital always". A corrected title that differs from the current one only in case is no
  correction, so it stores nothing.
- A generated title that is empty or longer than `MAX_GENERATED_TITLE` (200) is **rejected** and the
  row's segmentation title is used instead. Rejected rather than truncated: a 620-character answer
  (seen once, deterministically, on one document) is the wrong kind of answer, and storing it
  overflowed the 512-character column and killed a 124-row job.
- The segmentation title fallback is **truncated** to `MAX_STORED_TITLE` (512 minus the length of the
  three decorations), because a long segmentation title is a real header that is merely long.
- An accepted title passes through `tidy_title()`. Its `without_license_numbers()` step takes out
  a license number and the word naming it (`LIC. AC12345`, `STATE LIC, 12345`, `LICENSE #12345`,
  `STATE BAR NO. 123456`, an `NPI`), and a credential slot left holding only `STATE LIC.` or a
  bare code; when the slot is emptied the author's element ends with the name. Nothing is put in
  its place: every reviewer who retyped such a title on the live box (38, 2026-12-09) took the
  number out and typed no credential. Its `without_dates()` step takes out every whole date - a
  day, month and year in figures or with the month's name - with the word that introduced it
  (`DATED`, `DOS`, `DATE OF SERVICE`, `ON`, `OF`, ...), its brackets and the second date of a
  range; a bare year, a month and day, a spine level or a form number stay. The prompt already
  forbids a date, and the date has its own column, but 194 stored titles carried one, 34 of 151
  naming a different day from the summary's own; reviewers took it out 115 times in 117 and
  never typed one in. Its `without_dashes()` step reads every spaced dash in the header line
  (a reviewer, 2026-12-15, on both models: titles "sometimes use dashes instead of
  periods/commas"; 1,107 of the 24,527 titles made since August carried one, and reviewers typed
  one into 2 of the 4,402 titles they retyped). A dash standing for the period between elements
  becomes the period - in a title with no period, after a bare `NAME, CREDENTIAL`, and in a first
  element no author anchors, where nothing is dropped. An author after the dash
  (`<TYPE> - <NAME>, M.D.`, the shape of July's titles) moves in front. In the facility, the site
  or branch after the dash goes (`CMC - <SITE>`, `<CLINIC> - <TOWN>`: of the 284 such titles
  reviewers retyped, 273 lost it), but a practice's own name (`HARBOR - UCLA MEDICAL CENTER`
  closes up), a department (`- CHIROPRACTIC` reads on) or a document stays. In the document type
  nothing goes: a discipline in front reads on (`PHYSICAL THERAPY DAILY NOTE`), one after moves in
  front (`ACUPUNCTURE VISIT NOTE`), anything else follows a comma (`X-RAY OF THE CHEST, PA AND
  LATERAL`). A replay over every stored title changed 2,545 and left no spaced dash; of the 477 a
  reviewer had retyped, 255 came closer to the reviewer's own and 11 went further (a reviewer who
  kept a site). Its `without_bars()` step makes a bar between elements the period, and its
  `with_credential_closed()` step closes an author's credential that runs into the next element
  (`<NAME>, LAC THERAPY NOTES` reads `<NAME>, L.AC. THERAPY NOTES`), in the spelling reviewers
  type (M.D. 1,442 against MD 23 on the live box); PA-C, FNP-C and the like keep their spelling
  and only get the period. Both came from the audit's corrected titles (the senior reviewer,
  2026-12-16, on our model; on the live box 3 titles with a bar and 90 run-ons, 87 of them
  the audit's). Its `with_credentials_spelled()` step then writes the author's own credential
  the house way whether or not it already closes - `PT.` reads `P.T.`, `NP.` reads `N.P.` - on
  the senior reviewer's instruction of 2026-12-29, after his 22-24 December logs reported one
  therapist given `P.T.` on two notes and `D.P.T.` on the rest: "I think it looks better to be
  consistent, either with periods or without. It can be a hassle to change it every time
  manually, so we usually don't bother, but I say we keep the periods." That last clause settles
  a measurement that had refused this once: a replay moves 1,000 titles, and of the 198 a
  reviewer had retyped it reads 58 closer to theirs and 140 further. The 140 are not a
  preference. In the titles reviewers TYPE the house spelling wins 3,161 to 232 - `M.D.` 1,674
  against 24, `P.T.` 294 against 56, `L.AC.` 232 against 42 - and every one of the fifteen goes
  the same way; what they do not do is retype a credential the model wrote plain. Only the
  author's own credential and only those fifteen: one reviewers write plain (`PA-C`, `FNP-C`,
  `OTD`) keeps its spelling, a run-on is left to `with_credential_closed()`, which owns the
  question of whether what follows is an element at all, and a second credential after the first
  (`MD QME`, `OTD OTR/L`) is left alone. Its `without_colons()` step makes a colon between
  elements the period and its
  `with_credential_ended()` step makes the comma after an author's credential its period in a
  line written all in commas (`<NAME>, ATTORNEY, <FIRM>: <TYPE>` reads `<NAME>, ATTORNEY.
  <FIRM>. <TYPE>`); its `without_places()` step drops a city that stands on its own - as an
  element, after a facility's dash, as an office (`SIMI VALLEY OFFICE`) or in front of the
  document type (`ENCINO PRIMARY TREATING ...`) - from the list in `title_places.py`, and keeps
  Its `without_qualifications()` step drops a board certification or an academy wherever it
  sits (`CERTIFIED DIPLOMATE AMERICAN BOARD OF ORTHOPEDIC SURGERY`), an element that names a
  surgical specialty and nothing else (`ORTHOPEDIC SURGERY, SPINE SURGERY`), and a role rather
  than a licence after the author's name (`<NAME>, EMPLOYEE`) - the senior reviewer's error log,
  2026-12-17: "Board certifications and specialty descriptions are not credentials or
  facilities". Scored against the 4,640 titles a reviewer has retyped, the board rule changed
  113 titles, 43 closer to the reviewer's own and 8 further; the specialty rule 55, 16 closer
  and 5 further; the role rule 39, 13 closer and 3 further. A facility that carries a word of
  its own (`ARROWHEAD ORTHOPAEDICS`), a department (`PHYSICAL MEDICINE AND REHABILITATION`) and
  a second credential (`FAAOS`, `D.P.T.`, `QME` - reviewers keep them, DPT 67 times against
  single figures dropped) are all left alone, and so is the same log's fourth point, the author
  named twice: on its own it moved 5 retyped titles closer and 8 further. Its
  `without_agencies()` step drops a facility element that is nothing but the agency printing
  the form - California prints `STATE OF CALIFORNIA DIVISION OF WORKERS' COMPENSATION` across
  the top of every DWC form, so the letterhead the title call is sent to is the state's rather
  than the clinic's. A reviewer, 2026-12-24: "The agency name printed on a state form is not
  the facility". A document the agency itself ISSUES or RECEIVES keeps it (an Application for
  Adjudication, a Declaration of Readiness, a Request for Authorization, an award or an order):
  there the agency is who the document is for, and without that exception the rule moved
  category 7 and 10 titles the wrong way nine times. A facility that merely reads like the
  agency (`CALIFORNIA ORTHOPEDIC CLINIC`, `STATE STREET MEDICAL GROUP`) is kept, because the
  element has to be nothing but the agency. Over the live box's 27,681 stored titles 59 change,
  45 of them category 1, and of the 12 a reviewer had retyped all 12 read closer to what they
  typed and none further. An INSURER was measured beside it and deliberately NOT dropped: 76
  titles name one and the 12 a reviewer retyped kept it every time, because on the utilization
  reviews and authorizations where they appear the insurer is who issued the document.
  one inside a facility's name (`ENCINO ORTHOPEDIC INSTITUTE`). The senior reviewer's error log,
  2026-12-17: "periods separate the author, the provider and the title, not commas or colons",
  and "Never include city names in the title unless they are part of a full facility name". A
  replay over every stored title changed 633; on the 244 a reviewer had retyped, the mean
  similarity to the reviewer's own title rose 0.803 to 0.827. A line with one comma after the
  credential (`<NAME>, M.D., <FACILITY>. <TYPE>`) keeps it: reviewers kept that shape more often
  than not. Its `without_address()` step drops pieces of the
  title that are unmistakably an address (street, suite, city before a state or ZIP, `CA` after a
  city, a phone number) and keeps everything else byte for byte. Since 2026-12-09 it also takes a
  street with its city after it in the same piece (`4240 <STREET> AVENUE <CITY>`), a street a
  direction's own period had cut in two (`1234 E. <STREET> DR.`), a state and ZIP running into
  the next element (`CA 92501 TREATMENT NOTE`, cut there and the rest kept), a street printed
  without its suffix when a city and state follow it, a suite with its city, and a ZIP misread
  by a digit after a street; the piece after a cut keeps the stronger separator, so the author's
  element still ends with its period. A street's own name may read like a facility (`MEDICAL
  CENTER DRIVE`); a piece after it that names an organisation or a document stays, and so does a
  facility whose name opens on a number. A suite is `SUITE`, `STE`, `UNIT`
  or `#` followed by a number or a single letter (`STE 510`, `SUITE A`, `STE. 100`); a word after
  them is not one, so `STEVEN DOE`, `UNITED HEALTH` and `STE. MARIE` stay (until 2026-11-23 the
  first name of every author called Steve, Steven, Stephen or Stella was taken out as a suite, on
  both models and in titles a reviewer typed). Its `tidy_author_and_facility()` step
  turns a `SURNAME, GIVEN NAMES, CREDENTIAL` author into `GIVEN NAMES SURNAME, CREDENTIAL`. Three
  shapes of the same mistake are read: that one, `SURNAME CREDENTIAL, GIVEN` (a hospital system's
  signature), and - since 2026-12-28 - `SURNAME, GIVEN CREDENTIAL` with one comma, and the same
  opening carrying a credential in BOTH places, which is reduced to one
  (`_credential_closes_the_name()`). What makes the last two safe to turn round is the credential:
  nobody writes `<GIVEN>, <SURNAME> M.D.`, so a comma in front of a name a credential closes is the
  surname-first comma. Without one the title is left alone, because `SMITH, JOHN` is also how a
  records list writes a name. A replay over every stored title changed 46; of the 11 a reviewer had
  retyped, all 11 came closer to the reviewer's own and none went further. It also cuts a
  listed health system (`_HEALTH_SYSTEMS`, today Kaiser Permanente and Concentra) down to its name,
  dropping the branch, department or place after it, and drops a facility that is only the author's
  own name with credential and corporate words (`_without_own_practice()`, as in
  `JOHN SMITH, M.D. JOHN SMITH MD, INC.`). Its `tidy_report_type()` step gives a document type that
  names the PR-2 form its printed name, `PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)`.
  All are deliberately narrow: an author without a credential, a second credential or degree in the
  middle slot, text after the system's name that names a document, a named practice, another
  person's corporation, and a facility followed by anything but its corporate words and the
  document type are all left as they are.
- A category-7 title (workers' compensation legal forms) then loses the state agency header
  (`without_wc_agency()`, through `category_title()`), keeping the Appeals Board when the header
  names it - except in an Application for Adjudication of Claim, where the Board goes too. Applied
  to the generated and the audited title of category 7 only, and again on the Summaries tab and in
  the export for a title stored before the rule; other categories keep the agency.
- A category-9 title (a deposition) becomes `DEPOSITION OF <NAME>` (`deposition_title()`, through
  `category_title()`): the name after the last `DEPOSITION OF`, `DEPO OF` or `TRANSCRIPT OF` pair,
  up to where it ends - a comma not followed by a credential or suffix, a period after a whole word,
  a number, a bracket, or a word such as `VOLUME`, `TAKEN` or a month - so the reporter, the agency
  and a date go and `, M.D.` or `JR.` stay. A volume named anywhere in the title is written
  `, VOLUME <roman numeral>`; when the title names none, a II or later stated on the transcript's
  first two pages is added where the summary is written (`cover_volume()`, `_row_title()`), for the
  generated and the audited title alike. The cover is read from the whole transcript before its
  text is cut to the testimony (`_RowSource.volume`): the cover is no testimony, and between
  2026-12-16 and 2026-12-17 a cover's volume was read from the testimony and lost. A numeral the
  scan misread as strokes (`VOLUME TI`, `VOLUME IL`, `VOLUME ITI`: 7 of 66 covers stating a
  volume on the live box) is read as II or III; `11` is eleven, and none is written. A cover's
  `VOLUME I` is added only by the record-level
  pass, where the record holds a later volume of the same deponent (`first_volumes()`, part of
  `consistent_titles()`): 21 of the 26 transcripts stamped `VOLUME I` on the live box were the only
  volume in their record. A title naming no deponent is left as it is. Measured on the live box
  (2026-11-13): the title this gives equals the reviewer's own on 49 of the 64 deposition titles a
  reviewer retyped (the model's own title, 3).

The stored title is decorated: `[ManualCheck] ` in front when the row flag is `x`,
` [Diagnostic Study]` after it for category 3, and ` (Pages S-E)` at the end. Exports strip all
three (`presentable_title()`).

### Audit

`backend/app/services/summary_verify.py` `verify_summary()` makes one structured call that checks the
title and body for faithfulness to the source and for six house rules (`_HOUSE_RULES`):

| Rule | Issue type | May delete content? |
| --- | --- | --- |
| 1 Height and weight removed (other vitals and a BMI diagnosis kept) | `vitals` | yes |
| 2 Pain: frequency, rating, location only | `pain_descriptor` | yes |
| 3 Capitalisation: re-case only; bold headings are required structure | `capitalization` | no (correction only) |
| 4 Range of motion carries a direction; reference ranges permitted | `range_of_motion` | no (correction only) |
| 5 Duplicate sentence removed, except Findings plus Impression | `duplicate_finding` | yes |
| 6 Previous visits removed (only when a document date is given) | `prior_visit` | yes |

Faithfulness issues are `unsupported`, `contradiction`, `date` and `laterality`. The reply schema is
`{fixed_text, fixed_title, issues: [{type, detail}]}`. The call sends the SOURCE, the document's
date (categories 1 and 2 only, for rule 6), the visit's date when the body is one visit of a page
that records several - with the study's name beside it for one study of a page that reports
several (see [A page of several visits](#a-page-of-several-visits)) - the TITLE and the SUMMARY.

The audit reads only the OCR text, which prints every choice on a form whether or not it was
marked, so it cannot tell a ticked box from an empty one. With `SUMMARY_FORM_MARKS` on it is sent
`VERIFY_PROMPT_FORM_CHOICES` (`audit_prompt()`), which tells it to leave a form's choices as the
summary has them: never add one from the printed list, and never remove one as unsupported only
because the text cannot show its mark. With the setting off it is sent `VERIFY_PROMPT`.

On our model (`summarize` on vLLM) the same reply is asked for as `{issues, corrected_title,
corrected_summary}` (`_reply_shape()`, switch `VLLM_AUDIT_ISSUES_FIRST`, on by default) and mapped
back to `fixed_text` and `fixed_title` before anything reads it. vLLM's grammar writes an object's
fields in the order the schema lists them, so the shared schema made the model open with
`fixed_text`, a name the prompt never explains, before it had listed an issue or had a field for
the title. It wrote the title there on 176 of about 300 audits on 2026-10-01, and each was
rejected by the title guard below (#348). Gemini orders its fields alphabetically, which is the
shared order, and gets the shared schema whatever the switch says.

Our model's audit also writes far longer issue lists than Gemini's. Over 1,400 completed audits
(2026-10-19) its issue details reached 22,204 characters (Gemini's maximum: 625) and its lists 80
issues (Gemini's: 41), all rendered on the reviewer's Summaries card. On our model the issues are
therefore stored through `readable_issues()`: at most 30, each detail cut at a word near 600
characters and marked `...`. Every guard reads the full list first, so an issue type named only
past the cap still counts. Switch `VLLM_AUDIT_BOUNDS` (off by default) writes the same two limits
into the reply's grammar, so a runaway stops at the bound instead of spending the token cap; every
audit failure in the saved worker log had used exactly the 8,192-token cap on a row of one to five
pages. Compiling that grammar against Qwen's tokenizer takes about 23 seconds once per vLLM start.

The audit is text-only, while the title call reads the first and last page images, so a name in a
logo can be right in the title and broken letters in the source. `VERIFY_PROMPT` forbids writing
such letters into the title: a name it writes must read as a name or as real words, and where the
source gives the name only as garbled letters the title's name stays. The rule is deliberately no
wider than that. Where the audit re-spelled a title's facility or author and a reviewer later
retyped the title, they kept the audit's spelling about as often as the original's (comment above
`VERIFY_PROMPT`).

The audit is fail-safe. `ok` is true only when the reply parsed; an empty body, a truncated reply
(checked before parsing) or any exception returns the originals with no issues and `ok` false. A
reviewer's Stop (`JobCancelled`) is re-raised, not swallowed.

With `SUMMARY_AUDIT_PAGE_RECHECK` on (on by default, both models), an audit that names an
`unsupported` or `contradiction` issue and whose rewrite keeps less than half of the draft is
asked once more, the same question with the row's page images attached (the body's own,
`page_image_parts`), and that second answer goes through the guards below in place of the first
(`summarize_engine._audit_against_the_pages()`). The message then opens with `PAGE_IMAGES_NOTE`:
what the pages show is supported even where the OCR text lacks it; the system prompt, and with it
the audit fingerprint, is unchanged. The senior reviewer reported the case it is for (2026-11-16):
a Request for Authorization whose draft named four diagnoses, physical therapy and a functional
capacity evaluation shipped with one diagnosis. Read-only on the live box, the OCR text of that
form held the table's printed headings and almost none of its typed cells, and the audit had cut
200 characters to 32. Over summaries since 2026-10-01 an audit cut more than half of 194 of
14,808 (21 of 673 Requests for Authorization), nearly always removing words the OCR text does not
carry, which the text alone cannot tell from an invention. A second look that fails (no PDF, a
render error, an audit that does not complete) leaves the first answer; a reviewer's Stop
propagates.

Under the same setting a Request for Authorization (category 10) is audited WITH its page images
from the first look (`summarize_engine._audit_from_the_pages()`), not only after a big cut. It is
a form: its diagnoses and requested services sit in table cells the OCR text loses, and the answer
at its foot is a marked check box (`_C_RFA_RESPONSE`) that the text cannot show at all, so a
text-only audit could neither confirm the box the summary names nor catch a misread one. The forms
are short, so the images cost little. Pages that cannot be rendered, or an audit with them that
does not complete, leave the text-only audit, as before.

The document date is passed only for categories 1 and 2, the same gate generation uses. Rule 6
switches itself on whenever a date is present, so passing it for every category armed the rule on
documents whose substance is earlier events (an evaluation's injury history, a deposition's
testimony), and its rewrites were accepted (comment in `_verified_outputs()`).

#### Guards on the audit's rewrite

A rewrite is a whole new body from one model call, so `_verified_outputs()` checks it before
accepting it:

```mermaid
flowchart TD
    A[Audit result] --> B{ok?}
    B -- no --> W[Warning logged, body ships unaudited<br/>verified = false]
    B -- yes --> C{Any issues?}
    C -- no --> V[verified = true, no rewrite stored]
    C -- yes --> D{Rewrite only restates the title?}
    D -- yes --> R[Keep raw body]
    D -- no --> P{One visit of a split page,<br/>rewrite a copy of another visit?}
    P -- yes --> R
    P -- no --> K{Our model, VLLM_AUDIT_KEEPS_CONTENT on,<br/>unsupported or contradiction named,<br/>deleted numbers mostly on the pages?}
    K -- yes --> R
    K -- no --> E{Drops required bold headings?}
    E -- yes --> R
    E -- no --> L{Rewrite in lower case<br/>where the draft was not?}
    L -- yes --> R
    L -- no --> F{Deposition and fewer paragraphs<br/>or page-range openers?}
    F -- yes --> R
    F -- no --> G[verified_text = DOI prefix + house style of rewrite]
    R --> T[Store issues, correct title independently]
    G --> T
```

- `_restates_the_title()` rejects a rewrite whose content words are all already in the title. A
  subset test needs no threshold and cannot reject a real correction.
- `_lost_its_capitals()` rejects a rewrite that reads in lower case (four in five of its
  sentences start lower; its bold labels are not read) where the
  draft did not. The senior reviewer's error log, 2026-12-17, on our model: a deposition's
  whole summary "in lower case, including names, places and the start of each sentence".
  Measured on the live box (Gemini) the same day: the audit wrote 84 of 10,676 rewrites in
  lower case, against 2 of 18,196 drafts, and reviewers had shipped 15 of the 84 as they came.
  A body under three sentences or 200 letters is not judged.
- `_became_another_visit()` applies only to one visit of a page split into several (see
  [A page of several visits](#a-page-of-several-visits)). It rejects a rewrite that is at least 0.9
  alike to ANOTHER visit's body (character similarity over the first 1,500 characters, the
  duplicate check's measure), more alike to it than to its own draft, and more alike to it than
  its own draft ever was: the audit moved this visit toward that one, so the rewrite is the other
  visit, not a correction of this one. It does not depend on the audit following its visit
  instruction. The last test is for a therapy sheet, whose visits are near-identical by nature: a
  real correction moves away from both drafts and is kept. Replayed on the live box's 89 audited
  visits of split rows (2026-10-30), it rejects the 12 that shipped another visit's text and one
  exact copy of a neighbour, and keeps a correction that ended a hair nearer its neighbour.
- `_would_delete_content_on_our_model()` applies only when `summarize` runs on vLLM and
  `VLLM_AUDIT_KEEPS_CONTENT` is on (off by default). When the issues include `unsupported` or
  `contradiction`, the two the audit answers by deleting content, it compares the numbers the
  rewrite deletes with the source text: deleted numbers at least as often on the pages as not, or
  none deleted, and the draft ships. So our model's audit may still fix house style, a date or a
  left/right flip, and may still cut what no page carries, but not remove what the pages support.
  Measured on two sets of stored base-model summaries of the six records with human summaries
  (comment on the setting in `config.py`): higher word and number recall against the human
  summaries than shipping every rewrite, with no more numbers off the pages. The number check is
  what stops a runaway draft (a looping list of numbers no page carries) from shipping. Gemini
  never takes this branch.
- With `VLLM_AUDIT_IMAGE_CHECK` also on (off by default), a deleted number the OCR text lacks is
  not yet counted against the draft: when the text alone would let the rewrite win, the audit model
  is shown the row's page images (the body's own, `page_image_parts`) and asked, true or false per
  value, whether each of those numbers is written there (`_numbers_on_the_page()`); each one it
  sees counts as on the pages. Every number is listed beside a made-up near miss of it (its last
  digit moved by one, `_near_miss()`), and a reply that says a near miss is written confirms
  nothing. The audit reads the OCR text only, and OCR misses handwriting, so on a hand-filled form
  a number the body read correctly looks unsupported. Measured 2026-10-28 on 253 stored rewrites of
  two sets of large records with hand-filled pages: true for 74% of the deleted numbers on
  hand-filled rows and 81% on typed ones, against 7% and 2% of the near misses. Asked as a plain
  list of the deleted numbers, the same model had also said yes to 23-32% of made-up numbers. A
  failed check confirms nothing, so the text-only rule decides. One extra call, only for rows whose
  audit deletes numbers the OCR does not carry.
- `_drops_required_headings()` compares counts of bold spans, never their text, because renaming a
  heading is allowed. If every issue is correction-only (`capitalization`, `range_of_motion`), any
  lost heading rejects the rewrite. Otherwise a body with at least three headings that loses more
  than half is rejected, unless `unsupported` is among the issues: a fabrication fix is never
  blocked, because shipping invented content is the worse failure.
- `_drops_deposition_structure()` rejects fewer paragraphs or fewer `On pages N to M` openers.

When a guard fires the raw body ships and the issues are still stored, so the reviewer sees what
was flagged. The title correction is applied independently, through `_usable_title()` again, and is
stored in `verified_title` only when it differs.

A title correction that breaks the title is not applied (`audit_title_breaks()`): one that drops
the document type the title named, adds OCR garble (a digit inside letters, a `;` or a `_`), or
brings in the record's patient's surname. The audit reads OCR text only, where a header block or
a logo is broken letters. Two reviewer reports of 2026-12-11, both on summaries whose body
rewrite had been refused: a title left as only `<NAME>, MD`, and a CT title holding the
patient's name and garble. Measured on the live box over the 4,106 titles the audit corrected:
78 did one of the three, and where a reviewer retyped such a title, theirs was closer to the
original 19 times and to the correction 5 times. The patient's name is judged where the record
is known: a stored correction that `audit_title_breaks()` refuses shows the model's own title on
the Summaries tab, in the Word letter and linked PDF and on the cover page
(`documents._shown_title()`), without a re-run.

The model's own title is held to two of the same in `_usable_title()`: a garbled one falls back
to the row title, as an over-long one does, and one that is only an author (`NAME, CREDENTIAL`
with nothing after it) takes the row title as its document type when the row title names one.
A title the model wrote that way and stored before this change keeps it until a Re-draft.

What is displayed and exported is `edited` over `verified` over raw, for body and title separately
(`backend/app/models.py` `Summary.effective_text()`, `Summary.effective_title()`; the title through
`documents._shown_title()`, which skips a correction `audit_title_breaks()` refuses). The listing
derives three review flags from the stored columns: `verifyChanged` (a rewrite was applied),
`verifyKeptRaw` (issues found, rewrite rejected) and `verifyFailed` (an audit was requested and did
not complete). With `verifyChanged` it also sends `originalText`, the model's own body, so the
Summaries tab can open the editor with it ("Use original"); nothing is saved until the reviewer
saves.

When a summarize run ends, every summary of the record also gets what the pages behind it say
(`backend/app/services/summary_checks.py`, stored in `page_checks`, sent as `pageChecks`):
`hard_to_read` when at least half its pages did not read as text (not read, almost no letters,
or fewer than half the words look like words), and `pages_missing` when every page prints a
"k of n" page label, the numbers skip or stop short, and the missing pages are on no page of the
record. A third reason reads the record's other summaries: `like_flagged` when a summary has no
manual check but at least two thirds of its author's summaries in the same category (three or
more; the author is the title's `NAME, CREDENTIAL` element) have one. The manual check is the
segmentation model's reading of each row's pages, so one author's hand-written chart notes get it
unevenly; the senior reviewer's error log of 2026-12-17 found such notes unmarked beside their
author's marked ones. With the manual check they are the reasons of the Summaries tab's "Needs a
look" flag (the senior reviewer, 2026-12-09). Measured on the live box: about 1% of ticked rows are
hard to read and about 1% have pages missing; `like_flagged` adds the reason to 479 of 26,293
stored summaries (213 of 1,056 records). None of the three could be checked against what reviewers
did, so all only ask for a look.

## House style on the body

`_house_body()` runs three deterministic passes from `backend/app/services/house_style.py`, on the
raw body before the audit (so the audit reads what a reader will see) and on any accepted rewrite:

- `sentence_case_caps_runs()`: runs of two or more capitalised words become sentence case, or title
  case when the run contains an organisation word (`_PROPER_NOUN_MARKERS`) or ends in a comma and a
  state code ("San Diego, CA"); a lone capitalised word of four or more letters becomes title case.
  An acronym keeps its capitals wherever it stands: an allowlisted one (`_ACRONYMS`), a state code
  (`_STATE_CODES`), or any token carrying a digit ("L4-L5", "COVID-19") or no vowel ("PTSD", "LLC"),
  except titles and units such as "Dr." and "mg" (`_SHORT_WORDS`). A compound qualifies when each
  side does, counting a single letter ("U/L", "PT/INR"); a slash or ampersand compound answers for
  the whole token, so "MG/DL" still recases, while a hyphenated one can only add, which is what
  keeps a cranial nerve range ("CN II-XII") and leaves "ST-T" to the no-vowel test. It is never
  applied to a title, which is ALL CAPS by design.
- `title_case_labels()`: every point label - a bold span marked as one by its colon, `**X**:` or
  `**X:**` - in title case: each word written in lower case gets a capital, except the joining
  words ("of", "and", "the" ...) inside it, so `**History of present illness**:` becomes
  `**History of Present Illness**:`. A word that already carries a capital (MRI, HPI, McMurray), the
  second half of a hyphenated word (`Follow-up`) and a unit after a number (`5 mm`) are left as
  they are; a bold span without a colon is content and is not touched. It runs after
  `sentence_case_caps_runs()`, which would otherwise leave a label the model copied in capitals as
  `Subjective complaints`. The senior reviewer asked for it on 2026-11-10 ("the sections (Subjective
  Complaints, Physical Exam, Diagnoses, etc), were not being capitalized"); measured on the live box
  the next day, 42% of labelled summaries carried a label in sentence case. The generation rule
  (`_F_SENTENCE_CASE`) asks for a point heading in title case too; it used to ask for sentence case.
- `one_paragraph()`: joins lines into one paragraph, drops list markers, and removes a label that
  introduces nothing: one followed only by another label or the end, carrying no digit, and not
  in front of a result heading (Findings, Impression, Conclusion, Interpretation, Results). So
  `**Objective Findings**:` straight into `**Range of Motion**:` goes, while a study heading such as
  `**MRI of the lumbar spine (05/15/2025):**` in a multi-study summary stays (#407). Skipped for
  depositions.

Both exist because the prompt rule alone missed: 22% of stored summaries still carried a run of
capitals after the prompt and the audit had both had a go, and 83 delivered summaries in 30 days
carried line breaks. The export applies `title_case_labels()` and `one_paragraph()` again to
unedited machine text so older stored summaries need no re-run.

## Date of injury prefix

- **Read once, at the end of segmentation.** `backend/app/services/summary_doi.py`
  `extract_injury_date()` reads each sub-document in isolation (its first 10 pages, from the page
  image rather than OCR) so a date cannot be copied from a neighbouring document, and the value is
  stored on the row. See [Segmentation](segmentation.md).
- **The row is the source of truth.** `summarize_row` never re-reads it; it uses
  `row["injury_date"]`, so a reviewer's correction on the review page reaches the summary.
- **Prefix.** `_doi_lead()` writes `**DOI**: <value>. ` with exactly one trailing space, or nothing
  for `-`. It is applied to both the raw and the audited body and never to a notice-only entry.
- **Value grammar** (`summary_doi.py` `_clean()`): `MM/DD/YY`; a cumulative-trauma period
  `CT MM/DD/YY-MM/DD/YY`; several items joined with ` & `; `-` for none.
- **Export restores it.** The Summaries tab moves the prefix into a chip, so a reviewer-edited body
  usually has none; the export re-prepends `doi_prefix(summary.text)` when the edited body carries no
  `**DOI**` (`backend/app/api/documents.py` `_export_title_and_text()`). `doi_prefix()` also reads the
  pre-2026-07-29 form `**DOI**:<dates>,`.

## Depositions

Category 9 differs at every step:

- **Format.** Groups of ten consecutive transcript pages, one paragraph per group, each opening
  with its page range (`_F_DEPOSITION`, and the category 9 prompt in `prompts.py`). The measured
  human convention is one page per paragraph. Groups of three were the owner's instruction
  (2026-08-06), made with that measurement in hand; groups of ten are the senior reviewer's
  instruction (2026-09-25) after reading delivered depositions. The comment above `_F_DEPOSITION`
  records both, so nobody "fixes" the size back to either convention.
- **Page numbers.** `backend/app/services/deposition_pages.py` `transcript_page_offset()` makes one
  `deposition`-stage model call over the first six pages to find the transcript's own printed page
  numbers (at least two pages must agree on one offset). The OCR markers are then labelled in
  transcript numbering and the model is told to cite them. A page that comes before the transcript's
  page 1 (a cover or caption page) has no printed number, so `ocr.page_marker()` marks it as front
  matter instead of labelling it `Page 0:` (#259). If no offset can be established the model
  is told to cite no page numbers. A truncated reply raises `TranscriptPagesUnreadableError`, which
  the worker treats as a permanent failure for that row.
- **Condensed transcripts.** Some depositions are printed four transcript pages to a sheet, in a 2x2
  grid read down the left column, then down the right, each quarter labelled "Page N". The offset
  read cannot handle that (it expects one printed number per scanned page), and a whole-sheet OCR
  returns the four pages out of order with no boundaries. `ocr.has_condensed_sheets()` looks for the
  grid on the row's first six pages, with no model call; when it finds one the offset read is
  skipped and `ocr.extract_condensed_transcript()` cuts each sheet on its grid lines and OCRs each
  quarter on its own. Each transcript page gets its own `Page N:` marker with the number printed on
  it (at least two quarters must agree on a sheet's numbering). A sheet without the grid, such as a
  cover or an exhibit, gets a marker with no number. `_deposition_pages_block()` then tells the model
  the markers are printed page numbers and to group by markers, not by page images. Reviewer report
  2026-10-08: a condensed deposition (11 sheets, 40 transcript pages) failed to summarize three
  times because the offset read was truncated every time.
- **Testimony only.** The marked text is cut to the transcript's testimony
  (`backend/app/services/testimony.py` `testimony_span()`): from its first page of questions and
  answers to its last, the pages between kept whole. A page is testimony when four or more of its
  lines start with `Q` or `A` after the line number, and a transcript needs five such pages close
  together - the definition the billing sheet's deposition page count uses. So the cover,
  appearances and index before the testimony, and the reporter's certificate, errata and signature
  pages, a cover letter and exhibits after it, are never sent, and the body's page images start at
  the first page of testimony too. A notice names only an unreadable page inside the span; the row
  still reports every one. A row with less testimony than that is sent whole. The senior reviewer,
  2026-12-15, after merging a deposition with its closing paperwork: its summary ended on "the
  reporter's certificate, a cover letter for transcript review, and a blank errata sheet" - "Could we
  ensure it only includes the actual deposition in the summary". On the live box 50 of the 224
  deposition summaries held a paragraph about nothing but such pages; the cut applies to 200 of
  them and leaves no page of questions and answers outside it. A condensed transcript is cut in
  transcript pages, its images and notices left as the row's.
- **No stored text, no one-paragraph pass, no export flattening.**
- **Audit guard** on paragraph and page-range counts, and the coverage warning described above.

## A page of several visits

A page can record several separate visits under one heading, each with its own date: a sheet of
daily therapy or acupuncture notes, for example. Identification keeps the page one row (a row is
whole pages, and two rows may not share a page), so it is split here, when the summaries are written.
The reviewers asked for each visit to be its own entry in the report (2026-10-15).

- **Which categories.** `_VISIT_LOG_CATEGORIES` in `summarize_engine.py`: 5 (therapy, chiropractic,
  acupuncture), where the case came up, and 3 (diagnostic studies), where the reviewers said it could.
  Only these are given the instruction, and only these have their body split; `writes_visits()` is
  the one predicate both read. An unknown category id does not get it (it is a format the code acts
  on, not a content rule).
- **The instruction.** `_F_SEPARATE_VISITS`, in the format section of the preamble: when the pages
  record several visits, begin each with a line `VISIT: MM/DD/YYYY` and write that visit's summary
  under it. A date the document only mentions (the injury, an earlier visit, a next appointment, a
  fax date) is not a visit, and a page of one visit gets no mark at all.
- **Which date.** A visit's date is the date of the visit, the day the encounter took place - not
  the date the sheet was signed, printed, faxed or received; on a hand-filled sheet that lists
  several dates, it is the date of the visit that sheet records (the reviewers, 2026-10-28: "It
  would be the date of the visit"). This instruction is the only place the summary call chooses an
  entry's date. A row of one visit keeps the date identification gave it (`d`, see
  [Segmentation](segmentation.md)); that prompt already asks for the visit or encounter date and
  excludes fax, print, re-send and injury dates, but does not name signature or received dates or
  multi-date hand-filled sheets. It is left unchanged because a segmentation prompt change needs a
  measurement first: the same call draws the boundaries, and a missed document is never summarized.
- **The split.** `split_visits()` cuts the body at the marks, before the one-paragraph pass (which
  would join the lines). Two marks naming one date are one visit; text before the first mark joins
  the first visit; a mark with no text is not a visit. Fewer than two visits left means no split, and
  `strip_visit_lines()` removes any stray mark. Visits are sorted by date. A mark without a year takes
  the year nearest the row's own date; a date that is no calendar date is kept as written and shows
  as Undated.
- **One summary per visit.** Each visit gets its own date, its own body (with the row's date of
  injury prefix and any unreadable-page notice) and its own audit call. The audit reads the whole
  page, so it is told it checks one visit of several: the visit's date goes in as
  `THIS SUMMARY'S VISIT` (`verify_summary()`'s `visit_date`), and the prompt says what the page
  records under any other date belongs to another summary - never added, never put in place of this
  visit's content. Told nothing, it read a one-line X-ray summary beside a page of seven studies as
  incomplete: on the live box (2026-10-30) it rewrote six visits of one page into the seventh, so
  six dates shipped the same MRI. Over every split row there (40 rows, 123 visits), 12 visits in 5
  records shipped another visit's text, 9 of them diagnostics. A rewrite that still copies another
  visit is rejected (`_became_another_visit()`, in
  [Guards on the audit's rewrite](#guards-on-the-audits-rewrite)). The title is the page's one
  title; its audit correction is taken from the first visit's audit for every visit (a study of a
  page of studies has a title of its own - see
  [Several studies on one page](#several-studies-on-one-page)).
  `summarize_row` returns the first visit at the top level and all of them under `visits`; every
  caller that stores or delivers summaries reads them through `visit_outputs()`.
- **Stored.** The worker writes one `summaries` row per visit, numbered by `Summary.part` (0 = first,
  and every single-visit row). `Summary.idx` stays the delivered order, by row then visit
  (`tasks.py` `_Placement`): a row of one visit keeps its row's position, so a record without a split
  page is numbered as before.
- **Delivered.** Each visit is its own entry in the Word letter, the linked PDF (both link to the
  page) and the Summaries tab, sorted by date with everything else. The bundle Word report lists each
  visit too. The diagnostics cover page lists the page once, as one document, with the first visit's
  date - or once per study for a page of studies, each under its own title (below). Page accounting
  counts the page once: it reads rows, not summaries.
- **Re-draft** rewrites every visit of the row, and can find more or fewer visits than before
  (`documents.py` `_redraft_row()`); the Summaries tab re-reads its list afterwards.
- **Re-draft against a running summarize.** The route checks for a job before its model call and
  again after it (`_redraft_still_applies()`), under the document's row lock: a run that started
  meanwhile, or a summary that moved or was removed, answers 409 and writes nothing. `create_job`
  writes that row when it moves a summarize or identify job's status, so no run starts between the
  re-check and the commit. The lock is held for the write only, never for the model call.

### Several studies on one page

A diagnostic report can hold several studies taken the same day: X-rays of three body parts, each
with its own findings and impression. Split by date, they stayed one summary. The senior reviewer
asked (2026-12-04) for each to be its own summary "even if they are on the same date". So a
diagnostic study (category 3, `_STUDY_CATEGORIES`, `writes_studies()`) is split per STUDY:

- **The instruction.** `_F_SEPARATE_STUDIES` replaces the visit instruction for category 3: when the
  pages report several studies, each its own examination with its own findings or impression, begin
  each with a line `STUDY: MM/DD/YYYY | NAME OF THE STUDY` - the name in the title's study form,
  `X-RAY OF THE RIGHT SHOULDER` - even when they share a date. Several views of one body part, and
  one study reported in several sections, are one study; a prior study the report compares with is
  none. A page of one study gets no mark. The study's date is the day it was performed.
- **The split.** `split_studies()` cuts at the marks wherever the date OR the name changes: three
  studies of one date are three. Two marks naming the same study on the same date are one. A mark
  that names no study - a `VISIT:` mark, as every diagnostic study wrote before - splits by date
  exactly as before. The name is what follows `|`, or a line in capitals alone; text that cannot be
  a name (lowercase, no letter, over 150 characters) stays the study's own text, never dropped.
  Studies are in date order, those of one date in the order written. `strip_study_lines()` removes
  a lone mark and its name.
- **Its own title.** A study's summary is its findings and impression alone, so three under one
  title could not be told apart. `_study_title()` keeps the page's heading - author and facility -
  and puts the study's name in place of its document type (the last element, as
  `_combined_lab_title()` does for labs), dropping any earlier element that names another study of
  the page. Each study's audit reads its own title and keeps its own correction of it.
- **Its own audit.** The study's name goes beside its date as `THIS SUMMARY'S VISIT`
  (`verify_summary()`'s `visit_study`), and the audit prompt says what the page reports for any
  other study belongs to another summary.
- **The cover page** lists each study of a page on its own line, under its own title
  (`documents.py` `_delivered_entries()`): one line would name the first study and hide the others.
- **Not changed:** therapy, chiropractic and acupuncture notes (category 5) still split by date
  only, so two marks of one date stay one visit; storage, re-draft and the export read studies as
  they read visits (`Summary.part`).

## Record-level passes at export

Some rules need the whole record, so they run over the delivered entries when the Word letter and
the linked PDF are built (`documents.py` `_record_pass()`), not on the stored rows. The title passes
are one function, `summarize_engine.consistent_titles()`, which a bundle and the Summaries tab
(`documents.py` `_tab_titles()`, over the summaries an export ships) run too, so the tab names a
provider, a clinic and a PR-2 the way the letter will:

- **One spelling per provider.** `consistent_authors()` joins only spellings that can only be one
  person: same surname, suffix and credential; identical first names; an initial only when exactly
  one first name fits; different middle initials kept apart. A reviewer-edited title is never
  rewritten and its spelling wins its group.
- **One spelling per facility for each provider.** `consistent_facilities()` runs after the author
  pass and groups by author. It joins a facility spelling to the one more of that author's entries
  carry (or to a reviewer's) only when both have the same number of words and every differing word
  is a near spelling of the other: at least four letters, a difflib ratio of at least 0.80, and the
  same compass words. A garble that changes the word count is not joined, because by spelling alone
  it is as close to the right name as a second site of the same practice. The same reviewer lock
  applies.
- **A listed system's abbreviation.** `consistent_systems()` reads `CMC`, alone or followed by a
  site, as `CONCENTRA` (`_SYSTEM_ABBREVIATIONS`) - only in a record that names the system in full,
  because an abbreviation alone could be another place. A reviewer-typed title is kept, and counts
  as naming the system.
- **One name for a PR-2.** `consistent_report_types()` gives a category-1 document type of just
  `PROGRESS REPORT` the PR-2 name when the same author's category-1 entries in the record name the
  form; measured, 25 of 26 such titles sat on pages that print `PR-2`.
- **One document type and one facility per format.** `same_format_titles()` (the senior reviewer,
  2026-12-10: "These three reports are the exact same format, but one of them includes Concentra as
  the facility while the other two don't. Also, the titles are different") groups a record's
  category-5 notes whose first pages are one format - the labels printed in their header block
  (`title_formats.py`: at least five labels each, at least 60% of them shared) - and whose authors
  share a discipline (from the credential: D.C. chiropractic, P.T. physical therapy, L.Ac.
  acupuncture; else from the document type). In a group, a plain visit-note wording (`NOTE`,
  `VISIT NOTE`, `PROGRESS NOTE`, `REPORT`, `DAILY NOTE`, `SOAP NOTE`, `TREATMENT NOTE` ...) takes
  the group's commonest - on a tie the one written with its discipline, then the first in the
  record -, and a note naming no facility takes the group's one facility (none when the group names
  two, or when it holds a digit, an address). An evaluation, a re-evaluation or a plan of care
  keeps its own type, and for physical and occupational therapy a progress note (the periodic
  re-assessment) is never made a daily note. Run where the caller has the page text: the Summaries
  tab and the Word and PDF letters; not a bundle, which holds no category-5 notes. Replayed on the
  live box: 507 titles in 77 records change; on titles reviewers had retyped, the type moved to
  theirs 40 times and away 6, the facility 32 times and away 4. A reviewer's title is never
  rewritten; its wording wins its group and its facility counts.
- **Same-visit folding.** `fold_record_entries()` makes one entry of a visit: the category-1
  entries with the same author, credential and date string, or the category-5 entries (therapy,
  chiropractic, acupuncture) with the same author, credential and date string, together with the
  entries that JOIN that visit - wherever they sit in the record. Two kinds join: a category-10
  entry whose title names a Request for Authorization (`_RFA_TITLE`), and a work status entry (its
  title matches `_WORK_STATUS_TITLE`), whatever category it was filed under, by the same author on
  the same date. The reviewers' rules: an RFA goes with the PR-2 of its date, since the PR-2 usually
  says what the RFA says, including when the two are not on neighbouring pages (2026-10-16); "for
  visits you can always merge them if it's from the same doctor", an RFA or a work status from the
  same doctor and date joins the visit, and "Diagnostics are always separate" (2026-10-28). So:
  - a category-1 and a category-5 entry by one author on one date stay two entries (not in the
    answer, not measured); a work status by an author who has both that day joins the category-1
    visit;
  - an RFA or a work status with no visit entry by its author that day stays its own entry, and
    orders and prescriptions are not folded (category 10 on records segmented before 2026-11-05;
    the title rules have filed them 100, left out, since);
  - a diagnostic study (category 3) never folds, so the studies written from one page
    (`split_studies()`) stay separate entries even on one date, and several visits written from
    one page (`split_visits()`) carry different dates, so they stay separate entries too;
  - the entry is headed by a PR-2 when the visit has one (a title matching `PR-2` or `PROGRESS
    REPORT` that is not a work status), otherwise by the visit's longest body. Its body is that
    visit document's body plus every section of the others whose text it does not already hold, so
    an RFA or a work status only ever adds, and never leads.

  Measured on the live box (426 records, read-only, 2026-10-16): 83 of 386 delivered RFAs fold, 23
  of them from non-neighbouring pages; 78 that share a date with a category-1 entry stay apart
  because the author differs or the RFA's title names none. The category-5 and work status parts
  (2026-10-28) have not been counted on stored records.
- **Laboratory folding.** The same function makes one entry of every category-14 entry of one date,
  whoever wrote it (the reviewers, same day: "combine all the labs from the same date and have it
  come out as one summary"). It is headed by the first entry; when the entries' headings differ, its
  author and facility with `LABORATORY REPORT` as the document type (`_combined_lab_title()`), which
  is how the human-written reviews head a lab entry. Measured as above: 65 entries fold away on 46
  dates in 16 records.
- **One entry per date.** On a record the reviewer marked "One entry per date" (a Kaiser or hospital
  record, `documents.one_entry_per_date`), `fold_record_entries(..., by_date=True)` folds every
  entry of one date into one, in place of the visit fold, wherever the entries sit in the record
  (`_date_heads()`). A diagnostic study (category 3), an operative report (category 8) and a lab
  result (category 14) never join it; labs still fold by date among themselves. A discharge
  summary (category 16) joins its date like any other entry. A progress note (category 1) heads
  the date and leads the body when the date has one - one whose title is not a work status, when
  the date has such a note, since a work status filed as a progress note is still the form -
  otherwise the date's first entry. Dates are
  read with `reporting.parsed_date`. The senior reviewer, 2026-10-30: "keep everything from one
  date as one entry ... summarized as a progress note ... The exception would be for
  diagnostics"; and on 2026-11-04: "for discharge summaries, those can be merged together. I think
  the only things that should be its own entry would be Operative Reports (Category 8) and
  Diagnostics (Category 3)". The rows' own merge is the workbench action
  (`backend/app/services/date_entries.py`, HTTP API D13a).
- The rows and summaries are untouched by every fold, so the review page and the Summaries tab still
  show every document and a reviewer can still separate them.

Bundle summarize and the Summaries tab apply `consistent_titles()` but not folding.

## The resumable run

The summarize job (`tasks.py` `summarize_document()`) is resumable by design:

- **Rows** are the included review rows in order. Summaries are matched to rows by identity
  `(start, end, category)` (`_reconcile_summaries()`): a match is reused with its reviewer edits
  intact and only re-positioned; stale and duplicate summaries are deleted. A row of several
  visits keeps one summary per `part`, so a duplicate is the same row and the same part. A re-spanned or
  re-categorised row therefore gets a fresh summary.
- **Notice-only entries are retried.** A notice entry with no model and no reviewer edit is deleted
  and re-attempted on the next run (`_is_retryable_notice()`), so a transient OCR failure does not
  become permanent by having been delivered.
- **Each success is committed at once**, so a paused, cancelled or failed run keeps every finished
  row.
- **Rows run concurrently** on `PIPELINE_WORKERS` threads (5 by default).
- **Ending.** `_SummarizeRun.finish()` decides, in this order: give up (no row succeeded in this
  attempt and at least `SUMMARIZE_GIVEUP_AFTER_FAILURES` transient failures occurred) -> needs
  attention; any transient failure left or `SUMMARIZE_PAUSE_AFTER` consecutive transient failures ->
  pause and resume the same job after `SUMMARIZE_RESUME_DELAY` seconds, with no attempt ceiling;
  permanent failures or notice-only rows -> needs attention naming the rows; otherwise done. The
  give-up check must come before the pause check, or a model that refuses everything would pause and
  resume into the same refusal. Notice-only rows do not count as successes for the give-up rule.
- **"Re-summarize all from scratch"** sends `fresh`, and the route deletes every summary before
  enqueuing, discarding reviewer edits.

Job and document states are listed in [Job and document states](../reference/job-and-document-states.md).

## Provenance on each row

| Column | Meaning |
| --- | --- |
| `model` | The body model that answered (NULL on a notice-only row) |
| `title_model`, `audit_model` | The title and audit models; `audit_model` is set whenever the audit was requested |
| `backend` | The provider that served the calls, read from the provider object |
| `prompt_fingerprint` | First 12 hex characters of SHA-256 over the preamble and the category prompt, taken before per-row blocks (`backend/app/services/provenance.py` `summary_prompt_fingerprint()`) |
| `audit_fingerprint` | The same over `VERIFY_PROMPT` alone |
| `verified` | The audit ran and parsed, not merely that it was requested |
| `verify_issues` | The issue list, or NULL on a clean audit (never `[]`) |
| `manual_check` | The row flag was `x`, the body was still truncated, or the body came from the fallback model |
| `unreadable` | At least one page could not be read (with `model` NULL: nothing was summarized) |
| `embedded_review` | The body carries the embedded-review sentence |

The Job also carries a fingerprint of the whole prompt set and the build commit. Full column list:
[Data model](../reference/data-model.md).

## Decisions recorded in the code

| Decision | Reason recorded | Rejected alternative |
| --- | --- | --- |
| Temperature 0 for the body | Repeat runs identical; less fabrication (config comment on `summary_temperature`) | 0.8, which varied |
| Retry a truncated body once at a wider cap | A bigger cap moves every row and a thinking model spends extra budget on reasoning | Raising `SUMMARY_MAX_OUTPUT_TOKENS`; retrying a truncated audit was measured at 1.7x the time for a 29% yield |
| Title rejected, fallback truncated | A 620-character answer is not a title; a long segmentation title is | Truncating the model's answer |
| Notices built in code | A model describing unreadable pages invents content | A model-written notice |
| Guards compare counts | Renaming a heading is legitimate; losing one is not | Comparing heading text |
| Title-restatement test is a word subset | Needs no threshold and cannot reject a real correction | A length ratio |
| Deterministic capitalisation after generation | 22% of rows still had capital runs after prompt and audit | Louder prompt wording |
| No ICD/CPT stripper | The prompt rule already cut codes from 36% of rows to 1 in 124 | A regex that rewrites sentences |
| Height and weight only; BMI kept | BMI appears only as a numbered diagnosis in the human corpus | All vitals |
| Range-of-motion reference ranges allowed | Textbook values, not a claim about the patient | A strict no-inference rule |
| Embedded review gets a tag, not a summary | The senior reviewer asked for a tag | Including the review |
| Ten-page deposition groups | The senior reviewer's instruction (three pages before 2026-09-25, the owner's) | The measured one-page convention |

## Before you change it

- Edit a generation rule and its audit rule together, including the document-date gate
  (`summary_verify.py` comment above `_HOUSE_RULES`).
- A new category id must be added to the right set in `summarize_engine.py`, or it silently takes the
  every-block default; `test_every_catalog_category_is_registered_in_the_preamble_sets` enforces it.
  `_EMBEDDED_REVIEW_CATEGORIES` and `tasks.py` `_EMBEDDED_REVIEW_HOSTS` must agree
  (`test_the_two_embedded_review_category_sets_agree`).
- Keep the fingerprint before the per-row blocks, or identical prompts stop hashing alike.
- Keep notices and the DOI prefix out of the audit's view.
- `verified` means "ran". Keep `verify_issues` NULL on a clean audit.
- A notice-only row must have `model` NULL; the re-draft route rewrites `model` for that reason.
- Never apply `sentence_case_caps_runs()` to a title.
- `get_provider()` is correct only for the summarize stage; any other stage uses
  `provider_for_stage()`.
- `summarize_engine.py` sits at the linter's seven-parameter ceiling and its regular expressions are
  bounded to stay linear; keep both properties.

## Related pages

- [How to change a summary prompt or rule](../how-to/change-a-summary-prompt-or-rule.md)
- [How to troubleshoot a summary](../how-to/troubleshoot-a-summary.md)
- [Pipeline and jobs](pipeline-and-jobs.md)
- [Categorization](categorization.md)
- [Duplicate detection](duplicate-detection.md)
- [Exports and downloads](exports-and-downloads.md)
- [Deliverable layout](deliverable-layout.md)
- [Model calls by stage](../reference/model-calls-by-stage.md)
- [Configuration](../reference/configuration.md)

<!-- reviewed: 2026-09-30 -->
