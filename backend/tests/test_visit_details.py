"""The summary reports what the visit documents - the senior reviewer's changelog of 2026-12-22.

He proofread three records on our model and corrected 36 of 41 summaries; the changelog ranks what
the summaries left out first, at 26 of those 41. These tests pin the five rules that answers it,
the categories each binds on, and the two places the audit would otherwise undo them.

Pinned by operative words rather than whole sentences, so wording can be tuned, but a rule cannot
be deleted silently.
"""

import pytest

from app.services import summarize_engine as se
from app.services.summary_verify import _HOUSE_RULES

# The categories whose documents record an encounter with an examination, and the ones that do
# not. 8, 15, 16 and 17 are in the second list on purpose: they share a MINIMAL preamble by two
# deliberate decisions, and the reviewer's log says nothing about any of them.
_ENCOUNTER = ("1", "2", "5", "12", "13")
_NOT_AN_ENCOUNTER = ("3", "8", "9", "10", "14", "15", "16", "17", "100")


# --- DEMONSTRATES: an examination is reported as the document records it -----------------------


def test_an_examination_reports_the_findings_recorded_as_normal():
    # "Documented normal exam findings (gait, muscle testing, sensation, reflexes, no scars or
    # bruising) ... were also missing", and twice more in the same log. Before this the block said
    # "Omit anything recorded as normal" of an examination as well as a history.
    preamble = se.build_preamble("1")
    assert "An EXAMINATION is reported as the document records it" in preamble
    assert "alongside the abnormal ones" in preamble
    # A normal finding written as an absence is still a finding - the clause, not just the phrase:
    # a mutation that flipped it to "is left out" passed while this asserted only "stated as an
    # absence".
    assert "stated as an absence" in preamble
    assert "is a finding and is reported too" in preamble
    # And the model must not invent one for a part the document does not examine.
    assert "a part it does not examine is not called normal" in preamble


def test_a_history_still_omits_what_it_records_as_normal():
    # GUARD. The reviewer asked about the EXAMINATION. The history and the assessment keep the rule
    # they have had since 2026-07-31: a reader assumes anything not mentioned was normal, and an
    # absence stated against a point of the history is not content.
    preamble = se.build_preamble("1")
    assert "describing a HISTORY or a clinical ASSESSMENT" in preamble
    assert "no known allergies" in preamble
    assert "REFUSED, declined, deferred, or not" in preamble
    assert "INCONCLUSIVE or non-diagnostic" in preamble


def test_a_diagnostic_study_still_reports_a_normal_verdict():
    # GUARD: the carve-out that keeps an imaging summary from emptying out (PR #55).
    assert "verdict IS the content" in se.build_preamble("3")
    assert "verdict IS the content" in se.build_preamble("14")


# --- DEMONSTRATES: the checklist ----------------------------------------------------------------


def test_the_checklist_names_everything_the_reviewer_found_missing():
    preamble = se.build_preamble("1")
    assert "check the document for each item below" in preamble
    for item in (
        "x-rays, MRIs, EMGs, nerve studies and laboratory tests reviewed at this visit",
        "the improvement the patient reports, with its percentage",
        "current and newly prescribed medications",
        "past surgeries, with their dates",
        "referrals, the follow-up interval and the tests planned",
        "Request for Authorization filed with this visit",
    ):
        assert item in preamble, item


def test_the_checklist_does_not_turn_into_a_list_of_empty_headings():
    # The closing sentence is what stops a checklist becoming a point list - `_C_POINT_SCOPE`
    # forbids adding a point the category rules do not name, and that rule stands.
    preamble = se.build_preamble("1")
    assert "under the point the category rules already ask for" in preamble
    assert "Do NOT mention an item the document does not document" in preamble
    assert "Include a point ONLY if" in preamble  # _C_POINT_SCOPE, unchanged


def test_an_rfa_request_belongs_in_the_treatment_plan():
    # "When an RFA is part of the visit, its requests belong in the treatment plan" - the request is
    # on pages the visit's own document now holds, so nothing else reports it.
    assert "belongs in the treatment plan" in se.build_preamble("1")


@pytest.mark.parametrize("category", _ENCOUNTER)
def test_a_category_that_records_an_encounter_gets_the_checklist(category):
    assert "check the document for each item below" in se.build_preamble(category)


@pytest.mark.parametrize("category", _NOT_AN_ENCOUNTER)
def test_a_category_that_records_no_encounter_does_not(category):
    # A study, a laboratory result, a form and a deposition document none of these items; sending
    # the checklist there is the per-category assembly regression of T4 all over again.
    assert "check the document for each item below" not in se.build_preamble(category)


# --- DEMONSTRATES: a permanent and stationary report --------------------------------------------


def test_a_permanent_and_stationary_report_states_its_six_things():
    preamble = se.build_preamble("2")
    assert "PR-4 or states that the patient is permanent and stationary" in preamble
    for item in ("causation", "apportionment WITH the reasoning", "future medical care"):
        assert item in preamble, item


# --- DEMONSTRATES: prior history and diagnostic testing -----------------------------------------


@pytest.mark.parametrize("category", ("2", "12", "13"))
def test_a_comprehensive_report_carries_the_prior_history_and_the_studies(category):
    preamble = se.build_preamble(category)
    assert '"Prior medical history" point' in preamble
    assert '"Diagnostic testing" point' in preamble


