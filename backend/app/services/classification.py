"""B5 categorization cascade: deterministic rules -> local embeddings -> constrained enum (ported).

A sub-document title (and, on low confidence, its first-page OCR text) is classified into a
category id. Conflicting or weak results are flagged for manual review rather than silently
bucketed into the catch-all.

torch/sentence-transformers is imported lazily (only when the embedding stage runs), so importing
this module does not pull in torch - the WEB tier never runs classify(); only the segment worker
does. The catalog is read on SHORT-LIVED sessions (get_sessionmaker) so classify() stays
thread-safe under the CLASSIFY_WORKERS pool and needs no Flask app context (the worker's own
per-process engine backs it).
"""

import logging
import re
import threading
from dataclasses import dataclass

import numpy as np

from app.config import get_settings
from app.db import get_sessionmaker
from app.services import catalog
from app.services.llm import TextPart, provider_for_stage
from app.services.taxonomy import CATEGORIES, DEFAULT_ID
from app.worker.failures import JobCancelled

logger = logging.getLogger(__name__)

_EMBED_MODEL_NAME = "all-MiniLM-L6-v2"

# ALLERGY AND IMMUNIZATION RECORDS, answered 2026-10-30: "we can disregard things such as allergy
# and immunization records". Anchored to list and record wording, because an allergist is a
# treating doctor: "Allergy Consultation" and "Allergy and Immunology Progress Note" are visits and
# must keep their answer. So the allergy half claims a title that IS the list ("Allergies",
# "Drug Allergies", "Allergy History") or names an allergy list or record; the immunization half
# claims the record words themselves ("immunization", "vaccine", "vaccination"), which a visit title
# does not carry - "immunology" is a different word.
#
# Measured before shipping, read-only, on the live box (draft and reviewer titles): 37 distinct
# titles move, all from no rule to 100. On finished records reviewers had unticked 56 of their 62
# rows; the 6 ticked were vaccine visits and a lab panel printed with the immunization list.
#
# Its own constant because the one-entry-per-date review action asks the same question: such a row
# is never folded into a date's entry.
_ALLERGY_OR_IMMUNIZATION_SOURCE = (
    r"^\s*(?:(?:drug|medication|food)\s+)?allerg(?:y|ies)"
    + r"(?:\s+(?:list|records?|history|information))?\s*$"
    + r"|\ballerg(?:y|ies)\s+(?:list|records?)\b"
    + r"|\bimmuni[sz]ations?\b|\bvaccin(?:e|es|ation|ations)\b"
)
_ALLERGY_OR_IMMUNIZATION = re.compile(_ALLERGY_OR_IMMUNIZATION_SOURCE)

# A deposition's notice, named as such - see the deposition rule in `_RULES`, which no longer
# claims the word "deposition" in these phrases. A deposition SUBPOENA needs no entry here: the
# word "subpoena" is already an administrative pattern below.
_DEPOSITION_PAPERWORK = (
    r"\bdepositions?\s+notice|\bnotice\s+of\s+(?:taking\s+)?(?:the\s+)?deposition"
)
# A transmittal (sheet, email, packet, fax) - see its entry in _ADMIN_RULES.
_TRANSMITTAL = r"^(?!.*\bdeterminations?\b).*\btransmittals?\b(?!\s+of\b)"

# A letter to or from someone - see its entry in _ADMIN_RULES.
_LETTER_TO_OR_FROM = r"\bletters?\s+(?:to|from)\b"

# The word "deposition" anywhere else in a title: rule 9. Lookbehinds are fixed-width, hence three.
_DEPOSITION_WORD = (
    r"(?<!notice of )(?<!notice of taking )(?<!notice of the )"
    r"deposition(?!s?\s+(?:subpoena|notice))"
)

# A physician's pre-operative examination - see its entry in `_RULES`.
_PRE_OP_EXAM = (
    r"^(?!.*(?:anesthe|nurs|checklist|orders?\b|instructions?|consent|registration|packet|request"
    r"|\bcall\b|\blog\b|verification|records?\b|\binitial\b|colonoscop|endoscop|\begd\b|\bgi\b"
    r"|\blabs?\b|laborator|\bresults?\b|\bekg\b|\becg\b|electrocardiogra|echocardiogra))"
    r"(?=.*(?:\bpre-?\s?op(?:erative)?\b|\bpre-?\s?surg))"
    r"(?=.*\b(?:exam(?:ination)?s?|evaluations?|consult(?:ation)?s?|clearance"
    r"|history (?:and|&) physical|h ?& ?p|report|visit|note)\b)"
)

# Administrative paperwork that wraps a record: routing slips, cover letters, emails, declarations,
# proofs of service, records requests, appointment/evaluation notices. These are checked SEPARATELY
# from the document-type rules below (see match_rules), because such a title routinely names the
# document it accompanies - "Cover Letter - PR-2 Progress Report" is a progress report with a cover
# page, while "Email - AME Evaluation Cover Letter" is only correspondence. General (100) is
# unchecked for summarization by default, so claiming the first of those would silently drop a real
# report from the summary.
_ADMIN_RULES: tuple[re.Pattern, ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"routing (sheet|slip|form)|records? routing",
        # `(ame|qme|pqme) letter` added 2026-08-18. A letter APPOINTING or instructing an evaluator
        # is procedural, but only "cover"/"transmittal" were listed, so "Joint AME Letter" matched no
        # administrative rule at all and the bare `ame` in rule 13 answered it. Safe because
        # _EVALUATOR_MENTION withholds ONLY 13: a real document type in the same title still wins, so
        # "Supplemental AME Letter" keeps 12.
        # `e-?mails?\b` UNANCHORED at the end, 2026-08-31. `^\s*e-?mail\s*$` matched only a title
        # that is EXACTLY the word, so anything an email is ABOUT fell through - and where that
        # something was an evaluator, the bare `ame`/`qme` in rule 13 answered it and the email was
        # summarized as the evaluation:
        #
        #     Email - QME Report/records          -> 13     found in a real record, delivered
        #     Email - AME Evaluation              -> 13
        #     Email Chain / Emails                -> no rule at all
        #
        # This is the SAME defect as `(ame|qme|pqme) letter` above and the same argument word for
        # word: a message ABOUT an evaluation is procedural, only the bare form was listed, so the
        # evaluator mention won. Fixed there in #119 and missed here.
        #
        # Still anchored at the START. An email is one when the title OPENS with it; a clinical
        # document that merely mentions email later is not, and `\b` at the end keeps "emailed"
        # from matching. Confirmed by the reviewers, who name "mails" in an excluded-types list.
        # A BARE "Letter" joins this rule 2026-09-01, answered directly: "Leave out". It is the same
        # family as the three alternations beside it and the same defect they each fixed - only the
        # qualified forms were listed, so a title that is nothing but the word matched no rule
        # at all and the cascade re-decided it on every record (34 rows / 77 pages, three
        # different stored categories, 2 of them shipping).
        #
        # ANCHORED at both ends, unlike its neighbours, and deliberately. `\bletters?\b` unanchored
        # would claim "Letter - Request for Supplemental Report" and every clinical document that
        # merely arrives under cover of one; the cover/transmittal and evaluator alternations
        # already answer those, and the whole point of #222 is that a wrapper-plus-document belongs
        # to the document. Only the title that IS the word is claimed here.
        r"\b(cover|transmittal) letter\b|\b(ame|qme|pqme) letter\b"
        r"|\bcorrespondence\b|^\s*e-?mails?\b|^\s*letters?\s*$",
        # `declaration of service` added UNANCHORED 2026-08-18. `^declaration\b` only matches a title
        # that STARTS with the word, so "QME Declaration of Service" was answered 13 by the evaluator
        # mention while a bare "Declaration of Service" was answered 100 - the same document, decided
        # by word order.
        #
        # Both additions are confirmed against the human deliverable for record 7fb2b543, whose own
        # list of pages NOT remarked upon names "joint AME letter" and "AME or QME declaration of
        # service of medical legal report". See the NOT-fixed note below for the second one.
        r"^declaration\b|\bdeclaration of service\b|proof of service"
        r"|certificate of (service|mailing)|declaration under penalty",
        # `order summary` added 2026-09-01, answered directly: "Leave out". Unlike the rest of this
        # PR it changes no delivered content - all 8 rows already reach 100 through the cascade and
        # none is included - so it buys DETERMINISM only, which is the same argument the hospital
        # paperwork below makes: an unruled title is re-decided on every record, and that is exactly
        # how the bare excerpt wrapper came to ship two summaries against an instruction (#222).
        #
        # Qualified by `records`/`patient` rather than matching "order summary" alone, so a clinical
        # document that happens to summarise orders is not claimed.
        r"schedule of records|index of records|records? (request|index)"
        r"|request for (medical )?records|\b(?:records?|patient)\s+order\s+summary\b",
        r"\b(request|notice|scheduling) (for |of |to )?[\w\s-]{0,24}\b(evaluation|examination)\b"
        r"|\b(evaluation|examination) (request|notice|appointment)\b",
        # HOSPITAL AND REGISTRATION PAPERWORK, added 2026-08-19. Every phrase here is named VERBATIM in
        # the excluded-pages list of a human deliverable, so this is the reviewer's own answer rather
        # than our reading of it. Two records, 267 and 300 pages:
        #
        #   "records from Providence St Joseph Medical Center: facesheet, ED care timeline, medication
        #    administration, order list, flowsheets, after visit summary, conditions of admission,
        #    ER registration form, Spanish documents, patient information sheet, coding summary,
        #    interdisciplinary notes"
        #   "...patient referral, emergency patient record, discharge report, patient signature page"
        #
        # These already reach 100 through the cascade MOST of the time, which is exactly the problem: no
        # rule answers them, so each occurrence is re-decided and the answer is not stable. Measured on
        # one 267-page record, "WORK STATUS REPORT" appeared ten times and got category 1 nine times and
        # 100 once; "lab order" got 100 and 3 on two occurrences. A rule makes the answer the same every
        # time, which is the point - not moving them somewhere new.
        #
        # Multi-word phrases deliberately, not single words. "admission" alone would catch "Conditions
        # of Admission" (correct) but also anything mentioning an admission; "facesheet" is unambiguous
        # but "summary" and "record" are not, so each is anchored to the phrase the human wrote.
        #
        # Three types the human's list also names are NOT here, and none of them belongs here:
        #
        #   "Physician's Return-to-Work & Voucher Report"  the reviewers want it SUMMARIZED - it is a
        #                                                  document-type rule in _RULES (-> 1), not
        #                                                  administrative paperwork. Asked 2026-08-21.
        #   "Interdisciplinary Notes"                      no rule: 3 titles, every row already 100
        #   "Transmittal Note"                             no rule: 1 title, every row already 100
        #
        # The last two are answered correctly by the cascade and cost nothing, so a rule would buy
        # determinism they are not visibly missing - and a rule hit skips the review flag. Both stay
        # pinned xfail so a rule appearing later still shows up.
        # `patient referral` was REMOVED from this alternation 2026-09-01. It was added on the
        # strength of one record's excluded-pages list naming it - and the caveat written beside
        # that evidence, that a type named on one list was excluded THERE rather than always,
        # is exactly what came true. Asked directly, the answer was "Referral should be categorized
        # as an authorization request", so it is now a document-type rule at the end of `_RULES`.
        r"\bfacesheet\b|\bflowsheets?\b|\bafter visit summary\b|\bcoding summary\b"
        + r"|\bpatient (signature page|information sheet)\b"
        + r"|\b(er|emergency room) registration\b|\bconditions of admission\b"
        # `emergency patient record` was HERE until 2026-09-13, when the reviewer was shown the
        # actual form and answered "the first one can be treated like a visit". It now has its own
        # answer beside the emergency-department rule.
        #
        # Removing it here was NOT what made that answer reachable - measured, because the first
        # version of this note claimed it was. A document-type rule already outranks an
        # administrative hit (`match_rules` returns the first non-evaluator `_RULES` match even
        # when the title is administrative), so the rule alone answers 1 with the phrase still
        # sitting here. What the removal buys is that the two lists stop disagreeing about what
        # this document IS - which matters the next time somebody edits either one.
        + r"|\b(admission|inpatient) record\b|\bmedication administration\b"
        + r"|\bed care timeline\b",
        # EXCERPTED / REVIEWED RECORDS, and the anchors are the whole point (#222).
        #
        # The senior reviewer's instruction is unambiguous - "Yes, do not include the excerpted
        # medical records" (#159) - and we mostly obeyed it. But nothing PINNED the bare title, so
        # the cascade re-decided it on every record and eventually answered differently: two rows on
        # that reviewer's own account reached category 1, included, and shipped summaries, while the
        # identical normalised title sat at 100 on another record.
        #
        # #159 looked at this and deliberately declined to add a rule, and that reasoning was right
        # for the rule it considered. A SUBSTRING match on "excerpt" also claims the qualified
        # forms, and the same answer carves those out - he wants embedded studies summarized:
        #
        #   Medical Record Excerpt - MRI of Right Knee            -> 3, summarized, CORRECTLY
        #   Medical Record Excerpt - UCLA Medical Center          -> 2, summarized
        #   Medical Record Excerpt - ABC Occupational Med Center  -> 1, summarized
        #
        # `_DOCUMENT_NOUN` cannot rescue those, because "records" is deliberately absent from it
        # (see its comment), so a substring rule really would bury them. The two facility-qualified
        # forms are decided by the CASCADE with no `_RULES` match at all, which means an
        # administrative hit would send them to DEFAULT_ID and drop real content.
        #
        # So the predicate is not "contains the wrapper" but "IS the wrapper and nothing else". That
        # is testable against all five real titles above and it is why every alternative here is
        # anchored at both ends.
        #
        # `medical excerpted records index` is deliberately NOT matched: it currently reaches
        # category 3 and is not included, so nothing ships from it, and moving it would be a
        # behaviour change nobody asked for. Reported on #222 instead.
        r"^\s*medical\s+records?\s+excerpts?\s*$"
        + r"|^\s*(?:excerpted\s+medical|medical\s+excerpted)\s+records?\s*$"
        + r"|^\s*review\s+of\s+(?:the\s+)?medical\s+records?\s*$",
        # THE ADMINISTRATIVE LIST, answered directly on 2026-09-08. Asked as a list of fourteen
        # types that appear on the reviewers' own excluded-pages lists but had no rule, so the
        # cascade re-decided each one on every record. The answer was unqualified:
        #
        #   "No I wouldn't summarize any of those documents. The only Admin documents we care about
        #    are the DWC claim related forms that we already summarize."
        #
        # That second sentence is the carve-out and it is already a rule: the claim forms answer
        # category 7 (`adjudication of claim|application for adjudication|compensation claim|dwc-1`)
        # and are untouched here, because a document-type match outranks an administrative one.
        #
        # A DIRECT answer, which is the strongest evidence available for a type. #134's fourteen
        # rules rest on "named verbatim in one record's exclusion list", and that file carries the
        # caveat that being excluded THERE does not prove a type is always excluded - the
        # return-to-work voucher was named on an exclusion list and the reviewers then said they DO
        # summarize it. This list was put as a question and answered as a rule.
        #
        # `medication list` is the one that reads clinical, and it rests entirely on that answer.
        # Left in deliberately rather than second-guessed: 3 titles / 4 rows / 12 pages on the box,
        # none currently summarized, so the rule buys determinism and risks nothing delivered.
        #
        # `medical referral` was on the asked list and is deliberately NOT here, because the two
        # answers CONTRADICT each other eight days apart. #233 shipped
        # `^\s*(?:patient|medical)?\s*referrals? -> 10` on 2026-09-01 from "Referral should be
        # categorized as an authorization request" - and that pattern names `medical` explicitly, so
        # this list's "I wouldn't summarize any of those" reverses it.
        #
        # (No title on the box says "medical referral", which is a fact about the DATA and
        # irrelevant to the RULE - the pattern claims the phrase regardless. A test caught that
        # distinction after I had first written the conflict off as moot.)
        #
        # The shipped rule stands and the conflict is escalated. Reversing an eight-day-old decision
        # on the more ambiguous of two direct answers would move a document OUT of a category that
        # ships, and that direction loses content invisibly.
        #
        # RESOLVED 2026-09-13: asked directly, the answer was that referrals are not summarized, so
        # the anchored referral rule in _RULES now answers 100 rather than 10 (see its comment).
        # `medical referral` still stays out of this alternation: that rule claims it.
        r"\bdemographics?\b|\bface sheet\b|\bmedication list\b|\bw-?9\b"
        r"|taxpayer identification|provider list(?:ing)?\b|confirmed delivery"
        r"|\bsubpoenas?\b|\bcover sheet\b|separator sheet\b|\battestations?\b"
        # `explanation of benefits` added 2026-12-23. An insurer's payment statement sat in the
        # same family as the invoices and billings beside it but had no rule, so the cascade
        # decided it: on the live records it filed 11 of 14 rows at 100, but TWO at category 5
        # and one at 15 - a payment statement one tick away from being summarized as a therapy
        # note. Reviewers unticked all 14 and left 13 at 100.
        r"|record chronology|\bbillings?\b|\binvoices?\b|attachment information"
        r"|\bexplanation of benefits\b",
        # A COMPANY'S AUTHORIZATION PAGE, and an AUTHORIZATION TO RELEASE records, 2026-10-19.
        # Neither had a rule, so the model picked the category, and on the live box it filed the
        # two-word "<company> Authorization" 10 or 7 on 21 of 33 rows - categories that are ticked
        # for summary by default. The reviewers unticked every one by hand: 0 of 33 ticked, 0 of 30
        # for the release/HIPAA form. And on all 63 they kept the DRAFT's category rather than
        # choosing one, so the stored 10s are the model's, left in place as the tick came off - not
        # a reviewer saying "request for authorization".
        #
        # The two-word form is ONE word and "authorization", anchored at both ends: a payer's or
        # vendor's name. It is not request-for-authorization wording, which reviewers summarize
        # (544 of 624 rows ticked) and which the RFA rule in _RULES answers 10 - a rule that
        # outranks an administrative hit regardless. The lookahead keeps clinical-intent words out,
        # and "treatment" is load-bearing: three real RFAs reached segmentation titled "Treatment
        # Authorization", one of them ticked.
        #
        # Measured before shipping, read-only, on the live box (model draft titles AND reviewer
        # titles): 29 of 8,324 distinct titles move, all from no rule to 100; 65 draft rows in 29
        # records, every one the reviewer had unticked; no RFA-worded title moves.
        r"^\s*(?!(?:treatment|prior|surgery|surgical|medication|procedure|therapy|request"
        + r"|injection|mri|dme|pharmacy)\b)[a-z0-9&'.\-]+\s+authori[sz]ation\s*$",
        r"authori[sz]ation\b.{0,60}\b(?:release|disclos\w*|hipaa)\b"
        + r"|\b(?:release|disclos\w*|hipaa)\b.{0,60}authori[sz]ation",
        _ALLERGY_OR_IMMUNIZATION_SOURCE,
        _DEPOSITION_PAPERWORK,
        # A TRANSMITTAL, and a LETTER TO OR FROM someone, 2026-12-11. A reviewer: a claims
        # administrator's transmittal and the requests or questions an insurer or an attorney sends
        # are "not get summarized - category 100". Neither had a rule, so the model decided each
        # one - mostly 100, but 13 when the letter was to an evaluator ("Letter to Dr. <name>",
        # "Letter to Agreed Medical Evaluator"), and on our model it can answer anything.
        #
        # A transmittal OF a named document ("Letter - Transmittal of AME Reports") and a review
        # decision's transmittal ("... Transmittal - Modified Determination") are left alone:
        # reviewers kept the three they saw ticked. "Transmittal letter" was already above.
        #
        # Measured read-only on the live box (2026-12-11), the newest draft of every finished
        # record against the reviewer's final row: the transmittal rule changes 231 rows and the
        # letter rule 139, and reviewers had left every one unticked (none ticked); 17 of them had
        # been answered 13 by the evaluator rule. A letter that names a document ("Letter to
        # Patient - Lab Results") or a study ("Letter from Dr. X - MRI") keeps that answer:
        # document beats wrapper, as everywhere in this list.
        _TRANSMITTAL,
        _LETTER_TO_OR_FROM,
        # AN EMAIL'S SUBJECT LINE, and an employer's WORKABILITY FORM, 2026-12-17. The senior
        # reviewer's error log, on two emails our model filed 13 ("... (AME 12/18/2026)" in the
        # subject): "This is an email, not a QME/AME evaluation ... Emails go in Category 100".
        # The email alternation above needs the title to open with "email", so a subject line
        # ("Fw: ...", "RE: ...", "<claim number> Fw: ...") was decided by its words - here the
        # evaluator token. And: "This is an employer workability form, not a medical report. The
        # other copies of the same form in this record ... were correctly put in Category 100." A
        # title that names a document ("Fw: QME Report") is a document's cover and stands down
        # like every pattern here. On the live box the 5 subject-line rows and the 1 workability
        # row were already 100 and unticked: these make the answer the same on both models.
        r"^\s*(?:[a-z0-9#-]+\s+)?(?:fw|fwd|re)\s*:",
        r"\bworkability\b|\bwork ability form\b",
    )
)

