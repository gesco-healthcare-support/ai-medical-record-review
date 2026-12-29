# Categorization

Categorization gives every sub-document row a category id. The id labels the document for the
reviewer, decides whether the row is ticked for summarization by default, and selects the summary
prompt and shared rule blocks the row is summarized with (see [Summarization](summarization.md)).

## Why it exists

A medical record holds many document types, and each type is summarized to a different point list:
an imaging report to its findings, a medico-legal evaluation to its diagnoses and conclusions, a
deposition in page groups. A wrong category produces a summary written to the wrong checklist,
which reads plausibly and is wrong. A document placed in General (`100`) is worse: General is
unticked for summarization by default, so the document silently reaches no deliverable.

The first categorizer was a single fuzzy string match of the title against a list of known
document-type names. It sent many rows to General and was confused by section-heading names in
that list. It was replaced by the cascade described here; the old code survives only in git history (the
Flask app was removed on 2026-09-30).

## Where it runs

Categorization runs only on the segment worker (`segment-worker`, classifier image), in two jobs:

| Job | Called from | What it classifies |
| --- | --- | --- |
| `segment` | `backend/app/services/segment_engine.py` `_categorize()`, on `classify_workers` threads | Every row the segmenter produced: the title first, the row's first pages only when needed |
| `classify` | `backend/app/worker/tasks.py` `classify_document()`, sequentially | Every row of an aggregate upload (several pre-split PDFs merged into one record); rows have no title, so it classifies the text of each row's first page |

