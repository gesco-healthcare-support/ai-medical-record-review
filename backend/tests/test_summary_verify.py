"""Unit tests for the summary faithfulness verify pass (services.summary_verify).

Pure: the Gemini provider's client + retry seam are monkeypatched, so no Vertex call is made.
They are patched on services.llm.gemini rather than on this module, because summary_verify now
goes through the provider abstraction - so these tests also cover that translation.
"""

import json
import logging

import pytest

from app.config import get_settings
from app.services import summary_verify as sv
from app.services.llm import gemini as gm


class _Resp:
    def __init__(self, text):
        self.text = text


def _fake_gen(payload):
    def gen(client, *, model, contents, config, **_kw):
        return _Resp(json.dumps(payload))

    return gen


def test_flags_and_fixes_unsupported(monkeypatch):
    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(
        gm,
        "generate_with_retry",
        _fake_gen(
            {
                "fixed_text": "Back pain noted.",
                "issues": [{"type": "unsupported", "detail": "knee surgery"}],
            }
        ),
    )
    result = sv.verify_summary("m", "back pain", "Back pain noted. Knee surgery done.")
    assert result["fixed_text"] == "Back pain noted."
    assert len(result["issues"]) == 1
    assert result["issues"][0]["type"] == "unsupported"


def test_faithful_summary_unchanged(monkeypatch):
    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(
        gm, "generate_with_retry", _fake_gen({"fixed_text": "All supported.", "issues": []})
    )
    result = sv.verify_summary("m", "src", "All supported.")
    assert result["issues"] == []
    assert result["fixed_text"] == "All supported."
    assert result["ok"] is True  # the audit ran and its reply parsed


def test_blank_summary_short_circuits(monkeypatch):
    called = []
    monkeypatch.setattr(gm, "get_genai_client", lambda: called.append(1))
    monkeypatch.setattr(gm, "generate_with_retry", _fake_gen({"fixed_text": "x", "issues": []}))
    result = sv.verify_summary("m", "src", "   ", title="A TITLE")
    # ok is False, not True: no model was called, so nothing was verified. A degenerate row must not
    # end up claiming a check that never happened.
    assert result == {
        "fixed_text": "   ",
        "fixed_title": "A TITLE",
        "issues": [],
        "ok": False,
        # Still exact equality, deliberately. These two assertions pin the WHOLE fail-safe shape,
        # which is the point of them - loosening to a subset match to accommodate new keys would
        # throw away the guarantee. The token fields joined that shape on 2026-09-10.
        #
        # None, not 0: no model was ever called here, so there is no usage to report. Zero tokens
        # would mean the provider answered and spent nothing, which is a different event.
        "truncated": False,
        "input_tokens": None,
        "output_tokens": None,
    }
    assert called == []  # no model call for an empty summary