# QME / AME LETTERS AND NOTICES, answered 2026-10-30: "The QME/AME letters at the beginning of the
# record we don't need summarized, only the actual QME/AME reports."
#
# A title naming the evaluator AND a letter or notice word, within a bounded gap either way round.
# Kept out of _ADMIN_RULES because it carries an exclusion the tuple cannot express: a title that
# also names an evaluation, a re-evaluation, a supplemental or a deposition reads as the evaluator's
# own document, so this rule stands aside and rule 13 (or 12, or 9) keeps it. "Report" needs no
# entry: _DOCUMENT_NOUN already stands every administrative rule down on it, so "QME Report Cover
# Letter" stays 13 by the document-beats-wrapper principle.
#
# "Panel" counts only AFTER the evaluator ("QME Panel", "Request for QME Panel" - the list of three
# doctors a party is sent). Before it, "Panel QME" is the evaluator's own name, and the first draft
# of this rule moved "Initial ... Consultation - Panel QME with Review of ... Records", a report the
# reviewer ticked as 13, to category 2.
#
# Measured before shipping, read-only, on the live box (draft and reviewer titles): 77 distinct
# titles move, all from 13 to 100, and no report title moves. On finished records reviewers had
# unticked 166 of their 174 rows. Titles that also name an evaluation ("QME Re-Evaluation Letter")
# stay 13 by the exclusion, and reviewers untick most of those too; they are left for a measured
# second step rather than taken on a guess.
_EVALUATOR_PAPERWORK_WORDS = (
    r"letters?|notices?|notifications?|appointments?|(?:re)?schedul\w*|cancel\w*|cover"
    r"|correspondence|objections?|requests?|declarations?"
)
_EVALUATOR_PAPERWORK = re.compile(
    rf"\b(?:qme|ame|pqme)\b.{{0,60}}\b(?:{_EVALUATOR_PAPERWORK_WORDS})\b"
    rf"|\b(?:{_EVALUATOR_PAPERWORK_WORDS})\b.{{0,60}}\b(?:qme|ame|pqme)\b"
    r"|\b(?:qme|pqme)\s+panels?\b"
)
_EVALUATOR_OWN_DOCUMENT = re.compile(
    r"\b(?:re-?)?evaluations?\b|\breports?\b|supplement|\bdeposition"
)

# An evaluator's PRELIMINARY REPORT FORM - the title that is nothing but the form's heading:
# "Preliminary Report IME", "Preliminary Report AME/QME", "QME Preliminary Status Sheet". The
# evaluator is required on one side; see its entry in _RULES for the measurement.
_EVALUATOR_TOKEN = r"(?:qme|ame|pqme|ime)"
_EVALUATORS = rf"{_EVALUATOR_TOKEN}(?:\s*/\s*{_EVALUATOR_TOKEN})?"
_PRELIMINARY_FORM = r"prelim\w*\s+(?:report|status(?:\s+(?:report|sheet))?)"
_EVALUATOR_PRELIMINARY_FORM = (
    rf"^\s*{_EVALUATORS}\s*[-:,]?\s*{_PRELIMINARY_FORM}\s*$"
    + rf"|^\s*{_PRELIMINARY_FORM}\s*(?:[-:,(]\s*)?{_EVALUATORS}\s*\)?\s*$"
)


# A HEALTH INSURANCE CLAIM FORM - the CMS-1500 a provider bills on (the "HCFA" form, its older
# name) and the hospital's UB-04 / UB-92. See its entry in _RULES for the measurement.
_HEALTH_INSURANCE_CLAIM_FORM = (
    r"\bhealth\s+insurance\s+claim\b|\bcms[\s-]?1500\b|\bhcfa\b|\bub[\s-]?0?4\b|\bub[\s-]?92\b"
)

# The appeals board's NOTICE OF APPLICATION - see its entry in _RULES.
_NOTICE_OF_APPLICATION = r"\bnotice\s+of\s+application\b"

# A shockwave treatment's own report or note (not a request for one, not lithotripsy) - see its
# entry in _RULES.
_SHOCKWAVE_REPORT = (
    r"^(?!.*(?:lithotrip|\brfa\b|request for authorization))(?=.*(?:shock\s?-?\s?wave|\beswt\b))"
    + r".*\b(?:procedures?|reports?|therapy|treatments?|soap|notes?|sessions?)\b"
)

# EYE, DENTAL AND PSYCH RECORDS, left out unless an evaluator wrote them - see their entry in
# _RULES.
# Each specialty's own words. "Dental" stands alone as a word ("accidental" and "incidental" hold it
# too), and OCT is the eye scan, not the month: no number just before or after it.
_EYE_WORDS = (
    r"ophthalm|\boptom|\boptic(?:al)?\b|\beyes?\b|\bretina(?:l)?\b|\bvision\b"
    + r"|\bvisual\s+(?:field|acuity)|\bfundus|glaucoma|cataract|\bocular\b"
    + r"|(?<!\d)(?<!\d[\s/-])\boct\b(?![.,\s/-]*\d)"
)
_DENTAL_WORDS = r"\bdental\b|\bdentist|\bdds\b|\bdmd\b|orthodont|periodon|endodon|\boral\s+surg"
_PSYCH_WORDS = (
    r"psychiatr|psycholog|psychotherap|psychometric|neuropsych|\bpsych\b"
    + r"|\bmental\s+health\b|\bbehavioral\s+health\b|\blcsw\b|\bmft\b"
)
# What keeps such a title with the rules after this one: an evaluator's report or its supplemental
# ("Comprehensive Medical-Legal Psychiatric Evaluation" is how a QME titles the report even when the
# title does not say QME), a deposition, a workers' compensation claim form, and a study of another
# part of the body ("<facility> Eye Imaging - MRI of the Knee").
_SPECIALTY_KEPT = (
    r"\b(?:qme|ame|pqme)\b|panel\s+qualified|qualified\s+medical|agreed\s+medical"
    + r"|independent\s+medical|medical[\s-]*legal|evaluator|supplement|depos|transcript"
    + r"|application\s+for\s+adjudication|claim\s+form|\bdwc\b"
    + r"|\bmri\b|\bct\b|x-?\s?rays?\b|radiograph|ultrasound|arthrogra|\bemg\b|\bncv\b"
    + r"|nerve\s+conduction"
)
_SPECIALTY_LEFT_OUT = (
    rf"^(?!.*(?:{_SPECIALTY_KEPT}))(?=.*(?:{_EYE_WORDS}|{_DENTAL_WORDS}|{_PSYCH_WORDS}))"
)

