"""Summary faithfulness verify pass: a second LLM call that rewrites a summary to drop statements
unsupported by, or contradicting, its own OCR source, and reports what it changed (problem #3).

Distinct from services.verify_pass (that verifies SEGMENTATION boundaries). One temp-0 call per
summary. Fail-safe: on any model or parse failure it returns the summary UNCHANGED with no issues -
a broken check must never degrade a good summary.
"""

import copy
import json
import logging

from app.config import get_settings
from app.services.llm import TextPart, get_provider
from app.worker.failures import JobCancelled

logger = logging.getLogger(__name__)

# The house rules the audit enforces IN ADDITION to faithfulness. Kept here rather than imported
# from summarize_engine because that module imports this one; the generation-side wording lives in
# HARDENING_PREAMBLE - and, for rule 4, in _C_RANGE_OF_MOTION, which is where the pair actually
# drifted: the generator calls joint reference ranges the ONE permitted inference, while this rule
# listed only two sources, so the audit deleted directions the generator was required to add.
# Naming only HARDENING_PREAMBLE here is part of why that went unnoticed for so long.
#
# Rule 6's counterpart is `_document_date_block`, and it drifted the same way for the same reason -
# it was not named here either. Generation gives that block to `_CURRENT_VISIT_CATEGORIES` only,
# because a medico-legal evaluation is REQUIRED to carry the injury history, while `summarize_row`
# passed `document_date` to this module for EVERY category. Rule 6 self-switches on exactly that
# value, so the audit was enforcing on 3/5/9/12/13/100 the rule the generator was forbidden to state.
# The caller now applies the same gate; if that gate ever moves, it has to move in both places.
# The two must be edited together. They are deliberately phrased differently:
# generation says "do not write X", the audit says "find and remove X", which is what makes a second
# pass worth paying for at all.
#
# Why this exists: every one of these violations is FAITHFUL to the source, so the faithfulness audit
# was structurally forbidden from touching them ("do NOT re-style a faithful sentence"). A live
# 2026-07-30 export showed the generation-side rules for pain descriptors and capitalisation being
# ignored even though both had been deployed for a day. A rule the model skips at generation needs a
# second reader, not louder wording.
_HOUSE_RULES = (
    "HOUSE RULES (a violation here is a defect even though the SOURCE supports it):\n"
    "1. HEIGHT AND WEIGHT: remove the patient's height and weight. Those two ONLY - leave every "
    "other vital sign (blood pressure, pulse, respiration, temperature, oxygen saturation) exactly "
    "as the summary has it, and never remove a BMI the SOURCE states as a diagnosis.\n"
    "2. PAIN: keep frequency, the numeric rating, and the location. Remove quality words (sharp, "
    "dull, aching, stabbing, throbbing, burning, cramping, shooting). Severity (mild, moderate, "
    "severe, a rating) and timing (constant, intermittent, occasional) are different things and "
    "BOTH are kept: a summary saying one of each is not stating intensity twice, and one that "
    "names a timing word as the severity is reporting neither - repair it to what the SOURCE "
    "says. Never let intensity be "
    'stated twice ("moderate 6/10").\n'
    "3. CAPITALISATION: no word, sentence, line, or point in the SUMMARY body may be in capital "
    "letters, even where the SOURCE capitalises it. The repair is always RE-CASING, never deleting "
    "or rewording the text: a company or facility name in title case, an occupation in sentence "
    "case. Genuine acronyms stay: MRI, CT, EMG, NCS, ECG, QME, AME, "
    "PR-2, PR-4, RFA, ADL, TTD, WPI, MMI, HPI, PE, ROM, ICD, CPT. The TITLE is exempt - it is an "
    "all-capitals header by design. A bold point heading such as **Work Status**: is REQUIRED "
    "structure, NOT a stray capitalised header: where one is misnamed, mis-cased, or not a point "
    "this category asks for, RENAME or RE-CASE it and KEEP IT BOLDED. Deleting a heading, removing "
    "its bold, or folding its content into running prose is never a permitted repair.\n"
    "4. RANGE OF MOTION: a measurement must carry whether it is reduced, normal, or increased. Do "
    "not remove or alter the measured number; add the direction if it is missing, taking it from the "
    "SOURCE's own wording, from the normal value the SOURCE prints beside it, or - when the SOURCE "
    "gives neither - from the standard normal range for that joint and motion (the AMA Guides to "
    "the Evaluation of Permanent Impairment, Fifth Edition). A direction reached "
    "that last way is NOT unsupported and must be KEPT: reference ranges are textbook values rather "
    "than a claim about this patient, and the generation rule requires that comparison. A direction "
    "that CONTRADICTS the measurement is the defect in the other direction: where the summary calls "
    "a measurement reduced and it is not below the normal value, strike the word and leave the "
    "measurement as it is.\n"
    "5. DUPLICATION: remove a sentence the summary states twice. This does NOT apply to a "
    "diagnostic study's Findings and Impression (or Conclusion): where the summary reports both, "
    "KEEP BOTH even when the impression restates the findings - the reviewers require both for "
    "every study that states both, so never drop the Findings.\n"
    "6. PREVIOUS VISITS: content the SOURCE attributes to an EARLIER date than this document's own "
    "date is a recap of a prior encounter and does not belong in this summary. What may stay, each "
    "stated once, is everything that is not another encounter's own findings: the mechanism of "
    "injury and the injury history; the patient's prior medical history and prior injuries; a past "
    "surgery with its date; and the result of a diagnostic study, laboratory test or nerve study "
    "the document reports or reviews, with its date. Those are this document's own content - the "
    "reviewers require them - and removing one is a defect. This rule applies ONLY when a document "
    "date is given below.\n"
)

