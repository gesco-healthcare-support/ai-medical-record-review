"""llm_classify model wiring: it uses the (cheap) classify_model by default and honors an override.

An A/B showed Flash-Lite matches full Flash on the labeled taxonomy examples (identical accuracy,
100% agreement), so classification runs on the cheaper tier. These tests pin the model selection;
the model call itself is stubbed at the provider seam.
"""

import sys
from types import SimpleNamespace

import numpy as np
import pytest

from app.config import get_settings
from app.services import classification
from app.services.taxonomy import CATEGORIES, DEFAULT_ID


def _capturing(captured):
    """A `generate_choice` stand-in that records its kwargs and answers with a valid category id."""

    def fake(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(text="1")

    return fake


def _stub_provider(monkeypatch, fake):
    """Route `classification.provider_for_stage` to a stub whose `generate_choice` calls `fake`.

    `llm_classify` asks the provider seam now, not google-genai, so stubbing `generate_with_retry`
    by name would leave the real call in place.

    Returns a dict recording the stage the SERVICE asked the resolver for. A resolver stub that
    accepts anything swallows a wrong stage silently, and resolving the transport through the wrong
    stage is the defect that reached main in #318.
    """
    asked = {}

    class _Provider:
        def generate_choice(self, **kwargs):
            return fake(**kwargs)

    def _resolver(stage, *_a, **_k):
        asked["stage"] = stage
        return _Provider()

    monkeypatch.setattr(classification, "provider_for_stage", _resolver)
    return asked


def test_llm_classify_defaults_to_classify_model(monkeypatch):
    captured = {}
    _stub_provider(monkeypatch, _capturing(captured))
    assert classification.llm_classify("Progress Report") == "1"
    assert captured["model"] == get_settings().classify_model


def test_llm_classify_honors_model_override(monkeypatch):
    captured = {}
    _stub_provider(monkeypatch, _capturing(captured))
    classification.llm_classify("anything", model="gemini-2.5-flash")
    assert captured["model"] == "gemini-2.5-flash"


def test_the_model_is_resolved_for_the_backend_not_read_from_classify_model(monkeypatch):
    """WHEN `classify` resolves to vllm, THE SYSTEM SHALL send VLLM_MODEL, not classify_model.

    NOTE THE MISSING `model=` ARGUMENT. The override test above supplies one, so it never reaches
    the default at all - the resolver goes unexercised without this.

    Only the vllm case can catch it. On Gemini `model_for_stage("classify")` returns classify_model
    by construction, so a service reading the raw setting is indistinguishable from one asking the
    resolver until a stage actually moves.
    """
    captured = {}
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_backend", "vllm")
    monkeypatch.setattr(settings, "vllm_model", "served-by-the-pod/model")
    _stub_provider(monkeypatch, _capturing(captured))

    classification.llm_classify("Progress Report")

    assert captured["model"] == "served-by-the-pod/model"
    # Control: the two genuinely differ here, or the assertion above passes trivially.
    assert settings.classify_model != "served-by-the-pod/model"


def test_the_classify_request_carries_the_choices_and_the_classify_stage(monkeypatch):
    """WHEN llm_classify runs, THE SYSTEM SHALL constrain the reply to the allowed ids and resolve
    BOTH the transport and the model through `classify`.

    `asked["stage"]` is the half no config-level test can see. `stage=` selects only a thinking
    budget - gemini.py reads it for thinking_for(), and vllm.py and openai.py both `del stage` - so
    what says the TRANSPORT resolved through classify is which stage the SERVICE handed the
    resolver. That is exactly the half that was wrong in #318.

    The ABSENT cap is asserted rather than assumed: this call has never had one, the seam sends
    `max_output_tokens` only when it is set, and a stray cap would truncate an enum reply into an
    id that no longer matches the allowed set - which this module answers with None.
    """
    captured = {}
    asked = _stub_provider(monkeypatch, _capturing(captured))

    classification.llm_classify("Progress Report", model="m")

    assert asked["stage"] == "classify"
    assert captured["stage"] == "classify"
    assert captured["choices"] == classification._allowed_ids()
    assert captured["temperature"] == 0.0
    assert "exactly one category id" in captured["system"]
    assert "max_output_tokens" not in captured
    # The prompt travels as a part now, not as bare `contents`.
    assert captured["parts"][0].text.startswith("Classify the medical-record document below")


# Administrative paperwork that leads a record: it accompanies the evaluation rather than being one,
# so it belongs in General (100) - which is also unchecked for summarization. Titles are SYNTHETIC.
@pytest.mark.parametrize(
    "title",
    [
        "Acme Medical Records Routing Slip",
        "Records Routing Sheet",
        "Email - AME Evaluation Cover Letter",  # the QME/AME rule used to claim this one
        "Cover Letter - Submission of Medical Records",
        "Transmittal Letter",
        "Email",
        "Email Correspondence",
        "Declaration of Compliance",
        "Declaration of Custodian of Records",
        "Declaration Under Penalty of Perjury",
        "Proof of Service by Mail",
        "Certificate of Mailing",
        "Schedule of Records",
        "Records Request",
        "Agreed Medical Evaluation Request",
        "Notice of Independent Medical Examination",
    ],
)
def test_administrative_titles_are_general(title):
    assert classification.match_rules(title) == "100"


# The clinical documents these patterns sit next to must keep their own category: a false positive
# would silently drop a real report out of summarization.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("QME Panel Report", "13"),
        ("Agreed Medical Evaluator Report", "13"),
        ("Supplemental QME Report", "12"),
        ("Request for Authorization", "10"),
        ("Primary Treating Physician Progress Report (PR-2)", "1"),
        ("MRI Lumbar Spine", "3"),
        ("Deposition of the Applicant", "9"),
        ("Operative Report", "8"),
        ("Fax - Updated Progress Note", "1"),  # a fax cover line over a real progress note
    ],
)
def test_clinical_titles_keep_their_category(title, expected):
    assert classification.match_rules(title) == expected


# A title routinely names BOTH the wrapper and the document inside it. The substantive document is
# what the reviewer needs summarized, so it must win - otherwise the record silently loses a report.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Transmittal Letter - MRI Lumbar Spine", "3"),
        ("Cover Letter - PR-2 Progress Report", "1"),
        ("Correspondence - Operative Report", "8"),
        ("Cover Letter and Operative Report - Dr Sample", "8"),
        ("Request for Authorization for QME evaluation", "10"),
        ("Physical Therapy Evaluation Appointment", "5"),
        ("Chiropractic Evaluation Request", "5"),
        ("Email - Deposition Transcript", "9"),
        ("Supplemental QME Report - Cover Letter", "12"),
    ],
)
def test_document_type_beats_administrative_wrapper(title, expected):
    assert classification.match_rules(title) == expected


# The segmenter folds a cover sheet into the document it travels with and titles the record from that
# cover page (services/gemini.py), so "wrapper + document" titles are its normal output. When the
# title names a document, the wrapper must not decide - least of all for a QME/AME evaluation, the
# most valuable document in the file.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("AME Report with Cover Letter", "13"),
        ("QME Report - Proof of Service", "13"),
        ("Cover Letter - AME Report of Dr Sample", "13"),
        ("Email Correspondence - QME Report", "13"),
        ("Panel QME Report with Declaration of Service", "13"),
    ],
)
def test_evaluation_reports_survive_their_cover_page(title, expected):
    assert classification.match_rules(title) == expected


# A report type with no keyword rule must fall through to the embedding + LLM stages rather than be
# answered - at high confidence, with no review flag - by the wrapper.
@pytest.mark.parametrize(
    "title",
    [
        "Cover Letter - Neurology Evaluation Report",
        "Transmittal Letter - Nerve Conduction Study Report",
        "Cover Letter - Narrative Medical Report",
    ],
)
def test_unruled_report_behind_a_wrapper_reaches_the_cascade(title):
    assert classification.match_rules(title) is None


# D-01/D-02 split 3 (studies performed ON THE BODY) from 14 (tests run on a SPECIMEN) and rewrote
# both taxonomy descriptions accordingly. That reached the embedding + LLM stages only: `laborator`
# stayed in the category-3 RULE, and rules short-circuit before either stage runs, so a laboratory
# title was answered 3 at high confidence with no review flag. These pin the split at the rules stage
# too, where the reviewer gets no signal that anything was decided.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("LABORATORY RESULTS - COMPREHENSIVE METABOLIC PANEL", "14"),
        ("Laboratory Results", "14"),
        ("Laboratory Test Results", "14"),
        ("Lab Results", "14"),
        ("Test Results", "14"),
    ],
)
def test_specimen_results_are_laboratory_not_imaging(title, expected):
    assert classification.match_rules(title) == expected


# The other half of D-01/D-02: dropping `laborator` from rule 3 must not cost imaging its priority.
# "Radiology Test Results" matches BOTH rules, and 3 still precedes 14, so the modality wins - which
# is why the fix is a deleted token rather than a reordering of the two rules.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Radiology Test Results", "3"),
        ("MRI Lumbar Spine", "3"),
        ("Unattended Sleep Study", "3"),
        ("Ultrasound Report", "3"),
        ("NCS/EMG Report", "3"),
        ("Diagnostic Study (X-Ray, MRI, CT scan)", "3"),
    ],
)
def test_modality_studies_keep_category_three(title, expected):
    assert classification.match_rules(title) == expected


# The third outcome of dropping `laborator`, and the one the two suites above do not reach: both only
# cover titles containing "results", which the category-14 rule matches. A laboratory title WITHOUT
# that word now matches no rule at all and falls through to the embedding + LLM cascade.
#
# That is the intended result rather than a gap. D-01/D-02 rewrote both taxonomy descriptions so the
# cascade answers 14 for specimen work, and a cascade answer carries a confidence value the reviewer
# can see - where the old rule hit returned "high" with needs_review=False and no signal at all. So
# the fix trades a silent wrong answer for a visible judged one. Pinned because "falls through" is
# easy to mistake for "regressed" if these ever start matching a rule again.
@pytest.mark.parametrize("title", ["Laboratory Report", "Blood Work Panel", "CBC", "Urinalysis"])
def test_specimen_titles_without_results_reach_the_cascade(title):
    assert classification.match_rules(title) is None


# An evaluator's NAME in an administrative title used to answer 13, because _ADMIN_RULES listed only
# "cover"/"transmittal" letters and anchored declarations to `^declaration`. Both gaps let the bare
# `ame` in rule 13 answer paperwork, at high confidence with no review flag.
#
# Ground truth: the human deliverable for record 7fb2b543 summarized 2 documents from 61 pages and
# listed its own excluded pages as "email, cover letter, declaration, joint AME letter, AME or QME
# declaration of service". The app summarized 4 - the two extras are exactly the last two of those.
@pytest.mark.parametrize(
    "title",
    [
        "Joint AME Letter",
        "AME Letter",
        "QME Letter",
        "PQME Letter",
        "QME Declaration of Service",
        "AME Declaration of Service",
    ],
)
def test_evaluator_named_paperwork_is_general_not_an_evaluation(title):
    assert classification.match_rules(title) == "100"


# The safety half: withholding 13 must not withhold a REAL document type that happens to share the
# title. _EVALUATOR_MENTION excludes only 13, so rule 12 still answers a supplemental - which is what
# makes the two additions above safe rather than a blanket "anything saying AME is paperwork".
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Supplemental AME Letter", "12"),
        ("Supplemental QME Report - Cover Letter", "12"),
        ("Transmittal Letter - MRI Lumbar Spine", "3"),
        ("Cover Letter - PR-2 Progress Report", "1"),
        ("QME Panel Report", "13"),
    ],
)
def test_a_real_document_type_still_beats_the_administrative_match(title, expected):
    assert classification.match_rules(title) == expected


# Was xfail in #119: the same record's other excluded page, "AME or QME Declaration of Service of
# Medical - Legal Report", still answered 13 because _DOCUMENT_NOUN matched "Report" and stood every
# administrative rule down. Fixed by splitting those rules into wrapper-capable and standalone - a
# declaration of service IS the filing, so the noun names what it is ABOUT, not what the pages are.
@pytest.mark.parametrize(
    "title",
    [
        "AME or QME Declaration of Service of Medical - Legal Report",
        "Declaration of Service of Medical Report",
        "Proof of Service of QME Report",
    ],
)
def test_service_paperwork_naming_its_object_is_not_rescued_by_the_noun(title):
    assert classification.match_rules(title) == "100"


# The boundary, pinned rather than left to be rediscovered. Suppressing the noun gets the title to
# the final line, but that line still lets a document-type rule answer, so a service receipt naming
# a type the RULES cover keeps that category instead of General.
#
# Not fixed here because the blunt version - General whenever service paperwork fires - was written
# and measured first, and it regressed real documents: "Request for Authorization for Evaluation"
# matches both the evaluation-notice rule and rule 10, and dropped from 10 to 100. Needs eData's
# answer on whether paperwork ever outranks a named document type. Constructed, not yet observed.
@pytest.mark.xfail(
    strict=False,
    reason="service paperwork still yields to a document-type rule; needs eData's answer",
)
def test_service_receipt_naming_a_covered_document_type_is_still_misfiled():
    assert classification.match_rules("Proof of Service of Deposition Transcript") == "100"


# The other half of that split, pinned so a future widening cannot quietly take it: a cover letter,
# transmittal letter or email genuinely travels ON TOP of a record, so a document noun must still
# stand THOSE down and let the real document answer.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Cover Letter - PR-2 Progress Report", "1"),
        ("Transmittal Letter - Operative Report", "8"),
        ("Supplemental QME Report - Cover Letter", "12"),
        ("Cover Letter - Neurology Evaluation Report", None),
    ],
)
def test_wrapper_paperwork_still_yields_to_the_document_it_carries(title, expected):
    assert classification.match_rules(title) == expected


# A named document type outranks a bare evaluator mention. Rule 13 is near the top of _RULES and
# first-match-wins, so "AME Deposition Transcript" answered 13 - the AME being QUESTIONED, filed as
# the AME's own report and summarized with the evaluation prompt, which asks for diagnoses,
# causation and apportionment a transcript does not carry.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("AME Deposition Transcript", "9"),
        ("AME Deposition", "9"),
        ("QME MRI Report", "3"),
        ("AME Operative Report", "8"),
        ("QME Laboratory Results", "14"),
    ],
)
def test_a_named_document_type_outranks_a_bare_evaluator_mention(title, expected):
    assert classification.match_rules(title) == expected


# The limit of that, and the reason _EVALUATOR_YIELDS_TO is an explicit set rather than a reorder.
# P&S, MMI and progress language describes what an EVALUATION concludes, so those titles are the
# evaluator's own report and must stay 13. Moving rule 13 down the list instead would have taken
# these with it, because rules 1 and 2 sit ahead of imaging/operative/deposition/lab.
@pytest.mark.parametrize(
    "title",
    [
        "AME Report",
        "AME Evaluation",
        "QME Panel Report",
        "QME Re-Evaluation Report",
        "AME Permanent and Stationary Report",
        "AME Progress Report",
        "Agreed Medical Evaluator Report",
    ],
)
def test_the_evaluators_own_report_is_still_an_evaluation(title):
    assert classification.match_rules(title) == "13"


# Recurring workers-comp paperwork that NO rule answers, so every one of these reaches the embedding
# + LLM cascade. This is the INVERSE of the #107 and #119 defects: there a rule fired wrongly, here
# there is no rule at all - for document types that recur constantly in these files.
#
# Ground truth, from a 229-page record run end to end against its human deliverable on 2026-08-18:
#
#   - the human's own list of pages not remarked upon names "physician's return-to-work and voucher
#     report" and "emergency patient record" VERBATIM. We summarized both, the first into category 2
#     (PR-4 / Permanent & Stationary), which is not a plausible reading of a return-to-work voucher
#
#     CAVEAT ADDED 2026-08-21, and it qualifies the method rather than this record. Asked directly,
#     the reviewers said they DO summarize the return-to-work voucher, mostly as a treating report -
#     so being named in one record's excluded-pages list does NOT establish that a type is always
#     excluded. It establishes that it was excluded THERE. The voucher now has a rule pointing at 1,
#     not 100. Every rule grounded in an exclusion list is sound on the same evidence this one was,
#     which is the point: that evidence is weaker than it reads, and a type that recurs is worth
#     asking about rather than inferring from a single list.
#   - "WORK STATUS REPORT" appeared TEN times in that one record. Nine were categorized 1 and
#     summarized; one was categorized 100 and excluded. Same type, same document, two answers -
#     because what decides them is the cascade, and the cascade is not deterministic
#
# NOT fixed here, deliberately. Which category each of these belongs in is a taxonomy decision, and
# guessing the target is how the evaluator rules came to need #107 and #119. So this asserts only the
# incontestable part - that a type recurring ten times in one record ought to be answered by a rule
# rather than re-decided per occurrence - and asserts nothing about WHICH category. xfail(strict=False),
# so the day rules land these report XPASS instead of the finding living only in an email.
@pytest.mark.xfail(
    strict=False,
    reason="no rule answers these recurring administrative types; the cascade decides them, and not "
    "deterministically - the target categories are a taxonomy call",
)
@pytest.mark.parametrize(
    "title",
    [
        # "WORK STATUS REPORT" left this list 2026-08-21: the reviewers answered it directly
        # (category 1) and it is pinned in test_work_status_is_a_treating_report.
        # "Physician's Return-to-Work & Voucher Report" left this list 2026-08-21: a rule
        # answers it now (category 1), pinned in
        # test_the_return_to_work_voucher_is_a_treating_report.
        "Emergency Provider Report",
        # Added from two further records (267 and 300 pages) run the same way on 2026-08-18. These
        # three are the ones that cost DELIVERED content rather than just a wrong category, so they
        # matter more than the seven above:
        #   - "Extracorporeal Shockwave Treatment Report" x4, 28 pages -> 100, unchecked, dropped.
        #     The human wrote FOUR separate entries for them, on our four dates exactly.
        #   - "Functional Improvement Measurements", 14 pages -> 100, dropped. The human wrote an
        #     entry for it on our date exactly.
        #   - "Utilization Review Letter" x4, 8 pages -> 100, dropped. The human summarized it.
        # In the same record, "Acupuncture Report" HAS a rule (5) and was summarized correctly - so
        # the presence of a rule, not the clinical content, is what decided whether it survived.
        #
        # 2026-08-20 (#137): the first two moved out of this list into
        # test_edata_confirmed_types_are_physical_therapy - both category 5.
        # 2026-08-21 (#138): the third moved out too. "Utilization Review Letter" is answered by
        # the new category 15 and pinned in test_utilization_review_titles_are_category_fifteen.
        # Each xpassed here the moment its rule landed, which is what this pin is for, so all
        # three are now gone and only the types still waiting on a decision remain above.
    ],
)
def test_recurring_paperwork_is_answered_by_a_rule(title):
    assert classification.match_rules(title) is not None


# Hospital and registration paperwork the human deliverables name VERBATIM in their excluded-pages
# lists, so the expected answer here is the reviewer's own, not our reading of it. Four of these were
# xfail pins from #121/#123 ("this type ought to be answered by a rule"); they are assertions now.
#
# The point of the rule is DETERMINISM as much as correctness. Every one of these already reached 100
# through the cascade most of the time - but "most of the time" is the defect: measured on one 267-page
# record, `lab order` came out 100 on one occurrence and 3 on another, and `WORK STATUS REPORT` came out
# 1 nine times and 100 once. A rule makes the answer the same on every occurrence.
@pytest.mark.parametrize(
    "title",
    [
        # named in the excluded-pages list of the 267-page record
        "FACESHEET",
        "FACESHEET - OP Visit",
        "Data Conversion Encounter - FACESHEET",
        "Flowsheets - ALL",
        "After Visit Summary",
        "Coding Summary - HIM",
        "ER Registration",
        "Patient Information Sheet",
        "Hospital Consent for Treatment - Conditions of Admission",
        "Medication Administration",
        "ED Care Timeline",
        # named in the excluded-pages list of the 229-page record
        #
        # "Patient Referral" was HERE and was removed 2026-09-01, then answered a third way on
        # 2026-09-13. The full history, because this entry is the cautionary one:
        #
        #   #134   administrative, because this record's excluded-pages list named it
        #   #233   10, on "Referral should be categorized as an authorization request"
        #   now    100, on "Just leave it out. Referrals are not important."
        #
        # So the reading this list encoded was RIGHT, the direct answer that overturned it was
        # the outlier, and the type is General again - pinned by `test_a_referral_is_not
        # _summarized` rather than restored here, because the rule needs a start-anchor this
        # alternation cannot give it. Everything else in this list stands.
        "Patient Signature Page",
        #
        # "Emergency Patient Record" was HERE and was removed 2026-09-13 - the second entry
        # to leave this list, and for the same reason as the first. The reviewer was sent the
        # form itself rather than the phrase and answered "the first one can be treated like a
        # visit", so it is now pinned at 1 by `test_an_emergency_patient_record_is_a_visit`.
        #
        # Twice now the caveat this list carries about its own evidence - named on ONE record's
        # excluded pages establishes that it was excluded THERE, not that the type always is -
        # has been the thing that decided. Everything remaining here stands.
        #
        # the same admission family, and the type a facesheet arrives attached to
        "Admission Record",
        "Inpatient Record",
    ],
)
def test_hospital_and_registration_paperwork_is_general(title):
    assert classification.match_rules(title) == "100"