# A FUNCTIONAL CAPACITY EVALUATION (FCE) itself - not a request, order, referral, prescription,
# authorization, schedule, letter, notice or form about one (see its entry in _RULES).
_FCE_PAPERWORK = (
    r"\brfa\b|request|order|referr|prescri|authori[sz]|schedul|appointment|letter|notice|\bform\b"
)
_FUNCTIONAL_CAPACITY_EVALUATION = (
    rf"^(?!.*(?:{_FCE_PAPERWORK}))(?=.*(?:functional\s+capacit|\bfce\b))"
)


def _evaluator_paperwork(text: str) -> bool:
    """Is this lowercased title a letter or notice ABOUT a QME/AME rather than their report?"""
    return bool(_EVALUATOR_PAPERWORK.search(text)) and not _EVALUATOR_OWN_DOCUMENT.search(text)


def is_allergy_or_immunization(title) -> bool:
    """Does ``title`` name an allergy list or record, or an immunization or vaccine record?

    The administrative rule's own pattern, asked on its own by the one-entry-per-date review action
    (`services/date_entries.py`), which never folds such a row into a date's entry."""
    return bool(_ALLERGY_OR_IMMUNIZATION.search((title or "").lower()))


# The one rule that fires on a MENTION of the evaluator rather than on a document type. A cover
# letter or an appointment notice about an AME says "AME" too, so this category alone does not
# outrank an administrative match - any other rule does.
_EVALUATOR_MENTION = "13"

# Document types that OUTRANK a bare evaluator mention, even with no administrative rule in play.
# Rule 13 sits near the top of _RULES and first-match-wins, so before this "AME Deposition
# Transcript" answered 13 rather than 9 - a transcript of the AME being QUESTIONED, filed as the
# AME's own report and summarized with the evaluation prompt, which asks for diagnoses, causation
# and apportionment that a transcript does not carry.
#
# Deliberately an explicit SET rather than moving rule 13 down the list. Reordering cannot express
# this: rules 1 and 2 sit ahead of these four, so any position that lets a deposition win also lets
# "progress report" and "permanent and stationary" win - and those legitimately describe the
# evaluator's OWN report ("AME Permanent and Stationary Report" is 13, not 2).
#
# 2026-08-18: decided in-house, NOT confirmed with eData. Reversible - drop an id to restore the
# previous answer for that shape.
_EVALUATOR_YIELDS_TO = frozenset({"3", "8", "9", "14"})  # imaging, operative, deposition, lab

# The same shape one rule lower down, and the same remedy. "follow-up" describes a VISIT'S PLACE IN A
# COURSE OF CARE, not a document type - a study, an operative report or a lab panel can each be a
# follow-up - but the token sits unqualified in the category-1 rule at index 7, ahead of imaging (9),
# operative (10), deposition (11) and laboratory (16). First match wins, so "Follow-Up MRI of the
# Lumbar Spine" answered 1, short-circuited before the embedding and LLM stages, and came back
# confidence='high' with needs_review False. The row is then summarized with the PR-2 treating prompt
# instead of the diagnostic one, and nothing flags it.
#
# Identical to the two defects this file has already fixed: `laborator` living in rule 3, which
# summarized a metabolic panel with the diagnostic prompt, and "Radiology Order" matching `radiolog`,
# an order FOR a study classified as the study itself.
#
# Withheld ONLY when follow-up is the sole reason category 1 matched. "Office Visit Follow-Up MRI"
# and "Progress Note - MRI Lumbar Spine" still answer 1, because those titles name a treating visit
# outright - the guard reads the REASON the rule fired, not merely that it did.
#
# MEASURED before shipping, on all 1,478 distinct titles on the box: ZERO change their answer, and
# zero titles carry a follow-up token beside a modality token at all. So this is a statement of
# intent for the day a title carries both, not a fix for observed loss - the same footing as the
# order-versus-imaging precedence in #151. The alternative, qualifying the token so it only matches
# "follow-up visit"/"follow-up appointment", was measured too and REJECTED: it moved 4 real titles
# from 1 to no-rule-at-all, spending live content to fix nothing.
_FOLLOWUP_MENTION = "1"
_FOLLOWUP_TOKEN_SOURCE = r"follow ?-? ?up"
_FOLLOWUP_TOKEN = re.compile(_FOLLOWUP_TOKEN_SOURCE)

# Rule 1's treating-visit synonyms, WITHOUT the position-in-care token. Rule 1 is built from these
# two constants below, so "the category-1 rule minus that token" is now literally true rather than
# maintained by hand.
#
# It used to be a second copy of the same list, and the comment here said "THIS LIST AND RULE 1 ARE
# A PAIR AND MOVE TOGETHER. Nothing but this comment enforces it" - which was accurate, and the pair
# had already drifted TWICE: `work status` arrived in rule 1 in #146 and `activity status` in #195,
# and neither reached the copy on its own. The cost is silent, and shows only on a title carrying
# BOTH a follow-up token and a modality, which is why no test caught either:
#
#     Work Status Report Follow-Up MRI          -> 1
#     Activity Status Report Follow-Up MRI      -> 3      the same document, two answers
#
# The second was caught by @adrian-g on review rather than by the code. One source removes the class
# of defect instead of re-synchronising the copy a third time.
_TREATING_VISIT_TOKENS = (
    r"\bpr-?2\b|progress report|progress note|office visit|work status|\bactivity status\b"
    r"|\bdisability status\b"
)
_TREATING_VISIT_WITHOUT_FOLLOWUP = re.compile(_TREATING_VISIT_TOKENS)
_FOLLOWUP_YIELDS_TO = frozenset({"3", "8", "9", "14"})  # imaging, operative, deposition, lab

# The request-for-authorization rule's tokens. One source, because `treating_report_with_
# authorization` below asks whether THIS rule is why a title answered 10.
_AUTHORIZATION_SOURCE = r"\brfa\b|request for authorization"
_AUTHORIZATION = re.compile(_AUTHORIZATION_SOURCE)

# A primary treating physician's report that also carries a request for authorization (the two
# rules after rule 1): the PTP named, a word naming the report, and the RFA.
_PTP_NAMED_SOURCE = r"primary treating|\bptp\b"
_TREATING_REPORT_WORD = (
    r"\b(?:re-?evaluation|re-?eval|evaluation|report|progress|follow-?up|visit|exam(?:ination)?)\b"
)
_PTP_REPORT_WITH_RFA = (
    rf"^(?=.*(?:{_AUTHORIZATION_SOURCE}))(?=.*(?:{_PTP_NAMED_SOURCE}))"
    + rf"(?=.*{_TREATING_REPORT_WORD})(?!.*\binitial\b)"
)
_PTP_INITIAL_WITH_RFA = (
    rf"^(?=.*(?:{_AUTHORIZATION_SOURCE}))(?=.*(?:{_PTP_NAMED_SOURCE}))(?=.*\binitial\b)"
)
# A primary treating physician's FIRST evaluation - initial, medical-legal, comprehensive or
# complex, as an evaluation, a report, a consultation or an examination - and not a
# re-evaluation, a follow-up or a progress report (see its entry in _RULES).
_NOT_A_FIRST_EVALUATION = r"re-?\s?eval|reeval|follow.?up|progress|\bpr-?2\b|supplement"
_PTP_FIRST_EVALUATION = (
    rf"^(?!.*(?:{_NOT_A_FIRST_EVALUATION}))"
    + rf"(?=.*(?:{_PTP_NAMED_SOURCE}))(?=.*\b(?:initial|medical.?legal|comprehensive|complex)\b)"
    + r".*\b(?:evaluations?|reports?|consultations?|examinations?)\b"
)
# A COMPLEX evaluation, whoever wrote it - not a re-evaluation or follow-up, not an evaluator's
# report, and not complex regional pain syndrome, which names a diagnosis (see its entry in
# _RULES).
_COMPLEX_EVALUATION = (
    rf"^(?!.*(?:{_NOT_A_FIRST_EVALUATION}"
    + r"|\b(?:qme|ame|pqme)\b|qualified|agreed|complex\s+regional))"
    + r".*\bcomplex\b.*\bevaluations?\b"
)
# A treating doctor's INITIAL evaluation that names an orthopedic surgeon, a surgeon or a physician
# but not the primary treating physician (see its entry in _RULES).
_INITIAL_TREATING_EVALUATION = (
    rf"^(?!.*(?:{_NOT_A_FIRST_EVALUATION}"
    + r"|\b(?:qme|ame|pqme|ime)\b|qualified|agreed|independent|therap|chiropract|acupunct|psych))"
    + r"(?=.*\binitial\b)(?=.*\b(?:orthop\w*|surgeons?|surgical|spine|physicians?)\b)"
    + r".*\b(?:evaluations?|reports?|consultations?|examinations?)\b"
)
# A therapy PRESCRIPTION, REFERRAL OR ORDER, not a therapist's own note (see its entry in _RULES).
_THERAPY_PAPERWORK = (
    r"^(?!.*(?:\brfa\b|request for authorization|eval|note|progress|report|visit|treatment"
    + r"|daily|soap|plan of care|discharge|initial|summary|session))"
    + r"(?=.*(?:physical therapy|occupational therapy|chiropract|acupunct|\bpt\b|\bot\b))"
    + r"(?=.*(?:prescri|referr|\borders?\b))"
)
# An evaluator's report written out in full ("Qualified Medical Evaluation", "Agreed Medical
# Evaluator") - see the supplemental rule in _RULES.
_SPELLED_EVALUATOR = r"(?:qualified|agreed)\s+medical\s+evaluat"

# A prescription, or an order for a named study (the ORDERS AND PRESCRIPTIONS rule below).
_ORDERS_SOURCE = (
    r"\bprescriptions?\b"
    + r"|\b(?:lab|laboratory|imaging|radiolog\w*|x-? ?ray|mri|ct|ekg|ecg|emg|ncs)\s+orders?\b"
    + r"|\borders?\s+for\s+(?:an?\s+)?(?:lab|laboratory|imaging|radiolog\w*|x-? ?ray|mri|ct)\b"
)

# A physical therapist's visit named "PT" or "P.T." with a visit word, and no prothrombin-time lab
# word (the "PT" rule below rule 5). Lowercase, like every rule: `match_rules` lowercases the title.
_PT_LAB = r"\binr\b|\bptt\b|protime|prothrombin"
_PT_VISIT = (
    rf"^(?!.*(?:{_PT_LAB}))(?=.*(?:\bpt\b|\bp\.t\.))"
    + r"(?=.*(?:note|eval|progress|treatment|visit|daily|initial|discharge|soap"
    + r"|plan of care|report))"
)

# A title that is ONLY the position-in-care token. A category-1 rule that does not match this
# answers 1 for some other reason, which is what `_answered_for_another_reason` asks.
_FOLLOWUP_ONLY = "follow-up"

# Words that name a DOCUMENT rather than the paperwork wrapped around it. The segmenter is told to
# fold a cover sheet into the document it travels with and to title the record from the visible
# header (services/gemini.py), so "Cover Letter - AME Report" is one record containing a report.
# When a title names a document like this, the administrative rules stand down and the normal
# cascade decides - including the embedding + LLM stages for report types no rule covers.
# "records" is deliberately absent: "Schedule of Records" and "Cover Letter - Submission of Medical
# Records" are paperwork about records, not records.
_DOCUMENT_NOUN = re.compile(
    r"\b(report|transcript|notes?|study|scan|imaging|x-? ?ray|chart|questionnaire|results?)\b"
)

# The one shape where a document noun names what the paperwork is ABOUT rather than what the pages
# ARE: "...Declaration of Service OF Medical - Legal Report". The noun is the object of the service,
# so _DOCUMENT_NOUN must not stand the administrative rule down for it. This is the case pinned
# xfail in #119 as needing a decision.
#
# Anchored on the trailing "of" and nothing wider, because a real evaluation genuinely DOES travel
# with a service page - "QME Report - Proof of Service" and "Panel QME Report with Declaration of
# Service" are category 13 and pinned as such in the suite. Word order is the whole distinction:
# paperwork-first with the document as its grammatical object, versus document-first with the
# paperwork attached. A broader test (treating every declaration as standalone) was written and
# measured first; it broke both of those pinned titles, which is what narrowed it to this.
#
# 2026-08-18: decided in-house, NOT confirmed with eData.
_PAPERWORK_ABOUT_A_DOCUMENT = re.compile(
    # NOT widened to cover emails, and the attempt is worth recording because it looked right.
    #
    # 2026-08-31 a real record delivered `Email - QME Report/records` as category 13 - summarized
    # with the evaluation checklist - and adding `^\s*e-?mails?\b` here fixes exactly that: the
    # `_DOCUMENT_NOUN` valve stops standing the administrative rule down on the word "Report", so
    # the email stays 100.
    #
    # It also breaks `test_evaluation_reports_survive_their_cover_page`, which pins
    # "Email Correspondence - QME Report" at 13 on purpose. That pin is the document-beats-wrapper
    # principle, and the title alone cannot separate the two readings: an email COVER PAGE on a
    # 40-page QME report, and a 2-page email ABOUT one, are the same string.
    #
    # The pin wins. SS15.7 measured this valve over 2,874 rows and found ZERO confirmed cases of a
    # real clinical document lost to a wrapper, and content hidden inside another record is never
    # surfaced again while a wrongly-kept email is visible to the reviewer. One observed row does not
    # buy reintroducing that risk. The row is reported instead.
    r"\b(declaration|proof|certificate) of (service|mailing) of\b"
)