# The bullet on garbled names, 2026-10-07. This call is text-only while the title call reads the
# first and last page images, so a name in a logo can be right in the title and broken letters in
# the SOURCE. The reviewers reported exactly that: the title named an institute correctly and this
# audit replaced it with letters from its logo. The rule is deliberately NARROW - it forbids writing
# non-words, it does not say "keep the title's spelling". Measured read-only on the live box the
# same day, where the audit re-spelled a title's facility and a reviewer later retyped it, they
# kept the audit's spelling about as often as the original's (9 to 7, and 5 to 2 for looser
# re-spellings); for authors 8 to 4. So the audit's re-spellings fix the title as often as they
# break it, and only the garbled ones are worth forbidding.
#
# The form-choices bullet (`_FORM_CHOICES_BULLET`, below), 2026-11-06, is the counterpart of
# `summarize_engine._C_MARKED_CHOICES` and is sent only with it, under SUMMARY_FORM_MARKS. The OCR
# text of a checkbox form lists every printed option and loses the marks, so this call can see
# neither which were ticked nor that the summary left the unticked ones out on purpose. Read
# against that text, a summary of the two ticked procedures looks incomplete beside five printed
# ones - the same trap as a one-visit summary beside a page of seven studies (`visit_date` below).
# So the audit is told to keep its hands off a form's choices both ways: adding one would report an
# unticked option, and deleting one as unsupported would drop a ticked one it cannot see.
VERIFY_PROMPT = (
    "You audit the TITLE and SUMMARY of a medical-record sub-document on two counts: faithfulness "
    "to its SOURCE text, and compliance with the house rules below.\n"
    "- YOU FACT-CHECK AND CORRECT. You do not blindly remove or add. Where something is wrong, the "
    "repair is an edit IN PLACE. Deleting content is permitted in exactly two cases: the content is "
    "unsupported by or contradicts the SOURCE, or a house rule below explicitly directs its removal "
    "(rules 1, 2, 5 and 6). Rules 3 and 4 are CORRECTION-ONLY: fix what is wrong about the text and "
    "leave the text itself standing.\n"
    "- Find every statement in the SUMMARY that is NOT supported by the SOURCE, that CONTRADICTS "
    "the SOURCE, or that contradicts another statement in the summary.\n"
    "- Audit the TITLE the same way, and specifically check its dates, its left/right laterality, "
    "and that it invents no study, body part, author, or facility the SOURCE does not name. A "
    "title is the first thing a reader trusts, so a wrong side or a wrong date there is as "
    "damaging as one in the body.\n"
    "- The TITLE is BUILT to open with the author and their credentials, taken from the SOURCE's "
    "signature block, followed by the facility and the document type. A person's name there is "
    "REQUIRED structure, not an addition: before judging one invented, look for the signature block, "
    "which usually sits on the LAST page of the SOURCE rather than near the text you just read. "
    "Remove a name only when the SOURCE names no such person anywhere.\n"
    "- The title's author and facility were read from the page IMAGES; you see only the OCR text, "
    "which turns a name printed in a logo, a stamp, or under a signature into broken or "
    "run-together letters. Never put such letters into the title: a name you write there must read "
    "as a name or as real words. Where the SOURCE gives the name only as garbled letters, leave "
    "the title's name as it is.\n"
    "- When THIS SUMMARY'S VISIT is given below, the SOURCE records several separate visits or "
    "studies, each with a summary of its own, and this SUMMARY covers only the one of that date - "
    "and, when it names a study, only that study. Check it against that visit's or study's own "
    "entry in the SOURCE. What the SOURCE records under any other date, or for any other study, "
    "belongs to another summary: it is not missing from this one and it is not a previous visit "
    "to remove. Never add it here, and never replace this visit's content with it.\n"
    "- Then apply the HOUSE RULES. These are the one reason you may edit a sentence that is "
    "perfectly faithful.\n"
    "- Return a corrected summary and a corrected title that fix ONLY those problems: the "
    "faithfulness defects and the house-rule violations, nothing else. Do NOT add new information, "
    "do NOT re-style a sentence that breaks neither, and do NOT drop content that IS supported and "
    "breaks no house rule. Copy dates, percentages, measurements, ratings, and medication "
    "names/doses exactly. Keep the title in the capitalised header form it already uses.\n"
    "- If both are already faithful and compliant, return them unchanged with an empty issues "
    "list.\n"
    "- Each issue: `type` is one of 'unsupported', 'contradiction', 'date', 'laterality', 'vitals', "
    "'pain_descriptor', 'capitalization', 'range_of_motion', 'duplicate_finding', 'prior_visit'; "
    "`detail` is a short phrase naming the offending claim (no PHI beyond what the claim already "
    "states).\n\n" + _HOUSE_RULES
)