The web tier never runs the classifier. `backend/app/services/classification.py` imports torch and
sentence-transformers lazily, only when the embedding stage first runs, so the `api` and
`summarize-worker` containers (the torch-free `mrr-backend-web` image) never load them. The web tier
does call the rule function `match_rules()`, which is pure (see
[What the reviewer sees](#what-the-reviewer-sees)).

## The cascade

`classify(title, page_text=None)` is the entry point. It runs three stages and escalates only as
far as it must:

1. **Rules** on the title. A match answers outright, at high confidence, with no model call. One
   exception, on our own model only: see
   [A bare Progress Note on our model](#a-bare-progress-note-on-our-model). Also on our model only,
   a short row whose first page opens as a proof of service is answered before the cascade runs:
   see [A proof of service on our model](#a-proof-of-service-on-our-model). On both models, a
   row the cascade filed 12 or 13 near the front of the record is read once more, and a letter to
   the evaluator is filed General: see [A letter to the evaluator](#a-letter-to-the-evaluator). On
   both models too, a row whose every page prints a health insurance claim form is filed General
   whatever its title said: see [A health insurance claim form](#a-health-insurance-claim-form).
2. **Embedding** vote, run locally.
3. **LLM** vote, a constrained choice among the allowed category ids.

The two statistical votes must agree for a high-confidence answer. Anything weaker is still
answered, but flagged for a human.

```mermaid
flowchart TD
    A["classify(title, page_text)"] --> B{"match_rules(title)<br/>returns an id?"}
    B -->|yes| R["rule id<br/>high, method rules"]
    B -->|no| C{"text = page_text or title<br/>is it empty?"}
    C -->|yes| E["100<br/>low, method empty"]
    C -->|no| D["embedding vote on text<br/>LLM vote on text"]
    D --> F{"which votes came back?"}
    F -->|neither| N["100<br/>low, method no-signal"]
    F -->|embedding only| EO["embedding id<br/>low, method embedding-only"]
    F -->|LLM only| LO["LLM id<br/>low, method llm-only"]
    F -->|both, agree| AG["that id<br/>high, method llm+embedding"]
    F -->|both, disagree| DI["LLM id<br/>low, method llm-disagree"]
```

Note that when `page_text` is given, the embedding and LLM stages see the page text only, not the
title plus the text. Rules always look at the title.

### Stage 1: rules

`match_rules(title)` lowercases the title and tests two separate lists of regular expressions.
Both are code in `classification.py`; nothing in the admin console can change them.

**Document-type rules (`_RULES`).** 39 ordered patterns, each mapping to a category. Order is
precedence: specific categories sit above the categories they are confused with, and each rule's
comment in the code records why it sits where it does. In order:

| # | Matches (paraphrased) | Category |
| --- | --- | --- |
| 1 | A request or letter asking for a supplemental report ("request for ... supplement") | 100 |
| 2 | A title that is only an evaluator's preliminary report form: "Preliminary Report" or "Preliminary Status" with QME, AME, PQME or IME before or after it (the blank status sheet a records request asks the examining doctor to fill in) | 100 |
| 3 | A health insurance claim form: "health insurance claim", CMS-1500, HCFA, UB-04 or UB-92 (a provider's or hospital's bill) | 100 |
| 4 | The appeals board's notice of application ("notice of application") | 100 |
| 5 | A request for a summary rating determination; an employee's disability questionnaire (legal forms sent with a referral packet) | 100 |
| 6 | Supplemental plus QME/AME/PQME, in either order | 12 |
| 7 | Supplemental with the evaluator spelled out (qualified or agreed medical evaluation or evaluator), in either order; not a letter, notice, request or other paperwork about one | 12 |
| 8 | QME, AME, PQME, qualified or agreed medical evaluator | 13 |
| 9 | Utilization review, independent medical review, IMR | 15 |
| 10 | Eye, dental or psych records (ophthalmology, optometry, OCT, retina, vision, dental, dentist, DDS, psychiatric, psychological, psychotherapy, mental or behavioral health, LCSW): left out unless the title names an evaluator (QME, AME, panel or agreed medical, medical-legal, supplemental), a deposition, a claim form or a study of another part of the body | 100 |
| 11 | A functional capacity evaluation: "functional capacity" or FCE, not a request, order, referral, prescription, authorization, schedule, appointment, letter, notice or form about one | 3 |
| 12 | Return-to-work and voucher, both present | 1 |
| 13 | A treating doctor's occupational injury status report, note, form or update: "occupational", an injury word and "status" all present; not a doctor's FIRST report of occupational injury, which is category 2 | 1 |
| 14 | A therapy prescription, referral or order (physical or occupational therapy, chiropractic, acupuncture, PT, OT); not a title that also names an evaluation, note, progress, report, visit, treatment, daily, SOAP, plan of care, discharge, initial, summary or session, and not an RFA | 100 |
| 15 | Physical therapy, occupational therapy, chiropractic, acupuncture, PT initial/progress, OT progress, shockwave therapy or treatment, functional improvement | 5 |
| 16 | PT or P.T. together with a visit word (note, evaluation, progress, treatment, visit, daily, initial, discharge, SOAP, plan of care, report), and no prothrombin-time lab word (INR, PTT, protime, prothrombin) | 5 |
| 17 | A shockwave treatment's report or note: shockwave or ESWT with procedure, report, therapy, treatment, SOAP, note or session; not lithotripsy and not an RFA | 5 |
| 18 | A primary treating physician's (or PTP's) first evaluation: the PTP named, an evaluation, report, consultation or examination, and initial, medical-legal, comprehensive or complex; not a re-evaluation, follow-up, progress report or supplemental | 2 |
| 19 | A complex evaluation, whoever wrote it: not a re-evaluation, follow-up, evaluator's report or complex regional pain syndrome | 2 |
| 20 | A treating doctor's initial evaluation, report, consultation or examination that names an orthopedic surgeon, a surgeon, surgical, spine or a physician; not a re-evaluation, follow-up, progress report, supplemental, evaluator's report or therapist's | 2 |
| 21 | PR-4, permanent and stationary, P&S, MMI, doctor's first report, initial consultation | 2 |
| 22 | PR-2, progress report or note, office visit, work status, activity status, disability status, follow-up | 1 |
| 23 | A primary treating physician's (or PTP's) report with an RFA: the PTP named, a word naming the report (re-evaluation, evaluation, report, progress, follow-up, visit, exam), and RFA or request for authorization; not an initial report | 1 |
| 24 | The same, for the primary treating physician's initial report | 2 |
| 25 | Prescriptions, and named orders (lab, imaging, radiology, x-ray, MRI, CT, EKG/ECG, EMG, NCS). Left out since 2026-11-05 ("usually included in the progress/visit notes"; 10 until then), except a title that also says RFA or request for authorization, which stays 10 | 100 (RFA-worded: 10) |
| 26 | A slip that schedules something rather than the something: an appointment confirmation, reminder or notice. Above the imaging rule on purpose, so "MRI Appointment Confirmation" is the slip and not the scan. A bare "appointment" is never claimed | 100 |
| 27 | Imaging and other instrument studies (MRI, CT, x-ray, EMG, NCS, ultrasound, mammogram, sleep study, colonoscopy, DEXA, radiology, diagnostic study) | 3 |
| 28 | A physician's pre-operative exam, examination, evaluation, consultation, clearance, H&P, report, visit or note - not anesthesia, nursing, a checklist, orders, instructions, a consent, registration, a packet, a request, a call log, a verification, a record, an initial consultation, a GI procedure or a pre-operative test (labs, results, EKG, echocardiogram) | 1 |
| 29 | Operative report, pathology, operation performed | 8 |
| 30 | Deposition (not in "deposition subpoena", "deposition notice" or "notice of deposition") | 9 |
| 31 | RFA, request for authorization | 10 |
| 32 | Adjudication of claim, compensation claim, DWC-1, compromise and release (not a letter or proof of service about one) | 7 |
| 33 | Comprehensive interval history, medical decision making | 11 |
| 34 | GI outpatient, outpatient procedure H&P | 4 |
| 35 | Lab or test results, lab discharge summary | 14 |
| 36 | Emergency department record, report or visit; emergency patient record | 1 |
| 37 | Emergency nursing assessment form | 100 |
| 38 | History and physical, H&P | 1 |
| 39 | A title that starts with referral (optionally "patient" or "medical") | 100 |
| 40 | Discharge summary | 16 |
| 41 | Job description, duties, requirements or analysis; essential functions; position description | 17 |

Fourteen placements show the pattern:

- The preliminary-form rule sits above both evaluator rules, which would answer its QME/AME
  token first. Before it, "Preliminary Report AME/QME" answered 13 and was ticked for summary,
  and "Preliminary Report IME" (IME is no evaluator token of rule 8) was left to the model, which
  filed it 13 too. Reviewers had unticked 28 of the 29 reviewed rows with such a title. A title
  that says more than the heading is not claimed: the few such rows reviewers ticked were a
  previous evaluator's filled-in form.
- The health insurance claim form rule (3) sits above every rule a bill could also match: a
  claim form names the service it bills ("Health Insurance Claim Form - Physical Therapy"),
  and is still the bill. A reviewer, 2026-12-11: "AI is highlighting Health Insurance Claim
  Form which we don't need". Measured on the live box over every draft and reviewer title: 22
  titles move, all from no rule to 100, on 408 draft rows the model had filed 7 (277), 13 (2) or
  100; reviewers left 382 unticked, and the 22 they ticked never got a summary. A DWC-1 claim
  form does not name these forms and keeps 7.
- The notice of application rule (4) sits above the claim-form rule (30), which a "Notice of
  Application for Adjudication of Claim" would otherwise match: the notice the appeals board sends
  that an application was filed is not the application. A reviewer, 2026-12-11: "They don't
  summarize notice of application - category 100".
- The eye, dental and psych rule (10) sits below the evaluator and utilization review rules and
  above every clinical rule. The senior reviewer, 2026-12-14: "eye (Optometry, Ophthalmology)
  as well as dentistry and psych (psychology or psychiatric) can all be left out unless they
  are QME/AME." So such a title answers 100 before it can be filed a visit, a study, a request
  or a treating report, while a title naming an evaluator, a medical-legal evaluation or a
  supplemental report is left to the rules below and the model ("Comprehensive Medical-Legal
  Psychiatric Evaluation" is how a QME titles the report even without the word QME), and so is
  a deposition, a claim form, a utilization review and a study of another part of the body.
  "Dental" must stand alone ("accidental", "incidental") and OCT must not be the month.
  Measured on the live box over every stored title: 143 titles move, all to 100, none naming an
  evaluator; on finished records reviewers had ticked 107 of the 229 such rows they kept as
  their own, so they summarized these specialties about as often as not before the answer.
- The functional capacity evaluation rule (11) sits right below the eye, dental and psych rule and
  above the therapy rules, so a therapist's FCE is still the evaluation, and the evaluator rule
  stands down for it like any named study. The senior reviewer, 2026-12-14: "Functional Capacity
  Evaluations (FCE) should be classified as a category 3, usually they tend to be put under
  category 2 or occasionally 5." No rule named it, so the model filed it 5, 2, 100 or 17. Measured
  on the live box: 10 titles move, all from no rule to 3; of the 38 finished rows reviewers kept
  as their own, 32 were filed 3. A request, referral, order or letter about an FCE was left
  unticked every time and is not claimed, and neither is "work capacity evaluation".
- Four rules from the senior reviewer's error log of 2026-12-17, each measured read-only on the
  live box against the reviewers' final rows on finished records:
  - The legal forms rule (5) sits above both evaluator rules: a request for a summary rating
    determination names the evaluator's report, and "report" and "questionnaire" are document
    nouns that stand every administrative rule down. "Mentioning 'QME Report' in a form or
    cover-sheet title does not make the page a Category 13 evaluation." Reviewers left 52 of 56
    rating-request rows and 69 of 71 questionnaire rows unticked.
  - The spelled-out supplemental rule (7) sits beside the token one (6): "Supplemental Orthopaedic
    Panel Qualified Medical Evaluation Report" carries no QME token, so no rule answered it and
    the model filed it 13. 50 titles move to 12; of the moved rows reviewers kept, 67 were filed
    12 and 7 kept 13.
  - The therapy paperwork rule (13) sits right above the therapy rules (14), which answered 5 on
    the discipline's name: "Prescriptions are not needed in the MRR and can be excluded". It
    follows that instruction (and the 2026-09-13 answer on referrals) rather than the habit,
    which was split: of 60 such rows reviewers kept, they had ticked 33.
  - The initial treating evaluation rule (19) sits beside the PTP's first evaluation (17) and
    the complex evaluation (18): "This is a treating orthopedic surgeon's initial report, not a
    QME/AME evaluation ... Initial reports go in Category 2." It needs an orthopedic surgeon, a
    surgeon or a physician named, because a bare "Initial Evaluation" is a therapist's as often
    as a doctor's. 77 titles move to 2; of the moved rows reviewers kept, 75 were filed 2 and 9
    kept 13.
- The shockwave rule (17) and the primary treating physician's first evaluation (18) sit below
  the therapy rules and above rule 21 and the treating-visit rule (22). A reviewer, 2026-12-11:
  "Extracorporeal shockwave procedure report goes to category 5", and a primary treating
  physician's medical-legal evaluation goes to 2. Rule 15 knew shockwave only as "therapy" or
  "treatment", and no rule named the PTP's initial evaluation, so the model decided both: the
  report 4, 5, 100 or 3; the evaluation mostly 2, sometimes 13 or 1. Reviewers file a PTP
  re-evaluation or follow-up evaluation 1 (120 of 125 rows), so rule 18 claims only the first:
  initial, medical-legal, comprehensive or complex. Measured on the live box (finished records, the
  reviewer's final row at the same start): the shockwave rule changes 81 draft rows, and of the 67
  reviewers kept as rows of their own 57 were filed 5; the evaluation rule changes 70, and of the
  60 kept 57 were filed 2. The senior reviewer confirmed it on 2026-12-14 ("Initial reviews or
  things like Complex/Comprehensive/Medical-Legal Evaluations I would put under category 2
  ... all other follow-up evaluations should be category [1]"), so rule 18 also claims an
  initial report, consultation or examination ("Primary Treating Physician's Initial
  Report", the commonest such title, was left to the model): of 45 more rows reviewers kept,
  36 were filed 2. Rule 18 claims a complex evaluation whoever wrote it, which category 2
  already names as an example: of 7 rows kept, 6 were filed 2.
- The PT rule (16) sits above the treating-visit rule (22), so "Transcription - PT Re-Eval Progress
  Note" is a therapy note (5) rather than a progress note (1). Before it, rule 15 knew "PT" only as
  "PT initial" and "PT progress", and reviewers re-filed such titles 5 by hand. It needs a visit
  word and leaves a prothrombin-time lab ("PT/INR") to the lab rule (33).
- A primary treating physician's report with an RFA (rules 22 and 23) sits above the orders and
  authorization rules (24 and 29), so "Primary Treating Physician's Re-Evaluation Request for
  Authorization" is the report (1) rather than the request (10): the senior reviewer, 2026-12-10,
  "Category 1 should supersede category 10". Its initial report is a comprehensive evaluation (2),
  as reviewers filed 26 of 27 such rows. Both sit below the treating-visit rule (21), which claims a
  title with a progress-report token first. The PTP must be named: a title naming another treating physician
  stays with the authorization rule, as do a bare "Request for Authorization" and "Primary
  Treating Physician's Request for Authorization" (no word naming a report).
- The supplemental-request rule sits above the supplemental-report rule, and is directional (the
  request words must come before "supplement"), because "Supplemental Report in Response to Your
  Request" is the real report and must not be sent to General.
- Orders (rule 25) sit above the appointment slip (26) and imaging (27), so "Radiology Order"
  is an order and "MRI Appointment Confirmation" is a slip, neither of them a study.
- The pre-operative examination rule (28) sits below imaging (27) and above the operative-report
  rule (27): "Preoperative Report" is the internist's or surgeon's examination before surgery (1)
  rather than an operative report (8), while a pre-operative x-ray is still an x-ray (3). The senior reviewer, 2026-12-10, on a pre-operative examination
  report the model had filed 4 (a non-orthopedic procedure's H&P) before a shoulder arthroscopy:
  "Should be a category 1". Below the orders rules, so pre-op orders are orders. Measured on
  the live box: of 25 finished rows whose answer changes, reviewers had filed 18 under 1, all
  ticked; 6 stayed in 4 and 1 in 2.
- Emergency department, discharge summary and job description sit last, so a title that also
  names a more specific document ("Discharge Summary - Operative Report") keeps that document's
  answer.

**Two precedence adjustments** run on the list of matching rules before the first match is taken:

- **A named document type outranks a bare evaluator mention** (`_EVALUATOR_YIELDS_TO`). If rule 8
  (category 13) matched and so did imaging (3), operative (8), deposition (9) or laboratory (14),
  13 is dropped. "AME Deposition Transcript" is a deposition, not the evaluator's report. This is an
  explicit set rather than moving rule 8 down the list, because any position that lets a deposition
  win would also let "progress report" and "permanent and stationary" win, and those phrases
  describe an evaluator's own report ("AME Permanent and Stationary Report" is 13).
- **A bare "follow-up" yields to a document type** (`_FOLLOWUP_TOKEN` and friends). "Follow-up" says
  when a visit happened, not what the pages are, so "Follow-Up MRI of the Lumbar Spine" is an MRI.
  Category 1 is withheld only when follow-up is the sole reason it matched: not when the title also
  carries a treating-visit phrase ("Office Visit Follow-Up MRI"), and not when another rule answered
  1 for its own reason (`_answered_for_another_reason()`).

**Administrative rules (`_ADMIN_RULES`, plus `_evaluator_paperwork()`).** Seventeen patterns for the
paperwork that wraps a record:

1. Routing sheets and slips.
2. Cover and transmittal letters, AME/QME/PQME letters, correspondence, a title that opens with
   "email", and a title that is only the word "letter".
3. Declarations (a title that starts with one), declarations and proofs of service, certificates of
   service or mailing, declarations under penalty.
4. Schedules, indexes and requests for records; records or patient order summaries.
5. Requests, notices and scheduling of an evaluation or examination.
6. Hospital and registration paperwork: facesheets, flowsheets, after-visit and coding summaries,
   patient signature pages and information sheets, ER registration, conditions of admission,
   admission or inpatient records, medication administration, ED care timelines.
7. A bare excerpted-records wrapper ("Medical Records Excerpt", "Review of Medical Records"),
   anchored at both ends so "Medical Record Excerpt - MRI of Right Knee" is not claimed.
8. A list of administrative types the reviewers said they never summarize: demographics, face
   sheets, medication lists, W-9 and taxpayer forms, provider lists, delivery confirmations,
   subpoenas, cover and separator sheets, attestations, record chronologies, billing and invoices,
   attachment information, explanations of benefits.
9. A two-word title naming a company's authorization page ("<company> Authorization"). The
   first word may not be treatment, prior, surgery, surgical, medication, procedure, therapy,
   request, injection, MRI, DME or pharmacy, so a request for treatment never matches here.
10. An authorization to release or disclose records, or a HIPAA authorization. A request for
    authorization (an RFA) is a document-type rule and still wins (category 10).
11. An allergy list or record, and an immunization or vaccine record (`_ALLERGY_OR_IMMUNIZATION`).
    The senior reviewer, 2026-10-30: "we can disregard things such as allergy and immunization
    records". The allergy half claims only a title that is the list ("Allergies", "Drug Allergies",
    "Allergy History") or names an allergy list or record, so an allergist's visit ("Allergy
    Consultation", "Allergy and Immunology Progress Note") keeps its answer.
12. A letter or notice about a QME or AME (`_evaluator_paperwork()`): the evaluator named together
    with letter, notice, notification, appointment, scheduling, cancellation, cover,
    correspondence, objection, request or declaration, or "QME Panel". It stands aside when the
    title also names an evaluation, a re-evaluation, a report, a supplemental or a deposition, so
    the evaluator's own document keeps 13 (or 12, or 9). The senior reviewer, 2026-10-30: "The
    QME/AME letters at the beginning of the record we don't need summarized, only the actual QME/AME
    reports." "Panel QME" before the evaluator token is the evaluator's name, not a panel list, so
    it does not count.

13. A deposition's notice (`_DEPOSITION_PAPERWORK`): a deposition notice, a notice of (taking
    the) deposition. The word "deposition" in those phrases, and in "deposition subpoena", no
    longer reaches rule 30, so the paperwork answers 100 (a subpoena by pattern 8) and its proof
    of service with it. The senior
    reviewer, 2026-12-10: "Deposition subpoenas being labeled as Depositions, when they should
    probably just be disregarded". A title that also names the deposition itself keeps 9: "Notice
    of Deposition and Deposition Transcript", "Subpoena for Deposition Transcript".
14. A transmittal (`_TRANSMITTAL`): a transmittal sheet, email, packet or fax. A transmittal OF a
    named document ("Letter - Transmittal of AME Reports") and a review decision's transmittal
    ("UR Transmittal - Modified Determination") are not claimed.
15. A letter to or from someone (`_LETTER_TO_OR_FROM`): "Letter from Sedgwick", "Letter to Dr.
    ...", "Defense Letter to the Medical-Legal Examiner". A reviewer, 2026-12-11: a claims
    administrator's transmittal and the requests or questions an insurer or an attorney sends are
    "not get summarized - category 100".
16. An email's subject line: a title that opens with "Fw:", "Fwd:" or "RE:", optionally after a
    claim number ("<number> Fw: ..."). The senior reviewer's error log, 2026-12-17, on two
    emails our model filed 13 for an "(AME <date>)" in the subject: "This is an email, not a
    QME/AME evaluation ... Emails go in Category 100".
17. An employer's workability form ("workability", "work ability form"): "This is an employer
    workability form, not a medical report."

Measured before shipping, read-only on the live box (draft and reviewer titles): 114 of 10,271
distinct titles move, all to 100 - 37 from no rule (allergy and immunization) and 77 from 13
(evaluator letters). On finished records reviewers had unticked 56 of the 62 allergy and
immunization rows and 166 of the 174 letter rows; no report title moves. For the deposition
paperwork (2026-12-10): 12 distinct titles move, all from 9 to 100; on finished records 54 rows,
52 of them unticked by the reviewer, none with a page of testimony. For the transmittal and the
letter (2026-12-11): on finished records the transmittal rule changes 231 rows and the letter rule
139, and reviewers had left every one unticked; 17 had been answered 13 by the evaluator rule.

**How the two lists combine: document beats wrapper.**

```mermaid
flowchart TD
    A["lowercased title"] --> B["every _RULES match, in order"]
    B --> C["apply the evaluator and follow-up adjustments"]
    C --> D{"any _ADMIN_RULES match,<br/>or evaluator paperwork?"}
    D -->|no| F["first remaining match, or no rule"]
    D -->|yes| E{"title names a document<br/>(_DOCUMENT_NOUN) and is not<br/>paperwork about a document?"}
    E -->|yes| F
    E -->|no| G["first remaining match other than 13,<br/>otherwise 100"]
```

- If the title names a document at all (`_DOCUMENT_NOUN`: report, transcript, note, study, scan,
  imaging, x-ray, chart, questionnaire, result), the administrative rules stand down and the title is
  decided as if they had not matched. "Cover Letter - Neurology Evaluation Report" is a report;
  if no document-type rule fits, it falls through to the embedding and LLM stages rather than being
  buried in General. "Records" is deliberately not a document noun: "Schedule of Records" is
  paperwork about records.
- One shape is excepted (`_PAPERWORK_ABOUT_A_DOCUMENT`): "declaration, proof or certificate of
  service or mailing OF ...". There the noun names what the paperwork is about, so the
  administrative rule holds. It is anchored on the trailing "of", because a real evaluation does
  travel with a service page: "QME Report - Proof of Service" stays 13.
- Otherwise the administrative match holds, and the answer is the first document-type rule that
  also matched, except 13, else 100. Category 13 does not count here because it fires on a mere
  mention of the evaluator, which correspondence about an AME contains too. Any other rule counts:
  "Transmittal Letter - MRI Lumbar Spine" is an MRI.

So an administrative title can return 100 even though a document-type rule (13) matched. That is
the one path where a rule assigns General at high confidence without a flag, which is why the
administrative list is kept narrow and why `_DOCUMENT_NOUN` exists.

A rule hit is never flagged for review. The review flag protects the statistical stages; a rule
that fires wrongly is invisible until a reviewer notices the row.

### Stage 2: embedding vote

`embed_classify(text)` encodes the text with the local sentence-transformers model
`all-MiniLM-L6-v2` and picks the category whose corpus is nearest by cosine similarity. A
category's corpus is its name, description and example titles joined into one string
(`taxonomy.Category.corpus`, mirrored by `classification._corpus()` for catalog rows). The model
file is baked into the classifier image, so this stage makes no network call and no record text
leaves the host for it. The similarity score is returned but nothing thresholds it.

`SentenceTransformer.encode` is not documented as thread-safe, so encoding is serialized under a
lock. Raising `classify_workers` does not parallelize this stage; the LLM call dominates the time
anyway.

### Stage 3: LLM vote

`llm_classify(text)` makes one call on the `classify` stage: `generate_choice` with the allowed
category ids as the only permitted answers (on Gemini, the native enum output mode), at temperature
0 and with no output cap. The model is `classify_model` (default `gemini-2.5-flash-lite`, the
cheapest tier, because this is a short enum task), or `vllm_model` when the stage is routed to the
vLLM backend. See [Model calls by stage](../reference/model-calls-by-stage.md).

The prompt lists each allowed category as `id: name - description` (examples are not included),
says to choose 100 only when nothing specific fits, and states the administrative rule in words, so
the LLM agrees with `_ADMIN_RULES` rather than fighting it. A reply that is not an allowed id, or any
error, returns no vote. A cancelled job (`JobCancelled`) is re-raised rather than treated as a
failed vote.

The allowed ids are the catalog's categories that are both active and auto-assignable (see
[The catalog](#the-catalog)). The embedding stage uses the same set.

### How the votes combine

| Situation | Category | Confidence | Flag for review | `method` |
| --- | --- | --- | --- | --- |
| A rule matched the title | the rule's id | high | no | `rules` |
| No rule, and the text is empty | 100 | low | yes | `empty` |
| Embedding and LLM agree | that id | high | no | `llm+embedding` |
| Embedding and LLM disagree | the LLM's id | low | yes | `llm-disagree` |
| Only the embedding answered | the embedding's id | low | yes | `embedding-only` |
| Only the LLM answered | the LLM's id | low | yes | `llm-only` |
| Neither answered | 100 | low | yes | `no-signal` |

Any model failure degrades to a flagged best guess, never an error. The result is a
`Classification(category, confidence, method, needs_review)`; `confidence` itself is not stored.
Two further `method` values exist outside `classify()`: `timeout`, written by the segmentation
engine for a row the categorization pool never finished (category 100, flag `x`), and NULL, for a
row created before the column existed or added in the review editor.

## Title first, then the row's first pages

In the segment job, `_categorize()` calls `classify(title)` on the title alone first, because a
title is cheap and usually enough. Only when that answer needs review does it read evidence and
classify again with `page_text`:

- It reads up to three leading pages of the row (`_ESCALATION_PAGES`), never past the row's own
  end, skipping blank pages, capped at 12,000 characters (`_ESCALATION_CHARS`).
- In the worker the text comes from the page-text store through `page_text_fn`, so pages already
  read at the start of the job are not OCR'd again. Only a standalone run (the eval harnesses) OCRs
  the pages itself.
- The escalated answer replaces the title-only one, and its `method` is what is stored.
- A missing OCR installation (`OcrUnavailableError`) fails the job, because it would fail every row
  identically. Any other error keeps the title-only answer and logs a warning.

The row's flag becomes `x` when the final answer needs review or when the segmenter's own
manual-check field was `x`.

Why three pages: boundaries move by a page between runs. The comment on `_ESCALATION_PAGES` records
a 463-page record segmented twice on the same build that started one document on page 94 in one
run and on page 93 (the previous document's last page) in the other. Re-classified on page 93
alone, a 52-page medico-legal evaluation became category 100 with both votes agreeing, so it was
not even flagged. Pages 93 and 94 together still answered 100; pages 93 to 95 recovered 13. A
"read more when the first page looks thin" rule was rejected because the failing two-page text was
already long enough to satisfy any sensible threshold.

A title where both votes agree is answered at high confidence without reading any page.

### A bare Progress Note on our model

When the `classify` stage runs on vLLM (`backend_for("classify") == "vllm"`), a title whose only
category-1 reason is the token "progress note" (`bare_progress_note()`) does not let rule 1 decide:

- Asked on the title alone, `classify()` answers rule 1's category flagged for review and calls no
  model, so `_categorize()` escalates to the row's first pages as above.
- Asked with page text, the rule stands aside and the embedding and LLM vote on the pages. If
  neither vote comes back, rule 1's category stands, still flagged.
- The pages never answer General (100) for a deferred title. If the votes come back General, the
  rule's category stands, flagged for review. General is unticked by default, so a General answer
  here would drop a treating report from the summary. On the read-only copy of the live box
  (2026-10-15) reviewers filed 2 of 488 bare "Progress Note"/"Follow Up" rows General, while
  Gemini, made to decide 344 such ticked rows on their pages, answered General on 21 a reviewer
  filed 1. Our trained model answered General on none of the exam's 113.
- The bare token "follow-up" (`bare_follow_up()`: "Follow Up Visit", "Follow-up Appointment") is
  deferred the same way. On the read-only copy of the live box (2026-10-15, reviewer-finished
  records) reviewers filed such titles 5 on 13 rows and 1 on 9, and on our model a reviewer moved
  eight two-page "Follow Up Visit" rows of one record from 1 to 5 by hand.
- The bare token "progress report" (`bare_progress_report()`) is deferred the same way, unless the
  title names the primary treating physician or PTP. Measured 2026-10-22: on our model's titles the
  rule was right on 6 of 10 such rows (the other 4 were therapy reports filed 5), while a title
  naming the primary treating physician was 1 on 42 of 42 rows on the read-only copy of the live
  box, so that one keeps the rule.
- "PR-2", "office visit", "work status", "activity status" and "disability status" keep the
  rule. So does any title
  another rule answers on its own word: rule 5's therapy words, the return-to-work voucher, the
  emergency-department visit, History & Physical.

`disability status` was added 2026-12-29, from the senior reviewer's 22-24 December logs: a
treating physician's disability status slip filed 100 with Summarize off, while the same form from
the same doctor two months later was filed 1 - "The same form gets the same category each time."
No rule answered it, so the cascade re-decided all 177 occurrences on the live box and gave three
answers: 85 rows category 1, 71 category 100, 19 category 2. Where it chose 100 the reviewer KEPT
100 forty-eight times and moved it to 1 nine times; asked directly, he gave the reason those
forty-eight look that way - "Yes these should generally be category 1, I think we sometimes miss
them, or on occasion they are blank so we remove them. Let's keep it as category 1 by default
though." So the rule knowingly ticks about 48 rows the reviewers currently leave out, to make the
same form answer the same way every time. A blank form is a separate question and a page one
rather than a title one.

Why: on the 27-record exam of 2026-10-06, rule 1 answered 84 bare "Progress Note" rows on our
trained model and 28 of them were chiropractic, physical-therapy or acupuncture notes the reviewer
filed under 5. Our model leaves the discipline out of the title, so rule 5 never fires, and the
author's credential is on the pages. The other treating tokens were 63 right against 4 wrong.

The same deferral covers a treating physician's report that also names a request for authorization
(`treating_report_with_authorization()`): a title naming a treating physician (or "PTP") and an
RFA, with no rule-1 token, that the authorization rule would answer 10. Across the 211 reviewed
records on the live box reviewers filed that shape 1 on 8 rows, 2 on 4 and 10 on 4. A bare "Request
for Authorization" keeps its 10 (288 of 292 rows), and a title carrying a rule-1 token already
answers 1. Since 2026-12-10 the primary treating physician's report with an RFA is answered by
rules 22 and 23 on both models (1, its initial report 2), so the deferral is left with the titles
those rules do not claim: another treating physician's, and the PTP's own request with no word
naming a report.

Gemini is untouched: on a Gemini backend the rule answers exactly as before and the pages are not
read.

### A proof of service on our model

When the `segment` stage runs on vLLM, `_categorize()` first asks `_opens_as_proof_of_service()`: is
the row one or two pages long, and does its first page carry "proof of service" (or "declaration of
service") within its first 800 characters of stored page text? If so the row is General (100) with
method `rules`, and `classify()` is not called.

It also counts when the first page carries the declaration a server signs, wherever it sits on the
page (`_is_service_page()`): "over the age of eighteen" or "not a party to", together with "penalty
of perjury", a true-copy or served line, or the heading itself - and no mention of a request for
authorization, which travels with a service page of its own and is summarized. On the 2026-10-15
exam eight proofs of service on one record were titled "QME Supplemental Report" or "Evaluation
Report" and summarized; six carry no heading in their OCR at all and two carry it past the 800
characters. On the read-only copy of the live box (reviewer-finished records, rows of one or two
pages) the widened check claims 259 rows against the heading's 203, every one filed General or
left unticked; without the authorization exclusion it also claimed two ticked requests for
authorization.

The gate is the backend that writes the TITLE, because the title is what goes wrong. A proof of
service names the document it serves, and the trained adapter titled such pages after that
document: on one exam record of 2026-10-07 it put an evaluation-report title on 25 proof-of-service
pages the reviewer filed General, a title rule claimed every one, and each became a summary to
untick.
The base model and Gemini titled the same pages "Proof of Service". The training labels were not the
cause (114 of 118 such pages are titled as proofs of service there).

The cutoff is measured on the read-only copy of the live box taken 2026-10-07 (312 PDFs, one copy
each). Reviewer rows of one or two pages matching within 800 characters: 379, of which 374 were
filed General and 5 elsewhere, none ticked for summary. Reading the whole first page reached rows
the reviewer ticked (7 of 460). A row of three pages or more is where a real report with a service
page in front of it lives, so it is never claimed. On the 27-record exam the check moves 15 of
run-v2's rows, all of which the reviewer filed General, and none of the base model's, run-v1's or
Gemini's.

The category no longer follows the title, so a guarded row whose title the model got wrong shows in
"Could not identify" (its title does not rule as paperwork). That is deliberate: title and category
disagree, and a reviewer should look. Gemini is untouched and reads no extra page.

### A letter to the evaluator

After the cascade, on both models, `_categorize()` asks `_reads_as_a_letter_to_the_evaluator()`
(`backend/app/services/evaluator_letters.py`) about a row filed as an evaluation (12 or 13) that starts in the
record's first twelve pages. The row is a letter to the evaluator when its first page greets a doctor
("Dear Dr.", "Dear Doctor", "Dear Sir", "Dear Mr./Ms."), and its first eight pages are signed by
counsel or closed as a letter (Esq., attorneys for, law office, LLP, APC; sincerely, very truly,
respectfully) and ask the evaluator for something ("please address", "please comment", "questions
for the QME", "we ask that you"). Such a row is filed General (100), which starts unticked, with
method `rules`, and titled `ADVOCACY LETTER`; its flag is left as it was. No model call. A page that
cannot be read answers no and the cascade's category stands.

The senior reviewer, 2026-12-15, on the Gemini box: advocacy and interrogatory letters still came
out as QME/AME evaluations. His example was a six-page letter from counsel to the panel QME whose
subject line ("Panel Qualified Medical Examination") became its title; the cascade filed it 13 and
it was ticked for summary. Measured read-only on the live box the next day, over 1,004 finished
records: draft rows filed 12 or 13 in a record's first twelve pages were unticked by the reviewer
509 times and kept as the evaluator's report 42 times. The rule matches 269 of those rows, and the
reviewer had unticked 263. Further into a record it matched 5 letters and 6 reports, so it is not
asked there. The cascade's own three pages missed the letter's signature on 72 of them, which is why
the check reads eight. The uploader's "advocacy letter" file label was no help (12 of the 38 such
rows inside one were reports the reviewer kept).

### A health insurance claim form

After the cascade, on both models, `_categorize()` asks `_reads_as_a_claim_form()`
(`backend/app/services/claim_forms.py`) about any row it did not already file General. The row is a
provider's bill when EVERY one of its pages prints, in its first 1,200 characters, either the form's
name ("health insurance claim form", "national uniform claim committee") or a form id (CMS-1500,
CMS-1450, UB-04, UB-92, HCFA-1500). Such a row is filed General (100), which starts unticked, with
method `rules`, and titled `Health Insurance Claim Form`; its flag is left as it was. No model call.
The read stops at the first page that is not a claim form, so an ordinary row costs its first page,
and a page that cannot be read or carries no text answers no.

Rule 3 has filed these General since 2026-12-11, but only when the segmenter's title names the form.
A reviewer, 2026-12-21: "This is still an issue where AI marks health insurance claim form and in
this case, mistakes it for something else" - his page was a CMS-1500 titled "Daily Patient Treatment
Report", so no title rule could see it, and it was filed 1 and ticked. Measured read-only on the
live box that day, over the newest draft of 1,135 records: 607 of 185,950 pages print a claim form;
475 draft rows where every page does are named by their title and already General; 21 are not. Of
those 21 the model had filed 18 General itself, and the reviewers left 17 as their own untouched
General row, unticked one by hand and merged three into the visit beside them - none was kept as its
own ticked entry. A claim-form page inside a longer row (47 rows) and a row that merely opens on one
(4 rows) are left to the cascade: there the bill is stapled to a report, and the report is the
document.

### Deciding from the pages first, on our model (`VLLM_CLASSIFY_FROM_PAGES`)

Off by default, and then everything above holds. On, and only when `classify` runs on vLLM,
`_categorize()` reads the row's first pages first and calls `classify(title, page_text)` once, so
every row no title rule answers is decided on its pages. With no readable page text it falls back
to the title alone. Rules still answer first, a reviewer's Stop and a missing OCR installation still
propagate, and any other read failure falls back to the title.

It exists because the fine-tuned adapter was trained on the pages form of the request (the
mrr-training categorization builder sends the escalation text wherever page text exists), while
the default path asks it about the title and keeps a confident title answer. It is a switch so the
two can be compared by a categorization replay on a pod without a rebuild. Whether it helps is a
measurement, not yet made.

The aggregate-upload `classify` job does not escalate: its rows have no title (`-`), so no rule can
match, and it classifies the text of each row's first page directly. It re-derives each row's
`include` from the new category and sets the flag to `x` when the answer needs review.

## What the reviewer sees

- **`category`** on the row, which the reviewer can change in the editor.
- **`flag`** `x` on low-confidence rows (and on rows the segmenter flagged).
- **`method`**, stored on both `segment_rows` and `review_rows`. It is frozen at segment time and
  server-owned: the editor round-trips it, but `_store_rows()` in `backend/app/api/documents.py`
  ignores the client's value and carries the stored one across by exact page range. A row whose
  range the reviewer changed starts again at NULL, because the verdict described other pages.
- **`ruled_paperwork`**, computed on every editor load by `_editor_row()`: true when
  `match_rules(title)` returns 100 today. It is a live replay, so it reflects rules shipped since
  the row was segmented.

The workbench combines them (`frontend/lib/review-rows.ts`):

- **"Could not identify"** (`couldNotIdentify()`): a row in category 100 that no rule calls
  paperwork today and whose `method` is not `llm+embedding`. General holds both "this is paperwork"
  and "nothing identified this"; only two agreeing votes or a rule settle the first. NULL counts as
  unknown, so old rows stay listed.
- **"Check category"** (`categoryToCheck()`, with the reason worked out on the server by
  `backend/app/services/row_checks.py` and sent as `category_check`): a category-1 row titled only
  "progress note", "follow-up" or "progress report"; a row in 1, 2, 4, 10, 11 or 13 placed by the
  model rather than a title rule; a category-3 row whose pages print no impression or findings; a
  row outside General every page of which has been read and carries almost no text (blank pages,
  a stamp only, a form nobody filled in - checked first). It
  is part of the rows step's "Needs a look" filter. Each reason is measured in `row_checks.py`.
- **Guessed category** (`categoryWasGuessed()`): a row outside General whose `method` is anything
  but `rules` or `llm+embedding`. Shown on the Summaries tab only: on the rows step it gave way to
  "Check category", because those rows held fixes at the rate of any other row outside General.

See [The frontend workbench](frontend-workbench.md).

## The catalog

### Two sources, one rule for choosing between them

Categories live in the `categories` table (name, description, examples, and the `active`,
`auto_assign` and `summarize_default` flags; see the [data model](../reference/data-model.md)). The
code constants are the fallback:

- `backend/app/services/taxonomy.py` `CATEGORIES`: ids 1-5, 7-17 and 100, each with a name, a
  description and example titles.
- `backend/app/services/seed_catalog.py` `constants_categories()`: those, plus id 6 ("Daily / SOAP
  notes", active, `auto_assign=False`) and id 18 ("Illegible document",
  active, `auto_assign=False`: a reviewer marks a document nobody can read), with
  `summarize_default` off for 100 only.

`backend/app/services/catalog.py` `get_categories()` reads the table and uses the constants **only
when the table has no rows at all**. The fallback is all-or-nothing: one inserted row ends it for
every reader, and the catalog becomes exactly the rows in the table. That is the normal state of a
fresh box, a local database and CI, because nothing in `app/` seeds the table at startup.

Three views are derived from it:

| View | Filter | Used by |
| --- | --- | --- |
| Every category | none | the admin console |
| Editor set | `active` | the editor's category list and `validate_rows()`, which rejects a saved row whose category is not active |
| Classifier set | `active` and `auto_assign` | the embedding and LLM stages |

Category 6 is active but not auto-assignable: a reviewer may pick it, the classifier never does.
Its document types (daily and SOAP notes) are assigned to category 5, whose description and prompt
cover them.

### Writes seed first

Any admin write that needs a row calls `seed_categories()` first, which writes the constants as rows
if the table is empty and does nothing otherwise. Without it, creating one new category on a fresh
box would end the fallback and collapse the catalog to that single row. `seed_categories()` writes
categories only. The older `seed_catalog()` also writes one summary-prompt row per category, and
those rows would shadow `backend/app/services/prompts.py` forever, so nothing in `app/` calls it
(migration `f1a83b5c60d2` removed such rows where they existed). `GET /api/admin/categories` never
writes: it lists the catalog, which on a table with no rows is the built-in constants, so the admin
page is never empty on a fresh box.

A category added in code reaches a box whose table already has rows only through a migration (see
[How to add or change a category](../how-to/add-or-change-a-category.md)).

### How an edit reaches the classifier

```mermaid
sequenceDiagram
    participant Admin as Admin console
    participant API as api
    participant DB as Postgres
    participant W as segment-worker
    Admin->>API: POST or PATCH /api/admin/categories
    API->>DB: seed_categories(), write the row, commit
    API->>DB: bump_revision() (catalog_meta row 1)
    W->>DB: next classify: read catalog_meta.revision
    Note over W: revision changed
    W->>DB: reload active + auto_assign categories
    Note over W: rebuild LLM catalog text, drop embedding matrix
```

1. Every successful admin write (category create or update, prompt set or revert) increments the
   revision in `catalog_meta` (`catalog.bump_revision()`) and writes an audit row.
2. Each segment-worker process caches the classifier set, the LLM catalog text and the embedding
   matrix. Every catalog read inside `classify()` first reads the current revision on a short
   session (`_refresh_locked()`); when it differs, the process reloads the set and rebuilds the text,
   and the embedding matrix is rebuilt on its next use.
3. Segment-worker processes also clear the cache at startup (`reset_catalog_cache()` in
   `backend/app/worker/__main__.py`).
4. If the database cannot be read, the revision reads as -1 and the classifier falls back to the
   `taxonomy.py` constants, which keeps the cascade usable in unit tests.

No restart or rebuild is needed for a catalog edit. Each job is also stamped with the revision it
started under (`jobs.catalog_revision`).

### What an edit can and cannot change

| Edit | Effect on classification |
| --- | --- |
| Name, description | Changes the LLM's catalog text and the embedding corpus |
| Example titles | Changes the embedding corpus only (the LLM prompt does not list examples) |
| `active` or `auto_assign` off | Removes the category from both votes |
| `summarize_default` | No effect on classification; sets `include` on rows classified into it later |
| Anything | **No effect on the rules.** `_RULES` and `_ADMIN_RULES` are code |

Rules can return any id regardless of the catalog's flags; only the two votes honour
`active`/`auto_assign`. A new category created in the console is therefore reachable only through
the votes, and only when the embedding and LLM agree on it will it be assigned without a flag.

Deactivating a category is refused with 409 while any review row uses it, because `validate_rows()`
accepts only active categories: every document holding such a row would fail to save. Category 11
has no summary prompt of its own and resolves to the general one, and is kept active for the same
reason.

## Design decisions and their reasons

- **Rules first.** A rule costs nothing, needs no model, and gives the same answer on every record.
  Many rules exist for that determinism alone: an unruled title is re-decided by the votes every time
  and was measured coming back with different answers across records (for example a work-status
  form answered four ways over 89 rows before its rule existed).
- **But a rule skips the review flag**, so rules are added only on evidence (a reviewer's direct
  answer, or a measurement over stored titles) and kept narrow. Document types the votes already
  answer consistently, such as "Interdisciplinary Notes" and "Transmittal Note", deliberately have
  no rule and stay pinned as expected failures in the test suite.
- **Two independent votes must agree.** Either vote alone is a guess. Agreement is high confidence;
  anything else is answered and flagged, so weak results reach a human rather than silently landing
  in General.
- **The embedding stage is local**, so that stage sends no record text anywhere.
- **The LLM answer is constrained to the allowed ids**, so it cannot emit an invalid category, and
  runs on the cheapest tier.
- **Category descriptions say what does not belong.** The descriptions of 3 and 14, 10 and 15, 16,
  17 and 100 each end with a sentence pointing the confusable case at the other category. The votes
  read only this text, so those sentences are load-bearing (comments in `taxonomy.py`).
- **Section headings were removed from category 5's examples**, because headings such as "Physical
  Examination" appear in nearly every report and attracted anything with an exam heading.
- **Choices recorded as measured and rejected in the code comments:**
  - Moving rule 8 (category 13) down the list instead of the explicit yield set: impossible to
    express by position (above).
  - Qualifying the follow-up token to "follow-up visit": moved 4 real titles from category 1 to no
    rule at all.
  - Treating every declaration as standalone paperwork: broke two pinned evaluation titles, which is
    what narrowed `_PAPERWORK_ABOUT_A_DOCUMENT` to its trailing "of".
  - Adding emails to `_PAPERWORK_ABOUT_A_DOCUMENT`: fixed one observed row but broke the pinned
    document-beats-wrapper case ("Email Correspondence - QME Report" is a cover page on a report as
    often as it is an email about one).
  - A substring rule for "excerpt": would bury "Medical Record Excerpt - MRI ..." in General.
  - An unanchored referral rule: claimed titles that merely mention a referral.
  - A bare "order" token for category 10: would move ward paperwork into a clinical category.
  - Escalating on one or two pages: measured wrong (above).
- **Rule 17 (category 1) and the follow-up mirror are built from the same constants**, because two
  hand-maintained copies had drifted twice.
- **Several placements were decided in-house** rather than answered by the reviewers (the evaluator
  yield set and the paperwork-about-a-document exception); each is one line to reverse.
- **An editable catalog** (historical record: `legacy/docs/decisions/0006-editable-catalog-admin.md`).
  Categories and summary prompts moved from frozen constants into tables so the business can change
  them without a deploy, with the constants kept as fallback. Still true of that decision: ids are
  immutable numeric strings because they key stored rows; deletion is the soft `active` flag; the
  `auto_assign` flag keeps "the classifier's set" separate from "the editor's set"; a revision bump
  on every edit invalidates the classifier caches and is stamped on jobs; re-processing a document
  replaces its previous summaries. A single admin flag was chosen over role-based access, and a
  config allowlist and file-based overrides were rejected. What changed since: the admin flag is now
  the FastAPI-Users superuser flag, schema changes go through Alembic, and nothing seeds at startup.

## Before you change it

- **Measure a rule change over stored titles first**: how many distinct titles and rows change their
  answer, and which way. The code comments on almost every rule record that number. A rule that
  moves rows out of a summarized category into General loses content invisibly, which is the
  expensive direction.
- **Pin the change** in `backend/tests/test_classification.py` (it stubs the models at the provider
  seam, so it runs without torch). Catalog behaviour is covered by `test_catalog.py` and the admin
  endpoints by `test_admin_api.py`. See [Run the tests](../how-to/run-the-tests.md).
- **Rebuild both backend images.** The cascade runs on `segment-worker` (`mrr-backend-classifier`);
  the `ruled_paperwork` replay runs on `api` (`mrr-backend-web`). Rebuilding only one leaves the two
  answering differently. See [Deploy to the server](../how-to/deploy-to-the-server.md).
- **Existing rows keep their category.** A rule or catalog change affects rows classified afterwards.
  Re-running segmentation re-classifies, but also replaces the document's rows and every reviewer
  correction on them.
- **A `taxonomy.py` edit does not reach a database whose `categories` table has rows** without a
  migration; see [How to add or change a category](../how-to/add-or-change-a-category.md).
- **Check `summarize_default` in the table, not the constants,** before relying on a category's
  default: the live value is whatever the row says.

## Related pages

- [How to add or change a category](../how-to/add-or-change-a-category.md)
- [Segmentation](segmentation.md) - where categorization runs for most rows.
- [Summarization](summarization.md) and
  [How to change a summary prompt or rule](../how-to/change-a-summary-prompt-or-rule.md) - what the
  category selects.
- [Duplicate detection](duplicate-detection.md) - uses the category as one of its signals.
- [HTTP API reference](../reference/http-api.md) - the `/api/admin` routes.
- [Auth and access](auth-and-access.md) - who counts as an admin.
- [Glossary](../reference/glossary.md)