# The return-to-work voucher, as ONE pattern requiring BOTH tokens in either order with a bounded
# gap. Used once, by the category-1 rule below.
#
# THE DESTINATION IS 1, NOT 100, and that was the answer coming back rather than our guess. The
# document is a form that travels with an evaluation packet, and the first reading here was that the
# reviewers exclude it: the 229-page record's excluded-pages list names it verbatim, and neither that
# report nor the 420-page one has an entry on its date. Asked directly on 2026-08-21, the answer was
# the opposite - they DO want it summarized, and mostly as a treating report. Where it arrives as its
# own document they summarize it separately, and where it arrives behind a report they merge the two,
# which is a boundary decision a category rule cannot express and the reviewer already makes by hand.
# So the rule takes the common case.
#
# NO LONGER PROVISIONAL. Confirmed by Adam 2026-08-24, asked directly: "I think it's easiest just to
# have them under the PR-2 category, unless we want to make an entirely new category. The PR-2
# category should have the right prompts to properly summarize the Return to Work reports." So 1
# stands, and the reason it stands is the prompt rather than the form's resemblance to a PR-2.
#
# BOTH TOKENS ARE REQUIRED, and that is the whole precision of it. `return[- ]to[- ]work` alone
# matches two real titles that are clinical documents in their own right - one category 1, one
# category 5 (physical therapy), one page each, both delivered - and claiming them for 1 would move
# the therapy note out of the category its own prompt is written for. `voucher` alone would match an
# evaluation that merely discusses one. Measured over every title on the box: 4 carry both tokens, 2
# carry only return-to-work, 0 carry only voucher, and 0 of any of them mention an evaluator.
#
# Either order, and the gap is BOUNDED rather than `.*`: an unbounded gap inside an alternation is
# the shape a ReDoS check flags, and 40 characters is far more than the observed " & " needs.
# The slip that SCHEDULES something, not the something - see its entry in `_RULES`.
_APPOINTMENT_SLIP = r"\bappointments?\s+(?:confirmations?|reminders?|notices?)\b"

_RETURN_TO_WORK_VOUCHER = (
    r"return[- ]to[- ]work\b.{0,40}\bvoucher\b|\bvoucher\b.{0,40}return[- ]to[- ]work"
)

# A treating doctor's report on how the work injury stands - see its entry in `_RULES`. The
# "status" word is what makes it this document and not the DOCTOR'S FIRST REPORT of
# occupational injury (form 5021), which is category 2 and never carries it.
_OCCUPATIONAL_INJURY_STATUS = (
    r"^(?!.*\bfirst report\b)(?=.*\boccupational\b)(?=.*\binjur)"
    r"(?=.*\bstatus\b)(?=.*\b(?:report|note|form|update)\b)"
)

# Two types the #134 note named alongside it get NO rule, and that is measured rather than an
# omission: every observed row of both already answers 100 through the cascade - three distinct
# titles for "Interdisciplinary Notes", one for "Transmittal Note" - so neither is costing content
# and neither has earned a rule that would also skip the review flag.

