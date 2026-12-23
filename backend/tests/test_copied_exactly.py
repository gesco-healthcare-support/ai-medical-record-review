"""The summary copies the visit exactly - the senior reviewer's changelog of 2026-12-22, items 2,
4, 8 and 11.

Four kinds of error that all read as faithful, because the words are on the page in a different
tense, a different section, or an older value the chart struck through:

- a procedure the patient ASKED for, reported as done (his most serious: "the summary states
  something that did not happen");
- a normal measurement marked "(reduced)";
- a finding the chart updated in place, reported with the old value or with both;
- a value, grade or qualifier copied loosely.

Pinned by operative words rather than whole sentences, so wording can be tuned, but a rule cannot
be deleted silently.
"""

import pytest

from app.services import summarize_engine as se
from app.services.summary_verify import _HOUSE_RULES


# --- DEMONSTRATES: planned, requested, performed, completed earlier ----------------------------


def test_a_procedure_is_reported_as_done_only_when_it_was_done():
    # "The patient proceeded with repeat injections at this visit. None were given."
    preamble = se.build_preamble("1")
    # The instruction, not just the list: a mutation that kept the five words and dropped "never
    # report one as another" passed while this asserted only the list.
    assert "Keep these apart and never report one as another" in preamble
    assert "PERFORMED at this visit, RECOMMENDED" in preamble
    assert "REQUESTED, SCHEDULED, and COMPLETED EARLIER" in preamble
    assert "only where the document records that it was done AT THIS VISIT" in preamble
    assert "A patient wanting " in preamble


def test_asking_for_a_result_is_not_ordering_a_test():
    # "An EMG of the lower extremity was requested. It had already been done, and the doctor asked
    # for the results."
    assert "not ordering a new test" in se.build_preamble("1")


@pytest.mark.parametrize("category", ("1", "3", "9", "10", "14", "100", "777"))
def test_every_category_is_told_to_keep_them_apart(category):
    # A factuality rule, so it binds everywhere: a laboratory result and a deposition can report a
    # completed test as an ordered one just as a visit note can.
    assert "PERFORMED at this visit, RECOMMENDED" in se.build_preamble(category)


# --- DEMONSTRATES: a normal measurement is not reduced -------------------------------------------


def test_a_measurement_at_or_above_normal_is_not_reduced():
    # Shoulder extension 50 degrees and internal rotation 90 degrees, both sides, and left
    # adduction 50 degrees - all normal, all marked "(reduced)".
    preamble = se.build_preamble("1")
    assert "Do NOT call a measurement reduced when it is NOT below normal" in preamble
    assert "whatever the neighbouring measurements do" in preamble


def test_painful_is_not_reduced():
    assert "gives you" in se.build_preamble("1")
    assert '"painful", not "reduced"' in se.build_preamble("1")


def test_the_normal_values_have_a_named_source():
    # The reviewer named it: "Use the AMA Guides, 5th Edition, for the normal values." Without one
    # the comparison the rule requires is the model's own recollection.
    assert "AMA Guides" in se.build_preamble("1")
    assert "Fifth Edition" in se.build_preamble("1")


def test_the_reference_range_is_still_the_one_inference_exception():
    # GUARD: the carve-out Adrian weighed on 2026-07-30, which this change narrows but must not
    # remove - a bare measurement still has to tell the reader whether the joint moves.
    preamble = se.build_preamble("1")
    assert "ONE exception to the no-inference rule" in preamble
    assert "never replace a number with a word" in preamble


# --- DEMONSTRATES: a finding updated in place, and a visit by telephone --------------------------


def test_an_updated_finding_is_reported_at_its_new_value():
    preamble = se.build_preamble("1")
    assert "updates a finding in place" in preamble
    assert "report the NEW finding only" in preamble


def test_a_telephone_visit_says_so_and_reports_only_that_day():
    preamble = se.build_preamble("1")
    assert "TELEPHONE or VIDEO visit" in preamble
    assert "limited by" in preamble
    # What it must report, which is the half a mutation replaced with "the last examination on
    # file" while the test still passed.
    assert "give only what was found that day" in preamble
    assert "attributes to " in preamble