# THE ADMINISTRATIVE LIST, answered directly 2026-09-08. Fourteen types that appear on the
# reviewers' own excluded-pages lists but had no rule, so the cascade re-decided each one on every
# record. Asked as a list, answered unqualified:
#
#   "No I wouldn't summarize any of those documents. The only Admin documents we care about are the
#    DWC claim related forms that we already summarize."
#
# A DIRECT answer, which is stronger evidence than the exclusion-list reading #134's rules rest on -
# that evidence proves a type was excluded THERE, and the return-to-work voucher is the case where
# it turned out wrong (named on an exclusion list; the reviewers then said they DO summarize it).
#
# Measured over all 1,739 distinct titles on the box: 51 change answer (2.93%), 179 rows / 448
# pages, 14 of them currently summarized - and EVERY transition is None -> 100. Nothing loses a
# shipping category, which is the direction that would cost content.
@pytest.mark.parametrize(
    "title",
    [
        "Patient Demographics",
        "Face Sheet",
        "Medication List",
        "W-9",
        "Taxpayer Identification Form",
        "Provider Listing",
        "Confirmed Delivery",
        "Subpoena Duces Tecum",
        "Document Cover Sheet",
        "Document Separator Sheet",
        "Attestation",
        "Medical Record Chronology",
        "Billing Statement",
        "Cover Sheet",
        "Attachment Information",
        "Invoice",
    ],
)
def test_the_administrative_list_the_reviewer_named_is_general(title):
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title",
    [
        "Application for Adjudication of Claim",
        "DWC-1 Claim Form",
        "Compensation Claim Form",
    ],
)
def test_the_dwc_claim_forms_he_carved_out_still_ship(title):
    """The second sentence of the answer, and the half a broad admin rule would have broken.

    "The only Admin documents we care about are the DWC claim related forms that we already
    summarize." Those answer category 7, and a document-type match outranks an administrative one -
    so the carve-out needs no new code, but it does need pinning, because it is the one thing in
    this change that could have gone wrong silently.
    """
    assert classification.match_rules(title) == "7"


def test_the_administrative_list_claims_nothing_clinical():
    """GUARDS the blast radius. Every transition measured was None -> 100; nothing that already
    reached a shipping category may start answering General."""
    for title, expected in [
        # ("Patient Referral", "10") was HERE and was removed 2026-09-13. It is the single
        # case where this guard's invariant was broken DELIBERATELY: asked a third time, the
        # reviewer answered "Just leave it out. Referrals are not important", which moves the
        # type out of a shipping category and into General - the direction this guard exists to
        # catch. It fired on the change, which is the guard working rather than the guard being
        # weakened. The rule's own note carries the full three-answer history and says plainly
        # that the direction is the unsafe one. Every other entry below still stands.
        ("Progress Report", "1"),
        ("MRI of the Lumbar Spine", "3"),
        ("Operative Report", "8"),
        ("Deposition Transcript", "9"),
        ("Laboratory Results", "14"),
        ("Work Status Report", "1"),
        ("Emergency Department Record", "1"),
        ("History and Physical", "1"),
    ]:
        assert classification.match_rules(title) == expected, title


def test_a_wrapper_naming_a_real_document_still_answers_the_document():
    """The `_DOCUMENT_NOUN` precedence, unchanged and deliberately so.

    "Transmittal Letter - MRI Lumbar Spine is an MRI" is the existing rule, and these new phrases
    inherit it: an administrative match stands down when the title also names a document. Pinned
    because it is the behaviour someone reading only the new alternation would not expect.

    The third case is worth naming as a known imperfection rather than hiding it: a subpoena FOR a
    transcript is administrative paperwork, but "deposition" reaches rule 9 and the document type
    wins. Measured on the box: 4 such rows, none of them summarized. #140 measured the noun valve
    over 2,874 rows and concluded it should not be rebuilt, so this is left as it stands.
    """
    assert classification.match_rules("Billing Statement - MRI Report") == "3"
    assert classification.match_rules("Cover Sheet - PR-2 Progress Report") == "1"
    assert classification.match_rules("Subpoena for Deposition Transcript") == "9"


def test_a_referral_is_left_out_because_the_third_answer_settled_it():
    # Raw, because the docstring quotes a regex: a bare `\s` in a docstring is an invalid
    # escape sequence and warned on every collection of this file.
    r"""THE CONFLICT THIS USED TO PIN IS RESOLVED, and the history is why it was worth asking.

    This test asserted 10 and was named `..._still_answers_10_because_two_answers_disagree`. Three
    readings, in order:

      #134        administrative, because one record's excluded-pages list named `patient referral`
      #233        10, on "Referral should be categorized as an authorization request" (2026-09-01)
      this        100, on "Just leave it out. Referrals are not important." (2026-09-13)

    The second and third came from the same reviewer eight days apart and disagreed, so #233's rule
    was left standing and the question was put a third time rather than guessed at. The third answer
    is unambiguous, and it agrees with the exclusion-list reading #233 overturned.

    What that records: the exclusion-list evidence was RIGHT here, the direct answer that overturned
    it was the outlier, and asking again cost less than either guess would have.
    """
    assert classification.match_rules("Patient Referral") == "100"
    assert classification.match_rules("Medical Referral") == "100"


# The other half of the same split. When this was written all three were blocked by `_DOCUMENT_NOUN`
# standing the administrative rules down for a report/note title, and the expected answer was clear
# with no way to express it.
#
# 2026-08-21: the voucher type is decided and has moved to its own test. These two remain xfail, but
# for a DIFFERENT and much weaker reason - measured on the box, every observed row of both already
# answers 100 through the cascade (three distinct titles for the first, one for the second), so
# neither is costing content and neither has earned a rule. The pin now records "we could, and chose
# not to" rather than "we cannot". Left xfail rather than deleted so it still fires if a rule appears.
@pytest.mark.xfail(
    strict=False,
    reason="answered 100 by the cascade on every observed row, so no rule was added; a rule would "
    "buy determinism these are not visibly missing and would skip the review flag",
)
@pytest.mark.parametrize(
    "title",
    [
        "Interdisciplinary Notes",
        "Transmittal Note",
    ],
)
def test_paperwork_whose_title_carries_a_document_noun_is_general(title):
    assert classification.match_rules(title) == "100"


# Guards on the new patterns. Each is a title that CONTAINS one of the new phrases as a substring or
# near-miss and must not be dragged into General by it.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # "provider registration" contains "er registration" but not at a word boundary
        ("Provider Registration Form", None),
        # a real clinical document that merely mentions an admission
        # Expected value changed None -> "16" on 2026-09-08, when the discharge summary got its own
        # category. The guard's INTENT was "the `admission` phrase must not drag this into General",
        # and 16 satisfies that more strongly than no-rule-at-all did. The pin stays, because the
        # thing it guards against - the hospital-paperwork rule claiming this title - is still the
        # failure that matters.
        ("Discharge Summary - Hospital Admission 03/04/2026", "16"),
        # the phrases are multi-word on purpose: a bare "summary" or "record" must not fire
        ("Operative Summary", None),
        ("Medical Record Review", None),
        # and a real document type still beats the administrative match where one fires
        ("Transmittal Letter - MRI Lumbar Spine", "3"),
        ("Cover Letter - PR-2 Progress Report", "1"),
    ],
)
def test_new_paperwork_patterns_do_not_overreach(title, expected):
    assert classification.match_rules(title) == expected


def test_general_corpus_names_the_administrative_documents():
    """The embedding + LLM stages read this text, so it must describe what actually lands here."""
    from app.services.taxonomy import CATEGORIES

    described = f"{CATEGORIES['100'].description} {' '.join(CATEGORIES['100'].examples)}".lower()
    for word in ("routing", "correspondence", "declaration", "records request"):
        assert word in described


# The first document-type question answered by the eData reviewers who write these reports by hand,
# rather than decided in-house: an Extracorporeal Shockwave Treatment Report (an M.D. at a pain
# management practice) and Functional Improvement Measurements (an L.Ac.) are both category 5.
#
# Both were answered 100 by the cascade before this, and 100 is unchecked for summarization, so all
# five occurrences reached no deliverable - four 7-page shockwave reports and one 14-page measurement
# sheet, 42 pages. The shockwave half is independently confirmed: on the reviewed copy of that record
# the reviewer moved all four rows from 100 to 5 by hand.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Extracorporeal Shockwave Treatment Report", "5"),
        ("EXTRACORPOREAL SHOCKWAVE TREATMENT REPORT", "5"),
        ("Extracorporeal Shock Wave Therapy", "5"),
        ("Shock-Wave Treatment Note", "5"),
        ("Functional Improvement Measurements", "5"),
        ("FUNCTIONAL IMPROVEMENT MEASUREMENTS", "5"),
    ],
)
def test_edata_confirmed_types_are_physical_therapy(title, expected):
    assert classification.match_rules(title) == expected


# The precision of that rule, and the reason `therapy|treatment` is required after the wave rather
# than matching the wave alone. Extracorporeal shock wave LITHOTRIPSY is a urology procedure for
# kidney stones and shares the first three words with the physical-therapy modality. A bare
# `extracorporeal shock ?wave` was written and measured first; it claimed these, which is what
# narrowed it.
@pytest.mark.parametrize(
    "title",
    [
        "Extracorporeal Shock Wave Lithotripsy Operative Report",
        "ESWL - Lithotripsy Procedure Note",
        "Extracorporeal Shock Wave Lithotripsy",
    ],
)
def test_lithotripsy_is_not_claimed_by_the_shockwave_rule(title):
    assert classification.match_rules(title) != "5"


# A shockwave title with no therapy or treatment word was left to the cascade until a reviewer
# ruled on it, 2026-12-11: "Extracorporeal shockwave procedure report goes to category 5". The
# procedure's report or note is now claimed (_SHOCKWAVE_REPORT); the word alone still is not.
def test_a_shockwave_procedure_is_therapy_and_the_bare_word_is_left_to_the_cascade():
    assert classification.match_rules("Shockwave Procedure") == "5"
    assert classification.match_rules("Shockwave") is None


# An evaluator's own report keeps priority: rules 12 and 13 both precede category 5, so a supplemental
# QME that happens to discuss shockwave therapy is still an evaluation.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Supplemental QME Report - Shockwave Therapy Review", "12"),
        ("AME Report - Functional Improvement Measurements", "13"),
    ],
)
def test_evaluator_reports_outrank_the_new_category_five_terms(title, expected):
    assert classification.match_rules(title) == expected


# Category 15, added 2026-08-21 and answered by Adam: a utilization review or independent medical
# review determination is its own document type. Before the rule, that one type was answered FOUR
# different ways across the corpus - 10 twelve times, 100 four times, 3 three times and 5 twice -
# and on the single reviewed copy a human put four identical documents into three categories.
@pytest.mark.parametrize(
    "title",
    [
        "Utilization Review Letter",
        "Utilization Review Determination",
        "UTILIZATION REVIEW - NON-CERTIFICATION",
        "Utilization Review - Modification",
        "Independent Medical Review Determination",
        "IMR Final Determination Letter",
    ],
)
def test_utilization_review_titles_are_category_fifteen(title):
    assert classification.match_rules(title) == "15"


# Placement, which is the whole design of that rule. It sits BELOW the evaluator rules and ABOVE
# every clinical modality rule, so a determination ABOUT an imaging or therapy request is a
# determination rather than an imaging or therapy report - while an evaluator's own report that
# happens to discuss utilization review stays an evaluation.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # Evaluator reports keep priority.
        ("QME Report - Utilization Review History", "13"),
        ("Supplemental AME Report re Utilization Review", "12"),
        # A determination about a clinical modality is still a determination.
        ("Utilization Review - MRI Lumbar Spine", "15"),
        ("Utilization Review Determination - Physical Therapy", "15"),
        ("Utilization Review - Acupuncture Request", "15"),
        ("Utilization Review Response - Progress Report", "15"),
    ],
)
def test_utilization_review_rule_placement(title, expected):
    assert classification.match_rules(title) == expected


# The request and the answer stay apart. Category 10 is the treating physician ASKING; 15 is the
# reviewer answering. No observed title carries both phrases - measured over every row on the box -
# so this pins the intent rather than an observed case.
def test_a_bare_request_for_authorization_is_still_category_ten():
    assert classification.match_rules("Request For Authorization") == "10"
    assert classification.match_rules("RFA (Request For Authorization)") == "10"


# `imr` is matched as a whole word only. A three-letter token is the riskiest kind of rule, so the
# boundary is pinned: no longer word containing those letters may claim the category.
@pytest.mark.parametrize("title", ["Imring Report", "Simr Note", "IMRI Study"])
def test_imr_needs_a_word_boundary(title):
    assert classification.match_rules(title) != "15"


def test_the_utilization_review_migration_carries_the_same_text_as_the_constants():
    """The classifier reads the DB catalog first, so adding a category to taxonomy.py reaches a
    seeded box only through the migration. Same guard as
    test_the_catalog_migration_carries_the_same_text_as_the_constants, for the new row."""
    import importlib.util
    from pathlib import Path

    from app.services.seed_catalog import constants_categories

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "b3f7c02e91a4_utilization_review_category.py"
    )
    spec = importlib.util.spec_from_file_location("ur_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    by_id = {c["id"]: c for c in constants_categories()}
    assert migration.CATEGORY_ID in by_id, "category 15 missing from the constants"
    row = by_id[migration.CATEGORY_ID]
    assert row["name"] == migration._NAME
    assert row["description"] == migration._DESCRIPTION
    assert list(row["examples"]) == migration._EXAMPLES
    # The new category must be summarized by default, or the rule would move these documents out of
    # General and they would still reach no deliverable.
    assert row["summarize_default"] is True
    assert row["auto_assign"] is True


def test_category_fifteen_has_its_own_summary_prompt():
    """A category with no code prompt falls back to the general (100) one, which would summarize a
    determination as generic paperwork. `prompts.py` is the source of truth - no DB row is seeded for
    it, by design (see f1a83b5c60d2)."""
    from app.services.seed_catalog import code_summary_prompt

    prompt = code_summary_prompt("15")
    assert prompt is not None
    lowered = prompt.lower()
    # The three outcomes Adam named. A prompt offering only approved/denied would misreport a
    # partial authorization as one or the other, which misstates the treatment the patient got.
    for word in ("certif", "modif", "deni"):
        assert word in lowered, f"the prompt never mentions {word}"
    # Two requirements that carry the "short summary" instruction. The determination must be
    # reported even on an approval - this category gets no _C_VERDICT block, see summarize_engine's
    # _KNOWN - and the quoted treating history must NOT be summarized, or every UR letter becomes a
    # second copy of records already summarized elsewhere in the deliverable.
    assert "even when the request was approved" in lowered
    assert "do not summarize the medical records" in lowered


# The return-to-work voucher, asked and answered 2026-08-21. It had no rule and the cascade guessed
# each time: the same title is answered 1, 2 AND 13 across 17 rows and 25 pages, 10 of them
# delivered. Two of those rows sit in 13, which summarizes a one-page form with the medical-legal
# evaluation prompt and its eighteen points.
#
# THE DESTINATION IS 1, AND THAT REVERSED OUR READING. The 229-page record's excluded-pages list
# names the type verbatim, and neither that report nor the 420-page one has an entry on its date, so
# the first reading was that reviewers exclude it and it belonged in 100. Asked directly, the answer
# was the opposite: they want it summarized, mostly as a treating report. Where it arrives as its own
# document they summarize it separately; where it arrives behind a report they merge the two, which
# is a boundary decision no category rule can express and which the reviewer already makes by hand.
# 1 is therefore PROVISIONAL - feedback pending on whether it stays there.
@pytest.mark.parametrize(
    "title",
    [
        "Physician's Return-to-Work & Voucher Report",
        "PHYSICIAN'S RETURN-TO-WORK & VOUCHER REPORT",
        "Physician's Return to Work and Voucher Report",
        "Return-to-Work & Voucher Report - Supplemental Job Displacement",
        # Either order, because the pattern carries both arms.
        "Voucher and Return to Work Report",
    ],
)
def test_the_return_to_work_voucher_is_a_treating_report(title):
    assert classification.match_rules(title) == "1"


# BOTH tokens are required, and this is the guard that made the measurement worth doing. Two real
# titles say return-to-work and are clinical documents in their own right - one category 1, one
# category 5 (physical therapy), one page each, both delivered. Claiming them on the bare phrase
# would drag the therapy note out of the category whose prompt is written for it.
@pytest.mark.parametrize(
    "title",
    [
        "Return to Work Authorization",
        "Return-to-Work Note",
        "Physician's Return-to-Work Report",
    ],
)
def test_return_to_work_without_a_voucher_is_left_to_the_cascade(title):
    assert classification.match_rules(title) is None


# An evaluation that DISCUSSES the voucher is still the evaluation. Rules 12 and 13 sit ahead of this
# one, so the ordering carries it; pinned because moving the voucher rule up the list would silently
# reclassify an evaluation as a treating report.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("AME Report - Return-to-Work & Voucher Discussion", "13"),
        ("QME Report re Return-to-Work and Voucher Eligibility", "13"),
        ("Supplemental QME Report - Return-to-Work & Voucher", "12"),
    ],
)
def test_an_evaluation_discussing_the_voucher_stays_an_evaluation(title, expected):
    assert classification.match_rules(title) == expected


# A known and deliberate limitation, pinned so it is not mistaken for a bug. The pattern requires
# BOTH tokens, so a voucher document that never says return-to-work reaches the cascade instead. That
# is the safe direction: `voucher` alone would match an evaluation that merely discusses one, and no
# such title has been observed to measure the cost of either choice.
def test_a_voucher_without_return_to_work_reaches_the_cascade():
    assert classification.match_rules("Supplemental Job Displacement Voucher") is None


# Work status reports, answered by the reviewers 2026-08-21: "In the case of Work Status, we will
# count that as Category 1." Before this they had NO rule and the cascade gave four different answers
# across 89 rows - 66 as category 1, 14 as 100 (dropped, 17 pages), 8 as category 2 and 1 as
# category 5. The same form, four answers.
@pytest.mark.parametrize(
    "title",
    [
        "WORK STATUS REPORT",
        "Work Status Report",
        "Work Status",
        "Primary Treating Physician's Work Status Report",
        "Work Status Update",
    ],
)
def test_work_status_is_a_treating_report(title):
    assert classification.match_rules(title) == "1"


# The rules that precede category 1 still win, so a title carrying both keeps the more specific
# document. Pinned because "work status" is a common phrase and could easily be read as claiming
# every title it appears in.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("QME Report - Work Status", "13"),
        ("AME Work Status Report", "13"),
        ("Supplemental QME Report - Work Status", "12"),
        ("Permanent and Stationary Report with Work Status", "2"),
    ],
)
def test_a_more_specific_document_outranks_work_status(title, expected):
    assert classification.match_rules(title) == expected


