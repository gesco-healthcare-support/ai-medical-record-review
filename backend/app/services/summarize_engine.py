"""Per-document summarization for the review flow.

Reproduces the legacy per-row behavior (same category prompts, title extraction, decorations).
Callers pass rows + the resolved prompt explicitly, so this service stays DB-free; when the
prompt is omitted it falls back to the hardcoded prompts.py dict (category_11 has none -> the
general prompt, avoiding the historical KeyError).

Model calls go through services.llm, so which vendor answers is a config value rather than an
import. This module no longer names an SDK.
"""

import difflib
import functools
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date as calendar_date

from app.config import get_settings
from app.errors import ContextTooLongError, EmptyExtractionError, is_rate_limited
from app.services import form_boxes
from app.services.deposition_pages import transcript_page_offset
from app.services.house_style import one_paragraph, sentence_case_caps_runs, title_case_labels
from app.services.llm import Part, TextPart, get_provider
from app.services.ocr import (
    extract_condensed_transcript,
    extract_pages_with_report,
    has_condensed_sheets,
)
from app.services.prompts import prompts
from app.services.provenance import fingerprint, summary_prompt_fingerprint
from app.services.rasterise import page_image_parts
from app.services.reporting import parsed_date
from app.services.title_formats import same_format
from app.services.testimony import testimony_span
from app.services.title_places import PLACES
from app.services.summary_verify import (
    audit_prompt,
    readable_issues,
    verify_summary,
)
from app.worker.failures import JobCancelled

logger = logging.getLogger(__name__)

# The header line a human reviewer writes, measured across 812 of 813 entries in ten completed MRR
# deliverables: ALL CAPS, "AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE.". The old prompt inverted
# that order, had no facility slot (so the model put letterhead in the title instead), mandated
# dashes, and banned the comma the credential form needs. Diagnostics get an explicit naming form
# because ~18 of 36 measured category-3 titles named the document class ("Radiology Report") rather
# than the study. The date is NOT here: it is already its own column, as in the human layout.
TITLE_PROMPT = (
    "You extract the header line for ONE medical sub-document. Return exactly one line, in this "
    "order, with the elements separated by a period and a space, and the WHOLE line in capital "
    "letters:\n\n"
    "AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE.\n\n"
    "1. AUTHOR - the person who conducted and signed THIS encounter. Never the referring provider, "
    "never the PATIENT, and never the laboratory director or medical director whose name a "
    "laboratory prints on every report it issues. "
    "Take the name from where it is PRINTED: the typed name beneath or beside the signature, a "
    "physician or provider name field on a form, or the letterhead. A handwritten signature is "
    "NOT the name - never transcribe the strokes of a signature. Where a signature is drawn over "
    "the printed name, read the printed name from the page image, not from garbled OCR. If no "
    "printed name can be read in full, omit the AUTHOR and its credentials rather than write a "
    "fragment or a guess. Write the name, then a comma, "
    'then the credentials with periods, for example "JANE SMITH, M.D." Non-physicians are '
    "included: M.D., D.O., D.C., P.T., R.N., P.A., N.P., PSY.D., L.V.N., O.D., D.D.S.\n"
    "2. FACILITY - the clinic, imaging centre, hospital, laboratory, or practice that produced "
    "the document, read from the LETTERHEAD at the top of the page. The facility's NAME only: "
    "never its street address, suite, city, state, ZIP code, phone or fax number, even though "
    "the letterhead prints them beside the name.\n"
    "   Read the facility from the page IMAGE as well as the OCR text: a logo or a stylised "
    "letterhead is where OCR garbles most, turning the name into broken or run-together letters. "
    "Write the facility as the words printed there; if its name cannot be read in full as real "
    "words, omit the FACILITY rather than write a fragment or a guess.\n"
    '   A SPECIALTY is not a facility: "ORTHOPEDIC SURGERY", "PAIN MANAGEMENT", "INTERNAL '
    'MEDICINE" name what the provider practises, not where. Neither is the site or clinic CODE a '
    "chain prints in the page header to say which of its offices this is - a number in front of a "
    "place name, an airport or district abbreviation, or a branch after the chain's own name. "
    "Write the chain's name on its own.\n"
    "   A stamp added to the photocopy afterwards is NOT the facility. Records-copying, "
    "transcription, billing and bill-review vendors stamp their name, an address and a "
    "received-date or bill/DCN number onto the page; that names who handled the paper, not who "
    "saw the patient. Where such a stamp carries the facility's own name with a department "
    'beside it, keep the facility and drop the department - "VALLEY OCCUPATIONAL HEALTH", never '
    '"VALLEY OCCUPATIONAL HEALTH TRANSCRIPTION".\n'
    "3. DOCUMENT TYPE - what the document IS.\n"
    "   Use the document's OWN heading, complete. Where the heading runs onto a second line, the "
    "second line is part of it: \"PRIMARY TREATING PHYSICIAN'S MED-LEGAL PERMANENT AND STATIONARY "
    'REPORT" is one heading, not "PERMANENT AND STATIONARY REPORT". Do not shorten a heading, '
    "and do not use a section label printed inside the document in place of its heading. The "
    'form\'s CODE or number is not part of its title: write "REQUEST FOR AUTHORIZATION", not '
    '"REQUEST FOR AUTHORIZATION DWC FORM RFA".\n'
    "   For a PROCEDURE, name the procedure the document performs, with its side and level where "
    'they are stated - "RIGHT L3-L4, L4-L5 LUMBAR TRANSFORAMINAL EPIDURAL STEROID INJECTION", '
    'never "PROCEDURE NOTE".\n'
    "   A LABORATORY REPORT - a panel of test results printed with their reference ranges - is "
    "titled LAB RESULTS, whatever the laboratory heads it and whatever tests it reports. Never "
    'the name of a test or panel, and never "LABORATORY REPORT".\n'
    "   For a diagnostic study, name the study, never its class. Use the form "
    "<MODALITY> OF THE <SIDE IF STATED> <BODY PART> <CONTRAST STATUS IF STATED>, for example "
    '"MRI OF THE CERVICAL SPINE WITHOUT CONTRAST", "CT OF THE HEAD WITHOUT CONTRAST", '
    '"X-RAY OF THE LEFT WRIST", "EMG/NCS OF THE UPPER EXTREMITIES". Never "RADIOLOGY REPORT", '
    '"GENERAL RADIOLOGY PROCEDURE", or "DIAGNOSTIC REPORT". Ultrasound and mammogram studies '
    'are named organ-first, for example "THYROID ULTRASOUND".\n'
    "   A DEPOSITION or recorded statement is titled for the person being DEPOSED and for nobody "
    'else: write the whole line as "DEPOSITION OF <NAME>" and omit the AUTHOR and FACILITY '
    "elements entirely. The deponent is the witness who is sworn and answers the questions, named "
    "in the caption or at the start of the examination. The certified shorthand reporter who "
    "signed the transcript is NOT the author, and the court reporting service on the cover page "
    "is NOT the facility: both appear on every deposition, so taking them makes every deposition "
    "title look alike and tells a reviewer nothing about whose testimony it is.\n"
    "   A facility name is NOT a document type. If the top of the page carries only letterhead, "
    "read on for the study or report heading, which often sits above the findings.\n\n"
    "If an element is not stated in the document, omit that element and its separator. Do not "
    'write "UNKNOWN", "UNSPECIFIED", or any placeholder - an absent element is left out, the same '
    "way an absent point is left out of the summary body.\n\n"
    "Never include page numbers or page ranges, dates, or the patient's name. Return only the "
    "line, with no commentary.\n\n"
    # A hint, not a guarantee: the title call has no response_schema, and Gemini does not support
    # maxLength on strings (only enum and format), so a declared bound would be silently ignored.
    # _usable_title is what actually enforces this. Stated here because on 2026-08-14 one row got
    # ~620 characters of prose back, which is what a limit in the prompt discourages.
    "HARD LIMIT: at most 150 characters. One line. Never a sentence, never a paragraph, never an "
    "explanation of what the document contains."
)

# The shared rules, as BLOCKS rather than one string, because they are not all universal. Assembled
# per category by build_preamble: the block reached 4,927 characters, which is 81% of the system
# message for a one-line laboratory summary - so category 14 was being instructed about depositions,
# embedded records reviews, range of motion and pain scales, none of which can apply to it.
#
# Each block states its WHY so it survives edits. Two blocks were reworded to stand ALONE when this
# was split: the diagnostic-verdict rule used to open "That rule does NOT apply..." (referring to the
# normal-findings rule) and the deposition rule used to open "The single-paragraph rule does NOT
# apply...". Under per-category assembly those references can be dropped from the message, leaving a
# dangling "that rule" - so both now say what they mean without pointing at a neighbour.
_FACTUALITY = (
    "CRITICAL FACTUALITY RULES (a medical-legal report depends on these):\n"
    "- Use ONLY information explicitly stated in the text below. Do NOT infer, assume, "
    "extrapolate, or add anything not written - inference is how errors enter the record.\n"
    "- If a detail is absent, OMIT it. Never guess or fill a gap, and never write a point then "
    "say 'not specified'.\n"
    "- Copy dates, percentages, measurements, ratings, and medication names/doses EXACTLY as "
    "written; do not round, convert, or paraphrase a number. Copy a grade or a qualifier the same "
    'way (mild, moderate, trace, "mildly positive", "as current injury" on a diagnosis), and do '
    "NOT add a unit the document does not give.\n"
    "- Keep SEVERITY and TIMING apart. Severity is how bad it is (mild, moderate, severe, a "
    "rating); timing is how often (constant, intermittent, occasional). A document that says one "
    "of each is reporting both, and neither is intensity stated twice.\n"
    "- Spell out an abbreviation whose meaning a reader could mistake, and do NOT copy a typing "
    "error in the document that changes what it says.\n"
    "- Do NOT contradict yourself: every statement must be consistent with the source and with "
    "your other statements.\n"
    "- If the text is illegible, ambiguous, or internally contradictory, omit that point rather "
    "than resolving it by guessing.\n"
    # THE ONE SUMMARY ERROR THE REVIEWER CALLS MOST SERIOUS, 2026-12-22: "the summary states
    # something that did not happen". Twice in 41 summaries - a patient who ASKED for repeat
    # injections was reported as having had them, and a request for the RESULTS of an EMG already
    # done was reported as an order for a new one. Both read as faithful: the words are on the
    # page, in a different tense or a different section.
    "- Keep these apart and never report one as another: PERFORMED at this visit, RECOMMENDED, "
    "REQUESTED, SCHEDULED, and COMPLETED EARLIER. Report a procedure, test or treatment as "
    "performed only where the document records that it was done AT THIS VISIT. A patient wanting "
    "one, or agreeing to one, is not one being done. Asking for the RESULTS of a test already "
    "done is not ordering a new test.\n\n"
)

# Content scope lives here, once, so a category prompt only has to name its own points.
# Measured against 55 eData deliverables (2115 entries): the length gap is per-category, not uniform -
# labs 25x, diagnostic studies 4.3x, therapy notes 3.3x, treating reports 2.4x, while medico-legal
# evaluations and depositions run SHORTER than the human convention. A corpus-wide median must not be
# used as a target: a quarter of the corpus is labs, forms and one-line impressions.
#
# The employer/occupation carve-out was removed on measured evidence: the human corpus confines both
# to WCAB filings (51%/39%) and comprehensive evaluations (40%/25%), and uses them in 1% of treating
# notes and 0% of imaging, therapy and lab entries. Categories 2 and 7 name them directly.
_CONTENT_HEADER = "CONTENT RULES (what belongs in the summary):\n"

_C_POINT_SCOPE = (
    "- Include a point ONLY if the category rules below name it for this document type. Do not "
    "add a point the rules do not list, however relevant it looks - unrequested detail is the "
    "main reason summaries run long.\n"
)

# A form prints its choices - treatments, body parts, complaints, restrictions - each beside a box,
# and only the marked ones were chosen. The OCR text keeps every printed choice and loses the marks,
# so a summary read off the text reports options nobody ticked. The senior reviewer's report of
# 2026-11-06, a therapy SOAP form with two procedures ticked: the delivered summary listed five,
# three of them with empty boxes, "and it comes up somewhat frequently" on checkbox forms. The
# images the body call is sent are the only place a mark can be seen, which the rule says, and a
# choice whose mark cannot be made out is left out under the factuality rule's "omit rather than
# guess". Forms are not one category's (PR-2 work status, therapy notes, RFAs, intake questionnaires
# and legal forms all print boxes), so every category gets it - but ONLY with SUMMARY_FORM_MARKS on
# (`build_preamble(marked_choices=)`). On its own it did not fix the report: on the live box on
# 2026-11-09 it took the reported row from three unticked procedures to two, in 3 of 3 runs, because
# at the body's image size the model cannot see which boxes are ticked (`_form_marks_parts`). Its
# audit counterpart is `summary_verify.VERIFY_PROMPT_FORM_CHOICES`, which is gated the same way.
_C_MARKED_CHOICES = (
    "- On a FORM that prints a list of choices with a box, circle, or blank beside each - "
    "treatments, procedures, body parts, complaints, restrictions, yes/no questions - report ONLY "
    "the choices that are MARKED: checked, ticked, crossed, filled in, circled, or written in. A "
    "choice whose box is empty was NOT selected: leave it out, however relevant it looks. The OCR "
    "text prints every choice on the form whether or not it is marked, so a choice appearing in "
    "the OCR text is not evidence that it was selected. Tell which are marked from the page "
    "images, and leave out any choice whose mark you cannot make out.\n"
)

# Widened 2026-07-31 on tester feedback. The four banned words ("normal, negative, unremarkable,
# within normal limits") missed three things a reviewer counts as the same noise, both current-build
# examples being exactly these archetypes: "He denied anterior pressure, chest tightness, fever, or
# chills" and "**Physical Exam**: The genitalia/rectal exam was refused". An absence is not a normal
# finding, so the old wording was literally silent on it.
#
# The second paragraph is load-bearing, not restatement: build_preamble sends this block and _C_VERDICT
# to disjoint category sets EXCEPT for an unknown id, which receives BOTH. Without the carve-out a new
# category would be told to omit inconclusive results by one block and to report them by the next, and
# emptying out imaging summaries is the exact regression PR #55 was written to fix.
_C_NORMAL_FINDINGS = (
    "- An EXAMINATION is reported as the document records it, the findings it records as normal "
    "alongside the abnormal ones: a normal gait, full strength, intact sensation, normal reflexes, "
    'an unremarkable inspection. A normal examination finding stated as an absence ("no scars or '
    'bruising", "no tenderness") is a finding and is reported too. Only what the document actually '
    "records is reported; a part it does not examine is not called normal.\n"
    "- Report positive and abnormal findings only when describing a HISTORY or a clinical "
    "ASSESSMENT, and omit what those record as normal, negative, unremarkable, or within normal "
    "limits. The same applies to three things that are not findings at all: an explicit ABSENCE "
    'stated against a point of the history ("no known allergies", "denies fever or chills") - '
    "carry such a point only when there is something to report; a test, examination, or treatment "
    "that was REFUSED, declined, deferred, or not performed; and a result the document itself "
    "calls INCONCLUSIVE or non-diagnostic.\n"
    "- That omission governs histories and assessments ONLY. Where another rule asks "
    "for the impression, result, or verdict of a diagnostic study or a laboratory or test result, "
    "that rule wins and the verdict is reported as written, even when it is normal, negative, or "
    "inconclusive.\n"
)

# WHAT A VISIT DOCUMENTS, 2026-12-22. The senior reviewer proofread three records on our model and
# corrected 36 of 41 summaries; his changelog ranks this first, at 26 of those 41. The summaries were
# faithful and short: what they left out was documented - test results reviewed at the visit, normal
# examination findings, the improvement the patient reported, current medications, past surgeries,
# referrals and follow-up, and the requests on the Request for Authorization filed with the visit.
# "Include normal exam findings, reported improvement, current medications and follow-up for each
# visit."
#
# It is a CHECKLIST rather than a list of points, and the difference is load-bearing: `_C_POINT_SCOPE`
# forbids adding a point the category rules do not name, and that rule stands. These items belong
# under the points the category already asks for - a reviewed MRI under the diagnostic or plan point,
# a medication under the plan, an improvement under the history. The closing sentence is what keeps
# the checklist from becoming a list of empty headings: an item the report does not document is not
# mentioned, the same way an absent point is left out.
_C_VISIT_DETAILS = (
    "- Before finishing, check the document for each item below and include every one it "
    "documents, under the point the category rules already ask for. Do NOT mention an item the "
    "document does not document, and do NOT add a point of its own for it: the results of "
    "x-rays, MRIs, EMGs, nerve studies and laboratory tests reviewed at this visit, with their "
    "dates; the improvement the patient reports, with its percentage; current and newly "
    "prescribed medications; past surgeries, with their dates; referrals, the follow-up interval "
    "and the tests planned; and everything a Request for Authorization filed with this visit asks "
    "for, which belongs in the treatment plan.\n"
)

# A permanent and stationary report is the one that settles the claim, so the six things it is
# written to state are the six a summary of it must carry. The reviewer's example left out the
# MMI/P&S status, causation and the reasoning behind the apportionment: "A PR-4 / P&S summary must
# state MMI/P&S status, causation, apportionment with its reasoning and all future medical care."
_C_PERMANENT_AND_STATIONARY = (
    "- When the document is a PR-4 or states that the patient is permanent and stationary or at "
    "maximum medical improvement, always state: the MMI or P&S status and its date; causation; "
    "impairment with the method and the percentages; apportionment WITH the reasoning the "
    "document gives for it; the work restrictions; and all future medical care.\n"
)

# Categories 2, 12 and 13 are the comprehensive and medico-legal reports, the ones written to stand
# on their own. Twice in one day a summary of one left out the prior injuries and the studies the
# report itself lists: "Category 2, 12 and 13 summaries must mention prior injuries and diagnostic
# tests when the report includes them." The exception is the reviewer's own, from the same log: a
# physician's review of records "must say whose findings are being reported and include the
# reviewing doctor's own comments", and is summarized under a Discussion point rather than these two.
_C_PRIOR_AND_STUDIES = (
    "- When the document reports them, give the patient's prior injuries and prior medical history "
    'under a "Prior medical history" point, and the diagnostic studies it reports or lists under a '
    '"Diagnostic testing" point, each with its date and its findings. A document that is a review '
    "of another doctor's records instead names whose findings it reports and carries the reviewing "
    'doctor\'s own comments under a "Discussion" point.\n'
)

# WORK STATUS, 2026-12-22. Nine of 41 summaries. The point was filled from the history, from another
# doctor's earlier opinion, or from something that is not a work status at all - an employer ("Working
# for company"), a follow-up instruction, and the placeholder "Not specified", which the factuality
# rules already forbid and which arrived here all the same. "RTC" (return to clinic) was read as
# return to work. The reviewer: "Take work status from the disability status section of the current
# visit, not from the history or another doctor's earlier opinion."
_C_WORK_STATUS = (
    "- Take the work status ONLY from the disability or work status section of THIS visit, never "
    "from the history, from an earlier visit, or from another doctor's opinion the document "
    "recounts. Give the permanent and stationary status with its date, the restrictions, and any "
    "date the disability ends. An employer, a job title and a follow-up instruction are NOT a work "
    'status, and "RTC" means return to clinic, not return to work. When this visit states no work '
    "status, leave the point out rather than writing that it is not specified.\n"
)

# EACH SIDE AND EACH BODY PART, 2026-12-22. Five of 41 summaries: one improvement percentage given
# for both knees where the document gives 90% for the right and 60% for the left; a general
# description of the patient's pain attached to one shoulder; relief reported for three injections
# where the document reports it for one. "When the source gives a separate percentage for each side,
# keep each side with its own number" and "Do not assign a general complaint to one body part."
_C_EACH_SIDE = (
    "- Where the document gives a separate measurement, percentage, finding or result for each "
    "side or for each body part, report each one with the side or part it belongs to. Do not "
    "combine them into one figure, do not carry a statement about one body part over to another, "
    "and do not attach a general statement to a particular body part.\n"
)


# Stands alone deliberately: it used to open "That rule does NOT apply...", which dangles once the
# normal-findings rule is not sent to this category.
_C_VERDICT = (
    "- For the conclusion of a diagnostic study or a laboratory or test result, report the "
    "impression, result, or verdict exactly as stated EVEN WHEN it is normal, negative, or "
    "unremarkable. For those documents the verdict IS the content, and omitting it leaves the "
    "summary empty.\n"
)

# A FINDING UPDATED IN PLACE, AND A VISIT BY TELEPHONE, 2026-12-22. Eight of 41 summaries reported
# an earlier visit's findings as this visit's. Two shapes beyond the reprinted entry the date block
# already rejects: a chart that writes "old --> new" over the previous value, where the summary gave
# the old value or both; and a telephone or video visit whose note carries the last in-person
# examination forward, reported as if examined that day. "When a note shows old finding --> new
# finding, report the new finding"; "Do not report exam findings that the note says are from a prior
# visit."
_C_UPDATED_FINDINGS = (
    "- Where the document updates a finding in place - an arrow, a strike-through, or an old value "
    'beside a new one ("++ --> +") - report the NEW finding only.\n'
    "- Where the document is a TELEPHONE or VIDEO visit, say that the examination was limited by "
    "it and give only what was found that day. Examination findings the note itself attributes to "
    "an earlier visit are not this visit's, however they are laid out.\n"
)

_C_EMBEDDED_REVIEW = (
    "- If the document contains a review of earlier medical records inside it, record that the "
    "review is present and take from it only the diagnostic studies it reports. Never summarize "
    "the embedded review in whole - it restates records that are summarized in their own right "
    "elsewhere in the set.\n"
)

# Widened 2026-12-22: a WCAB application lists the body parts claimed by the Board's own numeric
# codes ("842", "870", "999") beside or instead of their names, and a summary copied the numbers.
# They are not billing codes, so the rule as written did not reach them. "Give application body
# parts in plain words, without the code numbers."
_C_CODES = (
    "- Do NOT write ICD, CPT, or other billing codes, even when the document lists them, and do "
    "NOT write the numeric code a form gives for a body part, a condition or a claim: name the "
    "thing in the words the document prints beside the code, and where it prints none, leave the "
    "item out rather than writing a bare number.\n"
)

# What a Request for Authorization asks for, category 10 only, under its own heading. A reviewer
# reported on 2026-12-03 that the request sometimes comes out as a plain sentence after the
# diagnoses, or with no bold heading at all - mostly on Gemini, once on our own model - while
# another form of the same record came out right. The category prompt names the point (b,
# Service/Good Requested), but all three of its examples wrote the request as plain text:
# "Requested twelve sessions ..." after the diagnoses, twice, and once with no heading at all; a
# model follows an example over a list. The examples now carry the heading, and this block says it
# where a deployment's own prompt row shadows `prompts.py`. It sits before `_C_RFA_RESPONSE`, whose
# point ends the summary.
RFA_REQUEST_LABEL = "Service/Good Requested"
_C_RFA_REQUEST = (
    "- A Request for Authorization asks for something: a treatment, test, referral, medication or "
    "piece of equipment. Write what it asks for under its own "
    f"**{RFA_REQUEST_LABEL}** point, after the diagnoses, in the form's own words, for example "
    f"**Diagnoses**: Right carpal tunnel syndrome. **{RFA_REQUEST_LABEL}**: EMG/NCS of the right "
    "upper extremity. Never write the request as a plain sentence inside or after another point, "
    "and never leave it without its heading, even when it is the only point.\n"
)

# The answer printed on a Request for Authorization, category 10 only. The state form (DWC Form
# RFA) ends with a "Claims Administrator/Utilization Review Organization (URO) Response" section:
# boxes for Approved, Denied or modified and Delay, two more for a request previously denied and
# disputed liability, then an authorization number, a date and a signature. The senior reviewer
# asked on 2026-11-18 that the summary say whether the request was approved or denied when that
# section is filled in - "it can be hard to tell at first glance" - and preferred that to filing
# such a form as a utilization review (15), which reviewers would only swap back to 10. The marks
# are check boxes, so the OCR text prints every choice whether or not it is marked: the point is
# read from the page images, and left out when no box is marked or the mark cannot be made out.
# Its audit counterpart is that a category-10 audit reads the page images too
# (`_audit_from_the_pages`): the text alone can neither confirm the mark nor tell a misread one.
# Also named as point d in the category-10 prompt (`prompts.py`); this block carries it even where
# a deployment's own prompt row shadows that file.
RFA_RESPONSE_LABEL = "Utilization Review"
_C_RFA_RESPONSE = (
    "- A Request for Authorization form ends with a RESPONSE section for the claims "
    "administrator or utilization review: boxes for Approved, Denied or modified, and Delay (and "
    "for a request previously denied or liability disputed), with a date, an authorization number "
    "and a signature. When a box in that section is MARKED, end the summary with a "
    f"**{RFA_RESPONSE_LABEL}** point giving the marked choice in the form's own words and the date "
    f"written in that section, for example **{RFA_RESPONSE_LABEL}**: Denied or modified on "
    "03/14/2025. The OCR text prints every box whether or not it is marked, so tell which one is "
    "marked from the page images. When no box in that section is marked, or you cannot make out "
    "which one is, write nothing about the response.\n"
)

# Height and weight ONLY, deliberately. Measured on the 55-deliverable human corpus (2115 entries): a
# stated height appears once and a weight 8 times, so omitting them is safe. Adrian scoped this to
# those two on 2026-07-30 and reserved the other vitals for a later call, so the rule must not creep:
# blood pressure, pulse, respiration, temperature and oxygen saturation stay at the model's
# discretion. BMI is excluded outright - it appears 52 times in that corpus and EVERY occurrence is a
# numbered DIAGNOSIS ("6. BMI 42.5, severe obesity equivalent"), so a rule that swept it up would
# start deleting diagnoses.
_C_VITALS = (
    "- Do NOT report the patient's height or weight. They are recorded at nearly every encounter and "
    "belong in none of these summaries. This covers height and weight ONLY: other vital signs are "
    "left to your judgement, and BMI is not restricted - where the document states a BMI as a "
    "diagnosis, keep it.\n"
)

_C_PAIN = (
    "- For pain, give frequency, intensity on the scale the document uses, and location, and "
    "nothing else. Do not add qualitative descriptors, and never state intensity twice - write "
    '"6/10", not "moderate 6/10". The common failure is a list of quality words in front of the '
    'word pain: write "constant right wrist pain rated 6/10", NEVER "frequent, sharp, stabbing, '
    'aching, dull pain rated 6/10". Keep frequency (constant, intermittent, occasional, frequent); '
    "drop quality (sharp, dull, aching, stabbing, throbbing, burning, cramping, shooting).\n"
)

# The human corpus describes range of motion qualitatively 473 times and quotes degrees only 31 times,
# so a bare measurement is not what a reader expects. The reference-range fallback is a DELIBERATE and
# narrowly-bounded exception to the no-inference rule (Adrian's call, 2026-07-30): normal joint ranges
# are textbook reference values, not a claim about this patient. It must stay the only exception, and
# it must never change the measured number.
_C_RANGE_OF_MOTION = (
    "- Range of motion: a bare measurement does not tell the reader whether the joint moves. Say "
    "whether it is reduced. Use the document's own word when it gives one (decreased, limited, "
    "restricted, within normal limits). When the document prints a normal value beside the "
    'measurement ("flexion 40/60"), state the comparison from those two numbers. Only when the '
    "document gives neither, compare the measurement against the standard normal range for that "
    "joint and motion and say whether it is reduced, normal, or increased, taking the normal value "
    "from the AMA Guides to the Evaluation of Permanent Impairment, Fifth Edition. Reference "
    "ranges for joints are the ONE exception to the no-inference rule above, because they are "
    "textbook values rather than a statement about this patient; keep the measured value exactly "
    "as written either way, and never replace a number with a word.\n"
    "- Do NOT call a measurement reduced when it is NOT below normal. A measurement at or above "
    "the normal value is normal, whatever the neighbouring measurements do, and a document that "
    "describes a motion as painful without measuring it and without calling it limited gives you "
    '"painful", not "reduced".\n'
)

_FORMAT_HEADER = (
    "FORMATTING (STRICT - overrides any layout instruction in the category rules below):\n"
)

_F_ONE_PARAGRAPH = (
    "- Write the ENTIRE summary as ONE continuous paragraph. Do NOT use line breaks, blank lines, "
    "bullet points, or numbered lists to separate points; when the rules below organize the content "
    "into named points or sections, run those points together inline in one single paragraph.\n"
)

# Depositions are the one exception to the single-paragraph rule: a transcript is summarized in page
# groups, so collapsing it into one paragraph would destroy the format rather than tidy it. Stands
# alone - it used to be phrased as an exception to the paragraph rule, which is not sent here at all.
#
# THE HUMAN CONVENTION IS ONE PAGE PER PARAGRAPH, NOT THREE. Measured twice: the median gap between
# referenced pages is 1 (978 transitions), and re-measured 2026-08-06 across all 55 converted human
# deliverables, 941 of 1,276 summary lines open with "On page N, lines A to B" while exactly ONE cites
# a page RANGE. Three-page grouping was Adrian's instruction (2026-08-06), made with that
# measurement in front of him.
#
# TEN pages since 2026-09-25, on the senior reviewer's own instruction after reading delivered
# depositions: "it needs to be broken up into multiple paragraphs like our current depos are, every
# 10 pages or so." Part of what he saw was the linked PDF flattening every line break into one block
# (fixed in `reporting.entry_body_segments`), but the paragraph size is his to set, and he set it.
_F_DEPOSITION = (
    "- Summarize this transcript in GROUPS OF TEN consecutive pages, one paragraph per group, each "
    "beginning with the range of pages it covers. Do NOT merge the groups into one paragraph and do "
    "NOT write one paragraph per page: the grouping is what a reader relies on to locate testimony.\n"
)

# A page can hold several separate visits under one heading, each with its own date - a sheet of daily
# therapy or acupuncture notes, the case the reviewers raised on 2026-10-15 - and they asked for each
# visit to be its own entry in the report. Identification cannot split the page (a row is whole
# pages, and two rows may not share one), so the summary call marks each visit and `split_visits`
# cuts the body there; every visit then becomes its own summary with its own date.
#
# The marker is a line of its own, and the one-paragraph rule is restated as applying to each visit,
# because `house_style.one_paragraph` runs after the split and would otherwise erase the line breaks
# the split reads. The excluded dates are named because a single visit's note routinely MENTIONS
# others - the injury, the last visit, the next appointment - and those must not each become a visit.
#
# WHICH date is a visit's own is the reviewers' answer of 2026-10-28, asked about hand-filled forms
# that carry several dates: "It would be the date of the visit." So the mark's date is the day the
# visit took place, and the dates a sheet also carries - its signature, print, fax or received
# stamp, the injury - are named as NOT it; on a hand-filled sheet that lists several dates, the one
# to take is the date of the visit the sheet records. This block is the only place the summary call
# chooses an entry's date: a row of one visit keeps the date segmentation gave it (`d`), and that
# prompt is not changed here - a segmentation prompt change needs a measurement first.
VISIT_MARKER = "VISIT:"
_F_SEPARATE_VISITS = (
    "- If these pages record SEVERAL SEPARATE VISITS or sessions, each with its own date (for "
    "example a sheet of daily treatment notes), summarize each visit on its own: begin each visit "
    f"on a new line with `{VISIT_MARKER} MM/DD/YYYY` giving that visit's date, then write that "
    "visit's summary under it as one paragraph, and order the visits by date. A visit's date is "
    "the date of the visit - the day the encounter took place - not the date the sheet was signed, "
    "printed, faxed or received; on a hand-filled sheet that lists several dates, it is the date "
    "of the visit that sheet records. Take a visit's year from the page when the entry itself "
    "omits it. A date the document only MENTIONS - the date of injury, an earlier visit, a next "
    "appointment, the date a form was printed or faxed - is not a visit. When the pages record ONE "
    f"visit, write no {VISIT_MARKER} line at all.\n"
)

# A page can also report several STUDIES done on ONE day - a radiology report with X-rays of three
# body parts, each with its own impression. The senior reviewer asked (2026-12-04) for each study to
# be its own summary "even if they are on the same date": the visit split above cuts only where the
# date changes, so studies of one date stayed one summary. A diagnostic study (category 3) is told
# to mark each STUDY instead, with its date AND its name, and its body is cut wherever the two
# differ (`split_studies`). Each study is then titled for itself (`_study_title`): a study's summary
# is its findings and impression alone, so three summaries under one title could not be told apart.
# Several views of one body part, and one study reported in several sections, stay one study, and a
# study the report only compares with is none - the same rule as a date the visit split must not
# take for a visit.
STUDY_MARKER = "STUDY:"
_F_SEPARATE_STUDIES = (
    "- If these pages report SEVERAL SEPARATE STUDIES - each its own examination with its own "
    "findings or impression, for example X-rays of three body parts on one report, or studies "
    "done on different days - summarize each study on its own, EVEN WHEN THEY SHARE A DATE: begin "
    f"each study on a new line with `{STUDY_MARKER} MM/DD/YYYY | NAME OF THE STUDY`, giving the "
    "date the study was performed and the study named as <MODALITY> OF THE <SIDE IF STATED> "
    "<BODY PART> <CONTRAST STATUS IF STATED>, for example "
    f"`{STUDY_MARKER} 06/19/2025 | X-RAY OF THE RIGHT SHOULDER`, then write that study's summary "
    "on the next line as one paragraph. Order the studies by date, and the studies of one date in "
    "the order the pages report them. A study's date is the day it was performed, not the date "
    "the report was signed, printed, faxed or received; take a study's year from the page when "
    "the entry itself omits it. Several views of one body part, and one study reported in several "
    "sections, are ONE study. A study the report only MENTIONS - a prior study it compares with, "
    "an earlier or a planned study - is not a study of its own. When the pages report ONE study, "
    f"write no {STUDY_MARKER} line at all.\n"
)

_F_BOLD = (
    "- Bold ONLY the short point/section labels, e.g. **Subjective Complaints**, **Diagnoses**, "
    "**Work Status**. Do NOT bold the text that follows a label, and NEVER bold a whole sentence, a "
    "whole point, or the entire summary - bolding everything makes the emphasis meaningless.\n"
)

# The two house rules in summary_verify that are CORRECTION-ONLY: rule 3 (capitalisation) and rule 4
# (range of motion). Neither can ever justify a bold point heading ceasing to exist, which is what
# makes them the exact set the guard below acts on.
#
# `vitals` and `pain_descriptor` are deliberately NOT here even though they read as equally cosmetic:
# house rule 1 removes height and weight and rule 2 removes pain quality words, so either can
# legitimately empty a point and take its heading with it. Blocking those would suppress a correct fix.
_CORRECTION_ONLY_ISSUES = frozenset({"capitalization", "range_of_motion"})

# The audit's name for a claim the source does not support. Named rather than inlined because the
# ceiling and any later guard must exempt the SAME type - a second spelling here is a fabrication
# fix silently blocked.
_FABRICATION_ISSUE = "unsupported"


def _bold_span_count(text: str) -> int:
    """How many `**...**` spans a body carries.

    Spans, not `**` occurrences: an unbalanced marker would otherwise inflate the count and make a
    heading look present when it is not.
    """
    return len(re.findall(r"\*\*(.+?)\*\*", text or ""))


def _rewrite_shape(raw: str, fixed: str) -> str:
    """Two sizes for a REJECTED rewrite's log line: characters and bold headings, rewrite and raw.

    Counts only, never text. Asked for on #348: a rejected rewrite leaves no trace (verified_text
    stays None by design), so without its shape nobody could tell "the audit returned the title"
    from "the audit returned a short real correction" except by anecdote - on either model.
    """
    return (
        f"rewrite {len(fixed or '')} chars / {_bold_span_count(fixed)} headings, "
        f"raw {len(raw or '')} chars / {_bold_span_count(raw)} headings"
    )


# The two issue types that make the audit DELETE content rather than correct it.
_CONTENT_ISSUES = frozenset({"unsupported", "contradiction"})
# A number as the keep-content check counts it: digits, optionally joined by "." or "/" (a date,
# a dose, 5/5 strength), optionally a percentage. The same pattern the measurement used.
_NUMBER = re.compile(r"\d+(?:[./]\d+)*%?")


def _numbers(text: str | None) -> set[str]:
    return set(_NUMBER.findall((text or "").replace("**", "")))


def _would_delete_content_on_our_model(
    issue_types: set[str], draft: str, rewrite: str, source_text: str, confirm=None
) -> bool:
    """True when `VLLM_AUDIT_KEEPS_CONTENT` keeps the draft over the audit's rewrite.

    Only on our model, and only when the audit named an issue it answers by deleting content. Even
    then the rewrite wins when the numbers it deletes are mostly NOT in the source text - that is
    the audit cleaning an invention, and on a runaway draft (a looping list of numbers no page
    carries) it is the only thing that cuts it back. When the deleted numbers are at least as often
    ON the pages, or it deletes none, the draft ships. See config.vllm_audit_keeps_content.

    ``confirm``, when given (`VLLM_AUDIT_IMAGE_CHECK`), is asked only when the text alone would let
    the rewrite win: it receives the deleted numbers the OCR text does not carry and returns those
    the page IMAGES show. A handwritten number is missing from the OCR, not from the page, so a
    confirmed one counts as on the pages. See config.vllm_audit_image_check.
    """
    settings = get_settings()
    if not (
        settings.vllm_audit_keeps_content
        and settings.backend_for("summarize") == "vllm"
        and issue_types & _CONTENT_ISSUES
    ):
        return False
    deleted = _numbers(draft) - _numbers(rewrite)
    source = (source_text or "").replace(" ", "")
    on_pages = {number for number in deleted if number in source}
    if confirm is not None and len(on_pages) < len(deleted) - len(on_pages):
        on_pages |= set(confirm(deleted - on_pages)) & deleted
    return len(on_pages) >= len(deleted) - len(on_pages)


# The image check's question and its reply shape. Asked as a list of only the deleted numbers ("which
# of these are written here") the model named 72-75% of them, but also 23-32% of made-up numbers
# asked the same way, so it could not tell a reading from an invention (2026-10-27). Mixed into ONE
# list with a near miss of each (the same number, its last digit moved by one) and answered
# true/false per value, it said true to 74% of the deleted numbers on hand-filled rows and 81% on
# typed ones, but to 7% and 2% of the near misses (mrr-training scripts/hw_imagecheck_mixed.py,
# 2026-10-28, the 253 rewrites of the two large-record sets). A call that says true to any near
# miss confirms nothing.
_ON_THE_PAGE_SYSTEM = (
    "You check whether values are written on pages of a medical document. Some of it is handwritten "
    "or filled in by hand. Some of the values you are given are NOT on the pages. Answer true only for "
    "a value you can see written on the pages, in print or in handwriting, exactly as given."
)
_ON_THE_PAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "answers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"value": {"type": "string"}, "written": {"type": "boolean"}},
                "required": ["value", "written"],
            },
        }
    },
    "required": ["answers"],
}


def _near_miss(value: str, taken: set[str]) -> str | None:
    """``value`` with its last digit moved by one: a made-up control the image check must answer
    false for. None when both neighbours are themselves values being asked."""
    last = max((i for i, ch in enumerate(value) if ch.isdigit()), default=None)
    if last is None:
        return None
    for step in (1, -1):
        digit = int(value[last]) + step
        if 0 <= digit <= 9:
            control = f"{value[:last]}{digit}{value[last + 1 :]}"
            if control not in taken:
                return control
    return None


def _mixed(values) -> list[str]:
    """``values`` in an order that interleaves the real ones and their controls without sorting a
    number next to its own near miss - a stable keyed hash, so a row always asks the same way."""
    return sorted(values, key=lambda v: hashlib.blake2b(v.encode(), digest_size=8).digest())


def _image_confirmer(audit_model, pdf_path, row):
    """The image check `_would_delete_content_on_our_model` may ask, or None when it is off.

    A callable rather than a flag, so the rule asks only when its text-only count would let the
    rewrite win - one extra call for those rows, none for the rest. See config.vllm_audit_image_check.
    """
    if not get_settings().vllm_audit_image_check:
        return None
    return lambda numbers: _numbers_on_the_page(audit_model, pdf_path, row, numbers)


def _numbers_on_the_page(audit_model, pdf_path, row, numbers) -> set[str]:
    """Which of ``numbers`` the audit model sees written on the row's page images.

    The images are the body's own (`page_image_parts`, the first `summary_image_max_pages` pages), so
    the check sees exactly what the summary was written from. Each number is asked beside a made-up
    near miss of it (`_near_miss`), all in one list, true/false per value; a reply that says a near
    miss is written confirms nothing. Any failure - no PDF, a render error, a reply that is not the
    expected JSON - confirms nothing too, which leaves today's text-only rule in charge: the check can
    only ever keep a draft the text alone would have kept or one whose numbers it saw, never ship
    more than today on its own failure.
    """
    asked = set(numbers)
    if not asked or not pdf_path:
        return set()
    controls = {c for c in (_near_miss(v, asked) for v in sorted(asked)) if c}
    if not controls:
        return set()
    listing = _mixed(asked | controls)
    try:
        parts = page_image_parts(
            pdf_path, row["start"], row["end"], get_settings().summary_image_max_pages
        )
        response = get_provider().generate_structured(
            model=audit_model,
            system=_ON_THE_PAGE_SYSTEM,
            parts=[
                *parts,
                TextPart(
                    "For EACH value below, answer whether that exact value is written on the pages "
                    "above (true) or not (false). One answer per value, in the same order:\n"
                    + "\n".join(listing)
                ),
            ],
            schema=_ON_THE_PAGE_SCHEMA,
            temperature=0.0,
            stage="summarize",
            max_output_tokens=64 + 24 * len(listing),
        )
        written = _written(response.text)
    except Exception:  # noqa: BLE001 - a failed check confirms nothing; today's rule then decides
        logger.warning(
            "image check failed for pages %s-%s; the text-only rule decides",
            row["start"],
            row["end"],
            exc_info=True,
        )
        return set()
    if written & controls:
        logger.info(
            "image check for pages %s-%s said a made-up value is written; it confirms nothing",
            row["start"],
            row["end"],
        )
        return set()
    return written & asked


def _written(reply) -> set[str]:
    """The values an image-check reply answered ``written: true`` for."""
    answers = json.loads(reply or "{}").get("answers") or []
    return {
        str(a.get("value", "")).strip()
        for a in answers
        if isinstance(a, dict) and a.get("written") is True
    }


# A SECOND LOOK FOR A BIG CUT (SUMMARY_AUDIT_PAGE_RECHECK, both models). The audit reads only the
# row's OCR text, while the summary was written from the page images too; where the OCR lost text
# - the cells of a form's table, handwriting - the audit takes what the draft read from the page
# for an invention and deletes it. The senior reviewer reported it on a Request for Authorization
# (2026-11-16): the draft named four diagnoses, physical therapy and an FCE; the OCR held the
# table's printed headings and almost none of its typed cells; the audit cut 200 characters to 32
# and the reviewer retyped them. Read-only on the live box (Gemini, summaries since 2026-10-01), an
# audit cut more than half of 194 of 14,808 summaries, 21 of 673 Requests for Authorization; in
# nearly all the words it removed were not in the OCR text either - an OCR loss or a real
# invention, which the text alone cannot tell apart and the pages can. So only such a cut is asked
# again, with the pages.
#
# The share of the draft a rewrite must fall under to be asked again.
_BIG_CUT = 0.5
_SPACE_RUN = re.compile(r"\s+")


def _plain_length(text: str | None) -> int:
    """Length of a body without its bold markers and with runs of white space as one space."""
    return len(_SPACE_RUN.sub(" ", (text or "").replace("**", "")).strip())


def _cuts_most_of_it(result: dict, summary: str) -> bool:
    """True when a completed audit names an unsupported or contradicted statement and its rewrite
    keeps less than `_BIG_CUT` of the draft."""
    if not (result.get("ok") and result.get("issues")):
        return False
    types = {str(i.get("type") or "") for i in result["issues"] if isinstance(i, dict)}
    if not types & _CONTENT_ISSUES:
        return False
    return _plain_length(result.get("fixed_text")) < _BIG_CUT * _plain_length(summary)


def _audit_images(pdf_path, row) -> list | None:
    """The row's page images for the audit - the body's own (`page_image_parts`, the first
    `summary_image_max_pages` pages) - or None when they cannot be rendered, which is logged. A
    reviewer's Stop (`JobCancelled`) propagates."""
    try:
        return page_image_parts(
            pdf_path, row["start"], row["end"], get_settings().summary_image_max_pages
        )
    except JobCancelled:
        raise
    except Exception:  # noqa: BLE001 - without the pages the text-only audit stands
        logger.warning(
            "the pages %s-%s could not be rendered for the summary audit; it reads the text alone",
            row["start"],
            row["end"],
            exc_info=True,
        )
        return None


# A REQUEST FOR AUTHORIZATION IS AUDITED WITH ITS PAGES from the first look (category 10, under the
# same SUMMARY_AUDIT_PAGE_RECHECK). It is a form: its diagnoses and requested services sit in table
# cells the OCR text loses (the report behind the second look above), and the answer printed at its
# foot is a marked check box (`_C_RFA_RESPONSE`) that the text cannot show at all - read against
# the text alone, the audit could neither confirm the box the summary names nor catch a misread
# one. The forms are short, so the images cost little. If that audit does not complete, the text-
# only audit runs as before.
def _audit_from_the_pages(audit, pdf_path, row) -> dict | None:
    """The audit asked with the row's page images, for a `_RFA_CATEGORIES` row with
    SUMMARY_AUDIT_PAGE_RECHECK on; None otherwise, or when the pages cannot be rendered or that
    audit does not complete - the caller then asks with the text alone."""
    if not (get_settings().summary_audit_page_recheck and pdf_path):
        return None
    if str(row["category"]) not in _RFA_CATEGORIES:
        return None
    images = _audit_images(pdf_path, row)
    if not images:
        return None
    result = audit(images=images)
    if result.get("ok"):
        return result
    logger.warning(
        "summary audit of pages %s-%s with the page images did not complete; asking with the "
        "text alone",
        row["start"],
        row["end"],
    )
    return None


def _audit_against_the_pages(result: dict, audit, pdf_path, row, summary: str) -> dict:
    """The audit's answer, or - with SUMMARY_AUDIT_PAGE_RECHECK on and an answer that cuts most of
    the summary (`_cuts_most_of_it`) - its answer to the same question asked again with the row's
    page images (`summary_verify.PAGE_IMAGES_NOTE`).

    ``audit`` is the first call with its arguments bound; it is called again with ``images=``. The
    images are the body's own (`page_image_parts`, the first `summary_image_max_pages` pages). The
    second answer replaces the first and goes through every guard the first would have. Any failure
    - no PDF, a render error, a second audit that does not complete - leaves the first answer, which
    is what ships today. A reviewer's Stop (`JobCancelled`) propagates.
    """
    if not (get_settings().summary_audit_page_recheck and pdf_path):
        return result
    if not _cuts_most_of_it(result, summary):
        return result
    images = _audit_images(pdf_path, row)
    if not images:
        return result
    second = audit(images=images)
    if not second.get("ok"):
        logger.warning(
            "summary audit cut most of pages %s-%s and the second look with the pages did not "
            "complete; the first answer stands",
            row["start"],
            row["end"],
        )
        return result
    logger.info(
        "summary audit cut pages %s-%s from %s to %s characters; asked again with the page "
        "images: %s",
        row["start"],
        row["end"],
        _plain_length(summary),
        _plain_length(result.get("fixed_text")),
        _plain_length(second.get("fixed_text")),
    )
    return second


def _audit_once(audit, pdf_path, row, summary: str) -> dict:
    """The audit's answer for one summary (SUMMARY_AUDIT_PAGE_RECHECK): a Request for
    Authorization's asked with its page images (`_audit_from_the_pages`); otherwise the text-only
    answer, asked again with the pages when it cuts most of the summary
    (`_audit_against_the_pages`)."""
    answer = _audit_from_the_pages(audit, pdf_path, row)
    if answer is not None:
        return answer
    return _audit_against_the_pages(audit(), audit, pdf_path, row, summary)


def _issues_to_store(issues: list) -> list:
    """The audit's issues as stored and shown: on our model kept readable (`readable_issues` -
    its lists and details reach sizes Gemini's never do), Gemini's exactly as they came. The
    caller has already decided on the full list."""
    if get_settings().backend_for("summarize") == "vllm":
        return readable_issues(issues)
    return issues


# A REWRITE IN LOWER CASE. The senior reviewer's error log, 2026-12-17, on our model: a deposition's
# whole summary "in lower case, including names, places and the start of each sentence ...
# possibly from the AI check's correction". Measured read-only on the live box (Gemini) the same
# day: the audit wrote 84 of 10,676 rewrites in lower case - its sentences starting in lower case,
# or no capital at all - and only 2 of 18,196 drafts were; reviewers had shipped 15 of the 84 as
# they came. A rewrite whose draft was cased normally and which lost its capitals ships the draft.
_LABEL_SPAN = re.compile(r"\*\*[^*]*\*\*:?")
_SENTENCE_END = re.compile(r"[.!?]\s+")


def _sentence_starts(plain: str) -> list[str]:
    """The letter each sentence of ``plain`` starts with: its first character, and the one after
    each sentence end, where those are letters."""
    starts = [plain[:1]] + [plain[m.end() : m.end() + 1] for m in _SENTENCE_END.finditer(plain)]
    return [char for char in starts if char.isalpha()]


def _lower_case(body: str) -> bool | None:
    """Whether a body reads in lower case: at least four in five of its sentences start lower (a
    body with no capital at all among them). None for a body too short to judge (under three
    sentences or 200 letters). Its bold labels are not read: they are capitalised whatever the body
    does, and do not count towards its length."""
    plain = _LABEL_SPAN.sub(" ", body or "").strip()
    starts = _sentence_starts(plain)
    if len(starts) < 3 or sum(char.isalpha() for char in plain) < 200:
        return None
    return 5 * sum(char.islower() for char in starts) >= 4 * len(starts)


def _lost_its_capitals(raw: str, fixed: str) -> bool:
    """Whether the audit's rewrite reads in lower case where the draft did not."""
    return _lower_case(fixed) is True and _lower_case(raw) is False


def _drops_required_headings(raw: str, fixed: str, issue_types: set[str]) -> bool:
    """True when the audit removed a bold point heading for a reason that cannot justify removing one.

    Measured 2026-07-31 on the current build: 7 of 16 audited summaries lost bold headings and 5 lost
    every one, against 7.3% before the house rules landed. One row was generated correctly as
    `**Body part being treated**: ...` and the audit rewrote it to bare prose, storing its own reason
    as "Summary contains capitalized headers" - it read the required structure as a stray capitalised
    header. The prompt now says otherwise, but a prompt is a request; this is the guarantee.

    Compares COUNTS, never heading text, and deliberately so: renaming or re-casing a heading is the
    behaviour the audit is being asked for, and comparing text would block exactly that. Only a
    heading that stopped existing is the defect.

    A SUBSTANTIVE reason - an unsupported claim, a vitals line - still justifies a rewrite, and one
    of those can legitimately empty a point and take its heading with it. It cannot empty MOST of
    them. Measured 2026-09-18 on a self-hosted model: a body carrying eight bold points was answered
    with a single line naming the date, the physician and the facility - 1,482 chars to 126, every
    clinical finding gone - because one `vitals` issue put the set outside the correction-only pair
    and the guard below returned False without looking at how much was removed. Blast radius of the
    ceiling, replayed over every stored rewrite: 0 of 475 on gemini, so nothing about the answering
    model's current behaviour changes; 14 of 929 pre-provenance rows, which lost EVERY heading while
    keeping 90-98% of their prose, i.e. exactly the de-bolding this guard was written to reject.

    THE TRADE, named here so the next reader does not have to rediscover it: the ceiling also
    catches `unsupported`, which means a FABRICATED claim. Where a summary is largely fabricated,
    the audit's fix legitimately guts it, this rejects that fix, and the fabricated text is what
    stands. It is flagged and logged rather than silent, and the replay above found 0 of 475 on the
    answering model in production - so it is forward risk on the self-hosted pipeline rather than a
    live regression. The alternative trade is worse: accepting every gutting rewrite is what the
    reviewer reported, and a body reduced to one line loses content that WAS supported.
    """
    if not issue_types:
        return False
    raw_headings = _bold_span_count(raw)
    if issue_types <= _CORRECTION_ONLY_ISSUES:
        return _bold_span_count(fixed) < raw_headings
    # A FABRICATED CLAIM IS NEVER BLOCKED. `unsupported` means the audit found something the source
    # does not support, and where a summary is largely fabricated its fix legitimately guts the
    # body - so the ceiling below would reject that fix and leave the fabricated text standing.
    # Narrows what the ceiling covers, deliberately, because shipping invented clinical content is
    # the worse of the two failures.
    #
    # WIDER THAN THAT SENTENCE, and deliberately: this fires when `unsupported` appears AT ALL,
    # including alongside other issues where the rewrite still deletes everything. The narrow
    # reading - a rewrite ANSWERING fabrication - would need the audit to report its issues in
    # priority order, and it reports a set. Given the set, the choice is between letting one
    # fabrication finding exempt the whole rewrite and blocking a fabrication fix whenever it
    # arrives with company; the first ships less invented content, which is the failure that
    # matters here. Pinned by the mixed-issue case in
    # `test_a_fabrication_fix_is_never_blocked_however_much_it_removes`.
    #
    # It does NOT reopen the case this guard was written for: that row carried a `vitals` issue,
    # not `unsupported`, so it is still rejected. Pinned by a test either side of the exemption.
    if _FABRICATION_ISSUE in issue_types:
        return False
    # The ceiling. Three is the floor for "structured": below it, losing one heading IS losing a
    # large share, and a vitals fix on a two-point body is the case the exclusion above protects.
    return raw_headings >= 3 and _bold_span_count(fixed) * 2 < raw_headings


# Content words only. Case, punctuation and the `**` of a heading are all things the audit is
# legitimately allowed to change, so none of them can form part of the test below.
_CONTENT_WORD = re.compile(r"[a-z0-9]+")


def _restates_the_title(fixed: str, title: str) -> bool:
    """True when the audit's "correction" says nothing the row's own title had not already said.

    A reviewer reported summaries that read as the document title and nothing else, while the
    same document type summarized correctly elsewhere in the SAME record. The reported body was
    its own row title with the capitals folded: `..., D.c. ...` where the title reads
    `..., D.C. ...`. (Redacted here because a title names the provider.)

    That lower-case `c` is the provenance, and it is why this guard sits on the AUDIT
    rather than on generation: it is precisely what `sentence_case_caps_runs` returns for the ALL
    CAPS title, and the only call that case-folds an audit reply is the one building
    `verified_text`. A raw body is case-folded before the audit ever sees it, so a title-shaped
    RAW body could not arrive in that exact form. The body was a real summary and the audit
    replaced it with the header.

    Compares CONTENT WORDS as a subset rather than lengths, deliberately. A length ratio needs a
    threshold and the only honest way to choose one is to measure the distribution, which needs a
    box this was written without. A subset test needs no threshold and cannot reject a real
    correction: for it to fire, every word of the rewrite must already appear in the title, which
    is the definition of a body that states nothing. An empty rewrite falls out of the same test,
    the empty set being a subset of anything.
    """
    if not title:
        # Nothing to be a restatement OF. Firing here would flag every row whose title call came
        # back empty - a different fault, with its own handling in `_usable_title`.
        return False
    return set(_CONTENT_WORD.findall((fixed or "").lower())) <= set(
        _CONTENT_WORD.findall(title.lower())
    )


# How alike an audited visit must be to ANOTHER visit's body to count as a copy of it. Measured on
# the live box 2026-10-30 over every row split into visits (40 rows, 123 visits): the 12 visits
# that shipped another visit's text all scored 0.9 or more against that visit's draft and less
# against their own.
_SAME_VISIT_TEXT = 0.9


def _visit_context(row: dict) -> dict:
    """The audit's extra arguments for one visit of a split page: its date, as ``visit_date``, and
    for one study of a page of several, the study's name, as ``visit_study``.

    ``{}`` for every other body, which `_finished_body` marks by putting no ``other_visits`` on the
    row - so a single body calls the audit exactly as before. A visit, or a study whose mark named
    none, is given its date alone, as it always was."""
    if row.get("other_visits") is None:
        return {}
    context = {"visit_date": row.get("date")}
    if row.get("study"):
        context["visit_study"] = row["study"]
    return context


def _alike(first: str, second: str) -> float:
    """Character similarity of two bodies over their first 1,500 characters, argument order pinned.

    The duplicate check's measure (`dedup._min_difflib`), for its reasons: autojunk off, because it
    junks the common letters of character sequences, and the pair sorted, because `ratio()` is not
    symmetric."""
    a, b = sorted(((first or "")[:1500], (second or "")[:1500]))
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _became_another_visit(summary: str, fixed: str, other_visits) -> bool:
    """True when the audit's rewrite of ONE VISIT of a split page is a copy of a DIFFERENT visit.

    Each visit is audited against the whole page, which holds every visit. A reviewer reported a
    page of seven dated studies whose summaries all read as the same MRI: the drafts were seven
    different studies (0.04-0.38 alike), and the audit rewrote six of them into the seventh,
    flagging each a "prior visit". This guard does not depend on the audit being told which visit
    it reads (`verify_summary`'s ``visit_date``). A rewrite is that other visit, never this one,
    when it is at least `_SAME_VISIT_TEXT` alike to the other visit's body, more alike to it than
    to its own draft, AND more alike to it than its own draft ever was - the audit moved this visit
    toward that one. The last test is for a therapy sheet, whose visits are near-identical by
    nature: a real correction of one moves AWAY from both drafts and is kept, while a rewrite that
    copies the neighbour moves toward it. Replayed on the live box's stored rewrites (89 audited
    visits of 40 split rows), it rejects the 12 that shipped another visit's text plus one that was
    an exact copy of its neighbour, and keeps a correction that ended up a hair nearer its
    neighbour.
    ``other_visits`` is None for a row that is not split, and then nothing is compared.
    """
    if not other_visits:
        return False
    own = _alike(fixed, summary)
    for other in other_visits:
        score = _alike(fixed, other)
        if score >= _SAME_VISIT_TEXT and score > own and score > _alike(summary, other):
            return True
    return False


# "On pages 4 to 6," / "On pages 34 and 35," - the opener every deposition paragraph carries. Matched
# loosely (any leading whitespace, either joiner, optional comma) because the guard's job is to notice
# that citations STOPPED EXISTING, not to police their punctuation.
_PAGE_RANGE_OPENER = re.compile(r"^\s*On pages?\s+\d+\s*(?:to|and|-)\s*\d+", re.IGNORECASE | re.M)


def _drops_deposition_structure(raw: str, fixed: str) -> bool:
    """True when the audit collapsed a deposition's page grouping or dropped its page citations.

    A deposition is the one category whose body is deliberately MANY paragraphs, each opening with the
    transcript pages it covers. That structure is the entire point - it is how a reviewer finds the
    testimony a paragraph came from - and the audit rewrites the whole body, so it is one model call
    away from being flattened into prose.

    Mirrors ``_drops_required_headings``: compare COUNTS, never text. Rewording a paragraph or
    correcting a date inside one is exactly what the audit is for; a paragraph or a citation that
    stopped existing is the defect. Unlike that guard this does NOT restrict itself to the
    correction-only issue types, because no faithfulness finding justifies deleting a page reference -
    the reference is not a claim about the medicine, it is a pointer to the source.
    """
    raw_paragraphs = [p for p in raw.split("\n") if p.strip()]
    fixed_paragraphs = [p for p in fixed.split("\n") if p.strip()]
    if len(fixed_paragraphs) < len(raw_paragraphs):
        return True
    return len(_PAGE_RANGE_OPENER.findall(fixed)) < len(_PAGE_RANGE_OPENER.findall(raw))


# Forms print employer, occupation and headings in capitals, and the model was copying that through:
# no all-caps run of three or more words appears in the body of any of the 2115 measured human
# entries. Acronyms are exempted explicitly, or the rule turns MRI into "Mri". The header line above
# the body is a separate artefact and IS all caps by convention (812 of 813 entries), which is why
# this rule names the summary body. house_style.sentence_case_caps_runs enforces the same thing
# deterministically afterwards; this block still earns its place by stopping the model producing it.
#
# A POINT HEADING is the exception the other way: title case, as the category prompts name the
# points ("**Physical Exam**"). This rule used to ask for a carried-over heading "in sentence case", which
# is half of why 42% of the live box's labelled summaries carried one like "History of present
# illness" until the senior reviewer asked for the sections to be capitalised (2026-11-10).
# house_style.title_case_labels enforces it afterwards; see the note there.
_F_SENTENCE_CASE = (
    "- Write the summary body in ordinary sentence case. Do NOT write any word, sentence, line, or "
    "point in capital letters, even where the document does. Put a company or facility name in "
    'title case ("Cedar Ridge Logistics, Inc.", not "CEDAR RIDGE LOGISTICS, INC"), an occupation in '
    'sentence case ("General laborer", not "GENERAL LABORER"), and a bold point heading in title '
    'case ("**Physical Exam**", not "**PHYSICAL EXAM**" or "**Physical exam**"). Genuine '
    "acronyms and initialisms are the exception and stay as written: MRI, CT, "
    "EMG, NCS, ECG, QME, AME, PR-2, PR-4, RFA, ADL, TTD, WPI, MMI, HPI, PE, ROM, ICD, CPT.\n"
)

# Categories whose documents describe a physical examination, and so can carry normal findings, a
# height and weight, a pain rating and a range of motion.
_EXAM_CATEGORIES = frozenset({"1", "2", "5", "6", "12", "13"})
# The comprehensive and medico-legal reports, which carry the prior history and the studies
# (`_C_PRIOR_AND_STUDIES`). Category 2 names them in its own prompt; 12 and 13 do not.
_PRIOR_AND_STUDIES_CATEGORIES = frozenset({"2", "12", "13"})
# The categories whose prompts ask for a work status AND record an encounter, so `_C_WORK_STATUS`
# names no point its category does not have. Reading all 17 prompts, five name a work status: these
# four and 16, which is left out because a discharge summary shares the MINIMAL preamble of 15 and
# 17 by two deliberate decisions, and the reviewer's log says nothing about one.
_WORK_STATUS_CATEGORIES = frozenset({"1", "2", "12", "13"})
# Categories whose whole content IS a verdict, where a normal result must still be reported.
_VERDICT_CATEGORIES = frozenset({"3", "14"})
# Depositions and recorded statements: page-per-line, never one paragraph.
_DEPOSITION_CATEGORIES = frozenset({"9"})
# Categories whose documents can be a LOG of separate dated visits on one page: therapy, chiropractic
# and acupuncture notes (5), the case the reviewers raised, and diagnostic studies (3), which they
# said it "could possibly happen with" (2026-10-15). These alone are told to mark each visit
# (`_F_SEPARATE_VISITS`) and have their body split at the marks (`split_visits`) - the two read this
# one set, so a category can never be told to mark visits that nothing then splits. Adding a category
# is adding it here.
_VISIT_LOG_CATEGORIES = frozenset({"3", "5"})
# Of those, the categories whose page is split per STUDY - by date and study name, so studies of one
# date come apart too (`_F_SEPARATE_STUDIES`, `split_studies`). A subset of the above by
# construction: the split is the same act, cut finer.
_STUDY_CATEGORIES = frozenset({"3"}) & _VISIT_LOG_CATEGORIES
# Only categories 12 and 13 (QME/AME supplementals and evaluations) mention an embedded records
# review - verified by scanning all 14 category prompts - so only they carry that rule and only they
# can act on a list of the record's other studies.
_EMBEDDED_REVIEW_CATEGORIES = frozenset({"12", "13"})
# Requests for Authorization: told to give the request its own heading (`_C_RFA_REQUEST`) and to
# report the form's response section (`_C_RFA_RESPONSE`), and audited with the page images
# (`_audit_from_the_pages`). An unknown id gets none of it - the rules are about one state form,
# not content rules a new category could need.
_RFA_CATEGORIES = frozenset({"10"})
# The catch-all. Its ID is known; its CONTENT is not, and that is the distinction this exists to
# draw (#216). Every other known id earns a reduced preamble because its documents structurally
# cannot contain the withheld thing - a Request For Authorization has no range of motion. 100 holds
# whatever nothing else claimed, so nothing can be said about what its documents contain.
#
# And the population that REACHES the summarizer at 100 is selected for being clinical. 100 seeds
# `summarize_default = False`, so a row there is unchecked unless a reviewer deliberately ticks it -
# which they do when they judge the content worth summarizing. Measured 2026-09-02: 16 of 1,834
# rows at 100 are ticked (0.9%), and 141 summaries have been produced at this category. So the one
# population guaranteed to arrive with clinical content was the one guaranteed to receive none of
# the clinical instructions.
#
# Treated as an unrecognised id for the blocks that describe CONTENT, which is what the
# default-INCLUDE policy in `build_preamble` was written for - but NOT for the three measurement
# blocks. Instructing the catch-all about vitals, pain scales and range of motion is a scope change
# that belongs to #216, so the flag is split rather than the question quietly answered here.
_CATCH_ALL_CATEGORIES = frozenset({"100"})

# Every id the catalog ships. An id outside this set gets EVERY block (see build_preamble).
_KNOWN_CATEGORIES = (
    _EXAM_CATEGORIES
    | _VERDICT_CATEGORIES
    | _DEPOSITION_CATEGORIES
    | _EMBEDDED_REVIEW_CATEGORIES
    # 15 (UR/IMR determinations) is listed here rather than in _VERDICT_CATEGORIES on purpose. Its
    # content IS a verdict, so that block looks like the obvious home - but _C_VERDICT is worded for
    # "a diagnostic study or a laboratory or test result", which a determination letter is not, and
    # the requirement is stated directly in category 15's own prompt instead. Listing it here gives
    # it the same minimal preamble as 10, the request this category answers.
    #
    # 16 (hospital discharge summaries) is here for the same reason and needs the argument stated,
    # because the block it MUST NOT have looks like the one it obviously should. Its content is the
    # patient's condition at discharge, so `_C_NORMAL_FINDINGS` fires on it as "a clinical
    # assessment" and instructs the model to omit anything "recorded as normal, negative,
    # unremarkable, or within normal limits" - which is most of what a discharge summary says, and
    # exactly the content the reviewers asked this category for. That block's only carve-out is the
    # verdict of a diagnostic study or a laboratory result, which a discharge summary is not, so
    # nothing rescues it. `_C_VERDICT` is ruled out on the same wording. The requirement is stated
    # in category 16's own prompt instead, as category 15 states its determination requirement.
    #
    # 17 (job descriptions) takes the minimal preamble too: it describes a JOB, not a patient, so
    # none of the examination blocks - normal findings, vitals, pain, range of motion - can apply,
    # and "report positive and abnormal findings only" would strip the physical demands, which are
    # the content. Its points are stated in its own prompt.
    | frozenset({"4", "7", "8", "10", "11", "15", "16", "17", "100"})
)


def build_preamble(category, marked_choices=False) -> str:
    """The shared rules that can bind on THIS category, assembled in a fixed order.

    ``marked_choices`` adds `_C_MARKED_CHOICES` for every category; the caller passes
    `SUMMARY_FORM_MARKS`, so with that switch off the preamble is exactly what it was without it.

    Default is INCLUDE: an id the catalog does not ship yet (an admin can create one at any time via
    POST /admin/categories) receives every block except the deposition format, so a new category is
    never silently under-instructed. Only a KNOWN id has blocks withheld, and only where its documents
    structurally cannot contain the thing - a laboratory result has no range of motion, and a
    deposition transcript is not written as one paragraph.

    THE CATCH-ALL TAKES THE DEFAULT TOO (#216). Withholding requires knowing what the documents
    contain, and 100 is the one category about which nothing can be said - see
    `_CATCH_ALL_CATEGORIES`. It is not a special case bolted on; it is the same situation as an
    unrecognised id, so `content_unknown` covers both and the rest of the function is untouched.

    THE `exam` FLAG IS SPLIT IN TWO, which #216 asks for and which is what keeps the catch-all's
    share of this narrow. One flag used to gate both `_C_NORMAL_FINDINGS` and, later,
    `_C_VITALS`/`_C_PAIN`/`_C_RANGE_OF_MOTION`, so 100 could not be given the first without the
    other three - and instructing the catch-all about vitals, pain scales and range of motion is a
    scope change rather than a defect fix. Split, the catch-all takes what it plainly needs (a
    normal finding is content, and dropping it is content lost) and the scope question does not
    arise. `_EXAM_CATEGORIES` still drives both, so no other category moves.

    So `build_preamble("100")` is deliberately NOT identical to an unrecognised id's. They differ by
    exactly the three measurement blocks, and that difference is the open question left on #216 -
    an unknown id is default-INCLUDE by policy, while 100 is a known id whose content is unknown and
    whose measurement instructions nobody has decided on.

    `_F_SEPARATE_VISITS` is the one block an unknown id does NOT get, alongside the deposition
    format. It is not a rule about content but a format that `summarize_row` has to act on - it
    splits the body at the marks - and it does that only for `_VISIT_LOG_CATEGORIES`. Sending the
    instruction anywhere else would put the marks into a delivered summary. A diagnostic study gets
    `_F_SEPARATE_STUDIES` in its place (`_STUDY_CATEGORIES`): the same split, per study.

    `_C_RFA_REQUEST` and `_C_RFA_RESPONSE` go to `_RFA_CATEGORIES` alone - an unknown id does not
    get them either: they describe one state form's request and response section, which no other
    document type prints.

    The December blocks follow the same shape. `_C_VISIT_DETAILS`, `_C_PERMANENT_AND_STATIONARY`
    and `_C_EACH_SIDE` take the `measurements` flag, with vitals, pain and range of motion: they
    are rules about an EXAMINATION and about an encounter that documents one, which is exactly what
    that flag already picks out, and taking it leaves the catch-all's scope question (#216)
    reserved rather than answered here. `_C_PRIOR_AND_STUDIES` goes to the comprehensive and
    medico-legal reports and `_C_WORK_STATUS` to the categories whose prompts ask for a work
    status, so neither names a point its category does not have. An unknown id gets all five,
    default-INCLUDE as above.
    """
    cat = str(category)
    unknown = cat not in _KNOWN_CATEGORIES
    content_unknown = unknown or cat in _CATCH_ALL_CATEGORIES
    deposition = cat in _DEPOSITION_CATEGORIES
    findings = content_unknown or cat in _EXAM_CATEGORIES
    measurements = unknown or cat in _EXAM_CATEGORIES
    sections = unknown or cat in _PRIOR_AND_STUDIES_CATEGORIES
    work_status = unknown or cat in _WORK_STATUS_CATEGORIES
    verdict = content_unknown or cat in _VERDICT_CATEGORIES
    embedded = content_unknown or cat in _EMBEDDED_REVIEW_CATEGORIES

    # The content blocks in their fixed order, each with the flag that admits it. A table rather
    # than a run of `if`s: the order is the thing a reader checks, and it reads straight down.
    content: tuple[tuple[bool, tuple[str, ...]], ...] = (
        (marked_choices, (_C_MARKED_CHOICES,)),
        (findings, (_C_NORMAL_FINDINGS, _C_UPDATED_FINDINGS)),
        (measurements, (_C_VISIT_DETAILS, _C_PERMANENT_AND_STATIONARY, _C_EACH_SIDE)),
        (sections, (_C_PRIOR_AND_STUDIES,)),
        (work_status, (_C_WORK_STATUS,)),
        (verdict, (_C_VERDICT,)),
        (embedded, (_C_EMBEDDED_REVIEW,)),
        (True, (_C_CODES,)),
        (cat in _RFA_CATEGORIES, (_C_RFA_REQUEST, _C_RFA_RESPONSE)),
        (measurements, (_C_VITALS, _C_PAIN, _C_RANGE_OF_MOTION)),
    )
    parts = [_FACTUALITY, _CONTENT_HEADER, _C_POINT_SCOPE]
    for admitted, blocks in content:
        if admitted:
            parts += blocks
    parts += ["\n", _FORMAT_HEADER]
    parts.append(_F_DEPOSITION if deposition else _F_ONE_PARAGRAPH)
    if writes_visits(cat):
        parts.append(_F_SEPARATE_STUDIES if writes_studies(cat) else _F_SEPARATE_VISITS)
    parts += [_F_BOLD, _F_SENTENCE_CASE, "\n"]
    return "".join(parts)


# Categories 1 and 2 are follow-up and comprehensive treating reports, the two that recount an
# earlier visit before reporting the current one. The recap is not wrong, it is redundant: the
# earlier visit has its own sub-document in the same record and is summarized there in its own
# right - the same argument as the embedded-review rule above. Confined to these two because a
# medico-legal evaluation (12, 13) is REQUIRED to carry the injury history.
_CURRENT_VISIT_CATEGORIES = frozenset({"1", "2"})


def _document_date_block(document_date) -> str:
    """The system-message block telling the model which encounter this document IS.

    Segmentation already extracts the document's date per row, so handing it over is free and far
    more reliable than asking the model to work out which of the dates in the text is the document's
    own. Returns "" when the date is missing or the "-" sentinel, so the caller sends the system
    message unchanged rather than an empty assertion the model has to interpret.
    """
    date = str(document_date or "").strip()
    if not date or date == "-":
        return ""
    return (
        f"\n\nTHIS DOCUMENT IS DATED {date}, AND IT RECORDS THAT ENCOUNTER.\n"
        "Where the text recounts an EARLIER visit - its complaints, its examination findings, its "
        "treatment, or its work status - and attributes them to an earlier date, that is a recap. "
        "Do NOT summarize it: that visit has its own document in this record and is summarized "
        f"there. Summarize the findings, complaints, treatment and work status of {date} only. "
        "What you leave out is the previous visit's OWN findings. Everything else that carries an "
        "earlier date stays where the category rules ask for it, stated once: the mechanism of "
        "injury and the injury history, the patient's prior medical history and prior injuries, a "
        "past surgery with its date, and the result of a diagnostic study, laboratory test or "
        "nerve study this document reports or reviews, with its date.\n"
        "A note may REPRINT the intake form or an earlier visit's entry on every later note. "
        "Report only the complaints, the history and the findings recorded for this visit; where "
        f"an entry carries a date other than {date}, it is not this visit's."
    )


def standalone_studies_from_rows(rows, exclude=None) -> list[dict]:
    """The record's standalone diagnostic studies as ``[{title, date}]``, excluding one row.

    ``rows`` are the row dicts that WILL be summarized: a study the reviewer unchecked is not
    summarized anywhere, so suppressing it from the embedded review too would drop it from the
    record entirely. ``exclude`` is the row being summarized, matched on its page range, so a
    category-3 row is never listed against itself.
    """
    skip = None if exclude is None else (int(exclude["start"]), int(exclude["end"]))
    studies = []
    for row in rows:
        if str(row["category"]) != "3":
            continue
        if skip is not None and (int(row["start"]), int(row["end"])) == skip:
            continue
        studies.append({"title": row.get("title"), "date": row.get("date")})
    return studies


def _deposition_pages_block(page_offset, *, condensed=False) -> str:
    """The system-message block telling a deposition what its ``Page N:`` markers actually mean.

    The category prompt cannot know: the same markers are the transcript's OWN printed page numbers
    when ``deposition_pages.transcript_page_offset`` established an offset, or when the transcript is
    printed ``condensed`` and every page was labelled with its own printed number, and mere positions
    in our scanned file otherwise. Citing the last as though it were the first sends a reviewer to
    the wrong page - so when the numbers are unknown the model is told to cite nothing.

    A condensed transcript gets one more sentence. Its scanned sheets each hold four transcript
    pages, while the page images attached to the request are whole sheets; the groups of ten are
    counted in transcript pages, the markers, never in sheets. And a sheet that is not part of the
    transcript's own pages - a cover, an exhibit - is marked without a number, which is not a page to
    count or cite.

    Appended to the SYSTEM message, like the other per-row blocks, so the user payload ordering
    (images -> OCR text -> instruction) is untouched.
    """
    if page_offset is None and not condensed:
        return (
            "\n\nPAGE NUMBERS: the 'Page N:' markers below are positions in our scanned file, NOT "
            "this transcript's own printed page numbers. Do NOT write any page number in the summary "
            "- not the marker numbers and not a number you infer. Still group the pages as instructed "
            "and begin each paragraph with the substance instead of a page reference.\n"
        )
    block = (
        "\n\nPAGE NUMBERS: the 'Page N:' markers below ARE this transcript's own printed page "
        "numbers. Cite them exactly as given - they are what a reader uses to find the testimony.\n"
    )
    if condensed:
        block += (
            "This transcript is printed condensed, four transcript pages to each scanned sheet, so "
            "an attached image shows four pages. Count and group the transcript pages by the "
            "'Page N:' markers, never by the images. A marker without a number marks a sheet that "
            "is not a transcript page (a cover or an exhibit): do not count it in a group or cite "
            "it.\n"
        )
    return block


def _standalone_studies_block(studies) -> str:
    """The system-message block naming the diagnostic studies that appear as their OWN sub-document
    in this record, so an embedded records review does not restate what is summarized elsewhere.

    Rendered from the record's already-loaded rows, so this costs no extra AI call. The MODEL does
    the matching: a study's title here and its wording inside the review differ by OCR variance and
    phrasing, which is the problem the duplicate check needed a model call to solve - code-side title
    matching would either miss variants or over-suppress. Returns "" when nothing is listable, so the
    caller sends the system message unchanged.
    """
    lines = []
    for study in studies:
        title = str(study.get("title") or "").strip()
        if not title or title == "-":
            continue
        date = str(study.get("date") or "").strip()
        lines.append(f"- {title} ({date})" if date and date != "-" else f"- {title}")
    if not lines:
        return ""
    return (
        "\n\nDIAGNOSTIC STUDIES THAT APPEAR AS THEIR OWN DOCUMENT ELSEWHERE IN THIS RECORD:\n"
        + "\n".join(lines)
        + "\n\nEach study listed above is summarized in its own right elsewhere in this record. If "
        "the records review inside THIS document reports one of them, do NOT restate it here - "
        "report only the studies the review reports that are not in the list above. The list is "
        "context, not content: never copy it into the summary and never mention that you were "
        "given it."
    )


# Sent AFTER both the images and the OCR text (register G-03). It used to sit between them, which put
# the instruction in the middle of the payload; Google's guidance is context first and the instruction
# last, and a rule buried mid-payload is a plausible cause of the generation misses measured on
# 2026-07-30 (range of motion and capitalisation skipped despite being in the prompt). Worded in the
# past tense about both inputs, since both are now above it.
_MULTIMODAL_INSTRUCTION = (
    "\n\nThe images above are the scanned page(s) of this sub-document, and the OCR text above is "
    "those same pages. Use BOTH - treat the images as authoritative wherever the OCR is garbled, "
    "missing, or from a table, checkbox, or handwriting. Now summarize per the system instructions, "
    "following every rule they state."
)
# The same instruction with SUMMARY_FORM_MARKS on: one more sentence, on a form's choices
# (`_C_MARKED_CHOICES` says why). Kept apart so the switch off sends today's text unchanged.
_MULTIMODAL_INSTRUCTION_FORMS = (
    "\n\nThe images above are the scanned page(s) of this sub-document, and the OCR text above is "
    "those same pages. Use BOTH - treat the images as authoritative wherever the OCR is garbled, "
    "missing, or from a table, checkbox, or handwriting. On a form, the OCR text lists every "
    "printed choice whether or not it was marked: which boxes are checked shows only on the "
    "images, so report a choice only where its mark is visible there. Now summarize per the "
    "system instructions, following every rule they state."
)


def _multimodal_instruction() -> str:
    """The closing instruction of a multimodal body call, by SUMMARY_FORM_MARKS."""
    if get_settings().summary_form_marks:
        return _MULTIMODAL_INSTRUCTION_FORMS
    return _MULTIMODAL_INSTRUCTION


# THE FORM CHECK-BOX READ (`SUMMARY_FORM_MARKS`, off by default). Measured on the live box on
# 2026-11-09 against the senior reviewer's report - a therapy SOAP form with two procedures ticked,
# summarized with five - with the model that wrote it:
#   - asked ONLY which boxes are marked, at the body's 1024px images: two unticked procedures named
#     as ticked, in both runs. The body cannot get right what the model cannot see at that size.
#   - the same question at 2048px: exactly the two ticked procedures, in both runs.
#   - the body call itself at 2048px, told to report only marked choices: right in 1 of 3 runs. It
#     reads the whole page and every rule at once, and a box is one detail among many.
# So the boxes are read on their own, sharp, and the body is TOLD the answer. Limited to rows the
# segmentation flagged for manual check (its flag names checkbox forms) of at most two pages: 59 of
# the 63 summaries a reviewer had trimmed of unticked treatments by hand were exactly that, and a
# short row keeps the larger images affordable. A failed or empty read adds nothing, so the body
# runs as it does with the setting off.
#
# THEN MEASURED AS A WHOLE, and why it stays off. On 20 of those 63 summaries, with the setting on:
# unticked treatments listed 33 before, 15 after; treatments the reviewer kept, 26 of 29 still
# listed; 7 of 20 summaries fully right. In 12 of the 15 left, the read itself called the box
# ticked - and four reads per form (two with a stricter question) agreed on 10 of them, so reading
# twice does not help: the mistake is made every time, not now and then. Six were one form template
# on which every read and the reviewer disagree. On the reported form a later wording of the
# question named the two unticked procedures again. Better than nothing on Gemini, not reliable.
#
# SO THE BOXES ARE NOW READ FROM THE PIXELS FIRST (`form_boxes`): a printed box is a square and a
# tick is ink inside it, both measured exactly, with no model call. On the reported form the ticked
# boxes measured 0.36-0.39 ink and every empty one 0.000, and every label came out whole. The model
# read above is kept for a row where no box is found, or none is inked (a form that circles its
# choices, say): measured 2026-11-10, dropping it left four more unticked treatments in on the four
# trimmed rows that used it, and kept nothing more. The pixel list says nothing about a choice it
# did not find, so its wording (`form_marks_block(source="pixels")`) leaves those to the images.
# As shipped, on the 20 trimmed summaries: wrong treatments 33 -> 10, kept 26 of 29, 10 fully
# right; six of the 10 left are a box inked like a tick that the reviewer removed anyway, and the
# senior reviewer confirmed (2026-11-10) a ticked choice is to be included - so those six are
# right, and it is 33 -> 4 with 16 of 20 fully right.
_FORM_MARKS_MAX_PAGES = 2
_FORM_MARKS_LONG_EDGE_PX = 2048
_FORM_MARKS_MAX_DPI = 200
_FORM_MARKS_SYSTEM = (
    "You read check boxes on scanned medical forms. Look closely at each printed choice that has a "
    "box, circle, or blank beside it for selecting it, and report whether it is marked."
)
_FORM_MARKS_ASK = (
    "Find every printed choice on these pages that has a check box, circle, or blank beside it - "
    "treatments, procedures, modalities, therapies, body parts, complaints, restrictions, yes/no "
    "answers. For each, give its printed label and whether it is MARKED (checked, ticked, crossed, "
    "filled in, or circled). An empty box is not marked. Report only what you can see on the pages."
)
_FORM_MARKS_SCHEMA = {
    "type": "object",
    "properties": {
        "choices": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"label": {"type": "string"}, "marked": {"type": "boolean"}},
                "required": ["label", "marked"],
            },
        }
    },
    "required": ["choices"],
}


def _reads_form_marks(row) -> bool:
    """Whether this row's check boxes are read before its body call (`_FORM_MARKS_MAX_PAGES`)."""
    if not get_settings().summary_form_marks:
        return False
    if str(row.get("flag") or "").strip().lower() != "x":
        return False
    return int(row["end"]) - int(row["start"]) + 1 <= _FORM_MARKS_MAX_PAGES


def _choice_label(choice) -> str:
    """One choice's printed label with its spacing tidied; "" for an entry that is not a choice."""
    if not isinstance(choice, dict):
        return ""
    return " ".join(str(choice.get("label") or "").split())


def _label_key(label: str) -> str:
    """A label's letters and digits, lower-cased: the same printed choice read twice is one key."""
    return " ".join(re.findall(r"[a-z0-9]+", label.lower()))


# How the block introduces the list, and what it says about the choices, by where the list came
# from. The pixel list (`form_boxes`) holds only choices printed beside a box it found, so it is
# authoritative on those and silent on the rest; the model's read was asked for every choice.
_FORM_MARKS_WORDING = {
    "pixels": (
        "FORM CHECK BOXES, measured on these pages - the ink inside each printed box:\n",
        "A choice listed as NOT MARKED has an empty box: it was not selected, so never report it, "
        "whatever the OCR text or the images above seem to show. A choice listed as MARKED was "
        "selected. A choice not in this list was not printed with a box: judge it from the images.",
    ),
    "model": (
        "FORM CHECK BOXES, read separately from these pages at a higher resolution than the "
        "images above:\n",
        "Report a choice from this form only if it is MARKED in this list. A choice listed as NOT "
        "MARKED was not selected: never report it, whatever the OCR text or the images above seem "
        "to show.",
    ),
}


def form_marks_block(choices, source: str = "model") -> str:
    """The text part that tells the body which choices are marked; "" when the read found none.

    ``choices`` is the read's reply, ``[{label, marked}]``; ``source`` is where it came from
    (`_FORM_MARKS_WORDING`). A choice is kept once, in page order - the same label printed twice
    (a form that lists one procedure in two places) is one choice - and marked anywhere is
    marked."""
    read: dict[str, list] = {}  # key -> [label as first read, marked]; keeps page order
    for choice in choices or []:
        label = _choice_label(choice)
        key = _label_key(label)
        if key:
            seen = read.setdefault(key, [label, False])
            seen[1] = seen[1] or choice.get("marked") is True
    if not read:
        return ""
    marked = [label for label, is_marked in read.values() if is_marked]
    unmarked = [label for label, is_marked in read.values() if not is_marked]
    heading, rule = _FORM_MARKS_WORDING[source]
    return (
        heading
        + f"MARKED: {'; '.join(marked) if marked else 'none'}\n"
        + f"NOT MARKED: {'; '.join(unmarked) if unmarked else 'none'}\n"
        + rule
    )


def _pixel_marks(pdf_path, row) -> list:
    """The row's check boxes measured from its pixels (`form_boxes`); [] when none is found, the
    read fails, or not one of the boxes it found is marked - the caller then asks the model.

    Why the last: on the live box (2026-11-10) the forms whose boxes were found with not one of
    them inked were forms marked some other way - a circle, a tick beside the box, a faint pen -
    and on those the list would have told the body that every choice was NOT marked, including
    the ones a reviewer kept."""
    try:
        choices = form_boxes.read_check_boxes(pdf_path, row["start"], row["end"])
    except Exception as exc:  # noqa: BLE001 - a failed pixel read falls back to the model read
        logger.warning(
            "form check-box pixel read failed for pages %s-%s (%s); asking the model",
            row["start"],
            row["end"],
            type(exc).__name__,
        )
        return []
    if choices and not any(c.get("marked") is True for c in choices):
        logger.info(
            "form check-box pixel read on pages %s-%s: %d box(es), none marked; asking the model",
            row["start"],
            row["end"],
            len(choices),
        )
        return []
    return choices


def _form_marks_parts(model, pdf_path, row) -> list[Part]:
    """The check-box list for the body call, as zero or one text part.

    The boxes are measured from the pixels first (`_pixel_marks`); only where that finds none is the
    model asked (`_model_marks`). Empty when the setting is off, the row is not a short flagged one,
    or neither read finds a choice - in every one of those cases the body call is exactly what it
    is with the setting off. Logs counts only: a label is the document's text."""
    if not _reads_form_marks(row):
        return []
    choices, source = _pixel_marks(pdf_path, row), "pixels"
    if not choices:
        choices, source = _model_marks(model, pdf_path, row), "model"
    block = form_marks_block(choices, source)
    logger.info(
        "form check-box read (%s) on pages %s-%s: %d choice(s), %d marked",
        source,
        row["start"],
        row["end"],
        len(choices),
        sum(1 for c in choices if isinstance(c, dict) and c.get("marked") is True),
    )
    return [TextPart(block)] if block else []


def _model_marks(model, pdf_path, row) -> list:
    """The row's check boxes as the model reads them at 2048px; [] when the read fails or is cut
    off. JobCancelled propagates."""
    try:
        images = page_image_parts(
            pdf_path,
            row["start"],
            row["end"],
            _FORM_MARKS_MAX_PAGES,
            long_edge_px=_FORM_MARKS_LONG_EDGE_PX,
            max_dpi=_FORM_MARKS_MAX_DPI,
        )
        response = get_provider().generate_structured(
            model=model,
            system=_FORM_MARKS_SYSTEM,
            parts=[*images, TextPart(_FORM_MARKS_ASK)],
            schema=_FORM_MARKS_SCHEMA,
            temperature=0.0,
            stage="summarize",
            max_output_tokens=get_settings().summary_max_output_tokens,
        )
        if response.truncated:
            raise ValueError("the reply hit the output cap")
        return json.loads((response.text or "").strip() or "{}").get("choices") or []
    except JobCancelled:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed read adds nothing; the body runs as before
        logger.warning(
            "form check-box read failed for pages %s-%s (%s); summarizing without it",
            row["start"],
            row["end"],
            type(exc).__name__,
        )
        return []


_OCR_TEXT_HEADER = "OCR TEXT:\n"

# The title call's counterpart to _MULTIMODAL_INSTRUCTION. It used to be text-only ("cheaper and
# adequate"), and reviewer feedback on 2026-10-02 showed where that was not adequate: the author
# is read from a signature block, and OCR cannot read a signature. Two titles on one record, both
# corrected by hand afterwards:
#   - a typed name under a signature that was drawn across it: OCR kept only the tail of the
#     surname, and the title opened with that fragment. The full name is legible on the IMAGE.
#   - a request for authorization whose only signature was cursive: OCR turned the strokes into
#     letters, and the prompt said to read the author "from the signature block", so the title
#     carried them - while the printed name sat in the form's own physician field, in the OCR text.
# Both models take this call through the same seam, so both had it.
#
# The FACILITY was left out of that fix, and the reviewers reported its twin on 2026-10-06: a
# title carried letters from an institute's logo where the next entry by the same doctor named the
# institute correctly. Measured read-only over the live box the next day: of the 45 facility
# spellings that appear once in a record beside a near spelling of the same name by the same
# author, 38 came from this call and 7 from the audit - so the image instruction now names the
# facility too, and TITLE_PROMPT says to omit a facility that cannot be read as real words.
# `consistent_facilities` repairs what still gets through, at export.
_TITLE_IMAGE_INSTRUCTION = (
    "\n\nThe images above are the first and last pages of this sub-document, where the letterhead "
    "and the signature block are, and the OCR text above is all of its pages. Wherever the OCR has "
    "garbled or lost the author's printed name - a signature drawn over it is the usual cause - "
    "or the facility's name - a logo or stylised letterhead is the usual cause - read that name "
    "from the images. Now return the header line per the system instructions."
)


def _title_contents(pdf_path, row, text):
    """What the title call is sent: the FIRST and LAST page images, then the OCR text.

    The first page carries the letterhead (the facility) and the last the signature block (the
    author). Two pages rather than the body's fifteen because a header line needs nothing between
    them, and every image is prefill the call pays for on both backends. Same switch and same
    degrade-to-text rule as the body: a rasterize failure costs the images, never the title.

    A visit row that opens on an RFA or a work status form carries ``title_page``, the first page of
    the visit document after the form (`visit_merge.visit_page_after_a_form`, seeded by the caller,
    since this module is database-free): that page is the first image, so the title names the visit
    rather than the form - 12 of 281 such rows named the form that way, against 97 from the row's
    first page (live box, 2026-11-24).

    The mirror case: a visit row that ENDS on such a form carries ``title_last_page``, the
    report's own last page before the form (`visit_merge.report_page_before_forms`): that page
    is the second image, so the signature block and the document read are the report's."""
    if not get_settings().summary_multimodal:
        return text
    start, end = int(row["start"]), int(row["end"])
    title_page = row.get("title_page")
    if isinstance(title_page, int) and start < title_page <= end:
        start = title_page
    title_last_page = row.get("title_last_page")
    if isinstance(title_last_page, int) and start <= title_last_page < end:
        end = title_last_page
    try:
        images = page_image_parts(pdf_path, start, start, 1)
        if end > start:
            images += page_image_parts(pdf_path, end, end, 1)
    except Exception as exc:  # noqa: BLE001 - degrade to OCR-only; never fail a title on this
        logger.warning(
            "title rasterize failed for pages %s-%s; using OCR-only: %s", start, end, exc
        )
        return text
    return [*images, TextPart(_OCR_TEXT_HEADER + text), TextPart(_TITLE_IMAGE_INSTRUCTION)]


# _hit_token_cap moved to services/llm/gemini.py: truncation is read from a vendor's finish reason,
# so it belongs with that vendor's translation, and the audit path needs the same check.


# `model_for(kind, fallback)` lived here and resolved a model PER CALL. It is gone: resolution now
# happens ONCE, at job creation (services/jobs.create_job), and the three models are persisted on the
# Job. That strengthens the property its docstring promised - a resumed job kept only its BODY model
# before, because the title and audit models were re-read from live config on the OpenAI path; now all
# three are pinned, so no config change can split one delivered document across two models.
# summarize_row takes them as arguments instead.


def _generate(model, system_msg, contents, temperature, max_output_tokens=None):
    """One model call -> ``(text, truncated)``.

    ``contents`` is the OCR text, or (multimodal) a list of page-image parts followed by the OCR
    text. ``truncated`` is True when the reply hit the token budget, which callers surface instead
    of storing a half summary as finished.

    Routed through the provider registry rather than google-genai directly, so which vendor answers
    is a config value. A bare string is accepted for convenience and wrapped, because every text-only
    caller passes one.
    """
    settings = get_settings()
    if max_output_tokens is None:
        max_output_tokens = settings.summary_max_output_tokens
    parts: list[Part] = [TextPart(contents)] if isinstance(contents, str) else list(contents)
    response = get_provider().generate_text(
        model=model,
        system=system_msg,
        parts=parts,
        temperature=temperature,
        # Named explicitly even though it is the seam's default, because the default exists to keep
        # thirty-odd monkeypatched test seams working rather than to express intent. On Gemini this
        # selects summary_thinking_budget, which is the value this call already took.
        stage="summarize",
        max_output_tokens=max_output_tokens,
    )
    return response.text, response.truncated


def _backend_name() -> str:
    """Which backend is answering the summarize stage's calls right now.

    Read off the PROVIDER rather than out of config, so a row records what answered rather than what
    the settings happened to say when somebody reads them afterwards. The two can differ: config is
    what the process booted with, and this is the object the call actually went through.
    `get_provider` is cached, so this costs a dict lookup.
    """
    return get_provider().name


# A header line is "AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE." The longest legitimate one across
# 2,912 stored rows is 178 characters DECORATED (~145 raw), so 200 leaves generous headroom while
# staying far under the 512-character column. Not set at 512: that is the storage limit, not a
# plausible length for a header, and a value near it is a symptom rather than a title.
MAX_GENERATED_TITLE = 200


# What is left of summaries.title / summaries.verified_title (both varchar 512) once the decoration
# every stored title carries is subtracted: the ManualCheck tag, the diagnostic tag, and the page
# suffix. Computed from the strings rather than guessed, so it moves if the decoration does.
MAX_STORED_TITLE = (
    512 - len("[ManualCheck] ") - len(" [Diagnostic Study]") - len(" (Pages 9999-9999)")
)


def _usable_title(generated, fallback, source="generated"):
    """The generated header line, or ``fallback`` when the model did not return a header line.

    Measured on the box 2026-08-14: for one row (pages 263-266, 6k of OCR) the title model returned
    ~620 characters of prose. Decorated, that exceeded summaries.title (varchar 512), Postgres
    refused the row, and the per-row commit killed a 124-row job at row 109 - surfacing as the
    generic "something went wrong". Identical output on 2.5-pro and 3.5-flash, so this is the TITLE
    call and not the body model, and it is deterministic at temperature 0: the same document fails
    the same way every time.

    REJECTS rather than truncates, deliberately. A 620-character value is not a long title, it is
    the wrong KIND of answer, and its first 512 characters are not a header either - storing that
    would put a paragraph where a reviewer expects a document header. The row's segmentation title
    is a real header, already shown elsewhere in the UI, so falling back keeps that view coherent.
    Mirrors summary_verify's existing rule that a blank fixed_title falls back to the original.
    """
    # CAPITALS, whatever case the reply came in. TITLE_PROMPT asks for the whole line in capitals and
    # reviewers expect it ("titles should be capital always", the senior reviewer, 2026-10-22), but
    # nothing enforced it, and the audit's corrected title is the hole: on our model 39 of 189
    # audit-corrected titles came back in Title Case (Gemini 5 of 1,318), and every lowercase title
    # on that reviewer's retest records was one. Upper-cased BEFORE the tidy rules, so an audited
    # title goes through the same clean-up as a generated one.
    cleaned = (generated or "").strip().upper()
    garbled = _garbled(cleaned)
    if cleaned and len(cleaned) <= MAX_GENERATED_TITLE and not garbled:
        tidied = tidy_title(cleaned)
        # A generated title naming nobody's document is completed from the row's own title; an
        # audited one is judged against the title it would replace (`audit_title_breaks`).
        return _with_document_type(tidied, fallback) if source == "generated" else tidied
    if garbled:
        logger.warning("%s title garbled; not used", source)
    else:
        logger.warning(
            "%s title unusable (%d chars); falling back to the row title", source, len(cleaned)
        )
    # The FALLBACK needs bounding too, and it did not have it. `row["title"]` is a
    # review_rows.title varchar(512) written verbatim - parse_segment_item only strips, and
    # _store_rows stores `str(row.get("title") or "-")` unmodified - so a 500-character segmentation
    # title plus the decoration above is ~553 characters into a varchar(512). The worker's persist is
    # OUTSIDE the per-row try/except, so that DataError does not fail one row: it kills the whole
    # job, which is the exact incident this function was written to prevent, reached through the one
    # branch the guard skipped.
    #
    # Truncated rather than rejected, unlike the generated case. A 620-character title-model answer
    # is the wrong KIND of answer and its first 512 characters are not a header either; a long
    # SEGMENTATION title is a real header that is merely long, and its front carries the author and
    # facility a reviewer identifies it by. There is also nothing further to fall back to.
    # In capitals too: the row title is a segmentation title, written in title case.
    kept = ((fallback or "").strip().upper() or "-")[:MAX_STORED_TITLE]
    if len((fallback or "").strip()) > MAX_STORED_TITLE:
        logger.warning("row title truncated to %d chars to fit the column", MAX_STORED_TITLE)
    return kept


# A TITLE THAT NAMES A DOCUMENT, AND ONE THAT IS GARBLED. Two reviewer reports of 2026-12-11, both
# on summaries whose audit had flagged the body and been refused ("Flagged, not applied") - the
# audit corrects the TITLE independently, so its title still replaced the model's:
#
#   - "Missing title entirely": the title read "<NAME>, MD" and nothing else - no facility and no
#     document type, over an infectious-disease progress note.
#   - "it really freaked out": a CT title holding the PATIENT's name and OCR garble from the page's
#     header block - "<PATIENT>, <garble with a digit inside its letters>; <...> _ <...> CT OF
#     LUMBAR SPINE WITHOUT CONTRAST".
#
# The audit reads the OCR text only (`summary_verify.VERIFY_PROMPT`), where a header block or a
# logo is broken letters, so it is the one call that can put them there. Measured read-only on the
# live box over every title the audit corrected (4,106, Gemini): 78 corrections do one of three
# things - drop the document type the title named (23), add garble, a digit inside letters or a ";"
# or "_" (5), or bring in the patient's surname (50). Where a reviewer then retyped the title,
# theirs was closer to the ORIGINAL title 19 times and to the correction 5 times - the correction
# was the mistake. So such a correction is not applied (`audit_title_breaks`): at generation, and
# on the Summaries tab and at export, where a stored one shows the model's own title instead.
#
# The model's OWN title is held to two of the same: a garbled one falls back to the row title, as an
# over-long one does (2 of the 24,258 generated titles on the live box), and one that is only an
# author - "NAME, CREDENTIAL" with nothing after it - takes the row title as its document type when
# that names one (10 titles there; 4 more had a row title naming none and stay as they are).
_DOCUMENT_WORD = re.compile(
    r"\b(?:NOTES?|REPORTS?|EVALUATIONS?|EXAM(?:INATION)?S?|CONSULT(?:ATION)?S?|SUMMAR(?:Y|IES)"
    r"|STUD(?:Y|IES)|MRI|CT|X-?RAYS?|ULTRASOUNDS?|LETTERS?|FORMS?|RECORDS?|VISITS?|ASSESSMENTS?"
    r"|H ?& ?P|HISTORY|ORDERS?|REQUESTS?|RESULTS?|LAB(?:ORATORY)?|PANEL|PRESCRIPTIONS?"
    r"|STATEMENTS?|DEPOSITION|TRANSCRIPT|RFA|PR-?\d|P?QME|AME|IME|INVOICE|CLAIM|BILL|DISCHARGE"
    r"|ADMISSION|OPERATIVE|PROCEDURE|INSTRUCTIONS|PLAN|CHART|LOG|FLOWSHEET|EMG|NCS|EKG|ECG|ECHO\w*"
    r"|IMAGING|RADIOGRAPH\w*|SCAN|MAMMOGRA\w*|THERAPY|TREATMENT|SESSION|ENCOUNTER|DOCUMENTATION"
    r"|STATUS|UPDATE|ADDENDUM|QUESTIONNAIRE|DECLARATION|APPLICATION|AUTHORIZATION|REFERRAL"
    r"|NOTICE|PATHOLOGY|BIOPSY)\b",
    re.I,
)
# A token with a digit between letters ("XK4QTRB"), never a test name that has one.
_TOKEN = re.compile(r"[A-Z\d]+")
_DIGIT_INSIDE_LETTERS = re.compile(r"[A-Z]\d+[A-Z]")
_NOT_GARBLED = frozenset({"H1N1", "HBA1C", "A1C", "HGBA1C"})


def _garbled_bits(title: str) -> set[str]:
    """What in ``title``'s header line reads as OCR garble: a token with a digit inside its
    letters, a ";", a "_"."""
    core = split_decoration(title or "")[1].upper()
    tokens = {
        t for t in _TOKEN.findall(core) if _DIGIT_INSIDE_LETTERS.search(t) and t not in _NOT_GARBLED
    }
    return tokens | {c for c in core if c in ";_"}


def _garbled(title: str) -> bool:
    """Whether a title is garbled enough to fall back - a ";" alone is not, a title can list two
    studies that way."""
    return bool(_garbled_bits(title) - {";"})


def names_a_document(title: str) -> bool:
    """Whether ``title``'s header line names a document type - see the note above."""
    return bool(_DOCUMENT_WORD.search(split_decoration(title or "")[1]))


def _with_document_type(title: str, row_title) -> str:
    """``title`` with the row's own title as its document type when it is only an author - see
    the note above. Anything else, or a row title that names no document, is left as it is."""
    row = (row_title or "").strip().upper()
    if names_a_document(title) or not names_a_document(row):
        return title
    if len(title_elements(title)) != 1 or _author_parts(title) is None:
        return title
    return tidy_title(f"{title.rstrip(' .')}. {row}")


def audit_title_breaks(title: str, corrected: str, patient_surname=None) -> str | None:
    """Why the audit's ``corrected`` title must not replace ``title`` - see the note above - or None
    when it may. ``patient_surname`` is the record's patient's; a correction that brings it into
    the title is refused (the model's own title may name the patient, as on a patient's statement,
    and is not judged here)."""
    if names_a_document(title) and not names_a_document(corrected):
        return "dropped the document type"
    if _garbled_bits(corrected) - _garbled_bits(title):
        return "added garbled text"
    surname = (patient_surname or "").strip().upper()
    if len(surname) >= 3:
        found = re.compile(rf"(?<![A-Z]){re.escape(surname)}(?![A-Z])")
        before, after = (split_decoration(t or "")[1].upper() for t in (title, corrected))
        if found.search(after) and not found.search(before):
            return "added the patient's name"
    return None


def page_phrase(pages) -> str:
    """``page 7`` / ``pages 7 and 8`` / ``pages 7, 8 and 11`` - the page numbers, in reading order.

    Public because the worker composes the reviewer-facing reason for an unreadable row from it, and
    that sentence must name the same pages, the same way, as the notice the reader sees.

    Deliberately number-agnostic in the sentences that use it: both notices below are worded so the
    singular and plural forms read correctly without a second verb form to keep in step.
    """
    numbers = sorted({int(p) for p in pages})
    if not numbers:
        return ""
    if len(numbers) == 1:
        return f"page {numbers[0]}"
    listed = ", ".join(str(n) for n in numbers[:-1])
    return f"pages {listed} and {numbers[-1]}"


# Built in CODE, never model-generated. A model asked to describe a page it cannot read is the exact
# shape that invents content, and this text ships in a medical-legal deliverable. Leads with the word
# a reader is meant to take away ("unintelligible", Adrian's own term for this), then says what
# happened, and carries NO page content - the unreadable text itself never appears anywhere.
#
# Wording follows the house line already in errors.EmptyExtractionError.user_message, minus its
# "may be blank" hedge: that message covers a case where blank and failed cannot be told apart, and
# here they can - these pages ERRORED, so claiming they might be blank would be less accurate.
_NOTICE_LEAD = "Unintelligible: the text recognizer could not read {phrase} of this document"


def unreadable_notice(pages) -> str:
    """The WHOLE body of a row where nothing could be read, in place of a summary."""
    return _NOTICE_LEAD.format(phrase=page_phrase(pages)) + ", so there was no text to summarize."


def notice_pages(unreadable_pages, page_offset) -> list:
    """The page numbers the notice should CITE, in the numbering the summary body above it uses.

    `report["errored"]` is always in RECORD pages - `ocr.extract_pages_with_report` appends the loop
    variable, before any offset. That is right for every category but one. A deposition's body cites
    the TRANSCRIPT's own printed numbers, because `_deposition_pages_block` hands the model markers
    already shifted by `page_offset` and tells it to "cite them exactly as given". So the notice was
    naming pages in a different numbering from the paragraphs directly above it, with nothing saying
    so - on a 60-page transcript the two can be a hundred apart, and both look like page numbers.

    `page_offset` is None for every non-deposition row and for a deposition whose offset could not
    be established; in both cases the body cites record pages or nothing, and the record numbers are
    already the right answer.

    A shifted number that lands at or below zero is NOT emitted. That is a page preceding the
    transcript's own page 1, and inventing "page 0" for it would be a worse citation than the record
    number - so the whole notice falls back to record pages rather than mixing the two. #259 was the
    general form of that defect: such a page is now marked as front matter in the source text
    (`ocr.page_marker`) rather than labelled ``Page 0:``, so the body has no zero to cite either.
    """
    if page_offset is None:
        return list(unreadable_pages)
    shifted = [int(p) + page_offset for p in unreadable_pages]
    if any(page <= 0 for page in shifted):
        return list(unreadable_pages)
    return shifted


def partial_unreadable_notice(pages) -> str:
    """The sentence appended to a summary built from a row's READABLE pages, naming the rest.

    Separate wording from ``unreadable_notice`` because the reader's question differs: there IS a
    summary above this sentence, and what they need to know is that it does not cover everything.
    """
    return (
        _NOTICE_LEAD.format(phrase=page_phrase(pages))
        + ", so that content is not covered by this summary."
    )


# Built in CODE for the same reason as _NOTICE_LEAD: it ships in a medical-legal deliverable, and a
# model asked to describe pages that were deliberately withheld from it has nothing to describe.
#
# WHY THIS EXISTS. An embedded records review is split off as its own row and EXCLUDED, which is what
# the senior reviewer wants - the evaluation is summarized, the review inside it is not, because it
# recites documents that appear in their own right elsewhere in the deliverable. But an excluded row
# produces no Summary at all, so those pages vanished from the report with nothing said. Asked what
# he wanted, his answer was a tag rather than inclusion (2026-08-26):
#
#     "A potentially easier solution would be to just put in a tag in the summary that there is an
#      embedded medical record review."
#
# Says "which is not summarized here" rather than "was excluded": the reader is being told where the
# content is not, and "excluded" invites the question of who excluded it and why.
_EMBEDDED_REVIEW_LEAD = "{phrase} an embedded review of medical records"


def embedded_review_notice(pages) -> str:
    """The sentence appended to the evaluation that an excluded records-review block belongs to.

    Singular and plural are both written out rather than shared behind a number-agnostic phrasing.
    ``page_phrase`` above takes the other approach - wording its callers so one form fits both - but
    that works because those sentences never need the VERB to agree. Here it does, and "Pages 45
    contain" in a medical-legal deliverable reads as carelessness.
    """
    numbers = sorted({int(p) for p in pages})
    if not numbers:
        return ""
    span = (
        f"Pages {numbers[0]}-{numbers[-1]} contain"
        if len(numbers) > 1
        else f"Page {numbers[0]} contains"
    )
    return _EMBEDDED_REVIEW_LEAD.format(phrase=span) + ", which is not summarized here."


def _decorated_title(title: str, row) -> str:
    """``title`` as a summary stores it: the row's review markers around it and its pages after."""
    manual_tag, diag_tag = _row_tags(row)
    return f"{manual_tag}{title}{diag_tag} (Pages {row['start']}-{row['end']})"


def _row_tags(row) -> tuple[str, str]:
    """The two internal review markers a stored title carries: ``[ManualCheck] `` and
    `` [Diagnostic Study]``.

    Shared by the summary path and the notice path so an unreadable row's header is decorated exactly
    like every other row's - the export strips both either way, and the app shows both.
    """
    diag_tag = " [Diagnostic Study]" if str(row["category"]) == "3" else ""
    manual_tag = "[ManualCheck] " if str(row["flag"]).strip().lower() == "x" else ""
    return manual_tag, diag_tag


# The three internal markers `_row_tags` applies, as patterns compiled once.
#
# Every whitespace run is BOUNDED, and that is load-bearing rather than tidiness. A leading `\s*` in a
# SUBSTITUTION pattern is super-linear: the engine may start a match at each of n positions and scan a
# whitespace run of length n from each. Sonar reports exactly that ("Simplify this regular expression
# to reduce its runtime, as it has super-linear performance due to backtracking"). `_PAGES_SUFFIX`
# already avoided it by having no leading `\s*` - its previous comment said so - but the
# diagnostic-tag pattern carried one at BOTH ends, and lifting that line into this module turned a
# finding accepted on its old line into a new-code issue that failed the quality gate.
#
# A bounded run is linear by construction: at most 8 repetitions from any starting position. 8 is far
# past anything real, since `_row_tags` emits exactly one space on either side, so nothing these have
# ever matched stops matching. Possessive quantifiers are NOT what makes this safe and have been
# dropped: Sonar's Python analyzer does not appear to model them - they only reached `re` in 3.11 - so
# a pattern whose safety argument rests on `++` reads to it as nested repetition.
#
# The en dash is an escape rather than the character itself: the web view renders ranges with one, so
# it has to be matched, but as a literal it is an ambiguous-Unicode finding (ruff RUF001).
_PAGES_SUFFIX = re.compile(
    r"\(pages\s{1,8}\d{1,9}\s{0,8}[-\u2013]\s{0,8}\d{1,9}\)\s{0,8}$", re.IGNORECASE
)
_MANUAL_CHECK_PREFIX = re.compile(r"^\[ManualCheck\]\s{0,8}")
_DIAGNOSTIC_TAG = re.compile(r"\s{0,8}\[Diagnostic Study\]\s{0,8}")


# A title names the FACILITY, never where it is. Adam Flake flagged it on three records on
# 2026-09-24 ("addresses are being summarized into the document titles") and the reviewers' own
# deliverables agree: 0 of 80 entry headers across their three reference MRRs carry a street, a
# suite, a state or a ZIP. The prompt says so too; this is the deterministic half, because the
# model copies the letterhead's address line with the name often enough to have been reported.
#
# Parsed rather than matched as one pattern. The title is split on its own separators (period,
# comma, spaced dash) and a PIECE is dropped only when the piece as a whole is unmistakably an
# address. A bare city is NOT dropped - "BAKERSFIELD" is indistinguishable from a facility word -
# unless it sits directly before a state + ZIP, where it can only be the address. Per-piece
# fullmatch on short strings keeps every pattern linear, which is the property #162 and #312 had to
# restore after Sonar refused a backtracking one.
_TITLE_SEPARATOR_RE = re.compile(r"(\s{0,4}[.,]\s{0,4}|\s{1,4}[-\u2013]\s{1,4})")
_STREET_SUFFIX = (
    "STREET|ST|AVENUE|AVE|BOULEVARD|BLVD|DRIVE|DR|ROAD|RD|WAY|LANE|LN|HIGHWAY|HWY|PARKWAY|PKWY"
    "|COURT|PLACE|CIRCLE|CIR|TERRACE|TER|PLAZA"
)
# What follows SUITE/STE/UNIT/#: a number (`510`, `2B`, `A-1`) or a single letter (`STE A`).
# Anything else is a word, and a word straight after them is not a suite. The keyword was once
# allowed to run into its "number", so `STEVE K` read as `STE` + `VE` + `K`: the first name came
# out of every title by a STEVE, STEVEN, STEPHEN or STELLA (a short surname went with it), and
# `UNITED HEALTH` read as `UNIT` + `ED` + `HEALTH`. The senior reviewer, 2026-11-23, on both models:
# "the AI for some reason doesn't want to type the name Steve or Steven" - the export ran this rule
# over titles a reviewer typed too, so even a hand-typed name was taken back out.
_SUITE_NUMBER = r"(?:[A-Z]|[A-Z-]{0,3}\d[A-Z0-9-]{0,5})"
_SUITE_KEYWORD = re.compile(r"SUITE|STE|UNIT|#", re.I)
# 5300 CALIFORNIA AVE / 16530 VENTURA BLVD STE 510 / 9330 STOCKDALE HWY SUITE #100 / 1234 E. MAIN
# DR 200. A word may carry a period (`E.`, `N.`): `without_address` keeps the period of a direction
# after a street number from splitting the street in two. What may follow it in the same piece is
# `_is_street_piece`'s.
_STREET = re.compile(
    rf"\d{{1,6}}[A-Z]?(?: [A-Z0-9'#/&.-]{{1,20}}){{1,5}} (?:{_STREET_SUFFIX})\.?"
    + rf"(?: (?:SUITE|STE|UNIT|APT|#)\.?(?: ?#? ?{_SUITE_NUMBER})?)?(?: #?\d{{1,6}}[A-Z]?)?",
    re.I,
)
_ADDRESS_PIECES = (
    # SUITE 105 B / STE 510 / UNIT 4 / #200 / SUITE # 300, a word allowed after the number (SUITE
    # 2ND FLOOR). A bare "STE" piece - "STE. 100" splits on its own period - is
    # `_mark_bare_suite`'s.
    re.compile(
        rf"(?:SUITE|STE|UNIT|APT) (?:# ?)?{_SUITE_NUMBER}(?: [A-Z0-9-]{{1,6}})?"
        rf"|# ?{_SUITE_NUMBER}(?: [A-Z0-9-]{{1,6}})?",
        re.I,
    ),
    re.compile(r"(?:[A-Z][A-Z'-]{1,20} ){0,3}(?:CA|CALIFORNIA|[A-Z]{2}) \d{5}(?:-\d{4})?", re.I),
    re.compile(r"(?:PH|PHONE|TEL|FAX|F|T)?:? ?\(?\d{3}\)?[ -]?\d{3}-\d{4}", re.I),
)
_STATE_ZIP = _ADDRESS_PIECES[1]
# A number is address only when it follows an address piece - a suite number split off by its own
# period, or a ZIP after a street. Anywhere else it is content: "WORK STATUS REPORT NO. 12345"
# lost its report number when any five-digit piece was taken for a ZIP (Adrian, #396).
_BARE_NUMBER = re.compile(r"\d{1,6}(?:-\d{4})?")
_CITY = re.compile(r"(?:[A-Z][A-Z'-]{1,20} ){0,2}[A-Z][A-Z'-]{1,20}", re.I)
# A city with its state and NO ZIP - "LYNWOOD, CA" or "LYNWOOD CA". Adam Flake flagged exactly that
# on 2026-09-24, on a record whose titles the ZIP-anchored rules above had already been run past.
# The abbreviation "CA" only, deliberately. A general two-letter "state" piece would also match a
# credential such as "MD" or "PT", and the spelled-out state would take "STATE OF CALIFORNIA" - an
# issuing body on DWC forms, not an address - which a replay over the live box caught removing on
# five titles. A piece naming an organisation is never taken for a city, so "VALLEY MEDICAL GROUP,
# CA" keeps its name.
_STATE_ONLY = re.compile(r"CA")
_CITY_STATE = re.compile(r"(?:[A-Z][A-Z'-]{1,20} ){1,3}CA")
# "M.D., LYNWOOD, CA. PR-2" splits into "D", ".", "", ", ", ... - removing the address can leave the
# credential's own period next to the next separator. Collapsed after the rejoin.
_DOUBLED_SEPARATOR = re.compile(r"([.,])[ \t]{0,4}[.,]")
_ORGANISATION = re.compile(
    r"\b(?:GROUP|MEDICAL|CENTERS?|CENTRE|CLINICS?|HOSPITAL|INSTITUTE|INC|LLC|ASSOCIATES|HEALTH"
    + r"|IMAGING|RADIOLOGY|THERAPY|CARE|SERVICES|PHYSICIANS|ORTHOPA?EDICS?|CHIROPRACTIC|PARTNERS)\b",
    re.I,
)


def _mark_bare_suite(pieces: list[tuple[str, str]], drop: list[bool]) -> None:
    """Mark a bare SUITE/STE/UNIT/# piece and its number as address, in place.

    `STE. 100` splits on its own period into `STE` and `100`. The keyword alone is a suite only with
    its number next to it: `STE. MARIE` is a saint's name (`_NAME_PREFIX` keeps it whole)."""
    for i, (_, raw) in enumerate(pieces[:-1]):
        nxt = pieces[i + 1][1].strip()
        if _SUITE_KEYWORD.fullmatch(raw.strip()) and re.fullmatch(_SUITE_NUMBER, nxt, re.I):
            drop[i] = drop[i + 1] = True


def _mark_street_before(pieces: list[tuple[str, str]], drop: list[bool], city: int) -> None:
    """Mark the street in front of the city at ``city`` as address, in place: a piece opening on a
    street number (`_is_street_lead`), or a street a direction's period cut in two - `1234 E` and
    the street's name after it."""
    before = pieces[city - 1][1].strip()
    if _is_street_lead(before):
        drop[city - 1] = True
    elif (
        city >= 2
        and _NUMBER_AND_DIRECTION.fullmatch(pieces[city - 2][1].strip())
        and _PLACE_WORDS.fullmatch(before)
        and not _names_no_place(before)
    ):
        drop[city - 2] = drop[city - 1] = True


def _mark_city_state(pieces: list[tuple[str, str]], drop: list[bool]) -> None:
    """Mark a city standing before a state (with or without its ZIP) as address, in place - and
    the street piece in front of that city, when it opens on a street number (`_is_street_lead`)."""
    for i, (_, raw) in enumerate(pieces):
        piece = raw.strip()
        if drop[i] or not i or _ORGANISATION.search(piece):
            continue
        nxt = pieces[i + 1][1].strip() if i + 1 < len(pieces) else ""
        is_city = _CITY.fullmatch(piece) or _SUITE_AND_CITY.fullmatch(piece)
        if is_city and (_STATE_ZIP.fullmatch(nxt) or _STATE_ONLY.fullmatch(nxt)):
            # Only a city can stand directly before a state - after its suite, at most.
            drop[i] = drop[i + 1] = True
            _mark_street_before(pieces, drop, i)
        elif _CITY_STATE.fullmatch(piece):
            drop[i] = True


# THE REST OF AN ADDRESS THE PIECE RULES ABOVE MISSED. A reviewer, 2026-12-09: "<NAME>, D.C.
# 4240 <STREET> AVENUE <CITY>, DOCTOR'S FIRST REPORT OF OCCUPATIONAL INJURY OR ILLNESS" - the
# city followed the street in the same piece, with no comma, so the street rule (a whole piece)
# never matched. Measured on the live box the same day, over the titles shown to reviewers: 79
# street addresses had got past the piece rules, and every reviewer who retyped such a title (63)
# took the street out. Their shapes, each handled here:
#
#   - the city after the street, with no comma between ("4240 <STREET> AVENUE <CITY>");
#   - a direction's own period splitting the street ("1234 E. <STREET> DR.");
#   - the ZIP running straight into the next element ("..., CA 92501 TREATMENT NOTE"), and the
#     state doing so without a ZIP after a street and its city ("..., <CITY>, CA PROGRESS NOTE");
#   - a street printed without its suffix ("1234 S <STREET> UNIT B, <CITY>, CA 92501"), which is a
#     street only because a city and state follow it.
#
# What stays: a facility whose name opens on a number ("168 <NAME> ACUPUNCTURE CENTER" - 7 titles in
# the replay), because no street suffix, suite or city-and-state marks it as an address; and any
# piece naming an organisation or a document, so a street never takes a facility or the document
# type with it. Each rule needs a street number or a state with its ZIP before it acts.
_DIRECTION = re.compile(r"(?:N|S|E|W|NE|NW|SE|SW|NORTH|SOUTH|EAST|WEST)\.?", re.I)
_PLACE_WORD = re.compile(r"[A-Z][A-Z'-]{1,20}", re.I)
# A direction's own period inside a street, kept from splitting the street: `1234 E. MAIN DR` and
# `1234 E. <NAME> E. <NAME> AVE.` - one more each pass, up to four. Only a direction the street's
# suffix still follows: after the suffix ("1234 OAK AVE S. TREATMENT NOTE") the period ends the
# street, and keeping it would hold the next element in the street's piece.
_KEPT_PERIOD = "\ue000"
_DIRECTION_PERIOD = re.compile(
    r"(\b\d{1,6}[A-Z]?(?: [A-Z0-9'#/&\ue000-]{1,20}){0,4} [NSEW])\."
    + rf"(?= (?:[A-Z0-9'#/&.\ue000-]{{1,20}} ){{0,4}}(?:{_STREET_SUFFIX})\b)",
    re.I,
)
# A state and its ZIP inside a piece, with more of the title after it.
_GLUED_ZIP = re.compile(r"\b(?:CA|CALIFORNIA)\.? \d{5}(?:-\d{4})?\b(?=[ \t]{1,4}\S)", re.I)
# The state glued to the element after it, its ZIP missing or misread: `CA PROGRESS NOTE`.
_GLUED_STATE = re.compile(
    r"(?:CA|CALIFORNIA)\.?(?: \d{3,5}(?:-\d{1,4})?)?[ \t]{1,4}(?=[A-Z])", re.I
)
# A state after an address piece, its ZIP misread by a digit or two: `CA 9150`.
_STATE_AFTER_ADDRESS = re.compile(r"(?:CA|CALIFORNIA)\.?(?: \d{3,5}(?:-\d{1,4})?)?", re.I)
_STREET_LEAD = re.compile(r"\d{1,6}[A-Z]?(?: [A-Z0-9'#/&.-]{1,20}){1,6}", re.I)
_NUMBER_AND_DIRECTION = re.compile(r"\d{1,6}[A-Z]? [NSEW]", re.I)
_PLACE_WORDS = re.compile(r"[A-Z][A-Z'-]{1,20}(?: [A-Z][A-Z'-]{1,20}){0,3}", re.I)
_SUITE_AT_END = re.compile(
    r"\d{1,6}[A-Z]?(?: [A-Z0-9'/&.-]{1,20}){1,5}"
    + rf" (?:SUITE|STE|UNIT|APT|#) ?#? ?{_SUITE_NUMBER}",
    re.I,
)
# A suite and the city after it, before the state: `SUITE 100 <CITY>, CA 92501`.
_SUITE_AND_CITY = re.compile(
    rf"(?:(?:SUITE|STE|UNIT|APT) #? ?|# ?){_SUITE_NUMBER}(?: [A-Z][A-Z'-]{{1,20}}){{1,3}}", re.I
)
# ... and the same with the state in the piece too: `#100 <CITY> CA 92501`.
_SUITE_CITY_STATE = re.compile(
    rf"(?:(?:SUITE|STE|UNIT|APT) #? ?|# ?){_SUITE_NUMBER}(?: [A-Z][A-Z'-]{{1,20}}){{0,3}},?"
    + r" (?:CA|CALIFORNIA)\.?(?: \d{3,5}(?:-\d{1,4})?)?",
    re.I,
)


def _names_no_place(text: str) -> bool:
    """Whether ``text`` names an organisation or a document, so it is not part of an address."""
    return bool(_ORGANISATION.search(text) or _NAMES_A_DOCUMENT.search(text))


def _is_street_piece(piece: str) -> bool:
    """A street, with at most a direction and its city after it in the same piece. The street's
    own name may be anything ("1234 MEDICAL CENTER DRIVE"); what follows it may not name an
    organisation or a document, so a street never takes a facility or a document type with it."""
    street = _STREET.match(piece)
    if not street:
        return False
    rest = piece[street.end() :].split()
    if rest and _DIRECTION.fullmatch(rest[0]):
        rest = rest[1:]
    return (
        len(rest) <= 3
        and all(_PLACE_WORD.fullmatch(word) for word in rest)
        and not _names_no_place(" ".join(rest))
    )


def _is_street_lead(piece: str) -> bool:
    """A piece that opens on a street number and names nothing else - a street printed without
    its suffix. Address only when a city and state follow it (`_mark_city_state`)."""
    return bool(_STREET_LEAD.fullmatch(piece)) and not _names_no_place(piece)


def _is_address_piece(piece: str) -> bool:
    if _is_street_piece(piece):
        return True
    if _SUITE_AT_END.fullmatch(piece) and not _names_no_place(piece):
        return True
    if _SUITE_CITY_STATE.fullmatch(piece):
        return True
    return any(p.fullmatch(piece) for p in _ADDRESS_PIECES)


def _split_glued_zip(pieces: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Each piece in which a state and ZIP run into more text, cut into what stood before them, the
    state and ZIP, and the rest as an element of its own."""
    out: list[tuple[str, str]] = []
    for sep, piece in pieces:
        found = _GLUED_ZIP.search(piece)
        if not found:
            out.append((sep, piece))
            continue
        before, rest = piece[: found.start()].strip(), piece[found.end() :].strip()
        if before:
            out.append((sep, before))
        out.append((" " if before else sep, found.group(0)))
        out.append((". ", rest))
    return out


def _split_glued_state(pieces: list[tuple[str, str]], drop: list[bool]) -> None:
    """A state with no ZIP glued to the next element, cut off it - only right after a street that
    is already marked, or after a street and its city - in place."""
    for i in range(len(pieces) - 1, 0, -1):
        sep, piece = pieces[i]
        found = _GLUED_STATE.match(piece)
        if not found or drop[i]:
            continue
        after_street = drop[i - 1] and _is_street_piece(pieces[i - 1][1].strip())
        city = pieces[i - 1][1].strip()
        after_city = (
            i > 1
            and drop[i - 2]
            and _CITY.fullmatch(city) is not None
            and not _names_no_place(city)
        )
        if after_street or after_city:
            pieces[i : i + 1] = [(sep, found.group(0).strip()), (". ", piece[found.end() :])]
            drop[i : i + 1] = [False, False]


def without_address(title: str) -> str:
    """``title`` with any street, suite, city-before-ZIP, state/ZIP or phone piece removed.

    A piece is removed together with the separator in front of it, so the header keeps the shape
    ``AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE`` and no doubled punctuation is left behind.
    Everything that is not an address is returned byte for byte."""
    kept_periods = title or ""
    for _ in range(4):
        kept_periods, protected = _DIRECTION_PERIOD.subn(r"\1" + _KEPT_PERIOD, kept_periods)
        if not protected:
            break
    parts = _TITLE_SEPARATOR_RE.split(kept_periods)
    # parts alternates piece, separator, piece, ... ; pair each piece with the separator before it.
    pieces = [
        (parts[i - 1] if i else "", parts[i].replace(_KEPT_PERIOD, "."))
        for i in range(0, len(parts), 2)
    ]
    pieces = _split_glued_zip(pieces)
    drop = [_is_address_piece(piece.strip()) for _, piece in pieces]
    _split_glued_state(pieces, drop)
    _mark_bare_suite(pieces, drop)
    _mark_city_state(pieces, drop)
    for i in range(1, len(pieces)):
        piece = pieces[i][1].strip()
        if drop[i - 1] and (_BARE_NUMBER.fullmatch(piece) or _STATE_AFTER_ADDRESS.fullmatch(piece)):
            # `STE. 100` splits on its own period and leaves the number behind; a ZIP follows a
            # street, and so does a state, its ZIP sometimes misread.
            drop[i] = True
    if not any(drop):
        return title
    kept = _kept_pieces(pieces, drop)
    if kept and pieces and drop[0]:
        kept[0] = ("", kept[0][1])
    return _DOUBLED_SEPARATOR.sub(r"\1", "".join(sep + piece for sep, piece in kept)).strip()


def _separator_rank(sep: str) -> int:
    """A period ends an element, a comma or a dash only parts it."""
    if "." in sep:
        return 2
    if "," in sep:
        return 1
    return 0


def _kept_pieces(pieces: list[tuple[str, str]], drop: list[bool]) -> list[tuple[str, str]]:
    """The pieces left once an address is cut. The piece after a cut keeps the stronger of its own
    separator and the cut's first: "D.C. 4240 <STREET> AVENUE <CITY>, DOCTOR'S FIRST REPORT" ends
    the author's element with the period it had, not the comma that followed the city."""
    kept: list[tuple[str, str]] = []
    cut_sep = None
    for (sep, piece), gone in zip(pieces, drop, strict=True):
        if gone:
            cut_sep = sep if cut_sep is None else cut_sep
            continue
        if cut_sep is not None and _separator_rank(cut_sep) > _separator_rank(sep):
            sep = cut_sep
        kept.append((sep, piece))
        cut_sep = None
    return kept


# NO DATE IN A TITLE. TITLE_PROMPT says "Never include ... dates": the date is a column of its own
# on the Summaries tab and in the letter. A reviewer, 2026-12-09, on both models: "WORK STATUS
# REPORT (4/24/2026)" over a summary dated 04/23/2026, and "... CT OF THE LEFT UPPER EXTREMITY WITHOUT
# CONTRAST 10/20/2023." Measured on the live box the same day, over 23,535 summaries: 194 titles
# carried a date (173 at the end, 10 in brackets, 15 inside the line); where the title's date could
# be set beside the summary's own, 34 of 151 named a DIFFERENT day; and of the reviewers who retyped
# such a title, 115 of 117 took the date out - none ever typed a date into a title that had none.
#
# So a date comes out, whatever the model wrote, with the word that introduced it ("DATED", "DOS",
# "DATE OF SERVICE", "ON", "OF" ...), the brackets around it, and the second date of a range. Only a
# whole date: a day, month and year in figures (01/20/2026, 1-20-26, 2026-01-20) or with the month's
# name ("JANUARY 20, 2026", "20 JAN 2026", "21-JAN-2026", "JANUARY 2026"). The dashed day-month-year
# form is what a Concentra report prints at the end of its own title, and the senior reviewer's
# error log of 2026-12-17 asked for it: "The date of service belongs in the date field, not the
# title". A bare year, a month and day without a
# year, a spine level ("L4-5") or a form's number are left alone, and a title with no date is
# returned byte for byte. A reviewer's own title is never touched (`presentable_title`).
_MONTH_NAME = (
    r"(?:JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUNE?|JULY?|AUG(?:UST)?"
    r"|SEP(?:T(?:EMBER)?)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)"
)
_A_DATE = (
    r"(?:(?P<m>\d{1,2})(?P<s>[/.-])(?P<d>\d{1,2})(?P=s)(?:\d{4}|\d{2})"
    r"|(?:19|20)\d{2}-(?P<im>\d{1,2})-(?P<id>\d{1,2})"
    rf"|{_MONTH_NAME}\.?[ -]\d{{1,2}}(?:ST|ND|RD|TH)?[ ,-]{{1,2}}(?:19|20)\d{{2}}"
    rf"|\d{{1,2}}[ -]{_MONTH_NAME}\.?[ ,-]{{1,2}}(?:19|20)\d{{2}}"
    rf"|{_MONTH_NAME}\.?,? (?:19|20)\d{{2}})(?![0-9A-Z/])"
)
_TITLE_DATE = re.compile(r"(?<![A-Z0-9/.-])" + _A_DATE, re.I)
# The second date of a range is read without the look-behind: it stands right after the dash.
_RANGE_END = re.compile(r"[ \t]{0,3}(?:-|\u2013|TO|THROUGH|THRU|AND|&)[ \t]{0,3}" + _A_DATE, re.I)
# What introduces a date, longest first so "DATE OF SERVICE" goes whole, not as "OF".
_DATE_LEADS = (
    "DATES OF SERVICE",
    "DATE OF SERVICE",
    "DATE OF INJURY",
    "DATE OF EXAM",
    "DATE OF VISIT",
    "D.O.S.",
    "AS OF",
    "TAKEN ON",
    "SIGNED ON",
    "DATED",
    "DATE",
    "DOS",
    "ON",
    "FROM",
    "OF",
    "FOR",
)
# What is left where a date was cut out of the middle: ", ." and a doubled period.
_COMMA_BEFORE_PERIOD = re.compile(r",[ \t]{0,4}\.")
_SPACES = re.compile(r"[ \t]{2,}")
_JOINT_PUNCTUATION = " ,;:-\u2013"


def _is_whole_date(found: re.Match) -> bool:
    """Whether a numeric match is a real day: a month of 1-12 and a day of 1-31."""
    month = found.group("m") or found.group("im")
    day = found.group("d") or found.group("id")
    if month is None:
        return True
    return 1 <= int(month) <= 12 and 1 <= int(day) <= 31


def _ends_with_word(text: str, word: str) -> bool:
    """Whether ``text`` ends with ``word`` as a whole word."""
    if not text.upper().endswith(word):
        return False
    before = text[: len(text) - len(word)]
    return not before or not before[-1].isalnum()


def _date_lead(text: str) -> tuple[int, bool]:
    """Where the words that introduce a date start at the end of ``text`` - up to two of them, a
    colon after one, and an opening bracket before them - and whether a bracket was taken."""
    end = len(text.rstrip())
    for _ in range(2):
        head = text[:end].rstrip().rstrip(":").rstrip()
        word = next((w for w in _DATE_LEADS if _ends_with_word(head, w)), None)
        if word is None:
            break
        end = len(head) - len(word)
    head = text[:end].rstrip()
    if head.endswith("("):
        return len(head) - 1, True
    return end, False


def _joined(left: str, right: str, *, comma_ends_element: bool = False) -> str:
    """``left`` and ``right`` put back together where something was cut out between them, with no
    stray separator. With ``comma_ends_element``, a comma before a word that is not a credential
    ends the element: the author's credential slot was emptied, so what follows is the facility."""
    left, right = left.rstrip(), right.lstrip()
    if left.endswith("(") and right.startswith(")"):
        # an empty bracket is left where the cut thing stood alone inside it
        left, right = left[:-1].rstrip(), right[1:].lstrip()
    if comma_ends_element and left.endswith(",") and right.startswith(","):
        right = right[1:].lstrip()
    if not left:
        return right.lstrip(_JOINT_PUNCTUATION + ".")
    if not right:
        return left.rstrip(_JOINT_PUNCTUATION)
    if right[0] in ".,;:)":
        return left.rstrip(_JOINT_PUNCTUATION) + right
    if comma_ends_element and left.endswith(","):
        first = right.split(maxsplit=1)[0].rstrip(",.")
        if not (_CREDENTIAL.fullmatch(first) or _CREDENTIAL.fullmatch(first + ".")):
            return left[:-1] + ". " + right
    return left + " " + right


def _tidy_joints(text: str) -> str:
    """One space, one period: what a cut can leave behind."""
    text = _COMMA_BEFORE_PERIOD.sub(".", _SPACES.sub(" ", text))
    return _DOUBLED_PERIOD.sub(".", text).strip()


def _date_span(core: str, found: re.Match) -> tuple[int, int]:
    """The span to cut for one date: the words introducing it, its brackets, and a range's end."""
    end = found.end()
    while (more := _RANGE_END.match(core, end)) and _is_whole_date(more):
        end = more.end()
    start, bracket = _date_lead(core[: found.start()])
    closing = re.match(r"[ \t]{0,3}\)", core[end:])
    if bracket and closing:
        end += closing.end()
    return start, end


def without_dates(title: str) -> str:
    """``title`` with every whole date taken out - see the note above. Decoration is kept where it
    was, so this is safe on a stored title. Returns ``title`` itself, byte for byte, when it names
    no date."""
    head, core, tail = split_decoration(title or "")
    cleaned, at = core, 0
    while found := _TITLE_DATE.search(cleaned, at):
        if not _is_whole_date(found):
            at = found.end()
            continue
        start, end = _date_span(cleaned, found)
        cleaned = _joined(cleaned[:start], cleaned[end:])
        at = min(start, len(cleaned))
    if cleaned == core:
        return title
    return head + _tidy_joints(cleaned) + tail


# NO LICENSE NUMBER IN A TITLE. A reviewer, 2026-12-09: "<NAME>, LIC. AC<NUMBER>. <CLINIC>.
# ACUPUNCTURE TREATMENT NOTE." - the signature block printed "Lic# AC<NUMBER>" where a credential
# goes,
# and the title model copied it into the credential's place. A license number is not a credential,
# and names nobody a reader knows. Measured on the live box the same day: titles carrying "STATE
# LIC. 12345", "LIC. AC12345", "LICENSE 12345", "STATE BAR NO. 12345" or a bare "AC12345" where the
# credential goes; every reviewer who retyped one (38) took the number out, and none of them put a
# credential in its place - "L.AC." included - so nothing is put there here either. The number goes
# with the word that names it ("LIC", "LICENSE", "STATE LIC", "BAR", "NPI"); a credential slot left
# holding only "STATE LIC." goes too, and when the slot is left empty the author's element ends
# with the name. "LICENSED ..." and "DRIVER LICENSE" - a document type, with no number - stay.
_LICENSE_NUMBER = re.compile(
    r"(?<![A-Z0-9])(?:(?:STATE|CA|CAL\.?|CALIF\.?|CALIFORNIA)[ \t]{1,3})?"
    + r"(?:LIC(?:ENSE)?|BAR)\b\.?(?:[ \t]{0,3}(?:NO\b\.?|NUMBER|#))?[ \t,]{0,3}[:#]?[ \t]{0,3}"
    + r"(?P<id>[A-Z]{0,3}[ -]?\d{3,9})(?![0-9])"
    + r"|(?<![A-Z0-9])NPI(?:[ \t]{0,3}(?:NO\b\.?|#))?:?[ \t]{0,3}\d{10}(?![0-9])",
    re.I,
)
# What can be left in the credential slot once the number is gone, or what stood there alone.
_LICENSE_SLOT = re.compile(
    r"(?:(?:STATE|CA|CAL\.?|CALIF\.?|CALIFORNIA)[ \t]{1,3})?"
    + r"LIC(?:ENSE)?\b\.?(?=[ \t]{0,3}(?:[,.]|$))"
    + r"|[A-Z]{1,3}\d{4,9}\b\.?(?=[ \t]{0,3}(?:[,.]|$))",
    re.I,
)


def _without_license_slot(core: str) -> str:
    """``core`` with a credential slot that holds only a license word or a license code emptied."""
    name, comma, rest = core.partition(", ")
    found = _LICENSE_SLOT.match(rest) if comma and name.strip() else None
    if not found:
        return core
    return _joined(name + ",", rest[found.end() :], comma_ends_element=True)


def without_license_numbers(title: str) -> str:
    """``title`` with every license number taken out - see the note above. Decoration is kept where
    it was. Returns ``title`` itself, byte for byte, when it carries none."""
    head, core, tail = split_decoration(title or "")
    cleaned = core
    while found := _LICENSE_NUMBER.search(cleaned):
        end = found.end()
        if found.group("id") and _STREET.match(cleaned, found.start("id")):
            # "STATE LIC, 1234 <STREET> AVE": the number opens a street, not a license
            end = found.start("id")
        cleaned = _joined(cleaned[: found.start()], cleaned[end:], comma_ends_element=True)
    cleaned = _without_license_slot(cleaned)
    if cleaned == core:
        return title
    return head + _tidy_joints(cleaned) + tail


# FIRST NAME FIRST. The title prompt asks for "JANE SMITH, M.D.", but a letterhead or signature
# block printed surname-first is copied as printed: "SMITH, JOHN PAUL III, M.D.". Reviewer feedback,
# 2026-10-01: the rest of the documents read First Last, and a mix looks unfinished. Measured on the
# live box over the last 30 days: 48 titles opened surname-first against 1,465 first-name-first, on
# Gemini (43) and the self-hosted model (5) alike, so this is a property of the documents and not of
# one model - which is why it is fixed here rather than in a prompt.
#
# Rewritten only in the one shape that cannot be anything else: SURNAME, GIVEN NAMES, CREDENTIAL -
# exactly two commas before a recognised credential. "JANE SMITH, M.D., PH.D." is untouched (its
# second element is itself a credential), and so is a title with no credential, where "SMITH, JANE"
# cannot be told apart from "SMITH, D.C.". A suffix (JR, III ...) moves to after the surname.
_CREDENTIAL = re.compile(
    r"(?:M\.? ?D|D\.? ?O|D\.? ?C|P\.? ?T|R\.? ?N|P\.? ?A(?:-C)?|N\.? ?P|PSY\.? ?D|PH\.? ?D|L\.? ?AC"
    r"|D\.? ?P\.? ?M|O\.? ?D|D\.? ?D\.? ?S|F\.? ?N\.? ?P|L\.? ?V\.? ?N|M\.? ?S\.? ?W"
    r"|L\.? ?C\.? ?S\.? ?W"
    r"|O\.? ?T(?:R)?|A\.? ?P\.? ?R\.? ?N)\.?",
    re.I,
)
_NAME_WORD = re.compile(r"[A-Z][A-Z'\-]{0,24}\.?", re.I)
_SURNAME_FIRST = re.compile(r"([^,]{1,80}), ([^,]{1,80}), (.{1,600})", re.S)


# Degrees that can sit in the second slot of a FIRST-NAME-FIRST title ("JANE SMITH, MPH, M.D.") and
# must never be read as given names.
_DEGREES = frozenset(
    {
        "MPH",
        "MBA",
        "MS",
        "MA",
        "BS",
        "BA",
        "MSN",
        "BSN",
        "FACS",
        "FAAOS",
        "FACP",
        "QME",
        "AME",
        "DABPMR",
        "CCSP",
        "CSCS",
        "ATC",
        "DPT",
        "MSPT",
        "OTR",
        "CPE",
        "FAAPMR",
        "ABPMR",
        "OCS",
        "SCS",
        "CHT",
        "COMT",
        "FAAOMPT",
        "CERT",
        "MTC",
    }
)
_SURNAME_PARTICLES = frozenset(
    {"DE", "DEL", "DELA", "LA", "LE", "VAN", "VON", "DI", "DA", "ST", "MC", "MAC"}
)


def _is_name(text: str, max_words: int) -> bool:
    words = text.split()
    return (
        0 < len(words) <= max_words
        and all(_NAME_WORD.fullmatch(w) for w in words)
        and not _CREDENTIAL.fullmatch(text.strip())
        and not {w.replace(".", "").upper() for w in words} & _DEGREES
    )


def _is_surname(text: str) -> bool:
    """One word, or a surname behind its particles ("DE LA CRUZ") - never "JANE SMITH", which is
    a whole name in the FIRST LAST order already."""
    words = text.split()
    if not _is_name(text, 3):
        return False
    return all(w.rstrip(".").upper() in _SURNAME_PARTICLES for w in words[:-1])


def _is_given_names(text: str) -> bool:
    """A given name, not only a suffix: "JOHN A SMITH, JR., M.D." is first-name-first already."""
    words = text.split()
    return _is_name(text, 5) and any(w.rstrip(".").upper() not in _NAME_SUFFIXES for w in words)


# A CREDENTIAL BETWEEN THE SURNAME AND THE GIVEN NAME. Some hospital record systems sign a note
# "Mason RES, Thomas" - surname, credential, comma, given name - and the title copies it: "MASON
# RES, THOMAS. <FACILITY>. ORTHOPEDIC SURGERY IP PROGRESS NOTE" (a reviewer, 2026-12-11: "Still an
# occasional issue where the name is Last name, First name instead of First Name Last Name"). One
# comma, so the shape above never saw it. It cannot be anything else either: nobody writes a
# credential between a given name and a surname. RES (a resident physician) is the credential that
# system prints most; any credential `_CREDENTIAL` knows counts too.
#
# Claimed only as the whole author element: a surname (with its particles), the credential, then
# ONE given name and at most a middle initial, ending the element. "JANE SMITH PT, OCS" - a full
# name with a second credential after the comma - is left alone, by the one-surname rule and by
# the degree list.
_CREDENTIAL_AFTER_SURNAME = re.compile(
    r"(?P<surname>[^,.]{1,60}) (?P<credential>[^ ,]{1,12}), (?P<given>[A-Z][A-Z'\-]{1,24})"
    r"(?: (?P<middle>[A-Z])(?P<dot>\.)?)?(?P<rest>.*)",
    re.S | re.I,
)
_RESIDENT = frozenset({"RES", "RESIDENT"})
# TWO MORE SHAPES OF THE SAME MISTAKE, both reported by a reviewer on 2026-12-28, both from one
# record: "YEUNG, TIMOTHY MD. <FACILITY>" and "YE MD, DONALD YANDONG, M.D." - "Write names
# first-last with one credential, and spell the same provider the same way on every document."
#
# Neither reached the two shapes above. The first has ONE comma, so `_SURNAME_FIRST` (which needs
# two) never saw it, and the credential sits after the GIVEN name rather than after the surname.
# The second has the credential in BOTH places and a middle NAME where the shape above allows only
# an initial, so its tail was not the end of an element.
#
# A credential is what makes each safe to turn round: nobody writes "<GIVEN>, <SURNAME> M.D.", so
# a comma in front of a name that a credential closes is the surname-first comma.
#
# Measured read-only over all 27,576 stored titles (2026-12-28): 9 titles match the first shape and
# 6 the second. Of the 15, four had been retyped by a reviewer, and the rewrite moves all four
# CLOSER to what they typed, none further.
_CREDENTIAL_CLOSES_THE_NAME = re.compile(
    r"(?P<surname>[^,.]{1,60}), (?P<given>[A-Z][A-Z'\-]{1,24}(?: [A-Z][A-Z'\-]{0,24}\.?)?)"
    r" (?P<credential>[A-Z.\-]{2,12}?)(?:\.(?P<rest>(?: .*)?)|$)",
    re.S,
)
_CREDENTIAL_TWICE = re.compile(
    r"(?P<surname>[^,.]{1,60}) (?P<first>[^ ,]{1,12}), (?P<given>[A-Z][A-Z'\-]{1,24}"
    r"(?: [A-Z][A-Z'\-]{0,24}\.?)?), (?P<second>[A-Z.\-]{2,12}\.?)(?P<rest>(?: .*)?)$",
    re.S,
)
# What may follow the author element: the next element, the end, or the stored decoration.
_ELEMENT_END = re.compile(r"(?:\.(?: |$)| \[| \(|$)", re.S)


def _a_credential(word: str) -> bool:
    """Is this token a credential, with or without its periods and trailing comma?"""
    bare = word.rstrip(",.")
    return bool(bare.upper() in _RESIDENT or _CREDENTIAL.fullmatch(bare + "."))


def _given_name_first(surname: str, given: str, credential: str, rest: str) -> str | None:
    """``GIVEN SURNAME, CREDENTIAL`` when the two halves really are a surname and given names."""
    if not (_is_surname(surname) and _is_given_names(given)):
        return None
    return f"{given} {surname}, {credential}{rest or ''}"


def _credential_closes_the_name(title: str) -> str:
    """``title`` with a ``SURNAME, GIVEN CREDENTIAL.`` opening turned round, or the same opening
    carrying a credential in BOTH places reduced to one. Anything else is returned unchanged."""
    match = _CREDENTIAL_TWICE.fullmatch(title)
    if match and _a_credential(match["first"]) and _a_credential(match["second"]):
        turned = _given_name_first(match["surname"], match["given"], match["second"], match["rest"])
        if turned:
            return turned
    match = _CREDENTIAL_CLOSES_THE_NAME.fullmatch(title)
    if match and _a_credential(match["credential"]):
        # The period that closed the credential is kept; an author element that ENDS on its
        # credential never had one.
        rest = match["rest"]
        closed = match["credential"] + ("." if rest is not None else "")
        turned = _given_name_first(match["surname"], match["given"], closed, rest or "")
        if turned:
            return turned
    return title


def _credential_after_surname(title: str) -> str:
    """``title`` with a ``SURNAME CREDENTIAL, GIVEN`` opening turned to ``GIVEN SURNAME,
    CREDENTIAL`` - see the note above. Anything else is returned unchanged."""
    match = _CREDENTIAL_AFTER_SURNAME.fullmatch(title)
    if not match:
        return _credential_closes_the_name(title)
    surname, credential, given, middle, dot, rest = match.group(
        "surname", "credential", "given", "middle", "dot", "rest"
    )
    bare = credential.rstrip(".")
    is_credential = bare.upper() in _RESIDENT or _CREDENTIAL.fullmatch(bare + ".")
    # A middle initial's period can also be the one that ends the element ("THOMAS J. <FACILITY>").
    ends = _ELEMENT_END.match(rest) or (dot and rest.startswith(" "))
    if not (is_credential and ends and _is_surname(surname) and _is_given_names(given)):
        return _credential_closes_the_name(title)
    name = f"{given} {middle}{dot or ''} {surname}" if middle else f"{given} {surname}"
    if dot and rest.startswith(" ") and not credential.endswith("."):
        credential += "."
    return f"{name}, {credential}{rest}"


def _first_name_first(title: str) -> str:
    """``title`` with a ``SURNAME, GIVEN NAMES, CREDENTIAL`` opening turned to ``GIVEN NAMES
    SURNAME, CREDENTIAL`` - see the note above - or a ``SURNAME CREDENTIAL, GIVEN`` one turned to
    ``GIVEN SURNAME, CREDENTIAL`` (`_credential_after_surname`). Anything else is returned
    unchanged."""
    match = _SURNAME_FIRST.fullmatch(title)
    if not match:
        return _credential_after_surname(title)
    surname, given, rest = match.groups()
    credential = re.match(r"\S+", rest)
    if not (
        _is_surname(surname)
        and _is_given_names(given)
        and credential
        and _CREDENTIAL.fullmatch(credential.group(0).rstrip(",.") + ".")
    ):
        # A later comma (a facility's "<NAME>, <CITY>") gives the two-comma shape a match too.
        return _credential_after_surname(title)
    surname_words, given_words = surname.split(), given.split()
    suffix = [w for w in (surname_words[-1:] + given_words[-1:]) if w.rstrip(".") in _NAME_SUFFIXES]
    core = [w for w in given_words + surname_words if w not in suffix]
    return " ".join(core + suffix) + ", " + rest


# A health system's NAME only, never the branch. Reviewer feedback, 2026-10-01, on a title reading
# "KAISER PERMANENTE <SITE> NO. MEDICAL OFFICE U.": "we would like to keep it neater as just
# Kaiser Permanente". Measured on the live box: 298 titles name Kaiser and 28 carry more after it -
# always a site or a department (CARSON SOUTH BAY, FONTANA, GARDEN MEDICAL OFFICES, SPINE CENTER,
# ON-THE-JOB), never anything a reader needs. Not an address, so `without_address` keeps it.
#
# Listed systems only, deliberately: for a one-site clinic the words after its name can BE its name
# ("VALLEY MEDICAL GROUP"), so a general branch-stripper would cut real facility names. The trim
# stops before anything that names a document, so "KAISER PERMANENTE PROGRESS REPORT" - the facility
# and the document type run together with no separator - keeps its document type.
#
# CONCENTRA joined the list on 2026-10-13. Reviewer feedback that day, on a record whose titles
# named one occupational clinic "CONCENTRA", "CONCENTRA OCCUPATIONAL MEDICAL CENTER" and "CONCENTRA
# MEDICAL CENTER-<SITE>": "it looks weird if they use different names for different summaries
# (despite the documents being very similar)". Measured on the live box the same day: 47 records
# name it, and of the 44 retyped titles that had more after the name, 42 were cut back to
# "CONCENTRA". Its own abbreviation, "CMC", is read as the system too, but only in a record that
# names the system in full - see `consistent_systems`.
_HEALTH_SYSTEMS = ("KAISER PERMANENTE", "CONCENTRA")
# A piece after the system's name that is still the site: an office, a centre, or the one stray
# letter a wrapped letterhead leaves behind ("U."). Read only right after a site was cut from the
# system's own piece, so "KAISER PERMANENTE. PTH, INTACT." keeps its lab test.
_SITE_PIECE = re.compile(
    r"[^.,]{0,40}\bMEDICAL (?:OFFICES?|CENTERS?|BUILDING)\b[^.,]{0,40}|[A-Z]", re.I
)
_NAMES_A_DOCUMENT = re.compile(
    r"\b(?:REPORT|NOTES?|EVALUATION|EXAM(?:INATION)?|VISIT|SUMMARY|CONSULTATION|LETTER|FORM|ORDER"
    r"|REQUEST|RECORDS?|MRI|CT|X-?RAYS?|ULTRASOUND|EMG|NCS|PR-?\d|H&P|HISTORY|PHYSICAL|DEPOSITION"
    r"|P?QME|AME|IME|RFA|UR|IMR|PT|OT|DFR|DWC)\b",
    re.I,
)


# A department, not a document: "PHYSICAL" above is there for "HISTORY AND PHYSICAL", and a
# "<SYSTEM> PHYSICAL THERAPY" letterhead names the clinic's department.
_DEPARTMENT = re.compile(r"\bPHYSICAL\s{1,3}THERAPY\b", re.I)
_PHRASE_WORDS = frozenset({"OF", "FOR", "AND", "TO"})


def _words_of(text: str) -> set[str]:
    return {w.strip(".,") for w in text.split()}


def _is_plain_site(text: str) -> bool:
    return (
        len(text.split()) <= 6
        and text.upper() == text
        and not _PHRASE_WORDS & _words_of(text)
        and not _NAMES_A_DOCUMENT.search(_DEPARTMENT.sub(" ", text))
    )


def _is_site(text: str) -> bool:
    """Whether the words after a health system's name read as a site or department - short, in the
    header's capitals, and not a phrase. "RELEASE OF MEDICAL INFORMATION" after "KAISER PERMANENTE"
    is the DOCUMENT's own name, which a replay over the live box caught being cut. A site and a
    place joined by a dash - "MEDICAL CENTER-<TOWN> OF <NAME>" - is a site too (`_is_place`)."""
    if _is_plain_site(text):
        return True
    dash = _DASH.search(text)
    if not dash or len(text.split()) > 6:
        return False
    site, place = text[: dash.start()], text[dash.end() :]
    return (not site or _is_plain_site(site)) and bool(place) and _is_place(place)


# A place name after a dash: "CONCENTRA MEDICAL CENTER-<TOWN> OF <NAME>", or the same with spaces
# round the dash, which the title split hands over as a piece of its own. On the live box,
# 2026-10-13, it was the one shape that kept a Concentra site after the system joined the list: 9
# titles in 2 records that otherwise named the clinic "CONCENTRA" 20 times. A town's name can carry
# "OF", so the phrase test is relaxed for it - and to keep that from cutting a document named after
# the system ("... - RELEASE OF INFORMATION"), a place names no release, authorization or consent.
_DASH = re.compile(r"[ \t]{0,3}[-\u2013][ \t]{0,3}")
_NAMES_A_RELEASE = re.compile(r"\b(?:RELEASE|INFORMATION|AUTHORIZATION|CONSENT|DISCLOSURE)\b", re.I)


def _is_place(text: str) -> bool:
    """Whether a piece after a dash reads as a place: short, in capitals, naming no document."""
    return (
        len(text.split()) <= 4
        and text.upper() == text
        and not (_PHRASE_WORDS - {"OF"}) & _words_of(text)
        and not _NAMES_A_DOCUMENT.search(_DEPARTMENT.sub(" ", text))
        and not _NAMES_A_RELEASE.search(text)
    )


def _system_piece(piece: str) -> tuple[str, bool] | None:
    """``(piece cut to the system's name, whether a site was cut)`` for a piece naming a listed
    health system with nothing or only a site after it, else ``None``."""
    bare = piece.strip()
    system = next((s for s in _HEALTH_SYSTEMS if bare.upper().startswith(s)), None)
    if not system:
        return None
    tail = bare[len(system) :].strip()
    if tail and not _is_site(tail):
        return None
    return piece[: piece.upper().index(system) + len(system)], bool(tail)


def _is_trailing_site(sep: str, piece: str, *, trimming: bool, is_last: bool) -> bool:
    """Whether a piece right after a system's piece is still its site: an office piece after a site
    was cut, or a place after a dash. Never the document type, which is the last piece."""
    bare = piece.strip()
    if not bare:
        return False
    if trimming and _SITE_PIECE.fullmatch(bare) and _is_site(bare):
        return True
    return sep.strip() in ("-", "\u2013") and not is_last and _is_place(bare)


def _system_name_only(title: str) -> str:
    """``title`` with a listed health system's branch and site dropped - see the note above.

    Returns ``title`` itself, byte for byte, unless a site was actually dropped."""
    parts = _TITLE_SEPARATOR_RE.split(title)
    pieces = [(parts[i - 1] if i else "", parts[i]) for i in range(0, len(parts), 2)]
    out: list[tuple[str, str]] = []
    trimming = after_system = changed = False
    system_at = None
    # The last non-empty piece is the document type, by TITLE_PROMPT's contract: never cut.
    last = max((i for i, (_, piece) in enumerate(pieces) if piece.strip()), default=-1)
    for i, (sep, piece) in enumerate(pieces):
        cut = _system_piece(piece)
        if cut:
            system_at = len(out) if system_at is None else system_at
            out.append((sep, cut[0]))
            changed = changed or cut[1]
            trimming, after_system = cut[1], True
        elif after_system and _is_trailing_site(sep, piece, trimming=trimming, is_last=i == last):
            changed = True
        else:
            trimming = after_system = False
            out.append((sep, piece))
    if not changed:
        return title
    # What stands BEFORE the system is returned as it came. A doubled separator can only appear
    # where a piece was dropped, which is after it; collapsing the whole line also took the comma
    # out of a credential in front ("JOHN DOE, M.D., JANE ROE ..."), which a replay over the live
    # box caught once the list grew past Kaiser.
    head = "".join(sep + piece for sep, piece in out[:system_at])
    rest = "".join(sep + piece for sep, piece in out[system_at:])
    return (head + _DOUBLED_SEPARATOR.sub(r"\1", rest)).strip()


# A credential's own period followed by the header's separator period: "JANE SMITH, M.D.. ACME
# CLINIC". The model writes the TITLE_PROMPT shape "AUTHOR, CREDENTIALS. FACILITY" literally, so a
# credential ending in a period gets a second one. Reviewer feedback, 2026-10-02: the outside MRRs
# never double it. Periods only - "M.D., ACME" is a credential and a comma, and is left alone.
_DOUBLED_PERIOD = re.compile(r"\.(?:[ \t]{0,4}\.)+")


# THE AUTHOR'S OWN PRACTICE IS NOT A SECOND FACILITY. Reviewer feedback, 2026-10-09: when the
# facility is the author's own name - a private practice, "JOHN SMITH, M.D. JOHN SMITH MD, INC." -
# it says nothing the author does not, so delete it. Measured on a copy of the live box the same
# day: reviewers changed it in all 26 corrected titles that carried it, mostly by dropping the
# element.
#
# Narrow on purpose. Dropped only when what is left of the facility, once credential and corporate
# words are taken off its end, is the author's own name: the same surname and suffix, the same
# first name (or its initial) when both carry one, and the same credential when the facility names
# one. A named practice keeps its name - "JOHN SMITH ORTHOPEDIC GROUP" has words that are not his
# name - and so does a DIFFERENT person's corporation. A physician assistant's title naming the
# supervising doctor's corporation is a separate case the reviewers are split on (about 10 dropped,
# 6 kept), so it is left as it is.
#
# The facility is judged WHOLE: everything between the author and the document type. The element
# split cuts at every ". ", so a practice whose name carries a credential's period - "JOHN SMITH,
# M.D. MEDICAL GROUP", "SMITH, M.D. A MEDICAL CORPORATION" - reaches here in pieces, and a replay
# over a copy of the live box caught both being cut in half when only the first piece was judged:
# the name dropped and "MEDICAL GROUP" left as the facility, or "A MEDICAL CORPORATION" left at the
# front of the document type. Judged whole, the first has words that are not his name; a document
# type that opens with corporate words means the facility ran into it, and nothing is dropped.
_PRACTICE_FORM = re.compile(
    r"(?:^|\s)(?:A\s(?:MEDICAL|PROFESSIONAL)\sCORPORATION|MEDICAL\sCORPORATION"
    r"|MD|DO|DC|INC|APC|PC|LLC)$"
)
_LEADING_PRACTICE_FORM = re.compile(
    r"(?:A\s(?:MEDICAL|PROFESSIONAL)\sCORPORATION|MEDICAL\sCORPORATION|INC|APC|PC|LLC)(?:\s|$)"
)
_PRACTICE_CREDENTIALS = frozenset({"MD", "DO", "DC"})
_NAME_ONLY = re.compile(r"[A-Z][A-Z'\-]*")
# What follows the document type on a stored title: the diagnostic tag, then the page suffix.
_TITLE_TAIL = re.compile(
    r"(?:\s{0,8}\[Diagnostic Study\])?"
    r"(?:\s{0,8}\(pages\s{1,8}\d{1,9}\s{0,8}[-\u2013]\s{0,8}\d{1,9}\))?\s{0,8}$",
    re.I,
)


def _practice_words(text: str) -> str:
    """``text`` upper-cased, periods dropped (``M.D.`` reads ``MD``) and commas made spaces."""
    return " ".join(text.upper().replace(".", "").replace(",", " ").split())


def _name_and_suffix(name: str) -> tuple[list[str], str]:
    """A name's words, upper-cased, without periods, commas, a leading "DR" or a suffix - and the
    suffix ("" when none)."""
    words = _practice_words(name).split()
    if words[:1] == ["DR"]:
        words = words[1:]
    suffix = words.pop() if len(words) > 1 and words[-1] in _NAME_SUFFIXES else ""
    return words, suffix


def _same_initial(a: str, b: str) -> bool:
    """One first or middle name for one person: identical, or one is the other's initial."""
    return a == b or (min(len(a), len(b)) == 1 and a[0] == b[0])


def _without_practice_forms(text: str) -> tuple[str, set[str]]:
    """``text``'s words with every credential and corporate word taken off its end, and the
    credentials among them."""
    bare, credentials = _practice_words(text), set()
    while match := _PRACTICE_FORM.search(bare):
        credentials |= {match.group().strip()} & _PRACTICE_CREDENTIALS
        bare = bare[: match.start()].strip()
    return bare, credentials


def _is_own_practice(name: str, credential: str, facility: str) -> bool:
    """Whether ``facility`` is the author's own ``name`` plus credential and corporate words only,
    naming no credential but the author's own."""
    bare, credentials = _without_practice_forms(facility)
    if not bare or (credentials and credentials != {credential}):
        return False
    mine, my_suffix = _name_and_suffix(name)
    theirs, their_suffix = _name_and_suffix(bare)
    if not (mine and theirs) or len(theirs) > 4 or my_suffix != their_suffix:
        return False
    if not all(_NAME_ONLY.fullmatch(w) for w in theirs) or theirs[-1] != mine[-1]:
        return False
    if len(theirs) > 1 and len(mine) > 1 and not _same_initial(theirs[0], mine[0]):
        return False
    middles = (theirs[1:-1], mine[1:-1])
    return not (all(middles) and not _same_initial(middles[0][0], middles[1][0]))


def _own_practice_span(core: str) -> tuple[int, int] | None:
    """Where ``core``'s facility - everything between the author and the document type - is the
    author's own practice, else ``None``."""
    author = _author_parts(core)
    parts = _facility_parts(core) if author else None
    if not (author and parts):
        return None
    elements = title_elements(core)
    _, facility, start = parts
    end = start + len(facility)
    for element in elements[2:-1]:
        at = core.find(element, end)
        if at < 0:
            return None
        end = at + len(element)
    if _LEADING_PRACTICE_FORM.match(_practice_words(elements[-1])):
        return None
    name, (_, _, credential) = author
    return (start, end) if _is_own_practice(name, credential, core[start:end]) else None


def _without_own_practice(title: str) -> str:
    """``title`` with a facility that is only the author's own name dropped - see the note above.

    Returns ``title`` itself, byte for byte, unless that facility was dropped. A title of author and
    document type alone has no facility, so nothing is ever taken from it. A stored title's
    diagnostic tag and page suffix are set aside first and put back after."""
    tail = _TITLE_TAIL.search(title)
    core = title[: tail.start()] if tail else title
    span = _own_practice_span(core)
    if span is None:
        return title
    start, end = span
    return core[:start] + core[end:].lstrip(" .,") + title[len(core) :]


def tidy_author_and_facility(title: str) -> str:
    """``title`` with the author first-name-first, a health system's site dropped, no doubled
    period, and no facility that only repeats the author's own name - the rules above. A leading
    ``[ManualCheck]`` tag is kept where it was, so this is safe on a stored, decorated title as well
    as on a bare header line."""
    raw = title or ""
    tag = _MANUAL_CHECK_PREFIX.match(raw)
    head = raw[: tag.end()] if tag else ""
    body = _DOUBLED_PERIOD.sub(".", _system_name_only(_first_name_first(raw[len(head) :])))
    return head + _without_own_practice(body)


# A workers' compensation legal form (category 7) is titled without the state agency that issues it.
# Reviewer feedback, 2026-10-05: "for category 7 we can remove the location/facility for the titles,
# since it would always say 'State of California Division of Worker's Compensation...'". Measured on
# the live box the same day, 93 of 338 category-7 titles carried it: as its own element, after the
# filer's name ("<FILER>, ATTORNEY, STATE OF CALIFORNIA ..."), or run into the document type with a
# colon or a dash; with a straight, curly or OCR-garbled apostrophe; with or without commas and the
# Department of Industrial Relations. A replay over all 338 takes it out of all 93, empties none.
#
# So the agency is removed as a RUN of its own names wherever it sits, never as a whole element: a
# filer's name or a document type beside it survives. Two things are deliberately left alone:
#   - "WORKERS' COMPENSATION CLAIM FORM (DWC 1)" is a document type and names no part of the agency;
#   - the Appeals Board, the body a settlement or an answer is filed with. The reviewer's own
#     corrected title for a Compromise and Release reads "WORKERS' COMPENSATION APPEALS BOARD.
#     COMPROMISE AND RELEASE.", so a run naming the Board is reduced to the Board, and the Board
#     alone is untouched.
# Other agencies (the Employment Development Department, the Disability Evaluation Unit, a DWC
# district office) are not the header the reviewer described and keep their names; only "State of
# California" in front of them goes.
#
# THE APPLICATION FOR ADJUDICATION OF CLAIM goes without the Board as well. Reviewer feedback,
# 2026-10-09: the Board in that title is unnecessary - it is implied the Board issued it - and with
# no attorney named the title is just "APPLICATION FOR ADJUDICATION OF CLAIM". Measured on a copy of
# the live box the same day: reviewers took the Board out of 26 of the 30 corrected titles that
# carried it, every one an Application. Every other category-7 title keeps the Board as above. An
# "ANSWER TO APPLICATION FOR ADJUDICATION OF CLAIM" is the defence's reply, a different document, so
# the Application is recognised only where it is not the object of TO or OF; across the same copy
# that was the only document name ever found in front of it.
WORKERS_COMP_LEGAL_CATEGORY = "7"
_WC_APPEALS_BOARD = "WORKERS' COMPENSATION APPEALS BOARD"
_WC_AGENCY_PART = (
    r"(?:THE\s{1,3})?STATE\s{1,3}OF\s{1,3}CALIFORNIA"
    r"|DEPARTMENT\s{1,3}OF\s{1,3}INDUSTRIAL\s{1,3}RELATIONS"
    r"|DIVISION\s{1,3}OF\s{1,3}WORKERS[^\s\w]?\s{1,3}COMPENSATION"
    r"|WORKERS[^\s\w]?\s{1,3}COMPENSATION\s{1,3}APPEALS\s{1,3}BOARD"
)
_WC_AGENCY_SEP = " \t\n,/|:-\u2013"
_WC_AGENCY_RUN = re.compile(
    rf"(?:{_WC_AGENCY_PART})(?:[{re.escape(_WC_AGENCY_SEP)}]{{0,6}}(?:{_WC_AGENCY_PART}))*", re.I
)
_WC_AGENCY_NAME = re.compile(r"STATE\s{1,3}OF\s{1,3}CALIFORNIA|INDUSTRIAL|DIVISION\s{1,3}OF", re.I)
_WC_BOARD = re.compile(r"APPEALS\s{1,3}BOARD", re.I)
_WC_DOUBLED_PERIOD = re.compile(r"\.(?:\s{0,3}\.)+")
# Tested on the title with its whitespace collapsed, so the look-behinds are single-spaced.
_WC_APPLICATION = re.compile(r"(?<!\bTO )(?<!\bOF )\bAPPLICATION FOR ADJUDICATION\b", re.I)


def _without_agency_run(title: str, run: re.Match, *, keep_board: bool = True) -> str:
    """``title`` with one agency ``run`` taken out, and what stood either side of it rejoined. A
    run naming the Board is reduced to the Board unless ``keep_board`` is off."""
    if keep_board and _WC_BOARD.search(run.group()):
        return f"{title[: run.start()]}{_WC_APPEALS_BOARD}{title[run.end() :]}"
    before = title[: run.start()].rstrip(_WC_AGENCY_SEP)
    after = title[run.end() :].lstrip(_WC_AGENCY_SEP)
    if not before or before.endswith("."):
        return f"{before} {after.lstrip('. ')}".strip()
    if not after or after.startswith("."):
        return f"{before}{after}"
    # The run sat BETWEEN two pieces of one element ("<FILER>, ATTORNEY, <AGENCY>: APPLICATION");
    # with it gone they are two elements, joined the way every title element is.
    return f"{before}. {after}"


def without_wc_agency(title: str) -> str:
    """``title`` with the workers' compensation agency header taken out - see the note above. In an
    Application for Adjudication of Claim the Appeals Board goes too.

    Returns ``title`` itself, byte for byte, when it names no part of the agency, and never empties
    a title: a header that is ONLY the agency is left as it came."""
    result = title or ""
    application = bool(_WC_APPLICATION.search(" ".join(result.split())))
    for run in reversed(list(_WC_AGENCY_RUN.finditer(result))):
        if application or _WC_AGENCY_NAME.search(run.group()):
            result = _without_agency_run(result, run, keep_board=not application)
    if result == (title or ""):
        return title
    result = _WC_DOUBLED_PERIOD.sub(".", result).strip()
    return result if re.search(r"[A-Za-z0-9]", result) else title


# A DEPOSITION IS TITLED FOR ITS DEPONENT, AND ITS VOLUME, AND NOTHING ELSE. Reviewer feedback,
# 2026-11-13: "remove the other text for the titles of Depositions and just have it say
# 'Deposition of ___' and then Volume I, II, III, etc. (if applicable)". TITLE_PROMPT already
# asked for that line, and the model still put the court reporter, her licence number and the
# reporting agency in front of it, or a date after it. Measured on the live box the same day over
# its 174 category 9 titles: about a quarter carried a reporter, a CSR number, an agency or a
# date; the 64 a reviewer retyped read "DEPOSITION OF <NAME>", nine of them with the volume added
# - written ", VOLUME II" most often - where the model had named a volume in two titles.
#
# So the deponent is the name after the LAST "<kind> OF" pair, the pair
# `api/documents._words_after_of` names a separate deposition's file by (DEPOSITION, DEPO or
# TRANSCRIPT, which "TRANSCRIPT OF THE DEPOSITION OF <NAME>" and "DEPOSITION OF CUSTODIAN OF
# RECORDS" both need), up to where its element ends: a comma not followed by a credential or a
# suffix, a period after a whole word, a number, a bracket, or a word that starts what the
# transcript says about itself (VOLUME, TAKEN, a month ...). A credential (", M.D.") and a suffix
# (JR.) stay, as reviewers kept them. The volume is read from anywhere in the title, in any
# spelling ("VOL. 2", "VOLUME TWO"), and written ", VOLUME II".
#
# A title with no such pair is left as it came, and so is one that does not name a deposition at
# all ("TRANSCRIPT OF HEARING"): it does not say who was deposed, and this rule does not guess.
_DEPONENT_PAIR = re.compile(r"\b(?:DEPOSITION|DEPO|TRANSCRIPT)\s+OF\s+", re.I)
# "DEPOSITION BY ZOOM VIDEOCONFERENCE OF <NAME>": how it was taken, between the kind and its OF - up
# to three words, one of them a way of taking it.
_DEPONENT_PAIR_HOW = re.compile(
    r"\bDEPOSITION(?=(?:\s+[A-Z]+){0,2}?\s+(?:ZOOM|VIDEO|VIDEOTAPED|VIDEOCONFERENCE|REMOTE"
    r"|REMOTELY|TELEPHONIC|VIRTUAL|WEBEX)\b)(?:\s+[A-Z]+){1,3}?\s+OF\s+",
    re.I,
)
_NAMES_A_DEPOSITION = re.compile(r"\bDEPO(?:SITION)?\b", re.I)
_VOLUME = re.compile(
    r"\bVOL(?:UME)?\b\.?\s*(?:NO\.?\s*|NUMBER\s+|#\s*)?"
    r"(X|IX|VIII|VII|VI|V|IV|III|II|I|\d{1,2}|ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN"
    r"|(?-i:[ILT1|!]{2,3}))\b",
    re.I,
)
# A scan's misreading of II or III: the strokes of a roman numeral read as I, L, T, 1 or a bar
# ("VOLUME TI", "VOLUME IL", "VOLUME ITI"). On the live box (2026-12-17) 7 of 66 deposition covers
# that state a volume printed it so; two or three strokes is II or III. "11" is read as eleven.
_VOLUME_STROKES = re.compile(r"[ILT1|!]{2,3}", re.I)
_ROMAN_VOLUMES = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X")
_VOLUME_WORDS = ("ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE", "TEN")
_DEPONENT_ENDS = frozenset(
    {
        "VOLUME",
        "VOL",
        "TAKEN",
        "DATED",
        "HELD",
        "REPORTED",
        "BEFORE",
        "VIA",
        "ON",
        "AT",
        "CSR",
        "CASE",
        "WCAB",
        "PAGE",
        "PAGES",
        "DEPOSITION",
        "DEPO",
        "TRANSCRIPT",
        "JANUARY",
        "FEBRUARY",
        "MARCH",
        "APRIL",
        "MAY",
        "JUNE",
        "JULY",
        "AUGUST",
        "SEPTEMBER",
        "OCTOBER",
        "NOVEMBER",
        "DECEMBER",
    }
)
# Words that keep their period inside a name: an honorific, a title, a suffix.
_NAME_ABBREVIATIONS = frozenset({"DR", "MR", "MRS", "MS", "ST", "ESQ"})


def _volume(title: str) -> str | None:
    """The volume a deposition title names, as a roman numeral, or None."""
    match = _VOLUME.search(title)
    if not match:
        return None
    number = match.group(1).upper()
    if number not in _ROMAN_VOLUMES and not number.isdigit() and _VOLUME_STROKES.fullmatch(number):
        return _ROMAN_VOLUMES[len(number) - 1]
    if number.isdigit():
        n = int(number)
    elif number in _VOLUME_WORDS:
        n = _VOLUME_WORDS.index(number) + 1
    else:
        return number
    return _ROMAN_VOLUMES[n - 1] if 1 <= n <= len(_ROMAN_VOLUMES) else None


def _deponent_credential(word: str) -> bool:
    plain = word.replace(".", "").upper()
    return bool(_CREDENTIAL.fullmatch(word)) or plain in _DEGREES or plain in {"ESQ", "JR", "SR"}


def _name_piece(raw: str, after_comma: bool, started: bool) -> tuple[str, str] | None:
    """One word of a deponent's name as it is kept, and what may follow it: "comma" (a credential
    or a suffix), "end" (nothing - the name ends with it) or "more"; None when the name ended
    before it."""
    word = raw.rstrip(",.;:")
    if not word or not word[0].isalpha() or any(c.isdigit() for c in word):
        return None
    plain = word.replace(".", "").upper()
    credential = started and _deponent_credential(word)
    if (after_comma and not credential) or (not after_comma and plain in _DEPONENT_ENDS):
        return None
    dotted = raw.rstrip(",;:").endswith(".")
    kept_period = credential or len(plain) == 1 or plain in _NAME_ABBREVIATIONS | _NAME_SUFFIXES
    piece = word + "." if dotted and kept_period and not word.endswith(".") else word
    if raw.endswith(","):
        return piece, "comma"
    if after_comma or raw[-1] in ";:" or (dotted and not kept_period):
        return piece, "end"
    return piece, "more"


def _deponent(rest: str) -> str:
    """The deponent's name at the start of ``rest`` - see the note above."""
    name = ""
    after_comma = False
    for raw in rest.split():
        found = _name_piece(raw, after_comma, bool(name))
        if found is None:
            break
        piece, follows = found
        if name:
            name += ", " if after_comma else " "
        name += piece
        if follows == "end":
            break
        after_comma = follows == "comma"
    return name


def deposition_title(title: str, *, volume: str | None = None) -> str:
    """``title`` as "DEPOSITION OF <NAME>", with ", VOLUME <N>" when it names one - see the note
    above - or, when it names none, the ``volume`` the transcript's cover states (`cover_volume`).
    Decoration is kept where it was, so this is safe on a stored title. Returns ``title`` itself
    when it does not say whom a deposition is of, or already reads that way."""
    head, core, tail = split_decoration(title)
    if not _NAMES_A_DEPOSITION.search(core):
        return title
    pairs = list(_DEPONENT_PAIR.finditer(core)) or list(_DEPONENT_PAIR_HOW.finditer(core))
    name = _deponent(core[pairs[-1].end() :]) if pairs else ""
    if not name:
        return title
    upper = not any(c.islower() for c in core)
    result = f"{'DEPOSITION OF' if upper else 'Deposition of'} {name}"
    volume = _volume(core) or volume
    if volume:
        result = f"{result}, {'VOLUME' if upper else 'Volume'} {volume}"
    return title if result == core else head + result + tail


# THE VOLUME COMES FROM THE TRANSCRIPT'S COVER, not from the model. The title model named a volume
# in 2 of the live box's 174 deposition titles; the first two pages of 43 of those transcripts
# state one ("VOLUME I" 26, "II" 16, "III" 1), and on every title a reviewer added a volume to,
# the first two pages stated it - the same numeral 7 times in 8 (2026-11-13). Read where the
# summary is written, from the source text it was written from, whose pages are marked "Page
# <n>:"; text with no marks is read for its first `_COVER_CHARS` characters, about two pages.
#
# "IF APPLICABLE": a II or later always is - it says the testimony continues another transcript. A
# cover's "VOLUME I" is not added here: 21 of those 26 transcripts were the only volume in their
# record, where it tells the reader nothing, and reviewers had left it off 14 times in 17. Where
# the record does hold a later volume of the same deponent, the record-level pass gives the first
# one its "VOLUME I" (`first_volumes`).
_COVER_CHARS = 6000


def cover_volume(text: str | None) -> str | None:
    """The volume a deposition's first two pages state, as a roman numeral, or None."""
    source = text or ""
    marks = list(_PAGE_MARKER.finditer(source))
    end = marks[2].start() if len(marks) > 2 else _COVER_CHARS
    return _volume(source[:end])


# THE REPORT'S DOCUMENT TYPE, NOT A FORM'S. The senior reviewer's error log, 2026-12-17: a row
# holding a primary treating physician's progress report and its work status was titled as the
# work status - "it should prioritize certain titles when applicable, such as Primary Treating
# Physician's Progress Report, or just Progress Report. Or in the case of category 2, Doctor's
# First Report ... or Initial Evaluation." #812 sends the report's own pages to the title call, but
# the row's text still holds the form's, and the model can still name it.
#
# So when a category 1 or 2 title's document type names a lesser form (`_LESSER_FORM`: a work
# status, an RFA, a proof of service, billing, a history or registration form, a prescription, a
# referral, an x-ray) while one of the row's draft pieces is a priority document
# (`PRIORITY_DOCUMENT`: a PR-2 or PR-4, a doctor's first report, an initial evaluation, report or
# consultation, a permanent and stationary report), the type becomes that piece's own type - its
# segmentation title, tidied like any title (`tidy_title`, so a PR-2 gets the form's printed name).
# The rest of the title - author and facility - stays. A piece whose tidied type still names an
# author ("NAME, M.D., PR-2 ...") is not used, so a title never carries two authors.
# `visit_merge.priority_piece_title` finds the piece and `seed_title_pages` hands it down as
# ``priority_title``.
#
# Measured read-only on the live box, 2026-12-17, over every stored summary: 93 category 1 and 2
# titles would change. Of the 65 a reviewer had retyped, 50 now carry exactly the reviewer's
# document type and 60 come closer to the reviewer's title (5 further); mean similarity 0.631 ->
# 0.884. No reviewer kept the form's type. 88 more rows titled as a form hold no priority piece and
# keep their title, and one whose piece's type names an author keeps it too.
_LESSER_FORM = re.compile(
    r"WORK (?:ACTIVITY )?STATUS|REQUEST FOR AUTHORIZATION|\bRFA\b|PROOF OF SERVICE|BILLING"
    r"|PATIENT HISTORY|DEMOGRAPHIC|REGISTRATION|PRESCRIPTION|REFERRAL|X-?RAY|SUPERBILL"
)
PRIORITY_DOCUMENT = re.compile(
    r"DOCTOR'?S FIRST REPORT|\bDFR\b|PRIMARY TREATING|\bPR-?[24]\b|PROGRESS REPORT"
    r"|INITIAL (?:EVALUATION|REPORT|CONSULTATION)|PERMANENT AND STATIONARY",
    re.IGNORECASE,
)
_PRIORITY_CATEGORIES = frozenset({"1", "2"})


def with_priority_type(title: str, priority_title) -> str:
    """``title`` with the document type of ``priority_title`` (a draft piece's title) when its own
    type names a lesser form - see the note above. Anything else is returned as it is."""
    elements = title_elements(title)
    if not elements or not _LESSER_FORM.search(elements[-1].upper()):
        return title
    piece = title_elements(tidy_title(str(priority_title or "").strip().upper()))
    new_type = piece[-1] if piece else ""
    if not PRIORITY_DOCUMENT.search(new_type) or _LESSER_FORM.search(new_type):
        return title
    if ", " in new_type or not names_a_document(new_type):
        return title
    return tidy_title(". ".join([*elements[:-1], new_type]))


def _row_title(title: str, row) -> str:
    """`category_title` for the row's category, and a deposition's volume from its cover when it is
    II or later (see the note above). The cover's volume is the row's ``cover_volume``, read where
    the transcript's text was read (`_RowSource.volume`): the text the summary is written from is
    cut to the testimony, and the cover is not part of it. A category 1 or 2 title named after a
    form takes the type of the report the row holds (``priority_title``, `with_priority_type`)."""
    if str(row.get("category")) in _PRIORITY_CATEGORIES:
        title = with_priority_type(title, row.get("priority_title"))
    title = category_title(title, row.get("category"))
    if str(row.get("category")) not in _DEPOSITION_CATEGORIES:
        return title
    volume = row.get("cover_volume")
    return deposition_title(title, volume=None if volume == "I" else volume)


_TRAILING_VOLUME = re.compile(r",? VOLUME ([IVX]+)$", re.I)


def _numbered_deposition(title: str) -> tuple[str, str | None] | None:
    """``(deponent part, volume)`` of a "DEPOSITION OF <NAME>[, VOLUME <N>]" title, else None."""
    core = (title or "").strip()
    if not core.upper().startswith("DEPOSITION OF "):
        return None
    volume = _TRAILING_VOLUME.search(core)
    if volume is None:
        return core.upper(), None
    return core[: volume.start()].upper(), volume.group(1).upper()


def first_volumes(titles: list[str], locked: list[bool] | None = None) -> list[str]:
    """The record's deposition titles, with ", VOLUME I" on the one deposition of a deponent that
    names no volume where the record holds a later volume of theirs - see the note above.

    Only when exactly one of that deponent's titles names no volume and none already says I, and
    never on a ``locked`` (reviewer-typed) title, which still counts as a volume the record
    holds."""
    locked = locked or [False] * len(titles)
    seen: dict[str, list[tuple[int, str | None]]] = defaultdict(list)
    for i, title in enumerate(titles):
        parts = _numbered_deposition(title)
        if parts:
            seen[parts[0]].append((i, parts[1]))
    result = list(titles)
    for found in seen.values():
        volumes = {volume for _, volume in found}
        bare = [i for i, volume in found if volume is None]
        if len(bare) == 1 and "I" not in volumes and volumes - {None} and not locked[bare[0]]:
            upper = not any(c.islower() for c in result[bare[0]])
            result[bare[0]] = f"{result[bare[0]].strip()}, {'VOLUME' if upper else 'Volume'} I"
    return result


def category_title(title: str, category) -> str:
    """``title`` with the rules that hold for its ``category`` alone - category 7's agency header
    (`without_wc_agency`) and a deposition's deponent and volume (`deposition_title`).

    Applied at generation, to the audit's corrected title, and - since 2026-10-09 - at export and on
    the Summaries tab too, so a title stored before a rule existed is delivered under it without a
    re-run, as `tidy_title` already was. Until then the agency rule reached only titles generated
    after it shipped. A leading ``[ManualCheck]`` tag stays where it was, so this is safe on a
    stored, decorated title. Returns ``title`` itself, byte for byte, when nothing applies."""
    if str(category) in _DEPOSITION_CATEGORIES:
        return deposition_title(title)
    if str(category) != WORKERS_COMP_LEGAL_CATEGORY:
        return title
    raw = title or ""
    tag = _MANUAL_CHECK_PREFIX.match(raw)
    head = raw[: tag.end()] if tag else ""
    body = raw[len(head) :]
    cleaned = without_wc_agency(body)
    return title if cleaned == body else head + cleaned


# ONE NAME FOR A PR-2. Reviewer feedback, 2026-10-13: one doctor's progress reports in one record
# were titled "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)", the same without "(PR-2)", or
# just "PROGRESS REPORT", "despite the documents being very similar". Measured on the live box the
# same day, over category 1 titles whose pages are stored: the model wrote the first 520 times and
# the second 435 times, and the pages printed "PR-2" behind 516 and 418 of them - which of the two a
# title got was chance, not the document.
#
# So a document type that NAMES the form - "PR-2" in any spelling, alone or beside the words of its
# name, or the form's full name without it - is given the form's printed name, `PR2_REPORT_TYPE`.
# The full form rather than the short one because it is what the pages print, what the model writes
# most, and what the outside human-written reviews use (28 to 8 across the ones on file). It is one
# constant: if the reviewers want the short form, this is the only line that changes.
#
# A bare "PROGRESS REPORT" is not the form by its words alone, and is joined to it only by the
# record-level pass (`consistent_report_types`): where the SAME author's category 1 titles in the
# record name the form, 25 of 26 such titles sat on pages that print "PR-2". "PHYSICIAN PROGRESS
# REPORT" is left alone - with the same anchor it sat on pages that print "PR-2" only 19 times in
# 51, so it is a different document. Only the WHOLE document type is matched: a combined one ("...
# AND REQUEST FOR AUTHORIZATION") keeps its wording.
#
# A specialist's heading puts the specialty inside the name - "PRIMARY TREATING PHYSICIAN
# <SPECIALTY> PROGRESS REPORT" (2 titles on the live box, both in the reported record) - and is the
# same form. Up to six words there are read as the specialty, unless one of them makes it a
# different document: a supplemental report, a permanent and stationary report, or a request riding
# with the report.
PR2_REPORT_TYPE = "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)"
_PR2_TOKEN = re.compile(r"\bPR[ \t-]?2\b")
_PR2_NAME_WORDS = frozenset(
    {"PRIMARY", "TREATING", "PHYSICIAN", "PHYSICIANS", "PROGRESS", "REPORT", "DWC", "FORM"}
)
_PR2_FULL_NAME = ["PRIMARY", "TREATING", "PHYSICIANS", "PROGRESS", "REPORT"]
_BARE_PROGRESS_REPORT = ["PROGRESS", "REPORT"]
_NOT_A_SPECIALTY = frozenset(
    {
        "AND",
        "OF",
        "FOR",
        "TO",
        "REQUEST",
        "AUTHORIZATION",
        "RFA",
        "SUPPLEMENTAL",
        "PERMANENT",
        "STATIONARY",
        "EVALUATION",
        "CONSULTATION",
        "INITIAL",
        "FINAL",
        "DISCHARGE",
    }
)


def _type_words(document_type: str) -> list[str]:
    """``document_type``'s words, upper-cased, apostrophes dropped (``PHYSICIAN'S`` reads
    ``PHYSICIANS``) and every spelling of PR-2 made the one word ``PR2``."""
    text = document_type.upper().replace("\u2019", "").replace("'", "")
    return re.sub(r"[^A-Z0-9]+", " ", _PR2_TOKEN.sub(" PR2 ", text)).split()


def _names_pr2(document_type: str) -> bool:
    """Whether ``document_type`` names the PR-2 form - see the note above."""
    words = _type_words(document_type)
    rest = [("PHYSICIANS" if w == "PHYSICIAN" else w) for w in words if w != "PR2"]
    if len(rest) < len(words) and set(rest) <= _PR2_NAME_WORDS:
        return True
    head, tail, specialty = rest[:3], rest[-2:], rest[3:-2]
    return (
        head == _PR2_FULL_NAME[:3]
        and tail == _BARE_PROGRESS_REPORT
        and len(specialty) <= 6
        and not _NOT_A_SPECIALTY & set(specialty)
    )


def _type_span(title: str) -> tuple[int, int] | None:
    """Where ``title``'s document type - its last element - sits in it, else ``None`` for a title
    of fewer than two elements, which has no element that is reliably the type."""
    elements = title_elements(title)
    if len(elements) < 2:
        return None
    start = title.rfind(elements[-1])
    return (start, start + len(elements[-1])) if start >= 0 else None


def split_decoration(title: str) -> tuple[str, str, str]:
    """``(head, header line, tail)``: a stored title's ``[ManualCheck]`` tag, the header line
    itself, and its diagnostic tag and page suffix. The three concatenate back to ``title``."""
    raw = title or ""
    tag = _MANUAL_CHECK_PREFIX.match(raw)
    head = raw[: tag.end()] if tag else ""
    body = raw[len(head) :]
    tail = _TITLE_TAIL.search(body)
    core = body[: tail.start()] if tail else body
    return head, core, body[len(core) :]


def tidy_report_type(title: str) -> str:
    """``title`` with a document type that names the PR-2 form given the form's printed name - see
    the note above. Decoration is kept where it was, so this is safe on a stored title.

    Returns ``title`` itself, byte for byte, unless the type was renamed."""
    head, core, tail = split_decoration(title)
    span = _type_span(core)
    if span is None:
        return title
    start, end = span
    if core[start:end] == PR2_REPORT_TYPE or not _names_pr2(core[start:end]):
        return title
    return head + core[:start] + PR2_REPORT_TYPE + core[end:] + tail


# NO DASH IN A TITLE'S HEADER LINE. TITLE_PROMPT asks for "AUTHOR, CREDENTIALS. FACILITY. DOCUMENT
# TYPE." with a period between the elements. A reviewer, 2026-12-15, on both models: titles
# "sometimes use dashes instead of periods/commas" - "<NAME> - <LAB> - TEST RESULTS" next to
# "<NAME>. <TOWN>. TEST RESULTS." in one record. Measured on the live box the same day, over the
# 24,527 titles made since August: 1,107 carried a spaced dash, 1,149 dashes in all -
#   - 724 inside the FACILITY, before its site or branch ("<CLINIC> - <TOWN>", "CMC - <SITE>"). Of
#     the 284 a reviewer retyped, 273 lost what came after the dash;
#   - 268 inside the DOCUMENT TYPE ("PHYSICAL THERAPY - DAILY NOTE", "VISIT NOTE - ACUPUNCTURE",
#     "X-RAY OF THE CHEST - PA AND LATERAL"), some with the facility run into it for want of a
#     period ("CMC - <SITE> PROGRESS NOTE", "KAISER PERMANENTE - URGENT CARE");
#   - 141 in a title with no period at all, the dash standing for it ("<NAME>, M.D. - <CLINIC> -
#     MRI OF ..."), and 16 in the author's element ("<NAME>, M.D. - <CLINIC>").
# The titles made in July, before the house format, put the type first: "<TYPE> - <NAME>, M.D.".
# Reviewers typed a spaced dash into 2 of the 4,402 titles they retyped. So a spaced dash goes:
#   - an author after it ("NAME, CREDENTIAL") moves to the front, where the format puts it;
#   - between elements it becomes the period: in a title with none, after a bare
#     "NAME, CREDENTIAL", and in a first element no author anchors;
#   - in the facility, the site after it goes with it - "a health system's NAME only, never the
#     branch", as Kaiser and Concentra already get. Not a practice's own name after it ("HARBOR -
#     UCLA MEDICAL CENTER" closes up to Harbor-UCLA) or a department ("<CLINIC> - CHIROPRACTIC"
#     reads on), and nothing that names a document, a person or has a comma (a comma takes the
#     dash's place);
#   - in the document type nothing is lost: a discipline in front reads as one type ("PHYSICAL
#     THERAPY DAILY NOTE"), a discipline after it moves in front ("ACUPUNCTURE VISIT NOTE"), and
#     anything else follows a comma ("X-RAY OF THE CHEST, PA AND LATERAL").
# A hyphen inside a word (X-RAY, PR-2, FOLLOW-UP, KERLAN-JOBE) is no spaced dash and stays. A title
# with no spaced dash is returned byte for byte; a reviewer's own title is never touched.
# Bounded, like `_TITLE_SEPARATOR_RE`: a title never holds that much space, and an unbounded run
# backtracks.
_SPACED_DASH = re.compile(r"\s{1,8}[-\u2013\u2014]{1,3}\s{1,8}")
# What a piece or an element is stripped of at its ends: "M.D. - <CLINIC>" splits on its period.
_DASH_ENDS = " ,-\u2013\u2014"
_DISCIPLINE = re.compile(
    r"(?:PHYSICAL|OCCUPATIONAL|SPEECH|HAND|AQUATIC|MASSAGE) THERAPY|PHYSIOTHERAPY|CHIROPRACTIC"
    r"|ACUPUNCTURE|URGENT CARE|PRIMARY CARE|PAIN MANAGEMENT|EMERGENCY (?:DEPARTMENT|ROOM|MEDICINE)"
    r"|OCCUPATIONAL (?:MEDICINE|HEALTH)|ORTHOPA?EDICS?|RADIOLOGY",
    re.I,
)
# A practice's own kind, the last word of "<NAME> ORTHOPEDIC GROUP" or "<NAME> IMAGING".
_PRACTICE_KIND = re.compile(
    r"\b(?:GROUP|CENTERS?|CENTRES?|INSTITUTE|CLINICS?|HOSPITAL|ASSOCIATES|PARTNERS|MEDICAL"
    r"|ORTHOPA?EDICS|IMAGING|LAB(?:ORATOR(?:Y|IES))?S?|DIAGNOSTICS?)$",
    re.I,
)


def _is_discipline(text: str) -> bool:
    return bool(_DISCIPLINE.fullmatch(text.strip()))


def _names_document(text: str) -> bool:
    return bool(_DOCUMENT_WORD.search(text)) and not _is_discipline(text)


def _reads_as_facility(text: str) -> bool:
    """Whether a piece before a dash reads as a facility, not a document type: it names no
    document, or only as its practice's kind ("<NAME> IMAGING", "<NAME> LAB")."""
    if _is_discipline(text):
        return False
    return not _DOCUMENT_WORD.search(text) or bool(_PRACTICE_KIND.search(text.strip(" .")))


def _is_author(text: str) -> bool:
    """Whether ``text`` opens with ``NAME, CREDENTIAL`` - in any case: July's titles were not yet
    in capitals."""
    return _author_parts(text.strip(" .").upper()) is not None


def _is_bare_author(text: str) -> bool:
    """Whether ``text`` is exactly ``NAME, CREDENTIAL[, CREDENTIAL]`` and nothing else."""
    if not _is_author(text):
        return False
    credentials = text.upper().partition(", ")[2].split(",")
    return all(_AUTHOR_CRED.fullmatch(c.strip(" .").replace(" ", "")) for c in credentials)


def _dash_pieces(text: str) -> list[str]:
    return [p for p in (part.strip(_DASH_ENDS) for part in _SPACED_DASH.split(text)) if p]


def _is_listed_system(name: str) -> bool:
    return _abbreviated_system(name) is not None or any(
        name.upper().startswith(s) for s in _HEALTH_SYSTEMS
    )


def _names_a_practice(rest: str) -> bool:
    """Whether the words after a facility's dash are a practice's own name ("UCLA MEDICAL
    CENTER", "<NAME> ORTHOPEDIC GROUP") rather than a site."""
    return (
        len(rest.split()) >= 2
        and bool(_PRACTICE_KIND.search(rest))
        and not _PRACTICE_KIND.fullmatch(rest.split()[0])
    )


def _facility_without_site(facility: str) -> str:
    """The facility before its first spaced dash - see the note above."""
    pieces = _dash_pieces(facility)
    if len(pieces) < 2:
        return pieces[0] if pieces else ""
    name, rest = pieces[0], pieces[1]
    if _names_a_practice(rest) and not _is_listed_system(name):
        # One practice's name: "HARBOR - UCLA MEDICAL CENTER" is Harbor-UCLA, and two words in
        # front ("<NAME> <NAME> - UCLA MEDICAL CENTER") read on with a space.
        return f"{name}-{rest}" if len(name.split()) == 1 else f"{name} {rest}"
    if _is_discipline(rest):
        return f"{name} {rest}"
    if any(_names_document(p) or "," in p or _is_author(p) for p in pieces[1:]):
        return ", ".join(pieces)
    return name


def _type_without_dash(document_type: str) -> str:
    """The document type with its spaced dashes read as one type - see the note above."""
    pieces = _dash_pieces(document_type)
    if not pieces:
        return ""
    out = pieces[0]
    for piece in pieces[1:]:
        if _is_discipline(piece) and _names_document(out):
            out = out if piece.upper() in out.upper() else f"{piece} {out}"
        elif _is_discipline(out) and _names_document(piece):
            out = f"{out} {piece}"
        elif out.strip().upper() == "PANEL":
            # "PANEL - QUALIFIED MEDICAL EVALUATION" is one type: the panel's evaluation.
            out = f"{out} {piece}"
        else:
            out = f"{out}, {piece}"
    return out


def _author_in_front(line: str) -> str:
    """``line`` with an author that follows its last spaced dash moved in front - see the note
    above - else ``line`` as it came."""
    pieces = _dash_pieces(line)
    if len(pieces) < 2 or _is_author(pieces[0]) or not _is_bare_author(pieces[-1]):
        return line
    return pieces[-1].rstrip(" .") + ". " + " - ".join(pieces[:-1])


def _elements_of_one(line: str) -> list[str]:
    """The elements of a header line with no period in it - see the note above."""
    pieces = _dash_pieces(line)
    first, last = pieces[0], pieces[-1]
    # A first piece that already names the document ("<NAME>, M.D., ... PROGRESS REPORT - PR-2")
    # keeps the dash inside its type.
    separates = _is_bare_author(first) or (
        _reads_as_facility(first) and (len(pieces) >= 3 or "," in first or _names_document(last))
    )
    if len(pieces) == 1 or not separates:
        return [_type_without_dash(line)]
    middle = " - ".join(pieces[1:-1])
    return [first] + ([_facility_without_site(middle)] if middle else []) + [last]


def _first_element(element: str, *, has_author: bool) -> list[str]:
    """The line's first element and, when its dash stood for a period, the one after it."""
    pieces = _dash_pieces(element)
    if len(pieces) < 2:
        return [element]
    if not has_author:
        # No author to anchor it: the dash may part a name from a facility, a facility from its site
        # or a type from a name, so it becomes the period and nothing is dropped.
        return [_type_without_dash(element)] if _names_document(pieces[0]) else pieces
    if _is_bare_author(pieces[0]):
        return [pieces[0], _facility_without_site(" - ".join(pieces[1:]))]
    return [_facility_without_site(element)]


def without_dashes(line: str) -> str:
    """A header line with every spaced dash made a period, dropped with its facility's site, or
    joined into the document type - see the note above. Returns ``line`` itself, byte for byte,
    unless it has a spaced dash."""
    if not _SPACED_DASH.search(line or ""):
        return line
    lead, trail = line[: len(line) - len(line.lstrip())], line[len(line.rstrip()) :]
    stripped = line.strip()
    end = "." if stripped.endswith(".") else ""
    body = _author_in_front(stripped.rstrip(" ."))
    elements = [e.strip(_DASH_ENDS) for e in title_elements(body)]
    if len(elements) == 1:
        elements = _elements_of_one(elements[0])
    else:
        has_author = _is_author(body)
        elements[:1] = _first_element(elements[0], has_author=has_author)
        for i in range(1, len(elements) - 1):
            elements[i] = _facility_without_site(elements[i])
        last = _dash_pieces(elements[-1])
        run_in = (
            len(elements) == 2
            and has_author
            and len(last) >= 2
            and _reads_as_facility(last[0])
            and (_names_document(last[-1]) or _is_discipline(last[-1]))
        )
        if run_in:
            elements[-1:] = [_facility_without_site(" - ".join(last[:-1])), last[-1]]
        else:
            elements[-1] = _type_without_dash(elements[-1])
    return lead + ". ".join(e for e in elements if e) + end + trail


# NO BAR IN A TITLE, AND THE AUTHOR'S CREDENTIAL CLOSES ITS ELEMENT. TITLE_PROMPT asks for
# "AUTHOR, CREDENTIALS. FACILITY. DOCUMENT TYPE." with the credentials written with periods. The
# senior reviewer, 2026-12-16, on the self-hosted model: titles "messed up" with bars between the
# elements ("<NAME>, LAC | <CLINIC> - <SITE> | TREATMENT PROGRESSION") or "missing periods"
# ("<NAME>, LAC THERAPY NOTES", the credential running into the document type). Both were the
# AUDIT's corrected titles; its prompt only asks it to keep "the capitalised header form it
# already uses".
# Measured on the live box (Gemini) the same day, over 26,186 summaries: 3 titles carried a bar and
# 90 a credential with no period running into a facility or a type (87 of them the audit's). So:
#   - a bar between elements becomes the period, the separator the format uses;
#   - an author's credential that runs into the next element is closed with its period, in the
#     spelling reviewers type (`_HOUSE_CREDENTIALS`: M.D. 1,442 against MD 23, D.C. 399 against
#     19, L.AC. 196 against 33). Where reviewers had closed such a run-on themselves they wrote the
#     dotted form 8 times and the plain one 3. A credential reviewers write without periods (PA-C,
#     FNP-C, OTD ...) keeps its spelling and only gets the period.
# A credential that already closes its element is NOT respelled: reviewers keep "PT." or "MD." as
# the model wrote it (a replay that respelled them moved 129 retyped titles away from what the
# reviewer typed and 42 closer). A second credential or degree after the first ("<NAME>, MD QME",
# "OTD OTR/L") is left alone: it is not the next element.
_HOUSE_CREDENTIALS = {
    "MD": "M.D.",
    "DO": "D.O.",
    "DC": "D.C.",
    "PT": "P.T.",
    "PTA": "P.T.A.",
    "DPT": "D.P.T.",
    "LAC": "L.AC.",
    "PA": "P.A.",
    "NP": "N.P.",
    "RN": "R.N.",
    "LVN": "L.V.N.",
    "DPM": "D.P.M.",
    "OD": "O.D.",
    "DDS": "D.D.S.",
    "PSYD": "PSY.D.",
}
# Credentials reviewers write as they come - only closed with a period when they run on.
_PLAIN_CREDENTIALS = frozenset(
    {"PA-C", "FNP", "FNP-C", "FNP-BC", "OT", "OTR", "OTD", "DNP", "MPT", "RPT", "COTA", "APRN"}
)
_CREDENTIAL_TOKEN = re.compile(r"([A-Z][A-Z.\-]{0,9}[A-Z]|[A-Z])(\.?)")
# Second credentials seen after a first one that the lists above do not hold.
_SECOND_CREDENTIALS = frozenset({"PHD", "OTR/L"})


def _is_another_credential(word: str) -> bool:
    """Whether ``word`` (stripped of its end punctuation) is a credential or a degree of its own."""
    bare = word.replace(".", "")
    return (
        word in _DEGREES
        or bare in _DEGREES
        or bare in _HOUSE_CREDENTIALS
        or bare in _PLAIN_CREDENTIALS
        or bare in _SECOND_CREDENTIALS
    )


def without_bars(line: str) -> str:
    """A header line with each bar between its elements made the period - see the note above.
    Returns ``line`` itself unless it has a bar."""
    if "|" not in (line or ""):
        return line
    lead, trail = line[: len(line) - len(line.lstrip())], line[len(line.rstrip()) :]
    stripped = line.strip()
    end = "." if stripped.endswith(".") else ""
    elements = [e for e in (part.strip(" .") for part in stripped.split("|")) if e]
    return lead + ". ".join(elements) + end + trail


def with_credential_closed(line: str) -> str:
    """A header line whose author's credential runs into the next element, closed with its period
    - see the note above. Returns ``line`` itself in every other case."""
    name, sep, rest = (line or "").partition(", ")
    token = _CREDENTIAL_TOKEN.match(rest) if sep else None
    if token is None or token.group(2) or not _AUTHOR_NAME.fullmatch(name.strip()):
        return line
    if _PRACTICE_KIND.search(name.strip()) or _DISCIPLINE.search(name):
        return line  # a facility before the comma, not a person
    spelled = token.group(1)
    key = spelled.replace(".", "")
    after = rest[token.end() :]
    if key not in _HOUSE_CREDENTIALS and key not in _PLAIN_CREDENTIALS:
        return line
    if not after.startswith(" ") or not after.strip():
        return line  # closed by a comma, or the line ends: nothing runs on
    following = after.split()[0].strip(".,")
    if not following[:1].isalpha():
        return line  # "<CITY>, PA 19104": a state and its ZIP code, not a credential
    if _is_another_credential(following):
        return line  # a second credential, not the next element
    house = _HOUSE_CREDENTIALS.get(key, spelled)
    return f"{name}, {house if house.endswith('.') else house + '.'}{after}"


# A COLON BETWEEN ELEMENTS, A COMMA AFTER THE AUTHOR'S CREDENTIAL, AND A CITY ON ITS OWN. The senior
# reviewer's error log, 2026-12-17: "Summary titles follow the format AUTHOR, CREDENTIAL. PROVIDER.
# DOCUMENT TITLE. - periods separate the author, the provider and the title, not commas or colons",
# and "Never include city names in the title unless they are part of a full facility name (e.g.,
# 'Encino Orthopedic Institute'). 'Encino' on its own is a city, not a facility."
#   - a colon between two elements becomes the period (`without_colons`);
#   - a comma that closes the author's credential becomes its period when an element that is not a
#     second credential follows (`with_credential_ended`): "<NAME>, ATTORNEY, <FIRM>" reads
#     "<NAME>, ATTORNEY. <FIRM>";
#   - a place (`title_places.PLACES`) that stands as an element of its own, follows a facility after
#     a dash, names an office ("SIMI VALLEY OFFICE") or opens the document type ("ENCINO PRIMARY
#     TREATING ...") goes (`without_places`). A place inside a facility's name stays.
# Measured read-only on the live box (Gemini) the same day, over 26,246 stored titles: 633 change.
# On the 244 a reviewer had retyped, the mean similarity to the reviewer's own title rose 0.803 ->
# 0.827. A colon came closer 9 times; 1 reviewer kept it. A comma after the credential came closer
# 59 times and went further 32 - and only in a line written all in commas: where the line has one
# comma ("<NAME>, M.D., <FACILITY>. <TYPE>") reviewers kept it more often than not, so that shape is
# left alone. A place came closer 66 times and went further 34 (reviewers who kept a city): the
# reviewer's rule is "never", so it follows the rule.
_ELEMENT_COLON = re.compile(r"(?<=[A-Za-z0-9)])\s{0,4}:\s{1,8}(?=[A-Za-z])")
# A label before a colon that keeps it: a telephone or fax number, a date, a claim, the subject.
_COLON_LABEL = re.compile(
    r"\b(?:TEL|TELEPHONE|PHONE|PH|FAX|DOS|DOI|DOB|DATE|ATTN|RE|SUBJECT|CLAIM|ACCT|NO)\.?$", re.I
)
_ATTORNEY_CREDENTIALS = frozenset({"ATTORNEY", "ATTORNEY AT LAW", "ESQ", "ESQUIRE"})
# Words a document type can open with, after a place that ran into it.
_TYPE_START = re.compile(
    r"(?:PRIMARY TREATING|TREATING PHYSICIAN|PROGRESS|PR-?\d|INITIAL|FOLLOW[- ]?UP|DOCTOR'?S"
    r"|DAILY NOTE|OFFICE VISIT|RE-?EVALUATION|EVALUATION|REPORT|NOTE|VISIT|CHART NOTE|WORK STATUS"
    r"|PERMANENT AND STATIONARY|SUPPLEMENTAL|COMPREHENSIVE|DISCHARGE SUMMARY|CONSULTATION"
    r"|HISTORY AND PHYSICAL)\b",
    re.I,
)


def without_colons(line: str) -> str:
    """A header line with each colon between two elements made the period - see the note above.
    Returns ``line`` itself unless it has one."""
    if ":" not in (line or ""):
        return line

    def separator(match: re.Match) -> str:
        # A label that opens the line ("RE:", "ATTN:", "DOS:") keeps its colon.
        before = line[: match.start()].strip()
        label = (len(before) <= 5 and " " not in before) or _COLON_LABEL.search(before)
        return match.group(0) if label else ". "

    return _ELEMENT_COLON.sub(separator, line)


def _ends_its_element(credential: str, after: str) -> bool:
    """Whether the comma between an author's ``credential`` and ``after`` stands for the period: the
    line is written all in commas, the credential is one, and what follows is no ZIP code, second
    credential or second author."""
    key = credential.strip().replace(".", "").upper()
    if key not in _HOUSE_CREDENTIALS and key not in _PLAIN_CREDENTIALS | _ATTORNEY_CREDENTIALS:
        return False
    element = after.split(". ")[0]
    if ", " not in element and ":" not in element:
        return False  # one comma only: reviewers keep "<NAME>, M.D., <FACILITY>. <TYPE>" as it is
    following = after.split()[0].strip(".,")
    if not following[:1].isalpha() or _is_another_credential(following.upper()):
        return False  # a state and its ZIP code, or a second credential
    next_name, _, next_rest = after.partition(", ")
    next_credential = (next_rest.split() or [""])[0].strip(".,")
    # A second author: "<NAME>, M.D., <NAME>, D.C. ..."
    return not (
        _AUTHOR_NAME.fullmatch(next_name.strip().upper())
        and _is_another_credential(next_credential.upper())
    )


def with_credential_ended(line: str) -> str:
    """A header line whose author's credential is followed by a comma and an element that is not a
    second credential, with that comma made the credential's period - see the note above. Returns
    ``line`` itself in every other case."""
    name, sep, rest = (line or "").partition(", ")
    if not sep or not _AUTHOR_NAME.fullmatch(name.strip().upper()):
        return line
    if _PRACTICE_KIND.search(name.strip()) or _DISCIPLINE.search(name):
        return line  # a facility before the comma, not a person
    credential, sep, after = rest.partition(", ")
    if not sep or not after.strip() or not _ends_its_element(credential, after):
        return line
    closed = credential if credential.endswith(".") else credential + "."
    return f"{name}, {closed} {after}"


# ONE SPELLING FOR A CREDENTIAL, 2026-12-29. The senior reviewer's logs of 22, 23 and 24 December
# report the same author's credential written three ways across one record - "NP." and "PT." where
# he writes N.P. and P.T., and one therapist given "P.T." on two notes and "D.P.T." on the rest.
# Asked whether this was worth a standing rule, he answered: "I think it looks better to be
# consistent, either with periods or without. It can be a hassle to change it every time manually,
# so we usually don't bother, but I say we keep the periods."
#
# That last clause settles a measurement that had refused this once before. `with_credential_closed`
# deliberately did NOT respell a credential that already closed its element, because a replay over
# the live box moved 129 retyped titles away from what the reviewer typed and only 42 closer - read
# then as "reviewers keep the model's spelling". His answer says what those 129 actually are: not a
# preference, a thing nobody bothers to retype. The house spelling is the one he writes.
#
# Only the author's OWN credential, and only the fifteen in `_HOUSE_CREDENTIALS`, which are the
# ones with a settled dotted form. A credential reviewers write plain (PA-C, FNP-C, OTD) keeps its
# spelling, a second credential or degree after the first is not the author's, and a reviewer's own
# typed title is never rewritten at all.
def with_credentials_spelled(line: str) -> str:
    """A header line whose author's credential is written the house way, periods and all.

    Returns ``line`` itself unless the author carries one of the house credentials; a credential
    already written that way rebuilds to the same string, so there is no early-out for it."""
    name, sep, rest = (line or "").partition(", ")
    if not sep or not _AUTHOR_NAME.fullmatch(name.strip().upper()):
        return line
    if _PRACTICE_KIND.search(name.strip()) or _DISCIPLINE.search(name):
        return line  # a facility before the comma, not a person
    token = _CREDENTIAL_TOKEN.match(rest)
    if token is None:
        return line
    house = _HOUSE_CREDENTIALS.get(token.group(1).replace(".", ""))
    if house is None:
        return line
    after = rest[token.end() :]
    # A credential that runs straight into the next element is `with_credential_closed`'s case: it
    # has to decide whether what follows is an element at all, and this would prejudge it.
    if not token.group(2) and after.startswith(" ") and after.strip():
        return line
    return f"{name}, {house}{after}"


# A BOARD CERTIFICATION, A SPECIALTY AND A ROLE ARE NOT A FACILITY AND NOT A CREDENTIAL.
#
# The senior reviewer's error log, 2026-12-17, on one orthopedic surgeon's fifteen reports in one
# record: "Board certifications and specialty descriptions are not credentials or facilities".
# Three shapes, all from the letterhead the title is read off: the board line ("CERTIFIED DIPLOMATE
# AMERICAN BOARD OF ORTHOPEDIC SURGERY"), the practice's tagline ("DISORDERS & SURGERY OF THE
# SPINE") and the specialty where the facility goes ("ORTHOPEDIC SURGERY, SPINE SURGERY").
#
# Measured over the 4,640 summary titles a reviewer has retyped on the live box (2026-12-18): of the
# elements between author and document type that name a qualification or a specialty and no practice,
# reviewers dropped 92 and kept 31. The two patterns below are the part of that where the corpus is
# one-sided:
#   - `_QUALIFICATION`, a board, an academy or a fellowship: 16 dropped, 0 kept;
#   - `_SPECIALTY_ONLY`, an element whose every word names a specialty: "ORTHOPEDIC SURGERY, SPINE
#     SURGERY" (9 dropped), "ORTHOPAEDIC SURGERY", "ORTHOPAEDIC SURGEON".
# A facility whose name holds ONE word of its own is never touched, which is why the vocabulary is a
# closed list rather than a keyword search: "ARROWHEAD ORTHOPAEDICS", "PRECISION ORTHOPEDICS AND
# SPORTS MEDICINE" and "PODIATRIC MEDICINE AND SURGERY OF THE FOOT AND ANKLE" (5 kept) all carry a
# word outside it and stay. Body parts are deliberately absent for that last one.
#
# What the same log asked for and the corpus REFUSED: dropping a second credential. Adam Locker took
# FAAOS, D.P.T., O.C.S. and QME out of these titles by hand, but over the whole box reviewers keep
# them - DPT kept 67 times, PTA 64, QME 28, FAAOS 10, against single figures dropped - so a rule
# would fight the record. Only a piece that names a ROLE rather than a licence is taken
# (`_NOT_A_CREDENTIAL`): "EMPLOYEE" (the patient, on a claim form), "PHYSICIAN", a judge's office.
_QUALIFICATION = re.compile(
    r"\bDIPLOMATE\b|\bBOARD[\s-]?CERTIFIED\b|\bFELLOWSHIP\b|\bAMERICAN (?:BOARD|ACADEMY) OF\b"
    r"|\bFELLOW,?\s+AMERICAN\b|\bCERTIFIED IN\b",
    re.I,
)
_SPECIALTY_WORD = re.compile(
    r"(?:AND|&|OF|THE|SURGERY|SURGEONS?|SURGICAL|MEDICINE|ORTHOPA?EDICS?|SPINE|SPORTS|PAIN"
    r"|PODIATRIC|PODIATRY|PHYSICAL|REHABILITATION|INTERNAL|FAMILY|GENERAL|ANESTHESIOLOGY"
    r"|NEUROLOGY|NEUROSURGERY|PSYCHIATRY|PLASTIC|RECONSTRUCTIVE|MICROVASCULAR|HAND|DISORDERS"
    r"|DISEASES)",
    re.I,
)
_NOT_A_CREDENTIAL = re.compile(
    r"^(?:EMPLOYEE|PHYSICIAN|PATIENT|CLAIMANT|APPLICANT|[A-Z' ]*ADMINISTRATIVE LAW JUDGE)$",
    re.I,
)
_SURGERY = re.compile(r"SURGERY|SURGEONS?|SURGICAL", re.I)


def _is_qualification(piece: str) -> bool:
    """Whether a comma piece is a board certification, an academy or a fellowship."""
    return bool(_QUALIFICATION.search(piece))


def _is_specialty_only(element: str) -> bool:
    """Whether a whole element names a surgical specialty and nothing else.

    A WHOLE element, never a comma piece of the author's: reviewers write "<NAME>, M.D.,
    ORTHOPAEDIC SURGEON" and keep it (measured: 19 such titles retyped with the specialty still
    there). And surgery alone, because "PHYSICAL MEDICINE AND REHABILITATION" and "FAMILY MEDICINE"
    name a department reviewers keep."""
    words = [w for w in re.split(r"[\s,&/\-\u2013\u2014]+", element.strip(" .,")) if w]
    return (
        len(words) >= 2
        and all(_SPECIALTY_WORD.fullmatch(w) for w in words)
        and any(_SURGERY.fullmatch(w) for w in words)
    )


def _drops_from_a_title(piece: str, author: bool) -> bool:
    """Whether a comma piece of an element carries no author, facility or document type."""
    bare = piece.strip(" .,")
    if not bare:
        return False
    if author and _NOT_A_CREDENTIAL.match(bare):
        return True
    return _is_qualification(bare)


def _kept_pieces_of(element: str, author: bool, keep_last: bool) -> str:
    """``element`` without its qualification and specialty pieces ("" when none is left).

    The author's own name (the first piece of the first element) and the document type (the last
    piece of the last element) are never dropped: they are what the title is for."""
    if not author and not keep_last and _is_specialty_only(element):
        return ""
    pieces = element.split(", ")
    kept = []
    for i, piece in enumerate(pieces):
        first_name = author and i == 0
        last_type = keep_last and i == len(pieces) - 1
        if first_name or last_type or not _drops_from_a_title(piece, author):
            kept.append(piece)
    return ", ".join(kept)


def without_qualifications(line: str) -> str:
    """A header line without a board certification, a specialty or a role - see the note above.

    Returns ``line`` itself unless it holds one. The last element keeps its final piece, so a title
    never loses its document type, and a line of one element is left alone."""
    stripped = (line or "").strip()
    elements = title_elements(stripped.rstrip(" ."))
    if len(elements) < 2:
        return line
    lead, trail = line[: len(line) - len(line.lstrip())], line[len(line.rstrip()) :]
    end = "." if stripped.endswith(".") else ""
    kept = []
    for i, element in enumerate(elements):
        pieces = _kept_pieces_of(element, author=i == 0, keep_last=i == len(elements) - 1)
        if pieces.strip(" ,."):
            kept.append(pieces)
    if len(kept) < 2:
        return line
    out = ". ".join(kept) + end
    return line if out == stripped else lead + out + trail


def _is_listed_place(piece: str) -> bool:
    words = piece.strip(" .,-\u2013\u2014").upper()
    if words.endswith(" OFFICE"):
        words = words[: -len(" OFFICE")]
    return words in PLACES


def _without_place_suffix(element: str) -> str:
    """A facility element with a place after its last spaced dash dropped."""
    pieces = _dash_pieces(element)
    if len(pieces) >= 2 and _is_listed_place(pieces[-1]) and not _is_listed_place(pieces[0]):
        return " - ".join(pieces[:-1])
    return element


def _without_places_in(element: str) -> str:
    """An element without the places among its comma pieces and after its last dash ("" when it is
    nothing but a place)."""
    pieces = [p for p in element.split(", ") if not _is_listed_place(p)]
    return _without_place_suffix(", ".join(pieces)) if pieces else ""


def _without_leading_place(element: str) -> str:
    """A document type with a place that ran into its front dropped ("ENCINO PRIMARY ...")."""
    words = element.split()
    for size in (3, 2, 1):
        if len(words) > size and " ".join(words[:size]).upper() in PLACES:
            rest = " ".join(words[size:])
            return rest if _TYPE_START.match(rest) else element
    return element


def without_places(line: str) -> str:
    """A header line without a place standing on its own - see the note above. Returns ``line``
    itself unless it has one."""
    stripped = (line or "").strip()
    if not stripped:
        return line
    lead, trail = line[: len(line) - len(line.lstrip())], line[len(line.rstrip()) :]
    end = "." if stripped.endswith(".") else ""
    elements = title_elements(stripped.rstrip(" ."))
    if len(elements) < 2:
        return line
    first, rest = elements[0], elements[1:]
    # An author element "NAME, CRED, <PLACE> OFFICE, ..." holds its pieces after commas.
    if ", " in first:
        pieces = first.split(", ")
        kept = pieces[:2] + [p for p in pieces[2:] if not _is_listed_place(p)]
        first = ", ".join([kept[0]] + [_without_place_suffix(p) for p in kept[1:]])
    kept_rest = [k for k in (_without_places_in(e) for e in rest[:-1]) if k]
    last = _without_leading_place(_without_places_in(rest[-1]) or rest[-1])
    out = ". ".join([first, *kept_rest, last]) + end
    return line if out == stripped else lead + out + trail


# THE AGENCY THAT PRINTS THE FORM IS NOT THE FACILITY, 2026-12-24. A reviewer, on a PR-2: "STATE OF
# CALIFORNIA DIVISION OF WORKERS' COMPENSATION was used as the facility ... The agency name printed
# on a state form is not the facility." California prints its own name across the top of every DWC
# form - the PR-2, the RFA, the 5021 - so the letterhead TITLE_PROMPT sends the model to is the
# state's, not the clinic's, and the clinic's own name is often further down the page or absent.
#
# Measured over every stored summary title on the live box, 2026-12-29: 183 name an agency in a
# facility slot. Of the 59 a reviewer retyped, 42 took the agency out and 17 kept it, and the split
# by category says why the two differ - a progress report removes it 15 to 2, a legal filing 23 to
# 8, while a Request for Authorization KEEPS it 5 to 3, because there the form IS the DWC's and its
# name belongs to the document. The last element is the document type and is never touched here
# (`without_places` draws the same line), so "REQUEST FOR AUTHORIZATION" and "DWC FORM RFA" are
# safe; only an element that is NOTHING BUT the agency goes.
#
# An insurer was measured beside it and NOT taken out: 76 titles name one, and of the 12 retyped
# the reviewer kept it 12 times. They sit in categories 15 and 10, where the insurer or its
# administrator IS who issued the document.
_AGENCIES = (
    "STATE OF CALIFORNIA",
    "DIVISION OF WORKERS COMPENSATION",
    "DIVISION OF WORKERS' COMPENSATION",
    "WORKERS COMPENSATION APPEALS BOARD",
    "WORKERS' COMPENSATION APPEALS BOARD",
    "DEPARTMENT OF INDUSTRIAL RELATIONS",
)


def _is_agency(piece: str) -> bool:
    """Is this comma piece nothing but the name of the agency that prints the form?

    "STATE OF CALIFORNIA DIVISION OF WORKERS' COMPENSATION" is one agency written as two, so a
    listed name may be followed by another; anything else after it makes the element a real
    facility whose name happens to start that way, and it is kept."""
    rest = piece.upper().strip(" .,")
    for name in _AGENCIES:
        if rest == name:
            return True
        if rest.startswith(name + " ") and _is_agency(rest[len(name) :]):
            return True
    return False


def _without_agency_in(element: str) -> str:
    """An element without its agency comma pieces ("" when it is nothing else)."""
    return ", ".join(p for p in element.split(", ") if not _is_agency(p))


# ...and the exception the same measurement found. On a document the agency itself ISSUES or
# RECEIVES - an Application for Adjudication, a Declaration of Readiness, an award or an order, a
# Request for Authorization on the DWC's own form - the agency is not stray letterhead, it is who
# the document is for, and a reviewer keeps it. Before this list the rule moved category 7 and 10
# titles the wrong way 9 times; those are the only categories it ever harmed. The document type is
# the last element, so the test costs nothing extra.
_AGENCY_DOCUMENTS = re.compile(
    r"\b(?:application\s+for\s+adjudication|declaration\s+of\s+readiness|request\s+for\s+"
    r"authorization|minutes\s+of\s+hearing|notice\s+of\s+hearing|findings\s+and\s+award|"
    r"compromise\s+and\s+release|stipulat\w+\s+with\s+request|petition|\blien\b|"
    r"\baward\b|\bappeal\b|\border\b)\b",
    re.I,
)


def without_agencies(line: str) -> str:
    """A header line without a facility element that only names the agency printing the form.

    The author (the first element) and the document type (the last) are left alone, exactly as
    `without_places` leaves them, and a document the agency itself issues or receives keeps it -
    see the note above."""
    stripped = (line or "").strip()
    if not stripped:
        return line
    lead, trail = line[: len(line) - len(line.lstrip())], line[len(line.rstrip()) :]
    end = "." if stripped.endswith(".") else ""
    elements = title_elements(stripped.rstrip(" ."))
    if len(elements) < 3 or _AGENCY_DOCUMENTS.search(elements[-1]):
        return line
    kept = [k for k in (_without_agency_in(e) for e in elements[1:-1]) if k]
    out = ". ".join([elements[0], *kept, elements[-1]]) + end
    return line if out == stripped else lead + out + trail


def tidy_title(title: str) -> str:
    """The deterministic clean-up every generated and every delivered title goes through: no
    license number (`without_license_numbers`), no date (`without_dates`), no bar
    (`without_bars`), no credential running into the next element (`with_credential_closed`),
    no spaced dash (`without_dashes`), no address (`without_address`), no agency
    standing where the facility goes (`without_agencies`), the author
    first-name-first, a health system's name only, and one name for a PR-2
    (`tidy_report_type`). Safe on a stored title: its decoration is kept where it was."""
    head, core, tail = split_decoration(without_dates(without_license_numbers(title or "")))
    core = with_credential_ended(with_credential_closed(without_bars(core)))
    core = with_credentials_spelled(core)
    core = without_agencies(without_places(without_colons(core)))
    core = without_qualifications(core)
    core = without_address(without_dashes(core))
    return tidy_report_type(tidy_author_and_facility(head + core + tail))


# ONE spelling per provider across a record. Titles are generated one sub-document at a time, each
# from its own pages, so a provider printed "JEFFERY FREESEMANN" on one form and "JEFFERY M.
# FREESEMANN" on the next got both in one delivered report. Adam Flake, 2026-09-24: "inconsistencies
# with the provider name with some titles including a middle name while others are not".
#
# The author is the element before the first comma - the TITLE_PROMPT form "AUTHOR, CREDENTIALS. ...".
# Only variants that can ONLY be one person are joined, because putting the wrong provider's name on
# an entry is worse than leaving two spellings of the right one. Adrian's review of the first cut
# (#396) reproduced four ways it joined different people, and each rule below closes one:
#
#   - The surname is the last word BEFORE a suffix (JR, SR, II ...), and the suffix is part of the
#     key: "JOHN SMITH JR." and "JOHN DAVIS JR." were one group when the suffix was the surname, and
#     a father and son can both practise.
#   - First names must be IDENTICAL. No near spelling (MARIA / MARIO) and no prefix (CHRIS /
#     CHRISTINA): in this caseload a common surname is exactly where two providers share one.
#   - An initial ("J.") joins a group only when exactly ONE first name in the record fits it -
#     otherwise it would state a first name the document never gave.
#   - Two different middle initials are two people. A spelling with NO middle joins only when every
#     middle in its group agrees, and is left alone when it could belong to more than one.
#   - A REVIEWER-EDITED title is never rewritten, and its spelling wins its group - the same "a
#     reviewer's own edit is theirs" rule the export applies to bodies.
#
# A group is otherwise rewritten to its most frequent spelling, ties going to the fuller one, then
# alphabetically. Only the name is touched; a title with no recognisable author is left as it came.
_AUTHOR_NAME = re.compile(r"[A-Z][A-Z'\-]{0,24}\.?(?: [A-Z][A-Z'\-]{0,24}\.?){1,4}")
_AUTHOR_CRED = re.compile(r"[A-Z][A-Z.\-/]{0,11}")
_NAME_SUFFIXES = frozenset({"JR", "SR", "II", "III", "IV", "V"})


def _author_parts(title: str):
    """``(name, key)`` for a title that opens with ``NAME, CREDENTIAL``, else ``None``.

    The key is ``(surname, suffix, credential)`` - see the note above."""
    name, sep, rest = (title or "").partition(", ")
    cred = _AUTHOR_CRED.match(rest) if sep else None
    if not cred or not _AUTHOR_NAME.fullmatch(name):
        return None
    words = name.replace(".", "").split()
    suffix = words[-1] if words[-1] in _NAME_SUFFIXES and len(words) > 2 else ""
    core = words[:-1] if suffix else words
    return name, (core[-1], suffix, cred.group(0).replace(".", "").upper())


def _first_and_middle(name: str) -> tuple[str, str]:
    """First name and middle initial ("" when none) of one spelling, suffix excluded."""
    words = name.replace(".", "").split()
    if words[-1] in _NAME_SUFFIXES and len(words) > 2:
        words = words[:-1]
    return words[0], (words[1][0] if len(words) > 2 else "")


def _spelling_rank(counts: dict[str, int], locked: set[str]):
    return lambda s: (s not in locked, -counts[s], -len(s.split()), -len(s), s)


def _people(spellings: list[str]) -> list[list[str]]:
    """The spellings of one surname + suffix + credential, split into the people they can only be."""
    by_first: dict[str, list[str]] = {}
    initials = []
    for s in spellings:
        first, _ = _first_and_middle(s)
        (initials if len(first) == 1 else by_first.setdefault(first, [])).append(s)
    people: list[list[str]] = []
    for group in by_first.values():
        middles = {_first_and_middle(s)[1] for s in group} - {""}
        if len(middles) <= 1:
            people.append(group)
            continue
        for m in sorted(middles):
            people.append([s for s in group if _first_and_middle(s)[1] == m])
        people.extend([s] for s in group if not _first_and_middle(s)[1])
    for s in initials:
        fits = [p for p in people if _first_and_middle(p[0])[0].startswith(s.split()[0][0])]
        if len(fits) == 1 and len({_first_and_middle(x)[0] for x in fits[0]}) == 1:
            fits[0].append(s)
        else:
            people.append([s])
    return people


# A NAME THE MODEL COULD NOT READ, 2026-12-21. A reviewer, on our own model: "It couldn't seem to
# read the last name, but it clearly shows under the signature typed" - the title went out as
# "CYNTHIA [ILLEGIBLE], D.C. ...", a placeholder standing where the surname belongs. TITLE_PROMPT
# already forbids it twice over ("never transcribe the strokes of a signature", "omit the AUTHOR ...
# rather than write a fragment or a guess"), and the Gemini box obeys: NOT ONE of its 27,060 stored
# summary titles holds a placeholder of any kind, and one draft title in 65,194 does. So this is not
# a prompt to write again - it is an answer the model occasionally gives anyway, and the deliverable
# must not carry it.
#
# A record usually names its own doctor somewhere: of the 8,064 (first name + credential) groups
# inside one record on the live box, 7,801 (96.7%) are one person. So a title whose author cannot be
# read takes the name the REST OF THE RECORD gives that first name and credential, and only when
# exactly one surname answers to them - the other 3.3% abstain rather than guess between two people.
#
# With nothing to take, the author element goes. A lone first name is not how the office writes a
# name: of the author names reviewers typed themselves, 3,864 are a full name and 30 (0.8%) are one
# word. The facility and the document type carry the line instead, which is what TITLE_PROMPT asks
# for when a name cannot be read in full.
_UNREADABLE_NAME = re.compile(
    r"\[[^\]]*(?:ILLEGIBLE|UNREADABLE|NOT\s+LEGIBLE|INDECIPHERABLE|UNKNOWN)[^\]]*\]"
    r"|\([^)]*(?:ILLEGIBLE|UNREADABLE|NOT\s+LEGIBLE|INDECIPHERABLE)[^)]*\)"
    r"|\bILLEGIBLE\b|\bUNREADABLE\b|\bINDECIPHERABLE\b",
    re.IGNORECASE,
)


def holds_an_unreadable_name(title: str) -> bool:
    """Does this header line stand a placeholder where something should be read?"""
    return bool(_UNREADABLE_NAME.search(title or ""))


def _named_in_the_record(titles: list[str], locked: list[bool]) -> dict[tuple[str, str], str]:
    """``(first name, credential) -> the one full name the record gives it``, leaving out the pairs
    two people answer to. A reviewer's own spelling wins where one exists."""
    names: dict[tuple[str, str], dict[str, tuple[str, bool]]] = {}
    for title, is_locked in zip(titles, locked, strict=True):
        parts = _author_parts(title)
        # A name with a placeholder in it is not a name: "CYNTHIA ILLEGIBLE, D.C." parses, and
        # counted as a spelling it would make the record look like two people - so the pass would
        # abstain on the very title it is for.
        if not parts or holds_an_unreadable_name(parts[0]):
            continue
        name, (surname, _suffix, cred) = parts
        spellings = names.setdefault((_first_and_middle(name)[0].upper(), cred), {})
        spellings[name] = (surname, spellings.get(name, (surname, False))[1] or is_locked)
    chosen = {}
    for key, spellings in names.items():
        if len({surname for surname, _ in spellings.values()}) != 1:
            continue  # two people share this first name here; say nothing rather than guess
        pinned = [name for name, (_surname, is_locked) in spellings.items() if is_locked]
        chosen[key] = max(
            pinned or list(spellings), key=lambda name: (len(name.split()), len(name))
        )
    return chosen


def named_from_the_record(titles: list[str], locked: list[bool] | None = None) -> list[str]:
    """``titles`` with a name the model could not read taken from the rest of the record, or the
    author dropped where the record does not give it - see the note above.

    Runs before the spelling passes, so a title it completes takes part in them like any other.
    A reviewer's own title is never touched."""
    locked = locked or [False] * len(titles)
    if not any(holds_an_unreadable_name(t) for t in titles):
        return titles
    chosen = _named_in_the_record(titles, locked)
    return [
        title if is_locked or not holds_an_unreadable_name(title) else _with_a_name(title, chosen)
        for title, is_locked in zip(titles, locked, strict=True)
    ]


def _without_the_placeholder(element: str) -> str:
    """``element`` with the placeholder taken out, and the spacing closed up. "" when nothing
    readable is left."""
    left = " ".join(_UNREADABLE_NAME.sub(" ", element).split()).strip(" ,-")
    return left if any(c.isalpha() or c.isdigit() for c in left) else ""


def _an_author_named(element: str, chosen: dict[tuple[str, str], str]) -> str | None:
    """The author element named from ``chosen``; "" to drop it; None when it is not an author whose
    name cannot be read."""
    name, sep, rest = element.partition(", ")
    cred = _AUTHOR_CRED.match(rest) if sep else None
    if not cred or not holds_an_unreadable_name(name):
        return None
    words = [w for w in name.split() if not holds_an_unreadable_name(w)]
    full = chosen.get((words[0].upper(), cred.group(0).replace(".", "").upper())) if words else None
    # Without a name from the record, the author goes: a lone first name is not a name.
    return f"{full}, {rest}" if full else ""


def _element_kept(element: str, chosen: dict[tuple[str, str], str], *, author: bool, last: bool):
    """The element as the line should keep it; "" to drop it.

    ``last`` is the document type, which is left alone: a document CAN be an illegible one - the
    reviewers have a category for it - and only a name nobody could read is taken out."""
    if last or not holds_an_unreadable_name(element):
        return element
    named = _an_author_named(element, chosen) if author else None
    return named if named is not None else _without_the_placeholder(element)


def _with_a_name(line: str, chosen: dict[tuple[str, str], str]) -> str:
    """``line`` with its unreadable author named from ``chosen`` or dropped, and a placeholder in
    any other element taken out of it."""
    stripped = (line or "").strip()
    elements = title_elements(stripped.rstrip(" ."))
    if not elements:
        return line
    lead, trail = line[: len(line) - len(line.lstrip())], line[len(line.rstrip()) :]
    end = "." if stripped.endswith(".") else ""
    kept = []
    for i, element in enumerate(elements):
        left = _element_kept(
            element,
            chosen,
            author=i == 0,
            last=i == len(elements) - 1 and len(elements) > 1,
        )
        if left:
            kept.append(left)
    if not kept:
        return line  # a line that is nothing but a placeholder is left for a reviewer to see
    out = lead + ". ".join(kept) + end + trail
    return line if out == line else out


def consistent_authors(titles: list[str], locked: list[bool] | None = None) -> list[str]:
    """``titles`` with every spelling of one provider made the same - see the note above.

    ``locked`` marks reviewer-edited titles: never rewritten, and their spelling wins its group."""
    locked = locked or [False] * len(titles)
    parts = [_author_parts(t) for t in titles]
    counts: dict[tuple, dict[str, int]] = {}
    pinned: set[str] = set()
    for p, is_locked in zip(parts, locked, strict=True):
        if p:
            spellings = counts.setdefault(p[1], {})
            spellings[p[0]] = spellings.get(p[0], 0) + 1
            if is_locked:
                pinned.add(p[0])
    chosen: dict[tuple, str] = {}
    for key, spellings in counts.items():
        for person in _people(list(spellings)):
            canonical = min(person, key=_spelling_rank(spellings, pinned))
            chosen.update({(name, key): canonical for name in person})
    return [
        title if not p or is_locked else chosen[(p[0], p[1])] + title[len(p[0]) :]
        for title, p, is_locked in zip(titles, parts, locked, strict=True)
    ]


# A short all-letters token before a period is an ABBREVIATION, not the end of an element:
# `ST. MARY'S`, `MT. SINAI`, `U.S. HEALTHWORKS` are ordinary facility names. Splitting on ". "
# alone tore them in half and the PROVIDER column read `ST - MARY'S HOSPITAL`, in a page a client
# reads. Bounded at three characters because that is what the real cases need and a longer bound
# starts swallowing genuine one-word elements. Lives here rather than in `bundles.py` because the
# record-level facility pass below needs the same split, and `bundles` imports this module.
_ABBREVIATION = re.compile(r"^[A-Za-z][A-Za-z.]{0,2}$")
# ...but NOT into the LAST element, which is the document type by TITLE_PROMPT's contract (#316). A
# short facility name in front of it - `JANE SMITH, M.D. UCI. MRI OF THE KNEE` - is a whole element,
# and joining it put the facility in the diagnostics cover page's REPORT TITLE column. Measured over
# the delivered titles on the live box (copy of 2026-10-07): every short fragment joined into the
# last element was a facility acronym (CMC 30, QVH 4, ...), a company suffix (INC 9) or a stray
# credential, EXCEPT a name prefix, which still joins wherever it is - `DR. JOHN DOE ...` as a whole
# title, `ST. JOHN'S ... DISCHARGE SUMMARY`.
_NAME_PREFIX = frozenset({"DR", "ST", "MT", "FT", "MR", "MS", "MRS", "STE", "U.S"})


def _joins_next(fragment: str, last: bool) -> bool:
    """Is ``fragment`` the front half of an abbreviated name the next element completes?"""
    if not _ABBREVIATION.match(fragment):
        return False
    return not last or fragment.upper() in _NAME_PREFIX


def title_elements(title: str) -> list[str]:
    """The header line's elements, with abbreviations and the author kept whole.

    The author is everything up to its ``NAME, CREDENTIAL`` comma. A middle initial carries its
    own period, so `JANE K. ROE, M.D. VALLEY CLINIC. MRI` split as `JANE K` / `ROE, M.D` /
    `VALLEY CLINIC` / `MRI`, and the diagnostics cover page printed `JANE K - ROE, M.D. - VALLEY
    CLINIC` in its PROVIDER column - on 102 of the 921 titles in that bundle's categories on the
    live box, 2026-10-07. The abbreviation rule cannot catch it: `JANE K` is no abbreviation."""
    raw = [p for p in (part.strip(" .") for part in re.split(r"\.\s+", title)) if p]
    elements: list[str] = []
    for i, part in enumerate(raw):
        # A fragment this short followed by more text is the front half of an abbreviated name,
        # so it rejoins what the split separated. The `elements` guard keeps a genuinely short
        # LAST element - a document type of "CT" - from being merged into nothing. Into the last
        # element only a name prefix joins (`_NAME_PREFIX`, #316).
        if elements and _joins_next(elements[-1], last=i == len(raw) - 1):
            elements[-1] = f"{elements[-1]}. {part}"
        else:
            elements.append(part)
    author_end = next((i for i, e in enumerate(elements) if ", " in e), 0)
    if author_end and _author_parts(title):
        elements[: author_end + 1] = [". ".join(elements[: author_end + 1])]
    return elements


# ONE spelling per facility for each provider across a record - `consistent_authors`' counterpart,
# for the same reason: each title is read from its own pages, and a letterhead that OCR garbles on
# one form (a logo, a faint fax) gets a garbled facility on that entry only. The reviewers,
# 2026-10-06, on a record where one entry by a doctor named his institute correctly and the next
# carried letters from its logo instead: "Maybe we can make sure that it only types real words".
#
# Joined only when a spelling can ONLY be the same place, because the wrong facility on an entry is
# worse than two spellings of the right one:
#
#   - Within ONE author element (after `consistent_authors`), so the doctor anchors the practice.
#     A title with no author, or no facility element, is left alone.
#   - The same number of words, with at most half of them differing (one, in a short name), and
#     every differing pair a near spelling of each other: both words at least four letters, a
#     difflib ratio of at least 0.80, and the same compass words (NORTH, SOUTH, EAST, WEST) in
#     each. That joins ORTHOPAEDIC / ORTHOPEDIC and a letter OCR misread, and keeps NORTH /
#     SOUTH, MEDICAL / DENTAL and CLINIC 1 / CLINIC 2 apart. The compass rule is what keeps
#     WESTSIDE / EASTSIDE apart, at 0.88. The ratio is 0.80 rather than 0.75 because EAST / WEST
#     scores exactly 0.75 - a near miss worth not depending on - and the replay below joined the
#     same titles at either value.
#     It does NOT join a garble that changes the word count: "SANTA MONICA <NAME> INSTITUTE"
#     against "LOS ANGELES <NAME> INSTITUTE" scores 0.75 on the whole string, which is as close as
#     the reported garble did (0.80), so no whole-string threshold separates a misread from a
#     second site of one practice.
#   - A variant moves to the spelling more of that author's entries carry, or to a reviewer's.
#     A REVIEWER-EDITED title is never rewritten and its spelling wins, as for authors.
#
# Replayed read-only over every stored title on the live box, 2026-10-07: 25 titles in 13 records
# would change, 18 distinct pairs, every one a misread or a spelling of the same name. With the
# reviewer locks switched OFF, it would have changed 3 of the 850 titles a reviewer typed - all
# three one reviewer's own typo of a facility the rest of the record spelled right.
_FACILITY_MIN_WORD = 4
_FACILITY_MIN_RATIO = 0.80
_COMPASS = ("NORTH", "SOUTH", "EAST", "WEST")


def _facility_words(facility: str) -> list[str]:
    return re.sub(r"[^A-Z0-9]+", " ", facility.upper().replace("&", " AND ")).split()


def _compass(word: str) -> set[str]:
    return {c for c in _COMPASS if c in word}


def _same_facility(variant: str, candidate: str) -> bool:
    """Whether two facility spellings can only be one place - see the note above."""
    a, b = _facility_words(variant), _facility_words(candidate)
    if not a or len(a) != len(b):
        return False
    diffs = [(x, y) for x, y in zip(a, b, strict=True) if x != y]
    if len(diffs) > max(1, len(a) // 2):
        return False
    return all(
        min(len(x), len(y)) >= _FACILITY_MIN_WORD
        and difflib.SequenceMatcher(None, x, y).ratio() >= _FACILITY_MIN_RATIO
        and _compass(x) == _compass(y)
        for x, y in diffs
    )


def _facility_parts(title: str):
    """``(author, facility, facility start)`` for an ``AUTHOR, CRED. FACILITY. TYPE`` title, else
    ``None``. The start is where the facility sits in ``title`` itself, so only that span is ever
    replaced. A document type must follow the facility, so a title of author and type alone has
    none."""
    if not _author_parts(title):
        return None
    elements = title_elements(title)
    if len(elements) < 3:
        return None
    start = title.find(elements[1], title.index(", "))
    return (elements[0].upper(), elements[1], start) if start >= 0 else None


def consistent_facilities(titles: list[str], locked: list[bool] | None = None) -> list[str]:
    """``titles`` with every spelling of one author's facility made the same - see the note above.

    ``locked`` marks reviewer-edited titles: never rewritten, and their spelling wins its group."""
    locked = locked or [False] * len(titles)
    parts = [_facility_parts(t) for t in titles]
    counts: dict[str, dict[str, int]] = {}
    pinned: set[tuple[str, str]] = set()
    spelled: dict[tuple[str, str], str] = {}
    for p, is_locked in zip(parts, locked, strict=True):
        if not p:
            continue
        key = " ".join(p[1].upper().split())
        group = counts.setdefault(p[0], {})
        group[key] = group.get(key, 0) + 1
        if is_locked:
            pinned.add((p[0], key))
            spelled[(p[0], key)] = p[1]
        spelled.setdefault((p[0], key), p[1])
    out = []
    for title, p in zip(titles, parts, strict=True):
        if not p:
            out.append(title)
            continue
        author, facility, start = p
        key = " ".join(facility.upper().split())
        # A reviewer's spelling is pinned, which covers every title carrying it: the edited one,
        # and an unedited one that agrees with it and would otherwise follow a commoner garble.
        if (author, key) in pinned:
            out.append(title)
            continue
        group = counts[author]
        candidates = [
            c
            for c in group
            if c != key
            and _same_facility(key, c)
            and (group[c] > group[key] or (author, c) in pinned)
        ]
        if not candidates:
            out.append(title)
            continue
        # A reviewer's spelling first, then the most common, then a fixed order on a tie.
        best = max([((author, c) in pinned, group[c], c) for c in candidates])[2]
        out.append(title[:start] + spelled[(author, best)] + title[start + len(facility) :])
    return out


# A listed health system's own ABBREVIATION is the system - in a record that names the system in
# full. Reviewer feedback, 2026-10-13, on one record: "for the same location it might say 'Concentra
# Medical Centers,' just 'Concentra' or 'CMC-<site>'". CMC is Concentra Medical Centers' own
# abbreviation, and on the live box the same day 33 of the 36 records naming CMC named Concentra
# too. The other three keep "CMC" as it came: an abbreviation alone could be another place, and the
# wrong facility on an entry is worse than two names for the right one. A site after the
# abbreviation goes with it, as after the full name (`_system_name_only`).
_SYSTEM_ABBREVIATIONS = {"CMC": "CONCENTRA"}
_ABBREVIATION_AT_START = {
    short: re.compile(rf"{re.escape(short)}(?![A-Za-z0-9])", re.I)
    for short in _SYSTEM_ABBREVIATIONS
}


def _abbreviated_system(facility: str) -> str | None:
    """The listed system ``facility`` abbreviates - the abbreviation alone, or followed by a site -
    else ``None``."""
    bare = facility.strip()
    for short, system in _SYSTEM_ABBREVIATIONS.items():
        match = _ABBREVIATION_AT_START[short].match(bare)
        if match:
            tail = bare[match.end() :].strip(" .,-\u2013")
            return system if not tail or _is_site(tail) else None
    return None


def _names_system(facility: str, system: str) -> bool:
    """Whether ``facility`` opens with the listed ``system``'s name."""
    words = system.split()
    return _facility_words(facility)[: len(words)] == words


def consistent_systems(titles: list[str], locked: list[bool] | None = None) -> list[str]:
    """``titles`` with a listed system's abbreviation turned to the system's name, wherever another
    title in the record names that system - see the note above.

    ``locked`` marks reviewer-edited titles: never rewritten, though they count as naming one."""
    locked = locked or [False] * len(titles)
    parts = [_facility_parts(t) for t in titles]
    named = {s for p in parts if p for s in _HEALTH_SYSTEMS if _names_system(p[1], s)}
    out = []
    for title, p, is_locked in zip(titles, parts, locked, strict=True):
        system = _abbreviated_system(p[1]) if p and not is_locked else None
        if p and system in named:
            _, facility, start = p
            out.append(title[:start] + system + title[start + len(facility) :])
        else:
            out.append(title)
    return out


def _pr2_parts(title: str):
    """``(author key, document type span)`` for a title that names an author and a document type,
    else ``None``."""
    author = _author_parts(title)
    span = _type_span(title) if author else None
    return (author[1], span) if author and span else None


def consistent_report_types(
    titles: list[str], categories: list, locked: list[bool] | None = None
) -> list[str]:
    """``titles`` with a category 1 document type of just "PROGRESS REPORT" given the PR-2 form's
    name, wherever the same author's category 1 titles in the record name the form - see the note
    on `PR2_REPORT_TYPE`.

    ``locked`` marks reviewer-edited titles: never rewritten, though they count as naming the form.
    The author is matched on `consistent_authors`' key, so run that first."""
    locked = locked or [False] * len(titles)
    parts = [
        _pr2_parts(t) if str(c) == "1" else None for t, c in zip(titles, categories, strict=True)
    ]
    writes_pr2 = {
        p[0] for t, p in zip(titles, parts, strict=True) if p and _names_pr2(t[p[1][0] : p[1][1]])
    }
    out = []
    for title, p, is_locked in zip(titles, parts, locked, strict=True):
        if p and not is_locked and p[0] in writes_pr2:
            start, end = p[1]
            if _type_words(title[start:end]) == _BARE_PROGRESS_REPORT:
                out.append(title[:start] + PR2_REPORT_TYPE + title[end:])
                continue
        out.append(title)
    return out


# ONE DOCUMENT TYPE AND ONE FACILITY PER FORMAT. The senior reviewer, 2026-12-10, on three
# chiropractic notes of one record: "These three reports are the exact same format, but one of them
# includes Concentra as the facility while the other two don't. Also, the titles are different:
# 'Visit Note', 'Progress Note', and then just 'Report'". Each title is written from its own pages,
# and the form prints no document type at all ("Transcription"), so the model named it three ways.
#
# Among a record's category 5 notes (physical and occupational therapy, chiropractic, acupuncture)
# whose first pages are ONE FORMAT (`title_formats.same_format`: the labels printed in their header
# block) and whose authors share one discipline (a D.C. is chiropractic, a P.T. physical therapy,
# an L.Ac. acupuncture - from the credential, else from the document type's own words):
#
#   - A note whose document type is a plain visit-note wording (`_VISIT_NOTE_TYPES`, once the
#     discipline in front of it is set aside: NOTE, VISIT NOTE, PROGRESS NOTE, REPORT, DAILY NOTE,
#     SOAP NOTE, TREATMENT NOTE ...) takes the group's commonest such wording; on a tie, one the
#     group writes with its discipline, then the first in the record. Spelled as the group spells
#     it with the discipline where it does ("CHIROPRACTIC VISIT NOTE"). An evaluation, a
#     re-evaluation, a plan of care, a discharge, a treatment log - any other wording - is a
#     different document and keeps its own.
#   - For physical and occupational therapy a PROGRESS NOTE is the periodic re-assessment, not the
#     daily note, so those two are never written into each other (reviewers kept them apart).
#   - A note that names no facility takes the group's facility, when the group names exactly one
#     and it holds no digit (a "facility" with a digit is an address the title model took for one).
#
# A REVIEWER-EDITED title is never rewritten: its wording wins its group, and its facility counts.
# Only the type and the facility move; the author is the note's own.
#
# Replayed read-only on the live box over every record with category 5 notes (2026-12-10): 507
# titles in 77 records change. On the titles reviewers had retyped, the document type moved to
# theirs 40 times and away 6, the facility 32 times and away 4.
_VISIT_NOTE_TYPES = frozenset(
    {
        "NOTE",
        "NOTES",
        "VISIT",
        "VISIT NOTE",
        "VISIT NOTES",
        "PROGRESS NOTE",
        "PROGRESS NOTES",
        "REPORT",
        "TREATMENT",
        "TREATMENT NOTE",
        "TREATMENT NOTES",
        "DAILY NOTE",
        "DAILY NOTES",
        "DAILY TREATMENT NOTE",
        "DAILY VISIT NOTE",
        "SOAP NOTE",
        "SOAP NOTES",
        "TREATMENT SOAP NOTE",
        "DAILY TREATMENT SOAP NOTE",
        "ENCOUNTER NOTE",
        "OFFICE VISIT",
        "OFFICE VISIT NOTE",
        "CHART NOTE",
        "CHART NOTES",
        "CLINICAL NOTE",
        "FOLLOW-UP NOTE",
        "FOLLOW-UP VISIT",
    }
)
_THERAPY_CATEGORY = "5"
# The four therapy disciplines, as a group's discipline is named.
_CHIROPRACTIC = "CHIROPRACTIC"
_PHYSICAL_THERAPY = "PHYSICAL THERAPY"
_OCCUPATIONAL_THERAPY = "OCCUPATIONAL THERAPY"
_ACUPUNCTURE = "ACUPUNCTURE"
_DISCIPLINE_BY_CREDENTIAL = {
    "DC": _CHIROPRACTIC,
    "PT": _PHYSICAL_THERAPY,
    "DPT": _PHYSICAL_THERAPY,
    "PTA": _PHYSICAL_THERAPY,
    "MPT": _PHYSICAL_THERAPY,
    "RPT": _PHYSICAL_THERAPY,
    "LAC": _ACUPUNCTURE,
    "OT": _OCCUPATIONAL_THERAPY,
    "OTR": _OCCUPATIONAL_THERAPY,
    "OTR/L": _OCCUPATIONAL_THERAPY,
    "OTD": _OCCUPATIONAL_THERAPY,
    "COTA": _OCCUPATIONAL_THERAPY,
}
_DISCIPLINE_OF_TYPE = (
    (re.compile(r"CHIROPRACT"), _CHIROPRACTIC),
    (re.compile(r"PHYSICAL THERAPY|PHYSIOTHERAPY|\bPT\b"), _PHYSICAL_THERAPY),
    (re.compile(r"OCCUPATIONAL THERAPY|\bOT\b"), _OCCUPATIONAL_THERAPY),
    (re.compile(r"ACUPUNCT"), _ACUPUNCTURE),
)
_DISCIPLINE_FIRST = re.compile(
    r"^(?:CHIROPRACTIC|CHIROPRACTOR|PHYSICAL THERAPY|PHYSIOTHERAPY|PT|OCCUPATIONAL THERAPY|OT"
    r"|ACUPUNCTURE|THERAPY)\s+"
)
# The disciplines where a progress note is its own document: the periodic re-assessment.
_PROGRESS_IS_ITS_OWN = frozenset({_PHYSICAL_THERAPY, _OCCUPATIONAL_THERAPY})
_PROGRESS_NOTE_TYPES = frozenset({"PROGRESS NOTE", "PROGRESS NOTES"})


def _plain(words: str) -> str:
    """``words`` upper-cased, periods dropped, one space between words."""
    return " ".join(words.upper().replace(".", " ").split())


def _note_type(title: str) -> tuple[int, int, str] | None:
    """``(start, end, wording without its discipline)`` of a title's document type, else None."""
    span = _type_span(title)
    if span is None:
        return None
    return span[0], span[1], _DISCIPLINE_FIRST.sub("", _plain(title[span[0] : span[1]]))


def _discipline(title: str) -> str | None:
    """A therapy note's discipline: from its author's credential, else from its document type."""
    author = _author_parts(title)
    if author and author[1][2] in _DISCIPLINE_BY_CREDENTIAL:
        return _DISCIPLINE_BY_CREDENTIAL[author[1][2]]
    span = _type_span(title)
    kind = title[span[0] : span[1]].upper() if span else ""
    return next((name for pattern, name in _DISCIPLINE_OF_TYPE if pattern.search(kind)), None)


def _format_groups(titles: list[str], categories: list, formats: list) -> list[list[int]]:
    """The record's category 5 notes that are one format and one discipline, two or more to a
    group, each in record order."""
    notes = [
        i
        for i, (title, category) in enumerate(zip(titles, categories, strict=True))
        if str(category) == _THERAPY_CATEGORY and formats[i] and _author_parts(title or "")
    ]
    discipline = {i: _discipline(titles[i]) for i in notes}

    def linked(i: int, j: int) -> bool:
        one_discipline = bool(discipline[i]) and discipline[i] == discipline[j]
        return one_discipline and same_format(formats[i], formats[j])

    return _linked_groups(notes, linked)


def _linked_groups(items: list[int], linked) -> list[list[int]]:
    """``items`` grouped by the pairs ``linked(i, j)`` joins, through any chain of them; two or more
    to a group, each in the order given."""
    parent = {i: i for i in items}

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for at, i in enumerate(items):
        for j in items[at + 1 :]:
            if linked(i, j):
                parent[root(i)] = root(j)
    groups: dict[int, list[int]] = {}
    for i in items:
        groups.setdefault(root(i), []).append(i)
    return [members for members in groups.values() if len(members) > 1]


def _wording_for(
    titles: list[str], members: list[int], locked: list[bool], types: dict
) -> str | None:
    """The one visit-note wording for ``members`` - see the note above - as spelled in a title."""
    if len(members) < 2:
        return None
    pinned = [types[i][2] for i in members if locked[i]]
    if pinned:
        target = Counter(pinned).most_common(1)[0][0]
    else:
        counts = Counter(types[i][2] for i in members)
        top = max(counts.values())
        tied = [core for core in counts if counts[core] == top]
        spelled = {types[i][2] for i in members if _named(titles, types, i)}
        order = [types[i][2] for i in members]
        target = min([c for c in tied if c in spelled] or tied, key=order.index)
    spellings = [titles[i][types[i][0] : types[i][1]] for i in members if types[i][2] == target]
    named = [s for s in spellings if _plain(s) != target]
    return (named or spellings)[0]


def _named(titles: list[str], types: dict, i: int) -> bool:
    """Whether title ``i`` writes its visit-note wording with its discipline in front."""
    start, end, core = types[i]
    return _plain(titles[i][start:end]) != core


def _one_wording(titles: list[str], members: list[int], locked: list[bool], discipline) -> None:
    """Give ``members``' visit-note types one wording each kind, in place."""
    types = {i: t for i in members if (t := _note_type(titles[i])) and t[2] in _VISIT_NOTE_TYPES}

    def kind(i: int) -> str:
        own = discipline in _PROGRESS_IS_ITS_OWN and types[i][2] in _PROGRESS_NOTE_TYPES
        return "progress" if own else "visit"

    for wanted in ("visit", "progress"):
        same = [i for i in members if i in types and kind(i) == wanted]
        wording = _wording_for(titles, same, locked, types)
        if wording is None:
            continue
        for i in same:
            start, end, _ = types[i]
            if not locked[i] and _plain(titles[i][start:end]) != _plain(wording):
                titles[i] = titles[i][:start] + wording + titles[i][end:]


def _one_facility(titles: list[str], members: list[int], locked: list[bool]) -> None:
    """Give ``members`` that name no facility the group's one facility, in place."""
    named = {_plain(e[1]): e[1] for i in members if len(e := title_elements(titles[i])) >= 3}
    if len(named) != 1:
        return
    facility = next(iter(named.values())).strip(" .")
    if any(ch.isdigit() for ch in facility):
        return
    for i in members:
        span = _type_span(titles[i])
        if locked[i] or span is None or len(title_elements(titles[i])) != 2:
            continue
        titles[i] = titles[i][: span[0]] + facility + ". " + titles[i][span[0] :]


def same_format_titles(
    titles: list[str], categories: list, formats: list | None, locked: list[bool] | None = None
) -> list[str]:
    """``titles`` with each group of one-format category 5 notes given one visit-note wording and
    one facility - see the note above. ``formats`` is each title's first page format
    (`title_formats.page_format`), None where unknown; no list at all (a caller without the
    record's page text) changes nothing. ``locked`` marks reviewer-edited titles."""
    out = list(titles)
    if formats is None:
        return out
    locked = locked or [False] * len(titles)
    for members in _format_groups(out, categories, formats):
        _one_wording(out, members, locked, _discipline(out[members[0]]))
        _one_facility(out, members, locked)
    return out


# FIRST NAME FIRST, PROVEN BY THE RECORD. `_first_name_first` turns an author round only in the one
# shape that cannot be anything else - SURNAME, GIVEN, CREDENTIAL - so a title opening "SMITH, JOHN
# MD." (no comma before the credential) or "SMITH, JOHN." (no credential) was left as printed: on a
# title alone it cannot be told from "SMITH, D.C." or a facility followed by its site. The senior
# reviewer, 2026-11-10: "occasionally the names would be Last Name, First Name instead of First
# Name, Last Name". Health-record printouts list their providers surname first, and the title model
# copies what is printed.
#
# The RECORD settles it: when another title of the same record names the same person first name
# first ("JOHN SMITH, M.D."), "SMITH, JOHN" is that person written the other way round. Measured on
# the live box on 2026-11-11 over the titles shown to reviewers that open "X, Y": where the record
# held that proof, the reviewers who retyped such a title turned the name round 26 times out of 26;
# where it did not, they left "X, Y" as it was 354 times and turned it round 40. So without the
# proof nothing is changed - "SMITH, JANE" and "KAISER PERMANENTE, FONTANA" look alike to a rule.
#
# The match is on the whole name, initials aside: the given names and surname of the "X, Y" title
# must read, word for word, as the name of a first-name-first title in the same record. A name with
# a suffix (JR, III ...) is left alone. A reviewer-edited title is never rewritten, but its name
# counts as proof. Only the name moves; a credential the page printed without a comma gets one, so
# "SMITH, JOHN MD." becomes "JOHN SMITH, MD.", the TITLE_PROMPT form.
_NAME_TOKEN = re.compile(r"[A-Z][A-Z'\-]{1,24}")
_INITIAL_TOKEN = re.compile(r"[A-Z]\.?")
_SURNAME_OPENING = re.compile(r"((?:[A-Z][A-Z'\-]{1,24} ){0,2}[A-Z][A-Z'\-]{1,24}), (\S.*)", re.S)
_HONORIFICS = frozenset({"DR", "MR", "MRS", "MS"})


def _name_key(words: list[str]) -> tuple[str, ...]:
    """A name's words without initials or an honorific, for matching one person's two spellings."""
    return tuple(
        w for w in words if not _INITIAL_TOKEN.fullmatch(w) and w.rstrip(".") not in _HONORIFICS
    )


def _named_first_name_first(title: str) -> tuple[str, ...] | None:
    """The name a title opens with in FIRST LAST order - "JOHN A. SMITH, M.D. ..." - as a key."""
    name, sep, _ = title.upper().partition(", ")
    words = [w.rstrip(".") for w in name.split()]
    if not sep or not 2 <= len(words) <= 5 or not _NAME_TOKEN.fullmatch(words[0]):
        return None
    if any(w in _NAME_SUFFIXES for w in words):
        return None
    if not all(_NAME_TOKEN.fullmatch(w) or _INITIAL_TOKEN.fullmatch(w) for w in words):
        return None
    key = _name_key(words)
    return key if len(key) >= 2 else None


def _given_names(tail: str) -> list[tuple[str, int]]:
    """The words after "SURNAME, " that can be given names, each with where it ends in ``tail``:
    name words and initials, up to four, stopping at a credential, a degree or a suffix, and after
    the first one that ends in a comma or a period."""
    taken = []
    for token in re.finditer(r"\S+", tail):
        raw = token.group(0)
        bare = raw.rstrip(",.")
        if len(taken) == 4 or bare in _NAME_SUFFIXES or bare in _DEGREES:
            break
        if _CREDENTIAL.fullmatch(bare) or not (
            _NAME_TOKEN.fullmatch(bare) or _INITIAL_TOKEN.fullmatch(bare)
        ):
            break
        taken.append((raw, token.end()))
        if raw != bare:
            break
    return taken


def _proven_given_names(taken: list[tuple[str, int]], surname: list[str], known) -> int:
    """How many of ``taken`` are given names the record proves, 0 for none: the longest run it
    knows, never one that leaves an initial behind."""
    for k in range(len(taken), 0, -1):
        given = [raw.rstrip(",.") for raw, _ in taken[:k]]
        after = taken[k][0].rstrip(",.") if k < len(taken) else ""
        if _INITIAL_TOKEN.fullmatch(given[0]) or (after and _INITIAL_TOKEN.fullmatch(after)):
            continue
        if _name_key(given + surname) in known:
            return k
    return 0


def _turned_round(title: str, known: set[tuple[str, ...]]) -> str | None:
    """``title`` with a surname-first author the record proves written first name first, or None."""
    match = _SURNAME_OPENING.fullmatch(title)
    if not match:
        return None
    surname, tail = match.group(1).split(), match.group(2)
    if any(w in _NAME_SUFFIXES for w in surname):
        return None
    taken = _given_names(tail)
    k = _proven_given_names(taken, surname, known)
    if not k:
        return None
    given = [raw.rstrip(",.") for raw, _ in taken[:k]]
    last, end = taken[k - 1]
    punctuation, rest = last[len(last.rstrip(",.")) :], tail[end:]
    next_word = rest.split(maxsplit=1)[0].rstrip(",.") if rest.strip() else ""
    if not punctuation and next_word and _CREDENTIAL.fullmatch(next_word):
        punctuation = ","
    name = [f"{w}." if len(w) == 1 else w for w in given] + surname
    return " ".join(name) + punctuation + rest


def first_name_first_in_record(titles: list[str], locked: list[bool] | None = None) -> list[str]:
    """The record's titles with every surname-first author that another title proves written first
    name first - see the note above. ``locked`` titles are never rewritten but count as proof."""
    locked = locked or [False] * len(titles)
    known = {key for title in titles if (key := _named_first_name_first(title or "")) is not None}
    if not known:
        return list(titles)
    return [
        title if lock else (_turned_round(title or "", known) or title)
        for title, lock in zip(titles, locked, strict=True)
    ]


def consistent_titles(
    titles: list[str],
    categories: list,
    locked: list[bool] | None = None,
    formats: list | None = None,
) -> list[str]:
    """Every record-level title pass, in order: one spelling per provider, one spelling per facility
    of each provider, a listed system's abbreviation read as the system, and one name for a PR-2.

    ONE entry point for every caller - the Word letter, the linked PDF, a bundle and the Summaries
    tab - so the screen and the deliverable cannot name a provider, a place or a document two ways.
    The passes read bare header lines, so a caller holding stored titles strips their decoration
    first (`split_decoration`). ``locked`` marks reviewer-edited titles: never rewritten, and they
    win where a pass chooses between spellings.

    A deposition's title (category 9) takes no part in those: it names the person DEPOSED, not an
    author. The provider passes read "DEPOSITION OF JOHN DOE, VOLUME II" or "..., M.D." as an
    author whose first name is "DEPOSITION", so two deponents sharing a surname were one person to
    them, and one name was written over the other (`deposition_title`). Depositions get their own
    pass instead: the first volume of a deponent whose later volume is in the record
    (`first_volumes`).

    ``formats`` is each title's first page format (`title_formats.first_page_formats`), from a
    caller that has the record's page text: with it, the record's one-format therapy notes get one
    document type and one facility (`same_format_titles`)."""
    deposition = [str(c) in _DEPOSITION_CATEGORIES for c in categories]
    if any(deposition):
        lock = locked or [False] * len(titles)
        result = list(titles)
        for wanted in (False, True):
            picked = [i for i, is_deposition in enumerate(deposition) if is_deposition == wanted]
            mine = [titles[i] for i in picked]
            if wanted:
                done = first_volumes(mine, [lock[i] for i in picked])
            else:
                done = consistent_titles(
                    mine,
                    [categories[i] for i in picked],
                    [lock[i] for i in picked],
                    _picked(formats, picked),
                )
            for i, title in zip(picked, done, strict=True):
                result[i] = title
        return result
    titles = named_from_the_record(titles, locked)
    titles = first_name_first_in_record(titles, locked)
    titles = consistent_facilities(consistent_authors(titles, locked), locked)
    titles = consistent_report_types(consistent_systems(titles, locked), categories, locked)
    return same_format_titles(titles, categories, formats, locked)


def _picked(values: list | None, picked: list[int]) -> list | None:
    """``values`` at the indices ``picked``, in that order; None stays None."""
    return None if values is None else [values[i] for i in picked]


# One entry per visit. The reviewers, 2026-08-21: "mostly when one visit produces a work status
# report, a PR-2 and office notes on the same day - just one entry, usually PR-2 giving the header",
# and in the next round the limit: "The only time it should be combined is if it is the same doctor
# and same category ... (In the case of Work Status, we will count that as Category 1)". Adam Flake
# has read the leftover pairs as duplicates on two rounds of review (2026-09-24, twice): a work status
# slip beside its PR-2, and a PR-2 form beside the progress note of the same visit.
#
# Category 1 entries by the SAME author and credential (after `consistent_authors`, which only joins
# spellings that can be one person) on the SAME date become one entry: headed by a PR-2 when the
# visit has one, otherwise by the fullest entry; bodied by the fullest body, with every section of
# the others it does not already say appended - see `_merged_body`. Nothing is dropped unless the
# kept body holds the same text. Folded at EXPORT over the delivered entries: the rows are untouched, the review page still
# shows every document, and a reviewer can still separate them.
#
# Measured on the live box over the last 30 days before widening it past work status slips: 95
# such visits across 25 records, 125 entries folding away; reviewers had excluded 2 of them by hand.
#
# A PR-2's RFA JOINS ITS VISIT. Asked whether a PR-2's own Request for Authorization is its own
# entry, the reviewers answered (2026-10-16): "I try to put the Request for Authorizations with the
# PR-2 if they are the same date since usually the information from the RFA is also in the PR-2,
# so it can be redundant to have them both ... if we can combine them even if they aren't
# subsequent pages, that would be good as well." This narrows the 2026-08-21 "same category" limit
# for exactly this pair, an RFA being category 10. So a category 10 entry whose title names an RFA
# joins the same-date, same-author group - wherever it sits in the record, which is why it is done
# here over the delivered entries: merging rows can only join neighbours. It only JOINS a visit: an
# RFA with no category 1 entry by that author on that date stays its own entry, and so do orders
# and prescriptions, which were not in the answer (reviewers keep a PR-2 and its orders page apart
# 9 times in 10; category 10 on drafts made before 2026-11-05, filed 100 by the title rules since).
# The report's body leads; the RFA adds only what the report
# does not already say.
_RFA_TITLE = re.compile(r"\bREQUEST FOR AUTHORI[SZ]ATION\b|\bRFA\b", re.I)
# ONE ENTRY PER DATE OF LABORATORY RESULTS, from the same answer: "I think we can combine all the
# labs from the same date and have it come out as one summary." Every category 14 entry of one date,
# whoever wrote it, headed by the first in the record - see `_combined_lab_title` for its heading.
_LAB_CATEGORY = "14"
_COMBINED_LAB_TYPE = "LABORATORY REPORT"
_WORK_STATUS_TITLE = re.compile(r"\bWORK (?:ACTIVITY )?STATUS\b|\bRETURN[- ]TO[- ]WORK\b", re.I)
_PR2_TITLE = re.compile(r"\bPR-?2\b|\bPROGRESS REPORT\b", re.I)
# A THERAPY VISIT FOLDS TOO, AND A WORK STATUS JOINS ITS VISIT. The reviewers, 2026-10-28: "for
# visits you can always merge them if it's from the same doctor ... if there is an RFA (category 10)
# or a Work Status from the same doctor and the same date, you can also merge them with the
# PR-2/Visit ... Even if they aren't next to each other on the pdf ... Diagnostics are always
# separate." So an author's category 5 notes of one date (physical therapy, chiropractic,
# acupuncture) become one entry, like category 1 - in a group of their own: a category 1 and a
# category 5 entry by one author on one date are left apart, since nothing has measured how often
# that pair is one visit. A work status joins its visit's entry the way an RFA does, whatever
# category it was filed under (the 2026-08-21 answer already counted a work status as category 1),
# and only joins: with no visit document by its author that day it stays its own entry. A
# diagnostic study (category 3) never folds. Several visits written from one page (`split_visits`)
# carry different dates, so they never meet here.
_VISIT_KINDS = ("1", "5")
_DIAGNOSTIC_CATEGORY = "3"
# An operative report keeps its own entry on a one-entry-per-date record (`_date_heads`).
_OPERATIVE_CATEGORY = "8"
# A section starts at a LABEL - a bold span marked by its colon - never at bold content, so
# "**Work Status**: **Modified duty.**" stays one section.
_SECTION = re.compile(r"(?=\*\*[^*\n]{1,60}(?:\*\*:|:\*\*))")


def _is_pr2(title: str) -> bool:
    return bool(_PR2_TITLE.search(title)) and not _WORK_STATUS_TITLE.search(title)


def _visit_role(entry: dict, category: str, title_key: str):
    """How an entry takes part in a visit: ``"1"`` or ``"5"`` for a visit's own document of that
    category, ``"join"`` for one that joins a visit (a work status, whatever its category, or an
    RFA), ``None`` for one that never folds into a visit."""
    if category in (_DIAGNOSTIC_CATEGORY, _LAB_CATEGORY):
        return None
    title = entry.get(title_key) or ""
    if _WORK_STATUS_TITLE.search(title) or (category == "10" and _RFA_TITLE.search(title)):
        return "join"
    return category if category in _VISIT_KINDS else None


def _visit_key(entry: dict, title_key: str):
    """``(date, author, credential)`` for an entry whose title names its author and that is
    dated, else ``None``."""
    author = _author_parts(entry.get(title_key) or "")
    date = (entry.get("summaryDate") or "").strip()
    if not author or date in ("", "-"):
        return None
    return date, author[0], author[1][2]


def _normal(section: str) -> str:
    return re.sub(r"\s+", " ", section).strip(" .;:").casefold()


def _merged_body(bodies: list[str], leaders: list[int] | None = None) -> str:
    """The fullest body, with every section of the others it does not already carry appended.

    ``leaders`` are the positions in ``bodies`` the kept body may come from, all of them when
    omitted. A visit's report leads it and its RFA never does: the reviewers fold an RFA in BECAUSE
    the report already says what it says.

    A section is dropped only when the kept body already holds the SAME TEXT. A repeated label with
    different text is appended beside it, and so is text under no label at all: the first version
    compared labels only, so a slip's "Work Status: Off work" vanished next to a PR-2's "Work Status:
    Modified duty", and an unlabelled note contributed nothing (Adrian, #396). Two statements of one
    point in one entry are visible to the reviewer; a lost one is not."""
    candidates = range(len(bodies)) if leaders is None else leaders
    kept_at = max(candidates, key=lambda i: len(bodies[i]))
    kept = bodies[kept_at]
    have = {_normal(sec) for sec in _SECTION.split(kept) if sec.strip()}
    extra = []
    for body in (b for i, b in enumerate(bodies) if i != kept_at):
        for section in (sec.strip() for sec in _SECTION.split(body) if sec.strip()):
            if _normal(section) not in have:
                have.add(_normal(section))
                extra.append(section)
    return " ".join([kept, *extra]).strip()


def _visit_groups(entries: list[dict], categories: list[str], title_key: str) -> dict:
    """``{(date, author, credential, kind): (documents, joining)}``: each author's visit documents
    of one date and kind, and the entries that join them - category 1 first when the author has
    both kinds that day. Index lists in record order."""
    documents: dict[tuple, list[int]] = {}
    joining: list[tuple[int, tuple]] = []
    for i, (entry, category) in enumerate(zip(entries, categories, strict=True)):
        role = _visit_role(entry, category, title_key)
        key = _visit_key(entry, title_key) if role else None
        if key is None:
            continue
        if role == "join":
            joining.append((i, key))
        else:
            documents.setdefault((*key, role), []).append(i)
    groups = {key: (docs, []) for key, docs in documents.items()}
    for i, key in joining:
        home = next((k for kind in _VISIT_KINDS if (k := (*key, kind)) in groups), None)
        if home is not None:
            groups[home][1].append(i)
    return groups


def _visit_heads(
    entries: list[dict], categories: list[str], title_key: str
) -> dict[int, tuple[list[int], list[int]]]:
    """Each same-visit group of two or more, keyed by the index of the entry that heads it, as
    ``(members, documents)``: every entry folded into it, and the visit documents among them.

    A group needs a visit document - RFAs and work status entries alone are not a visit - and only
    a visit document heads it and leads its body: a category 1 visit's PR-2 when it has one,
    otherwise its longest body."""
    heads: dict[int, tuple[list[int], list[int]]] = {}
    for docs, joins in _visit_groups(entries, categories, title_key).values():
        members = sorted(docs + joins)
        if len(members) < 2:
            continue
        pr2 = [i for i in docs if categories[i] == "1" and _is_pr2(entries[i].get(title_key) or "")]
        head = pr2[0] if pr2 else max(docs, key=lambda i: len(entries[i].get("summaryText") or ""))
        heads[head] = (members, docs)
    return heads


def _lab_heads(entries: list[dict], categories: list[str]) -> dict[int, list[int]]:
    """Each date's laboratory results of two or more entries, keyed by the first of them."""
    groups: dict[str, list[int]] = {}
    for i, (entry, category) in enumerate(zip(entries, categories, strict=True)):
        date = (entry.get("summaryDate") or "").strip()
        if category == _LAB_CATEGORY and date not in ("", "-"):
            groups.setdefault(date, []).append(i)
    return {members[0]: members for members in groups.values() if len(members) > 1}


def _combined_lab_title(titles: list[str]) -> str:
    """The heading of one date's laboratory results made one entry.

    The first entry's heading when every entry's says the same (a page suffix aside). Otherwise its
    author and facility with ``LABORATORY REPORT`` for the document type: the panels' own names
    differ, so any one of them would misdescribe the rest, and ``LABORATORY REPORT`` is how the
    human-written reviews head a lab entry - 46 of their 55, measured 2026-10-16, with one lab entry
    per date on 52 of 53 dates. The first entry's page suffix, when the export prints one, stays."""
    cores = [_PAGES_SUFFIX.sub("", title).rstrip() for title in titles]
    if len(set(cores)) == 1:
        return titles[0]
    suffix = titles[0][len(cores[0]) :]
    prefix = ". ".join(title_elements(cores[0])[:-1])
    return (f"{prefix}. {_COMBINED_LAB_TYPE}" if prefix else _COMBINED_LAB_TYPE) + suffix


def _date_heads(
    entries: list[dict], categories: list[str], title_key: str
) -> dict[int, tuple[list[int], list[int]]]:
    """Each date's entries of two or more, but a diagnostic study's, an operative report's and a
    lab's, as `_visit_heads` shapes a group: keyed by the entry that heads it, ``(members,
    documents)``.

    The senior reviewer's answer of 2026-10-30, for a Kaiser or hospital record: "keep everything
    from one date as one entry ... summarized as a progress note ... The exception would be for
    diagnostics, which should be separated." And on 2026-11-04: "for discharge summaries, those can
    be merged together. I think the only things that should be its own entry would be Operative
    Reports (Category 8) and Diagnostics (Category 3)". Only on a record the reviewer marked
    (`Document.one_entry_per_date`); the rows' own merge (`services/date_entries.py`) joins the
    neighbours, and this joins the same-date entries a printout scattered through the record. A
    progress note heads its date and leads the body when the date has one - one that is not a work
    status, when there is such a note: a work status filed as a progress note is still the form, and
    the row merge keeps one that opens a date as its own entry (`date_entries`); otherwise the first
    entry. Dates are read the export's way (`reporting.parsed_date`), so "10/01/2025" and
    "10-01-2025" are one day."""
    groups: dict = {}
    for i, (entry, category) in enumerate(zip(entries, categories, strict=True)):
        date = parsed_date(entry)
        if category in (_DIAGNOSTIC_CATEGORY, _OPERATIVE_CATEGORY, _LAB_CATEGORY) or date is None:
            continue
        groups.setdefault(date, []).append(i)
    heads: dict[int, tuple[list[int], list[int]]] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        notes = [i for i in members if categories[i] == "1"]
        reports = [i for i in notes if _visit_role(entries[i], categories[i], title_key) != "join"]
        documents = reports or notes or members
        heads[documents[0]] = (members, documents)
    return heads


def fold_record_entries(
    entries: list[dict], categories: list[str], title_key: str, *, by_date: bool = False
) -> list[dict]:
    """``entries`` with each visit made one entry - an author's category 1 documents of one date
    with their RFA and work status, or their category 5 notes of one date - and each date's
    laboratory results made one - see above. The groupings never share an entry: a visit never takes
    a lab (category 14) or a diagnostic study (category 3).

    ``by_date`` is the record's one-entry-per-date choice: every entry of a date, but a diagnostic
    study, an operative report and a lab result, folds into one (`_date_heads`) in place of the
    visit fold. Labs still fold by date among themselves.

    A folded entry keeps ``reviewedBefore`` (the patient's earlier record already covered it,
    `services/previous_reviews.py`) only when EVERY entry folded into it has it: an editor may skip
    a highlighted entry, and one new piece makes the whole entry new."""
    labs = _lab_heads(entries, categories)
    visits = (
        _date_heads(entries, categories, title_key)
        if by_date
        else _visit_heads(entries, categories, title_key)
    )
    heads = {**{head: members for head, (members, _) in visits.items()}, **labs}
    folded = {i for members in heads.values() for i in members} - set(heads)
    return [
        _folded_entry(entries, i, heads[i], visits, i in labs, title_key) if i in heads else entry
        for i, entry in enumerate(entries)
        if i not in folded
    ]


def _folded_entry(
    entries: list[dict], head: int, members: list[int], visits: dict, lab: bool, title_key: str
) -> dict:
    """The entry ``members`` fold into, at ``head``: their bodies merged with the visit's documents
    leading, a lab's combined title, and `reviewedBefore` only when every member has it."""
    bodies = [entries[j].get("summaryText") or "" for j in members]
    documents = visits[head][1] if head in visits else members
    leaders = [n for n, j in enumerate(members) if j in documents]
    entry = {**entries[head], "summaryText": _merged_body(bodies, leaders)}
    if lab:
        entry[title_key] = _combined_lab_title([entries[j].get(title_key) or "" for j in members])
    if not all(entries[j].get("reviewedBefore") for j in members):
        entry.pop("reviewedBefore", None)
    return entry


def presentable_title(title: str, *, reviewer_edited: bool = False, category=None) -> str:
    """``title`` with every internal review marker removed, ready for a delivered document.

    The author's name order and a health system's site are tidied too (`tidy_title`), and so is
    what holds for the summary's ``category`` alone (`category_title`), so a summary stored before
    those rules is delivered tidy without a re-run - EXCEPT a title a reviewer typed
    (``reviewer_edited``), which keeps their wording; only the address rule, older than this
    parameter, still applies to it.

    Lives next to `_row_tags`, which APPLIES those markers, because the two have to agree and they
    did not: `_row_tags`' own docstring says "the export strips both either way", and that was true
    of the review export and false of the bundle export. `services/bundles.py` built its entries
    straight from `summarize_row`'s decorated `summaryTitle`, so a bundle-summarize download shipped
    `[ManualCheck] `, ` [Diagnostic Study]` and ` (Pages X-Y)` into the Word document a client reads.
    `[ManualCheck]` carries the furthest: the flag it keys on is set on most rows.

    None of the three appears in any of the eight human-written deliverables this output is measured
    against - and note the tag is BRACKETED for a reason, since the bare words "Diagnostic Study"
    do occur in their prose.

    The page suffix is stripped rather than kept because a reviewer editing a row's boundary leaves
    the stored one stale. A caller that wants it re-applies it from the row's CURRENT range.
    """
    # A local rather than reassigning the parameter: the version this replaced worked on a local
    # derived from `summary.effective_title()`, so lifting it into a function turned those writes into
    # parameter reassignment - a code smell in its own right, and one that reads as if the caller's
    # value were being mutated.
    presentable = _MANUAL_CHECK_PREFIX.sub("", (title or "").strip())
    presentable = _PAGES_SUFFIX.sub("", presentable).rstrip()
    presentable = _DIAGNOSTIC_TAG.sub(" ", presentable).strip()
    if reviewer_edited:
        return without_address(presentable)
    return category_title(tidy_title(presentable), category)


# A reviewer marks a document they cannot read - handwritten, illegible, incomplete - with this
# category, so the review records that it was there instead of the document being dropped. Its
# summary is this one line and nothing else. Built here rather than asked of a model: a model told
# to summarize pages nobody can read is exactly the shape that invents content.
ILLEGIBLE_CATEGORY = "18"
ILLEGIBLE_SUMMARY = "Document was illegible."


def _illegible_output(row) -> dict:
    """The output_dict for a row a reviewer marked illegible (category 18). No model call at all.

    Same header rule as ``_unreadable_output``: the row's own title and date, degrading to the
    page range when there is no title, because nothing here re-reads the pages. Every model field
    is None, as there, but ``noticeOnly`` is FALSE: the worker reports a notice-only row as a
    sub-document that could not be summarized and ends the job needs_attention, and this row is
    the reviewer's own decision, not a failure. ``unreadablePages`` stays empty for the same
    reason - that is the recognizer's fact, and setting it would make ``_is_retryable_notice``
    re-run the row every time.
    """
    manual_tag, diag_tag = _row_tags(row)
    page_label = f"Pages {row['start']}-{row['end']}"
    title = str(row.get("title") or "").strip()
    if not title or title == "-":
        decorated = f"{manual_tag}{page_label}{diag_tag}"
    else:
        decorated = f"{manual_tag}{title}{diag_tag} ({page_label})"
    return {
        "summaryDate": row["date"],
        "summaryTitle": decorated,
        "manualCheck": manual_tag,
        "truncated": False,
        "summaryText": ILLEGIBLE_SUMMARY,
        "verified": False,
        "verifiedText": None,
        "verifiedTitle": None,
        "verifyIssues": None,
        "sourceText": None,
        "model": None,
        "bodyFallbackFrom": None,
        "titleModel": None,
        "auditModel": None,
        "backend": None,
        "promptFingerprint": None,
        "auditFingerprint": None,
        "unreadablePages": [],
        "embeddedReviewPages": [],
        "noticeOnly": False,
    }


def _unreadable_output(row, unreadable_pages) -> dict:
    """The output_dict for a row whose pages could not be READ at all.

    Returned instead of raising ``EmptyExtractionError`` so the row is DELIVERED carrying a notice
    rather than vanishing from the report with nothing said. Its caller writes a real Summary from
    this, which is what puts the notice in the row's own entry in both export paths.

    Every model-written field is None/False, and that is the point: no model saw this row, so
    ``model=None`` beside ``unreadablePages`` is what tells a notice row apart from one that WAS
    summarized off its readable pages. No `sourceText` either - there is none, and storing "" would
    record an empty extraction as a successful one.

    The header keeps the ROW's own title and date. Segmentation read those from a whole window of
    pages, so they commonly survive a page the recognizer could not read; where they did not, the
    row's "-" sentinel carries through and the entry is identified by the page range its title
    already carries, rather than by a blank field.

    No DOI prefix, unlike every summarized row: the prefix qualifies summary content, and there is
    none here. `_export_title_and_text` re-adds a DOI only when the stored body already carries one,
    so this stays out of the deliverable rather than appearing as a bare "**DOI**:".
    """
    manual_tag, diag_tag = _row_tags(row)
    pages = sorted({int(p) for p in unreadable_pages})
    page_label = f"Pages {row['start']}-{row['end']}"
    title = str(row.get("title") or "").strip()
    if not title or title == "-":
        # Degrade to the page range rather than to the bare "-" sentinel. It has to go in the title
        # PROPER, not the usual "(Pages X-Y)" suffix, because `_export_title_and_text` strips that
        # suffix from every entry - so a notice row with no header would otherwise reach the
        # deliverable identified by nothing at all.
        decorated = f"{manual_tag}{page_label}{diag_tag}"
    else:
        decorated = f"{manual_tag}{title}{diag_tag} ({page_label})"
    return {
        "summaryDate": row["date"],
        "summaryTitle": decorated,
        "manualCheck": manual_tag,
        "truncated": False,
        "summaryText": unreadable_notice(pages),
        "verified": False,
        "verifiedText": None,
        "verifiedTitle": None,
        "verifyIssues": None,
        "sourceText": None,
        "model": None,
        "bodyFallbackFrom": None,
        "titleModel": None,
        "auditModel": None,
        # Nothing ran, so no backend answered. NULL here means the same as NULL in the model fields
        # beside it - not "Gemini by default".
        "backend": None,
        "promptFingerprint": None,
        "auditFingerprint": None,
        "unreadablePages": pages,
        # Always empty on a notice-only row. Nothing was summarized, so there is no body for an
        # embedded-review tag to qualify - appending "not summarized here" beneath "there was no text
        # to summarize" would say the same thing twice about different pages.
        "embeddedReviewPages": [],
        # The body IS the notice. Distinct from a partial row (which also carries pages here) because
        # the caller treats only this case as a row that could not be summarized.
        "noticeOnly": True,
    }


def _resolved_models(model, title_model, audit_model) -> tuple[str, str, str]:
    """Fill in whichever of the three summarize models the caller omitted, from config.

    The worker passes the values persisted on the Job, so a resumed job cannot switch models
    mid-document; only a standalone caller reaches these defaults.
    """
    settings = get_settings()
    return (
        model or settings.model_for("body"),
        title_model or settings.model_for("title"),
        audit_model or settings.model_for("audit"),
    )


def _row_models(row, model, title_model, audit_model) -> tuple[str, str, str]:
    """`_resolved_models`, then VLLM_SUMMARY_CATEGORY_MODELS for this row's category.

    A category the summary adapter never trained on (a deposition, the catch-all) is written by the
    model named there - body and title alike, the audit unchanged. Per ROW, so the output's model
    fields name what really answered while the job records the adapter.
    """
    model, title_model, audit_model = _resolved_models(model, title_model, audit_model)
    category_model = get_settings().summary_model_for_category(row.get("category"))
    if category_model:
        return category_model, category_model, audit_model
    return model, title_model, audit_model


def _build_system_message(row, prompt, standalone_studies):
    """The system message for one row and its prompt fingerprint.

    Returns ``(system_msg, prompt_fingerprint)``. A deposition's page-number block is NOT added here:
    what its markers mean is only known once the transcript has been read (`_row_source_text`), so
    `summarize_row` appends `_deposition_pages_block` after that. This used to discover the printed
    page numbers itself, before any page was read, which is what left no room for a transcript
    printed four pages to a sheet.
    """
    # Prepend the shared rules that can bind on THIS category (applies to DB-resolved and fallback
    # prompts alike, and to any future category - build_preamble defaults an unknown id to everything).
    preamble = build_preamble(row["category"], get_settings().summary_form_marks)
    system_msg = preamble + prompt
    # Fingerprint the PROMPT TEXT only, and do it HERE - before the per-row blocks below are appended.
    # Those carry row and document DATA, so hashing them would give two rows on an identical prompt
    # different fingerprints and make the cohort query this exists to enable useless.
    prompt_fingerprint = summary_prompt_fingerprint(preamble, prompt)
    # E-08: append the record's other diagnostic studies AFTER the category rules, so the list reads
    # as a qualification of the rule that just told the model to take studies out of the embedded
    # review. Appended to the SYSTEM message, not the user content, so the payload ordering
    # (images -> OCR text -> instruction) is untouched.
    if standalone_studies and str(row["category"]) in _EMBEDDED_REVIEW_CATEGORIES:
        system_msg += _standalone_studies_block(standalone_studies)
    # Tell a treating report which encounter it is, so a recap of the previous visit can be told
    # apart from this visit's own findings by date rather than by guesswork.
    if str(row["category"]) in _CURRENT_VISIT_CATEGORIES:
        system_msg += _document_date_block(row.get("date"))
    return system_msg, prompt_fingerprint


@dataclass(frozen=True)
class _RowSource:
    """A row's OCR text, the pages it could not read, and what a deposition's markers mean."""

    text: str
    # RECORD pages the recognizer failed on: what `unreadablePages` reports, and what the reviewer's
    # row tooling matches against.
    unreadable_pages: list
    # The same failures in the numbering the summary BODY cites, for the trailing notice.
    notice_pages: list
    # A deposition's marker numbers are the transcript's own printed ones: either an offset was read
    # (one transcript page per scanned page), or the transcript is printed condensed and every page
    # was labelled with the number printed on it.
    page_offset: int | None = None
    condensed: bool = False
    # The volume a deposition's cover states (`cover_volume`), read from the transcript's first two
    # pages BEFORE its text is cut to the testimony - the cover is not testimony.
    volume: str | None = None
    # The RECORD pages a deposition's summary is written from, when its text was cut to its
    # testimony (`testimony.testimony_span`): its page images are taken from them too. None for
    # every other row, and for a deposition whose span is not known in record pages.
    first_page: int | None = None
    last_page: int | None = None


def _row_source_text(pdf_path, row, deposition) -> _RowSource:
    """The row's OCR text, which of its pages the recognizer FAILED on, and its page numbering.

    Reuse the duplicate check's OCR when it exists: it ran the SAME extraction over the SAME pages
    and persisted it per row, so a second full pass is pure waste - on a 1500-page record that is
    ~45 minutes of OCR done twice. Blank text is not reused, so a page whose OCR failed the first
    time is retried here rather than being permanently condemned to EmptyExtractionError.

    STOPS at the extraction. What an empty result MEANS is the caller's decision, and both answers
    leave summarize_row entirely - a notice-only dict, or EmptyExtractionError that two callers catch
    by type - so neither can live behind a helper call.
    """
    if deposition:
        return _deposition_source_text(pdf_path, row)
    text = (row.get("source_text") or "").strip()
    # Which of this row's pages the recognizer FAILED on, as opposed to read cleanly and found empty.
    # Seeded from the row when the caller knows (it can read `page_texts.extract_ok`, which this
    # DB-free module cannot), then OVERRIDDEN by a fresh extraction below - what just happened is
    # authoritative over what a previous stage recorded, because an errored page is often a transient
    # timeout that a later attempt reads fine, and announcing a page as unintelligible when this run
    # read it is worse than saying nothing.
    unreadable_pages = sorted({int(p) for p in (row.get("unreadable_pages") or [])})
    if not text:
        # The REPORTING extractor, so a row that produced no text can say WHY. The plain variant
        # collapses a failed page and a legitimately blank one into the same silent skip, and that is
        # exactly the distinction the notice below turns on. It also retries an errored page once on
        # the way through, so a transient Tesseract timeout gets another chance before it is
        # announced to a client.
        text, report = extract_pages_with_report(
            pdf_path, _row_pages(row), mark_pages=False, page_label_offset=0
        )
        unreadable_pages = sorted(report["errored"])
    return _RowSource(text, unreadable_pages, unreadable_pages)


def _with_cover_volume(row, source: _RowSource, deposition: bool):
    """A deposition's row with the volume its cover states (`_RowSource.volume`), which travels with
    it from here to the generated title and to the audit's corrected one (`_row_title`). A copy:
    the caller's row is not written to. Any other row as it came."""
    return {**row, "cover_volume": source.volume} if deposition else row


def _row_pages(row) -> list:
    return list(range(int(row["start"]), int(row["end"]) + 1))


def _image_pages(source: _RowSource, row) -> tuple[int, int]:
    """The record pages a row's body images are taken from: a deposition's testimony when its text
    was cut to it (`_deposition_source_text`), else the row's own."""
    return source.first_page or int(row["start"]), source.last_page or int(row["end"])


def _source_block(source: _RowSource, deposition: bool) -> str:
    """The system-message block that depends on what the read found: a deposition's page numbers.

    Added after the read, because only the read knows what the markers mean - see
    `_deposition_source_text`. "" for every other category.
    """
    if not deposition:
        return ""
    return _deposition_pages_block(source.page_offset, condensed=source.condensed)


def _deposition_source_text(pdf_path, row) -> _RowSource:
    """A deposition's text with a ``Page N:`` marker per transcript page, and what the numbers mean.

    Depositions are summarized in groups of consecutive transcript pages, so this category needs to
    SEE where each page ends. The stored text cannot be reused for them: page boundaries cannot be
    retrofitted onto text that was already concatenated without them, so a marked re-extraction is
    the only way. Confined to category 9 - markers in every category's input would push page numbers
    into ordinary summaries and pollute the duplicate check's similarity scoring.

    The markers carry the TRANSCRIPT's own printed page numbers whenever those can be established,
    two ways:

    * A transcript printed CONDENSED, four pages to a scanned sheet (`ocr.has_condensed_sheets`), is
      read a quarter at a time and each page labelled with the number printed on it
      (`ocr.extract_condensed_transcript`). It skips the printed-number read: that read expects one
      number per scanned page, and on a condensed sheet it finds four. Reviewer report 2026-10-08:
      such a deposition was never summarized at all, because that read's reply was cut off on every
      attempt.
    * Any other transcript has its offset discovered once (`transcript_page_offset`) and the record
      page markers shifted by it.

    When neither establishes the numbers the markers fall back to record pages and the prompt is told
    not to cite them at all: a citation that looks like a transcript page but is not one sends a
    reviewer to the wrong page, which is worse than giving them no page at all.
    """
    pages = _row_pages(row)
    if has_condensed_sheets(pdf_path, row["start"], row["end"]):
        text, report, numbers = extract_condensed_transcript(pdf_path, pages)
        unreadable_pages = sorted(report["errored"])
        cited = numbers.unreadable if numbers.unreadable is not None else unreadable_pages
        # Four transcript pages to a sheet: the testimony is cut in transcript pages, which are not
        # record pages, so the images and the notices stay the row's.
        volume = cover_volume(text)
        span = testimony_span(text)
        text = span.text if span else text
        return _RowSource(text, unreadable_pages, cited, condensed=numbers.condensed, volume=volume)
    page_offset = transcript_page_offset(pdf_path, row["start"], row["end"])
    text, report = extract_pages_with_report(
        pdf_path, pages, mark_pages=True, page_label_offset=page_offset or 0
    )
    unreadable_pages = sorted(report["errored"])
    volume = cover_volume(text)
    span = testimony_span(text)
    if span is None:
        return _RowSource(
            text,
            unreadable_pages,
            notice_pages(unreadable_pages, page_offset),
            page_offset,
            volume=volume,
        )
    # A marker's number is the record page shifted by the offset; a page cut away before or after
    # the testimony (a cover, a certificate) is no longer part of the summary, nor is its notice.
    offset = page_offset or 0
    first = span.first - offset if span.first is not None else int(row["start"])
    last = span.last - offset if span.last is not None else int(row["end"])
    kept = [page for page in unreadable_pages if first <= page <= last]
    return _RowSource(
        span.text,
        unreadable_pages,
        notice_pages(kept, page_offset),
        page_offset,
        first_page=first,
        last_page=last,
        volume=volume,
    )


def _doi_lead(injury_date) -> str:
    """The house DOI prefix with EXACTLY one trailing space, or "" when the document states none.

    House grammar (see summary_doi): "**DOI**: <value>." - colon-space, period terminator. Stored
    summaries written before 2026-07-29 carry the old "**DOI**:<value>," form and stay readable;
    summary_doi.doi_prefix parses both.

    THE TRAILING SPACE BELONGS TO THE PREFIX, not to the interpolation. Both bodies used to be built
    as f"{doi_final} {body}", so a row whose document states no injury date stored a body beginning
    with a space. Nothing downstream strips it: effective_text() returns it verbatim,
    _export_title_and_text only prepends, and the Word renderer writes the title, then ". ", then the
    body unmodified. Those entries shipped with TWO spaces after the title while their DOI-carrying
    neighbours shipped with one - and the linked PDF showed one either way, because HTML collapses
    whitespace. That is #115 (a double space in the letter) and #158 (the two renderers disagreeing)
    arriving together, one row at a time.

    `scripts/backfill_doi.py` bakes it in permanently: apply_doi_prefix(" Body.", "09/25/23")
    returns "**DOI**: 09/25/23.  Body."
    """
    if injury_date in ("", "-"):
        return ""
    return f"**DOI**: {injury_date}. "


def _trailing_notices(verified_text, notice_pages_cited, embedded_review_pages):
    """The sentences appended AFTER the audit, and the verified body carrying them.

    ``notice_pages_cited`` are the unreadable pages already in the numbering the body cites
    (`_RowSource.notice_pages`): record pages for most rows, the transcript's own numbers for a
    deposition whose numbers are known.

    Returns ``(partial_notice, verified_text)``. ``verified_text`` MUST be returned and rebound by the
    caller: it is a str, so appending to it in here could never reach them.

    Appended after the verify pass deliberately. The audit checks the body against the SOURCE TEXT,
    and these sentences are by definition not in that source - letting the audit see them invites it
    to "correct" an unsupported claim, or to count one as a faithfulness issue and flag the row. They
    are applied to the verified body too, so the notice survives whichever body effective_text()
    delivers, and after sentence_case_caps_runs so that transform never rewrites them.

    THE ORDER IS A DECISION. A row can be both partly unreadable and followed by an excluded review;
    when it is, the reader is told what this summary does not cover before being told what sits next
    to it, which is decreasing relevance to the body above. The two appends are collapsed into one,
    which is exact - appending an empty string is a no-op - but it is the same order.
    """
    partial_notice = ""
    if notice_pages_cited:
        # Cited in the SAME numbering as the body above it - see `notice_pages`. For a deposition the
        # body cites transcript pages, so a record-page notice put two different numbering systems in
        # one summary with nothing marking the change.
        partial_notice = " " + partial_unreadable_notice(notice_pages_cited)
    if embedded_review_pages:
        partial_notice += " " + embedded_review_notice(embedded_review_pages)
    if verified_text is not None:
        verified_text += partial_notice
    return partial_notice, verified_text


_PAGE_MARKER = re.compile(r"^Page (\d+):", re.MULTILINE)
_CITED_THROUGH = re.compile(
    r"^\s*On pages?\s+\d+\s*(?:to|and|-)\s*(\d+)", re.IGNORECASE | re.MULTILINE
)


def _log_incomplete_deposition(summary, text, row) -> None:
    """WARNING when a deposition body's citations stop well short of the pages it was handed.

    LOGS ONLY. It changes no output, and that restraint is deliberate: a body can stop early for
    two different reasons and only one of them is visible from here. Hitting the token cap is
    reported by the provider as `truncated`, and `_retry_if_truncated` acts on it. A model that
    simply emits an end-of-reply after four paragraphs of seventy reports `finish_reason=stop` -
    it looks, to every layer above, exactly like a finished summary - and nothing anywhere records
    that the transcript was abandoned.

    The two are indistinguishable on the delivered row, which is why a reviewer reporting "cut off
    partway through" could not be attributed to either. This is the instrument that separates them:
    a row carrying this line and NOT the truncation warning above is the second case.

    The comparison needs no inference. `extract_pages_with_report(mark_pages=True)` prefixes every
    page with ``Page <n>:`` using the SAME offset the prompt tells the model to cite back, so the
    last marker in the source and the last ``On pages N to M`` in the body are in one numbering by
    construction. Half is a deliberately loose floor - a deposition legitimately spends its closing
    pages on exhibits and signatures, so the intent is to catch the six-fold shortfall, not to
    police the last page.
    """
    markers = _PAGE_MARKER.findall(text or "")
    cited = _CITED_THROUGH.findall(summary or "")
    if not markers or not cited:
        return
    last_given, last_cited = int(markers[-1]), max(int(c) for c in cited)
    if last_cited >= last_given / 2:
        return
    logger.warning(
        "deposition body on pages %s-%s cites through page %d of %d and stops "
        "(%d group(s) for %d page(s)); the summary covers part of the transcript",
        row["start"],
        row["end"],
        last_cited,
        last_given,
        len(cited),
        len(markers),
    )


def _truncation_model(settings, model):
    """The model a cut-off body is re-asked on: VLLM_SUMMARY_TRUNCATION_MODEL when summarize runs on
    vLLM and it is set, else the model that was cut off. See config.vllm_summary_truncation_model -
    a summary adapter that loops only loops for longer at a wider cap; the base model does not."""
    name = settings.vllm_summary_truncation_model.strip()
    if name and settings.backend_for("summarize") == "vllm":
        return name
    return model


def _retry_if_truncated(model, system_msg, body_contents, row, summary, truncated):
    """Re-ask ONCE at a wider cap when the body was cut off. Returns ``(summary, truncated, model)``,
    the last naming the model that wrote the returned summary.

    On vLLM the re-ask can go to another model (`_truncation_model`): a summary adapter's cut-off
    body is a loop, not a long summary, so the base model answers it instead.

    A reply that hits the token cap is a HALF SUMMARY that reads like a whole one - it stops
    mid-clause and nothing downstream says so. `summaries` has no column for it, and the only
    surface is `manual_check`, which `tasks.py` also sets from the row's own flag and from a
    fallback-model answer and which carries on 79% of rows, so it cannot single this out. The cap's
    own comment records the same failure at 2048 ("cut long category-1 narratives off mid-sentence
    and the partial reply was stored as if it were finished"); raising it to 8192 moved the
    threshold rather than removing it, and category 9 sits the wrong side of the new one.

    THE RETRY IS THE WHOLE FIX, not a bigger cap - see `summary_truncation_retry_multiplier` for
    why, and for the measurement that says a truncated AUDIT wants the opposite treatment.

    Preference order when both replies exist: one that FINISHED beats one that did not, and between
    two truncated replies the longer covers more of the transcript. The first attempt is truncated
    by construction here, so a complete retry always wins.

    A raising retry is swallowed deliberately. We already hold a usable, if partial, summary; losing
    it to an exception raised while trying to improve it would turn a degraded row into a failed
    job, which is strictly worse for the reviewer.
    """
    settings = get_settings()
    multiplier = settings.summary_truncation_retry_multiplier
    if not truncated or multiplier <= 1:
        return summary, truncated, model
    wider = int(settings.summary_max_output_tokens * multiplier)
    retry_model = _truncation_model(settings, model)
    logger.warning(
        "summary body hit the %d-token cap on pages %s-%s (%d chars); re-asking %s at %d",
        settings.summary_max_output_tokens,
        row["start"],
        row["end"],
        len(summary or ""),
        retry_model,
        wider,
    )
    try:
        retried, still_truncated = _generate(
            retry_model,
            system_msg,
            body_contents,
            temperature=settings.summary_temperature,
            max_output_tokens=wider,
        )
    except Exception:  # noqa: BLE001 - a partial body beats losing the row; see the docstring
        logger.warning(
            "the wider re-ask failed on pages %s-%s; keeping the truncated body",
            row["start"],
            row["end"],
        )
        return summary, truncated, model
    # AN EMPTY REPLY IS NEVER AN IMPROVEMENT, and this is checked BEFORE the preference below.
    # Without it `not still_truncated` accepts a reply that is empty and merely reports itself
    # finished, so the usable partial body is discarded and nothing ships - a worse outcome than
    # the truncation this function exists to fix.
    #
    # Reachable rather than theoretical: both providers normalise a missing reply to "" and never
    # None (`gemini.py` and `openai.py` both `(response.text or "").strip()`), and neither sets
    # `truncated` unless the finish reason says so. A safety block, or a model that simply stops,
    # lands exactly here. The asymmetry is the tell that it was an oversight: empty-AND-truncated
    # was already safe, because `len("") > len(partial)` is False.
    if not (retried or "").strip():
        logger.warning(
            "the wider re-ask came back empty on pages %s-%s; keeping the truncated body",
            row["start"],
            row["end"],
        )
        return summary, truncated, model
    if not still_truncated or len(retried) > len(summary or ""):
        logger.warning(
            "the wider re-ask returned %d chars on pages %s-%s (truncated=%s); keeping it",
            len(retried or ""),
            row["start"],
            row["end"],
            still_truncated,
        )
        return retried, still_truncated, retry_model
    return summary, truncated, model


def _generate_body(model, system_msg, body_contents, row):
    """The summary body, with the 429 fallback. Returns (summary, truncated, model, fallback_from).

    The body model can be unavailable rather than slow: on 2026-08-13 Vertex refused 2.5-pro for this
    project outright and every summarize job failed. `generate_with_retry` already rides out transient
    429s; this catches the case where its whole budget is spent and the 429 is still coming, and
    answers the row with a lesser model instead of losing it.

    Three properties this deliberately has:

      FALLBACK, NOT RACE. Only after retries are exhausted. Firing both and taking the first would
      double the load on a pool that is already refusing us.

      LOUD. Logged at WARNING with both models named. A silent downgrade would reproduce the exact
      problem this pipeline keeps hitting - output nobody can attribute to a model.

      TWO WAYS IN, not one. The obvious path is Dynamic Shared Quota: transient 429s that
      generate_with_retry rides out until its budget is spent. The second is a spent per-day /
      free-tier allowance, which that seam re-raises IMMEDIATELY without retrying - and it still
      carries `code == 429`, so it lands here too. That is the behaviour we want (a different model
      has a different allowance) but it is worth naming, because reading this without it suggests DSQ
      is the only path in. `errors.is_daily_quota` distinguishes the two if that ever matters.

      RECORDED PER ROW. `model` is reassigned and RETURNED, so the caller's provenance - and
      therefore `summaries.model` - names the model that ACTUALLY answered, not the one the job
      intended. Job-level provenance cannot express this: models.py resolves the three models once at
      job creation, on purpose, so a resumed job cannot switch mid-flight. The row is the only place
      this fact fits, and `_build_summary` already writes it there. A helper that failed to hand the
      rebound name back would make a fallen-back row claim the model that refused it.

    `get_settings()`, never a fresh `Settings()`: the fallback tests drive this through setenv plus
    `get_settings.cache_clear()`, and a fresh construct would not obviously fail.
    """
    settings = get_settings()
    fallback_model = settings.summary_body_fallback_model
    try:
        summary, truncated = _generate(
            model,
            system_msg,
            body_contents,
            temperature=settings.summary_temperature,
            max_output_tokens=settings.summary_max_output_tokens,
        )
    except Exception as exc:
        if not (fallback_model and fallback_model != model and is_rate_limited(exc)):
            raise
        logger.warning(
            "body model %s exhausted its retries on 429 for pages %s-%s; falling back to %s",
            model,
            row["start"],
            row["end"],
            fallback_model,
        )
        summary, truncated = _generate(
            fallback_model,
            system_msg,
            body_contents,
            temperature=settings.summary_temperature,
            max_output_tokens=settings.summary_max_output_tokens,
        )
        body_fallback_from, model = model, fallback_model
    else:
        body_fallback_from = None
    # AFTER the fallback, and against whichever model answered: a row that fell back to the lesser
    # model can be truncated too, and re-asking the model that just refused us would be the race
    # the fallback exists to avoid.
    summary, truncated, model = _retry_if_truncated(
        model, system_msg, body_contents, row, summary, truncated
    )
    return summary, truncated, model, body_fallback_from


# A document too long for one request is read in consecutive parts, then summarized from the parts.
# Measured 2026-10-23: two whole hospital stays of 149 and 253 pages (~280k and ~1.06M OCR characters)
# overflowed our model's 131,072-token window, and those rows failed outright. Gemini's window is far
# larger, so in practice only the vLLM path reaches this; it is provider-neutral in case that changes.
_PART_INSTRUCTION = (
    "The text above is part {i} of {n} of ONE document that is too long to read at once. Summarize "
    "only what THIS part contains, following the rules above. A later step combines the parts, so do "
    "not write an introduction or say that this is a part."
)
_PARTS_HEADER = "SUMMARIES OF THE CONSECUTIVE PARTS OF ONE DOCUMENT, IN ORDER:\n\n"
_MERGE_INSTRUCTION = (
    "The text above holds the summaries of the {n} consecutive parts of ONE document, in order. Write "
    "the single summary of the whole document, following the rules above. Use only facts the part "
    "summaries state - add none - and state a fact the parts repeat only once."
)
# Share of the context window a part may fill: the system message, the instruction and the reply all
# need room, and the token count per character is an estimate.
_PART_SHARE = 0.6
# Tokens per OCR character when the server did not say how long the prompt was. Measured 2026-10-23
# on the overflowing hospital stay: 122,881 prompt tokens for ~280k characters plus 15 page images,
# i.e. under 0.45 per character of text. 0.5 errs on the side of more, smaller parts.
_TOKENS_PER_CHAR = 0.5
_FALLBACK_CONTEXT = 131_072


def _text_parts(text, too_long) -> list:
    """``text`` cut at line breaks into pieces that each fit the window ``too_long`` reported."""
    limit = too_long.limit or _FALLBACK_CONTEXT
    per_char = _TOKENS_PER_CHAR
    if too_long.input_tokens and text:
        # The refused prompt's own size, spread over its text. It also counted the system message and
        # any page images, so this OVER-states a character's cost - which only makes the parts smaller.
        per_char = max(per_char, too_long.input_tokens / len(text))
    max_chars = max(1_000, int(limit * _PART_SHARE / per_char))
    pieces, start = [], 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            cut = text.rfind("\n", start + max_chars // 2, end)
            end = cut + 1 if cut > start else end
        pieces.append(text[start:end])
        start = end
    return pieces


def _body_or_parts(model, system_msg, body_contents, row, text):
    """The summary body, read in parts when the document is too long for one request.

    Returns ``(summary, truncated, model, fallback_from, parts)``; ``parts`` is 0 when the body was
    written in one call, as it is for every document that fits. Only a ``ContextTooLongError`` takes
    the parts path. Each part is OCR text alone - the page images of a 250-page stay could not fit
    either - and the parts' summaries are then summarized once more under the same house rules, so
    the delivered body reads like any other.
    """
    try:
        return (*_generate_body(model, system_msg, body_contents, row), 0)
    except ContextTooLongError as too_long:
        pieces = _text_parts(text, too_long)
        prompt_tokens = too_long.input_tokens
    n = len(pieces)
    logger.warning(
        "pages %s-%s are too long for one request (%s tokens); summarizing them in %s parts",
        row["start"],
        row["end"],
        prompt_tokens,
        n,
    )
    partials, truncated, fallback_from = [], False, None
    for i, piece in enumerate(pieces, start=1):
        contents = [
            TextPart(_OCR_TEXT_HEADER + piece),
            TextPart(_PART_INSTRUCTION.format(i=i, n=n)),
        ]
        part, cut, model, fell_back = _generate_body(model, system_msg, contents, row)
        partials.append(f"PART {i}:\n{part.strip()}")
        truncated, fallback_from = truncated or cut, fallback_from or fell_back
    contents = [
        TextPart(_PARTS_HEADER + "\n\n".join(partials)),
        TextPart(_MERGE_INSTRUCTION.format(n=n)),
    ]
    summary, cut, model, fell_back = _generate_body(model, system_msg, contents, row)
    return summary, truncated or cut, model, fallback_from or fell_back, n


def _audit_fits(verify, parts) -> bool:
    """Whether to audit: never a body written in parts.

    Its source is the same text that did not fit one request, so the audit would be refused too and
    ship the body unaudited anyway - not attempting it saves a call that cannot succeed.
    """
    return bool(verify) and not parts


def _title_or_head(title_model, pdf_path, row, text) -> str:
    """The raw title reply; for a document too long for one request, read off its first part.

    A title is read from the first and last page images and the opening of the text, so the first
    part of an over-long document carries everything the title call needs.
    """
    try:
        title, _ = _generate(
            title_model, TITLE_PROMPT, _title_contents(pdf_path, row, text), temperature=0.0
        )
    except ContextTooLongError as too_long:
        head = _text_parts(text, too_long)[0]
        title, _ = _generate(
            title_model, TITLE_PROMPT, _title_contents(pdf_path, row, head), temperature=0.0
        )
    return title


def _house_body(text: str, deposition: bool) -> str:
    """The deterministic house-style passes over a body, generated or audited alike: capitals, point
    labels in title case (after the capitals pass, which would otherwise sentence-case a label the
    model copied in capitals), then one paragraph - see `house_style.one_paragraph` - for
    everything but a deposition, which is grouped by page on purpose."""
    text = title_case_labels(sentence_case_caps_runs(text))
    return text if deposition else one_paragraph(text)


def _verified_outputs(audit_model, row, text, summary, title, doi_lead, pdf_path=None):
    """Audit the body and title, and turn the verdict into the four fields the row stores.

    Returns ``(verified_text, verified_title, verify_issues, verify_ran)``.

    `verify_ran` is taken from the audit's own `ok` and set OUTSIDE the issues check. That ordering is
    load-bearing: an audit that RAN and found nothing is verified, with no issues, which is most
    production rows. Returning early on an empty issue list - the obvious shape for this function -
    would flip `verified` to False for exactly those rows and store a false record on a medical
    summary, one no later query could tell apart from "the audit crashed and nobody looked".

    `verify_issues` stays None on a clean audit rather than becoming []. The column is JSON, and NULL
    versus '[]' changes what a later query means.

    `result.get("ok")`, never `result["ok"]`: test_provenance's audit stub returns no `ok` key at all.

    `doi_lead` is PASSED IN rather than re-derived. The caller computes it once and uses it for the
    raw body too, so the two renderings agree by construction. Two independent derivations of the DOI
    prefix disagreeing by one space is precisely what #115 and #158 were.
    """
    verified_text = None
    verified_title = None
    verify_issues = None
    deposition = str(row["category"]) == "9"
    manual_tag, diag_tag = _row_tags(row)

    # The SAME gate generation uses, and it has to be. The document date is the sole switch for
    # audit house rule 6 ("content the SOURCE attributes to an EARLIER date than this document's
    # own date is a recap of a prior encounter and does not belong in this summary. ... This rule
    # applies ONLY when a document date is given below"), and `verify_summary` emits the date
    # block whenever the value is non-empty.
    #
    # Passing it unconditionally armed that rule on every category, including the ones generation
    # deliberately withholds it from. `_CURRENT_VISIT_CATEGORIES` exists because "a medico-legal
    # evaluation (12, 13) is REQUIRED to carry the injury history", and
    # `test_other_categories_are_not_given_a_document_date` states the consequence outright: the
    # rule "would only cost tokens and risk dropping wanted content".
    #
    # So the audit was enforcing on 3/5/9/12/13/100 exactly the rule the generator was forbidden
    # to state, and the rewrite is ACCEPTED - `prior_visit` is not in `_CORRECTION_ONLY_ISSUES`,
    # so `_drops_required_headings` returns False, `verified_text` is stored, and
    # `effective_text()` prefers it over the raw body. A category-13 evaluation's History of
    # Injury, Previous Injury and Treatment points are all attributed to earlier dates by their
    # source. Category 9 is worse still: a deposition's whole substance is testimony about earlier
    # events, and `_drops_deposition_structure` only compares paragraph and citation COUNTS, so a
    # rewrite that keeps every "On pages N to M" opener and empties its substance passes the guard.
    #
    # This is the generation-versus-audit drift the summary_verify docstring already records for
    # house rule 4 (#109, where the audit deleted directions the generator was required to add).
    # Rule 6's generation-side counterpart was the one omission from that module's
    # "must be edited together" list.
    #
    # One visit of a page that records several is told so (`_visit_context`).
    other_visits = row.get("other_visits")
    #
    # A rewrite that cuts most of the summary is asked again with the page images, and a Request
    # for Authorization is asked with them from the start (`_audit_once`).
    audit = functools.partial(
        verify_summary,
        audit_model,
        text,
        summary,
        title=title,
        document_date=(
            row.get("date") if str(row["category"]) in _CURRENT_VISIT_CATEGORIES else None
        ),
        **_visit_context(row),
    )
    result = _audit_once(audit, pdf_path, row, summary)
    verify_ran = bool(result.get("ok"))
    if not verify_ran:
        # `ok` False folds three events into one value - nothing to audit, the reply hit the
        # token cap, and something raised. #285 put `truncated` and the token counts on EVERY
        # return path precisely so the caller handling a failure could tell them apart, and this
        # caller read neither, so the distinction stopped at the function boundary.
        #
        # Logged HERE rather than left to `summary_verify`, which names the cap but not the row:
        # its warning cannot say WHICH summary went unaudited, and that is the only question a
        # reviewer's report raises. The sibling warnings below use the same page-range form.
        #
        # WARNING because this body ships with no faithfulness check behind it. Measured on the
        # box 2026-09-10: 36 of 1,155 audited rows (3.1%), every one delivered - so the line is
        # rare enough to read, and it is the ONLY record of the cause. `Summary` stores the
        # outcome (`verified`) and has no column for the reason.
        logger.warning(
            "summary audit did not complete on pages %s-%s "
            "(truncated=%s, output tokens=%s); shipping the body unaudited",
            row["start"],
            row["end"],
            result.get("truncated"),
            result.get("output_tokens"),
        )
    if result["issues"]:
        issue_types = {
            str(issue.get("type") or "") for issue in result["issues"] if isinstance(issue, dict)
        }
        # FIRST, and ahead of the issue-type test the two guards below share. Those stand down
        # for any issue outside `_CORRECTION_ONLY_ISSUES`, on the reasoning that a substantive
        # complaint earns a substantive rewrite - which holds while a rewrite is a correction.
        # It does not hold for a reply that is the title: the audit can report `unsupported_claim`
        # and hand back the header, and every guard after this one would step aside for it.
        if _restates_the_title(result["fixed_text"], title):
            # Same remedy as its siblings: leave `verified_text` None so `effective_text()` falls
            # back to the raw body, and store the issues anyway so the reviewer still sees what
            # was flagged. WARNING because the rate is the measurement - on the self-hosted model
            # this is the failure a reviewer reported, and on gemini it should never fire.
            logger.warning(
                "verify pass returned only the title on pages %s-%s (issues: %s; %s); "
                "keeping raw body",
                row["start"],
                row["end"],
                ",".join(sorted(issue_types)),
                _rewrite_shape(summary, result["fixed_text"]),
            )
        elif _became_another_visit(summary, result["fixed_text"], other_visits):
            # A visit's rewrite that IS another visit of the same page: the draft ships, the
            # issues are stored, and the rate is measurable from this line.
            logger.warning(
                "verify pass rewrote one visit into another on pages %s-%s (issues: %s; %s); "
                "keeping raw body",
                row["start"],
                row["end"],
                ",".join(sorted(issue_types)),
                _rewrite_shape(summary, result["fixed_text"]),
            )
        elif _would_delete_content_on_our_model(
            issue_types,
            summary,
            result["fixed_text"],
            text,
            confirm=_image_confirmer(audit_model, pdf_path, row),
        ):
            # Same remedy as the guards around it: the draft ships, the issues are stored so the
            # reviewer sees what was flagged, and the rate is measurable from this line.
            logger.warning(
                "verify pass would delete content on pages %s-%s (issues: %s; %s); "
                "keeping raw body (VLLM_AUDIT_KEEPS_CONTENT)",
                row["start"],
                row["end"],
                ",".join(sorted(issue_types)),
                _rewrite_shape(summary, result["fixed_text"]),
            )
        elif _lost_its_capitals(summary, result["fixed_text"]):
            # The same remedy as its neighbours: the draft ships, the issues are stored, the rate
            # is measurable from this line.
            logger.warning(
                "verify pass wrote the body in lower case on pages %s-%s (issues: %s; %s); "
                "keeping raw body",
                row["start"],
                row["end"],
                ",".join(sorted(issue_types)),
                _rewrite_shape(summary, result["fixed_text"]),
            )
        elif _drops_required_headings(summary, result["fixed_text"], issue_types):
            # Keep the RAW body by leaving verified_text None: effective_text() then falls back to
            # summaryText. The issues are still stored below, so the reviewer sees what was
            # flagged, and this logs at WARNING so the guard's firing rate stays measurable rather
            # than becoming an invisible silent correction.
            logger.warning(
                "verify pass dropped bold headings on pages %s-%s (issues: %s; %s); "
                "keeping raw body",
                row["start"],
                row["end"],
                ",".join(sorted(issue_types)),
                _rewrite_shape(summary, result["fixed_text"]),
            )
        elif deposition and _drops_deposition_structure(summary, result["fixed_text"]):
            # Same remedy for the deposition format: the page grouping and its citations are what a
            # reviewer navigates by, so a rewrite that flattens them is rejected and the raw body
            # ships. Logged at WARNING for the same reason - a silent structural correction is
            # indistinguishable from the model never having produced the structure.
            logger.warning(
                "verify pass flattened the deposition grouping on pages %s-%s (%s); "
                "keeping raw body",
                row["start"],
                row["end"],
                _rewrite_shape(summary, result["fixed_text"]),
            )
        else:
            # The audit may reintroduce capitals while fixing something else, so the transform runs
            # over its output too - the verified text is what effective_text() delivers.
            verified_text = f"{doi_lead}{_house_body(result['fixed_text'], deposition)}"
        verify_issues = _issues_to_store(result["issues"])
        # The title is corrected INDEPENDENTLY of the body, including when the body rewrite was
        # rejected above: effective_title() and effective_text() fall back separately, and a wrong
        # date or laterality in the title is exactly what this pass exists to catch.
        #
        # Decorated exactly like the stored title, so a verified title is a drop-in replacement
        # in every view; the export path strips the tags either way.
        # Bounded by the same guard as the generated title, which it did NOT have. The audit's
        # schema declares a plain {"type": "string"} with no maxLength - and Gemini ignores
        # maxLength anyway, as the note above says - so nothing upstream bounds this either, and
        # it is written to verified_title, the sibling varchar(512) the original guard never
        # covered. An over-long correction is REJECTED here rather than truncated, which falls
        # out of _usable_title returning `title`: an unusable rewrite then equals the current
        # title and no verified_title is stored, exactly as a rejected BODY rewrite keeps the raw
        # body.
        fixed_title = _audited_title(result.get("fixed_title"), title, row)
        if fixed_title:
            verified_title = (
                f"{manual_tag}{fixed_title}{diag_tag} (Pages {row['start']}-{row['end']})"
            )
    return verified_text, verified_title, verify_issues, verify_ran


def _audited_title(corrected, title: str, row) -> str | None:
    """The audit's corrected title as it would be stored, or None when it changes nothing or is
    refused (`audit_title_breaks`; the patient's name is judged where the record is known, on the
    Summaries tab and at export)."""
    fixed = _row_title(_usable_title(corrected, title, source="audited"), row)
    if not fixed or fixed == title:
        return None
    refused = audit_title_breaks(title, fixed)
    if refused:
        logger.warning(
            "audited title %s on pages %s-%s; keeping the title", refused, row["start"], row["end"]
        )
        return None
    return fixed


def writes_visits(category) -> bool:
    """Whether a row of this category is told to mark its separate visits and has its body split at
    the marks. One predicate for both halves, so they cannot disagree - see `_VISIT_LOG_CATEGORIES`."""
    return str(category) in _VISIT_LOG_CATEGORIES


def writes_studies(category) -> bool:
    """Whether a row of this category marks each STUDY - date and name - rather than each visit, and
    is split wherever either changes (`split_studies`). Always a category that `writes_visits`."""
    return str(category) in _STUDY_CATEGORIES


# A visit mark as the model writes it. Decoration it adds on its own - bold, a bullet, a heading, the
# backticks the instruction quotes the mark in - is allowed in front of the word and read past
# behind it. Bounded quantifiers throughout, so no line can make these backtrack.
_VISIT_LINE = re.compile(
    rf"^[ \t>#*_`-]{{0,8}}{VISIT_MARKER[:-1]}[ \t]{{0,4}}:([^\n]*)$", re.IGNORECASE | re.MULTILINE
)
_VISIT_DATE = re.compile(r"^[ \t*_`]{0,8}(\d{1,2})[/.-](\d{1,2})(?:[/.-](\d{2,4}))?")
# What may sit between the date and the visit's first words when the model runs them onto one line:
# closing decoration directly after the date - only when a space, a separator or the line end
# follows it, so the opening `**` of a bold label written straight after the date is never eaten -
# then a dash, colon or period.
_AFTER_VISIT_DATE = re.compile(r"^(?:[*_`]{1,3}(?=[ \t:.-]|$))?[ \t]*(?:[-:.][ \t]*)?")


def _visit_date(month: str, day: str, year: str | None, row_date) -> str:
    """A visit mark's date as MM/DD/YYYY, the shape segmentation writes a row's date in.

    A mark without a year - a log sheet writes "6/19" as often as not, and the instruction asks the
    model to take the year from the page, which it cannot always do - takes the year that puts the
    visit closest to the row's own date: the visits of one sheet sit around the document's date, and
    the nearest year is also right across a new year ("12/28" beside a January row date is December
    of the year before). A date that is no calendar date, or one with no row date to anchor it, is
    kept as written, which the report shows as Undated rather than guessing at."""
    written = f"{month}/{day}" + (f"/{year}" if year else "")
    if year:
        parsed = parsed_date({"summaryDate": written})
        return parsed.strftime("%m/%d/%Y") if parsed else written
    anchor_time = parsed_date({"summaryDate": str(row_date or "")})
    if anchor_time is None:
        return written
    anchor = anchor_time.date()
    nearest = None
    for candidate_year in (anchor.year - 1, anchor.year, anchor.year + 1):
        try:
            candidate = calendar_date(candidate_year, int(month), int(day))
        except ValueError:
            continue
        if nearest is None or abs(candidate - anchor) < abs(nearest - anchor):
            nearest = candidate
    return nearest.strftime("%m/%d/%Y") if nearest else written


def _visit_header(after_marker: str, row_date) -> tuple[str, str]:
    """``(date, rest)`` from what follows ``VISIT:`` on its line: the visit's date, and any of the
    visit's own text the model ran onto the same line. ``"-"`` - the row-date sentinel for "states
    none" - when the mark carries no date."""
    match = _VISIT_DATE.match(after_marker)
    if match is None:
        return "-", _AFTER_VISIT_DATE.sub("", after_marker.lstrip(), count=1).rstrip()
    rest = _AFTER_VISIT_DATE.sub("", after_marker[match.end() :], count=1).rstrip()
    month, day, year = match.groups()
    return _visit_date(month, day, year, row_date), rest


def _visit_order(date: str, written_position: int) -> tuple:
    """Date order, with an undated or unreadable date after the dated ones and ties kept in the order
    the model wrote them."""
    parsed = parsed_date({"summaryDate": date})
    return (parsed is None, parsed.toordinal() if parsed else 0, written_position)


def split_visits(body: str, row_date=None) -> list[tuple[str, str]]:
    """``body`` cut at its visit marks into ``[(date, text), ...]`` in date order, or ``[]`` when it
    marks fewer than two visits - the single-visit case, which nearly every row is.

    Nothing the model wrote is dropped. Text before the first mark joins the first visit, and two
    marks naming one date are one visit - the date is what makes a visit separate, so the reviewers'
    report would otherwise carry the same visit twice. A mark followed by no text at all is not a
    visit. When that leaves fewer than two, the caller takes the single-body path and removes the
    marks with `strip_visit_lines`.
    """
    body = body or ""
    marks = list(_VISIT_LINE.finditer(body))
    if len(marks) < 2:
        return []
    by_date: dict[str, list[str]] = {}
    for n, mark in enumerate(marks):
        end = marks[n + 1].start() if n + 1 < len(marks) else len(body)
        date, first_line = _visit_header(mark.group(1), row_date)
        pieces = [first_line, body[mark.end() : end].strip()]
        if n == 0:
            pieces.insert(0, body[: mark.start()].strip())
        text = " ".join(piece for piece in pieces if piece)
        if text:
            by_date.setdefault(date, []).append(text)
    if len(by_date) < 2:
        return []
    written = {date: n for n, date in enumerate(by_date)}
    return sorted(
        ((date, " ".join(texts)) for date, texts in by_date.items()),
        key=lambda visit: _visit_order(visit[0], written[visit[0]]),
    )


def strip_visit_lines(body: str) -> str:
    """``body`` with every visit mark removed, keeping any text the model ran onto a mark's line.

    For a row that marks one visit, or marks several that all turn out to be one: the mark is an
    instruction to this code, never something a reader should see."""
    return _VISIT_LINE.sub(lambda mark: _visit_header(mark.group(1), None)[1], body or "")


# A study mark (`_F_SEPARATE_STUDIES`) as the model writes it: the visit mark's shape, with either
# word, so a diagnostic study that still marks a VISIT - as every one did before studies were split
# by name - splits by date exactly as it did.
_STUDY_LINE = re.compile(
    rf"^[ \t>#*_`-]{{0,8}}(?:{STUDY_MARKER[:-1]}|{VISIT_MARKER[:-1]})[ \t]{{0,4}}:([^\n]*)$",
    re.IGNORECASE | re.MULTILINE,
)
# A study's name is a title's document type, so it is bounded like one. Longer text after a mark is
# the study's summary run onto the line, and it is kept as that rather than read as a name.
_MAX_STUDY_NAME = 150
# Decoration and punctuation around a name: the backticks the instruction quotes the mark in, a
# bold the model adds, a closing colon or period.
_STUDY_NAME_EDGES = " \t*_`|:.-"
# Where a bold point label opens - the study's summary run onto the mark's line after its name. A
# bold's CLOSING half is followed by a space or the line end, never a letter.
_LABEL_START = re.compile(r"\*\*(?=[A-Za-z])")


def _study_name(text: str) -> str:
    """``text`` as a study's name - capitals, one space between words, no decoration - or ``""``
    when it cannot be one: no letter, or longer than a document type."""
    name = " ".join(text.strip(_STUDY_NAME_EDGES).split()).upper()
    if not any(c.isalpha() for c in name) or len(name) > _MAX_STUDY_NAME:
        return ""
    return name


def _study_header(after_marker: str, row_date) -> tuple[str, str, str]:
    """``(date, name, rest)`` from what follows a study mark on its line.

    The name is what follows a ``|`` - up to a bold label, should the model run the summary onto the
    line - or, without one, text in capitals alone: ``STUDY: 06/19/2025 - X-RAY OF THE RIGHT
    SHOULDER``. Anything else on the line is the study's own text, never dropped. A name that is no
    name (`_study_name`) stays text too."""
    date, rest = _visit_header(after_marker, row_date)
    if rest.startswith("|"):
        after = rest[1:].lstrip(" \t*_`")
        label = _LABEL_START.search(after)
        name = _study_name(after[: label.start()] if label else after)
        if name:
            return date, name, after[label.start() :].strip() if label else ""
        return date, "", rest[1:].strip()
    if rest and not any(c.islower() for c in rest):
        name = _study_name(rest)
        if name:
            return date, name, ""
    return date, "", rest


def split_studies(body: str, row_date=None) -> list[tuple[str, str, str]]:
    """``body`` cut at its study marks into ``[(date, name, text), ...]``, or ``[]`` when it marks
    fewer than two studies - the one-study case, which nearly every row is.

    `split_visits` for a diagnostic study, cut finer: a study is its date AND its name, so two
    studies of one date are two (the senior reviewer, 2026-12-04), while two marks naming the same
    study on the same date are that study once, and two marks of one date naming no study are one
    as they always were. Ordered by date, and studies of one date in the order the model wrote them.
    Nothing the model wrote is dropped; text before the first mark joins the first study.
    """
    body = body or ""
    marks = list(_STUDY_LINE.finditer(body))
    if len(marks) < 2:
        return []
    studies: dict[tuple[str, str], list[str]] = {}
    for n, mark in enumerate(marks):
        end = marks[n + 1].start() if n + 1 < len(marks) else len(body)
        date, name, first_line = _study_header(mark.group(1), row_date)
        pieces = [first_line, body[mark.end() : end].strip()]
        if n == 0:
            pieces.insert(0, body[: mark.start()].strip())
        text = " ".join(piece for piece in pieces if piece)
        if text:
            studies.setdefault((date, name), []).append(text)
    if len(studies) < 2:
        return []
    written = {key: n for n, key in enumerate(studies)}
    return [
        (date, name, " ".join(studies[(date, name)]))
        for date, name in sorted(studies, key=lambda key: _visit_order(key[0], written[key]))
    ]


def strip_study_lines(body: str) -> str:
    """``body`` with every study mark removed - its date and the study's name with it, which the
    title already names - keeping any of the study's text run onto a mark's line."""
    return _STUDY_LINE.sub(lambda mark: _study_header(mark.group(1), None)[2], body or "")


def _study_title(title: str, study: str, studies) -> str:
    """The heading of one study of a page that reports several: the page's own heading - its author
    and facility - with that study's name as its document type.

    The page's heading names its document type last (`TITLE_PROMPT`, `title_elements`), so that one
    element is replaced, as `_combined_lab_title` replaces a lab panel's. An earlier element that is
    one of the page's other studies goes too, should the heading have listed them one by one. A
    study with no name keeps the page's heading."""
    if not study:
        return title
    names = {name for name in studies if name}
    prefix = [element for element in title_elements(title)[:-1] if element.upper() not in names]
    combined = ". ".join([*prefix, study])
    return _usable_title(combined, title, source="study")


def visit_outputs(output: dict) -> list[dict]:
    """The summaries one `summarize_row` output stands for, in date order: one per visit when the row
    records several, else the output itself. Every caller that STORES or DELIVERS summaries reads an
    output through this - the top level of a split row is only its first visit."""
    return output.get("visits") or [output]


@dataclass(frozen=True)
class _BodyFinish:
    """What every body of one row is finished with: the audit, the DOI lead and the trailing notices.

    One row can have several bodies - one per visit, see `split_visits` - and each is finished the
    same way, so the inputs are gathered once rather than passed body by body past the
    seven-parameter ceiling this module sits at."""

    # None when the audit is not to run for this call (the `verify` switch is off).
    audit_model: str | None
    row: dict
    # The record, for the audit's image check (`_numbers_on_the_page`).
    pdf_path: str
    source_text: str
    title: str
    doi_lead: str
    notice_pages: list
    embedded_review_pages: list

    def titled(self, title: str) -> "_BodyFinish":
        """The same finish under another title: one study of a page of several (`_study_title`)."""
        return replace(self, title=title)


def _finished_body(
    finishing: _BodyFinish, date: str, body: str, other_visits=None, study: str = ""
) -> dict:
    """One body's own fields: its date, its delivered text, and its audit.

    Faithfulness verify pass (problem #3): audit the title AND the body against their source and,
    ONLY when the pass flags issues, keep the corrected pair as verifiedTitle/verifiedText (the raw
    summaryTitle/summaryText stay as the immutable model output). No issues -> both stay None, so
    the summary is unchanged and unflagged. verify_summary is fail-safe (returns the originals on any
    error). The title is audited because it is the first thing a client reads and it carries dates
    and laterality that a body-only check never saw.

    The audit is handed the VISIT's date as the row's. For a single body that is the row's own date,
    exactly as before; for one visit of a split page it is that visit's, which is the document date
    the audit's prior-visit rule must read wherever that rule applies.

    ``other_visits`` - the page's other visit bodies - is given for one visit of a split page only.
    The audit is then told it reads one visit, and a rewrite that turns into another visit is
    rejected (`_became_another_visit`). ``study`` names the study, for one study of a page that
    reports several: two studies of one date are told apart by it, not by the date.
    """
    verified_text = None
    verified_title = None
    verify_issues = None
    # Whether the audit actually RAN, which is not the same question as whether it was switched on.
    # Fail closed: anything that does not explicitly report success leaves this False.
    verify_ran = False
    if finishing.audit_model is not None:
        row = {**finishing.row, "date": date}
        if other_visits is not None:
            row["other_visits"] = other_visits
        if study:
            row["study"] = study
        verified_text, verified_title, verify_issues, verify_ran = _verified_outputs(
            finishing.audit_model,
            row,
            finishing.source_text,
            body,
            finishing.title,
            finishing.doi_lead,
            finishing.pdf_path,
        )

    # PARTIAL unreadable row: the body above was summarized from the pages that COULD be read, so
    # state the ones that could not. Without this a ten-page row that lost one page delivers a
    # summary of nine with nothing said, which is the same invisibility the whole-row notice removes.
    # Every visit of a split page carries it: each is summarized from the same pages.
    #
    # Appended AFTER the verify pass, deliberately. The audit checks the body against the SOURCE
    # TEXT, and this sentence is by definition not in that source - letting the audit see it invites
    # it to "correct" an unsupported claim, or to count it as a faithfulness issue and flag the row.
    # Applied to the verified body too, so the notice survives whichever body effective_text()
    # delivers, and after sentence_case_caps_runs so that transform never rewrites it.
    partial_notice, verified_text = _trailing_notices(
        verified_text, finishing.notice_pages, finishing.embedded_review_pages
    )
    return {
        "summaryDate": date,
        "summaryText": f"{finishing.doi_lead}{body}{partial_notice}",
        # The audit RAN, not "the audit was requested". Setting this from the `verify` setting meant a
        # row whose check threw or truncated was still stored claiming a faithfulness check had
        # happened - a false record on a medical summary, and one no later query could detect.
        "verified": verify_ran,
        "verifiedText": verified_text,
        "verifiedTitle": verified_title,
        "verifyIssues": verify_issues,
    }


def _row_bodies(summary: str, row: dict, deposition: bool) -> list[tuple[str, str, str]]:
    """The row's finished bodies as ``[(date, body, study), ...]``: one per visit - for a diagnostic
    study, one per study - for a page that records several, else the one body under the row's own
    date. ``study`` names a diagnostic study's study when its mark named one, else it is ``""``.

    The cut happens here, BEFORE the house-style pass: `one_paragraph` joins lines, and the visit
    marks are lines. A row of any other category, or one whose body marks fewer than two visits,
    takes the single-body path exactly as before - with any stray mark removed, so it can never
    reach a delivered summary.

    Deterministic capitalisation fix on the BODY only (the title is an ALL CAPS header by design).
    The prompt rule and the audit rule both stay: this catches what they miss, which was 22% of
    measured rows. Applied before the verify pass so the audit reads the text a reader will see.
    """
    if not writes_visits(row["category"]):
        return [(row["date"], _house_body(summary, deposition), "")]
    if writes_studies(row["category"]):
        parts = split_studies(summary, row.get("date"))
        strip = strip_study_lines
    else:
        parts = [(date, "", body) for date, body in split_visits(summary, row.get("date"))]
        strip = strip_visit_lines
    if not parts:
        return [(row["date"], _house_body(strip(summary), deposition), "")]
    logger.info(
        "pages %s-%s record %d separate visits; summarized each on its own",
        row["start"],
        row["end"],
        len(parts),
    )
    return [(date, _house_body(body, deposition), study) for date, study, body in parts]


def _row_output(common: dict, finishing: _BodyFinish, bodies) -> dict:
    """`summarize_row`'s output: ``common`` - everything about the row - with each body finished.

    One body is the one output, as it always was. Several - a page of separate visits - return the
    first visit at the top level, so a caller that reads one summary still reads a whole, correct
    one, and all of them under ``visits``, which `visit_outputs` is how a caller takes.

    Each visit of several is audited knowing the others (`_finished_body`'s ``other_visits``).

    A study of a page that reports several is titled for itself (`_study_title`) and audited
    against that title; a visit, or a study whose mark named none, carries the page's heading.
    """
    if len(bodies) == 1:
        date, body, _ = bodies[0]
        return {**common, **_finished_body(finishing, date, body)}
    studies = [study for _, _, study in bodies]
    outputs = []
    for n, (date, body, study) in enumerate(bodies):
        own = finishing.titled(_study_title(finishing.title, study, studies))
        others = [other for m, (_, other, _) in enumerate(bodies) if m != n]
        output = {**common, **_finished_body(own, date, body, others, study)}
        output["summaryTitle"] = _decorated_title(own.title, finishing.row)
        outputs.append(output)
    # One correction per heading, taken from the first audit that read it. The visits of a page
    # share its heading, each visit's audit reads it against the same source, and letting each keep
    # its own verdict could print one page's heading two ways in one report. A study with its own
    # heading keeps its own audit's verdict on it.
    first_by_title: dict[str, dict] = {}
    for output in outputs:
        first = first_by_title.setdefault(output["summaryTitle"], output)
        output["verifiedTitle"] = first["verifiedTitle"]
    return {**outputs[0], "visits": outputs}


def summarize_row(
    pdf_path,
    row,
    model=None,
    prompt=None,
    verify=None,
    standalone_studies=None,
    title_model=None,
    audit_model=None,
):
    """Summarize one sub-document row -> the legacy output_dict shape.

    row: {start, end, category, date, injury_date, flag} and OPTIONALLY ``source_text`` - the OCR
    text of exactly those pages, which the duplicate check already extracted and stored. When it is
    present and non-blank this reuses it instead of OCRing the same pages a second time; blank or
    absent means OCR here as before, so a page whose OCR failed still gets another chance.
    ``_store_rows`` carries ``source_text`` across edits keyed by (start, end), so reused text
    always belongs to the row's current page range.

    ``prompt`` is the category's summary system prompt (blueprints resolve it DB-first via
    catalog.get_prompt and inject it); when omitted it falls back to the hardcoded prompts.py dict.
    ``verify`` runs the faithfulness verify pass (defaults to settings.summary_verify); callers pass
    False to skip it (e.g. bundle export). The injury date is NOT read here - it comes from
    ``row["injury_date"]``, which segmentation established per sub-document in isolation, so a
    reviewer's correction survives into the delivered summary.

    ``standalone_studies`` is DOCUMENT-set context, not row data: ``[{title, date}]`` for the record's
    other diagnostic studies (build it with standalone_studies_from_rows). It reaches the model only
    for the categories whose rules discuss an embedded records review, so that review does not restate
    a study which is summarized in its own right elsewhere in the record.

    ``model`` / ``title_model`` / ``audit_model`` are the three summarize calls. The worker passes the
    values persisted on the Job, so a resumed job cannot switch models mid-document; a standalone
    caller that omits them falls back to config. They are NOT re-resolved per call - see the note
    where ``model_for`` used to live.
    """
    if str(row.get("category")) == ILLEGIBLE_CATEGORY:
        # Before OCR, the prompt and every model call: the reviewer has said the pages cannot be
        # read.
        return _illegible_output(row)
    settings = get_settings()
    model, title_model, audit_model = _row_models(row, model, title_model, audit_model)
    if verify is None:
        verify = settings.summary_verify
    if prompt is None:
        key = f"category_{int(row['category']):02d}" if row["category"] != "100" else "category_100"
        prompt = prompts.get(key, prompts["category_100"])
    system_msg, prompt_fingerprint = _build_system_message(row, prompt, standalone_studies)
    deposition = str(row["category"]) == "9"
    source = _row_source_text(pdf_path, row, deposition)
    text, unreadable_pages = source.text, source.unreadable_pages
    row = _with_cover_volume(row, source, deposition)
    system_msg += _source_block(source, deposition)
    # Pages of an excluded records-review block that belongs to THIS row. Seeded by the worker, which
    # is the only layer that can see the neighbouring rows - this module is deliberately DB-free, the
    # same reason `unreadable_pages` arrives as row data rather than being looked up here.
    embedded_review_pages = sorted({int(p) for p in (row.get("embedded_review_pages") or [])})
    if not text.strip():
        if unreadable_pages:
            # Deliver the row carrying a notice instead of losing it from the report. ONLY a genuine
            # extraction failure is announced: a row that read cleanly and holds no words - a film, a
            # photograph, a separator sheet - falls through to the raise below and stays silent,
            # because there is nothing about it to explain.
            return _unreadable_output(row, unreadable_pages)
        # Fail fast with a clear reason: sending empty text to Gemini yields a cryptic
        # "Model input cannot be empty" 400. Blank/image-only pages hit this.
        raise EmptyExtractionError(f"no OCR text for pages {row['start']}-{row['end']}")

    # Summary body runs at settings.summary_temperature (default 0.0 for determinism); the title is
    # pure extraction, always 0. When multimodal is on, the body also gets the page images (OCR text
    # alone garbles tables/handwriting); a rasterize failure degrades to OCR-only rather than failing
    # the row. The title gets the first and last page images (see _title_contents).
    body_contents = text
    if settings.summary_multimodal:
        # Read OUTSIDE the try below: its fallback catches every exception, which would swallow a
        # reviewer's Stop (JobCancelled) raised during this call. The read handles its own failures.
        marks = _form_marks_parts(model, pdf_path, row)
        try:
            # Order matters (G-03): page images, then the OCR text, then the instruction LAST. The
            # instruction used to sit between the images and the text, i.e. in the middle of the
            # payload, against Google's context-first / instruction-last guidance.
            # The 15-page cap is passed EXPLICITLY now rather than read inside the rasteriser.
            # Segmentation shares that helper and runs to 100 pages, so a baked-in cap would have
            # silently truncated one of the two callers.
            body_contents = page_image_parts(
                pdf_path, *_image_pages(source, row), settings.summary_image_max_pages
            ) + [
                TextPart(_OCR_TEXT_HEADER + text),
                # The form's check boxes, read on their own when SUMMARY_FORM_MARKS is on: context,
                # so before the instruction, which stays last.
                *marks,
                TextPart(_multimodal_instruction()),
            ]
        except Exception as exc:  # noqa: BLE001 - degrade to OCR-only; never fail a summary on this
            logger.warning(
                "multimodal rasterize failed for pages %s-%s; using OCR-only: %s",
                row["start"],
                row["end"],
                exc,
            )
    # `model` is REBOUND from the return: it names the model that actually answered, and the output
    # dict records it as this row's provenance.
    summary, truncated, model, body_fallback_from, parts = _body_or_parts(
        model, system_msg, body_contents, row, text
    )
    if deposition:
        # Here rather than inside `_generate_body`, which is handed neither the source text nor
        # the row's deposition-ness - and passing both would take it, and the helper below it,
        # past the seven-parameter ceiling this module already sits at.
        _log_incomplete_deposition(summary, text, row)
    title = _title_or_head(title_model, pdf_path, row, text)
    verify = _audit_fits(verify, parts)
    # The title call has no response_schema, and Gemini does not enforce maxLength on strings even
    # when one is declared, so NOTHING upstream bounds this. Guard here, before it is decorated and
    # written to a varchar(512).
    title = _row_title(_usable_title(title, row.get("title")), row)
    bodies = _row_bodies(summary, row, deposition)

    # The row IS the source of truth for the injury date. It was read once, per sub-document and in
    # isolation, at the END of segmentation (see segment_engine.run_segmentation), so a reviewer who
    # corrects it on the review page has that correction reach the delivered summary.
    #
    # This used to run a SECOND isolated read here, which won over the row and therefore discarded any
    # manual correction - the reason "zero reviewer DOI corrections across 2,247 rows" was agreement in
    # appearance only. "-" means the document states none, and produces no prefix.
    doi_lead = _doi_lead(row["injury_date"])
    manual_tag, _ = _row_tags(row)
    # Computed once, because the two are absent TOGETHER - a different fact from "not recorded",
    # which `verified` is what distinguishes.
    audit_model_used, audit_fingerprint = (
        (audit_model, fingerprint(audit_prompt())) if verify else (None, None)
    )
    finishing = _BodyFinish(
        audit_model=audit_model if verify else None,
        row=row,
        pdf_path=pdf_path,
        source_text=text,
        title=title,
        doi_lead=doi_lead,
        notice_pages=source.notice_pages,
        embedded_review_pages=embedded_review_pages,
    )

    # Everything about the row rather than about one body: shared by every visit of a split page.
    common = {
        "summaryTitle": _decorated_title(title, row),
        "manualCheck": manual_tag,
        # The body was cut off at the token budget: nothing is appended to the text (the report must
        # not carry a marker), but callers flag the row so the reviewer knows to check it. On a split
        # page every visit carries it: a cut-off reply can have lost whole visits after the last one
        # it wrote, and no single visit's summary can say which.
        "truncated": truncated,
        # The exact model input, so callers can persist the fine-tuning pair.
        "sourceText": text,
        # PROVENANCE. Which models wrote this row and which prompt text they were given, so
        # "did the prompt change help" becomes a GROUP BY instead of dating rows against deploy
        # history. auditModel/auditFingerprint are None when the verify pass did not run - a
        # different fact from "not recorded", which `verified` distinguishes.
        "model": model,
        # Non-None only when the body fell back, and names what was ASKED for. `model` above already
        # names what answered, so a caller comparing the two sees the downgrade without a schema
        # change; `job.model` vs `summaries.model` shows the same thing after the fact.
        "bodyFallbackFrom": body_fallback_from,
        "titleModel": title_model,
        "auditModel": audit_model_used,
        # WHICH BACKEND answered, beside which model did. Read from the provider that actually served
        # the call rather than from config, so a row records what happened rather than what was
        # configured at the moment somebody later reads the settings.
        #
        # One value covers all three calls: body, title and audit are all the summarize stage, so
        # they resolve to the same backend. Whether each call RAN is already answered by its model
        # field being NULL or not, so a per-call backend would add no fact.
        "backend": _backend_name(),
        "promptFingerprint": prompt_fingerprint,
        "auditFingerprint": audit_fingerprint,
        # Pages the recognizer could not read. Non-empty here means this row WAS summarized, off the
        # pages that could be read, and carries the notice appended above - `noticeOnly` False is
        # what separates it from a row where nothing could be read at all.
        "unreadablePages": unreadable_pages,
        # Echoed back so the caller can set `summaries.embedded_review` from the same value that
        # produced the sentence, rather than re-deriving it or matching on the text.
        "embeddedReviewPages": embedded_review_pages,
        "noticeOnly": False,
    }
    return _row_output(common, finishing, bodies)
