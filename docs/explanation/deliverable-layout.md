# Deliverable layout

The documents the app produces are read by clients, not by the app's users, and the standard they
are held to is the reviewers' own reports: the human-written Medical Record Reviews and covering
memos the reviewers supplied as references. Almost every layout rule below was read off those
references or asked for by a reviewer, and the code comments record which. The second constraint is
that the Word letter and the linked PDF are the same letter in two formats that a reviewer reads
side by side, so wherever they can share a rule they do.

How each file is assembled and delivered is in [Exports and downloads](exports-and-downloads.md);
routes and filenames are in [Export formats](../reference/export-formats.md). This page covers what
the documents look like and why.

## The Word letter

Built by `backend/app/services/reporting.py` `build_mrr_document()` with python-docx. Top to bottom:

1. **Page header.** A separate first-page header carries `RE: <patient name>` and
   `DOB: <date of birth>`; every later page adds `Page <n>`, where `<n>` is a real Word `PAGE` field
   (with a cached `1` for readers that do not evaluate fields). 10 pt.
2. **Evaluation line.** The export dialog's "Evaluation type (QME / AME)" text, bold, underlined,
   centred, 12 pt.
3. **Heading.** `MEDICAL RECORD REVIEW`, bold and underlined, 12 pt. All eight reference
   deliverables write it in capitals.