# "work capacity" is a plausible sibling phrase that appears on ZERO titles on the box, so it is
# deliberately NOT in the pattern. Pinned so adding it later is a decision rather than a drift.
def test_work_capacity_is_not_claimed_without_evidence():
    assert classification.match_rules("Work Capacity Evaluation") is None


# Concentra titles its form "Work Activity Status Report", and the word between defeats the literal
# `work status` token added above - so the whole family had NO rule and the cascade re-decided every
# occurrence: 3 distinct titles, 70 rows, 71 pages, answered 67 x category 1, 2 x category 2 and
# 1 x category 100. Reported by Adam 2026-08-28 after testing a 207-page record, where the stray 100
# was left unchecked for summarization and its page reached no deliverable.
#
# `method` (#189) names the mechanism on that record: the dropped row is `llm-disagree` while the
# other TWELVE occurrences in the SAME document on the SAME build are `llm+embedding` -> 1.
@pytest.mark.parametrize(
    "title",
    [
        "Work Activity Status Report",
        "WORK ACTIVITY STATUS REPORT",
        "Concentra Work Activity Status Report",
        # What the source document calls itself in its own Document Type field, and therefore a
        # title segmentation can legitimately produce.
        "Activity Status and Restrictions Report",
        "Activity Status Report",
    ],
)
def test_work_activity_status_is_a_treating_report(title):
    assert classification.match_rules(title) == "1"


# The same precedence the plain `work status` token has: a title carrying a more specific document
# keeps it. Pinned separately because `activity status` is the broader of the two phrases and so is
# the one more likely to be read as claiming every title it appears in.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("QME Report - Work Activity Status", "13"),
        ("Permanent and Stationary Report with Work Activity Status", "2"),
        # The document the reporter wants this merged INTO still wins on its own title, so ruling
        # the attachment cannot re-file the report it travels with.
        ("Doctor's First Report of Occupational Injury or Illness", "2"),
        ("California - Doctor's First Report of Injury/Illness (5021)", "2"),
        ("Physical Therapy Activity Status", "5"),
    ],
)
def test_a_more_specific_document_outranks_activity_status(title, expected):
    assert classification.match_rules(title) == expected


# "work ability" and "work capacity" are plausible siblings that appear on ZERO titles on the box,
# so they stay out. Same reasoning as test_work_capacity_is_not_claimed_without_evidence, restated
# here so widening the phrase later is a decision rather than drift from this change. An employer's
# WORKABILITY FORM is claimed since 2026-12-17 (100, the senior reviewer's error log - see
# test_the_december_17_rules), so "Work Ability Form" left this list then.
@pytest.mark.parametrize(
    "title",
    ["Work Capacity Evaluation", "Activity Log", "Status Report"],
)
def test_no_rule_is_claimed_for_the_unobserved_siblings(title):
    assert classification.match_rules(title) is None


# The two lists are a PAIR. `_TREATING_VISIT_WITHOUT_FOLLOWUP` is #181's mirror of rule 1: it decides
# whether a follow-up token surrenders category 1 to a modality. A token added to rule 1 and not to
# the mirror makes that synonym behave differently from its twin, and the divergence only shows on a
# title carrying BOTH a follow-up token AND a modality - which is why the tests for either change
# alone missed it. Caught by @adrian-g on review of this change; it had already happened once, when
# #146 added `work status`.
#
# Asserted as PAIRS rather than as expected values, deliberately. Pinning "-> 1" would pass if a
# later change moved both synonyms somewhere else together, which is fine, and would fail for a
# reason unrelated to the invariant. What must never happen is the two answering differently.
@pytest.mark.parametrize(
    "modality",
    ["MRI of the Lumbar Spine", "Operative Report", "Deposition", "Laboratory Results", "X-Ray"],
)
def test_work_status_and_activity_status_answer_alike_with_a_followup_token(modality):
    work = classification.match_rules(f"Work Status Report Follow-Up {modality}")
    activity = classification.match_rules(f"Activity Status Report Follow-Up {modality}")
    assert work == activity, f"the two synonyms diverge on {modality!r}: {work} vs {activity}"


def test_the_mirror_names_every_token_rule_one_names():
    """The invariant behind the test above, asserted on the patterns themselves.

    The pair test catches a divergence only for the shapes it enumerates. This one fails the moment
    rule 1 gains ANY token the mirror lacks, which is the actual mistake - twice now.

    Rule 1's own `follow ?-? ?up` alternative is excluded on both sides: the mirror is defined as
    "rule 1 MINUS that token", so its absence there is the point rather than a gap.
    """
    # The rule that CONTAINS the follow-up token, not merely the first one answering 1: four rules
    # map to category 1 and the mirror is defined against this one alone.
    rule_one = next(
        pattern.pattern
        for pattern, category in classification._RULES
        if category == "1" and classification._FOLLOWUP_TOKEN.pattern in pattern.pattern
    )
    mirror = classification._TREATING_VISIT_WITHOUT_FOLLOWUP.pattern
    followup = classification._FOLLOWUP_TOKEN.pattern
    missing = [
        alt for alt in rule_one.split("|") if alt != followup and alt not in mirror.split("|")
    ]
    assert not missing, (
        f"rule 1 names {missing} which _TREATING_VISIT_WITHOUT_FOLLOWUP does not - the two lists "
        "are a pair and move together, see the comment above the mirror"
    )


def test_the_followup_guard_still_yields_where_181_said_it_should():
    """#181 must not be widened by the addition. A follow-up token with NO treating-visit token
    still surrenders to the modality, which is the whole of that change."""
    assert classification.match_rules("Follow-Up MRI") == "3"
    assert classification.match_rules("Deposition Follow-Up") == "9"
    assert classification.match_rules("Follow-Up Operative Report") == "8"
    assert classification.match_rules("Follow-Up Laboratory Results") == "14"
    # ...and one WITH a treating-visit token still keeps 1, which is the other half.
    assert classification.match_rules("Office Visit Follow-Up MRI") == "1"


# The SAME divergence one level up, and the level the mirror cannot reach. `_TREATING_VISIT_TOKENS`
# asks "did rule 1 match on one of its own other tokens" - it says nothing about the THREE other
# rules that answer category 1 (return-to-work voucher #140, emergency-department visit #160,
# History & Physical #161). The demotion filters `matches` by VALUE, so it removed their category 1
# too, and each of those rules names a treating document outright - exactly the case the guard
# exists to protect. Measured over all 1,877 distinct titles on the box: ZERO change answer, so this
# is a statement of intent for the day a title carries both tokens, not a fix for observed loss.
@pytest.mark.parametrize(
    "treating",
    ["Return-to-Work and Voucher Report", "Emergency Department Record", "History and Physical"],
)
@pytest.mark.parametrize("modality", ["MRI of the Lumbar Spine", "Operative Report"])
def test_every_rule_that_names_a_treating_document_keeps_category_1(treating, modality):
    """Asserted as a PAIR against rule 1's own synonym, for the reason the test above gives: what
    must never happen is two titles naming a treating document answering differently."""
    theirs = classification.match_rules(f"{treating} Follow-Up {modality}")
    rule_one = classification.match_rules(f"Progress Report Follow-Up {modality}")

    assert theirs == rule_one, (
        f"{treating!r} surrenders category 1 to {modality!r} where 'Progress Report' keeps it: "
        f"{theirs} vs {rule_one}"
    )


def test_the_guard_covers_every_category_1_rule_including_ones_not_written_yet():
    """DERIVED, so a fourth rule answering category 1 is protected the day it is written.

    Both failures this file records were "a list someone had to remember to grow". Enumerating the
    three rules here would be that mistake a third time, so this walks `_RULES` instead.
    """
    own_reason = [
        pattern.pattern
        for pattern, category in classification._RULES
        if category == "1" and not pattern.search(classification._FOLLOWUP_ONLY)
    ]
    assert len(own_reason) >= 3, "the three rules answering 1 for a reason of their own are gone"

    # Lowercase, because this takes the already-normalised text `match_rules` hands it rather than a
    # raw title - the rules are all lowercase patterns. Passing a real title here silently answered
    # False for every rule, which is what this comment is here to stop happening twice.
    assert classification._answered_for_another_reason("emergency department record", "1") is True
    # The bare token is never a reason of its own - that is the whole premise of the withholding.
    assert classification._answered_for_another_reason("follow-up", "1") is False


# ---------------------------------------------------------------------------------------------
# Orders and prescriptions -> 100 (left out), the senior reviewer 2026-11-05: "Prescriptions and
# lab orders I think we can leave out since they are usually included in the progress/visit
# notes." Until then they answered 10 (2026-08-24: "All orders can probably go under the RFA
# category"). An RFA-worded title is a request for authorization and stays 10.
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Prescription",
        "Prescriptions",
        "Prescription - Cyclobenzaprine 10mg",
        "Lab Order",
        "Laboratory Order",
        "Imaging Order",
        "MRI Order",
        "Order for MRI Lumbar Spine",
    ],
)
def test_an_order_or_prescription_is_left_out(title):
    """DEMONSTRATES 2026-11-05: WHEN a title names an order or a prescription, THE SYSTEM SHALL
    answer 100 - General, unticked for summarization."""
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title",
    [
        "RFA for Prescription",
        "Request for Authorization - MRI Order",
        "Prescription - Request for Authorization",
        "RFA - Lab Order",
    ],
)
def test_an_rfa_worded_order_stays_a_request_for_authorization(title):
    """GUARD: a title that also says RFA or request for authorization is the request, and stays 10
    - it must not fall to the imaging rule on its "MRI" either."""
    assert classification.match_rules(title) == "10"


def test_an_order_for_a_study_is_not_the_study():
    """GUARD (the 2026-08-24 defect): "Radiology Order" matched `radiolog` in the imaging rule
    and answered 3 - an order FOR a study classified as the study itself. The order rule still
    sits above imaging, so it answers before the study rule can.
    """
    assert classification.match_rules("Radiology Order") == "100"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("MRI Lumbar Spine w/o Contrast", "3"),
        ("Radiology Report", "3"),
        ("X-Ray Report", "3"),
        ("Radiology Test Results", "3"),
    ],
)
def test_the_study_itself_is_still_a_diagnostic_study(title, expected):
    """The order rule sits ABOVE imaging, so it must not claim the reports imaging owns."""
    assert classification.match_rules(title) == expected


@pytest.mark.parametrize(
    "title",
    ["Pre Op Holding Orders", "Outpatient Service Order Information", "Standing Orders"],
)
def test_a_bare_order_token_is_not_enough(title):
    """No bare `order` token, deliberately. Adam's "all orders" describes TREATMENT orders, and the
    word is far broader on real titles - the box carries "Pre Op Holding Orders" (nursing
    instructions, answering 100 and 14) and "Outpatient Service Order Information" (100 and 4).
    Claiming those for RFA would move ward paperwork into a clinical category on a hedge.
    """
    assert classification.match_rules(title) is None


# ---------------------------------------------------------------------------------------------
# A request FOR a supplemental report is paperwork, not the report. Adam 2026-08-24: "The letter
# requesting a supplemental can probably be skipped, as we are more concerned about the supplemental
# report itself." Before this it answered 100 twice and 12 twice over four occurrences.
# ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Request for Supplemental Report",
        "Letter Requesting Supplemental Report",
        "Request for Supplemental QME Report",
        "Attorney Letter Requesting Supplemental AME Report",
    ],
)
def test_a_request_for_a_supplemental_report_is_paperwork(title):
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("AME Supplemental Report", "12"),
        ("QME Supplemental Report", "12"),
        ("Supplemental QME Report", "12"),
    ],
)
def test_the_supplemental_report_itself_is_untouched(title, expected):
    assert classification.match_rules(title) == expected


def test_the_request_rule_is_directional():
    """THE EXPENSIVE DIRECTION, pinned. The request token must come BEFORE `supplement`. A real
    medical-legal supplemental can carry both words in the other order - "Supplemental Report in
    Response to Your Request" - and an undirected pattern would send it to 100, which is unchecked
    for summarization, dropping a medical-legal report out of the deliverable entirely.
    """
    assert classification.match_rules("Supplemental Report in Response to Your Request") != "100"
    assert (
        classification.match_rules("Supplemental Report Responding to Your Records Request")
        != "100"
    )


# The relative order of `work status` (-> 1) and the order/prescription rule (-> 10) was raised on
# review of #151: the two have never existed in the same file when either was measured. Measured over
# every title on the box - 1,140 distinct titles, 2,874 rows - 637 carry a category-1 token, 21 carry
# an order token, and ZERO carry both. So the order decides nothing today, and these pin the intent.
#
# The asymmetry is the argument: a progress report or work status report can legitimately mention
# ordering a study, because the order is a line inside the report. A standalone order carries no
# progress-report language at all. So category 1 wins a title holding both, and the order rule keeps
# the titles that are only an order (100 since 2026-11-05: left out).
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Work Status Report and MRI Order", "1"),
        ("Progress Report - Lab Order Attached", "1"),
        ("Office Visit with Prescription", "1"),
        # and the reverse: an order on its own is still an order, left out
        ("MRI Order", "100"),
        ("Lab Order", "100"),
        ("Prescription", "100"),
    ],
)
def test_a_report_mentioning_an_order_is_still_the_report(title, expected):
    assert classification.match_rules(title) == expected


# Emergency-department visits. The senior reviewer, 2026-08-25: "emergency department records in
# general should be summarized just like a visit would be. But if it's like a patient demographics
# emergency intake type record then we don't need to summarize that."
#
# Ground truth behind this, independent of that opinion. In a 267-page record the ED visit of
# 02/25/2019 occupies pages 32-64 and reached NO deliverable - one General row, never summarized -
# while the human-written report for that same record carries an entry on 02/25/2019, the only 2019
# date in it. In an earlier segmentation of the SAME PDF the ED visit record sat at General too and a
# reviewer TICKED IT BY HAND to get it into the report. So the rule makes deterministic what a
# reviewer already did manually.
#
# Blast radius measured over all 1,370 distinct titles on the box: 3 titles / 3 rows / 39 pages
# (0.28% of titled pages) change answer, and every one of them previously matched NO rule, so nothing
# deterministic is overridden.
@pytest.mark.parametrize(
    "title",
    [
        "Emergency Department Record",
        "Emergency Department Report",
        "Emergency Department Visit",
        "ED Visit Record - Community Medical Center",
        "EMERGENCY DEPARTMENT RECORD",
    ],
)
def test_an_emergency_department_visit_is_a_treating_report(title):
    assert classification.match_rules(title) == "1"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # The rule sits LAST in the table, so a title naming a specific document type keeps it.
        ("Emergency Department Radiology Report", "3"),
        ("Emergency Department Lab Results", "14"),
        ("ED Lab Results", "14"),
        ("Emergency Department Operative Report", "8"),
    ],
)
def test_a_named_document_type_beats_the_emergency_department(title, expected):
    assert classification.match_rules(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # The intake carve-out the same reply asks for: these are not visit records.
        "Emergency Department Sign In",
        "ED Nsg Rapid Triage",
        "Emergency Department Registration",
        # Already reaches a shipping category through the cascade with its content delivered, so it
        # is deliberately left where it was rather than moved on a rule.
        "Emergency Department Encounter Note",
        # The word boundary is load-bearing: without it the "ed visit record" alternative matches
        # inside an ordinary past-tense sentence.
        "Reviewed visit record from prior treater",
    ],
)
def test_emergency_intake_paperwork_is_not_ruled_a_treating_report(title):
    assert classification.match_rules(title) != "1"


# History & Physical -> a treating report (#161). Adrian measured that no rule matched it, so the
# cascade re-decided every occurrence and answered it five ways.
#
# The destination is reviewer-CONFIRMED rather than inferred from where rows happen to sit. Matching
# the model's own output against the reviewer's copy on identical page spans, over every H&P row on the
# box: 31 rows the model put at 1 and the reviewer agreed, and **13 rows the model put at 6 (Daily /
# SOAP notes) that a reviewer hand-corrected to 1**, 37 pages. An active correction is much stronger
# evidence than a row merely landing somewhere.
#
# It also contradicts 6 rows a reviewer LEFT at another category (3 at 4, 2 at 11, 1 at 6). Leaving a
# value alone is weaker than correcting it, and determinism is the point of the rule - but it is a real
# cost and should not be hidden.
#
# Blast radius over all 1,363 distinct titles on the box: 49 titles / 50 rows / 148 pages (1.07% of
# titled pages), every one of which previously matched NO rule, so nothing deterministic is overridden.
@pytest.mark.parametrize(
    "title",
    [
        "History & Physical",
        "History and Physical",
        "HISTORY & PHYSICAL",
        "H&P",
        "H & P",
        "Pre-Operative History & Physical",
        "History & Physical Report - Encounter 5",
        "Encounter - Office Visit - H&P",
    ],
)
def test_history_and_physical_is_a_treating_report(title):
    assert classification.match_rules(title) == "1"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # THE ordering constraint. A category-4 rule already matches `outpatient procedure h ?& ?p`,
        # and `h ?& ?p` matches the same substring - so placing the H&P rule any earlier would
        # capture these and silently break a rule that already exists.
        ("Outpatient Procedure H&P", "4"),
        ("Outpatient Procedure H & P", "4"),
        ("GI Outpatient H&P", "4"),
        # An evaluator's own report, or a Permanent & Stationary report, still wins.
        ("QME History & Physical", "13"),
        ("AME History and Physical", "13"),
        ("PR-4 History & Physical", "2"),
        ("Permanent and Stationary History & Physical", "2"),
    ],
)
def test_a_more_specific_document_type_beats_history_and_physical(title, expected):
    assert classification.match_rules(title) == expected


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # `history` alone is never enough - these are not this document. Exact answers rather than a
        # "not 1" assertion, which would pass for the wrong reason as soon as one of them started
        # matching something else.
        ("History of Injury", None),
        ("Past Medical History", None),
        ("Interval History", None),
        # already owned by the category-11 rule, and unaffected
        ("Comprehensive Interval History", "11"),
        # `physical` alone must not reach here either: the therapy rule precedes this one
        ("Physical Therapy Progress Note", "5"),
    ],
)
def test_a_bare_history_or_physical_token_is_not_an_h_and_p(title, expected):
    assert classification.match_rules(title) == expected


# --- occupational therapy is category 5 --------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "Occupational Therapy Progress Note",
        "OT Progress Note",
        "Occupational Therapy Evaluation",
        "OCCUPATIONAL THERAPY DAILY NOTE",
    ],
)
def test_an_occupational_therapy_note_is_category_5(title):
    """DEMONSTRATES 2026-11-05: these fell to rule 1 on "progress note", and reviewers re-filed
    every such row 5 (22 of 22 on the live box, 2 of 2 on ours)."""
    assert classification.match_rules(title) == "5"
    assert classification.bare_progress_note(title) is False


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Physical Therapy Progress Report", "5"),  # the therapy rule as it was
        ("Progress Note", "1"),
        ("Office Visit", "1"),
        # No discipline named: reviewers split these 6 to category 1, 4 to 5 - left to rule 1.
        ("Therapy Progress Note", "1"),
        # "OT" alone is too short to trust; only "OT progress" is claimed.
        ("OT Note", None),
        # "ot" inside another word is not the abbreviation.
        ("Foot Progress Note", "1"),
    ],
)
def test_the_occupational_therapy_words_claim_nothing_else(title, expected):
    """GUARD: the rule-5 addition moves only titles that name occupational therapy."""
    assert classification.match_rules(title) == expected