_FORM_CHOICES_BULLET = (
    "- On a FORM, the SOURCE prints every choice beside its box - every treatment, procedure, "
    "body part, or complaint on the page - whether or not it was marked, and the check marks "
    "themselves do not survive in the text. The SUMMARY was written from the page images, where "
    "the marks show. So leave the summary's choices as they are: never add a choice from such a "
    "list, and never remove one as unsupported only because the SOURCE cannot show its mark.\n"
)
_HOUSE_RULES_STEP = "- Then apply the HOUSE RULES."
# VERIFY_PROMPT with the form-choices bullet, sent only with SUMMARY_FORM_MARKS on (`audit_prompt`).
VERIFY_PROMPT_FORM_CHOICES = VERIFY_PROMPT.replace(
    _HOUSE_RULES_STEP, _FORM_CHOICES_BULLET + _HOUSE_RULES_STEP, 1
)


# The page-images note, 2026-11-16. Sent only with `images` (`verify_summary`), at the head of the
# USER message, so the system prompt - and with it the audit fingerprint - is the same on every
# call. The senior reviewer reported a Request for Authorization whose summary kept one diagnosis
# of four and none of the requested services. Read-only on the live box: the draft had all of it;
# the OCR text of the form had the table's printed headings but almost nothing typed inside its
# cells; the audit, reading only that text, called four statements unsupported and cut 200
# characters to 32. The summary was written from the page IMAGES, which show all of it.
# `summarize_engine` asks again with the pages attached only when an audit cuts most of a summary
# (`_audit_against_the_pages`).
PAGE_IMAGES_NOTE = (
    "PAGE IMAGES: the pages the SOURCE text was read from are attached above. The SOURCE text is "
    "OCR, and OCR loses text - the contents of table cells, handwriting, stamps and faint print. "
    "A statement you can read on the page images IS supported, even where the SOURCE text lacks "
    "it: never remove it as unsupported. A statement that neither the SOURCE text nor the page "
    "images show is still unsupported.\n\n"
)


def _audit_parts(prompt: str, images) -> list:
    """The audit's message: the text alone, or the page images followed by the text opened with
    `PAGE_IMAGES_NOTE`."""
    if not images:
        return [TextPart(prompt)]
    return [*images, TextPart(PAGE_IMAGES_NOTE + prompt)]


def audit_prompt() -> str:
    """The audit's system prompt: `VERIFY_PROMPT`, or with SUMMARY_FORM_MARKS on the same prompt
    with the form-choices bullet. One function, so the call and the audit fingerprint
    (`summarize_engine`) can never name different prompts."""
    if get_settings().summary_form_marks:
        return VERIFY_PROMPT_FORM_CHOICES
    return VERIFY_PROMPT