# Ordered high-precision rules; first match wins. Specific categories precede the categories they
# could be confused with (e.g. supplemental QME/AME -> 12 before QME/AME -> 13).
_RULES: tuple[tuple[re.Pattern, str], ...] = tuple(
    (re.compile(pattern), category)
    for pattern, category in (
        # A REQUEST for a supplemental report is paperwork, not the report. Adam 2026-08-24: "The
        # letter requesting a supplemental can probably be skipped, as we are more concerned about the
        # supplemental report itself." Before this it answered 100 twice and 12 twice on four
        # occurrences - the same document type filed as the very report it is asking someone to write.
        #
        # DIRECTIONAL, and that is the whole safety of it: the request token must come BEFORE
        # `supplement`, within a bounded gap. "Supplemental Report in Response to Your Request" is the
        # actual report and carries the same two words in the other order, so an undirected pattern
        # would send a real medical-legal supplemental to 100 and drop it from the deliverable
        # entirely. That is the expensive direction of this mistake, so the pattern refuses it.
        #
        # Sits above rule 12 because 12 matches on `supplement` plus an evaluator token, which a
        # request for a QME supplemental also carries.
        (r"\b(?:request for|letter requesting|requesting)\b.{0,30}\bsupplement", "100"),
        # AN EVALUATOR'S PRELIMINARY REPORT FORM, 2026-12-09. The blank status sheet a records
        # request asks the examining doctor to fill in and send back after the exam ("Preliminary
        # Report IME - Comprehensive narrative report to follow"). It travels with the letter, so it
        # is paperwork, not a report - but "report" stands every administrative rule down
        # (_DOCUMENT_NOUN), and the bare evaluator token answered 13, ticked for summary. "IME" is
        # no evaluator token of rule 13, so that form was left to the model, which filed it 13 too.
        #
        # Measured read-only on the live box over all 16,439 distinct titles (draft and reviewer
        # rows). Any title naming a preliminary report and an evaluator (QME, AME, PQME or IME):
        # 36 reviewed rows, 33 unticked by the reviewer and 3 ticked - those 3 under rarer, longer
        # titles further into their records (a previous evaluator's filled-in form, it seems). So
        # the rule claims only a title that IS the form's heading - "Preliminary Report" (or
        # "Preliminary Status") with the evaluator before or after it and nothing else: 28 of the
        # 33 unticked rows, 1 ticked. The frequent titles are all of that shape ("Preliminary
        # Report AME/QME", "... QME", "... IME"), every one unticked on every row.
        #
        # The evaluator is required: a bare "Preliminary Report" can be a radiologist's preliminary
        # read, and "Preliminary Treatment and Disability Information" is a treating doctor's form
        # the reviewers summarize. An ultrasound's "US Preliminary Report" is a study.
        #
        # Above rules 12 and 13, which would answer the evaluator token first.
        (_EVALUATOR_PRELIMINARY_FORM, "100"),
        # A HEALTH INSURANCE CLAIM FORM, 2026-12-11 (a reviewer: "AI is highlighting Health
        # Insurance Claim Form which we don't need"). A provider's bill, not a record of care: no
        # rule named it, so the model filed it, mostly 7 - a category ticked for summary - beside
        # the workers' compensation claim forms, which reviewers do summarize.
        #
        # Measured read-only on the live box over the newest draft of every record and every
        # reviewer title (16,730 distinct titles): 22 titles move, all from no rule to 100, on 408
        # draft rows - 277 filed 7 by the model, 2 filed 13, the rest 100. Reviewers left 382 of
        # them unticked; the 22 they ticked never got a summary. A DWC-1 claim form keeps rule 7:
        # it does not name these forms.
        #
        # Placed this early so a bill that also names the service it bills ("... - Physical
        # Therapy") is still the bill: no title on the box does that today, so the order moves
        # nothing measured.
        (_HEALTH_INSURANCE_CLAIM_FORM, "100"),
        # THE APPEALS BOARD'S NOTICE OF APPLICATION, 2026-12-11. A reviewer: "They don't summarize
        # notice of application - category 100." The notice the board sends that an application
        # was filed is not the application, which reviewers do summarize (rule 7 below: "The only
        # Admin documents we care about are the DWC claim related forms"). No rule named it, so
        # the model filed it beside the application, 7, ticked for summary. Above rule 7, which a
        # "Notice of Application for Adjudication of Claim" would otherwise match. Measured on the
        # live box: one such row on a finished record, filed 7, re-filed 100 and unticked by the
        # reviewer.
        (_NOTICE_OF_APPLICATION, "100"),
        # A REQUEST FOR A SUMMARY RATING DETERMINATION, and the EMPLOYEE'S DISABILITY QUESTIONNAIRE,
        # 2026-12-17. The senior reviewer's error log: both are legal forms sent with a referral
        # packet, "not a medical record, and does not need to be summarized"; "Mentioning 'QME
        # Report' in a form or cover-sheet title does not make the page a Category 13 evaluation".
        # The rating request names the evaluator's report, so the evaluator rule answered 13, and
        # "report" and "questionnaire" are document nouns that stand every administrative rule down
        # (_DOCUMENT_NOUN) - so these are document-type rules, above the evaluator rules.
        #
        # Measured read-only on the live box (2026-12-17), finished records: reviewers left 52 of
        # the 56 rating-request rows and 69 of the 71 questionnaire rows they kept as their own
        # unticked.
        (r"\bsummary rating\b|\bdisability questionnaire\b", "100"),
        (r"supplement\w*.{0,40}\b(qme|ame|pqme)\b|\b(qme|ame|pqme)\b.{0,40}supplement", "12"),
        # A SUPPLEMENTAL REPORT THAT SPELLS THE EVALUATOR OUT, 2026-12-17. The rule above needs the
        # QME/AME/PQME token, so "Supplemental Orthopaedic Panel Qualified Medical Evaluation
        # Report" matched no rule, and the model filed it 13. The senior reviewer's error log: "The
        # title specifically says 'Supplemental' ... so it is a supplemental report, not an
        # evaluation."
        # A letter, notice or request about one is paperwork (`_EVALUATOR_PAPERWORK_WORDS`).
        #
        # Measured read-only on the live box (2026-12-17), every finished record's newest draft
        # against the reviewer's final row at the same start: 50 distinct titles move to 12 (39
        # from no rule, 11 from 13). Of the moved rows reviewers kept as their own, 67 were filed 12
        # and 7 kept 13 (titles saying "Supplemental Report" all the same).
        (
            rf"^(?!.*\b(?:{_EVALUATOR_PAPERWORK_WORDS})\b)(?:.*supplement\w*.{{0,60}}"
            + rf"{_SPELLED_EVALUATOR}|.*{_SPELLED_EVALUATOR}\w*.{{0,40}}supplement)",
            "12",
        ),
        (r"\b(qme|ame|pqme)\b|qualified medical evaluator|agreed medical evaluator", "13"),
        # Category 15 added 2026-08-21, answered by Adam. PLACEMENT IS THE DESIGN: after the
        # evaluator rules (a QME report discussing a utilization review is still the evaluation) and
        # before every clinical modality rule below (a determination ABOUT an MRI request is a
        # determination, not an MRI report; the same for physical therapy and progress reports).
        #
        # It sits above 10 deliberately too, even though no observed title contains both - measured
        # over every row on the box, zero utilization-review titles also say "RFA" or "request for
        # authorization", so the order decides nothing today and states the intent for the day a
        # title carries both. 10 is the treating physician ASKING; this is the answer coming back.
        #
        # Before this, these landed in 10 twelve times, 100 four times, 3 three times and 5 twice -
        # one document type answered four different ways, and on the one reviewed copy a human put
        # four identical documents into three different categories.
        (r"utilization review|independent medical review|\bimr\b", "15"),
        # EYE, DENTAL AND PSYCH RECORDS, 2026-12-14. The senior reviewer: "eye (Optometry,
        # Ophthalmology) as well as dentistry and psych (psychology or psychiatric) can all be left
        # out unless they are QME/AME." So a title naming one of these specialties answers 100, left
        # out of the summary, before any rule that would file it a visit (1), a study (3), a request
        # (10) or a treating report (2).
        #
        # An evaluator's report stays: a title naming QME, AME, a panel or agreed medical
        # examination, a medical-legal evaluation or a supplemental report is left to the rules
        # below and the model. So is a deposition, a claim form and a study of another part of the
        # body. Below the utilization review rule: a determination about psych treatment is still a
        # determination.
        #
        # Measured read-only on the live box (2026-12-14) over every stored title: 143 distinct
        # titles move, all to 100 - 96 from no rule, 30 from 1, 9 from 10, 6 from 2, 2 from 14 -
        # and no title naming an evaluator moves. On finished records the newest drafts hold 258
        # such rows; reviewers kept 229 as rows of their own and had ticked 107 of them, so
        # before this answer they summarized these specialties about as often as not. Words
        # measured and left out: "psychosocial" (a section of a therapy or hospital note,
        # joined into it by reviewers), "maxillofacial" (a face CT, not dentistry), "counsel".
        (_SPECIALTY_LEFT_OUT, "100"),
        # A FUNCTIONAL CAPACITY EVALUATION, 2026-12-14. The senior reviewer: "Functional Capacity
        # Evaluations (FCE) should be classified as a category 3, usually they tend to be put under
        # category 2 or occasionally 5." No rule named it, so the model filed it 5, 2, 100 or 17.
        # Above the therapy rules, so a therapist's FCE is still the evaluation; the evaluator rule
        # above stands down for it (`_EVALUATOR_YIELDS_TO`), like any named study.
        #
        # Measured read-only on the live box (2026-12-14) over every stored title: 10 distinct
        # titles move, all from no rule to 3, on 41 draft rows in 34 finished records; of the 38
        # the reviewer kept as rows of their own, 32 were filed 3 (12 from 5, 11 from 2, 6 from 100,
        # 2 from 17, 1 from 13), 3 kept 2, 2 kept 5 and 1 kept 1. A request, referral, order or
        # letter about an FCE was left unticked every time, so the rule leaves them; a "Form" was
        # joined into paperwork; a consent was filed 3 with the evaluation. "Work capacity
        # evaluation" (2 rows, kept 2 and 100) is not claimed. 40 of the 41 rows print findings or
        # results words, so the workbench's category check for a study without findings does not
        # flag them.
        (_FUNCTIONAL_CAPACITY_EVALUATION, "3"),
        # The return-to-work voucher -> 1, asked and answered 2026-08-21. See
        # _RETURN_TO_WORK_VOUCHER above for why both tokens are required and why 1 is no longer
        # provisional.
        #
        # Placed AFTER the evaluator rules so "AME Report - Return-to-Work & Voucher" stays 13, and
        # BEFORE rule 1's own pattern for no reason that matters - the observed titles match neither
        # "progress report" nor "office visit", so this rule is what answers them either way.
        (_RETURN_TO_WORK_VOUCHER, "1"),
        # AN OCCUPATIONAL INJURY STATUS REPORT -> 1, 2026-12-23. A treating doctor's report on
        # how the work injury stands: the same family as the voucher above and as the work
        # status token in rule 1, which it misses because it says "injury status" rather than
        # "work status" or "activity status". No rule answered it, so the cascade did, and on
        # the live records it spread the same two titles over four categories - 39 rows at 1,
        # six at 2, two at 100 and two at 10. Reviewers ended with 45 of 48 at 1 and ticked 34
        # of them, so the content was reaching the letter from some rows and not from others.
        #
        # The negative lookahead on "first report" is load-bearing: the DOCTOR'S FIRST REPORT
        # of occupational injury (form 5021) is category 2, and it is the one other document
        # type whose title carries both "occupational" and "injury".
        #
        # Placed AFTER the evaluator rules, like the voucher, so an evaluator's own report on
        # the same subject keeps 13.
        (_OCCUPATIONAL_INJURY_STATUS, "1"),
        # A THERAPY PRESCRIPTION, REFERRAL OR ORDER, 2026-12-17 - not a therapist's own note. The
        # therapy rule below answered 5 on the discipline's name, ticked for summary. The senior
        # reviewer's error log, on "Physical Therapy Prescription" (a therapy clinic's referral
        # form): "Prescriptions are not needed in the MRR and can be excluded ... identification
        # should exclude prescriptions as a rule" - as he answered for prescriptions on 2026-11-05
        # and for referrals on 2026-09-13. A title that also names an evaluation, a note, a report,
        # a visit, a treatment, a session or a plan of care is the therapist's document and keeps 5;
        # an RFA for therapy is a request for authorization.
        #
        # Measured read-only on the live box (2026-12-17), finished records: 41 distinct titles move
        # from 5. Of the 60 rows reviewers kept as their own, they had ticked 33 and left 27
        # unticked - so this follows the instruction, not the habit, which was split.
        (_THERAPY_PAPERWORK, DEFAULT_ID),
        # `shock[- ]?wave (therapy|treatment)` and `functional improvement` added 2026-08-20, both
        # answered by the eData reviewers who write these reports by hand - the first document-type
        # question we have asked them and had answered, rather than decided in-house.
        #
        # Extracorporeal Shockwave Treatment Report (an M.D. at a pain management practice) -> 5, and
        # Functional Improvement Measurements (an L.Ac.) -> 5. Both were answered 100 by the cascade
        # and 100 is unchecked for summarization, so all five occurrences reached no deliverable: four
        # 7-page shockwave reports and one 14-page measurement sheet, 42 pages in total.
        #
        # The shockwave half is independently confirmed: on the reviewed copy of that record the
        # reviewer changed all four rows from 100 to 5 by hand. The measurement sheet is NOT - the
        # reviewer put those same 14 pages in 3 (diagnostic studies and imaging) on his copy. eData's
        # answer is taken as authoritative here because 3 requires a study "reported as an image or a
        # tracing", which a measurement sheet is not, and because the author is an acupuncturist. The
        # disagreement is recorded rather than hidden; it is one row, and it is the kind of thing to
        # re-ask if it recurs.
        #
        # `therapy|treatment` is REQUIRED after the wave, and that is the whole precision of this
        # rule: extracorporeal shock wave LITHOTRIPSY is a urology procedure for kidney stones and
        # shares the first three words. A bare `extracorporeal shock ?wave` was measured first and
        # matched a constructed lithotripsy title, so it was narrowed to this. The narrowing also
        # leaves alone the one real row (user 4, 7 pages) that says shockwave with no therapy or
        # treatment word and sits at category 1 - no human has ruled on that one, so nothing here
        # moves it.
        #
        # `occupational therapy|\bot\b progress` added 2026-11-05. "Occupational Therapy Progress
        # Note" and "OT Progress Note" fell to rule 1 on their "progress note", and reviewers
        # re-filed every such row 5: 22 of 22 on the live box, 2 of 2 on our model's records. Of all
        # finished rows titled occupational therapy, 59 of 66 (live) and 11 of 12 (ours) ended in 5.
        # NOT a bare `\bot\b` ("OT" alone is too short to trust), and a "Therapy Progress Note" that
        # names no discipline is left alone: reviewers split those 6 to category 1, 4 to 5.
        (
            r"physical therapy|occupational therapy|chiropractic|chiropractor|acupuncture"
            + r"|\bpt\b initial|pt progress|\bot\b progress"
            + r"|shock[- ]?wave (therapy|treatment)|functional improvement",
            "5",
        ),
        # A physical therapist's visit named "PT" (or "P.T."), added 2026-12-10. The rule above
        # knew "PT" only as "PT initial" and "PT progress", so "Transcription - PT Re-Eval Progress
        # Note", "Progress Notes - PT Visit" and "PT Follow-Up Note" fell to rule 1 on their
        # "progress note" or follow-up token, and reviewers re-filed them 5.
        #
        # Replayed on the live box (2026-12-10, finished records, each draft row against the
        # reviewer's final row at the same start): the rule changes the answer on 148 reviewed rows
        # and the reviewer filed 144 of them 5. Of the 23 that rule 1 answered, the reviewer
        # re-filed 20 to 5 and kept 3 at 1; the rest had no rule and were left to the model. 60
        # distinct titles on the box change.
        #
        # "PT" also means prothrombin time: "PT/INR", "PT PTT" are lab results the reviewers file
        # 14, so a title naming INR, PTT, protime or prothrombin is left to the lab rule. And "PT"
        # must stand with a visit word (note, evaluation, progress, treatment, visit, daily,
        # initial, discharge, SOAP, plan of care, report): "PT" alone, or "PT referral" from a
        # doctor, is not claimed - measured with "PT" anywhere, it took lab, paperwork and RFA rows
        # as well.
        (_PT_VISIT, "5"),
        # A SHOCKWAVE TREATMENT'S REPORT, 2026-12-11. A reviewer: "Extracorporeal shockwave
        # procedure report goes to category 5". The therapy rule above knows only "shockwave
        # therapy" or "treatment", so "Extracorporeal Shockwave Procedure Report" - the commonest
        # title, a treating clinic's report of each session - was left to the model, which filed it
        # 4 (a non-orthopedic procedure), 5, 100 or 3. A request for one (RFA) and lithotripsy (a
        # urology procedure with the same first words) are not claimed.
        #
        # Measured read-only on the live box (2026-12-11), finished records: the rule changes 81
        # draft rows; of the 67 the reviewer kept as rows of their own, 57 were filed 5, 3 left out
        # (100), 4 kept 4, 2 kept 3 and 1 kept 1. 17 distinct titles move, all from no rule.
        (_SHOCKWAVE_REPORT, "5"),
        # A PRIMARY TREATING PHYSICIAN'S FIRST EVALUATION, 2026-12-11. A reviewer, on "Primary
        # Treating Physician's Medical-Legal Evaluation and Report" filed 13: when the title names
        # the primary treating physician and an evaluation, it is a 2. Reviewers file the PTP's
        # INITIAL (or medical-legal, or comprehensive) evaluation 2, but a re-evaluation or a
        # follow-up evaluation 1 (120 of the 125 such rows they kept as their own on finished
        # records, the other 5 filed 2), so the rule claims only the first: a re-evaluation, a
        # follow-up, a progress report and a supplemental are excluded. No rule named it - rule 2
        # below knows "initial consultation", not "initial evaluation" - so the model decided it,
        # mostly 2, sometimes 13 or 1.
        #
        # Measured read-only on the live box (2026-12-11), finished records: the rule changes 70
        # draft rows; of the 60 the reviewer kept as rows of their own, 57 were filed 2 (4 of them
        # had been filed 13) and 3 kept 1. 26 distinct titles move, all from no rule. Above the
        # treating-visit rule and the two PTP-with-RFA rules, which answer an initial report 2 too.
        #
        # WIDENED 2026-12-14 on the senior reviewer's answer ("Initial reviews or things like
        # Complex/Comprehensive/Medical-Legal Evaluations I would put under category 2 ... all
        # other follow-up evaluations should be category [1]"): "complex" joins the qualifiers, and
        # a report, a consultation or an examination counts as well as an evaluation, so "Primary
        # Treating Physician's Initial Report" - the commonest such title, left to the model - is
        # a 2. Measured the same way: 51 more draft rows; of the 45 reviewers kept as their own,
        # 36 were filed 2, 8 kept 1 (4 of them one record's unticked copies of one report) and 1
        # kept 13.
        (_PTP_FIRST_EVALUATION, "2"),
        # A COMPLEX EVALUATION, 2026-12-14. The senior reviewer: "Initial reviews or things
        # like Complex/Comprehensive/Medical-Legal Evaluations I would put under category 2
        # since they are more detailed, but yes all other follow-up evaluations should be
        # category [1]." Category 2 names "Complex Orthopedic Evaluation" among its examples, but
        # no rule did, so the model filed it, often 13.
        #
        # Measured read-only on the live box (2026-12-14): 8 draft rows on finished records; of the
        # 7 the reviewer kept as rows of their own, 6 were filed 2 (5 had been filed 13) and 1 kept
        # 13. A re-evaluation, a follow-up, an evaluator's report and complex regional pain
        # syndrome are not claimed.
        (_COMPLEX_EVALUATION, "2"),
        # A TREATING DOCTOR'S INITIAL EVALUATION, 2026-12-17, the PTP not named. The senior
        # reviewer's error log, on "Specialist Transcription - Initial Orthopedic Surgeon
        # Evaluation" filed 13: "This is a treating orthopedic surgeon's initial report, not a
        # QME/AME evaluation ... Initial reports go in Category 2", as he answered on 2026-12-14.
        # The title must name an orthopedic surgeon, a surgeon or a physician: a bare "Initial
        # Evaluation" is a therapist's as often as a doctor's (reviewers filed such rows 2, 5 and
        # 13). Not a re-evaluation, a follow-up, an evaluator's report or a therapist's.
        #
        # Measured read-only on the live box (2026-12-17), finished records: 77 distinct titles
        # move to 2 (67 from no rule, 10 from 10). Of the moved rows reviewers kept as their own,
        # 75 were filed 2, 9 kept 13, 2 kept 5, 1 kept 1 and 1 kept 10.
        (_INITIAL_TREATING_EVALUATION, "2"),
        (
            r"\bpr-?4\b|permanent and stationary|\bp ?& ?s\b|maximum medical improvement"
            r"|\bmmi\b|doctor'?s first report|\bdfr\b|initial.{0,20}consultation",
            "2",
        ),
        # `work status` added 2026-08-21, answered by the reviewers directly: "In the case of Work
        # Status, we will count that as Category 1." It had NO rule, so the cascade re-decided every
        # occurrence and gave four different answers across 89 rows:
        #
        #     category 1 ..... 66 rows, 109 pages   right by luck
        #     category 100 ... 14 rows,  17 pages   dropped - 100 is unchecked for summarization
        #     category 2 ......  8 rows,  15 pages
        #     category 5 ......   1 row,   1 page
        #
        # So this recovers 17 pages and makes the other 72 rows deterministic, which is the point -
        # the same form was being answered four ways.
        #
        # `disability status` added 2026-12-29, from the senior reviewer's 22-24 December logs: a
        # treating physician's disability status slip filed 100 with Summarize off, while the same
        # form from the same doctor two months later was filed 1. "The same form gets the same
        # category each time."
        #
        # NO rule answered it, so the cascade did, and gave three answers across 177 rows:
        #
        #     category 1 ..... 85 rows      category 100 ... 71 rows      category 2 ... 19 rows
        #
        # Where it chose 100 the reviewer KEPT 100 forty-eight times and moved it to 1 nine times,
        # which read as a reason not to touch this. Asked directly, the reviewer gave the reason
        # those forty-eight look that way: "Yes these should generally be category 1, I think we
        # sometimes miss them, or on occasion they are blank so we remove them. Let's keep it as
        # category 1 by default though." A miss and a blank form are not a decision to file it 100,
        # and a blank form is a page question (is it filled in?) rather than a title one - see the
        # same log's request that a blank form not be treated as a report.
        #
        # So this ticks about 48 rows the reviewers currently leave out, knowingly, to make the
        # same form answer the same way every time.
        #
        # `activity status` added 2026-08-28, reported by Adam after testing a 207-page record.
        # `work status` is a literal token, and Concentra's form is titled "Work Activity Status
        # Report" - the word between defeats it, so the whole family fell through to the cascade:
        #
        #     3 distinct titles, 70 rows, 71 pages, NOT ONE answered by a rule
        #     the cascade's answers: 67 x category 1, 2 x category 2, 1 x category 100
        #
        # The stray 100 is the row Adam reported, and `method` (#189) names the mechanism: that row
        # is `llm-disagree` while the OTHER TWELVE occurrences in the SAME document, on the SAME
        # build, are `llm+embedding` -> 1. One form, two answers, one record, one run - which is
        # what having no rule means, and a 100 is unchecked for summarization so its page reached no
        # deliverable at all.
        #
        # `activity status` rather than `work activity status`: it matches exactly the same 3 titles
        # and 70 rows on the box, so it costs nothing measured, and it also covers "Activity Status
        # and Restrictions Report" - what the source document calls itself in its own Document Type
        # field, and therefore a title segmentation can legitimately produce. "work capacity" and
        # "work ability" are still left out: both appear on ZERO titles, so they stay guesses.
        #
        # Category 1 on the reviewers' own instruction - "In the case of Work Status, we will count
        # that as Category 1" (Adam, 2026-08-24) - and it is where 67 of the 70 already land, so this
        # makes the majority answer deterministic rather than imposing a new one.
        #
        # Rules 12, 13 and 2 all precede this one, so an evaluator's own report, a Permanent and
        # Stationary or a Doctor's First Report still wins if a title ever carries both.
        # Composed from the two constants above rather than spelled out, so the mirror used by the
        # follow-up withholding IS this rule minus that one token, by construction. Written out
        # twice, the pair drifted twice - see the note on `_TREATING_VISIT_TOKENS`.
        (rf"{_TREATING_VISIT_TOKENS}|{_FOLLOWUP_TOKEN_SOURCE}", "1"),
        # A PRIMARY TREATING PHYSICIAN'S REPORT THAT ALSO CARRIES AN RFA, added 2026-12-10. The
        # senior reviewer, on "Primary Treating Physician's Re-Evaluation Request for
        # Authorization" filed 10: "This is a PTP Progress Report (Category 1), but it also
        # includes an RFA, so it gets tricked ... Category 1 should supersede category 10." Such a
        # title carries no rule-1 token ("progress report", "PR-2"), so the authorization rule
        # below answered 10. Placed after rule 1 so every title it already claims is untouched, and
        # above the orders and authorization rules.
        #
        # The report is the primary treating physician's (or the PTP's) - required: on the live box
        # the two titles naming another treating physician that these words would take were RFA
        # forms the reviewer kept at 10. A report word (re-evaluation, evaluation, report, progress,
        # follow-up, visit, exam) names the report. An INITIAL report goes to the next rule.
        #
        # Replayed on the live box (2026-12-10, finished records, each draft row against the
        # reviewer's final row at the same start): the rule changes 22 reviewed rows from 10 and
        # the reviewer filed all 22 as 1.
        (_PTP_REPORT_WITH_RFA, "1"),
        # ... and its INITIAL report with an RFA is a comprehensive evaluation (2), as reviewers
        # file a doctor's first report: the same replay changes 27 reviewed rows from 10, and the
        # reviewer filed 26 of them 2 and 1 of them 1.
        (_PTP_INITIAL_WITH_RFA, "2"),
        # ORDERS AND PRESCRIPTIONS -> 100 (General, left out), the senior reviewer
        # 2026-11-05: "Prescriptions and lab orders I think we can leave out since they are
        # usually included in the progress/visit notes." The question named lab AND imaging
        # orders, and the reason covers both, so the rule keeps its modalities. Measured on the
        # live box's 10-19 copy (283 finished records), rows this rule matched: prescriptions
        # 105 (own row unticked 59, ticked 30, joined into a ticked visit 15), lab orders 10 (all
        # unticked), imaging and other orders 17 (unticked 8, ticked 3, inside a ticked row 5);
        # on our model's 21 reviewed records, prescriptions 20 (16 ticked by one reviewer), lab
        # orders 4 and imaging 1, unticked.
        #
        # An RFA-worded title ("RFA for Prescription", "Request for Authorization - MRI Order")
        # is a request for authorization and stays 10: the first of the two entries below
        # answers it before the second can, because the `\brfa\b` rule further down sits below
        # imaging and would let "MRI" answer 3. No title this rule matched on either copy carried
        # RFA wording.
        #
        # SUPERSEDED: until 2026-11-05 this answered 10, per the 2026-08-24 answer "All orders can
        # probably go under the RFA category", and for prescriptions "if they are on their own it's
        # probably fine to put it under the RFA category ... we can still summarize it in case it is
        # not included in the report."
        #
        # PLACEMENT ABOVE IMAGING IS THE POINT, and it is why this is a separate rule rather than
        # tokens added to the `\brfa\b` rule further down. That rule sits BELOW imaging, so "Radiology
        # Order" matched `radiolog` and answered 3 - an order FOR a study classified as the study
        # itself, and then summarized with the diagnostic prompt against a page that contains no
        # findings. Same request-versus-answer confusion that category 15 was created to fix, where 10
        # is the treating physician ASKING and 15 is the determination coming back.
        #
        # PLACEMENT BELOW CATEGORY 1 is deliberate and was raised on review, because this rule and the
        # `work status` token above have never existed in the same file when either was measured.
        # Measured over every title on the box, 1,140 distinct titles across 2,874 rows: 637 carry a
        # category-1 token, 21 carry an order token, and ZERO carry both. So the order decides nothing
        # today and states the intent for the day a title carries both - a progress report, office
        # visit or work status report that mentions ordering an MRI is still that report, because the
        # order is a line inside it, while a standalone order carries no progress-report language at
        # all. The asymmetry is the whole argument: 1 can contain a mention of an order, 10 cannot
        # contain a progress report.
        #
        # NO BARE `order` TOKEN, deliberately. Adam's "all orders" is a statement about treatment
        # orders, and the word is far broader than that on real titles: the box carries "Pre Op
        # Holding Orders" (nursing instructions, answering 100 and 14) and "Outpatient Service Order
        # Information" (100 and 4). Those were never this rule's to claim. Named modalities only, so
        # the rule fires on what the reviewers were describing.
        (rf"^(?=.*(?:{_AUTHORIZATION_SOURCE})).*(?:{_ORDERS_SOURCE})", "10"),
        (_ORDERS_SOURCE, "100"),
        # A CONFIRMATION OR REMINDER OF AN APPOINTMENT -> 100, 2026-12-23. The senior
        # reviewer's log of 2026-12-22, on an "MRI Appointment Confirmation" filed as a
        # diagnostic study: the slip that schedules a scan read as the scan itself.
        #
        # HERE rather than in `_ADMIN_RULES`, and that is the whole point. An appointment
        # confirmation is administrative, but a document-type rule outranks an
        # administrative hit, so the imaging rule below still answered 3 while the phrase
        # sat in that list. It needs to be a rule of its own, immediately above imaging -
        # exactly where the orders rule above it sits, for exactly the same reason.
        #
        # Measured over the live records: 12 rows in 11 records, every reviewed one ending
        # at 100 and every one unticked. Two are the reported case, both filed 3.
        #
        # CONFIRMATION, REMINDER and NOTICE only, never a bare "appointment". "Appointment
        # Detail" is a therapy clinic's visit list reviewers summarize about as often as
        # they leave it out - 36 rows ending at 5 against 24 at 100 - and a rule claiming it
        # would bury half of them. It keeps no rule on purpose.
        (_APPOINTMENT_SLIP, "100"),
        # MODALITY terms only. `laborator` used to be here and it defeated D-01/D-02 entirely: that
        # register item made 3 modality-based and 14 specimen-based, and rewrote both taxonomy
        # descriptions so the embedding and LLM stages agree - but rules run FIRST and short-circuit,
        # so every "Laboratory Results ..." title matched here and never reached the fixed stages.
        # Measured 2026-08-13 on a synthetic record: a comprehensive metabolic panel classified 3,
        # unflagged (a rule hit is always high-confidence), and was summarized with the diagnostic
        # prompt at 2.15x the category-14 human median. Deleting the token is enough - 14's own rule
        # below then matches, and imaging keeps priority for mixed titles like "Radiology Test
        # Results" because this rule still precedes it.
        (
            r"\bmri\b|\bct\b|ct scan|x-? ?ray|\bemg\b|\bncs\b|diagnostic study"
            r"|mammogram|sleep study|colonoscopy|dexa|ultrasound|radiolog",
            "3",
        ),
        # A PRE-OPERATIVE EXAMINATION IS A TREATING VISIT, 2026-12-10. The senior reviewer, on a
        # "Pre-Operative Examination Report" (an internist's clearance before a shoulder
        # arthroscopy) the cascade filed 4: "Pre-Op report gets labeled as a category 4 (Non-Ortho
        # outpatient procedure) despite being for an ortho surgery. Should be a category 1". No
        # rule matched such a title, so the cascade re-decided it each time - 4, 2, 100, 13, 14 -
        # and "Preoperative Report" reached the operative-report rule (8) on its last two words.
        #
        # A physician's pre-operative examination, evaluation, consultation, clearance, H&P,
        # report, visit or note answers 1. Not claimed: an anesthesia or nursing assessment, a
        # checklist, instructions, a consent, registration or a packet, a request, a call log, a
        # verification or a record (reviewers leave those unticked, in 4 or 100); an "initial"
        # pre-operative consultation (reviewers filed those 2, the comprehensive evaluation); a
        # gastrointestinal procedure (category 4's own H&P); and a pre-operative test - labs,
        # results, an EKG or an echocardiogram - which is a study. Below the orders rules and the
        # imaging rule, so a pre-operative order is an order and a pre-operative x-ray an x-ray;
        # above the operative-report rule, which "Preoperative Report" would otherwise reach.
        #
        # Measured read-only on the live box over finished records: 25 rows change answer. The
        # reviewer had filed 18 of them 1 (every one ticked, from 4, 2, 8, 13, 14 and 100), left 6
        # in 4 (4 unticked) and 1 in 2. 26 distinct titles on the box change, none away from 1.
        (_PRE_OP_EXAM, "1"),
        (
            r"operative report|surgical patholog|patholog|operation performed|oversight physician",
            "8",
        ),
        # A DEPOSITION'S PAPERWORK IS NOT THE DEPOSITION, 2026-12-10. The senior reviewer, on a copy
        # service's "Deposition Subpoena for Production of Business Records" and its proof of
        # service filed 9: "Deposition subpoenas being labeled as Depositions, when they should
        # probably just be disregarded". A deposition subpoena orders a custodian to produce
        # records; a notice of deposition sets one up. Neither is testimony. The word "deposition"
        # in "deposition subpoena", "deposition notice" and "notice of (taking the) deposition"
        # names the paperwork, so it no longer reaches this rule, and the administrative rule that
        # names the phrase (`_DEPOSITION_PAPERWORK`) answers 100. Every other "deposition" still
        # does: "Notice of Deposition and Deposition Transcript" keeps 9 on its second word.
        #
        # Measured read-only on the live box over finished records: reviewers unticked all 15 such
        # subpoena rows and 38 of 40 notice rows, every one 1 to 4 pages with no page of testimony
        # (a page of question-and-answer lines) - and kept the category 9 they were given.
        (_DEPOSITION_WORD, "9"),
        (_AUTHORIZATION_SOURCE, "10"),
        (
            # A Compromise and Release is the settlement filed with the Appeals Board. It matched no
            # rule, so the cascade sent 15 of 28 such rows on the live box (2026-10-05) to General,
            # unsummarized. Reviewer feedback the same day asks for it to be summarized with its
            # settlement amount, which category 7's prompt now carries. A letter or a proof of
            # service ABOUT one is paperwork and stays where the administrative rule puts it;
            # without the guard this rule would outrank that one on exactly those two titles.
            r"adjudication of claim|application for adjudication|compensation claim|\bdwc-? ?1\b"
            + r"|^(?!.*\b(?:letter|proof\s+of\s+service)\b).*compromise\s*(?:and|&)\s*release",
            "7",
        ),
        (r"comprehensive interval history|medical decision making", "11"),
        (r"gi outpatient|outpatient procedure h ?& ?p", "4"),
        # "lab discharge summary" is claimed HERE, above the discharge-summary rule, and that
        # placement is the whole point - `matches[0]` wins, so a laboratory document stays a
        # laboratory document however it is titled. Without it the phrase fell through to 16,
        # which CONTRADICTS category 16's own prompt: that prompt tells the model the laboratory
        # results from an admission "have their own place in this record and are summarized
        # there", and its two points have nowhere to put a result. The senior reviewer asked for
        # the labs from a hospital stay to be summarized, so moving them into a category whose
        # prompt refuses them loses the value silently.
        #
        # Measured on the box: 2 rows a reviewer had INCLUDED at 14, delivering a lab verdict
        # today, moved to 16 without this. A third such title reaches category 8 via a pathology
        # rule further up and is unaffected either way.
        # Non-capturing groups: `pattern.search` only tests for a match, so a capturing group
        # here is never read. ONE line, because two adjacent string literals inside a
        # comma-separated tuple are an implicit concatenation - python:S5799, the finding
        # Adrian fixed in #254 after one of my rule PRs introduced it. It fits, so there is
        # nothing to concatenate.
        (r"lab(?:oratory)? results|test results|lab(?:oratory)? discharge summar(?:y|ies)", "14"),
        # LAST in the table on purpose. An emergency-department visit is a treating encounter, and
        # the senior reviewer's rule (2026-08-25) is that "emergency department records in general
        # should be summarized just like a visit would be". But a title can name the department AND
        # a more specific document type - "Emergency Department Radiology Report", "ED Lab Results" -
        # and there the document type is the better answer. Every rule above therefore wins first,
        # and this fires only when a title names an ED visit and nothing more specific.
        #
        # Scoped to a VISIT-shaped noun, because the same reply carves out the intake case: "if it's
        # like a patient demographics emergency intake type record then we don't need to summarize
        # that." So `sign in`, `triage` and `registration` deliberately do not match, and neither
        # does "Emergency Department Encounter Note", which already reaches a shipping category with
        # its content delivered - moving that would be a change with no measured benefit.
        # `emergency patient record` joins this rule 2026-09-13. The reviewer was sent the actual
        # three-page form rather than the phrase and answered "the first one can be treated like a
        # visit" - so this is a decision about a document he read, not about a title.
        #
        # It also left the administrative alternation, and the first version of this note said
        # that was required to make this alternative reachable. That is FALSE and the correction
        # is worth keeping: a document-type rule already beats an administrative hit, so this
        # rule answers 1 either way. The removal is about the two lists agreeing, not about
        # precedence. `match_rules`' own docstring is the authority - read it before assuming
        # the administrative list wins.
        (
            r"emergency department\s+(?:record|report|visit)"
            + r"|\bed visit record\b"
            + r"|\bemergency patient record\b",
            "1",
        ),
        # The emergency NURSING assessment form is NOT summarized, from the same reading: "the third
        # one doesn't need to be summarized". It had no rule at all, so the cascade decided it and
        # the same form was answered differently in different records.
        #
        # `\bnursing\b` is REQUIRED in the pattern. Without it this claims any "assessment form",
        # and a functional or psychological assessment is a clinical document that ships. The
        # reviewer answered about a nursing intake form specifically.
        #
        # The middle form of the three - the rapid-triage sheet - is deliberately NOT ruled here.
        # The answer was "not sure since it's hard to read", which is not an instruction, and a rule
        # written on it would be our guess wearing his authority. `triage` already fails to match
        # the emergency-department rule above, so it keeps reaching the cascade exactly as it does
        # today, and the question stays open.
        (
            r"\bemergency\b.*\bnursing\b.*\bassessment form\b|\bnursing assessment form\b",
            DEFAULT_ID,
        ),
        # History & Physical -> a treating report (#161). A pre-operative H&P is the treating
        # physician's own document, `summarize_default` is true for category 1, and 46 of the 53 rows
        # on the box already land there - so the destination is where this form mostly goes already
        # rather than a guess. What made it a defect is that no rule matched it, so the cascade
        # re-decided every occurrence and answered FIVE ways (1, 4, 11, 6, 100), and the one that
        # landed in 100 was dropped. A form answered five ways is wrong whichever answer happens to be
        # right.
        #
        # AFTER the category-4 rule, and that ordering is load-bearing rather than tidiness. That rule
        # matches `outpatient procedure h ?& ?p`, and `\bh ?& ?p\b` here matches the same substring -
        # so placing this any earlier would capture "Outpatient Procedure H&P" and silently break a
        # rule that already exists. Every rule above wins first, which also leaves an evaluator's own
        # report carrying the phrase with 12/13, and a Permanent & Stationary report with 2.
        #
        # `history` is not matched on its own: it appears in "History of Injury", "Past Medical
        # History" and similar, none of which are this document.
        (r"\bhistory (?:and|&) physical\b|\bh ?& ?p\b", "1"),
        # A referral is NOT summarized, answered directly 2026-09-13: "Just leave it out. Referrals
        # are not important."
        #
        # This settles a contradiction rather than making a fresh call, and the escalation note that
        # used to sit here is the reason it was worth asking. #134 read `patient referral` as
        # administrative because one record's excluded-pages list named it. #233 then shipped this
        # rule at 10 on "Referral should be categorized as an authorization request" (2026-09-01).
        # Eight days later the same reviewer answered "I wouldn't summarize any of those" to a list
        # that named `medical referral`, which this pattern claims explicitly - so the two answers
        # disagreed and the shipped rule was left standing while the question was put a third time.
        #
        # The third answer is unambiguous and it is the one that decides. It agrees with #134's
        # original reading, so the record is: exclusion-list evidence was right here, the direct
        # answer that overturned it was the outlier, and asking again cost less than either guess.
        #
        # THE DIRECTION IS THE UNSAFE ONE, and that is stated rather than buried. This moves
        # rows OUT of a category that ships and into General, where a reviewer cannot see what
        # was dropped -
        # the asymmetry #134 and #233 both cite, now pointing the other way. It is shipped only
        # because the instruction is explicit and recent.
        #
        # ANCHORED AT THE START, and that is not tidiness. Unanchored, `\breferrals?\b` claimed
        # "Email and Referral Flyer" - an email, which is administrative however it is titled (#220)
        # - because a document-type match outranks an administrative one in `match_rules`.
        #
        # Measured over all 1,519 distinct titles on the box, and the two counts are different
        # questions - stated separately because a comment conflating them outlives the PR:
        #
        #                     titles MATCHED    titles whose ANSWER CHANGES
        #   this pattern            15                      9   (33 rows, 66 pages, 15 included)
        #   unanchored              29                     16   (45 rows, 88 pages, 19 included)
        #
        # So the anchor withholds 7 titles the unanchored form would have claimed, "Email and
        # Referral Flyer" among them. A title merely MENTIONING a referral is not a referral.
        #
        # LAST in `_RULES`, so every document-type rule above still wins: "Acupuncture Referral"
        # stays 5, "Referral for MRI Lumbar Spine" stays 3, and a referral naming an evaluator
        # stays 13. This only answers a title nothing more specific already did.
        #
        # Kept HERE at 100 rather than moved back into the administrative alternation, deliberately.
        # Both routes reach the same answer, but the alternation would lose the start-anchor,
        # and the anchor is load-bearing: unanchored, `\breferrals?\b` claims
        # "Email and Referral Flyer" and
        # every other title that merely MENTIONS a referral.
        (r"^\s*(?:patient|medical)?\s*referrals?\b", DEFAULT_ID),
        # Discharge summary -> its own category 16, answered directly 2026-09-08: "Make a new
        # category summarize two things, patient condition, and any comment on work status if
        # there."
        #
        # It had no rule, and measured over every row on the box the same document type was answered
        # SIX different ways - 100 fourteen times, then 1, 3, 14, 5 and 8 - across 24 rows and 92
        # pages, 8 of them summarized. A type answered six ways is wrong whichever answer happens to
        # be right on a given record.
        #
        # LAST in the table, after every clinical modality rule, and that ordering is deliberate.
        # "Discharge Summary - Operative Report" answers 8 today and keeps answering 8: the specific
        # document produced during the stay is the better answer, which is the same precedence the
        # emergency-department rule documents. Only a title nothing else claims reaches here.
        #
        # `summary` is REQUIRED, so "Discharge Report" and "Discharge Instructions" are untouched.
        # "discharge report" is named in a reviewer's own excluded-pages list (see the hospital
        # paperwork rule above), so claiming it here would contradict that; and nobody has been
        # asked about discharge instructions.
        (r"\bdischarge summar(?:y|ies)\b", "16"),
        # Job description -> its own category 17. Asked 2026-09-24; the senior reviewer confirmed a
        # job description is summarized and named its points. Measured over every row on the live
        # box first: 22 rows, 49 pages, every one in 100 and five of them ticked for summary by hand
        # - the manual workaround the reviewer described as the wrong behaviour.
        #
        # LAST, after every clinical and evaluator rule, for the discharge rule's reason: a title
        # that names a real report as well ("QME Report and Job Description") keeps that report's
        # answer, since the evaluation is the better answer and only a bare job description is this
        # category.
        (
            r"\bjob (?:description|duties|requirements|analysis)\b"
            + r"|\bessential functions\b|\bposition description\b",
            "17",
        ),
    )
)