# --- a bare follow-up token does not outrank a document type ---------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Follow-Up MRI of the Lumbar Spine", "3"),
        ("X-Ray Follow-Up Right Knee", "3"),
        ("Follow Up Ultrasound", "3"),
        ("Colonoscopy Follow Up", "3"),
        ("Sleep Study Follow-Up", "3"),
        ("EMG/NCS Follow Up Study", "3"),
        ("Laboratory Results Follow Up", "14"),
        ("Operative Report Follow-Up", "8"),
        ("Deposition Follow-Up", "9"),
    ],
)
def test_a_follow_up_study_is_the_study_not_a_treating_report(title, expected):
    """DEMONSTRATES the bug: every one of these answered "1" before.

    "follow-up" says WHEN a visit sits in a course of care, not what the pages ARE - a study, an
    operative report and a lab panel can each be a follow-up. The token sat unqualified in the
    category-1 rule at index 7, ahead of imaging (9), operative (10), deposition (11) and laboratory
    (16), and first match wins. So the rule fired, short-circuited before the embedding and LLM
    stages, and returned confidence='high' with needs_review False - the row summarized with the
    PR-2 treating prompt instead of the diagnostic one, with nothing for a reviewer to catch.

    Same shape as the two defects already fixed here: `laborator` living in rule 3, and "Radiology
    Order" matching `radiolog`.
    """
    assert classification.match_rules(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Follow-Up Visit",
        "Follow Up Office Visit",
        "Follow-Up Evaluation",
        "Follow Up",
        "Progress Report",
        # The precision that makes the guard safe: these name a treating visit OUTRIGHT, so the
        # follow-up token is not the only reason category 1 matched and the modality does not win.
        "Office Visit Follow-Up MRI",
        "Progress Note - MRI Lumbar Spine",
        "PR-2 Follow-Up MRI",
    ],
)
def test_a_follow_up_visit_is_still_a_treating_report(title):
    """GUARDS against over-correcting. Measured on all 1,478 distinct titles on the box: ZERO change
    their answer, and zero carry a follow-up token beside a modality token at all - so this is a
    statement of intent for the day a title carries both, not a fix for observed loss.

    The alternative was measured and rejected: qualifying the token so it only matched "follow-up
    visit" and friends moved 4 real titles from 1 to no-rule-at-all.
    """
    assert classification.match_rules(title) == "1"


def test_stopping_a_run_is_not_reported_as_an_llm_failure(monkeypatch):
    """DEMONSTRATES the bug. The provider raises JobCancelled out of its own cancellable sleep as a
    cooperative control-flow signal - Gemini via the `generate_with_retry` it wraps, vLLM directly -
    meant to unwind through the categorize pool to _run. The bare `except Exception` caught it,
    logged "LLM classification failed", and returned None - so classify() answered from the
    embedding alone, and the job log blamed the model for a deliberate user action."""
    from app.worker.failures import JobCancelled

    def cancelled(*a, **k):
        raise JobCancelled(3, 170)

    _stub_provider(monkeypatch, cancelled)

    with pytest.raises(JobCancelled):
        classification.llm_classify("Progress Report")


def test_a_real_llm_failure_is_still_swallowed(monkeypatch):
    """GUARDS the other direction: an unavailable LLM must stay non-fatal, so the cascade falls back
    to the embedding with needs_review set. Only the cancel signal escapes."""

    def boom(*a, **k):
        raise RuntimeError("the backend is unhappy")

    _stub_provider(monkeypatch, boom)

    assert classification.llm_classify("Progress Report") is None


# ---------------------------------------------------------------------------------------------
# An email is administrative however it is titled. `^\s*e-?mail\s*$` matched only a title that IS
# the word, so anything an email was ABOUT fell through - and where that something was an evaluator,
# the bare `ame`/`qme` in rule 13 answered it. Found in a real record on 2026-08-31, delivered:
#
#     Email - QME Report/records   -> 13, summarized with the evaluation checklist
#
# Same defect and the same argument as `(ame|qme|pqme) letter`, fixed there in #119 and missed here.
# The reviewers name "mails" in an excluded-types list, so the destination is not in doubt.
@pytest.mark.parametrize(
    "title",
    [
        "Email",
        "E-mail",
        "EMAIL",
        "Emails",
        "Email Chain",
        "Email from the claims examiner",
        "Email - AME Evaluation",
        "E-mails regarding scheduling",
        # NOT "Email - QME Report/records", which is the row that FOUND this: it carries a document
        # NOUN, so the `_DOCUMENT_NOUN` valve stands the administrative rule down and rule 13
        # answers. Document beats wrapper, pinned by test_evaluation_reports_survive_their_cover_page
        # and deliberately not overridden - see the note on _PAPERWORK_ABOUT_A_DOCUMENT. So this
        # change fixes the family and leaves that one row, which is reported rather than forced.
    ],
)
def test_an_email_is_administrative_however_it_is_titled(title):
    assert classification.match_rules(title) == classification.DEFAULT_ID


# The safety property #119 established for letters, restated for emails: standing the administrative
# rule down is not the same as claiming the category. A title naming a real document type keeps it,
# because the valve withholds ONLY the evaluator mention.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Email - MRI of the Lumbar Spine", "3"),
        ("Email - Operative Report", "8"),
        ("Email - Deposition Transcript", "9"),
        ("Email - Laboratory Results", "14"),
        # A SUPPLEMENTAL QME report is a document type of its own (12), not a bare evaluator
        # mention, so it survives where the plain "QME Report" does not.
        ("Email - Supplemental QME Report", "12"),
    ],
)
def test_a_real_document_type_in_an_email_title_still_wins(title, expected):
    assert classification.match_rules(title) == expected


# The trailing word boundary. Without it `e-?mails?` would swallow "Emailed", turning a progress
# report that happens to have been emailed into paperwork - which is content loss, the direction
# that matters.
@pytest.mark.parametrize(
    ("title", "expected"),
    [("Emailed Progress Report", "1"), ("Emailing Instructions", None)],
)
def test_emailed_is_not_an_email(title, expected):
    assert classification.match_rules(title) == expected


# The anchor. An email is one when the title OPENS with it; a clinical document that mentions email
# further in is not, or "Progress Report - please email the patient" becomes paperwork.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Progress Report - sent by email", "1"),
        ("Operative Report forwarded via e-mail", "8"),
    ],
)
def test_an_email_mentioned_later_in_a_title_is_not_an_email(title, expected):
    assert classification.match_rules(title) == expected


def test_the_paperwork_valve_still_covers_what_it_covered_before():
    """`_PAPERWORK_ABOUT_A_DOCUMENT` gained the email alternative; its original one must still fire.

    That pattern is what stops `_DOCUMENT_NOUN` standing the administrative rules down on the word
    "Report" inside "Declaration of Service of Medical Legal Report" - the case #119 and #122 were
    about - so a regression here would quietly re-open that one.
    """
    assert classification.match_rules("Declaration of Service of Medical Legal Report") == "100"
    assert classification.match_rules("Proof of Service of Medical Legal Report") == "100"


# #222. The senior reviewer's instruction is "Yes, do not include the excerpted medical records"
# (#159), and we mostly obeyed it - but nothing PINNED the bare title, so the cascade re-decided it
# per record and eventually answered differently: two rows on that reviewer's own account reached
# category 1, included, and shipped summaries.
#
# #159 deliberately declined to add a rule and was right about the rule it considered. A SUBSTRING
# match on "excerpt" also claims the qualified forms, and the same reviewer's answer carves those
# out - he wants embedded diagnostic studies summarized. `_DOCUMENT_NOUN` cannot rescue them either,
# because "records" is deliberately absent from it. So the predicate is "the title IS the wrapper and
# nothing else", which is what these anchors express and what the second test below defends.
@pytest.mark.parametrize(
    "title",
    [
        "Medical Records Excerpt",
        "Medical Record Excerpt",
        "MEDICAL RECORDS EXCERPTS",
        "  medical records excerpt  ",
        "Medical Excerpted Records",
        "Excerpted Medical Records",
        "Review of Medical Records",
        "Review of the Medical Records",
    ],
)
def test_a_bare_excerpt_wrapper_is_administrative(title):
    assert classification.match_rules(title) == "100"


# The half the substring rule would have broken. These must NOT be claimed: two of them carry no
# `_RULES` match at all, so an administrative hit would send them to DEFAULT_ID and drop real
# content - a diagnostic study in the first case, which is precisely what the reviewer asked to keep.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Medical Record Excerpt - MRI of Right Knee", "3"),  # the study still wins
        ("Medical Record Excerpt - UCLA Medical Center", None),  # cascade decides
        ("Medical Record Excerpt - ABC Occupational Medical Center", None),
        ("Excerpted Medical Records - Lumbar Spine MRI Report", "3"),
    ],
)
def test_a_qualified_excerpt_is_left_to_the_document_it_names(title, expected):
    assert classification.match_rules(title) == expected


def test_the_records_index_is_unchanged_and_not_claimed_by_these_anchors():
    """`medical excerpted records index` already reaches 100 through the pre-existing
    `records? (request|index)` rule, so the anchors here must neither claim it nor take credit for
    it. Pinned because the issue reported its STORED category as 3 - which is an old build's answer,
    not what the rules say today (the stored-vs-current trap)."""
    assert classification.match_rules("medical excerpted records index") == "100"
    assert classification.match_rules("Index of Records") == "100"


# Three answers from the reviewers, 2026-09-01. Each question was asked with our current behaviour
# stated underneath it, so they were reacting to something concrete rather than to an abstraction:
#
#   "A document titled only 'Letter' - summarize or leave out?"   -> "Leave out"
#   "Records Order Summary - summarize or leave out?"             -> "Leave out"
#   "Patient Referral - summarized, and as what?"                 -> "Referral should be
#                                                                    categorized as an
#                                                                    authorization request."
@pytest.mark.parametrize("title", ["Letter", "letters", "LETTER", "  letter  ", "Letters"])
def test_a_bare_letter_is_administrative(title):
    assert classification.match_rules(title) == "100"


# The half an unanchored `\bletters?\b` would have broken. Each of these already had an answer and
# keeps it - the wrapper-plus-a-document case belongs to the document, which is the whole principle
# `test_document_type_beats_administrative_wrapper` above exists to defend.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Letter - Request for Supplemental Report", "100"),
        ("Cover Letter - PR-2 Progress Report", "1"),  # the report wins, as it always has
        ("Transmittal Letter", "100"),
        ("Joint AME Letter", "100"),
        ("Transmittal Letter - MRI Lumbar Spine", "3"),
    ],
)
def test_a_qualified_letter_is_unchanged(title, expected):
    assert classification.match_rules(title) == expected


def test_an_order_summary_is_administrative_and_is_not_over_claimed():
    """Buys determinism rather than a new answer - all 8 rows already reached 100 through the
    cascade and none was included. The value is that the answer stops being re-decided per record,
    which is how the bare excerpt wrapper came to ship two summaries against an instruction."""
    assert classification.match_rules("Records Order Summary") == "100"
    assert classification.match_rules("Patient Order Summary") == "100"
    # "order summary" alone is not claimed: a clinical document summarising orders is not this.
    assert classification.match_rules("Order Summary") is None


@pytest.mark.parametrize(
    "title",
    ["Referral", "Patient Referral", "Medical Referral", "Referral for Authorization", "referrals"],
)
def test_a_referral_is_not_summarized(title):
    """Answered directly 2026-09-13: "Just leave it out. Referrals are not important."

    This is the UNSAFE direction and the PR says so rather than burying it: rows move out of a
    category that ships and into General, where a reviewer cannot see what was dropped. Shipped
    only because the instruction is explicit, recent, and the third answer on the same question.
    """
    assert classification.match_rules(title) == "100"


# The referral rule is LAST in `_RULES` and anchored at the start. Both properties are load-bearing
# and these are the cases that fail if either is lost.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # A THERAPY referral is left out since 2026-12-17 by the therapy paperwork rule (the
        # senior reviewer's error log), the same answer this rule gives.
        ("Acupuncture Referral", "100"),
        ("Chiropractic Referral", "100"),
        ("Referral for MRI Lumbar Spine", "3"),
        # An email is administrative however it is titled (#220). UNANCHORED, `\breferrals?\b`
        # claimed this one and turned an email into an authorization request, because a
        # document-type match outranks an administrative one in `match_rules`. Measured over every
        # title on the box: unanchored moved 22, anchored moves 12, and this is the difference.
        ("Email and Referral Flyer", "100"),
        ("Email - Referral", "100"),
    ],
)
def test_a_title_that_merely_mentions_a_referral_is_not_one(title, expected):
    assert classification.match_rules(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        "Discharge Summary",
        "Hospital Discharge Summary",
        "Medication Discharge Summary Report",
        "Discharge Summary and Instructions",
    ],
)
def test_a_discharge_summary_gets_its_own_category(title):
    """Answered directly 2026-09-08: "Make a new category summarize two things, patient condition,
    and any comment on work status if there."

    It had no rule, and measured over every row on the box the same type was answered SIX different
    ways - 100 fourteen times, then 1, 3, 14, 5 and 8 - across 24 rows / 92 pages, 8 summarized. A
    type answered six ways is wrong whichever answer happens to be right on a given record.
    """
    assert classification.match_rules(title) == "16"


def test_the_discharge_rule_claims_only_a_summary():
    """GUARDS the breadth, and each exclusion is a decision rather than an oversight.

    `discharge report` is named in a reviewer's own excluded-pages list (see the hospital paperwork
    rule), so claiming it as category 16 would contradict that. Nobody has been asked about
    discharge instructions. And a title naming a MORE specific document keeps it - the same
    precedence the emergency-department rule documents, which is why this rule sits last.
    """
    assert classification.match_rules("Discharge Report") is None
    assert classification.match_rules("Discharge Instructions") is None
    assert classification.match_rules("Discharge Summary - Operative Report") == "8"


def test_a_laboratory_discharge_summary_stays_a_laboratory_result():
    """WHEN a laboratory document is titled as a discharge summary, THE SYSTEM SHALL keep it at 14.

    #266's rule claimed it, and that CONTRADICTED the prompt shipped in the same PR: category 16
    tells the model the laboratory results from an admission "have their own place in this record
    and are summarized there", and its two points - condition at discharge, work status - have
    nowhere to put a result. The senior reviewer's answer on hospital stays asks for the labs to be
    summarized, so moving them into a category whose prompt refuses them loses the value with
    nothing on screen to show it.

    Measured on the box before the fix: 2 rows a reviewer had INCLUDED at 14, delivering a lab
    verdict today, moved to 16. Blast radius of the fix is that one title of 1,624 and nothing else.

    The mechanism is ordering, not a special case - `match_rules` returns `matches[0]`, so claiming
    the phrase in the laboratory rule (which sits above) is all it takes. That is the same
    precedence the emergency-department and discharge rules both document.
    """
    assert classification.match_rules("Lab Discharge Summary Report") == "14"
    assert classification.match_rules("Laboratory Discharge Summary") == "14"
    # And the ordinary case is untouched.
    assert classification.match_rules("Discharge Summary") == "16"
    assert classification.match_rules("Hospital Discharge Summary") == "16"
    # A pathology rule further up already claimed the third such title on the box; still does.
    assert classification.match_rules("Surgical Pathology Lab Discharge Summary Report") == "8"


# --- the two ED forms the reviewer actually read, 2026-09-13 -------------------------------------
#
# Three forms were sent as PDFs rather than as phrases, which is why these two are decisions about
# documents rather than about titles. The third is deliberately absent - see the test below it.


@pytest.mark.parametrize(
    "title",
    [
        "Emergency Patient Record",
        "EMERGENCY PATIENT RECORD",
        "Emergency Patient Record - Continued",
    ],
)
def test_an_emergency_patient_record_is_a_visit(title):
    """Answered 2026-09-13 on the form itself: "the first one can be treated like a visit".

    It also left the administrative alternation. An earlier version of this docstring said that
    removal was what made the answer reachable; that is FALSE, and the correction is the useful
    part. Measured with the phrase restored to the alternation AND present in the
    emergency-department rule, `match_rules` still answers 1 - because a document-type rule
    outranks an administrative hit, which `match_rules`' own docstring states and
    `test_a_wrapper_naming_a_real_document_still_answers_the_document` already pins.

    So the removal buys the two lists agreeing about what this document is, not reachability.

    The phrase reached that list from a human exclusion list naming it verbatim (#134), so this is
    the second time on this PR that exclusion-list evidence has been overturned by asking. The
    caveat #134 wrote beside its own evidence - named on ONE list is not named on all - keeps
    being the thing that matters.
    """
    assert classification.match_rules(title) == "1"


@pytest.mark.parametrize(
    "title",
    [
        "Emergency Nursing Initial Assessment Form",
        "Emergency Nursing Continuing Assessment Form",
        "Nursing Assessment Form",
    ],
)
def test_the_emergency_nursing_assessment_form_is_not_summarized(title):
    """Answered 2026-09-13: "the third one doesn't need to be summarized".

    It had NO rule before, so the cascade re-decided it on every record and the same form was
    answered differently in different ones. This buys determinism on a document the reviewer has
    now read and ruled on.
    """
    assert classification.match_rules(title) == "100"


def test_a_non_nursing_assessment_form_is_not_claimed():
    """`\\bnursing\\b` is REQUIRED in that pattern, and this is why.

    Without it the rule claims any "assessment form", and a functional or psychological assessment
    is a clinical document that ships. The reviewer answered about a nursing intake form, so the
    rule may only reach a nursing intake form.
    """
    assert classification.match_rules("Functional Assessment Form") is None
    assert classification.match_rules("Functional Capacity Assessment Form") is None


@pytest.mark.parametrize(
    "title",
    ["ED NSG Rapid Triage", "Rapid Triage", "ED Nursing Rapid Triage Form"],
)
def test_the_rapid_triage_sheet_is_deliberately_still_unruled(title):
    """THE ANSWER WAS "not sure since it's hard to read", AND THAT IS NOT AN INSTRUCTION.

    A GUARD, and it passes on main - nothing changed for this form. It is here because the other
    two forms in the same attachment DID get rules on the same day, so the obvious next edit is to
    complete the set. Writing one would be our guess wearing the reviewer's authority.

    `triage` already fails the emergency-department rule on purpose (the intake carve-out), so it
    keeps reaching the cascade exactly as it does today and the question stays open.
    """
    assert classification.match_rules(title) is None


# ---------------------------------------------------------------------------------------------
# THE CASCADE ITSELF, AND THE EMBEDDING HALF OF THE MODULE.
#
# Everything above this line exercises `match_rules` and `llm_classify`. `classify()` - the public
# entry point the segment worker actually calls - had no test at all, and neither did the embedding
# path it arbitrates over, because `sentence-transformers` is an OPTIONAL extra (pyproject.toml,
# group `classifier`) that the web tier and CI do not install. Nothing below imports it: the model
# is injected through `sys.modules`, so the suite stays runnable wherever the package is absent and
# no test downloads a model.

# A title no rule answers, so the cascade below it actually runs. Pinned by its own test rather than
# assumed in eight others - if the rule table ever grows to cover it, one test says so by name
# instead of eight failing for a reason that has nothing to do with what they assert.
_UNRULED = "Zzz Unclassifiable Alpha"

# Three categories, deliberately shaped: two carry examples and the third has NO "examples" key at
# all, which is the arm of `_corpus`'s `or []` a well-formed database row never reaches.
_FAKE_CATALOG = [
    {
        "id": "1",
        "name": "Progress Report",
        "description": "A treating physician's visit note.",
        "examples": ["PR-2", "Office visit note"],
    },
    {
        "id": "3",
        "name": "Diagnostic Study",
        "description": "Imaging and specimen results.",
        "examples": ["MRI lumbar spine"],
    },
    {"id": "100", "name": "General", "description": "Administrative paperwork."},
]


@pytest.fixture
def isolated_catalog(monkeypatch):
    """Pin every module global the cascade caches in, so one test cannot poison the other 1800.

    `monkeypatch.setattr` records the ORIGINAL value and restores it at teardown whatever happens in
    between - including the `global` assignments `_encode` and `_refresh_locked` make, which a
    cleanup line in the test body would miss on any failure path.
    """
    for name in ("_model", "_category_index", "_catalog_categories"):
        monkeypatch.setattr(classification, name, None)
    monkeypatch.setattr(classification, "_catalog_version_seen", None)
    monkeypatch.setattr(classification, "_catalog_text_cache", "")


def _stub_catalog(monkeypatch, categories=None, version=7):
    """Serve the catalog from constants at a fixed revision, instead of from the database."""
    monkeypatch.setattr(
        classification, "_auto_assign_categories", lambda: list(categories or _FAKE_CATALOG)
    )
    monkeypatch.setattr(classification, "_catalog_version", lambda: version)