# Ordinary JSON Schema, lowercase types. Each provider translates to its own dialect
# (services/llm/gemini.py uppercases these for google-genai; OpenAI strict mode takes them as-is),
# so the schema is not written in one vendor's spelling with the other treated as a special case.
#
# `fixed_title` is a nullable union rather than merely absent from `required`: OpenAI strict mode
# requires EVERY property to be required and expresses optionality as a null union. Gemini has no
# nullable union, so its translator collapses this back to a plain string that is simply not
# required - which is exactly the behaviour this schema had before.
_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "fixed_text": {"type": "string"},
        "fixed_title": {"type": ["string", "null"]},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {
                        "type": "string",
                        # date + laterality added with title auditing: a wrong date or a
                        # left/right flip is neither "unsupported" nor a self-contradiction, so
                        # the old pair could not name what was actually wrong. The six house-rule
                        # types are named separately so the stored issues say WHICH rule fired -
                        # that is the only way to measure whether a rule is working.
                        "enum": [
                            "unsupported",
                            "contradiction",
                            "date",
                            "laterality",
                            "vitals",
                            "pain_descriptor",
                            "capitalization",
                            "range_of_motion",
                            "duplicate_finding",
                            "prior_visit",
                        ],
                    },
                    "detail": {"type": "string"},
                },
                "required": ["type", "detail"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["fixed_text", "fixed_title", "issues"],
    "additionalProperties": False,
}

# ON OUR MODEL ONLY (`Settings.vllm_audit_issues_first`): the same reply, asked for in an order and
# under names the model can follow. vLLM's xgrammar writes an object's properties in the order the
# schema lists them, so the shared schema made our model open with `fixed_text` - a name the prompt
# never explains - before it had listed a single issue or had anywhere to put the title. It wrote
# the title there instead on 176 of ~300 audits (#348). Issues first, then the title in its own
# field, then the summary under a name that says what it is. The keys are mapped back to
# `fixed_text` / `fixed_title` before anything reads them, so no caller sees a difference.
_OUR_MODEL_FIELDS = {"corrected_summary": "fixed_text", "corrected_title": "fixed_title"}
_OUR_MODEL_SCHEMA = {
    "type": "object",
    "properties": {
        "issues": _RESPONSE_SCHEMA["properties"]["issues"],
        "corrected_title": _RESPONSE_SCHEMA["properties"]["fixed_title"],
        "corrected_summary": _RESPONSE_SCHEMA["properties"]["fixed_text"],
    },
    "required": ["issues", "corrected_title", "corrected_summary"],
    "additionalProperties": False,
}

# ON OUR MODEL ONLY: how much of the audit's issue list is worth keeping. Measured 2026-10-19 on
# 1,400 completed audits on our model: issue details p95 269 characters, p99 1,415, max 22,204 - the
# model pastes whole passages into one issue - and lists of up to 80 issues, each rendered in full
# on the reviewer's Summaries card. Gemini on 9,709 audits of the live box: details p99 100, max
# 625; lists max 41. Both numbers sit above nearly all Gemini writes, so they bite on our runaways.
_OUR_MODEL_MAX_ISSUES = 30
_OUR_MODEL_MAX_DETAIL = 600

# The same reply with those two numbers written into the grammar (`vllm_audit_bounds`), so a
# runaway list or detail is closed where the bound is reached instead of spending the token cap.
# xgrammar 0.2.8 enforces both and vLLM 0.28 passes them to it (checked on CPU, 2026-10-19). Built
# once, not per call: vLLM caches a compiled grammar by its schema, and a length-bounded string
# costs ~23 s to compile against Qwen's tokenizer.
_OUR_MODEL_BOUNDED_SCHEMA = copy.deepcopy(_OUR_MODEL_SCHEMA)
_OUR_MODEL_BOUNDED_SCHEMA["properties"]["issues"]["maxItems"] = _OUR_MODEL_MAX_ISSUES
_OUR_MODEL_BOUNDED_SCHEMA["properties"]["issues"]["items"]["properties"]["detail"]["maxLength"] = (
    _OUR_MODEL_MAX_DETAIL
)