@pytest.mark.parametrize("category", ("3", "9", "10", "14"))
def test_a_category_with_no_examination_is_not_told_about_either(category):
    # They follow the findings flag, with `_C_NORMAL_FINDINGS`: a chart that strikes a finding
    # through and a visit by telephone are both examinations.
    assert "updates a finding in place" not in se.build_preamble(category)


# --- DEMONSTRATES: copy values and terms exactly -------------------------------------------------


def test_a_grade_or_a_qualifier_is_copied_as_written():
    # "Left elbow Tinel's positive" where the note says mildly positive; meniscus tear diagnoses
    # with "as current injury" dropped.
    preamble = se.build_preamble("1")
    assert "mildly positive" in preamble
    assert "as current injury" in preamble


def test_no_unit_the_document_does_not_give():
    # Nerve recovery "up to 1.5 years" where the note says "1.5" with no unit.
    assert "NOT add a unit the document does not give" in se.build_preamble("1")


def test_severity_and_timing_are_different_things():
    # "Constant severity" where the note says moderate severity with constant timing.
    preamble = se.build_preamble("1")
    assert "Keep SEVERITY and TIMING apart" in preamble
    assert "constant, intermittent, occasional" in preamble


def test_an_unclear_abbreviation_is_spelled_out_and_a_typo_is_not_copied():
    # "Scope of HA injections", a typing error in the note, copied into the summary.
    preamble = se.build_preamble("1")
    assert "Spell out an abbreviation" in preamble
    assert "do NOT copy a typing" in preamble


def test_a_body_part_code_number_is_not_copied():
    # A WCAB application lists the body parts claimed by the Board's numeric codes. They are not
    # billing codes, so the old rule did not reach them.
    preamble = se.build_preamble("1")
    # "do NOT write", not just the phrase: a mutation that dropped the NOT passed.
    assert "NOT write the numeric code a form gives for a body part" in preamble
    assert "in the words the document prints beside the code" in preamble
    assert "leave the " in preamble
    assert "item out rather than writing a bare number" in preamble


def test_the_billing_code_rule_is_still_there():
    # GUARD: the rule this one widened.
    assert "Do NOT write ICD, CPT, or other billing codes" in se.build_preamble("1")


@pytest.mark.parametrize("category", ("3", "9", "14", "100"))
def test_every_category_keeps_the_code_rule(category):
    assert "numeric code a form gives for a body part" in se.build_preamble(category)


# --- DEMONSTRATES: the audit agrees with generation ----------------------------------------------


def test_the_audit_knows_severity_from_timing():
    # Paired with `_FACTUALITY`. Without it the audit reads "moderate and constant" as intensity
    # stated twice and deletes one of them.
    assert "Severity (mild, moderate, " in _HOUSE_RULES
    assert "BOTH are kept" in _HOUSE_RULES
    assert "not stating intensity twice" in _HOUSE_RULES


def test_the_audit_still_removes_a_doubled_intensity():
    # GUARD: the rule the carve-out sits inside.
    # Worded so it holds whichever side of this change the rule is on: the carve-out moved the
    # sentence's opening word, and a guard that only this branch can satisfy is not a guard.
    assert "let intensity be stated twice" in _HOUSE_RULES
    assert '"moderate 6/10"' in _HOUSE_RULES


def test_the_audit_strikes_a_direction_that_contradicts_the_measurement():
    # Paired with `_C_RANGE_OF_MOTION`. The audit was told only to ADD a missing direction, so a
    # wrong one survived it; and both sides now name the same source for the normal value.
    assert "CONTRADICTS the measurement" in _HOUSE_RULES
    assert "strike the word and leave the " in _HOUSE_RULES
    assert "AMA Guides" in _HOUSE_RULES


def test_the_audit_still_keeps_a_direction_it_reached_from_a_reference_range():
    # GUARD: the pair that drifted once already, where the audit deleted directions the generator
    # was required to add.
    assert "NOT unsupported and must be KEPT" in _HOUSE_RULES