def _stub_encode(monkeypatch, query_vector=(0.0, 1.0, 0.0)):
    """Replace the sentence-transformers call with fixed unit vectors; returns the call log.

    The catalog corpora encode to the rows of the identity matrix and a query encodes to
    `query_vector`, so `matrix @ vec` has one unambiguous winner and the assertion can name WHICH
    category won rather than merely that something did. Corpora and queries are told apart by count:
    the three corpora go in together, a query goes in alone.
    """
    calls = []

    def fake(texts):
        texts = list(texts)
        calls.append(texts)
        if len(texts) == 1:
            return np.array([list(query_vector)])
        return np.eye(len(texts))

    monkeypatch.setattr(classification, "_encode", fake)
    return calls


def _stub_votes(monkeypatch, embedding, llm):
    """Answer the two voters directly; `embedding` is an (id, score) pair or an Exception to raise.

    `classify()`'s job is the ARBITRATION between two votes, so the voters themselves are replaced -
    each has its own tests. The returned dict records the text each voter received, which is what
    pins the page-text-or-title choice and proves a short-circuited path spent no model call.
    """
    seen = {}

    def _embed(text):
        seen["embed"] = text
        if isinstance(embedding, Exception):
            raise embedding
        return embedding

    def _llm(text):
        seen["llm"] = text
        return llm

    monkeypatch.setattr(classification, "embed_classify", _embed)
    monkeypatch.setattr(classification, "llm_classify", _llm)
    return seen


def test_the_unruled_fixture_title_really_is_unruled():
    """THE SYSTEM SHALL leave `_UNRULED` unmatched, or every cascade test below is short-circuited.

    Load-bearing, not setup noise: `classify()` returns on a rule match before it reaches either
    voter, so a title that quietly started matching would leave eight tests asserting the rules path
    while claiming to test arbitration.
    """
    assert classification.match_rules(_UNRULED) is None


def test_a_category_without_examples_still_yields_a_corpus():
    """WHERE a catalog row carries no examples, THE SYSTEM SHALL still build its corpus text."""
    assert classification._corpus(_FAKE_CATALOG[0]) == (
        "Progress Report. A treating physician's visit note. Examples: PR-2; Office visit note"
    )
    assert classification._corpus(_FAKE_CATALOG[2]) == (
        "General. Administrative paperwork. Examples: "
    )


@pytest.mark.usefixtures("isolated_catalog")
def test_the_catalog_corpora_are_encoded_once_and_reused(monkeypatch):
    """WHEN the catalog revision has not changed, THE SYSTEM SHALL reuse the encoded matrix.

    The matrix is the one expensive artefact in the cascade - one encode per category, and rebuilt
    per call it would land on every sub-document of a 2,600-page record.
    """
    _stub_catalog(monkeypatch)
    calls = _stub_encode(monkeypatch)

    ids_first, matrix_first = classification._category_vectors()
    ids_again, matrix_again = classification._category_vectors()

    assert ids_first == ["1", "3", "100"]
    assert ids_again == ids_first
    assert matrix_again is matrix_first
    assert len(calls) == 1, "the second call rebuilt the matrix instead of reusing it"


@pytest.mark.usefixtures("isolated_catalog")
def test_dropping_the_cache_rebuilds_the_matrix(monkeypatch):
    """WHEN reset_catalog_cache() runs, THE SYSTEM SHALL encode the corpora again on the next use.

    The half of the cache contract the test above cannot see. A test that only proves the matrix is
    KEPT passes just as well against code that could never refresh it - and a worker holding a stale
    matrix would classify against the old category set after a catalog migration ships.

    PROBING THIS ONE NEEDS A TWO-LINE MUTATION, which is worth knowing before concluding it is
    inert. `_category_index = None` appears in BOTH `reset_catalog_cache` and `_refresh_locked`
    and either alone is sufficient, so deleting one reads as a no-op. Deleting both fails this test
    by name - measured 2026-09-17.
    """
    _stub_catalog(monkeypatch)
    calls = _stub_encode(monkeypatch)

    classification._category_vectors()
    classification.reset_catalog_cache()
    classification._category_vectors()

    assert len(calls) == 2


@pytest.mark.parametrize(
    "query_vector,expected",
    [((1.0, 0.0, 0.0), "1"), ((0.0, 1.0, 0.0), "3"), ((0.0, 0.0, 1.0), "100")],
)
@pytest.mark.usefixtures("isolated_catalog")
def test_the_nearest_category_wins_with_its_cosine_score(monkeypatch, query_vector, expected):
    """WHEN embed_classify runs, THE SYSTEM SHALL return the nearest category id and its score.

    Parametrized over all three directions because a single case cannot tell an argmax from a
    constant - each category must win when the query points at it.
    """
    _stub_catalog(monkeypatch)
    _stub_encode(monkeypatch, query_vector=query_vector)

    category, score = classification.embed_classify("some document text")

    assert category == expected
    assert score == pytest.approx(1.0)
    assert isinstance(score, float), "the caller stores this; a numpy scalar is not JSON"


@pytest.mark.usefixtures("isolated_catalog")
def test_the_embedding_model_is_loaded_once_and_kept(monkeypatch):
    """WHEN _encode runs twice, THE SYSTEM SHALL construct SentenceTransformer exactly once.

    The load-once contract is the whole reason the `_model` global exists: constructing it per call
    would re-read the model on every sub-document. The package is injected rather than installed
    because it is an optional extra the web tier and CI do not carry - which is also what keeps this
    test from downloading a model.
    """
    loaded, encoded = [], []

    class _FakeSentenceTransformer:
        def __init__(self, name):
            loaded.append(name)

        def encode(self, texts, normalize_embeddings=False):
            encoded.append((list(texts), normalize_embeddings))
            return [[1.0, 0.0] for _ in texts]

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=_FakeSentenceTransformer),
    )

    first = classification._encode(["one"])
    classification._encode(["two", "three"])

    assert loaded == [classification._EMBED_MODEL_NAME], "the model was constructed more than once"
    assert isinstance(first, np.ndarray), "callers do matrix arithmetic on this"
    assert [texts for texts, _ in encoded] == [["one"], ["two", "three"]]
    assert all(normalized for _, normalized in encoded), "cosine similarity assumes unit vectors"


def test_an_unreachable_database_reports_no_catalog_revision(monkeypatch):
    """IF the database is unavailable, THEN _catalog_version SHALL answer -1 rather than raise.

    -1 never equals a real revision, so the caller reloads rather than trusting a cache it cannot
    validate. A bare unit test takes this path, and so does any tier without a worker engine.
    """

    def unreachable():
        raise RuntimeError("no database here")

    monkeypatch.setattr(classification, "get_sessionmaker", unreachable)

    assert classification._catalog_version() == -1


def test_an_unreachable_database_falls_back_to_the_taxonomy_constants(monkeypatch):
    """IF the database is unavailable, THEN the auto-assignable set SHALL come from CATEGORIES."""

    def unreachable():
        raise RuntimeError("no database here")

    monkeypatch.setattr(classification, "get_sessionmaker", unreachable)

    rows = classification._auto_assign_categories()

    assert [row["id"] for row in rows] == [c.id for c in CATEGORIES.values()]
    assert all({"id", "name", "description", "examples"} <= set(row) for row in rows)


def test_an_empty_catalog_table_falls_back_to_the_taxonomy_constants(monkeypatch):
    """IF the catalog holds no auto-assignable rows, THEN the constants SHALL answer instead.

    A different arm from the unreachable-database case above: the session opens and the query
    succeeds, returning nothing. Without it a merely EMPTY database - a fresh test database before
    seeding - would classify every document against an empty category set.
    """

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(classification, "get_sessionmaker", lambda: _Session)
    monkeypatch.setattr(classification.catalog, "get_categories", lambda *_a, **_k: [])

    rows = classification._auto_assign_categories()

    assert [row["id"] for row in rows] == [c.id for c in CATEGORIES.values()]


def test_a_matched_rule_answers_without_consulting_either_model(monkeypatch):
    """WHEN a deterministic rule matches the title, THE SYSTEM SHALL answer from it alone.

    The cheap path, and the one that must not spend a model call: rules fire on a large share of a
    record's sub-documents, so a regression that let this fall through would multiply the model
    calls by roughly the size of the record.
    """
    seen = _stub_votes(monkeypatch, embedding=("3", 0.9), llm="1")
    title = "Routing Slip"
    ruled = classification.match_rules(title)
    assert ruled is not None, "control: the rule this test rides on still fires"

    result = classification.classify(title)

    assert result == classification.Classification(ruled, "high", "rules", needs_review=False)
    assert seen == {}, "a matched rule spent a model call"


def test_a_document_with_no_text_is_flagged_rather_than_guessed(monkeypatch):
    """WHEN there is nothing to classify, THE SYSTEM SHALL return the catch-all for review."""
    seen = _stub_votes(monkeypatch, embedding=("3", 0.9), llm="1")

    result = classification.classify("   ", page_text="  ")

    assert result == classification.Classification(DEFAULT_ID, "low", "empty", needs_review=True)
    assert seen == {}, "an empty document spent a model call"


def test_the_page_text_is_classified_when_present_and_the_title_when_not(monkeypatch):
    """WHERE page text is supplied, THE SYSTEM SHALL classify it; otherwise the title.

    The title is a one-line label and the page text is the document, so which of the two reaches the
    voters decides what is actually being classified.
    """
    seen = _stub_votes(monkeypatch, embedding=("1", 0.5), llm="1")
    classification.classify(_UNRULED, page_text="the first page body")
    assert seen["embed"] == "the first page body"
    assert seen["llm"] == "the first page body"

    fallen_back = _stub_votes(monkeypatch, embedding=("1", 0.5), llm="1")
    classification.classify(_UNRULED)
    assert fallen_back["embed"] == _UNRULED


def test_two_absent_votes_leave_the_document_unclassified(monkeypatch):
    """WHEN neither voter answers, THE SYSTEM SHALL return the catch-all with needs_review set.

    Also pins that a failed embedding does not abort the cascade: the LLM is still asked.
    """
    seen = _stub_votes(monkeypatch, embedding=RuntimeError("the model is not installed"), llm=None)

    result = classification.classify(_UNRULED)

    assert result == classification.Classification(
        DEFAULT_ID, "low", "no-signal", needs_review=True
    )
    assert seen["llm"] == _UNRULED, "the LLM was skipped after the embedding failed"


def test_an_absent_llm_leaves_the_embedding_answering_alone(monkeypatch):
    """WHEN the LLM does not answer, THE SYSTEM SHALL keep the embedding's id and ask for review."""
    _stub_votes(monkeypatch, embedding=("3", 0.88), llm=None)

    assert classification.classify(_UNRULED) == classification.Classification(
        "3", "low", "embedding-only", needs_review=True
    )


def test_an_unusable_embedding_leaves_the_llm_answering_alone(monkeypatch):
    """WHEN the embedding is unavailable, THE SYSTEM SHALL keep the LLM's id and ask for review.

    This is the WEB tier's normal state, not an exotic failure: `sentence-transformers` ships only
    with the classifier image, so anything classifying outside the segment worker lands here.
    """
    _stub_votes(
        monkeypatch, embedding=RuntimeError("no sentence-transformers on the web tier"), llm="13"
    )

    assert classification.classify(_UNRULED) == classification.Classification(
        "13", "low", "llm-only", needs_review=True
    )


def test_two_agreeing_votes_are_confident(monkeypatch):
    """WHEN both voters return the same id, THE SYSTEM SHALL answer high-confidence and unflagged.

    The only path in the cascade that reaches a reviewer unflagged other than a rule match.
    """
    _stub_votes(monkeypatch, embedding=("13", 0.7), llm="13")

    assert classification.classify(_UNRULED) == classification.Classification(
        "13", "high", "llm+embedding", needs_review=False
    )


def test_a_disagreement_keeps_the_llm_answer_and_asks_for_review(monkeypatch):
    """WHEN the two votes differ, THE SYSTEM SHALL return the LLM's id with needs_review set.

    WHICH vote survives is the behavioural claim and it is not symmetric - the embedding's answer is
    discarded. A reviewer sees the LLM's category flagged, never the embedding's, so a change here
    would silently alter what the correction queue is arguing about.
    """
    _stub_votes(monkeypatch, embedding=("3", 0.9), llm="13")

    assert classification.classify(_UNRULED) == classification.Classification(
        "13", "low", "llm-disagree", needs_review=True
    )


# --- job description -> its own category 17, 2026-09-24 ------------------------------------------
# Measured on the live box before the rule: 22 rows / 49 pages, every one in 100, five ticked for
# summary by hand. Replayed over all 3,002 distinct titles there: 8 move, every one None -> 17.
@pytest.mark.parametrize(
    "title",
    [
        "Job Description",
        "Description of Employee's Job Duties",
        "Job Requirements",
        "Acme Corporation Job Description",
        "Job Description - Custodian",
        "Essential Functions Job Description",
        "Position Description",
        "Job Analysis",
    ],
)
def test_a_job_description_gets_its_own_category(title):
    """DEMONSTRATES the rule: on origin/main every one of these answered None and landed in 100."""
    assert classification.match_rules(title) == "17"


def test_a_report_that_mentions_the_job_keeps_its_own_category():
    """GUARD: the rule sits last, so a real report whose title names a job description as well keeps
    that report's answer, and the treating reports that discuss work are untouched."""
    assert classification.match_rules("QME Report and Job Description") == "13"
    assert classification.match_rules("Work Status Report") == "1"
    assert classification.match_rules("Physician's Return-to-Work & Voucher Report") == "1"


@pytest.mark.parametrize(
    "title",
    [
        "Compromise and Release",
        "COMPROMISE & RELEASE",
        "Workers' Compensation Appeals Board - Compromise and Release",
        "Answer to Application for Adjudication of Claim",
    ],
)
def test_the_settlement_and_the_answer_are_workers_comp_forms(title):
    """A Compromise and Release matched no rule and was sent to General, unsummarized; the reviewers
    asked for its settlement amount. The Answer already reached 7 and is pinned beside it."""
    assert classification.match_rules(title) == "7"


@pytest.mark.parametrize(
    "title",
    ["Compromise and Release - Cover Letter", "Proof of Service - Compromise and Release"],
)
def test_paperwork_about_a_settlement_stays_general(title):
    """GUARD: a document-type rule outranks an administrative one, so without its guard the new
    rule would have pulled these two live titles out of General."""
    assert classification.match_rules(title) == "100"


# --- On our model, a bare "Progress Note" is decided from its pages -------------------------------


def _on_backend(monkeypatch, backend):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_backend", backend)
    monkeypatch.setattr(settings, "llm_backend_overrides", "")


def _votes(monkeypatch, embed, llm, seen=None):
    """Stub both cascade votes; record the text each was asked about in `seen`."""

    def _embed(text):
        if seen is not None:
            seen.append(("embed", text))
        return (embed, 0.9) if embed else (None, 0.0)

    def _llm(text, model=None):
        if seen is not None:
            seen.append(("llm", text))
        return llm

    monkeypatch.setattr(classification, "embed_classify", _embed)
    monkeypatch.setattr(classification, "llm_classify", _llm)


def _no_model_call(monkeypatch):
    def _refuse(*_a, **_k):
        raise AssertionError("a rule-decided title must not reach the cascade")

    monkeypatch.setattr(classification, "embed_classify", _refuse)
    monkeypatch.setattr(classification, "llm_classify", _refuse)


@pytest.mark.parametrize(
    ("title", "bare"),
    [
        ("Progress Note", True),
        ("Progress Notes", True),
        ("Follow-Up Progress Note", True),
        ("PR-2 Progress Note", False),
        ("Progress Report", False),
        ("Office Visit Progress Note", False),
        ("Work Status Progress Note", False),
        # Rule 5 sits above rule 1 and answers these on its own word.
        ("Physical Therapy Progress Note", False),
        ("Chiropractic Progress Note", False),
        # A different rule answering 1 has a reason of its own.
        ("History and Physical Progress Note", False),
        ("Emergency Department Record Progress Note", False),
        ("MRI of the Lumbar Spine", False),
    ],
)
def test_a_bare_progress_note_is_one_whose_only_category_one_reason_is_that_token(title, bare):
    assert classification.bare_progress_note(title) is bare


@pytest.mark.parametrize(
    ("title", "bare"),
    [
        ("Follow Up Visit", True),
        ("FOLLOW UP VISIT", True),
        ("Follow-Up", True),
        ("Follow-up Appointment", True),
        ("Follow-Up Progress Note", True),
        # Another rule-1 token names the visit outright, so the rule keeps it.
        ("Office Visit Follow-Up", False),
        ("PR-2 Follow-Up Report", False),
        ("Work Status Follow-Up", False),
        # A different rule answers on its own word.
        ("Physical Therapy Follow-Up", False),
        ("Emergency Department Record Follow-Up", False),
        ("Follow-Up MRI of the Lumbar Spine", False),
        ("Progress Note", False),
    ],
)
def test_a_bare_follow_up_is_one_whose_only_category_one_reason_is_that_token(title, bare):
    assert classification.bare_follow_up(title) is bare


@pytest.mark.parametrize(
    ("title", "bare"),
    [
        ("Progress Report", True),
        ("PROGRESS REPORT", True),
        ("Secondary Treating Physician Progress Report", True),
        # The primary treating physician's progress report is a PR-2 by definition.
        ("Primary Treating Physician's Progress Report", False),
        ("PTP Progress Report", False),
        # Another rule-1 token names the visit outright, so the rule keeps it.
        ("PR-2 Progress Report", False),
        ("Office Visit Progress Report", False),
        ("Follow-Up Progress Report", False),
        ("Work Status Progress Report", False),
        # Rule 5 sits above rule 1 and answers these on its own word.
        ("Physical Therapy Progress Report", False),
        ("Chiropractic Progress Report", False),
        ("Progress Note", False),
    ],
)
def test_a_bare_progress_report_is_one_whose_only_category_one_reason_is_that_token(title, bare):
    assert classification.bare_progress_report(title) is bare


def test_on_our_model_the_pages_decide_a_bare_progress_report(monkeypatch):
    """Measured 2026-10-22: on our model's titles the rule was right on 6 of 10 such rows."""
    _on_backend(monkeypatch, "vllm")
    _no_model_call(monkeypatch)
    assert classification.classify("Progress Report") == classification.Classification(
        "1", "low", "rules", needs_review=True
    )

    seen = []
    _votes(monkeypatch, "5", "5", seen)
    pages = "Physical therapy re-evaluation by Jane Roe, P.T., D.P.T."

    result = classification.classify("Progress Report", page_text=pages)

    assert result == classification.Classification("5", "high", "llm+embedding", needs_review=False)
    assert seen == [("embed", pages), ("llm", pages)]


def test_on_gemini_a_bare_progress_report_is_still_decided_by_the_rule(monkeypatch):
    """GUARD: Gemini is untouched."""
    _on_backend(monkeypatch, "gemini")
    _no_model_call(monkeypatch)

    result = classification.classify("Progress Report", page_text="any page text")

    assert result == classification.Classification("1", "high", "rules", needs_review=False)


def test_on_our_model_the_pages_decide_a_bare_follow_up_visit(monkeypatch):
    """Measured 2026-10-15: reviewers filed bare follow-up titles 5 on 13 rows and 1 on 9."""
    _on_backend(monkeypatch, "vllm")
    _no_model_call(monkeypatch)
    assert classification.classify("Follow Up Visit") == classification.Classification(
        "1", "low", "rules", needs_review=True
    )

    seen = []
    _votes(monkeypatch, "5", "5", seen)
    pages = "Chiropractic adjustment performed by John Doe, D.C."

    result = classification.classify("Follow Up Visit", page_text=pages)

    assert result == classification.Classification("5", "high", "llm+embedding", needs_review=False)
    assert seen == [("embed", pages), ("llm", pages)]


def test_on_gemini_a_bare_follow_up_is_still_decided_by_the_rule(monkeypatch):
    """GUARD: Gemini is untouched."""
    _on_backend(monkeypatch, "gemini")
    _no_model_call(monkeypatch)

    result = classification.classify("Follow Up Visit", page_text="any page text")

    assert result == classification.Classification("1", "high", "rules", needs_review=False)


def test_every_other_treating_token_still_keeps_the_rule():
    """GUARD: the exemption is derived from rule 1's own token list, so a token added there later
    keeps its rule answer without anyone remembering this list."""
    for token in classification._TREATING_VISIT_TOKENS.split("|"):
        if token == "progress note":
            continue
        assert classification._OTHER_TREATING_TOKENS.pattern.count(token) == 1, token