def _reply_shape(settings):
    """``(schema, field renames)`` for this deployment's audit call. Gemini always gets the shared
    schema; the audit resolves its provider through the summarize stage, so that is the gate."""
    if settings.vllm_audit_issues_first and settings.backend_for("summarize") == "vllm":
        if settings.vllm_audit_bounds:
            return _OUR_MODEL_BOUNDED_SCHEMA, _OUR_MODEL_FIELDS
        return _OUR_MODEL_SCHEMA, _OUR_MODEL_FIELDS
    return _RESPONSE_SCHEMA, {}


def _readable_issue(issue):
    """One issue with its detail cut to `_OUR_MODEL_MAX_DETAIL` characters at a word; else as is."""
    detail = issue.get("detail") if isinstance(issue, dict) else None
    if not isinstance(detail, str) or len(detail) <= _OUR_MODEL_MAX_DETAIL:
        return issue
    cut = detail[:_OUR_MODEL_MAX_DETAIL]
    space = cut.rfind(" ")
    if space > _OUR_MODEL_MAX_DETAIL // 2:
        cut = cut[:space]
    return {**issue, "detail": f"{cut.rstrip()} ..."}


def readable_issues(issues):
    """The audit's issues as they are worth storing and showing: at most `_OUR_MODEL_MAX_ISSUES`,
    each detail cut to `_OUR_MODEL_MAX_DETAIL` characters at a word, marked with "...".

    For STORAGE only. The caller decides on the full list first - every guard reads the issue
    TYPES, and a type named only past the cap must still count. Applied on our model, where the
    lists and details measured above reach a reviewer's card; Gemini's never come near either bound.
    """
    kept = [_readable_issue(issue) for issue in issues[:_OUR_MODEL_MAX_ISSUES]]
    if len(issues) > _OUR_MODEL_MAX_ISSUES:
        # Counts only. WARNING because the rate is the measurement: a list this long is a runaway.
        logger.warning(
            "summary audit listed %s issues; storing the first %s",
            len(issues),
            _OUR_MODEL_MAX_ISSUES,
        )
    return kept


def _with_shared_names(data, renames):
    """The reply with our-model field names mapped back to the shared ones; anything else as is."""
    if not renames or not isinstance(data, dict):
        return data
    return {renames.get(key, key): value for key, value in data.items()}


def _usage_fields(response=None):
    """The two token counts, present on EVERY return path.

    ADDED 2026-09-10. The provider has always computed both (``LLMResponse`` carries them, see
    ``llm/base.py``) and this module dropped them on the floor, so nothing downstream could tell a
    reply that exhausted the token cap from any other unverified row without re-running it.

    They are on every path deliberately, including the failure paths. The caller that most needs
    these numbers is the one handling a FAILURE, and a shape that carries them only on success
    forces that caller to branch on key presence - which is how "absent" and "zero" get conflated.
    ``None`` here means the provider reported nothing, which is a different fact from 0.
    """
    return {
        "input_tokens": getattr(response, "input_tokens", None),
        "output_tokens": getattr(response, "output_tokens", None),
    }


def _unverified(summary_text, title, response=None, truncated=False):
    """The fail-safe shape: the originals, no issues, and ``ok`` False.

    ``ok`` False is the load-bearing part. The caller stores it as ``Summary.verified``, and before
    2026-08-14 that flag was set from the SETTING that requested the audit rather than from whether
    the audit actually ran - so a row whose check threw or truncated was stored asserting it had been
    verified. On a medical summary that is a false record, and an unrecoverable one: no later query
    can separate "audited, nothing to fix" from "audit failed, nobody looked".

    ``truncated`` splits that further, and it is the reason this signature grew. ``ok`` False folds
    together three different events - nothing to audit, the reply hit the cap, and something raised -
    and the benchmark measured the second one at 46 percent of a record's wall clock without being
    able to name it. ``truncated`` True says which, and ``output_tokens`` beside it says whether the
    cap was genuinely exhausted or the message is wrong about why.

    ADDITIVE ONLY. ``summarize_engine`` hard-indexes ``issues`` and ``fixed_text`` and reads ``ok``;
    every one of those keys keeps its name, type and meaning.
    """
    return {
        "fixed_text": summary_text,
        "fixed_title": title,
        "issues": [],
        "ok": False,
        "truncated": bool(truncated),
        **_usage_fields(response),
    }