4. **Opening paragraph**, justified, 12 pt (see [The opening paragraph](#the-opening-paragraph)),
   then an empty paragraph.
5. **Summary intro**, bold, 12 pt: `The following is a summary of records from <firm>:`, or
   `The following is a summary of those records:` when no firm was given, then an empty paragraph.
   A reviewer asked for both blank lines (2026-10-08). They are empty paragraphs rather than
   paragraph spacing for the same reason as the blank line after each entry below.
6. **Entries.** A borderless two-column table with fixed layout: the date label in the left column,
   and in the right column the header line, `. `, then the body, justified, then an empty paragraph
   so a blank line separates entries even after they are pasted into another document under its
   own style. Entries are sorted by date with undated entries last. 12 pt.
   When nothing in the record is ticked for summary there are no entries and no table: the
   sentence `Please be informed that the set of documents received contains no pertinent
   medical records for review.` (`NO_PERTINENT_RECORDS`) stands in their place, justified,
   then an empty paragraph, and the page accounting below reads `exactly 0 pages were remarked
   upon` and lists the documents received. The senior reviewer asked for it on 2026-12-11, so
   a record with nothing pertinent still has its review as evidence the records arrived.
7. **Page accounting**, when it applies: the exclusion sentence in bold, each excluded document type
   on its own plain line, then the duplicates sentence in bold. 12 pt.
8. **Conclusion**: `This concludes the review of submitted records.`, plain, 12 pt.

**Typeface.** Each evaluator reads their reports in their own typeface, so the whole document is set
in the one mapped to the record's doctor in `DOCTOR_FONTS` (eleven evaluators), or Times New Roman
for an unknown or absent doctor. python-docx writes only the font name and the reader's Word resolves
it, so nothing needs installing on the server. The same tuple, `DOCTORS`, feeds the review page's
doctor dropdown.

**Column widths.** The date column is 1.1 in and the body 5.4 in. When any entry's date label needs
a four-digit year, the date column widens to 1.4 in and the body narrows to 5.1 in; the pair always
sums to 6.5 in, and the table grid carries the same widths as the cells. 1.1 in holds a bold 12 pt
`MM/DD/YY` label (a diagnostic entry's date is bold) in every measurable doctor font, the widest
being Tahoma at 59.7 pt against 68.4 pt available. The wider width is derived from a ratio (a
four-digit label is at most 1.286 times a two-digit one across the measurable doctor fonts) rather
than from one font, because five of the eleven fonts could not be measured (comment above
`_DATE_COL`).

## The linked PDF

Built by `backend/app/services/linked_pdf.py` `build_linked_pdf()`: the same letter rendered as HTML
through PyMuPDF's `Story`, followed by the whole uploaded source record.

- **Page.** US Letter (612 x 792 pt); the letter's content area runs from 72 pt at the sides and
  bottom and 90 pt at the top, leaving room for the running header.
- **Running header.** Drawn onto each letter page afterwards: the same `RE:` and `DOB:` lines, plus
  `Page <n>` from page 2, 10 pt in the base-14 Times font (`tiro`). The appended source pages carry
  no header.
- **Letter.** Times New Roman 11 pt; the evaluation line and heading 12 pt, bold, underlined; the
  opening paragraph justified; the summary intro bold; a blank line after each of those two, as in
  Word (a paragraph holding a non-breaking space, because `Story` collapses an empty paragraph to
  its margin); the accounting and conclusion as in Word.
- **Entries** are hanging-indent paragraphs, not table rows: a 90 pt date span, then the header line,
  `. `, then the justified body. Story cannot split a table row across a page break; a long entry in a
  row was clipped (72 of 90 sentences kept) or vanished entirely (a 120-sentence body over 31 pages),
  while the same body as a hanging-indent paragraph keeps everything. Word keeps its real table,
  because Word splits rows across pages itself.
- **Titles are links.** Every header line is bold, underlined and link blue (`#0000EE`), and links to
  the first source page of its sub-document in the appended record.
- **No doctor typeface.** The reviewers said the PDF does not need it. The PDF is rendered by the
  app, so it would need the real font files, and five of the fonts are licensed (comment above
  `DOCTOR_FONTS`).

## The covering memo

Built by `reporting.py` `build_memo_document()`, always in Times New Roman 11 pt:

1. **Addressed block**, each line dropped when its value is empty: `TO:` the doctor's office
   (`DR. <DOCTOR IN CAPITALS>'S OFFICE`, with a typographic apostrophe), `FROM:` the reviewer's
   display name, `RE:` `Review of <patient name>`, `DATE:` today's date in UTC, written like
   `September 27, 2026`.
2. `Greetings.`
3. **Opening**: `We have received <covering-letter clause><N> pages of medical records<sender>.` It
   uses the same clause builders as the letter's opening. N is the accounting's page count, else the
   typed cover-sheet figure, else the file's page count; with none of them the count is left out.
4. **Accounting**: the exclusion sentence in bold, `records from various sources:`, the excluded
   document types one per line in plain text, and the duplicates sentence in bold.
5. `Thank you.`, `Verified by:`, the reviewer's name and the date.

Three things the reviewers' own memo carries are deliberately absent (`build_memo_document()` and
`_memo_body()` docstrings): the page count of our own report, because python-docx does not paginate
and inventing the number is worse than leaving it out; a count of previously reviewed reports,
because nothing stores what an earlier review covered; and a comparison of the cover-sheet count with
the file's count, which the reviewers asked to have removed because the gap is their own routinely
attached pages.

## The bundle cover page

Built by `backend/app/services/bundles.py` `build_cover_pdf()` when a bundle request carries a cover
heading (the Diagnostic & Operative bundle does; Depositions does not). It is its own PDF placed in
front of the combined pages.

- US Letter with 54 pt margins; Times New Roman 11 pt; the heading (for example
  `LIST OF DIAGNOSTIC AND OPERATIVE REPORTS`) 12 pt, bold, centred.
- A bordered three-column table, `Date | PROVIDER | REPORT TITLE`, one row per matched sub-document,
  oldest first (`bundles.cover_entries()`, the reviewers' request of 2026-11-10, confirmed as
  oldest first because that is the order the eData deliverables use), continuing onto
  further pages as needed. The order is the Word letter's: an undated document goes last, and
  documents of one date keep their record order. Only the list is sorted; the documents behind it
  stay in record order.
- **Column widths** are absolute points derived from shares of 15%, 45% and 40% of the usable width,
  declared on both the header cells and the body cells. Story takes column widths from the first row
  and ignores percentages; with widths on the body cells only, the columns collapsed and the header
  labels overlapped. The padding and inset constants are pinned by
  `test_the_cover_table_spans_the_content_rect`.
- **Cell values** come from the delivered summary for that sub-document when one exists (its
  effective date and presentable title), else from the review row; the `-` placeholder reads as
  empty.
- **Provider and report title** come from `split_deliverable_title()`: the last element of the header
  line is the report title and everything before it is the provider. The provider elements are
  reordered facility-first only when the first element carries a credential (the one unambiguous sign
  it is a person), and are joined with an en dash (U+2013), as in the reviewers' reference list. A
  short abbreviation such as `ST.` is kept whole rather than split at its period, and so is an
  author with a middle initial: `JANE K. ROE, M.D.` is one element (`title_elements()`). A short
  fragment joins the LAST element (the document type) only when it is a name prefix
  (`_NAME_PREFIX`: DR, ST, MT and the like), so a short facility such as `UCI` in
  `JANE SMITH, M.D. UCI. MRI OF THE KNEE` stays in the provider column (#316).

## House style

### Header lines

- ALL CAPS, in the order `AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE`, produced by the title prompt
  (see [Summarization](summarization.md#title)).
- No street, suite, city-and-state, ZIP or phone pieces (`summarize_engine.py` `without_address()`):
  none of the entry headers in the reviewers' reference deliverables carries one.
- No date (`without_dates()`) and no license number (`without_license_numbers()`): the date is a
  column of its own, and a license number is not a credential. Applied at generation, to the
  audit's title, on the Summaries tab and at export, so a stored title is delivered without them;
  a title a reviewer typed is left as typed.
- No spaced dash (`without_dashes()`): a dash standing for the period between elements becomes the
  period (`<NAME> - <LAB> - TEST RESULTS` reads `<NAME>. <LAB>. TEST RESULTS.`), an author after
  the dash moves in front, a facility's site or branch after its dash goes (`CMC - <SITE>` reads
  `CMC`), and a dash inside the document type is read as one type with nothing dropped
  (`PHYSICAL THERAPY DAILY NOTE`, `ACUPUNCTURE VISIT NOTE`, `X-RAY OF THE CHEST, PA AND LATERAL`).
  A hyphen inside a word (`X-RAY`, `PR-2`) stays. Applied in the same places as the date rule.
- No bar between elements (`without_bars()`: it becomes the period) and no credential running into
  the next element (`with_credential_closed()`: `<NAME>, LAC THERAPY NOTES` reads `<NAME>, L.AC.
  THERAPY NOTES`). Applied in the same places as the date rule.
- No colon between elements (`without_colons()`: it becomes the period; a label that opens the
  line, `RE:`, keeps it), and in a line written all in commas the comma after the author's
  credential becomes its period (`with_credential_ended()`: `<NAME>, ATTORNEY, <FIRM>: <TYPE>`
  reads `<NAME>, ATTORNEY. <FIRM>. <TYPE>`). A line with one comma there keeps it.
- No city on its own (`without_places()`, the list in `title_places.py`): a place that stands as
  an element, follows a facility after a dash, names an office (`SIMI VALLEY OFFICE`) or opens the
  document type (`ENCINO PRIMARY TREATING ...`) goes. A place inside a facility's name
  (`ENCINO ORTHOPEDIC INSTITUTE`) stays. Applied in the same places as the date rule.
- No board certification, specialty or role where the facility or the credential goes
  (`without_qualifications()`): a board or an academy (`CERTIFIED DIPLOMATE AMERICAN BOARD OF
  ORTHOPEDIC SURGERY`, `FELLOW, AMERICAN ACADEMY OF ...`) wherever it sits, an element that names
  a surgical specialty and nothing else (`ORTHOPEDIC SURGERY, SPINE SURGERY`, `ORTHOPAEDIC
  SURGEON`, `DISORDERS & SURGERY OF THE SPINE`), and a role rather than a licence after the
  author's name (`<NAME>, EMPLOYEE`, `<NAME>, PHYSICIAN`). A facility that carries a word of its
  own keeps its name (`ARROWHEAD ORTHOPAEDICS`), a department stays (`PHYSICAL MEDICINE AND
  REHABILITATION`, `FAMILY MEDICINE`), a second credential stays (`FAAOS`, `D.P.T.`, `QME`), and
  the author's own name and the document type are never dropped. Applied in the same places as the
  date rule.
- The author first-name-first: a `SURNAME, GIVEN NAMES, CREDENTIAL` opening, copied from a letterhead
  printed that way, becomes `GIVEN NAMES SURNAME, CREDENTIAL` (`tidy_author_and_facility()`).
  So does a `SURNAME CREDENTIAL, GIVEN` opening, copied from a hospital system that signs a note
  that way (`WALKER RES, OWEN` becomes `OWEN WALKER, RES`): nobody writes a credential between a
  given name and a surname, so that shape cannot be anything else. Only one given name and a
  middle initial are read there, so `WALKER PT, OCS` (a second credential) is left alone. A
  reviewer reported it on 2026-12-11; 7 titles on the live box had it.
  Any other surname-first opening - `SMITH, JOHN MD.` with no comma before the credential, or
  `SMITH, JOHN.` with none - is turned round only when another title in the same record names that
  person first name first (`first_name_first_in_record()`, the first of the `consistent_titles()`
  passes): on a title alone it cannot be told from `SMITH, D.C.`. Measured on the live box on
  2026-11-11, reviewers who retyped such a title turned the name round every time the record held
  that proof, and mostly left it as it was when it did not.
- A health system named without its site: `KAISER PERMANENTE FONTANA` becomes `KAISER PERMANENTE`,
  and `CONCENTRA OCCUPATIONAL MEDICAL CENTER` or `CONCENTRA MEDICAL CENTER-<TOWN>` becomes
  `CONCENTRA` (`_HEALTH_SYSTEMS` in `summarize_engine.py`). A place after a dash goes with the site;
  the document type, always the last element, never does.
- One name for a PR-2: a document type that names the form (`PR-2` in any spelling, alone or with
  the words of its name, or the full name without it) becomes
  `PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)` (`tidy_report_type()`, `PR2_REPORT_TYPE`).
  The model wrote the long name with and without `(PR-2)` about equally on pages that print the
  form, so which one a title got was chance. A combined type (`... AND REQUEST FOR AUTHORIZATION`) and
  `PHYSICIAN PROGRESS REPORT` keep their wording.
- No facility that only repeats the author's own name:
  `JOHN SMITH, M.D. JOHN SMITH MD, INC. OFFICE VISIT` becomes `JOHN SMITH, M.D. OFFICE VISIT`
  (`_without_own_practice()`, part of `tidy_author_and_facility()`). Only when the facility is the
  same surname, suffix and first name or initial, plus credential and corporate words (`MD`, `DO`,
  `DC`, `INC`, `APC`, `PC`, `LLC`, `A MEDICAL CORPORATION`), and the title's shape is certain. A
  named practice (`JOHN SMITH ORTHOPEDIC GROUP`) and another person's corporation (a physician
  assistant's supervising doctor) are kept. These four rules also apply to titles stored before
  them, on the Summaries tab and in the export, but never to a title a reviewer typed.
- A workers' compensation legal form (category 7) without the state agency that issues it:
  `STATE OF CALIFORNIA DIVISION OF WORKERS' COMPENSATION` is taken out, and a header naming the
  Appeals Board keeps only `WORKERS' COMPENSATION APPEALS BOARD` (`without_wc_agency()`). An
  Application for Adjudication of Claim loses the Board too, so with no attorney named its title is
  just `APPLICATION FOR ADJUDICATION OF CLAIM`; an Answer to one keeps it. Applied by
  `category_title()` when the summary is written, to the audited title, and on the Summaries tab and
  in the export, keyed on the category the summary was written under (`summaries.row_category`).
- A deposition (category 9) titled for its deponent and its volume only:
  `JANE ROE, CSR NO. 1234, SAMPLE DEPOSITION SOLUTIONS, DEPOSITION OF JOHN DOE` becomes
  `DEPOSITION OF JOHN DOE` (`deposition_title()`, through `category_title()`). The court reporter,
  her licence number, the reporting agency and a date go; a credential or suffix of the deponent
  stays. A title that names no deponent is left as it is. A volume is written `, VOLUME II`: the
  one the title names, else a II or later stated on the transcript's first two pages
  (`cover_volume()`, read from the whole transcript when the summary is written, before its text
  is cut to the testimony, so a deposition summarized earlier gets it on a re-draft). `VOLUME I`
  is added only where the record holds a later volume of the same deponent
  (`first_volumes()`): most transcripts stamped `VOLUME I` are the only one. The rest applies at
  once, on the Summaries tab and in the export. The record-level name passes below leave deposition
  titles alone.
- No internal markers: `presentable_title()` strips `[ManualCheck]`, `[Diagnostic Study]` and
  `(Pages X-Y)`. The page range comes back only when the export dialog's page-number box is ticked.
- A name the model could not read is never shipped (`named_from_the_record()`, the first of the
  `consistent_titles()` passes). A title that stands a placeholder where a name belongs -
  `CYNTHIA [ILLEGIBLE], D.C.`, reported on our own model on 2026-12-21 - takes the name the rest of
  the record gives that first name and credential, and only when exactly one person there answers
  to them: of the 8,064 first-name-and-credential groups inside one record on the live box, 7,801
  (96.7%) are one person, and the other 3.3% abstain rather than guess. With nothing to take, the
  author element goes, as `TITLE_PROMPT` asks when a name cannot be read in full - a lone first
  name is not how the office writes a name (of the author names reviewers typed, 3,864 are a full
  name and 30 are one word). A placeholder in the facility is taken out of it and what can be read
  is kept. The document type is left alone: a document CAN be an illegible one, and the reviewers
  have a category for it. The Gemini box obeys the prompt - not one of its 27,060 stored titles
  holds a placeholder, and replaying this pass over all of them changes none.
- Record-level names, all through `consistent_titles()` in the export, a bundle and on the
  Summaries tab: one spelling per provider across the record (`consistent_authors()`), then one
  spelling per facility for each provider (`consistent_facilities()`: a near spelling of the
  facility the author's other entries carry, such as a letter misread from a logo, takes their
  spelling), then a listed system's abbreviation read as the system where the record names it in
  full (`consistent_systems()`: `CMC - <TOWN>` becomes `CONCENTRA`), then a bare `PROGRESS REPORT`
  given the PR-2 name where the same author's category 1 entries name the form
  (`consistent_report_types()`), then - on the Summaries tab and in the Word and PDF letters, which
  read the record's pages - one document type and one facility for the therapy notes of one format
  (`same_format_titles()`). A title a reviewer typed is never rewritten and counts as evidence.
- A period and a space (`TITLE_SEPARATOR`) between the header line and the body: 329 dated entries
  across the reference deliverables use a period, none a colon. When the header line already ends in
  a period (`M.D.`), only the space is added (`title_separator()`, both renderers).
- No doubled period inside a header line: `JANE SMITH, M.D.. ACME CLINIC` becomes
  `JANE SMITH, M.D. ACME CLINIC` (`tidy_author_and_facility()`). A comma after a credential is kept.
- In Word the header line is plain (bold only for a diagnostic study or an operative report); in
  the PDF it is always bold because it is the link.

### Bodies

- Ordinary sentence case, with acronyms kept in capitals (an allowlist, plus any token with a digit
  or no vowel, and a compound whose sides both qualify); organisation names and towns in title case
  (`house_style.py`). The allowlist is drawn from the records: a token the pages print in capitals
  and essentially never in lower case is an abbreviation, not a shouted word.
- One paragraph, except depositions, which are grouped by transcript pages.
- Only point labels are bold in the model's output, written `**Label**:`, and every label is in
  title case (`**History of Present Illness**:`, `house_style.title_case_labels()`), stored
  summaries included at export.

### Emphasis tiers

Both renderers turn a body into runs through one parser, `reporting.py` `entry_body_segments()`, so
they emphasise the same spans:

| Span in the body | Rendered as | Why |
| --- | --- | --- |
| `**Diagnoses**`, `**Diagnosis**`, `**Work Status**`, `**Treatment Plan**`, `**Return to Clinic**` (`KEY_ENTRY_LABELS`, compared case-insensitively without trailing punctuation) | Label bold and underlined; the text after it bold until the next label | The reviewers' reference report emphasises what was found and what happens next |
| A label naming maximum medical improvement or permanent and stationary status: `**Maximum Medical Improvement**`, `**Permanent Stationary Status**`, `**Permanent and Stationary**`, `**P&S**`, `**MMI**` and the like (`MMI_TERMS`) | KEY tier: label bold and underlined, its section bold until the next label | The editors asked for MMI to stand out, and the first answer was to bold the whole MMI section and P&S too (2026-12-01/02) |
| Outside a bold section, a sentence that names either (`_with_mmi_sentences()`) | That sentence bold; the colon after its label and the sentences around it unchanged. A sentence ends at `.`, `!` or `?` followed by a space, or at a line break, but not after a title (`Dr.`), a common abbreviation or an initial | Of 721 summaries in the live exports that name one (2026-12-02), about 280 have it as a label; the rest state it under Treatment Plan, Work Status, Disability Status, Apportionment or Discussion |
| Any other `**...**` span | Underlined only; text after it plain | In the reference report the underlined runs are the labels, so every bold span is treated as a label |
| `*text*` or `_text_` | Italic | |
| Every span of a category 3 entry (`DIAGNOSTIC_CATEGORY`) or a category 8 entry (`OPERATIVE_CATEGORY`) | Bold throughout: date, header line, separator and body; labels keep their underline | All diagnostic entries in the three reference deliverables are bold throughout, and a reviewer asked for it; for operative reports the editors asked for the full report the same way (2026-12-02) |

`INLINE_EMPHASIS_RE` does not match across a line break (no `re.DOTALL`). With it, a bullet `* item`
on one line paired with the next line's bullet and italicised everything between; 3 of 3,017 stored
summaries rendered differently from the web view for that reason.

Every non-empty line of a body is its own paragraph in both renderers: `entry_body_segments()`
first passes the text through `_paragraphed()`, which joins the lines with `PARAGRAPH_BREAK`. The
linked PDF used to print a deposition as one block, because in its HTML a plain newline is
whitespace.

### Date labels

- `parsed_date()` accepts `MM/DD/YYYY`, `MM-DD-YYYY`, `MM.DD.YYYY`, `YYYY-MM-DD`, `MM/DD/YY`,
  `MM-DD-YY` and `MM.DD.YY`. Spelled-out months and day-first dates are not guessed at.
- `date_label()` writes `MM/DD/YY`, as a senior reviewer asked, for years 1969 to 2068, and
  `MM/DD/YYYY` outside that window, where a two-digit year would read back a century wrong. An
  unparseable or `-` date is written `Undated`.
- Entries are sorted on the parsed date, not the label; undated entries go last, as the reviewers
  asked.

### The opening paragraph

`reporting.py` `intro_sentence()` builds it from optional parts, and each part is dropped rather than
rendered empty. The template, with the two optional clauses in braces:

```text
I have received {covering-letter clause}<N> pages of medical records{sender clause}. I have reviewed all of the pages received and my opinion is based upon such records.
```

- **Covering-letter clause** (`_letter_clause()`): `an advocacy letter dated <date> along with `
  or `an interrogatory letter dated <date> along with `, without `dated <date>` when no date is
  entered, and nothing for `none` or a blank type. The article travels with the label in
  `LETTER_LABELS`. No label names the side that sent the letter: it read `a defense advocacy
  letter` whatever the letter was, so an applicant attorney's letter was delivered as a defense
  one, and the senior reviewer asked for the side to go (2026-10-30). The sender clause names the
  attorney and the firm.
- **Sender clause** (`_sender_clause()`): ` from <person>, of <firm>` with both, ` from <either>` with
  one, nothing with neither.
- **Labor Code disclosure**: only when there is a name, the paragraph adds who did the record
  organisation - `<name>, Medical Record Processor` (`REVIEWER_CREDENTIAL`; the senior reviewer
  took "Trained" out on 2026-12-08) - and the statute citation (`LABOR_CODE_CITE`). The name is
  `REPORT_PROCESSOR_NAME` when the deployment sets one (one name on every record, whoever
  downloads it), else the signed-in reviewer's display name (`documents._processor_name()`).
  With a named processor, `REPORT_PROCESSOR_CREDENTIAL` replaces "Medical Record Processor"
  with that person's own qualification (the senior reviewer, 2026-12-09: "<name>, Bachelor of
  Science in Biology"; `documents._processor_credential()`); it never follows the downloading
  account's name. Without a name it is omitted, because a legal assertion with a blank name in
  it is not something to ship.

N is the typed cover-sheet page count when one was entered on the review page, else the PDF's own
page count.

### Page accounting

The closing sentences partition the review rows (`reporting.py` `record_accounting()`) into three
disjoint buckets:

- **Remarked upon**: pages of rows included for summarization.
- **Duplicate copies**: pages of the non-primary members of duplicate groups a reviewer has resolved
  (a group with a primary). An unresolved or dismissed group counts as ordinary rows.
- **Other documents**: the remainder, never negative. Their titles (the excluded rows' titles,
  de-duplicated case-insensitively, first spelling kept) form the list.

The page count they are counted against is the typed cover-sheet figure, except that when the rows
cover more pages than that figure but fit inside the file, the file's page count is used instead, so
a mistyped figure cannot blank the sentences.

`accounting_sentences()` has three shapes and one silence:

| Situation | Exclusion sentence |
| --- | --- |
| No other pages | `Of the <R> pages received, exactly <M> pages were remarked upon.` |
| Other pages with titles | `... remarked upon, as the remaining <O> pages are other documents such as:` then the list |
| Other pages without titles | `... remarked upon, as the remaining <O> pages are other documents.` |
| Rows cover more than the pages received, or no count | Nothing, and no duplicates sentence either |

The duplicates sentence appears only when D is above zero:

```text
In addition, the records included <D> pages of duplicate copies of records already counted above.
```

## Rules that must stay in step

| Rule | Its one home | Who reads it |
| --- | --- | --- |
| Heading, summary intro, conclusion, title separator | `reporting.py` `REVIEW_HEADING`, `summary_intro()`, `CONCLUSION`, `TITLE_SEPARATOR` | Word letter; linked PDF |
| Opening paragraph and its clauses | `reporting.py` `intro_sentence()`, `_letter_clause()`, `_sender_clause()` | Word letter; linked PDF; memo opening (the clauses) |
| Header lines | `reporting.py` `header_lines()` | Word header; linked PDF running header |
| Page accounting and its sentences | `reporting.py` `record_accounting()`, `accounting_sentences()` | Word letter; linked PDF; memo |
| Emphasis tiers | `reporting.py` `entry_body_segments()`, `INLINE_EMPHASIS_RE` | Word letter; linked PDF. The web view has a TypeScript copy, `INLINE_RE` in `frontend/components/review/markdown-text.tsx`, which must match character for character |
| Date label and sort order | `reporting.py` `date_label()`, `parsed_date()` | Word letter; linked PDF |
| Bold-throughout tier (diagnostic studies, operative reports) | `reporting.py` `bold_throughout()` | Export entries and bundle report entries (`boldThroughout`); both renderers |
| Internal title markers | `summarize_engine.py` `_row_tags()` applies them, `presentable_title()` strips them | Every delivered document. The web view strips its own copy in `frontend/components/review/summaries-view.tsx` `displayTitle()` |
| DOI prefix grammar | `backend/app/services/summary_doi.py` | Export restoration; the web view's copy in `summaries-view.tsx` (`DOI_PREFIX_NEW`, `DOI_PREFIX_LEGACY`) |
| Header-line shape | `summarize_engine.py` `TITLE_PROMPT` | `without_address()`, `title_elements()`, `tidy_report_type()`, `consistent_authors()`, `consistent_facilities()`, `consistent_systems()`, `consistent_report_types()`, `named_from_the_record()`, `bundles.py` `split_deliverable_title()` all parse that shape |
| "Resolved duplicate" | Stated twice: `record_accounting()` (ORM rows) and `bundles.py` `resolved_clusters()` / `is_resolved_duplicate()` (row dictionaries) | Pinned together by `test_the_two_readings_of_a_resolved_duplicate_agree` |
| Doctor typefaces | `reporting.py` `DOCTOR_FONTS` | Word typeface; the doctor dropdown (`DOCTORS`) |
| Letter types | `reporting.py` `LETTER_TYPES`, `LETTER_LABELS` | Header validation on save; the letter and memo clauses |
| Page number on page 2 onward | No shared code: a first-page header plus a `PAGE` field in Word, a loop in `_draw_running_header()` in the PDF | Keep both by hand |

`backend/tests/test_reporting.py` holds a family of `test_both_renderers_*` tests that pin the Word
and PDF renderers together on these rules.

## Before you change it

- Change client-facing wording in `reporting.py` only, so both renderers and the memo move together;
  never add a second copy of a sentence to `linked_pdf.py`.
- A change to emphasis must also be made in `markdown-text.tsx`, or the review screen stops showing
  what the deliverable prints.
- A change to the header-line shape in `TITLE_PROMPT` breaks the parsers that split it; check
  `without_address()`, `title_elements()`, `tidy_report_type()`, `consistent_authors()`,
  `consistent_facilities()`, `consistent_systems()`, `consistent_report_types()`,
  `same_format_titles()` and `split_deliverable_title()`.
- Every optional clause is dropped rather than rendered empty. Keep that property: a dangling
  `from .` shipped once.
- Changing the cover table's CSS can move Story's geometry; run the bundle cover tests.
- Changing `DOCTOR_FONTS` changes the dropdown too.

## Related pages

- [Exports and downloads](exports-and-downloads.md)
- [Export formats](../reference/export-formats.md)
- [Summarization](summarization.md)
- [How to change a summary prompt or rule](../how-to/change-a-summary-prompt-or-rule.md)
- [Duplicate detection](duplicate-detection.md)

<!-- reviewed: 2026-09-30 -->