def test_a_review_of_records_uses_a_discussion_point_instead():
    # The reviewer's own exception: a record review "must say whose findings are being reported and
    # include the reviewing doctor's own comments".
    preamble = se.build_preamble("12")
    assert "review of another doctor's records instead names whose findings it reports" in preamble
    assert '"Discussion" point' in preamble


@pytest.mark.parametrize("category", ("1", "5", "16"))
def test_a_treating_report_is_not_told_to_add_those_two_points(category):
    # GUARD: `_C_POINT_SCOPE` forbids a point the category rules do not name, and the treating
    # categories do not name these two.
    assert '"Prior medical history" point' not in se.build_preamble(category)


# --- DEMONSTRATES: work status ------------------------------------------------------------------


@pytest.mark.parametrize("category", ("1", "2", "12", "13"))
def test_the_work_status_rule_goes_where_a_work_status_point_exists(category):
    preamble = se.build_preamble(category)
    assert "disability or work status section of THIS visit" in preamble


@pytest.mark.parametrize("category", ("3", "5", "9", "10", "14", "16", "100"))
def test_a_category_with_no_work_status_point_is_not_told_about_one(category):
    # 5 and 16 are the two worth pinning: a therapy note records an encounter but its prompt names
    # no work-status point, and a discharge summary's prompt does name one but it keeps the
    # minimal preamble 15 and 17 have.
    assert "disability or work status section of THIS visit" not in se.build_preamble(category)


def test_the_work_status_rule_names_what_a_work_status_is_not():
    preamble = se.build_preamble("1")
    assert "An employer, a job title and a follow-up instruction are NOT a work" in preamble
    assert "return to clinic, not return to work" in preamble
    # The placeholder the factuality rules already forbid, which arrived in the point all the same.
    assert "rather than writing that it is not specified" in preamble


# --- DEMONSTRATES: each side, each body part -----------------------------------------------------


def test_each_side_keeps_its_own_figure():
    preamble = se.build_preamble("1")
    assert "separate measurement, percentage, finding or result for each" in preamble
    # What the rule tells the model to DO. A mutation that replaced this with "report one figure
    # for both" passed while the test asserted only the opening clause.
    assert "report each one with the side or part it belongs to" in preamble
    assert "Do not " in preamble and "combine them into one figure" in preamble
    assert "do not attach a general statement to a particular body part" in preamble


def test_the_catch_all_is_not_given_the_examination_blocks():
    # GUARD. They take the `measurements` gate, with vitals, pain and range of motion, so the scope
    # question #216 reserves about the catch-all stays reserved rather than answered here.
    catch_all = se.build_preamble("100")
    for absent in (
        "separate measurement, percentage, finding or result for each",
        "check the document for each item below",
        "permanent and stationary or at",
    ):
        assert absent not in catch_all, absent
    # But an unknown id still gets every one of them: default-INCLUDE for a brand-new category.
    unknown = se.build_preamble("777")
    for present in (
        "separate measurement, percentage, finding or result for each",
        "check the document for each item below",
        "permanent and stationary or at",
        '"Prior medical history" point',
        "disability or work status section of THIS visit",
    ):
        assert present in unknown, present


# --- DEMONSTRATES: the audit does not undo any of it --------------------------------------------


def test_the_audit_keeps_a_past_surgery_and_a_reviewed_study():
    # The pairing this change needed. Rule 6 removes content the SOURCE attributes to an earlier
    # date, and it binds on categories 1 and 2 - exactly the two the checklist now asks for a past
    # surgery and the results of the studies reviewed at the visit, both of which carry an earlier
    # date. Without the carve-out generation is required to add what the audit is required to cut.
    assert "past " in _HOUSE_RULES
    assert "surgery with its date" in _HOUSE_RULES
    assert "diagnostic study, laboratory test or nerve study" in _HOUSE_RULES
    assert "prior medical history and prior injuries" in _HOUSE_RULES


def test_the_audit_still_removes_an_earlier_visits_own_findings():
    # GUARD: the carve-out must not swallow the rule. What may stay is named, and it is everything
    # that is NOT another encounter's own findings.
    assert "is a recap of a prior encounter and does not belong" in _HOUSE_RULES
    assert "not another encounter's own findings" in _HOUSE_RULES


def test_the_document_date_block_carves_out_the_same_things():
    # The generation counterpart of rule 6, and the pair that has drifted twice before.
    block = se._document_date_block("05/06/2026")
    assert "previous visit's OWN findings" in block
    assert "past surgery with its date" in block
    assert "prior medical history and prior injuries" in block


def test_the_document_date_block_rejects_a_reprinted_entry():
    # "Notes may reprint the intake form and earlier visits" - and a reprinted entry need not carry
    # a date at all, which is why the date-attribution sentence alone did not catch it.
    block = se._document_date_block("05/06/2026")
    assert "REPRINT the intake form" in block
    assert "recorded for this visit" in block


def test_the_date_block_is_still_empty_without_a_date():
    # GUARD: the sentinel and the empty case, which the caller relies on.
    assert se._document_date_block("") == ""
    assert se._document_date_block("-") == ""
    assert se._document_date_block(None) == ""