def _verified_reply(data, summary_text, title, response):
    """The audit's parsed answer, as the caller's dict.

    Split out of `verify_summary` when adding the JobCancelled handler took that function over
    the cognitive-complexity limit. Worth splitting on its own terms rather than only to please
    the gate: turning the model's reply into the caller's shape is a different job from running
    the audit, and it is the half with all the fallbacks in it.
    """
    fixed = (data.get("fixed_text") or "").strip()
    if not fixed:
        # A blank fixed_text means the model gave nothing usable - keep the original. ok stays
        # True: the audit ran and answered, so the summary HAS been checked; that is a different
        # event from the audit failing, and conflating the two is what kept this invisible.
        return {
            "fixed_text": summary_text,
            "fixed_title": title,
            "issues": [],
            "ok": True,
            "truncated": False,
            **_usage_fields(response),
        }
    return {
        "fixed_text": fixed,
        # A blank fixed_title falls back to the original: the schema does not require the
        # field, and a title is never replaced by nothing.
        "fixed_title": (data.get("fixed_title") or "").strip() or title,
        "issues": data.get("issues") or [],
        "ok": True,
        "truncated": False,
        **_usage_fields(response),
    }


def _visit_block(visit_date, visit_study) -> str:
    """The one visit of the SOURCE this summary covers, as the audit's message states it, or ``""``
    for a summary that is not one visit of several. ``"-"`` is an undated visit; ``visit_study`` is
    said beside the date, for one study of a page that reports several."""
    visit = str(visit_date or "").strip()
    if not visit:
        return ""
    when = "undated" if visit == "-" else visit
    study = str(visit_study or "").strip()
    label = f"{when}, {study}" if study else when
    return f"THIS SUMMARY'S VISIT:\n{label}\n\n"