def _answered_for_another_reason(text: str, category: str) -> bool:
    """Did a rule OTHER than the position-in-care one answer `category` for this title?

    The follow-up withholding is documented as firing "ONLY when follow-up is the sole reason
    category 1 matched", and `_TREATING_VISIT_WITHOUT_FOLLOWUP` answers that for rule 1's OWN
    synonyms. It cannot answer it for a DIFFERENT rule, and three others now answer category 1: the
    return-to-work voucher (#140), the emergency-department visit (#160) and History & Physical
    (#161). Each names a treating document outright, so each is exactly the case the guard exists to
    protect - and each surrendered category 1 anyway, because the demotion filters `matches` by
    VALUE and so drops every "1" in it, whichever rule put it there:

        Progress Report Follow-Up MRI                       -> 1
        Return-to-Work and Voucher Report Follow-Up MRI     -> 3
        Emergency Department Record Follow-Up MRI           -> 3
        History and Physical Follow-Up MRI                  -> 3

    Derived rather than listed, so a fourth rule answering category 1 is covered the day it is
    written - the same reasoning that made rule 1 and its mirror one constant instead of two. A rule
    qualifies when it matches this title but NOT the bare token, i.e. it has a reason of its own.
    """
    return any(
        pattern.search(text) and not pattern.search(_FOLLOWUP_ONLY)
        for pattern, rule_category in _RULES
        if rule_category == category
    )