def test_on_gemini_a_bare_progress_note_is_still_decided_by_the_rule(monkeypatch):
    """GUARD: Gemini is untouched - the rule answers, confidently, and no model is asked."""
    _on_backend(monkeypatch, "gemini")
    _no_model_call(monkeypatch)

    for page_text in (None, "Patient seen by John Doe, D.C., for chiropractic adjustment."):
        result = classification.classify("Progress Note", page_text=page_text)
        assert result == classification.Classification("1", "high", "rules", needs_review=False)


def test_on_our_model_a_bare_progress_note_asks_for_its_pages(monkeypatch):
    """Asked on the title alone it answers the rule's 1 flagged for review - the signal that makes
    _categorize come back with the row's first pages - and asks no model about the bare title."""
    _on_backend(monkeypatch, "vllm")
    _no_model_call(monkeypatch)

    result = classification.classify("Progress Note")

    assert result == classification.Classification("1", "low", "rules", needs_review=True)


def test_on_our_model_the_pages_decide_a_bare_progress_note(monkeypatch):
    _on_backend(monkeypatch, "vllm")
    seen = []
    _votes(monkeypatch, "5", "5", seen)
    pages = "Patient seen by John Doe, D.C., for chiropractic adjustment."

    result = classification.classify("Progress Note", page_text=pages)

    assert result == classification.Classification("5", "high", "llm+embedding", needs_review=False)
    assert seen == [("embed", pages), ("llm", pages)]


def test_on_our_model_other_treating_titles_keep_the_rule(monkeypatch):
    _on_backend(monkeypatch, "vllm")
    _no_model_call(monkeypatch)

    for title in (
        "PR-2 Progress Note",
        "Primary Treating Physician's Progress Report",
        "Office Visit",
        "Physical Therapy Progress Note",
    ):
        result = classification.classify(title, page_text="any page text")
        assert result.method == "rules"
        assert result.needs_review is False


def test_on_our_model_no_vote_on_the_pages_keeps_the_rule_answer_flagged(monkeypatch):
    """Neither vote came back: the rule's 1 beats General's 100 as a guess, and stays flagged."""
    _on_backend(monkeypatch, "vllm")
    _votes(monkeypatch, None, None)

    result = classification.classify("Progress Note", page_text="unreadable")

    assert result == classification.Classification("1", "low", "rules", needs_review=True)


@pytest.mark.parametrize(
    ("title", "embed", "llm", "rule"),
    [
        # Both votes say General: still not General.
        ("Progress Note", "100", "100", "1"),
        # One vote says General, the other a treating category - the LLM's answer would win.
        ("Follow Up Visit", "5", "100", "1"),
        # One vote only, and it is General.
        ("Progress Note", None, "100", "1"),
        ("Progress Note", "100", None, "1"),
        # The authorization deferral is held to the same rule: its rule answers 10.
        ("Treating Physician Report - Request for Authorization", "100", "100", "10"),
    ],
)
def test_on_our_model_a_deferred_title_is_never_answered_general(
    monkeypatch, title, embed, llm, rule
):
    """General is unticked by default, so a General answer would drop a treating report from the
    summary. Reviewers filed 2 of 488 such rows General on the live box's read-only copy."""
    _on_backend(monkeypatch, "vllm")
    _votes(monkeypatch, embed, llm)

    result = classification.classify(title, page_text="page text of a visit")

    assert result == classification.Classification(rule, "low", "rules", needs_review=True)


def test_on_our_model_a_deferred_title_still_moves_between_treating_categories(monkeypatch):
    """GUARD: the never-General rule touches only General - a disagreement between two treating
    categories keeps the LLM's answer, flagged, exactly as before."""
    _on_backend(monkeypatch, "vllm")
    _votes(monkeypatch, "1", "5")

    result = classification.classify("Progress Note", page_text="page text of a visit")

    assert result == classification.Classification("5", "low", "llm-disagree", needs_review=True)


def test_a_title_no_rule_answers_can_still_be_general(monkeypatch):
    """GUARD: only a DEFERRED title is held off General. A title no rule answers is decided by the
    votes alone, General included, on either backend."""
    for backend in ("vllm", "gemini"):
        _on_backend(monkeypatch, backend)
        _votes(monkeypatch, "100", "100")

        result = classification.classify("Encounter Note", page_text="fax cover sheet")

        assert result == classification.Classification(
            "100", "high", "llm+embedding", needs_review=False
        )


def test_on_our_model_categorize_reads_the_pages_of_a_bare_progress_note(monkeypatch):
    """The whole path through segment_engine: the title-only answer escalates, the row's first pages
    are read, and the pages' answer is the one stored."""
    from app.services import segment_engine as se

    _on_backend(monkeypatch, "vllm")
    _votes(monkeypatch, "5", "5")
    read = []

    def _page(p):
        read.append(p)
        return f"page {p}: chiropractic adjustment by a D.C."

    row = se._categorize(
        "x.pdf", {"start": 4, "end": 9, "title": "Progress Note", "date": "-", "flag": "-"}, _page
    )

    assert row["category"] == "5"
    assert row["method"] == "llm+embedding"
    assert read == [4, 5, 6]
    assert row["flag"] == "-"


def test_on_gemini_categorize_never_reads_the_pages_of_a_progress_note(monkeypatch):
    """GUARD: the same row on Gemini is decided by the title rule and its pages are never read."""
    from app.services import segment_engine as se

    _on_backend(monkeypatch, "gemini")
    _no_model_call(monkeypatch)

    def _page(p):
        raise AssertionError("Gemini must not read the pages of a rule-decided row")

    row = se._categorize(
        "x.pdf", {"start": 4, "end": 9, "title": "Progress Note", "date": "-", "flag": "-"}, _page
    )

    assert row["category"] == "1"
    assert row["method"] == "rules"
    assert row["flag"] == "-"


# --- On our model, a treating report that names an authorization request is decided from its pages


@pytest.mark.parametrize(
    ("title", "deferred"),
    [
        ("Treating Physician Report - Request for Authorization", True),
        ("Secondary Treating Physician's Report and Request for Authorization", True),
        # The PTP's own request, naming no report: still the authorization rule's 10, deferred.
        ("Primary Treating Physician's Request for Authorization", True),
        # Since 2026-12-10 the PRIMARY treating physician's report with an RFA has its own rule
        # (1, its initial report 2) on both models, so it is no longer the authorization rule's.
        ("Primary Treating Physician's Report and Request for Authorization", False),
        ("PTP Report / RFA", False),
        # A rule-1 token already answers 1: rule 1 sits above the authorization rule.
        ("Primary Treating Physician's PR-2 and Request for Authorization", False),
        # The authorization request on its own keeps 10 - reviewers chose it on 288 of 292 rows.
        ("Request for Authorization", False),
        ("RFA", False),
        # A treating report with no authorization request is not the rule's answer at all.
        ("Primary Treating Physician's Report", False),
    ],
)
def test_a_treating_report_naming_an_authorization_is_recognised(title, deferred):
    assert classification.treating_report_with_authorization(title) is deferred


def test_on_gemini_a_treating_report_with_an_authorization_keeps_the_rule(monkeypatch):
    """GUARD: Gemini is untouched - the authorization rule answers 10 and no model is asked."""
    _on_backend(monkeypatch, "gemini")
    _no_model_call(monkeypatch)
    title = "Treating Physician Report - Request for Authorization"

    for page_text in (None, "Primary treating physician report. Request for authorization below."):
        result = classification.classify(title, page_text=page_text)
        assert result == classification.Classification("10", "high", "rules", needs_review=False)


def test_on_our_model_the_pages_decide_a_treating_report_with_an_authorization(monkeypatch):
    _on_backend(monkeypatch, "vllm")
    title = "Treating Physician Report - Request for Authorization"
    _no_model_call(monkeypatch)
    asked = classification.classify(title)
    assert asked == classification.Classification("10", "low", "rules", needs_review=True)

    seen = []
    _votes(monkeypatch, "1", "1", seen)
    pages = "Subjective complaints. Objective findings. Work status. Request for authorization."

    result = classification.classify(title, page_text=pages)

    assert result == classification.Classification("1", "high", "llm+embedding", needs_review=False)
    assert seen == [("embed", pages), ("llm", pages)]


def test_on_our_model_a_bare_authorization_request_keeps_the_rule(monkeypatch):
    _on_backend(monkeypatch, "vllm")
    _no_model_call(monkeypatch)

    result = classification.classify("Request for Authorization", page_text="any page text")

    assert result == classification.Classification("10", "high", "rules", needs_review=False)


# --- VLLM_CLASSIFY_FROM_PAGES: our model decides a row on its pages first ------------------------


def _from_pages(monkeypatch, on):
    monkeypatch.setattr(get_settings(), "vllm_classify_from_pages", on)


_TITLE_ONLY_ROW = {"start": 4, "end": 9, "title": "Encounter Note", "date": "-", "flag": "-"}


def test_from_pages_on_our_model_classifies_once_on_the_pages(monkeypatch):
    """Switched on, a row no rule answers is classified on its first pages in ONE call - the title
    is never asked about, even when the votes on it would have agreed."""
    from app.services import segment_engine as se

    _on_backend(monkeypatch, "vllm")
    _from_pages(monkeypatch, True)
    seen = []
    _votes(monkeypatch, "5", "5", seen)
    read = []

    def _page(p):
        read.append(p)
        return f"page {p}: treatment by a licensed acupuncturist"

    row = se._categorize("x.pdf", dict(_TITLE_ONLY_ROW), _page)

    assert row["category"] == "5"
    assert read == [4, 5, 6]
    asked = {text for _vote, text in seen}
    assert "Encounter Note" not in asked
    assert len(seen) == 2


def test_from_pages_off_asks_about_the_title_first(monkeypatch):
    """GUARD: off (the default), a confident title answer stands and no page is read."""
    from app.services import segment_engine as se

    _on_backend(monkeypatch, "vllm")
    _from_pages(monkeypatch, False)
    seen = []
    _votes(monkeypatch, "1", "1", seen)

    def _page(p):
        raise AssertionError("a confident title answer must not read the pages")

    row = se._categorize("x.pdf", dict(_TITLE_ONLY_ROW), _page)

    assert row["category"] == "1"
    assert seen == [("embed", "Encounter Note"), ("llm", "Encounter Note")]


def test_from_pages_is_ignored_on_gemini(monkeypatch):
    """GUARD: the switch is our model's only; Gemini asks about the title first whatever it says."""
    from app.services import segment_engine as se

    _on_backend(monkeypatch, "gemini")
    _from_pages(monkeypatch, True)
    seen = []
    _votes(monkeypatch, "1", "1", seen)

    def _page(p):
        raise AssertionError("Gemini must not read the pages of a confidently titled row")

    row = se._categorize("x.pdf", dict(_TITLE_ONLY_ROW), _page)

    assert row["category"] == "1"
    assert seen == [("embed", "Encounter Note"), ("llm", "Encounter Note")]


def test_from_pages_falls_back_to_the_title_when_the_pages_are_blank(monkeypatch):
    from app.services import segment_engine as se

    _on_backend(monkeypatch, "vllm")
    _from_pages(monkeypatch, True)
    seen = []
    _votes(monkeypatch, "1", "1", seen)

    row = se._categorize("x.pdf", dict(_TITLE_ONLY_ROW), lambda p: "   ")

    assert row["category"] == "1"
    assert seen == [("embed", "Encounter Note"), ("llm", "Encounter Note")]


def test_from_pages_keeps_the_title_rules_first(monkeypatch):
    """A row a title rule answers is unaffected: the rule decides and no model is asked."""
    from app.services import segment_engine as se

    _on_backend(monkeypatch, "vllm")
    _from_pages(monkeypatch, True)
    _no_model_call(monkeypatch)
    row = dict(_TITLE_ONLY_ROW, title="MRI of the Lumbar Spine")

    done = se._categorize("x.pdf", row, lambda p: "impression: normal study")

    assert done["category"] == "3"
    assert done["method"] == "rules"


def test_from_pages_lets_a_reviewers_stop_through(monkeypatch):
    """A Stop raised while the pages are classified must end the job, not fall back to the title."""
    from app.services import segment_engine as se
    from app.worker.failures import JobCancelled

    _on_backend(monkeypatch, "vllm")
    _from_pages(monkeypatch, True)

    def _cancelled(_text, model=None):
        raise JobCancelled(3, 170)

    monkeypatch.setattr(classification, "embed_classify", lambda _t: (None, 0.0))
    monkeypatch.setattr(classification, "llm_classify", _cancelled)

    with pytest.raises(JobCancelled):
        se._categorize("x.pdf", dict(_TITLE_ONLY_ROW), lambda p: "some page text")


# A COMPANY'S AUTHORIZATION PAGE and an AUTHORIZATION TO RELEASE records, 2026-10-19.
# Measured on the live box before the rule: reviewers ticked 0 of 33 two-word
# "<company> Authorization" rows and 0 of 30 release/HIPAA rows, and kept the draft's own
# category on all 63. The company names below are invented.
@pytest.mark.parametrize(
    "title",
    [
        "Acme Authorization",
        "Northwind Authorization",
        "HIPAA Authorization",
        "Authorization for Release of Medical Information",
        "Authorization to Disclose Health Information",
        "Release of Information Authorization",
    ],
)
def test_a_company_authorization_page_and_a_release_form_are_general(title):
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title, expected",
    [
        # Request-for-authorization wording: reviewers summarize it (544 of 624 rows ticked).
        ("Request for Authorization", "10"),
        ("RFA", "10"),
        ("Primary Treating Physician's Request for Authorization", "10"),
        # Two words, but clinical intent - not a company's page. "Treatment Authorization" is the
        # case that made the lookahead load-bearing: three real RFAs reached segmentation titled
        # exactly that, one of them ticked.
        ("Treatment Authorization", None),
        ("Prior Authorization", None),
        ("Surgery Authorization", None),
        ("Medication Authorization", None),
        ("Authorization Request", None),
        # Already answered elsewhere, and unchanged.
        ("Utilization Review Authorization", "15"),
        ("Referral Authorization", "100"),
        # A release wrapper around a real study is still the study.
        ("Authorization to Release - MRI of the Lumbar Spine", "3"),
        # More than one word before "authorization" is not the company page shape.
        ("Acme Authorization Letter", None),
        ("Authorization", None),
    ],
)
def test_the_authorization_rule_leaves_request_for_authorization_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# ALLERGY AND IMMUNIZATION RECORDS, 2026-10-30. The senior reviewer: "we can disregard things such
# as allergy and immunization records". Measured on the live box before the rule: 37 distinct
# titles, every one with no rule; reviewers had unticked 56 of their 62 rows on finished records.
@pytest.mark.parametrize(
    "title",
    [
        "Allergies",
        "Allergy",
        "Drug Allergies",
        "Allergy List",
        "Allergy History",
        "Allergy Information",
        "Allergies and Immunizations",
        "Immunizations",
        "Immunization Record",
        "Immunisation Record and History",
        "Vaccine Administration Record",
        "COVID-19 Vaccination Record",
        "Influenza Vaccine",
        "Vaccination History",
    ],
)
def test_an_allergy_list_or_immunization_record_is_general(title):
    """DEMONSTRATES: each answered no rule before; the answer is now 100."""
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title, expected",
    [
        # An allergist is a treating doctor: the visit keeps the answer it had.
        ("Allergy Consultation", None),
        ("Allergy and Immunology Progress Note", "1"),
        ("Allergy Clinic Office Visit", "1"),
        # A result is a result, and a document-type rule beats the administrative match.
        ("Allergy Test Results", "14"),
        ("History and Physical - Allergies", "1"),
        ("Discharge Summary - Allergies", "16"),
        # "Report" names a document, so the administrative rules stand down.
        ("Immunization Report", None),
    ],
)
def test_the_allergy_rule_leaves_an_allergists_visit_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# QME / AME LETTERS AND NOTICES, 2026-10-30. The senior reviewer: "The QME/AME letters at the
# beginning of the record we don't need summarized, only the actual QME/AME reports." Measured on
# the live box before the rule: 77 distinct titles move from 13 to 100; reviewers had unticked 166
# of their 174 rows on finished records. The physician names below are invented.
@pytest.mark.parametrize(
    "title",
    [
        "QME Appointment Letter",
        "QME Appointment Notification Form",
        "QME Request Letter",
        "PQME Request Letter",
        "Letter to QME",
        "Letter to QME Dr Sample",
        "Defense Attorney Letter to AME",
        "AME Scheduling Letter",
        "AME Cancellation Notice",
        "QME Reschedule Notice",
        "QME Declaration",
        "Request for QME Panel",
        "QME Panel",
        "Objection to QME Panel",
    ],
)
def test_a_letter_or_notice_about_a_qme_or_ame_is_general(title):
    """DEMONSTRATES: each answered 13 before; the answer is now 100."""
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title, expected",
    [
        # The evaluator's own documents keep their category.
        ("QME Report", "13"),
        ("Panel QME Report", "13"),
        ("QME Panel Report", "13"),
        ("Panel QME Evaluation", "13"),
        ("Panel QME", "13"),
        ("AME Re-Evaluation", "13"),
        ("Objection to QME Report", "13"),
        ("Letter - Summary of AME Reports", "13"),
        ("Email Correspondence - QME Report", "13"),
        # "Panel QME" before the evaluator token is the evaluator's name, not a panel list - the
        # first draft of the rule moved this report to 2.
        ("Initial Comprehensive Consultation - Panel QME with Review of Medical Records", "13"),
        # A title that also names an evaluation reads as the evaluator's own document.
        ("QME Re-Evaluation Letter", "13"),
        ("Panel QME Evaluation Letter", "13"),
        # Other document types still answer for themselves.
        ("Supplemental AME Letter", "12"),
        ("AME Deposition Transcript", "9"),
        ("Request for Authorization for QME evaluation", "10"),
    ],
)
def test_the_evaluator_letter_rule_leaves_the_evaluators_reports_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# AN EVALUATOR'S PRELIMINARY REPORT FORM, 2026-12-09: the blank status sheet a records request
# asks the examining doctor to fill in after the exam, filed with the letter. Reviewers unticked 28
# of the 29 reviewed rows whose title is that heading. The physician name below is invented.
@pytest.mark.parametrize(
    "title, before",
    [
        ("Preliminary Report IME", None),
        ("Preliminary Report AME/QME", "13"),
        ("Preliminary Report QME", "13"),
        ("Preliminary Report - PQME", "13"),
        ("Preliminary Report (IME)", None),
        ("QME Preliminary Report", "13"),
        ("AME Preliminary Status Sheet", "13"),
        ("PRELIMINARY REPORT IME", None),
    ],
)
def test_an_evaluators_preliminary_report_form_is_general(title, before):
    """DEMONSTRATES: the form's own heading answers 100; it answered 13 (or nothing) before."""
    assert before != "100"
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title, expected",
    [
        # No evaluator named: a radiologist's preliminary read, a treating doctor's form, a study.
        ("Preliminary Report", None),
        ("Preliminary Treatment and Disability Information", None),
        ("US Preliminary Report", None),
        # More than the heading: left to the rules and the model as before (reviewers ticked the
        # longer titles - a previous evaluator's filled-in form).
        ("Preliminary Report IME - Dr Sample Comprehensive", None),
        ("QME Preliminary Report and Comprehensive Evaluation", "13"),
        # The evaluator's own reports are untouched.
        ("QME Report", "13"),
        ("Preliminary QME Supplemental Report", "12"),
        ("IME Report", None),
    ],
)
def test_the_preliminary_form_rule_leaves_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# A PHYSICAL THERAPIST'S VISIT NAMED "PT", 2026-12-10: "Transcription - PT Re-Eval Progress Note"
# was answered 1 on its "progress note"; the reviewers file such notes 5 (replayed on the live box:
# 144 of the 148 reviewed rows the rule changes).
@pytest.mark.parametrize(
    "title, before",
    [
        ("Transcription - PT Re-Eval Progress Note", "1"),
        ("Progress Notes - PT Visit", "1"),
        ("PT Follow-Up Note", "1"),
        ("Transcription - Progress Report PT", "1"),
        ("PT Daily Note", None),
        ("PT Evaluation", None),
        ("P.T. Initial Evaluation", None),
        ("Daily Treatment Note - PT", None),
        ("PT/OT Report", None),
        ("PT Discharge Summary", "16"),
    ],
)
def test_a_pt_visit_is_a_therapy_note(title, before):
    """DEMONSTRATES: "PT" with a visit word answers 5; it answered 1, 16 or nothing before."""
    assert before != "5"
    assert classification.match_rules(title) == "5"