def verify_summary(
    model,
    source_text,
    summary_text,
    title=None,
    document_date=None,
    max_output_tokens=None,
    visit_date=None,
    images=None,
    visit_study=None,
):
    """Audit ``summary_text`` and (when given) ``title`` against ``source_text`` and the house rules.

    Returns ``{"fixed_text": str, "fixed_title": str, "issues": list[dict], "ok": bool}``.
    ``issues`` is non-empty only when the model found something to fix. ``ok`` says whether the audit
    COMPLETED - it is True whenever the reply parsed, including when the model had nothing to change,
    and False when there was nothing to audit, the reply hit the token cap, or anything raised. On
    empty input or ANY failure, returns the originals with no issues (fail-safe).

    Title and body share ONE call: the model can then compare them against each other (a title
    naming a study the body never mentions is exactly the kind of drift worth catching), and a
    summary costs one verification call rather than two.

    ``document_date`` is this sub-document's own date. It is what makes house rule 6 checkable: a
    complaint or finding the source attributes to an earlier date is a recap of a visit that has its
    own document elsewhere in the record. Omit it and the rule is skipped rather than guessed at.

    ``visit_date`` is given only for ONE VISIT of a page that records several (a split row, see
    `summarize_engine.split_visits`): the SOURCE is the whole page, while this summary is one of its
    visits. Without it the audit read a one-line X-ray summary beside a page of seven studies as
    incomplete and rewrote it into the page's longest study - on the live box six visits of one page
    shipped the same MRI under six dates (a reviewer's report, 2026-10-30). ``"-"`` is an undated
    visit of such a page.

    ``visit_study`` goes with it for ONE STUDY of a page that reports several (`summarize_engine
    .split_studies`): two studies of one date are told apart by the study, not the date.

    ``images`` are the row's page images (`ImagePart`s). Given, they go before the text and the
    message opens with `PAGE_IMAGES_NOTE`: what the pages show counts as supported even where the
    OCR text lost it. The system prompt is the same either way.
    """
    if not (summary_text or "").strip():
        return _unverified(summary_text, title)
    prompt = f"SOURCE:\n{source_text}\n\n"
    date = str(document_date or "").strip()
    if date and date != "-":
        prompt += f"THIS DOCUMENT'S DATE:\n{date}\n\n"
    prompt += _visit_block(visit_date, visit_study)
    if title:
        prompt += f"TITLE:\n{title}\n\n"
    prompt += f"SUMMARY:\n{summary_text}"
    # Resolved ONCE, because two things need the same number: the call below, and the warning that
    # reports a cap being hit. Those read different values until now - the warning named the SETTING
    # while the call used the override - so a caller that passed one and then truncated was told it
    # had hit a cap that was never in force. The benchmark harness passes an override on every
    # audit, so that line was wrong in exactly the place audit truncation was being diagnosed.
    #
    # Three tiers, narrowest first: an explicit argument (a caller that knows its own distribution,
    # which is what #285 added), then `audit_max_output_tokens` (an operator deciding it for the
    # deployment), then the body's budget (what the audit has always shared). The setting is read
    # HERE rather than passed by the one production caller on purpose: `summarize_row` stubs are the
    # single most monkeypatched seam in the suite, so widening its call widened thirty test doubles
    # that had pinned the old signature - churn that buys nothing, since this function is the only
    # place the number is used.
    settings = get_settings()
    effective_cap = (
        max_output_tokens or settings.audit_max_output_tokens or settings.summary_max_output_tokens
    )
    schema, renames = _reply_shape(settings)
    try:
        response = get_provider().generate_structured(
            model=model,
            system=audit_prompt(),
            parts=_audit_parts(prompt, images),
            schema=schema,
            temperature=0.0,
            # The audit runs inside the summarize stage and has always shared its thinking budget;
            # naming the stage keeps that true rather than leaving it to the seam's default.
            stage="summarize",
            # The reply must hold a corrected copy of the whole summary AND (on a thinking model)
            # the reasoning tokens, which are billed against this same budget. At 4096 a long
            # category-1 or diagnostic summary came back as truncated JSON, which the parse then
            # discarded - silently keeping the unverified original. Track the summary budget, since
            # the output is at minimum as long as the input.
            #
            # OVERRIDABLE SINCE 2026-09-10, because tracking the summary budget is right in
            # principle and far too generous in practice. Measured over 139 successful audits on the
            # 20-record benchmark: replies were 56 to 7,728 characters, median 456 - roughly 171
            # output tokens at the median and ~2,898 at the largest. The caller had been passing
            # 32,768, so the audit carried ELEVEN TIMES the budget its biggest real answer has ever
            # needed, and a runaway therefore got to spend ~168s at ~195 tok/s before anything
            # stopped it. That was 93 percent of the stage's model-time producing nothing.
            #
            # The cap does not prevent a runaway; it bounds what one costs. Callers that know their
            # own distribution should pass it. Passing nothing AND leaving `audit_max_output_tokens`
            # unset keeps the historical behaviour exactly, so nothing that does not opt in can
            # change - the resolution is above, and this sentence said "None" alone until that grew
            # a second tier.
            max_output_tokens=effective_cap,
        )
        if response.truncated:
            # Checked BEFORE the parse, because parsing a cut-off reply reports the symptom and hides
            # the cause: "Unterminated string starting at: line 2 column 17" is a reply that died just
            # after the opening quote of fixed_text, not malformed JSON. Thinking tokens are billed
            # against this same budget (see max_output_tokens above), so a long reasoning pass on a
            # hard row leaves nothing for the answer. The provider already computes this flag from the
            # MAX_TOKENS finish reason - it was simply never consulted here.
            logger.warning(
                "summary verify reply hit the %s-token cap after %s output token(s); "
                "keeping original (unverified)",
                effective_cap,
                response.output_tokens,
            )
            # The response is passed on now. Without it this branch asserted the cap was hit and
            # carried no evidence of it, so a caller could neither confirm nor contradict the
            # message - which is the position the benchmark was in when the audit turned out to be
            # 46 percent of a record's wall clock.
            return _unverified(summary_text, title, response, truncated=True)
        data = _with_shared_names(json.loads((response.text or "").strip()), renames)
        return _verified_reply(data, summary_text, title, response)
    except JobCancelled:
        # NOT a model failure - the reviewer pressed Stop. The PROVIDER raises this from its
        # own cancellable sleep (llm/openai.py, llm/vllm.py) just as genai_retry does from its
        # backoff, and JobCancelled subclasses Exception, so the broad catch below swallowed
        # it: the audit was recorded as having failed and the unverified summary was kept, on
        # a call the reviewer had already stopped.
        #
        # This site was MISSED by the first pass of the audit that found the other four,
        # because that pass followed `generate_with_retry` and this call goes through the
        # provider abstraction instead. Three places raise the signal, not one.
        raise
    except Exception as exc:
        logger.warning("summary verify failed; keeping original: %s", exc)
        return _unverified(summary_text, title)