@dataclass
class Classification:
    """Result of classifying one sub-document."""

    category: str
    confidence: str  # "high" | "low"
    method: str
    needs_review: bool


def match_rules(title):
    """Return a category id if a high-precision rule matches the title, else None.

    A bare position-in-care token yields to a document type: "follow-up" says WHEN a visit happened,
    not what the pages are, so "Follow-Up MRI" is an MRI. Withheld only when that token is the sole
    reason category 1 matched, so "Office Visit Follow-Up MRI" is still a visit.

    Document beats wrapper, in two steps. If the title names a document at all (_DOCUMENT_NOUN, e.g.
    "Cover Letter - Neurology Evaluation Report"), the administrative rules stand down entirely
    and the normal cascade answers - falling through to the embedding + LLM stages when no keyword
    rule fits, rather than burying an unrecognised report in General. Otherwise the administrative
    match holds, except where a document-type rule also fired ("Transmittal Letter - MRI Lumbar
    Spine" is an MRI); category 13 does not count there, because it fires on a mere mention of the
    evaluator, which correspondence about an AME contains too.
    """
    text = (title or "").lower()
    matches = [category for pattern, category in _RULES if pattern.search(text)]
    if _EVALUATOR_MENTION in matches and not _EVALUATOR_YIELDS_TO.isdisjoint(matches):
        matches = [c for c in matches if c != _EVALUATOR_MENTION]
    if (
        _FOLLOWUP_MENTION in matches
        and _FOLLOWUP_TOKEN.search(text)
        # Two ways category 1 can be earned by something other than the token, and both must be
        # asked: rule 1 matching on one of its OWN synonyms, and a different rule answering 1.
        and not _TREATING_VISIT_WITHOUT_FOLLOWUP.search(text)
        and not _answered_for_another_reason(text, _FOLLOWUP_MENTION)
        and not _FOLLOWUP_YIELDS_TO.isdisjoint(matches)
    ):
        matches = [c for c in matches if c != _FOLLOWUP_MENTION]
    administrative = any(pattern.search(text) for pattern in _ADMIN_RULES) or (
        _evaluator_paperwork(text)
    )
    carries_a_document = _DOCUMENT_NOUN.search(text) and not _PAPERWORK_ABOUT_A_DOCUMENT.search(
        text
    )
    if not administrative or carries_a_document:
        return matches[0] if matches else None
    return next((c for c in matches if c != _EVALUATOR_MENTION), DEFAULT_ID)


# ON OUR MODEL ONLY: a bare "Progress Note" title does not decide the category by itself.
#
# Measured 2026-10-06 on the 27-record exam (the trained adapter, scored against the reviewers'
# final rows): rule 1 answered 84 rows whose only category-1 token was "progress note", and 28 of
# them (33%) were chiropractic, physical-therapy or acupuncture notes the reviewer filed under 5.
# Our model titles a therapy visit "Progress Note" without the discipline, so rule 5 never sees the
# word that would claim it, and rule 1 answered before anything read the pages - where the author's
# credential is. The other treating tokens stay with the rule: "PR-2", "office visit" and "work
# status" were among 63 right against 4 wrong on the same exam. "Progress report" was in that count
# too and was later moved to the pages as well (`bare_progress_report`, below).
#
# Such a row is decided ON ITS PAGES. Not on its title, which is exactly what cannot tell the two
# apart; and the trained adapter was taught on page text (mrr-training's categorization builder uses
# the escalation form wherever page text exists).
#
# Gemini is untouched, byte for byte: the gate is the backend that answers `classify`, the same seam
# segmentation uses for its vLLM-only page labels. Gemini names the discipline more often and the
# rule measured 38 right / 9 wrong there, so it has not earned the change.
_PROGRESS_NOTE = re.compile(r"progress note")
# Rule 1's other treating tokens, DERIVED rather than listed so a token added to rule 1 is covered
# the day it is written. Safe to split on "|": the source has no groups.
_OTHER_TREATING_TOKENS = re.compile(
    "|".join(alt for alt in _TREATING_VISIT_TOKENS.split("|") if alt != _PROGRESS_NOTE.pattern)
)
_RULE_ONE_SOURCE = rf"{_TREATING_VISIT_TOKENS}|{_FOLLOWUP_TOKEN_SOURCE}"


def bare_progress_note(title):
    """Is the bare "progress note" token the only reason category 1 answered this title?

    False when rule 1 matched on another treating token as well, when a different rule answers 1
    on its own evidence (the return-to-work voucher, the emergency-department visit, History &
    Physical), and whenever the title's rule answer is not 1 at all - "Physical Therapy Progress
    Note" is answered 5 by rule 5, which sits above rule 1.
    """
    text = (title or "").lower()
    if not _PROGRESS_NOTE.search(text) or _OTHER_TREATING_TOKENS.search(text):
        return False
    return _rule_one_by_itself(title, text)


# ON OUR MODEL ONLY, and for the same reason: a bare "Follow Up Visit" title does not decide the
# category by itself either.
#
# "Follow-up" says WHEN a visit happened in a course of care, not who saw the patient, and a
# chiropractor's or physical therapist's second visit is a follow-up as much as a treating
# physician's is. Measured 2026-10-15 on the read-only copy of the live box (reviewer-finished
# records): titles that are only the token, with or without "visit"/"note"/"appointment", were filed
# 5 on 13 rows and 1 on 9 - the rule's 1 is wrong more often than right. On our own model a reviewer
# moved eight two-page "Follow Up Visit" rows of one record from 1 to 5 by hand.
#
# Decided on the row's pages, exactly as the bare progress note is; every other rule-1 token keeps
# the rule. Gemini is untouched.
def bare_follow_up(title):
    """Is the bare "follow-up" token the only reason category 1 answered this title?"""
    text = (title or "").lower()
    if not _FOLLOWUP_TOKEN.search(text) or _OTHER_TREATING_TOKENS.search(text):
        return False
    return _rule_one_by_itself(title, text)


# ON OUR MODEL ONLY: a bare "Progress Report" is decided on its pages too - unless the title names
# the PRIMARY treating physician, whose progress report is a PR-2 by definition.
#
# Measured 2026-10-22, reviewer categories of rows whose only category-1 token is "progress report":
# on our model's titles (the 27-record exam's seg5 rows and one reviewer's finished records on the
# test box) the rule was right on 6 of 10 - the other 4 were therapy notes the reviewer filed 5. Our
# model leaves the discipline out of a therapy report's title exactly as it does a therapy note's. A
# title naming the primary treating physician or PTP was 1 on 42 of 42 rows on the read-only copy
# of the live box, so it keeps the rule. The pages decided deferred bare titles right on 112 of 119
# (run-v3) and 109 of 113 (run-v4) exam rows (2026-10-15).
_PROGRESS_REPORT = re.compile(r"progress report")
_TOKENS_BUT_PROGRESS_REPORT = re.compile(
    "|".join(
        [alt for alt in _TREATING_VISIT_TOKENS.split("|") if alt != _PROGRESS_REPORT.pattern]
        + [_FOLLOWUP_TOKEN_SOURCE]
    )
)
_PRIMARY_TREATING = re.compile(_PTP_NAMED_SOURCE)