def test_model_failure_returns_original(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("vertex down")

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", boom)
    result = sv.verify_summary("m", "src", "Original summary.", title="ORIGINAL TITLE")
    # Fail-safe covers the title too: a broken check must never blank a good header.
    assert result == {
        "fixed_text": "Original summary.",
        "fixed_title": "ORIGINAL TITLE",
        "issues": [],
        "ok": False,
        # The call RAISED, so no response object exists to read usage from - None rather than 0,
        # and truncated False because nothing came back to be truncated. That distinction is the
        # reason these fields were added: `ok` False alone folds "nothing to audit", "the reply hit
        # the cap" and "something threw" into one value, and the benchmark could not tell them
        # apart on the stage that turned out to waste 93 percent of its model time.
        "truncated": False,
        "input_tokens": None,
        "output_tokens": None,
    }


def test_blank_fixed_text_keeps_original(monkeypatch):
    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", _fake_gen({"fixed_text": "  ", "issues": []}))
    result = sv.verify_summary("m", "src", "Keep me.")
    assert result["fixed_text"] == "Keep me."
    # ok stays True: the audit ran and returned valid structured output, it simply had nothing
    # usable to offer. That is a different event from the audit failing, and conflating the two is
    # what made this invisible in the first place.
    assert result["ok"] is True


class _TruncatedResp:
    """A reply cut off at the token cap: a valid JSON prefix, no closing brace, and the MAX_TOKENS
    finish reason the provider reads to set `truncated`."""

    def __init__(self, text):
        self.text = text
        self.candidates = [type("_C", (), {"finish_reason": "MAX_TOKENS"})()]


def test_a_truncated_reply_is_not_a_verification(monkeypatch):
    """WHEN the audit reply hits the token cap, THE SYSTEM SHALL keep the original AND report that
    no verification happened.

    This is the observed production failure: dynamic thinking is billed against the same
    max_output_tokens as the reply, so on a hard row the reasoning consumes the budget and the JSON
    arrives cut off - `Unterminated string starting at: line 2 column 17 (char 18)` is a reply that
    died right after the opening quote of fixed_text.
    """
    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(
        gm,
        "generate_with_retry",
        lambda client, **_kw: _TruncatedResp('{\n  "fixed_text": "The claimant rep'),
    )
    result = sv.verify_summary("m", "src", "Original summary.", title="ORIGINAL TITLE")
    assert result["ok"] is False
    assert result["fixed_text"] == "Original summary."  # fail-safe still returns the original
    assert result["fixed_title"] == "ORIGINAL TITLE"
    assert result["issues"] == []


def test_title_is_audited_and_corrected(monkeypatch):
    # WHEN the pass finds a laterality error in the title, THE SYSTEM SHALL return a corrected title
    # alongside the corrected body, and name the issue type.
    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(
        gm,
        "generate_with_retry",
        _fake_gen(
            {
                "fixed_text": "Body.",
                "fixed_title": "JANE SMITH, M.D. MRI OF THE LEFT KNEE",
                "issues": [{"type": "laterality", "detail": "title said right, source says left"}],
            }
        ),
    )
    result = sv.verify_summary(
        "m", "left knee MRI", "Body.", title="JANE SMITH, M.D. MRI OF THE RIGHT KNEE"
    )
    assert result["fixed_title"] == "JANE SMITH, M.D. MRI OF THE LEFT KNEE"
    assert result["issues"][0]["type"] == "laterality"


def test_title_is_sent_to_the_model_when_given(monkeypatch):
    seen = {}

    def gen(client, *, model, contents, config, **_kw):
        seen["contents"] = contents
        return _Resp(json.dumps({"fixed_text": "Body.", "issues": []}))

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", gen)
    sv.verify_summary("m", "the source", "Body.", title="A TITLE")
    assert "TITLE:\nA TITLE" in "".join(seen["contents"])
    assert "SOURCE:\nthe source" in "".join(seen["contents"])


def test_the_call_sets_its_own_thinking_budget(monkeypatch):
    # REGRESSION: the retry seam applies thinking_budget=0 to any call that does not set one, and
    # summary_model (2.5-pro) rejects 0 with a 400. Because this module is fail-safe, that 400 was
    # swallowed and every verify silently returned the original summary. The call must therefore
    # carry its own thinking_config.
    seen = {}

    def gen(client, *, model, contents, config, **_kw):
        seen["thinking"] = config.thinking_config
        return _Resp(json.dumps({"fixed_text": "Body.", "issues": []}))

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", gen)
    sv.verify_summary("m", "src", "Body.")
    assert seen["thinking"] is not None
    assert seen["thinking"].thinking_budget != 0


def test_the_audit_enforces_house_style_not_only_faithfulness():
    """The six rules the editors asked for on 2026-07-30 are all FAITHFUL to the source, so the
    original prompt - which said "do NOT re-style a faithful sentence" and "do NOT drop content that
    IS supported" - forbade the audit from touching any of them. It now carries them explicitly, and
    still forbids restyling anything else."""
    prompt = sv.VERIFY_PROMPT
    assert "HOUSE RULES" in prompt
    for operative in (
        "HEIGHT AND WEIGHT",
        "PAIN",
        "CAPITALISATION",
        "RANGE OF MOTION",
        "DUPLICATION",
        "PREVIOUS VISITS",
    ):
        assert operative in prompt, operative
    # The licence to restyle must stay bounded to those rules, or the pass starts rewriting good
    # prose and the raw/verified distinction stops meaning anything.
    assert "the one reason you may edit a sentence that is perfectly faithful" in prompt
    assert "do NOT re-style a sentence that breaks neither" in prompt
    # The title is an all-capitals header by design (812 of 813 measured human entries), so the
    # capitalisation rule must exempt it or the audit would "fix" every title.
    assert "The TITLE is exempt" in prompt
    # Rule 1 is height and weight only; the audit must not strip vitals Adrian has not ruled on.
    assert "Those two ONLY" in prompt
    assert "never remove a BMI" in prompt


def test_every_house_rule_has_its_own_issue_type():
    # Stored issues are the only way to measure whether a rule fires, so a rule without its own type
    # is a rule nobody can audit. Kept in step with the six HOUSE RULES above.
    types = set(_RESPONSE_SCHEMA_ISSUE_TYPES())
    assert {
        "unsupported",
        "contradiction",
        "date",
        "laterality",
    } <= types  # faithfulness, unchanged
    assert {
        "vitals",
        "pain_descriptor",
        "capitalization",
        "range_of_motion",
        "duplicate_finding",
        "prior_visit",
    } <= types


def _RESPONSE_SCHEMA_ISSUE_TYPES():
    return sv._RESPONSE_SCHEMA["properties"]["issues"]["items"]["properties"]["type"]["enum"]


def test_the_document_date_reaches_the_model_when_given(monkeypatch):
    # Rule 6 cannot be checked without it: the source names several dates and only the caller knows
    # which one is this sub-document's.
    seen = {}

    def gen(client, *, model, contents, config, **_kw):
        seen["contents"] = contents
        return _Resp(json.dumps({"fixed_text": "Body.", "issues": []}))

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", gen)
    sv.verify_summary("m", "the source", "Body.", document_date="03/09/2023")
    assert "THIS DOCUMENT'S DATE:\n03/09/2023" in "".join(seen["contents"])


@pytest.mark.parametrize("date", [None, "", "   ", "-"])
def test_a_missing_document_date_is_omitted_rather_than_asserted(monkeypatch, date):
    # Segmentation could not read a date -> rule 6 is skipped. Sending "-" would invite the model to
    # treat everything as a prior visit.
    seen = {}

    def gen(client, *, model, contents, config, **_kw):
        seen["contents"] = contents
        return _Resp(json.dumps({"fixed_text": "Body.", "issues": []}))

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", gen)
    sv.verify_summary("m", "the source", "Body.", document_date=date)
    assert "THIS DOCUMENT'S DATE" not in "".join(seen["contents"])


def _sent(monkeypatch, **kwargs):
    """The text one audit call sends, with the model stubbed."""
    seen = {}

    def gen(client, *, model, contents, config, **_kw):
        seen["contents"] = contents
        return _Resp(json.dumps({"fixed_text": "Body.", "issues": []}))

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", gen)
    sv.verify_summary("m", "the source", "Body.", **kwargs)
    return "".join(seen["contents"])


def test_one_visit_of_a_page_of_several_is_told_which_visit_it_is(monkeypatch):
    """DEMONSTRATES the reviewer's report of 2026-10-30: told nothing, the audit read one visit's
    summary against a page of seven studies as incomplete and rewrote it into another study."""
    assert "THIS SUMMARY'S VISIT:\n02/04/2026" in _sent(monkeypatch, visit_date="02/04/2026")
    assert "THIS SUMMARY'S VISIT:\nundated" in _sent(monkeypatch, visit_date="-")
    assert "THIS SUMMARY'S VISIT" in sv.VERIFY_PROMPT
    assert "never replace this visit's content with it" in sv.VERIFY_PROMPT


def test_one_study_of_a_page_of_several_is_told_its_study_beside_its_date(monkeypatch):
    """DEMONSTRATES the senior reviewer's report of 2026-12-04: three studies of ONE date are told
    apart by their study, which the date alone cannot do."""
    sent = _sent(monkeypatch, visit_date="06/19/2025", visit_study="X-RAY OF THE RIGHT FOOT")
    assert "THIS SUMMARY'S VISIT:\n06/19/2025, X-RAY OF THE RIGHT FOOT\n" in sent
    undated = _sent(monkeypatch, visit_date="-", visit_study="X-RAY OF THE RIGHT FOOT")
    assert "THIS SUMMARY'S VISIT:\nundated, X-RAY OF THE RIGHT FOOT\n" in undated
    assert "when it names a study, only that study" in sv.VERIFY_PROMPT
    assert "or for any other study" in sv.VERIFY_PROMPT


def test_a_study_alone_with_no_visit_date_tells_the_audit_nothing(monkeypatch):
    """GUARD: the study is only ever said beside a visit's date - an unsplit row sends neither."""
    assert "THIS SUMMARY'S VISIT" not in _sent(monkeypatch, visit_study="X-RAY OF THE RIGHT FOOT")


@pytest.mark.parametrize("on", [True, False], ids=["switch-on", "switch-off"])
def test_the_audit_keeps_its_hands_off_a_forms_choices_with_the_switch(monkeypatch, on):
    """DEMONSTRATES the reviewer's report of 2026-11-06. The audit reads only the OCR text, which
    prints every choice on a form ticked or not, so a summary of the two ticked procedures looks
    incomplete beside five printed ones. With SUMMARY_FORM_MARKS it may neither add a choice from
    that list nor delete one as unsupported; GUARD: without it, the audit is sent today's prompt."""
    prompt = sv.VERIFY_PROMPT_FORM_CHOICES
    assert "whether or not it was marked" in prompt
    assert "the check marks themselves do not survive in the text" in prompt
    assert "never add a choice from such a list" in prompt
    assert "never remove one as unsupported only because the SOURCE cannot show its mark" in prompt
    assert prompt.index("never add a choice") < prompt.index("- Then apply the HOUSE RULES.")
    assert "never add a choice" not in sv.VERIFY_PROMPT
    assert prompt.replace(sv._FORM_CHOICES_BULLET, "", 1) == sv.VERIFY_PROMPT
    seen = {}

    def gen(client, *, model, contents, config, **_kw):
        seen["system"] = config.system_instruction
        return _Resp(json.dumps({"fixed_text": "Body.", "issues": []}))

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", gen)
    monkeypatch.setattr(get_settings(), "summary_form_marks", on, raising=False)
    sv.verify_summary("m", "the source", "Body.")
    assert seen["system"] == (sv.VERIFY_PROMPT_FORM_CHOICES if on else sv.VERIFY_PROMPT)
    assert sv.audit_prompt() == seen["system"]


@pytest.mark.parametrize("visit", [None, "", "   "])
def test_a_body_that_is_not_one_visit_of_several_is_told_nothing(monkeypatch, visit):
    """GUARD: every other summary's audit call is unchanged."""
    assert "THIS SUMMARY'S VISIT" not in _sent(monkeypatch, visit_date=visit)
    assert "THIS SUMMARY'S VISIT" not in _sent(monkeypatch)


def test_blank_fixed_title_falls_back_to_the_original(monkeypatch):
    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(
        gm,
        "generate_with_retry",
        _fake_gen({"fixed_text": "Body.", "fixed_title": "   ", "issues": []}),
    )
    result = sv.verify_summary("m", "src", "Body.", title="KEEP THIS TITLE")
    assert result["fixed_title"] == "KEEP THIS TITLE"


# --- the audit's own output cap: reachable from the app, and reported honestly -------------------
#
# `verify_summary` has taken a `max_output_tokens` override since #285 so a caller that knows its
# own reply distribution can bound what a runaway costs. Two halves of that were unfinished: the
# truncation warning still read the SETTING rather than the override actually in force, and the
# app's one production caller had no setting to pass, so it could not opt in at all.


def _cap_seen(monkeypatch, **kwargs):
    """Run one audit and return the max_output_tokens the provider was actually called with."""
    seen = {}

    def gen(client, *, model, contents, config, **_kw):
        seen["cap"] = config.max_output_tokens
        return _Resp(json.dumps({"fixed_text": "Body.", "fixed_title": "T", "issues": []}))

    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(gm, "generate_with_retry", gen)
    sv.verify_summary("m", "src", "Body.", title="T", **kwargs)
    return seen["cap"]


def test_the_audit_shares_the_body_budget_when_nothing_overrides_it(monkeypatch):
    """WHEN neither the argument nor the setting is given, THE SYSTEM SHALL use the body's budget.

    A GUARD, not a demonstration: it passes on main too. It is here because leaving the default
    alone EXACTLY is the property that lets this knob ship dark - if the resolution ever started
    landing somewhere else, every deployed box would change audit behaviour on upgrade with nothing
    said.
    """
    get_settings.cache_clear()
    monkeypatch.delenv("AUDIT_MAX_OUTPUT_TOKENS", raising=False)
    try:
        assert _cap_seen(monkeypatch) == get_settings().summary_max_output_tokens
    finally:
        get_settings.cache_clear()


def test_an_override_is_the_cap_the_audit_actually_runs_under(monkeypatch):
    """WHEN a caller passes an override, THE SYSTEM SHALL call the model with it.

    A GUARD: this is #285's behaviour and it passes on main. It is worth pinning anyway because the
    resolution below it grew two more tiers, and the argument staying authoritative through that is
    the property the benchmark harness depends on.
    """
    assert _cap_seen(monkeypatch, max_output_tokens=2048) == 2048


def test_the_audit_cap_setting_is_reachable_without_a_code_change(monkeypatch):
    """WHEN `audit_max_output_tokens` is set, THE SYSTEM SHALL run the audit under it.

    `verify_summary` has taken the argument since #285 and the benchmark harness passes one, but the
    app's single production caller passed nothing and there was no setting to pass - so on a
    deployed box the knob existed and could not be reached. Which way the cap should move is an open
    question (see config.py); this pins the wiring, not a policy.
    """
    get_settings.cache_clear()
    monkeypatch.setenv("AUDIT_MAX_OUTPUT_TOKENS", "2048")
    try:
        assert _cap_seen(monkeypatch) == 2048
    finally:
        get_settings.cache_clear()


def test_an_explicit_argument_still_beats_the_setting(monkeypatch):
    """WHEN both are given, THE SYSTEM SHALL prefer the argument.

    The order matters and is not arbitrary: the setting is an operator's decision for the whole
    deployment, the argument is a caller that knows its own reply distribution. A caller that has
    measured itself is the narrower claim, so it wins - and the benchmark harness, which is exactly
    such a caller, keeps behaving the same whatever a box sets.

    Passes on main, but only VACUOUSLY - there is no setting there for the argument to beat, so the
    assertion is not exercising a precedence rule until this change exists. Read it as a guard over
    the new middle tier rather than as a demonstration.
    """
    get_settings.cache_clear()
    monkeypatch.setenv("AUDIT_MAX_OUTPUT_TOKENS", "2048")
    try:
        assert _cap_seen(monkeypatch, max_output_tokens=777) == 777
    finally:
        get_settings.cache_clear()


def test_a_truncated_audit_names_the_cap_that_was_in_force(monkeypatch, caplog):
    """WHEN an overridden audit hits its cap, THE SYSTEM SHALL name THAT cap, not the setting.

    The warning read `get_settings().summary_max_output_tokens` while the call used the override, so
    the two disagreed for exactly the callers that opt in. The benchmark harness passes an override
    on every audit, which put the wrong number in the log in the one place audit truncation was
    being diagnosed - a diagnostic that contradicts the run it is describing is worse than none.

    2048 is deliberately not the default here, so a warning that still quoted the setting would
    print 8192 and fail on the value rather than on the wording.
    """
    monkeypatch.setattr(gm, "get_genai_client", lambda: None)
    monkeypatch.setattr(
        gm,
        "generate_with_retry",
        lambda client, **_kw: _TruncatedResp('{\n  "fixed_text": "The claimant rep'),
    )
    with caplog.at_level(logging.WARNING):
        result = sv.verify_summary("m", "src", "Body.", title="T", max_output_tokens=2048)

    assert result["ok"] is False  # still fail-safe
    warning = "".join(r.getMessage() for r in caplog.records)
    assert "2048-token cap" in warning
    assert str(get_settings().summary_max_output_tokens) not in warning


def test_a_diagnostic_study_keeps_its_findings_and_its_impression():
    """Adam Flake, 2026-09-24: "the 05/15/25 lumbar spine MRI only includes the impression, while
    the 05/15/25 cervical spine MRI includes both the findings and the impression as it is supposed
    to." Both halves of the pipeline used to delete the Findings when the Impression restated them -
    the category 3 prompt and this audit's rule 5 - so which MRIs kept them came down to wording.
    Now both say to keep both."""
    from app.services import prompts

    audit = sv.VERIFY_PROMPT
    assert "KEEP BOTH" in audit
    assert "keep the Impression and drop the Findings" not in audit
    diagnostic = prompts.prompts["category_03"]
    assert "report BOTH, every time" in diagnostic
    assert "keep the impression ONLY" not in diagnostic
    # An example that shows the two together, since every example used to show the impression alone.
    assert "**Findings**:" in diagnostic.split("<examples>", 1)[1]


def test_an_impairment_rating_states_the_method_for_every_body_part():
    """Adam Flake, 2026-09-24, on an MMI report: "it gave the correct rating method for the cervical
    spine, but not the shoulders ... not the right detail that the shoulder were rated for abnormal
    range of motion." Both prompts that carry an Impairment Rating point now ask for the method per
    body part, in the same words."""
    from app.services import prompts

    for key in ("category_02", "category_13"):
        assert "For EACH body part rated, state HOW it was rated" in prompts.prompts[key], key


def test_a_diagnostic_study_reports_every_finding_not_a_selection():
    """Adam Flake, 2026-09-25, on a 07/07/23 MRI: "the MRI findings are not being completely
    summarized ... not all the findings are included." That summary carried BOTH headings, so the
    report-both rule alone did not cover it: the model kept a selection of the findings."""
    from app.services import prompts

    diagnostic = prompts.prompts["category_03"]
    assert "Report EVERY finding the findings section states" in diagnostic
    assert "report BOTH, every time" in diagnostic


# --- #348: on our model the audit asks for issues, then the title, then the summary -------------


class _Reply:
    def __init__(self, payload):
        self.text = json.dumps(payload)
        self.truncated = False
        self.input_tokens = 10
        self.output_tokens = 20


def _capturing_provider(monkeypatch, payload):
    sent = {}

    class _Provider:
        def generate_structured(self, **kwargs):
            sent.update(kwargs)
            return _Reply(payload)

    monkeypatch.setattr(sv, "get_provider", lambda *a, **k: _Provider())
    return sent


def _summarize_backend(monkeypatch, backend, issues_first=True):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_backend", backend)
    monkeypatch.setattr(settings, "llm_backend_overrides", "")
    monkeypatch.setattr(settings, "vllm_audit_issues_first", issues_first)


def test_on_our_model_the_audit_lists_issues_then_title_then_summary(monkeypatch):
    """vLLM writes an object's fields in schema order, so the order IS the instruction: the shared
    order made our model open with `fixed_text` and it wrote the title there (#348)."""
    _summarize_backend(monkeypatch, "vllm")
    sent = _capturing_provider(
        monkeypatch,
        {
            "issues": [{"type": "vitals", "detail": "height"}],
            "corrected_title": "A TITLE",
            "corrected_summary": "**Diagnoses**: Lumbar strain.",
        },
    )

    result = sv.verify_summary("m", "src", "**Diagnoses**: Lumbar strain. Height 5 ft.", title="T")

    assert list(sent["schema"]["properties"]) == ["issues", "corrected_title", "corrected_summary"]
    assert sent["schema"]["required"] == ["issues", "corrected_title", "corrected_summary"]
    assert result["fixed_text"] == "**Diagnoses**: Lumbar strain."
    assert result["fixed_title"] == "A TITLE"
    assert result["issues"] == [{"type": "vitals", "detail": "height"}]
    assert result["ok"] is True


def test_the_reordered_schema_asks_for_the_same_fields(monkeypatch):
    """GUARD: only the order and the two names move; the issue types and nullability do not."""
    shared, ours = sv._RESPONSE_SCHEMA["properties"], sv._OUR_MODEL_SCHEMA["properties"]

    assert ours["issues"] == shared["issues"]
    assert ours["corrected_title"] == shared["fixed_title"]
    assert ours["corrected_summary"] == shared["fixed_text"]
    assert set(sv._OUR_MODEL_FIELDS.values()) == {"fixed_text", "fixed_title"}


def test_gemini_keeps_the_shared_schema(monkeypatch):
    """GUARD: Gemini orders fields alphabetically, which is the shared order; it is untouched."""
    _summarize_backend(monkeypatch, "gemini")
    sent = _capturing_provider(monkeypatch, {"fixed_text": "S.", "fixed_title": None, "issues": []})

    result = sv.verify_summary("m", "src", "S.")

    assert sent["schema"] is sv._RESPONSE_SCHEMA
    assert result["fixed_text"] == "S."


def test_the_switch_restores_the_shared_schema_on_our_model(monkeypatch):
    """GUARD: off, our model gets the shared schema, so a pod day can compare the two shapes."""
    _summarize_backend(monkeypatch, "vllm", issues_first=False)
    sent = _capturing_provider(monkeypatch, {"fixed_text": "S.", "fixed_title": None, "issues": []})

    result = sv.verify_summary("m", "src", "S.")

    assert sent["schema"] is sv._RESPONSE_SCHEMA
    assert result["fixed_text"] == "S."


def test_a_reply_in_the_old_names_still_reads_on_our_model(monkeypatch):
    """GUARD: the renames apply to the two new names only, so nothing else in a reply is dropped."""
    _summarize_backend(monkeypatch, "vllm")
    _capturing_provider(monkeypatch, {"fixed_text": "S.", "fixed_title": "T", "issues": []})

    result = sv.verify_summary("m", "src", "S. Extra.")

    assert result["fixed_text"] == "S."


# Our model's audit writes issue lists and details far past anything Gemini writes (measured
# 2026-10-19: details up to 22,204 characters against Gemini's 625, lists up to 80 issues against
# 41). The bounds live in two places: the grammar (switch, off by default) and what is stored.
def _issues_schema(schema):
    return schema["properties"]["issues"]


def test_the_bounded_schema_is_sent_only_when_switched_on(monkeypatch):
    """WHEN VLLM_AUDIT_BOUNDS is on and the audit runs on our model, THE SYSTEM SHALL send the reply
    schema with the issue count and detail length written into it; otherwise the plain one."""
    _summarize_backend(monkeypatch, "vllm")
    monkeypatch.setattr(get_settings(), "vllm_audit_bounds", True)
    bounded, renames = sv._reply_shape(get_settings())
    issues = _issues_schema(bounded)
    assert issues["maxItems"] == 30
    assert issues["items"]["properties"]["detail"]["maxLength"] == 600
    assert renames == sv._OUR_MODEL_FIELDS

    monkeypatch.setattr(get_settings(), "vllm_audit_bounds", False)
    plain, _ = sv._reply_shape(get_settings())
    assert "maxItems" not in _issues_schema(plain)


def test_gemini_never_gets_the_bounded_schema(monkeypatch):
    """Guard: the switch is read only on our model."""
    _summarize_backend(monkeypatch, "gemini")
    monkeypatch.setattr(get_settings(), "vllm_audit_bounds", True)
    schema, renames = sv._reply_shape(get_settings())
    assert schema is sv._RESPONSE_SCHEMA
    assert renames == {}


def test_building_the_bounded_schema_left_the_shared_one_alone():
    """Guard: the bounded copy is a DEEP copy - the shared schema Gemini gets has no bounds."""
    issues = _issues_schema(sv._RESPONSE_SCHEMA)
    assert "maxItems" not in issues
    assert "maxLength" not in issues["items"]["properties"]["detail"]


def test_a_long_detail_is_cut_at_a_word_and_marked():
    detail = "word " * 300
    [kept] = sv.readable_issues([{"type": "unsupported", "detail": detail}])
    assert kept["detail"].endswith(" ...")
    assert len(kept["detail"]) <= 600 + len(" ...")
    assert kept["detail"][:-4].endswith("word")
    assert kept["type"] == "unsupported"


def test_a_short_detail_and_a_short_list_are_stored_unchanged():
    """Guard: below both bounds nothing changes - which is every Gemini audit measured."""
    issues = [{"type": "date", "detail": "The date reads 03/11."}, {"type": "vitals", "detail": ""}]
    assert sv.readable_issues(issues) == issues


def test_a_long_list_keeps_its_first_thirty_and_says_so(caplog):
    issues = [{"type": "unsupported", "detail": f"claim {n}"} for n in range(80)]
    with caplog.at_level(logging.WARNING):
        kept = sv.readable_issues(issues)
    assert kept == issues[:30]
    assert "listed 80 issues" in caplog.text


def test_an_issue_that_is_not_an_object_passes_through():
    """Guard: the helper tidies, it does not validate - a malformed issue is kept as it came."""
    assert sv.readable_issues(["odd", {"type": "date"}]) == ["odd", {"type": "date"}]


# --- 2026-11-16: the audit can be shown the page images (`images=`) ---------------------------


def test_with_page_images_the_images_lead_and_the_message_says_what_they_show(monkeypatch):
    """WHEN the audit is given the row's page images THE SYSTEM SHALL send them before the text and
    open the message with the note that what the pages show is supported even where the OCR text
    lacks it."""
    from app.services.llm import ImagePart

    sent = _capturing_provider(monkeypatch, {"fixed_text": "Body.", "issues": []})
    page = ImagePart(data=b"jpeg", mime_type="image/jpeg")

    sv.verify_summary("m", "the source", "Body.", images=[page])

    parts = sent["parts"]
    assert parts[0] is page
    assert parts[-1].text.startswith(sv.PAGE_IMAGES_NOTE)
    assert "SOURCE:\nthe source" in parts[-1].text


def test_without_page_images_the_message_is_unchanged(monkeypatch):
    """Guard: no images, no note - one text part, as every audit sent before."""
    sent = _capturing_provider(monkeypatch, {"fixed_text": "Body.", "issues": []})

    sv.verify_summary("m", "the source", "Body.")

    assert len(sent["parts"]) == 1
    assert sent["parts"][0].text.startswith("SOURCE:\nthe source")
    assert sv.PAGE_IMAGES_NOTE not in sent["parts"][0].text


def test_the_system_prompt_is_the_same_with_and_without_page_images(monkeypatch):
    """Guard: the note rides in the user message, so the audit fingerprint (the system prompt) does
    not change with a second look."""
    from app.services.llm import ImagePart

    with_images = _capturing_provider(monkeypatch, {"fixed_text": "Body.", "issues": []})
    sv.verify_summary("m", "src", "Body.", images=[ImagePart(data=b"j", mime_type="image/jpeg")])
    without = _capturing_provider(monkeypatch, {"fixed_text": "Body.", "issues": []})
    sv.verify_summary("m", "src", "Body.")

    assert with_images["system"] == without["system"] == sv.audit_prompt()