def test_a_pt_progress_note_is_no_longer_left_to_the_pages_on_our_model():
    """DEMONSTRATES: the rule now decides, so the bare-progress-note deferral (our model reads the
    pages when "progress note" is a title's only category-1 reason) no longer applies to it."""
    assert not classification.bare_progress_note("Transcription - PT Re-Eval Progress Note")
    assert not classification.bare_progress_note("Progress Notes - PT Visit")
    assert classification.bare_progress_note("Progress Note")


@pytest.mark.parametrize(
    "title, expected",
    [
        # "PT" is also prothrombin time: lab results stay with the lab rule, or with nothing.
        ("PT/INR Test Results", "14"),
        ("PT INR Lab Results", "14"),
        ("PT PTT Results", None),
        ("Prothrombin Time (PT) Result", None),
        # ... even with a visit word beside it: each lab word on its own keeps the rule away.
        ("PT/INR Report", None),
        ("PT PTT Lab Report", None),
        ("Protime PT Report", None),
        ("Prothrombin Time (PT) Report", None),
        ("PT INR Monitoring Visit", None),
        # "PT" with no visit word: a doctor's referral (left out since 2026-12-17 by the therapy
        # paperwork rule), an authorization.
        ("PT Referral", "100"),
        ("PT Authorization", "100"),
        # "PTP" is the primary treating physician, not "PT".
        ("PTP Progress Report", "1"),
        ("Progress Note", "1"),
        # Already therapy before this rule.
        ("Physical Therapy Progress Note", "5"),
        ("PT Progress Note", "5"),
    ],
)
def test_the_pt_rule_leaves_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# A PRIMARY TREATING PHYSICIAN'S REPORT THAT ALSO CARRIES AN RFA, 2026-12-10. The senior reviewer:
# "This is a PTP Progress Report (Category 1), but it also includes an RFA, so it gets tricked ...
# Category 1 should supersede category 10." Replayed on the live box: 22 of 22 reviewed rows the
# report rule changes were filed 1; 26 of 27 the initial-report rule changes were filed 2.
@pytest.mark.parametrize(
    "title, before",
    [
        ("Primary Treating Physician's Re-Evaluation Request for Authorization", "10"),
        ("Primary Treating Physician's Re-Evaluation Report and Request for Authorization", "10"),
        ("PTP Orthopedic Evaluation Report with RFA", "10"),
        ("Primary Treating Physician's Report & RFA", "10"),
        # A study named as the service requested: the report, not the study.
        ("PTP Re-Evaluation Report with Request for Authorization for MRI", "3"),
        # Each word that names the report.
        ("Primary Treating Physician's Orthopedic Examination and Request for Authorization", "10"),
        ("Primary Treating Physician's Visit - Request for Authorization", "10"),
        ("Primary Treating Physician's Orthopedic Evaluation and Request for Authorization", "10"),
        ("PTP Re-Eval and RFA", "10"),
    ],
)
def test_a_primary_treating_physicians_report_with_an_rfa_is_the_report(title, before):
    """DEMONSTRATES: the PTP's report with an RFA answers 1; it answered 10 (or 3) before."""
    assert before != "1"
    assert classification.match_rules(title) == "1"


@pytest.mark.parametrize(
    "title",
    [
        "Primary Treating Physician's Initial Report with Request for Authorization",
        "Comprehensive Primary Treating Physician's Initial Report and Request for Authorization",
        "PTP Initial Evaluation - RFA",
    ],
)
def test_the_primary_treating_physicians_initial_report_with_an_rfa_is_2(title):
    """DEMONSTRATES: its initial report with an RFA answers 2, as reviewers file it; it was 10."""
    assert classification.match_rules(title) == "2"


def test_the_ptp_report_with_an_rfa_is_no_longer_left_to_the_pages_on_our_model():
    """DEMONSTRATES: the rule decides, so our model's page deferral no longer applies to it; it
    still applies to another treating physician's, and to the PTP's own request."""
    adam = "Primary Treating Physician's Re-Evaluation Request for Authorization"
    secondary = "Secondary Treating Physician's Orthopedic Evaluation Request for Authorization"
    assert not classification.treating_report_with_authorization(adam)
    assert classification.treating_report_with_authorization(secondary)
    assert classification.treating_report_with_authorization(
        "Primary Treating Physician's Request for Authorization"
    )


@pytest.mark.parametrize(
    "title, expected",
    [
        # The request itself keeps 10.
        ("Request for Authorization", "10"),
        ("Request for Authorization (RFA)", "10"),
        ("RFA - Primary Treating Physician", "10"),
        # The PTP's own request, with no word naming a report.
        ("Primary Treating Physician's Request for Authorization", "10"),
        # Another treating physician: the two such titles on the live box were RFA forms (10).
        ("Secondary Treating Physician's Orthopedic Evaluation Request for Authorization", "10"),
        # Claimed already by rule 1 or rule 2.
        ("Primary Treating Physician's Progress Report and Request for Authorization", "1"),
        ("PR-2 and RFA", "1"),
        ("Primary Treating Physician's Initial Orthopedic Consultation and RFA", "2"),
        ("Primary Treating Physician's Initial Progress Report and Request for Authorization", "1"),
        # No RFA: not these rules.
        ("Primary Treating Physician's Report", None),
    ],
)
def test_the_ptp_rfa_rules_leave_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rules existed."""
    assert classification.match_rules(title) == expected


# A DEPOSITION'S PAPERWORK, 2026-12-10: "Deposition subpoenas being labeled as Depositions, when
# they should probably just be disregarded". Reviewers unticked 52 of the 54 such rows on finished
# records.
@pytest.mark.parametrize(
    "title",
    [
        "DEPOSITION SUBPOENA FOR PRODUCTION OF BUSINESS RECORDS",
        "DEPOSITION SUBPOENA FOR PRODUCTION OF BUSINESS RECORDS - Cover Page",
        "PROOF OF SERVICE OF DEPOSITION SUBPOENA FOR PRODUCTION OF BUSINESS RECORDS",
        "Proof of Service of Deposition Subpoena",
        "Notice of Deposition",
        "Amended Notice of Deposition",
        "Notice of Taking Deposition",
        "Notice of the Deposition of the Applicant",
        "Deposition Notice",
        "AME Deposition Notice",
        "Workers' Compensation Appeals Board Notice of Deposition",
    ],
)
def test_a_depositions_paperwork_is_general(title):
    """DEMONSTRATES: a subpoena or a notice that names a deposition is paperwork, not testimony.

    Each of these answered 9 before (the deposition rule claimed the word), and was summarized with
    the deposition checklist when a reviewer left it ticked."""
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title",
    [
        "Deposition",
        "Deposition Transcript",
        "Deposition of the Applicant",
        "Video Conference Deposition",
        "AME Deposition",
        "AME Deposition Transcript",
        "Deposition Cover Page",
        "Deposition Follow-Up",
        "Email - Deposition Transcript",
        # A title naming the transcript too keeps 9 on that word.
        "Notice of Deposition and Deposition Transcript",
        "Subpoena for Deposition Transcript",
    ],
)
def test_a_deposition_itself_keeps_9(title):
    """GUARD: every title here answered 9 before the paperwork rule existed."""
    assert classification.match_rules(title) == "9"


def test_a_subpoena_that_names_no_deposition_is_unchanged():
    """GUARD: the subpoena rule answered these 100 before, and still does."""
    for title in ("Subpoena Duces Tecum", "Declaration for Subpoena Duces Tecum", "Subpoena"):
        assert classification.match_rules(title) == "100", title


# A PRE-OPERATIVE EXAMINATION, 2026-12-10: "Pre-Op report gets labeled as a category 4 (Non-Ortho
# outpatient procedure) despite being for an ortho surgery. Should be a category 1".
@pytest.mark.parametrize(
    "title, before",
    [
        ("Pre-Operative Examination Report", None),
        ("Pre-Op Examination Report", None),
        ("Pre-Operative Clearance Exam", None),
        ("Pre-Operative Clearance Exam - Concentra Transcription", None),
        ("Preoperative Medical Evaluation and Risk Assessment Report", None),
        ("Pre-Op Clearance", None),
        ("Preoperative Medical Clearance", None),
        ("Pre-op Cardiology Consultation", None),
        ("Pre-Surgical Evaluation", None),
        # The operative-report rule claimed these on their last two words.
        ("Preoperative Report", "8"),
        ("Pre-Operative Report", "8"),
    ],
)
def test_a_pre_operative_examination_is_a_treating_visit(title, before):
    """DEMONSTRATES: a physician's examination before surgery is category 1 - it was left to the
    cascade (which answered 4, 2, 100, 13 and 14) or taken by the operative-report rule."""
    assert classification.match_rules(title) == "1"
    assert before != "1"


@pytest.mark.parametrize(
    "title, expected",
    [
        # Paperwork around the surgery stays where it was.
        ("Anesthesia Pre-Operative Assessment", None),
        ("Nursing Pre-Operative Assessment", None),
        ("Pre-Operative Checklist", None),
        ("Pre-op Instructions", None),
        ("Pre-Op Clearance Request", None),
        ("Pre-Operative Consent", None),
        ("Pre-Op Lab Orders", "100"),
        ("Pre-Operative Call Log", None),
        # Each exclusion, on a title that also has an exam word.
        ("Anesthesia Pre-Operative Evaluation", None),
        ("Nursing Pre-Operative Note", None),
        ("Pre-Operative Checklist Report", None),
        ("Pre-Operative Phone Call Note", None),
        ("Pre-Operative Evaluation Consent", None),
        ("Pre-Operative Registration Note", None),
        ("Pre-Op Instructions Note", None),
        ("Pre-Operative Verification Note", None),
        ("Pre-Op Records Report", None),
        ("Pre-Op Packet Note", None),
        # A pre-operative test is a study, not the examination.
        ("Pre-Operative Chest X-Ray Report", "3"),
        ("Pre-Operative Lab Results", "14"),
        ("Pre-Op Laboratory Report", None),
        ("Pre-Operative EKG Report", None),
        ("Pre-Operative Echocardiogram Report", None),
        # No exam word: not the examination.
        ("Pre-Op Photos", None),
        # Reviewers filed an initial pre-operative consultation 2, the comprehensive evaluation.
        ("Initial Comprehensive Preoperative Consultation", None),
        # A gastrointestinal procedure is category 4's own H&P, or a study.
        ("GI Outpatient Procedure H&P", "4"),
        ("Pre-op H&P for Colonoscopy", "3"),
        ("Pre-Operative Evaluation for EGD", None),
        ("Pre-Op Clearance - Endoscopy", None),
        ("Pre-Op GI Evaluation", None),
        # Claimed already by other rules, unchanged.
        ("Pre-operative History and Physical", "1"),
        ("Pre-Op Progress Note", "1"),
        ("Operative Report", "8"),
        ("Postoperative Visit", None),
    ],
)
def test_the_pre_op_rule_leaves_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# A HEALTH INSURANCE CLAIM FORM, 2026-12-11: the CMS-1500 ("HCFA") a provider bills on, and the
# hospital's UB-04 / UB-92. Reviewers left 382 of 404 such reviewed rows unticked on the live box,
# and none ever got a summary.
@pytest.mark.parametrize(
    "title, before",
    [
        ("Health Insurance Claim Form", None),
        ("HEALTH INSURANCE CLAIM FORM", None),
        ("Health Insurance Claim Form (CMS-1500)", None),
        ("CMS-1500 Claim Form", None),
        ("CMS 1500", None),
        ("HCFA 1500 Form", None),
        ("UB-04", None),
        ("UB04 Claim", None),
        ("UB-92 Hospital Claim", None),
        # A bill names the service it bills, and is still the bill.
        ("Health Insurance Claim Form - Physical Therapy", "5"),
        ("Health Insurance Claim - Chiropractic Services", "5"),
        ("Health Insurance Claim Form - MRI Lumbar Spine", "3"),
    ],
)
def test_a_health_insurance_claim_form_is_general(title, before):
    """DEMONSTRATES: the claim form answers 100; it answered another rule or nothing before."""
    assert before != "100"
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title, expected",
    [
        # The workers' compensation claim forms keep category 7: they do not name these forms.
        ("DWC-1 Claim Form", "7"),
        ("Claim Form DWC 1", "7"),
        ("Workers' Compensation Claim Form", "7"),
        ("Application for Adjudication of Claim", "7"),
        ("Employee's Claim for Workers' Compensation Benefits", None),
        # A claim form named nothing more, or another insurance paper: left as before.
        ("Claim Form", None),
        ("Health Insurance Card", None),
        ("Health Insurance Information", None),
        # "UB" or a "4" elsewhere in a title is not the UB-04.
        ("UB Medicine Progress Note", "1"),
        ("Club 4 Physical Therapy Note", "5"),
    ],
)
def test_the_claim_form_rule_leaves_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# THE REVIEWERS' 2026-12-11 LIST: a notice of application, a transmittal and a letter to or from
# someone are left out (100); a shockwave treatment's report is therapy (5); a primary treating
# physician's first evaluation is a comprehensive evaluation (2). Every "before" is what the title
# answered before these rules: None means the model decided it.
@pytest.mark.parametrize(
    "title, before, after",
    [
        ("Notice of Application", None, "100"),
        ("NOTICE OF APPLICATION", None, "100"),
        ("WCAB Notice of Application", None, "100"),
        # The notice is not the application, though it names it.
        ("Notice of Application for Adjudication of Claim", "7", "100"),
        ("Extracorporeal Shockwave Procedure Report", None, "5"),
        ("EXTRACORPOREAL SHOCKWAVE PROCEDURE REPORT", None, "5"),
        ("Extracorporeal Shockwave Report - Right Elbow", None, "5"),
        ("ESWT Procedure Report - 2nd Procedure", None, "5"),
        ("Shockwave Daily Treatment Soap Note", None, "5"),
        ("Extracorporeal Shock Wave Procedure Note", None, "5"),
        ("Shock-wave Session Report", None, "5"),
        ("Primary Treating Physician's Medical-Legal Evaluation and Report", None, "2"),
        ("Primary Treating Physician's Initial Evaluation and Report", None, "2"),
        ("PRIMARY TREATING PHYSICIAN'S INITIAL ORTHOPEDIC EVALUATION REPORT", None, "2"),
        ("Orthopedic Initial Evaluation of a Primary Treating Physician", None, "2"),
        ("PTP Initial Comprehensive Evaluation", None, "2"),
        (
            "Primary Treating Physician's Initial Comprehensive Medical-Legal Evaluation and Report",
            None,
            "2",
        ),
        ("Medical Records Transmittal", None, "100"),
        ("Transmittal Email", None, "100"),
        ("Sedgwick Transmittal", None, "100"),
        ("Fax Transmittal", None, "100"),
        ("Records Transmittal Sheet", None, "100"),
        # The evaluator rule answered these: a transmittal about an evaluator is still paperwork.
        ("PQME Transmittal Packet", "13", "100"),
        ("QME Records Transmittal Email", "13", "100"),
        ("Letter from Sedgwick", None, "100"),
        ("Letter from Attorney", None, "100"),
        ("Letter to Dr. Smith", None, "100"),
        ("Letter to Physician", None, "100"),
        ("Letter from Insurance Carrier", None, "100"),
        ("Defense Letter to the Medical-Legal Examiner", None, "100"),
        ("Letter to Agreed Medical Evaluator", "13", "100"),
    ],
)
def test_the_reviewers_december_11_titles(title, before, after):
    """DEMONSTRATES: each title answers its new category; it answered another rule or nothing."""
    assert before != after
    assert classification.match_rules(title) == after


@pytest.mark.parametrize(
    "title, expected",
    [
        # The application itself is summarized (7), whoever's letter carries it.
        ("Application for Adjudication of Claim", "7"),
        ("Amended Application for Adjudication of Claim", "7"),
        ("Letter - Application for Adjudication", "7"),
        ("Notice of Lien Application", None),
        # A request for a shockwave treatment stays a request; lithotripsy is not therapy.
        ("Request for Authorization - ESWT & Guidelines", "10"),
        ("Request for Authorization - ESWT Procedure Report", "10"),
        ("RFA - Shockwave Procedure", "10"),
        ("Extracorporeal Shock Wave Lithotripsy Report", None),
        ("Lithotripsy Procedure Report", None),
        ("Shockwave", None),
        ("Extracorporeal Shockwave Therapy Report", "5"),
        # A re-evaluation or follow-up of the primary treating physician is a visit (1); an
        # evaluation that is neither first nor medical-legal is left as it was.
        ("PRIMARY TREATING PHYSICIAN'S ORTHOPEDIC RE-EVALUATION", None),
        ("Primary Treating Physician's Reevaluation Report (PR-2)", "1"),
        ("Orthopedic Follow-up Evaluation of a Primary Treating Physician", "1"),
        ("Primary Treating Physician's Re-Evaluation Report and Request for Authorization", "1"),
        ("Primary Treating Physician's Orthopedic Evaluation Report", None),
        # ... even when it also says comprehensive or medical-legal.
        ("Primary Treating Physician's Comprehensive Orthopedic Re-Evaluation", None),
        ("PTP Comprehensive Reevaluation Report", None),
        ("Primary Treating Physician's Medical-Legal Follow-up Evaluation", "1"),
        ("Primary Treating Physician's Progress Report (PR-2)", "1"),
        ("Primary Treating Physician's Supplemental Medical-Legal Evaluation", None),
        # A treating doctor's initial evaluation answers 2 since 2026-12-17 (its own rule).
        ("Initial Orthopedic Evaluation", "2"),
        ("Primary Treating Physician's Initial Chiropractic Evaluation", "5"),
        ("Primary Treating Physician's Initial Evaluation Request for Authorization", "2"),
        ("QME Initial Evaluation Primary Treating Physician", "13"),
        # A transmittal OF a named document, and a review decision's, keep their answers.
        ("Letter - Transmittal of AME Reports and Records", "13"),
        ("Letter - Transmittal of Application Documents", None),
        ("UR Transmittal - Modified Determination", None),
        # A document or a study named beside the wrapper keeps its answer.
        ("Evaluation / Progress Notes Transmittal", "1"),
        ("RFA Transmittal and Request for Authorization", "10"),
        ("Transmittal Letter - MRI Lumbar Spine", "3"),
        ("Letter to Patient - Lab Results", "14"),
        ("Letter from Dr. Smith - MRI Lumbar Spine", "3"),
        ("Letter from Dr. Smith re: Progress Report", "1"),
        ("Letter of Medical Necessity", None),
        ("Letterhead Progress Note", "1"),
    ],
)
def test_the_december_11_rules_leave_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rules existed."""
    assert classification.match_rules(title) == expected