def bare_progress_report(title):
    """Is the bare "progress report" token the only reason category 1 answered this title, with no
    primary treating physician named?"""
    text = (title or "").lower()
    if (
        not _PROGRESS_REPORT.search(text)
        or _TOKENS_BUT_PROGRESS_REPORT.search(text)
        or _PRIMARY_TREATING.search(text)
    ):
        return False
    return _rule_one_by_itself(title, text)


def _rule_one_by_itself(title, text):
    """Did rule 1 - and no other rule that answers category 1 on its own evidence - answer this?"""
    if match_rules(title) != _FOLLOWUP_MENTION:
        return False
    return not any(
        pattern.search(text)
        for pattern, category in _RULES
        if category == _FOLLOWUP_MENTION and pattern.pattern != _RULE_ONE_SOURCE
    )


# ON OUR MODEL ONLY: a treating physician's report that also names a request for authorization.
#
# "Primary Treating Physician's Report and Request for Authorization" carries no rule-1 token (no
# "progress report", no "PR-2"), so the authorization rule answers 10. Reviewers disagree with that
# more often than not. Across every reviewed record on the live box (211 distinct PDFs, measured
# 2026-10-06) titles of this shape were filed 1 on 8 rows, 2 on 4 and 10 on 4 - the rule is right a
# quarter of the time. On the 27-record exam 7 of its 9 wrong answers here were reviewers actively
# changing Gemini's 10 to 1, not leaving a guess alone.
#
# The title cannot tell a treating report that happens to carry an authorization request from the
# request itself, so the pages decide, exactly as for the bare progress note above. A title that
# also carries a rule-1 token already answers 1 (rule 1 sits above the authorization rule) and is
# not touched; a bare "Request for Authorization" stays 10, which reviewers chose on 288 of 292
# rows.
#
# Since 2026-12-10 the primary treating physician's report with an RFA is answered by its own rules
# after rule 1 (`_PTP_REPORT_WITH_RFA` -> 1, `_PTP_INITIAL_WITH_RFA` -> 2), on both models, so this
# deferral is left with what they do not claim: another treating physician's report, and the PTP's
# own request with no word naming a report.
_TREATING_PHYSICIAN = re.compile(r"treating physician|\bptp\b|primary treating")
_AUTHORIZATION_CATEGORY = "10"


def treating_report_with_authorization(title):
    """Did the authorization rule answer 10 for a title that also names a treating physician?"""
    text = (title or "").lower()
    return (
        bool(_AUTHORIZATION.search(text))
        and bool(_TREATING_PHYSICIAN.search(text))
        and match_rules(title) == _AUTHORIZATION_CATEGORY
    )


def _decided_by_pages(title):
    """Should this title's rule answer give way to the row's pages? Only ever on our model."""
    if get_settings().backend_for("classify") != "vllm":
        return False
    return (
        bare_progress_note(title)
        or bare_follow_up(title)
        or bare_progress_report(title)
        or treating_report_with_authorization(title)
    )


# --- catalog cache (DB-backed, invalidated on edit) -----------------------------------------
# The classifier's category set comes from the editable DB catalog (auto-assignable only). The
# derived state (catalog text for the LLM, ids, embedding matrix) is cached per process and rebuilt
# when the catalog revision changes. reset_catalog_cache() runs at worker startup. Reads fall back
# to the taxonomy constants when the DB is unavailable (a bare unit test), preserving pre-DB
# behavior.
_catalog_lock = threading.Lock()
_catalog_version_seen = None
_catalog_categories = None
_catalog_text_cache = ""
# The embedded category set as ONE value, (ids, matrix): built together and dropped together, so
# it can never be half-built.
_category_index = None

_model = None
# SentenceTransformer.encode is not documented as thread-safe and classify() runs on a thread
# pool, so the encode path is serialized. Encoding is milliseconds; the LLM call dominates.
_embed_lock = threading.Lock()


def reset_catalog_cache():
    """Drop the cached catalog + embedding matrix so the next classify reloads from the DB."""
    global _catalog_version_seen, _catalog_categories, _catalog_text_cache, _category_index
    with _catalog_lock:
        _catalog_version_seen = None
        _catalog_categories = None
        _catalog_text_cache = ""
        _category_index = None


def _catalog_version():
    """Current catalog revision, or -1 when the DB is unavailable (constants fallback)."""
    try:
        with get_sessionmaker()() as session:
            return catalog.catalog_version(session)
    except Exception:
        return -1


def _auto_assign_categories():
    """Auto-assignable categories as dicts; taxonomy constants when the DB is unavailable."""
    try:
        with get_sessionmaker()() as session:
            rows = catalog.get_categories(session, auto_assign=True)
        if rows:
            return rows
    except Exception:
        pass
    return [
        {"id": c.id, "name": c.name, "description": c.description, "examples": list(c.examples)}
        for c in CATEGORIES.values()
    ]


def _corpus(category):
    """Representative text for a category dict (mirrors taxonomy.Category.corpus)."""
    examples = category.get("examples") or []
    return f"{category['name']}. {category['description']} Examples: " + "; ".join(examples)


def _refresh_locked() -> list[dict]:
    """Reload the catalog if its revision changed, and return the current categories. Caller must
    hold ``_catalog_lock``."""
    global _catalog_version_seen, _catalog_categories, _catalog_text_cache, _category_index
    version = _catalog_version()
    categories = _catalog_categories
    if version != _catalog_version_seen or categories is None:
        categories = _auto_assign_categories()
        _catalog_categories = categories
        _catalog_text_cache = "\n".join(
            f"- {c['id']}: {c['name']} - {c['description']}" for c in categories
        )
        _category_index = None  # force the embedding matrix to rebuild for the new set
        _catalog_version_seen = version
    return categories


def _catalog_text():
    with _catalog_lock:
        _refresh_locked()
        return _catalog_text_cache


def _allowed_ids():
    with _catalog_lock:
        return [c["id"] for c in _refresh_locked()]


def _encode(texts):
    """Encode texts into L2-normalized vectors using the local sentence-transformers model."""
    global _model
    with _embed_lock:
        if _model is None:
            # Installed only in the segment-worker (classifier) image, with PyTorch; the type
            # check runs without that extra, so the import cannot resolve there.
            from sentence_transformers import SentenceTransformer  # pyright: ignore[reportMissingImports]

            _model = SentenceTransformer(_EMBED_MODEL_NAME)
        return np.asarray(_model.encode(list(texts), normalize_embeddings=True))


def _category_vectors():
    """Return (ids, matrix) of encoded category corpora, rebuilt when the catalog changes."""
    global _category_index
    with _catalog_lock:
        categories = _refresh_locked()
        index = _category_index
        if index is None:
            index = ([c["id"] for c in categories], _encode([_corpus(c) for c in categories]))
            _category_index = index
        return index


def embed_classify(text):
    """Return (category_id, cosine_score) for the nearest category by embedding."""
    ids, matrix = _category_vectors()
    vec = _encode([text])[0]
    sims = matrix @ vec  # both sides are L2-normalized, so this is cosine similarity
    best = int(np.argmax(sims))
    return ids[best], float(sims[best])


def llm_classify(text, model=None):
    """Classify via a constrained-enum model call; returns a valid id or None on failure.

    Defaults to whatever the `classify` stage resolves to - classify_model on Gemini (the cheapest
    tier; this is a short, structured enum task), VLLM_MODEL once that stage is routed to the pod.
    ``model`` is overridable so an A/B can compare tiers on identical inputs.
    """
    allowed = _allowed_ids()
    prompt = (
        "Classify the medical-record document below into exactly one category id from this "
        "list. Choose 100 only if none of the specific categories fit.\n"
        "Administrative and correspondence documents - routing slips, cover letters, emails and "
        "faxes, legal declarations, proofs of service, records requests and record indexes - are "
        "100 even when they mention a QME/AME or another document type, because they accompany "
        "that document rather than being it.\n\n"
        f"{_catalog_text()}\n\nDocument:\n{text}\n\nReturn only the category id."
    )
    # Resolved for the backend that answers THIS stage rather than read from classify_model, which
    # classification shares with dedup. A caller-supplied model still wins, as before.
    model = model or get_settings().model_for_stage("classify")
    try:
        # BOTH halves resolve through `classify`. A bare `get_provider()` resolves the TRANSPORT
        # through backend_for("summarize") while the model above resolves through
        # backend_for("classify") - so moving only `classify` would send the pod's model name over
        # the Gemini transport, and moving only summarize would do the reverse.
        response = provider_for_stage("classify").generate_choice(
            model=model,
            system=(
                "You classify California workers'-compensation medical-record document types. "
                "Return exactly one category id from the allowed set."
            ),
            parts=[TextPart(prompt)],
            # The seam emits Gemini's native enum mode for `choices` - response_mime_type
            # "text/x.enum" plus to_gemini_schema({"type": "string", "enum": [...]}), which
            # translates to the {"type": "STRING", ...} spelling hand-rolled here until now - so the
            # Gemini request is byte-identical, and any other backend finally gets a constraint it
            # can honour instead of a free-text reply nothing bounds.
            choices=list(allowed),
            temperature=0.0,
            # No max_output_tokens: this call has never had one, and the seam sends the field only
            # when it is set, so omitting it keeps the call uncapped exactly as before.
            stage="classify",
        )
    except JobCancelled:
        # NOT a model failure - the reviewer pressed Stop. The provider raises this out of its own
        # cancellable sleep as a cooperative control-flow signal - Gemini via the
        # `generate_with_retry` it wraps, vLLM directly - meant to unwind through the pool to
        # _run's handler. Catching it here logged a deliberate user action as an LLM error, which is
        # misleading in exactly the place an operator looks to ask whether Vertex was rejecting
        # calls, and returned None - so classify() took the llm_category-is-None branch and answered
        # from the embedding alone. Bounded (report() catches the cancel a row later) but wrong on
        # both counts: up to CLASSIFY_WORKERS rows decided by a single weak vote.
        raise
    except Exception as exc:
        logger.warning("LLM classification failed: %s", exc)
        return None
    category = (response.text or "").strip()
    return category if category in set(allowed) else None


def _rule_answer(title, page_text):
    """What the rules settle for ``classify``, as ``(decided, deferred)``.

    ``decided`` is a finished `Classification` when the rules have the last word. ``deferred`` is
    the rule's category when the row's pages decide instead (`_decided_by_pages`) - the answer
    ``classify`` falls back on, flagged, if neither vote comes back. At most one is set.
    """
    rule_category = match_rules(title)
    if not rule_category:
        return None, None
    if not _decided_by_pages(title):
        return Classification(rule_category, "high", "rules", needs_review=False), None
    if not (page_text or "").strip():
        # Title alone: flag it, so `segment_engine._categorize` comes back with the pages.
        return Classification(rule_category, "low", "rules", needs_review=True), None
    return None, rule_category


def classify(title, page_text=None):
    """Classify a sub-document, cross-checking the embedding and LLM votes.

    Rules win outright when they fire. Otherwise the embedding and LLM must agree to be confident;
    disagreement (or an unavailable LLM) assigns a best guess and sets ``needs_review``.

    One exception, on our model only (`bare_progress_note`): a title whose only category-1 reason is
    "progress note" is decided from ``page_text``. Asked with the title alone it answers the rule's
    category flagged ``needs_review``, which is what makes `segment_engine._categorize` come back
    with the row's first pages; where no page text exists that flagged rule answer stands.
    """
    title = (title or "").strip()
    text = (page_text or title).strip()

    decided, deferred = _rule_answer(title, page_text)
    if decided:
        return decided

    if not text:
        return Classification(DEFAULT_ID, "low", "empty", needs_review=True)

    try:
        embed_category, _score = embed_classify(text)
    except Exception as exc:
        logger.warning("embedding classification failed: %s", exc)
        embed_category = None
    llm_category = llm_classify(text)

    result = _combined(embed_category, llm_category)
    if deferred and result.category == DEFAULT_ID:
        # A row whose title the pages decide is never answered General; the rule's answer stands,
        # flagged. The deferral picks WHICH treating category a visit belongs to - a chiropractor's
        # progress note is 5, a treating physician's 1 - and must not take the row out of the
        # summary: General is unticked by default, so a General answer here drops a treating
        # report the reviewer would have shipped. Reviewers almost never file these titles General:
        # on the read-only copy of the live box (2026-10-15, reviewer-finished records) 2 of 488
        # rows titled a bare "Progress Note" or "Follow Up". Gemini, made to decide 344 such
        # TICKED rows on their pages, answered General on 21 a reviewer filed 1. Our trained model
        # answered General on none of the exam's 113, so on our model this is a guard. Neither
        # vote coming back lands here too, which is the fallback this replaced.
        return Classification(deferred, "low", "rules", needs_review=True)
    return result


def _combined(embed_category, llm_category):
    """The two votes combined: agreement is confident, anything else is flagged for review."""
    if embed_category is None:
        if llm_category is None:
            return Classification(DEFAULT_ID, "low", "no-signal", needs_review=True)
        return Classification(llm_category, "low", "llm-only", needs_review=True)
    if llm_category is None:
        return Classification(embed_category, "low", "embedding-only", needs_review=True)
    if llm_category == embed_category:
        return Classification(llm_category, "high", "llm+embedding", needs_review=False)
    return Classification(llm_category, "low", "llm-disagree", needs_review=True)