# THE SENIOR REVIEWER'S ANSWERS OF 2026-12-14: eye, dental and psych records are left out (100)
# unless an evaluator wrote them; a primary treating physician's initial report and a complex
# evaluation are comprehensive evaluations (2). Every "before" is what the title answered before
# these rules: None means the model decided it.
@pytest.mark.parametrize(
    "title, before, after",
    [
        ("Ophthalmology Consultation Note", None, "100"),
        ("Optometry Office Visit - Progress Notes", "1", "100"),
        ("Eye Exam", None, "100"),
        ("Vision Testing", None, "100"),
        ("OCT Report - Macula", None, "100"),
        ("Macula-OCT", None, "100"),
        ("Visual Field Test", None, "100"),
        ("Retinal Exam", None, "100"),
        ("Glaucoma Follow-up Visit", "1", "100"),
        ("Cataract Surgery Consultation", None, "100"),
        ("Ocular Exam", None, "100"),
        ("Dental Clinical Note", None, "100"),
        ("Progress Notes - Dental Clinical Note", "1", "100"),
        ("Initial Report in the Field of Dentistry and Request for Authorization", "10", "100"),
        ("Permanent and Stationary Report in the Field of Dentistry", "2", "100"),
        ("Office Visit - Exam Adult - DDS", "1", "100"),
        ("Orthodontic Records", None, "100"),
        ("Psychiatric Evaluation - Office Visit", "1", "100"),
        ("Psychological Testing Report", None, "100"),
        ("Follow-Up Treating Psychologist Report", "1", "100"),
        ("Psychotherapy Progress Note", "1", "100"),
        ("Behavioral Health", None, "100"),
        ("Mental Health Treatment Plan Progress Note", "1", "100"),
        ("Psych Therapy Follow Up Note", "1", "100"),
        ("Neuropsychological Evaluation", None, "100"),
        ("Progress Report - LCSW", "1", "100"),
        ("Psychiatric Consultation Report with Psychological Test Results", "14", "100"),
        ("Initial Psychological Consultation", "2", "100"),
        (
            "Secondary Treating Physician's Progress Report (PR-2) - Psychological Evaluation",
            "1",
            "100",
        ),
        ("Primary Treating Physician's Initial Report", None, "2"),
        ("PRIMARY TREATING PHYSICIAN PAIN MANAGEMENT INITIAL REPORT", None, "2"),
        ("Primary Treating Physician Comprehensive Initial Report", None, "2"),
        ("Primary Treating Physician's Comprehensive Medical-Legal Report", None, "2"),
        ("Primary Treating Physician's Initial Comprehensive Orthopedic Consultation", None, "2"),
        ("Primary Treating Physician's Initial Examination", None, "2"),
        ("Complex Orthopedic Evaluation", None, "2"),
        ("Initial Complex Orthopedic Evaluation", None, "2"),
        ("Secondary Treating Physician's Initial Complex Orthopedic Evaluation", None, "2"),
        ("Report of Initial Complex Orthopedic Evaluation", None, "2"),
        # The primary treating physician's complex report or consultation, which the complex
        # evaluation rule (an evaluation only) does not claim.
        ("Primary Treating Physician's Complex Report", None, "2"),
        ("PTP Complex Consultation", None, "2"),
    ],
)
def test_the_senior_reviewers_december_14_answers(title, before, after):
    """DEMONSTRATES: each title answers its new category; it answered another rule or nothing."""
    assert before != after
    assert classification.match_rules(title) == after


@pytest.mark.parametrize(
    "title, expected",
    [
        # An evaluator's report stays with the evaluator rules and the model, named or not.
        ("Panel Qualified Medical Evaluation in Psychiatry", None),
        ("Psychiatric Panel Qualified Medical Evaluation", None),
        ("Agreed Medical Examination in Psychiatry", None),
        ("Comprehensive Medical-Legal Psychiatric Evaluation", None),
        ("Initial Psychological Comprehensive Medical-Legal Evaluation", None),
        ("Supplemental Psychological Report - Review of Medical Records", None),
        ("QME Supplemental Report - Psychiatry", "12"),
        ("QME Complex Evaluation", "13"),
        # The evaluator rule stands down for a named study or lab, and the complex rule must not
        # claim the evaluator's title then either.
        ("QME Complex Evaluation with Laboratory Results", "14"),
        ("AME Complex Evaluation - MRI Results", "3"),
        # A deposition, a utilization review and a claim form keep their own rules.
        ("Deposition Transcript of the Treating Psychologist", "9"),
        ("Utilization Review Determination - Psychotherapy", "15"),
        ("Application for Adjudication of Claim (Psych)", "7"),
        ("DWC-1 Claim Form - Psych", "7"),
        # A study of another part of the body, or of the face's bones, is a study.
        ("Open Eye Imaging - MRI of Left Knee", "3"),
        ("CT Maxillofacial without Contrast", "3"),
        ("X-Ray of the Orbits - Eye Clinic", "3"),
        # A psychosocial section of another note, and words that only hold "dental" or "oct".
        ("Psychosocial Assessment", None),
        ("Physical Therapy Psychosocial Note", "5"),
        ("Psyche Stipulations", None),
        ("Accidental Injury Report", None),
        ("Incidental Findings - MRI Lumbar Spine", "3"),
        ("Progress Note Oct 12 2024", "1"),
        ("Office Visit 12 Oct 2024", "1"),
        ("Office Visit - Oct. 5, 2023", "1"),
        ("Office Visit 10/Oct/2024", "1"),
        ("Office Visit - 12 Oct", "1"),
        ("Progress Note 12-Oct", "1"),
        # Complex regional pain syndrome names a diagnosis; a re-evaluation or follow-up is not a
        # first evaluation; a progress report and a supplemental keep their answers.
        ("Complex Regional Pain Syndrome Evaluation", None),
        ("Complex Orthopedic Re-Evaluation", None),
        ("Primary Treating Physician's Comprehensive Re-Evaluation", None),
        ("PTP Follow-up Evaluation", "1"),
        ("Primary Treating Physician's Progress Report", "1"),
        ("Primary Treating Physician's Re-Evaluation Request for Authorization", "1"),
        ("Primary Treating Physician's Initial Report with Request for Authorization", "2"),
        ("Supplemental Report - Primary Treating Physician", None),
    ],
)
def test_the_december_14_rules_leave_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rules existed."""
    assert classification.match_rules(title) == expected


# THE SENIOR REVIEWER, 2026-12-14: a functional capacity evaluation is a study (3). Every "before"
# is what the title answered before the rule: None means the model decided it.
@pytest.mark.parametrize(
    "title, before",
    [
        ("Functional Capacity Evaluation", None),
        ("Functional Capacity Evaluation Report", None),
        ("FUNCTIONAL CAPACITY EVALUATION REPORT", None),
        ("Comprehensive Functional Capacity Evaluation (FCE)", None),
        ("Functional Capacity Evaluation Summary Report", None),
        ("Functional Capacity Evaluation Consent", None),
        ("FCE - Summary Report", None),
        # A therapist's FCE is the evaluation, not a therapy note.
        ("Physical Therapy Functional Capacity Evaluation", "5"),
        ("PT FCE Report", "5"),
        # The evaluator rule stands down for a named study.
        ("Functional Capacity Evaluation (QME)", "13"),
    ],
)
def test_a_functional_capacity_evaluation_is_a_study(title, before):
    """DEMONSTRATES: each title answers 3; it answered another rule or nothing."""
    assert before != "3"
    assert classification.match_rules(title) == "3"


@pytest.mark.parametrize(
    "title, expected",
    [
        # Paperwork about an FCE is not the FCE.
        ("Functional Capacity Evaluation Request", "100"),
        ("Referral for Functional Capacity Evaluation", "100"),
        ("Prescription for FCE", "100"),
        ("FCE Order", None),
        ("FCE Summary Letter", None),
        ("FCE Request Form", None),
        # 100 since 2026-12-23, where it was None. The appointment-slip rule answers it, and
        # that is this list's own argument carried through: paperwork ABOUT an FCE is not
        # the FCE. The rule above left it to the cascade; now it is settled.
        ("FCE Appointment Notice", "100"),
        ("Notice of FCE Scheduling", None),
        ("Authorization for FCE", None),
        ("Physical Functional Capacity Questionnaire Form", None),
        # A request for one, or a determination about one, keeps its own rule.
        ("Request for Authorization - FCE", "10"),
        ("RFA - Functional Capacity Evaluation", "10"),
        ("Utilization Review Determination - FCE", "15"),
        # Not an FCE.
        ("Work Capacity Evaluation Report", None),
        ("Functional Improvement Measurements", "5"),
    ],
)
def test_the_fce_rule_leaves_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rule existed."""
    assert classification.match_rules(title) == expected


# THE SENIOR REVIEWER'S ERROR LOG, 2026-12-17. Every "before" is what the title answered before the
# rule: None means the model decided it.
@pytest.mark.parametrize(
    "title, before, after",
    [
        # Legal forms sent with a referral packet: not summarized.
        ("Request for Summary Rating Determination - QME Report", "13", "100"),
        (
            "Request for Summary Rating Determination of Qualified Medical Evaluator's Report",
            "13",
            "100",
        ),
        ("Summary Rating Determination", None, "100"),
        ("Employee's Disability Questionnaire", None, "100"),
        ("Disability Questionnaire", None, "100"),
        # A supplemental report that spells the evaluator out.
        ("Supplemental Orthopaedic Panel Qualified Medical Evaluation Report", None, "12"),
        ("SUPPLEMENTAL ORTHOPAEDIC PANEL QUALIFIED MEDICAL EVALUATION REPORT", None, "12"),
        ("Agreed Medical Evaluation Supplemental Report", None, "12"),
        ("Supplemental to Panel Qualified Medical Evaluation", None, "12"),
        ("Panel Qualified Medical Evaluator's Supplemental Report", "13", "12"),
        # A therapy prescription, referral or order.
        ("Physical Therapy Prescription", "5", "100"),
        ("PHYSICAL THERAPY PRESCRIPTION", "5", "100"),
        ("Physical Therapy Referral Form", "5", "100"),
        ("Referral to Physical Therapy", "5", "100"),
        ("Chiropractic Referral", "5", "100"),
        ("Acupuncture Prescription", "5", "100"),
        ("PT Order", None, "100"),
        # A treating doctor's initial evaluation.
        ("Specialist Transcription - Initial Orthopedic Surgeon Evaluation", None, "2"),
        ("Initial Orthopaedic Surgeon Evaluation", None, "2"),
        ("Initial Orthopedic Evaluation", None, "2"),
        ("Initial Spine Surgeon Evaluation", None, "2"),
        ("Initial Physician Examination", None, "2"),
        ("Orthopedic Initial Evaluation and Request for Authorization", "10", "2"),
        # An email's subject line, and an employer's workability form.
        ("Fw: Patient Name (AME 12/18/2026)", "13", "100"),
        ("WC7892 Fw: Patient Name (AME 12/18/2026)", "13", "100"),
        ("FWD: QME appointment", "100", "100"),
        ("RE: Patient Name - AME", "13", "100"),
        ("Target Workability Form", None, "100"),
        ("Work Ability Form", None, "100"),
    ],
)
def test_the_december_17_rules(title, before, after):
    """DEMONSTRATES: each title answers ``after``; it answered ``before``."""
    assert classification.match_rules(title) == after


@pytest.mark.parametrize(
    "title, expected",
    [
        # A letter, notice or request about a supplemental report is paperwork.
        ("Letter to Request Panel Qualified Medical Evaluator Supplemental", "100"),
        ("Request for Supplemental Report from the Qualified Medical Evaluator", "100"),
        ("Notice of Supplemental Qualified Medical Evaluation", None),
        # The token rule keeps its titles.
        ("Supplemental QME Report", "12"),
        ("Supplemental Report in Response to Your Request", None),
        # A therapist's own note keeps 5, and an RFA for therapy is a request.
        ("Physical Therapy Initial Evaluation", "5"),
        ("Physical Therapy Daily Note", "5"),
        ("Physical Therapy Progress Report - Referral from Dr. Roe", "5"),
        ("Chiropractic Treatment Plan and Prescription", "5"),
        ("Acupuncture Session Note", "5"),
        ("RFA - Physical Therapy", "5"),
        ("RFA - Physical Therapy Prescription", "5"),
        ("Request for Authorization - Chiropractic Referral", "5"),
        ("Chiropractic Note and Referral", "5"),
        ("Physical Therapy Evaluation with Prescription", "5"),
        ("PT/INR Results", None),
        # Not a first evaluation, an evaluator's, or a therapist's.
        ("Orthopedic Re-Evaluation", None),
        ("Initial Orthopedic Evaluation - QME", "13"),
        ("Initial Orthopedic Panel Qualified Medical Evaluation", None),
        ("Initial Orthopedic Independent Medical Examination", None),
        ("Initial Physical Therapy Evaluation", "5"),
        ("Initial Chiropractic Evaluation", "5"),
        ("Initial Evaluation", None),
        ("Initial Psychological Evaluation", "100"),
        ("Primary Treating Physician's Initial Report", "2"),
        # Not a subject line or a workability form.
        ("Email - QME Report", "13"),
        ("Fw: QME Report", "13"),
        ("Return to Work Ability Statement", None),
        ("Patient Questionnaire", None),
        ("Pain Questionnaire", None),
    ],
)
def test_the_december_17_rules_leave_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rules existed."""
    assert classification.match_rules(title) == expected


# THE SENIOR REVIEWER'S LOGS, 2026-12-18 to 12-22, measured on the live records before shipping.
# Only three of the category asks in those logs survived the measurement; the rest are either
# already answered correctly by the model or contradicted by what the reviewers themselves do.
# Every "before" is what the title answered before the rule: None means the model decided it.
@pytest.mark.parametrize(
    "title, before",
    [
        # The reported case: the slip that schedules a scan was read as the scan.
        ("MRI Appointment Confirmation", "3"),
        ("CT Appointment Confirmation", "3"),
        ("Appointment Confirmation", None),
        ("Appointment Reminder", None),
        ("Appointment Notice", None),
        ("APPOINTMENT CONFIRMATION LETTER", None),
        ("Patient Appointment Reminders", None),
        # An imaging centre's own slip: still the slip.
        ("Radiology Appointment Confirmation", "3"),
    ],
)
def test_a_slip_that_schedules_something_is_not_the_something(title, before):
    """DEMONSTRATES: each title answers 100; it answered another rule or nothing."""
    assert before != "100"
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title, before",
    [
        ("Occupational Injury Status Report", None),
        ("OCCUPATIONAL INJURY STATUS REPORT", None),
        ("Occupational Injury Status Update", None),
        ("Status Report - Occupational Injury", None),
        ("Occupational Injury Status Note", None),
    ],
)
def test_an_occupational_injury_status_report_is_a_treating_visit(title, before):
    """DEMONSTRATES: each title answers 1; it answered another rule or nothing."""
    assert before != "1"
    assert classification.match_rules(title) == "1"


@pytest.mark.parametrize(
    "title, before",
    [
        ("Explanation of Benefits", None),
        ("EXPLANATION OF BENEFITS", None),
        ("Explanation of Benefits Statement", None),
        ("Provider Explanation of Benefits", None),
    ],
)
def test_an_explanation_of_benefits_is_paperwork(title, before):
    """DEMONSTRATES: each title answers 100; it answered another rule or nothing."""
    assert before != "100"
    assert classification.match_rules(title) == "100"


@pytest.mark.parametrize(
    "title, expected",
    [
        # A BARE "appointment" is never claimed. A therapy clinic's visit list is summarized about
        # as often as it is left out (36 live rows ending at 5 against 24 at 100), so a rule
        # claiming it would bury half of them.
        ("Appointment Detail", None),
        ("Therapy Appointment Detail", None),
        ("Appointment List", None),
        ("Appointment History", None),
        # The scan itself, and the order for one, keep their own rules.
        ("MRI of the Right Knee", "3"),
        ("X-Ray Report", "3"),
        ("MRI Order", "100"),
        # 3 rather than 10 on main as well: the RFA-plus-orders rule needs an order word and
        # this title has none, so imaging answers it. Unchanged here.
        ("Request for Authorization - MRI", "3"),
        # An evaluation's own notice already had a rule and keeps it.
        ("QME Evaluation Appointment Notice", "100"),
        # The DOCTOR'S FIRST REPORT of occupational injury is category 2, and it is the one other
        # document type whose title carries both "occupational" and "injury".
        ("Doctor's First Report of Occupational Injury or Illness", "2"),
        ("Doctors First Report of Occupational Injury", "2"),
        # This rule runs BEFORE the doctor's-first-report rule, so the lookahead is what
        # keeps it off a first report whose title also carries the status word.
        ("Doctor's First Report of Occupational Injury Status", "2"),
        # An evaluator's own report on the same subject keeps 13.
        ("AME Report - Occupational Injury Status", "13"),
        ("QME Occupational Injury Status Report", "13"),
        # All THREE words are required, and each one on its own does real work. Without the
        # status word an occupational injury report of any kind would be claimed; without
        # "occupational" or without the injury word, any status report would be.
        ("Occupational Injury Report", None),
        ("Occupational Injury Note", None),
        ("Work Injury Status Report", None),
        ("Injury Status Report", None),
        ("Occupational Health Status Report", None),
        ("Occupational Status Report", None),
        # "Occupational" without the status word is not this document.
        ("Occupational Therapy Progress Note", "5"),
        ("Occupational Medicine Consultation", None),
        # Neither is a status report that is not about an occupational injury.
        ("Work Status Report", "1"),
        # Answered 1 by the treating-visit rule since 2026-12-29, not by this one - which is
        # what this case is here to show.
        ("Disability Status Report", "1"),
        # Billing paperwork that already had a rule keeps it.
        ("Invoice", "100"),
        ("Billing Statement", "100"),
        # A utilization review determination is not an explanation of benefits.
        ("Utilization Review Determination", "15"),
        # The BENEFITS words are required: any other explanation keeps its own answer.
        ("Explanation of Coverage", None),
        ("Explanation of Review", None),
        ("Explanation of Findings", None),
    ],
)
def test_the_december_22_rules_leave_other_titles_alone(title, expected):
    """GUARD: every title here answered exactly this before the rules existed."""
    assert classification.match_rules(title) == expected


# A TREATING DOCTOR'S DISABILITY STATUS SLIP (the senior reviewer's 22-24 December logs, 2026):
# the same form from the same doctor filed 100 with Summarize off in August and 1 in October.
# "Disability and work status slips from the treating physician are category 1 and are
# summarized. The same form gets the same category each time."
#
# It had NO rule, so the cascade re-decided all 177 occurrences on the live box and gave three
# answers: 85 rows category 1, 71 category 100, 19 category 2. Where it chose 100 the reviewer
# KEPT 100 forty-eight times and moved it to 1 nine times, which read as a reason to leave this
# alone. Asked directly, 2026-12-29, the reviewer gave the reason those forty-eight look that
# way: "Yes these should generally be category 1, I think we sometimes miss them, or on occasion
# they are blank so we remove them. Let's keep it as category 1 by default though."
@pytest.mark.parametrize(
    "title",
    [
        "Disability Status",
        "Disability Status Report",
        "Disability Status Slip",
        "DISABILITY STATUS REPORT",
        "Primary Treating Physician's Disability Status Report",
    ],
)
def test_a_disability_status_slip_is_a_treating_report(title):
    assert classification.match_rules(title) == "1"


# The same precedence `work status` and `activity status` already have: a title that names a more
# specific document keeps it, so a slip attached to an evaluation cannot re-file the evaluation.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("QME Report - Disability Status", "13"),
        ("Permanent and Stationary Report with Disability Status", "2"),
        ("Doctor's First Report with Disability Status", "2"),
    ],
)
def test_a_more_specific_document_still_wins_over_the_slip(title, expected):
    assert classification.match_rules(title) == expected


# GUARD: `disability status` carries EXACTLY the precedence its two siblings carry, no more. The
# imaging, operative and deposition rules sit below the treating-visit rule and do not outrank
# any of the three status tokens - `_FOLLOWUP_YIELDS_TO` is the follow-up token's rule alone.
# Pinned as a pair so the three can never drift apart silently.
@pytest.mark.parametrize(
    "document",
    ["MRI of the Lumbar Spine", "Operative Report", "Deposition of the Applicant"],
)
def test_the_slip_carries_the_same_precedence_as_work_status(document):
    assert classification.match_rules(
        f"{document} - Disability Status"
    ) == classification.match_rules(f"{document} - Work Status")


# GUARD: the token is the phrase, not either word on its own. "Disability" appears in plenty of
# titles that are not a status slip, and a bare "status" in more.
@pytest.mark.parametrize(
    "title",
    [
        "Application for Disability Benefits",
        "Permanent Disability Rating",
        "Status Report",
        "Disability Evaluation Unit Letter",
        # Both words, but not the phrase: a payer's payment record and the state rating
        # bureau's, neither of them a treating doctor's slip.
        "Disability Benefits Payment Status",
        "Disability Evaluation Unit Rating Status",
    ],
)
def test_a_bare_disability_or_status_word_is_not_claimed(title):
    assert classification.match_rules(title) != "1"
