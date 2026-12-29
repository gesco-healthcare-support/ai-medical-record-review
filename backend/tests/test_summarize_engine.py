"""Unit tests for summarize_row: the factuality-hardening preamble, the configured temperature,
and the faithfulness verify pass wiring.

Pure (no DB, no Vertex): _generate, the OCR call, and verify_summary are monkeypatched, so the
tests assert what summarize_row FEEDS the model and how it threads the verify result.
"""

import json
import logging
import re

import pytest

from app.config import get_settings
from app.errors import EmptyExtractionError, is_daily_quota, is_rate_limited
from app.services import summarize_engine as se
from app.services.llm import gemini as gm

_NO_ISSUES = {"fixed_text": "", "issues": [], "ok": True}  # the audit RAN and found nothing


def _clean(pages, errored=(), blank=()):
    """A report from ``ocr.extract_pages_with_report``: ``{"pages", "errored", "blank"}``.

    summarize_row reads ``errored`` only, but the stubs return the whole shape so one cannot keep
    passing after the real contract changes underneath it. Defaults to "every page read fine", which
    is what every test but the unreadable-page ones below wants.
    """
    listed = sorted({int(p) for p in pages})
    return {
        "pages": len(listed),
        "errored": [p for p in listed if p in set(errored)],
        "blank": [p for p in listed if p in set(blank)],
    }


def _row(**over):
    row = {
        "start": 1,
        "end": 2,
        "category": "1",
        "date": "2026-01-01",
        "injury_date": "-",
        "flag": "",
    }
    row.update(over)
    return row


def _fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
    """_generate's contract: (text, truncated). Nothing here hits the token cap."""
    text = "Progress Note - Dr Smith" if system_msg == se.TITLE_PROMPT else "Summary body"
    return text, False


def test_summary_call_uses_hardening_preamble_and_configured_temperature(monkeypatch):
    calls = []

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        calls.append(
            {
                "system_msg": system_msg,
                "temperature": temperature,
                "max_output_tokens": max_output_tokens,
            }
        )
        return _fake_generate(model, system_msg, user_text, temperature)

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(), prompt="CATEGORY PROMPT")

    summary_call = next(c for c in calls if c["system_msg"] != se.TITLE_PROMPT)
    title_call = next(c for c in calls if c["system_msg"] == se.TITLE_PROMPT)
    # The rules come first; a category-1 row then gets its document-date block appended (see the
    # current-visit tests below), so this is a prefix assertion rather than an equality one.
    assert summary_call["system_msg"].startswith(se.build_preamble("1") + "CATEGORY PROMPT")
    assert summary_call["temperature"] == get_settings().summary_temperature
    assert title_call["temperature"] == 0.0  # title is pure extraction, always deterministic
    assert "Summary body" in out["summaryText"]
    assert out["sourceText"] == "raw OCR text"


def test_empty_ocr_fails_fast(monkeypatch):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("   ", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", lambda *a, **k: ("unused", False))
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    row = _row()
    with pytest.raises(EmptyExtractionError):
        se.summarize_row("/x.pdf", row, prompt="CATEGORY PROMPT")


def test_verify_populates_verified_fields_when_issues_found(monkeypatch):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, user_text, temperature, max_output_tokens=None: (
            ("Title - Dr", False)
            if system_msg == se.TITLE_PROMPT
            else ("Summary body with a fabrication", False)
        ),
    )
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Summary body",
            "fixed_title": title,
            "issues": [{"type": "unsupported", "detail": "a fabrication"}],
            "ok": True,
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verified"] is True
    assert out["verifyIssues"] == [{"type": "unsupported", "detail": "a fabrication"}]
    assert "Summary body" in out["verifiedText"]
    assert "fabrication" not in out["verifiedText"]
    # The raw model output stays the un-fixed body (immutable training data).
    assert "fabrication" in out["summaryText"]
    # The title came back unchanged, so nothing is stored to override it.
    assert out["verifiedTitle"] is None


def test_a_failed_audit_is_not_recorded_as_verified(monkeypatch):
    """WHEN the audit does not complete, THE SYSTEM SHALL NOT mark the summary verified.

    `verified` used to be set from the SETTING that requested the pass, so a summary whose audit
    threw or came back truncated was still stored claiming a faithfulness check had run. On a
    medical summary that is a false record, and it is unrecoverable after the fact: no query can
    separate "audited, nothing to fix" from "audit crashed, nobody looked".
    """
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, user_text, temperature, max_output_tokens=None: (
            ("Title - Dr", False) if system_msg == se.TITLE_PROMPT else ("Summary body", False)
        ),
    )
    # The fail-safe shape verify_summary returns when the reply truncated or the parse threw: the
    # originals, no issues, and ok False.
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": summary,
            "fixed_title": title,
            "issues": [],
            "ok": False,
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verified"] is False
    assert out["verifiedText"] is None  # nothing was verified, so nothing overrides the raw body
    assert "Summary body" in out["summaryText"]  # the summary itself still ships


def test_verified_title_is_stored_decorated_when_the_pass_corrects_it(monkeypatch):
    # WHEN the verify pass corrects the title, THE SYSTEM SHALL store it with the same decorations
    # as the raw title, so it is a drop-in replacement in every view.
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Summary body",
            "fixed_title": "CORRECTED PROGRESS NOTE",
            "issues": [{"type": "laterality", "detail": "left/right"}],
        },
    )

    out = se.summarize_row("/x.pdf", _row(category="3", flag="x"), prompt="P", verify=True)

    assert (
        out["verifiedTitle"]
        == "[ManualCheck] CORRECTED PROGRESS NOTE [Diagnostic Study] (Pages 1-2)"
    )
    # The raw title keeps the model's own wording, in capitals.
    assert "PROGRESS NOTE" in out["summaryTitle"]


def _audit_correcting_title_to(fixed_title):
    return lambda model, source, summary, title=None, document_date=None: {
        "fixed_text": "Summary body",
        "fixed_title": fixed_title,
        "issues": [{"type": "unsupported", "detail": "d"}],
    }


def test_an_audited_title_in_title_case_is_stored_in_capitals(monkeypatch):
    """DEMONSTRATES the reviewer's report (2026-10-22): titles must always be capitals. On our model
    39 of 189 audit-corrected titles came back in Title Case; nothing upper-cased them."""
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se, "verify_summary", _audit_correcting_title_to("Valley Clinic. Office Visit")
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedTitle"] == "VALLEY CLINIC. OFFICE VISIT (Pages 1-2)"


def test_an_audited_title_that_only_changes_the_case_is_not_a_correction(monkeypatch):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se, "verify_summary", _audit_correcting_title_to("progress note - dr smith")
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedTitle"] is None


@pytest.mark.parametrize(
    ("generated", "fallback", "expected"),
    [
        (
            "Jane Doe, M.D. Valley Clinic. Office Visit",
            "-",
            "JANE DOE, M.D. VALLEY CLINIC. OFFICE VISIT",
        ),
        (
            "JANE DOE, L.Ac. VALLEY ACUPUNCTURE. TREATMENT NOTE",
            "-",
            "JANE DOE, L.AC. VALLEY ACUPUNCTURE. TREATMENT NOTE",
        ),
        # The row-title fallback is a segmentation title, written in title case.
        ("   ", "Progress Note", "PROGRESS NOTE"),
        ("X" * 620, "Follow Up Visit", "FOLLOW UP VISIT"),
    ],
)
def test_a_stored_title_is_always_in_capitals(generated, fallback, expected):
    assert se._usable_title(generated, fallback) == expected


def test_verified_title_stays_none_when_the_pass_finds_nothing(monkeypatch):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "",
            "fixed_title": "SOMETHING ELSE",
            "issues": [],
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)
    assert out["verifiedTitle"] is None
    assert out["verifiedText"] is None


def test_the_title_is_handed_to_the_verify_pass(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)

    def fake_verify(model, source, summary, title=None, document_date=None):
        seen["title"] = title
        return {"fixed_text": summary, "fixed_title": title, "issues": []}

    monkeypatch.setattr(se, "verify_summary", fake_verify)
    se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)
    # The BARE model title, without the page suffix or tags - those are added after verification -
    # in capitals, its spaced dash read (`without_dashes`).
    assert seen["title"] == "PROGRESS NOTE, DR SMITH"


def test_the_doi_call_runs_on_the_flash_model_not_the_summary_model(monkeypatch):
    # summary_model (2.5-pro) quota is the binding constraint - a measured evening saw 181 rejected
    # calls, enough to pause a summarize job. Reading a date off a page is extraction, so it must run
    # on genai_model. Passing summarize_row's own model here is the regression.
    seen = {}
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    # WHEN a row is summarized, THE SYSTEM SHALL make NO injury-date call. The read moved to the end
    # of segmentation, where it happens once per sub-document and its result is stored on the row.
    # This test used to assert the call went to flash rather than 2.5-pro; the call is gone entirely,
    # which settles that concern more thoroughly than routing it did.
    seen["model"] = "sentinel-never-overwritten"
    se.summarize_row("/x.pdf", _row(), prompt="P", model="gemini-2.5-pro")
    assert seen["model"] == "sentinel-never-overwritten"
    assert not hasattr(se, "extract_injury_date")


def test_stored_ocr_is_reused_instead_of_extracting_twice(monkeypatch):
    # WHEN the row already carries the duplicate check's OCR of these pages, THE SYSTEM SHALL reuse it
    # and NOT run OCR again - on a 1500-page record that second pass is ~45 wasted minutes.
    calls = []
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (
            calls.append(pages) or "FRESH OCR",
            _clean(pages),
        ),
    )
    seen = {}

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if system_msg != se.TITLE_PROMPT:
            seen["body"] = user_text
        return _fake_generate(model, system_msg, user_text, temperature)

    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    se.summarize_row("/x.pdf", _row(source_text="STORED OCR TEXT"), prompt="P")
    assert calls == []  # no OCR
    assert seen["body"] == "STORED OCR TEXT"


@pytest.mark.parametrize("stored", [None, "", "   "])
def test_blank_stored_ocr_falls_back_to_extracting(monkeypatch, stored):
    # A row whose OCR failed carries "" (dedup's sentinel). That must NOT be reused as "no text" -
    # it gets another attempt, otherwise one bad page condemns the row forever.
    calls = []
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (
            calls.append(pages) or "FRESH OCR",
            _clean(pages),
        ),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    out = se.summarize_row("/x.pdf", _row(source_text=stored), prompt="P")
    assert calls == [[1, 2]]
    assert out["sourceText"] == "FRESH OCR"


def test_a_deposition_re_extracts_with_page_markers(monkeypatch):
    # E-01: a deposition is summarised one line per transcript page, so its input needs page
    # boundaries. They cannot be retrofitted onto text that was concatenated without them, so a
    # category-9 row IGNORES the stored dedup OCR and re-extracts with markers.
    calls = []

    def fake_extract(path, pages, mark_pages=False, **_kw):
        calls.append({"pages": pages, "mark_pages": mark_pages})
        return "Page 1:\nbody\n", _clean(pages)

    monkeypatch.setattr(se, "extract_pages_with_report", fake_extract)
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    se.summarize_row("/x.pdf", _row(category="9", source_text="STORED UNMARKED OCR"), prompt="P")

    assert len(calls) == 1  # the stored text was deliberately not reused
    assert calls[0]["mark_pages"] is True


@pytest.mark.parametrize("category", ["1", "3", "5", "13", "100"])
def test_other_categories_reuse_stored_ocr_and_never_get_markers(monkeypatch, category):
    # Markers are deposition-only: elsewhere they would put page numbers into ordinary summaries and
    # throw away the OCR saving from PR #56.
    calls = []

    def fake_extract(path, pages, mark_pages=False, **_kw):
        calls.append(mark_pages)
        return "FRESH", _clean(pages)

    monkeypatch.setattr(se, "extract_pages_with_report", fake_extract)
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(category=category, source_text="STORED OCR"), prompt="P")
    assert calls == []  # reused, no OCR at all
    assert out["sourceText"] == "STORED OCR"


def test_a_deposition_without_stored_text_still_gets_markers(monkeypatch):
    calls = []

    def fake_extract(path, pages, mark_pages=False, **_kw):
        calls.append(mark_pages)
        return "Page 1:\nbody\n", _clean(pages)

    monkeypatch.setattr(se, "extract_pages_with_report", fake_extract)
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    se.summarize_row("/x.pdf", _row(category="9"), prompt="P")
    assert calls == [True]


def test_doi_prefix_comes_from_the_row(monkeypatch):
    # WHEN the row carries an injury date, THE SYSTEM SHALL prefix the summary with it. The row is the
    # single source of truth: segmentation read it once, per sub-document, in isolation.
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    out = se.summarize_row("/x.pdf", _row(injury_date="09/25/23"), prompt="P")
    assert out["summaryText"].startswith("**DOI**: 09/25/23.")


def test_doi_prefix_carries_a_cumulative_trauma_period(monkeypatch):
    # WHEN the document states a cumulative-trauma period, THE SYSTEM SHALL carry the whole period
    # as one value rather than splitting it into two injury dates.
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    out = se.summarize_row("/x.pdf", _row(injury_date="CT 01/02/20-03/04/21"), prompt="P")
    assert out["summaryText"].startswith("**DOI**: CT 01/02/20-03/04/21.")


def test_doi_prefix_omitted_when_the_row_states_none(monkeypatch):
    # WHEN the row's injury date is the "-" sentinel, THE SYSTEM SHALL omit the prefix. "-" means this
    # document states no injury date, which is a fact worth honouring rather than a missing value.
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    out = se.summarize_row("/x.pdf", _row(injury_date="-"), prompt="P")
    assert "**DOI**" not in out["summaryText"]


# The DOI prefix's separator. Both bodies were built as f"{doi_final} {body}" with an unconditional
# literal space, so a row whose document states no injury date - where the prefix is "" - stored a body
# beginning with a space. Nothing downstream strips it, and the Word renderer writes the title, then
# ". ", then the body unmodified, so those entries shipped with TWO spaces after the title while their
# DOI-carrying and reviewer-edited neighbours shipped with one. The linked PDF showed one either way,
# because HTML collapses whitespace - so the .docx and the .pdf of one record disagreed.
#
# The test above asserts only that "**DOI**" is absent, which is why nothing pinned this.
def _stub_extract(path, pages, mark_pages=False, **_kw):
    """`ocr.extract_pages_with_report` stand-in: fixed text and a clean per-page report."""
    return "OCR text", _clean(pages)


def _stub_a_clean_summarize(monkeypatch, audit=None):
    """OCR + generation stubbed; ``audit`` replaces the verify result when a rewrite is wanted."""
    monkeypatch.setattr(se, "extract_pages_with_report", _stub_extract)
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", audit or (lambda *a, **k: _NO_ISSUES))


@pytest.mark.parametrize("injury", ["-", ""])
def test_a_row_with_no_injury_date_does_not_start_its_body_with_a_space(monkeypatch, injury):
    _stub_a_clean_summarize(monkeypatch)
    body = se.summarize_row("/x.pdf", _row(injury_date=injury), prompt="P")["summaryText"]
    assert "**DOI**" not in body
    assert body == body.lstrip(), f"body starts with whitespace: {body[:24]!r}"


def test_a_row_with_an_injury_date_keeps_exactly_one_space_after_the_prefix(monkeypatch):
    """The separator moved onto the prefix, so the DOI case must be unchanged - one space, not zero."""
    _stub_a_clean_summarize(monkeypatch)
    body = se.summarize_row("/x.pdf", _row(injury_date="09/25/23"), prompt="P")["summaryText"]
    assert body.startswith("**DOI**: 09/25/23. ")
    assert not body.startswith("**DOI**: 09/25/23.  "), "two spaces after the prefix"


def test_an_audited_body_also_starts_with_content(monkeypatch):
    """`verified_text` is built the same way and is what `effective_text()` PREFERS, so the audited
    body carried the leading space too - and that is the one the export actually delivers.

    An issue is required for the rewrite to be kept at all: with none, the raw body stands and
    verifiedText is None.
    """
    _stub_a_clean_summarize(
        monkeypatch,
        audit=lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Audited body text.",
            "fixed_title": title,
            "issues": [{"type": "unsupported", "detail": "a fabrication"}],
            "ok": True,
        },
    )
    verified = se.summarize_row("/x.pdf", _row(injury_date="-"), prompt="P", verify=True)[
        "verifiedText"
    ]
    assert verified is not None, "the audit returned a rewrite, so verifiedText must be set"
    assert verified == verified.lstrip(), f"audited body starts with whitespace: {verified[:24]!r}"


def test_a_reviewers_corrected_injury_date_reaches_the_summary(monkeypatch):
    """WHEN a reviewer has corrected a row's injury date, THE SYSTEM SHALL use the corrected value.

    This is the defect the single-source change exists to fix. Summarize used to run its own isolated
    read whose result WON over the row, so a manual correction was silently discarded - which is why
    "zero reviewer DOI corrections across 2,247 rows" looked like agreement rather than the absence of
    any feedback loop. The row now decides, unconditionally.
    """
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    out = se.summarize_row("/x.pdf", _row(injury_date="05/07/2018"), prompt="P")
    assert out["summaryText"].startswith("**DOI**: 05/07/2018.")


def test_verify_skipped_when_disabled(monkeypatch):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, user_text, temperature, max_output_tokens=None: (
            ("Title - Dr", False) if system_msg == se.TITLE_PROMPT else ("Body text", False)
        ),
    )
    called = []

    def _spy(*a, **k):
        called.append(1)
        return _NO_ISSUES

    monkeypatch.setattr(se, "verify_summary", _spy)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=False)

    assert called == []  # verify must not run when explicitly disabled (bundle export path)
    assert out["verified"] is False
    assert out["verifiedText"] is None
    assert out["verifyIssues"] is None


def test_configured_token_budget_reaches_the_model_and_max_tokens_is_reported(monkeypatch):
    # WHERE SUMMARY_MAX_OUTPUT_TOKENS is set, THE SYSTEM SHALL pass that budget to the model; WHEN
    # the model reports a MAX_TOKENS finish, _generate SHALL report the reply as truncated.
    from types import SimpleNamespace

    from google.genai import types

    captured = {}

    def fake_retry(client, *, model, contents, config, **_kw):
        captured["config"] = config
        return SimpleNamespace(
            text="HALF A SUMMARY",
            candidates=[SimpleNamespace(finish_reason=types.FinishReason.MAX_TOKENS)],
        )

    monkeypatch.setattr(gm, "get_genai_client", lambda: object())
    monkeypatch.setattr(gm, "generate_with_retry", fake_retry)

    text, truncated = se._generate("m", "sys", "user text", 0.0, max_output_tokens=4321)

    assert captured["config"].max_output_tokens == 4321
    assert text == "HALF A SUMMARY"
    assert truncated is True


def test_normal_finish_is_not_reported_as_truncated(monkeypatch):
    # WHEN the model finishes normally, THE SYSTEM SHALL NOT report truncation.
    from types import SimpleNamespace

    from google.genai import types

    monkeypatch.setattr(gm, "get_genai_client", lambda: object())
    monkeypatch.setattr(
        gm,
        "generate_with_retry",
        lambda client, **kw: SimpleNamespace(
            text=" BODY ", candidates=[SimpleNamespace(finish_reason=types.FinishReason.STOP)]
        ),
    )
    assert se._generate("m", "sys", "user text", 0.0) == ("BODY", False)


def test_truncated_summary_is_flagged_for_manual_check(monkeypatch):
    # WHEN the body hit the token cap, THE SYSTEM SHALL flag the summary and SHALL NOT alter its
    # text (a cut-off summary must be visible to the reviewer, not stored as if it were finished).
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, user_text, temperature, max_output_tokens=None: (
            ("Title - Dr", False)
            if system_msg == se.TITLE_PROMPT
            else ("Summary body cut off mid-sen", True)
        ),
    )
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert out["truncated"] is True
    assert out["manualCheck"] == ""  # the row's own review flag is untouched
    assert out["summaryText"].endswith("Summary body cut off mid-sen")
    assert "Truncated" not in out["summaryTitle"]


def _system_messages(monkeypatch, row, **kw):
    """Run summarize_row against stubs and return every system message it sent."""
    seen = []

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        seen.append(system_msg)
        return _fake_generate(model, system_msg, user_text, temperature)

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    se.summarize_row("/x.pdf", row, prompt="CATEGORY PROMPT", **kw)
    return [msg for msg in seen if msg != se.TITLE_PROMPT]


_STUDIES = [
    {"title": "MRI OF THE LUMBAR SPINE", "date": "03/12/24"},
    {"title": "X-RAY OF THE LEFT WRIST", "date": "-"},
]


@pytest.mark.parametrize("category", ["12", "13"])
def test_standalone_studies_reach_the_system_message_for_a_review_category(monkeypatch, category):
    # E-08: WHEN a category-12 or 13 row is summarized in a record that has standalone diagnostic
    # studies, THE SYSTEM SHALL name those studies in the system message, so the embedded records
    # review does not restate a study summarized in its own right elsewhere.
    (system_msg,) = _system_messages(
        monkeypatch, _row(category=category), standalone_studies=_STUDIES
    )

    assert system_msg.startswith(se.build_preamble(category) + "CATEGORY PROMPT")  # rules first
    assert "MRI OF THE LUMBAR SPINE (03/12/24)" in system_msg
    assert "X-RAY OF THE LEFT WRIST" in system_msg
    assert "X-RAY OF THE LEFT WRIST (-)" not in system_msg  # a missing date is omitted, not printed


@pytest.mark.parametrize("category", ["1", "3", "5", "9", "100"])
def test_other_categories_never_receive_the_study_list(monkeypatch, category):
    # Only categories 12 and 13 have a rule that reads the list. Sending it to category 1 - the
    # highest-volume one - would spend tokens on context nothing acts on.
    (system_msg,) = _system_messages(
        monkeypatch, _row(category=category), standalone_studies=_STUDIES
    )
    # Asserted on the study block alone, not on the whole message: categories 1 and 2 legitimately
    # carry a document-date block of their own (see the current-visit tests).
    assert "APPEAR AS THEIR OWN DOCUMENT" not in system_msg
    assert "MRI OF THE LUMBAR SPINE" not in system_msg


@pytest.mark.parametrize("studies", [None, [], [{"title": "-", "date": "-"}], [{"title": ""}]])
def test_nothing_listable_leaves_the_system_message_unchanged(monkeypatch, studies):
    # A record with no standalone studies, or rows whose titles never got extracted, must send the
    # prompt exactly as before - not an empty heading the model has to interpret.
    (system_msg,) = _system_messages(monkeypatch, _row(category="12"), standalone_studies=studies)
    assert system_msg == se.build_preamble("12") + "CATEGORY PROMPT"


@pytest.mark.parametrize("category", ["1", "2"])
def test_a_treating_report_is_told_which_encounter_it_is(monkeypatch, category):
    # WHEN a category-1 or 2 row is summarized, THE SYSTEM SHALL name the document's own date in the
    # system message, so a recap of an earlier visit can be identified by date rather than guessed
    # at. That earlier visit has its own sub-document here and is summarized in its own right.
    (system_msg,) = _system_messages(monkeypatch, _row(category=category, date="03/09/2023"))

    assert system_msg.startswith(se.build_preamble(category) + "CATEGORY PROMPT")
    assert "THIS DOCUMENT IS DATED 03/09/2023" in system_msg
    assert "has its own document in this record" in system_msg


def _audit_document_date(monkeypatch, row):
    """The `document_date` the AUDIT call receives for ``row`` (None when it is withheld)."""
    seen = {}

    def fake_verify(model, source, summary, title=None, document_date=None):
        seen["document_date"] = document_date
        return _NO_ISSUES

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", fake_verify)
    se.summarize_row("/x.pdf", row, prompt="P", verify=True)
    return seen["document_date"]


@pytest.mark.parametrize("category", ["3", "5", "9", "12", "13", "100"])
def test_the_audit_is_not_given_a_document_date_outside_the_current_visit_categories(
    monkeypatch, category
):
    """The audit must be gated exactly like generation, because the date is the SWITCH for house
    rule 6.

    Rule 6 tells the audit that content the source attributes to an earlier date "does not belong in
    this summary", and it "applies ONLY when a document date is given". `summarize_row` passed the date
    to the audit for every category while giving the generation block only to categories 1 and 2 - so
    the audit enforced on medico-legal evaluations and depositions the rule the generator was
    deliberately forbidden to state, for the reason the sibling test states: it would "risk dropping
    wanted content".

    The rewrite was then accepted: `prior_visit` is not in `_CORRECTION_ONLY_ISSUES`, so
    `_drops_required_headings` returns False, `verified_text` is stored, and `effective_text()` prefers
    it over the raw body.
    """
    assert _audit_document_date(monkeypatch, _row(category=category, date="03/09/2023")) is None, (
        "arming house rule 6 here can delete the injury history the category prompt requires"
    )


@pytest.mark.parametrize("category", ["1", "2"])
def test_the_audit_still_gets_the_document_date_for_a_treating_report(monkeypatch, category):
    """The gate must not withhold it where rule 6 is wanted - categories 1 and 2 are the two that
    recap an earlier visit before reporting the current one, and that recap is what rule 6 removes."""
    assert _audit_document_date(monkeypatch, _row(category=category, date="03/09/2023")) == (
        "03/09/2023"
    )


@pytest.mark.parametrize("category", ["3", "5", "9", "12", "13", "100"])
def test_other_categories_are_not_given_a_document_date(monkeypatch, category):
    # A medico-legal evaluation is REQUIRED to carry the injury history, and a diagnostic study has
    # no prior visit to confuse, so the rule would only cost tokens and risk dropping wanted content.
    (system_msg,) = _system_messages(monkeypatch, _row(category=category, date="03/09/2023"))
    assert "THIS DOCUMENT IS DATED" not in system_msg


@pytest.mark.parametrize("date", [None, "", "   ", "-"])
def test_no_document_date_means_no_date_block(monkeypatch, date):
    # Segmentation could not read a date. Asserting an empty or "-" date would be worse than saying
    # nothing: the model would have to interpret a broken instruction.
    (system_msg,) = _system_messages(monkeypatch, _row(category="1", date=date))
    assert system_msg == se.build_preamble("1") + "CATEGORY PROMPT"


def test_the_document_date_is_handed_to_the_verify_pass(monkeypatch):
    # House rule 6 (no previous-visit content) is only checkable against the document's own date, so
    # the audit needs it too - the source text alone cannot say which of its dates is this one.
    seen = {}
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)

    def fake_verify(model, source, summary, title=None, document_date=None):
        seen["date"] = document_date
        return {"fixed_text": summary, "fixed_title": title, "issues": []}

    monkeypatch.setattr(se, "verify_summary", fake_verify)
    se.summarize_row("/x.pdf", _row(date="03/09/2023"), prompt="P", verify=True)
    assert seen["date"] == "03/09/2023"


def test_the_preamble_carries_the_house_rules_the_editors_asked_for():
    # Six rules requested 2026-07-30 off a live export. Pinned by their operative words rather than
    # whole sentences, so the wording can be tuned without breaking the test, but a rule cannot be
    # deleted silently.
    preamble = se.build_preamble("1")  # an exam category, which receives every content block
    assert "Do NOT report the patient's height or weight" in preamble  # item 1
    assert "drop quality (sharp, dull, aching" in preamble  # item 5
    assert "Range of motion" in preamble  # item 4
    assert "ordinary sentence case" in preamble  # item 6
    # Acronyms must stay exempt, or the rule renders MRI as "Mri".
    assert "MRI, CT, EMG" in preamble


def test_the_vitals_rule_covers_height_and_weight_only():
    # Adrian scoped this to height and weight on 2026-07-30 and reserved the other vitals for a later
    # call, so a broader ban would be taking a decision that is not ours. Pinned as an ABSENCE, which
    # is the only way to stop the rule quietly creeping back to "all vital signs".
    preamble = se.build_preamble("1")
    assert "height and weight ONLY" in preamble
    assert "other vital signs are left to your judgement" in preamble
    # BMI is 52 numbered DIAGNOSES in the human corpus, never a vital sign; sweeping it up would
    # delete diagnoses.
    assert "BMI is not restricted" in preamble


def test_the_range_of_motion_rule_names_itself_as_the_one_inference_exception():
    # The preamble opens with "Do NOT infer, assume, extrapolate". Comparing a measurement against a
    # textbook normal range IS inference, so the rule has to say so explicitly - an unacknowledged
    # contradiction between a shared rule and a specific one is the defect class that produced #53
    # and E-08, where the model was told opposite things and picked one at random.
    preamble = se.build_preamble("1")
    assert "Do NOT infer" in preamble
    assert "ONE exception to the no-inference rule" in preamble


def test_the_preamble_is_assembled_per_category():
    """T4: the shared block reached 4,927 chars, 81% of the system message for a one-line laboratory
    summary - so category 14 was being instructed about depositions, embedded reviews, range of motion
    and pain scales, none of which can apply to it. Each block now goes only where it can bind."""
    lab = se.build_preamble("14")
    treating = se.build_preamble("1")
    deposition = se.build_preamble("9")

    # A laboratory result has no examination, no pain scale and no joint.
    for absent in ("Range of motion", "For pain, give frequency", "height or weight"):
        assert absent not in lab, absent
    # But it MUST keep the verdict rule, or a normal result is dropped and the summary is empty.
    assert "verdict IS the content" in lab
    # A treating report is the mirror image.
    assert "Range of motion" in treating
    assert "For pain, give frequency" in treating
    assert "verdict IS the content" not in treating
    # Only the two medico-legal categories are told about an embedded records review.
    assert "review of earlier medical records" in se.build_preamble("13")
    assert "review of earlier medical records" not in treating
    # Every category keeps the factuality rules, the point-scope rule and the style rules.
    for preamble in (lab, treating, deposition):
        assert "Do NOT infer" in preamble
        assert "Include a point ONLY if" in preamble
        assert "ordinary sentence case" in preamble
        assert "Bold ONLY the short point/section labels" in preamble
    # The paragraph rule and the deposition rule are mutually exclusive, never both. The deposition
    # wording changed on 2026-08-06 from one line per page to groups of three, and on 2026-09-25 to
    # groups of ten (the senior reviewer's instruction), so this asserts the
    # CURRENT rule - if it ever asserted both, the two would be contradicting each other in one
    # preamble, which is the defect the category-9 prompt already had.
    assert "ONE continuous paragraph" in treating
    assert "GROUPS OF TEN" not in treating
    assert "GROUPS OF TEN" in deposition
    assert "ONE continuous paragraph" not in deposition
    # And the point of the exercise: the laboratory prompt is materially shorter.
    assert len(lab) < len(treating) * 0.7


def test_a_block_reference_never_dangles_after_assembly():
    # Two blocks used to open by pointing at a neighbour ("That rule does NOT apply...", "The
    # single-paragraph rule does NOT apply..."). Under per-category assembly the neighbour can be
    # absent, which would leave the model reading an exception to a rule it was never given.
    for cat in ("1", "3", "9", "14", "100"):
        preamble = se.build_preamble(cat)
        assert "That rule does NOT apply" not in preamble
        assert "The single-paragraph rule does NOT apply" not in preamble


def test_an_unknown_category_receives_every_block():
    # An admin can create a category at any time via POST /admin/categories. A new id must not be
    # silently under-instructed, so the default is INCLUDE - only a KNOWN id has blocks withheld.
    unknown = se.build_preamble("777")
    for block in (
        "Do NOT infer",
        "Report positive and abnormal findings",
        "verdict IS the content",
        "review of earlier medical records",
        "height or weight",
        "For pain, give frequency",
        "Range of motion",
        "ONE continuous paragraph",
        "ordinary sentence case",
    ):
        assert block in unknown, block
    # ...except the deposition format, which contradicts the paragraph rule.
    assert "page by page" not in unknown


def test_the_instruction_is_the_last_thing_in_a_multimodal_payload(monkeypatch):
    """G-03: Google's guidance is context first, instruction last. The instruction used to sit
    BETWEEN the page images and the OCR text, i.e. in the middle of the payload."""
    captured = {}

    def fake_generate(model, system_msg, contents, temperature, max_output_tokens=None):
        if system_msg != se.TITLE_PROMPT:
            captured["contents"] = contents
        return _fake_generate(model, system_msg, contents, temperature)

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR BODY", _clean(pages)),
    )
    # Takes the page cap as a fourth argument now: the rasteriser is shared with segmentation, which
    # runs to 100 pages, so the caller supplies its own bound rather than the helper assuming one.
    monkeypatch.setattr(se, "page_image_parts", lambda path, start, end, cap: ["IMG1", "IMG2"])
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setattr(se.get_settings(), "summary_multimodal", True, raising=False)

    se.summarize_row("/x.pdf", _row(), prompt="P")

    parts = captured["contents"]
    assert parts[:2] == ["IMG1", "IMG2"]  # images first
    assert "OCR BODY" in parts[2].text  # then the text
    assert parts[-1].text == se._MULTIMODAL_INSTRUCTION  # instruction LAST, on its own
    # It must no longer claim the text is still to come.
    assert "follows" not in se._MULTIMODAL_INSTRUCTION
    assert "OCR text above" in se._MULTIMODAL_INSTRUCTION


def test_the_caps_transform_runs_on_the_body_but_never_the_title(monkeypatch):
    # T6: capitalisation is mechanical, so a transform is right every time where a prompt rule is not.
    # The title is exempt - it is an ALL CAPS header by design in 812 of 813 measured human entries.
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR", _clean(pages)),
    )
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, contents, temperature, max_output_tokens=None: (
            ("JANE SMITH, M.D. MRI OF THE LEFT KNEE", False)
            if system_msg == se.TITLE_PROMPT
            else ("**Diagnoses**: CARPAL TUNNEL SYNDROME of the right wrist.", False)
        ),
    )
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert "Carpal tunnel syndrome" in out["summaryText"]
    assert "CARPAL TUNNEL SYNDROME" not in out["summaryText"]
    # The title keeps every capital.
    assert "MRI OF THE LEFT KNEE" in out["summaryTitle"]
    # The stored model input is the fine-tuning pair and must stay byte-exact.
    assert out["sourceText"] == "OCR"


def test_the_caps_transform_also_cleans_the_audits_rewrite(monkeypatch):
    # effective_text() delivers verified_text, so a capital reintroduced by the audit would ship.
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "**Employer**: CEDAR RIDGE LOGISTICS, INC.",
            "fixed_title": None,
            "issues": [{"type": "capitalization", "detail": "employer in capitals"}],
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)
    assert "Cedar Ridge Logistics, Inc." in out["verifiedText"]
    assert "CEDAR RIDGE LOGISTICS" not in out["verifiedText"]


# --- point labels in title case ------------------------------------------------------------------
# The senior reviewer, 2026-11-10: "the sections (Subjective Complaints, Physical Exam, Diagnoses,
# etc), were not being capitalized". All text here is invented.


def test_a_label_the_model_copied_in_capitals_or_wrote_small_is_delivered_in_title_case(
    monkeypatch,
):
    # DEMONSTRATES: the capitals pass alone turned the first label into "Subjective complaints".
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR", _clean(pages)),
    )
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, contents, temperature, max_output_tokens=None: (
            ("JANE SMITH, M.D. CITY CLINIC. PROGRESS REPORT.", False)
            if system_msg == se.TITLE_PROMPT
            else (
                "**SUBJECTIVE COMPLAINTS**: neck pain. **physical exam**: tender. "
                "**History of present illness**: lifting injury.",
                False,
            )
        ),
    )
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert out["summaryText"] == (
        "**Subjective Complaints**: neck pain. **Physical Exam**: tender. "
        "**History of Present Illness**: lifting injury."
    )


def test_the_audits_rewrite_gets_its_labels_in_title_case_too(monkeypatch):
    # DEMONSTRATES: effective_text() delivers verified_text, so a label the audit re-cased would
    # ship.
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "**Work status**: off work until 05/04/2021.",
            "fixed_title": None,
            "issues": [{"type": "capitalization", "detail": "heading re-cased"}],
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)
    assert out["verifiedText"].startswith("**Work Status**: off work until 05/04/2021.")


def test_the_generation_rule_asks_for_point_headings_in_title_case():
    # DEMONSTRATES: the rule used to ask for a carried-over heading "in sentence case".
    preamble = se.build_preamble("1")
    assert 'a bold point heading in title case ("**Physical Exam**"' in preamble
    assert "heading you carry over in sentence case" not in preamble


def test_standalone_studies_from_rows_takes_only_diagnostic_studies():
    rows = [
        {"start": 1, "end": 2, "category": "1", "title": "PROGRESS NOTE", "date": "01/01/24"},
        {"start": 3, "end": 4, "category": "3", "title": "MRI OF THE KNEE", "date": "02/02/24"},
        {"start": 5, "end": 9, "category": "13", "title": "QME REPORT", "date": "03/03/24"},
        {"start": 10, "end": 10, "category": "14", "title": "LABORATORY RESULTS", "date": "-"},
    ]
    assert se.standalone_studies_from_rows(rows) == [
        {"title": "MRI OF THE KNEE", "date": "02/02/24"}
    ]


def test_a_study_is_never_listed_against_itself():
    # WHEN the row being summarized is itself a category-3 study, THE SYSTEM SHALL leave it out of
    # its own context list. Matched on the page range, which identifies a row within a record.
    rows = [
        {"start": 1, "end": 2, "category": "3", "title": "MRI OF THE KNEE", "date": "-"},
        {"start": 3, "end": 4, "category": "3", "title": "CT OF THE HEAD", "date": "-"},
    ]
    studies = se.standalone_studies_from_rows(rows, exclude=rows[0])
    assert [study["title"] for study in studies] == ["CT OF THE HEAD"]


def test_neither_review_category_still_tells_the_model_to_ignore_the_review():
    # The shared preamble rule (take the review's diagnostic studies) and these two category prompts
    # contradicted each other until 2026-07-30: the prompts said to treat the review as absent. A
    # prompt edit that reinstates that wording silently reverts E-08's whole point.
    from app.services.prompts import prompts

    for key in ("category_12", "category_13"):
        text = prompts[key].lower()
        assert "as if it does not exist" not in text
        assert "do not take info from the mrr" not in text
        assert "only the diagnostic studies it reports" in text


def test_untruncated_summary_reports_no_truncation(monkeypatch):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    assert se.summarize_row("/x.pdf", _row(), prompt="P")["truncated"] is False


# The heading guard (plan 2026-07-31 task 1). Measured on the current build: 7 of 16 audited summaries
# lost their bold point headings, 5 of them every heading, against 7.3% before the audit's house rules
# landed. The audit was reading `**Body part being treated**:` - required structure - as a stray
# capitalised header and folding it into prose, storing its own reason as "Summary contains capitalized
# headers". The prompt now forbids that, but a prompt is a request; the guard is the guarantee.
_LABELLED = "**Body part being treated**: Lower back. **Treatment provided**: Shockwave therapy."
_PROSE = "The lower back was treated with shockwave therapy."


def _labelled_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
    """Like _fake_generate, but the body carries two bold point headings for the guard to protect."""
    text = "Progress Note - Dr Smith" if system_msg == se.TITLE_PROMPT else _LABELLED
    return text, False


def _stub_verify(monkeypatch, fixed_text, issues, fixed_title=None):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _labelled_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": fixed_text,
            "fixed_title": fixed_title if fixed_title is not None else title,
            "issues": issues,
        },
    )


def test_a_cosmetic_rewrite_that_drops_headings_is_rejected(monkeypatch, caplog):
    """WHEN the audit returns fewer bold headings and every issue is correction-only, THE SYSTEM SHALL
    keep the raw body, still store the issues, and warn naming the page range and issue types."""
    _stub_verify(monkeypatch, _PROSE, [{"type": "capitalization", "detail": "capitalized headers"}])

    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    # verifiedText None means effective_text() falls back to the raw body - the labels survive.
    assert out["verifiedText"] is None
    assert "**Body Part Being Treated**" in out["summaryText"]
    # The reviewer still sees what was flagged; the guard is not a silent swallow.
    assert out["verifyIssues"] == [{"type": "capitalization", "detail": "capitalized headers"}]
    assert "1-2" in caplog.text
    assert "capitalization" in caplog.text


def test_a_substantive_rewrite_that_drops_headings_is_accepted(monkeypatch):
    """WHEN an issue lies outside the correction-only pair, THE SYSTEM SHALL store the audited body.

    An unsupported claim can legitimately take a whole point - and its heading - with it. Blocking
    that would suppress exactly the faithfulness fix this pass exists for.
    """
    _stub_verify(
        monkeypatch,
        _PROSE,
        [
            {"type": "capitalization", "detail": "capitalized headers"},
            {"type": "unsupported", "detail": "a fabricated diagnosis"},
        ],
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert "shockwave therapy" in out["verifiedText"].lower()


# Eight points, because the ceiling only engages on a body structured enough for "most of the
# headings" to mean anything. `_LABELLED` carries two, below the floor of 3.
#
# That USED to be why the two tests above passed unchanged, and it is no longer the reason for
# both: the fabrication exemption now returns before the floor is reached for
# `..._substantive_rewrite_that_drops_headings_is_accepted`, whose issue set includes
# `unsupported`. Neither of those tests reaches the floor at all, so neither pins it - which is
# what `test_the_floor_keeps_a_small_bodys_rewrite` below is for.
_STRUCTURED = (
    "**DOI**: 11/03/24. **Subjective Complaints**: Low back pain 6/10. "
    "**History of Present Illness**: Lifting injury. **Physical Examination**: Flexion 55 degrees. "
    "Height 70 inches. Weight 194 pounds. **Diagnoses**: Lumbar disc protrusion. "
    "**Treatment Plan**: Continue therapy. **Discussed**: Imaging reviewed. "
    "**Work Status**: Modified duty."
)


def _structured_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
    return ("Progress Note - Dr Smith" if system_msg == se.TITLE_PROMPT else _STRUCTURED), False


def test_a_substantive_rewrite_that_guts_the_body_is_rejected(monkeypatch, caplog):
    """WHEN a substantive issue is answered by removing MOST of the bold points, THE SYSTEM SHALL
    keep the raw body.

    Observed 2026-09-18 on a self-hosted model: one `vitals` issue - a legitimate house-rule hit -
    was answered by replacing eight points with a single line naming the date, physician and
    facility. A vitals fix can empty ONE point; it cannot empty the summary. Before this, the
    `vitals` type alone put the set outside the correction-only pair and the rewrite was accepted
    whole.
    """
    _stub_verify(
        monkeypatch,
        "**DOI**: 11/03/24. Marcus V, M.D. Valley Ridge Orthopedic Medical Group.",
        [
            {"type": "capitalization", "detail": "**Subjective Complaints**"},
            {"type": "vitals", "detail": "Height 70 inches. Weight 194 pounds."},
        ],
    )
    monkeypatch.setattr(se, "_generate", _structured_generate)

    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is None
    assert "**Diagnoses**" in out["summaryText"]
    # The reviewer still sees why it was flagged - rejecting the rewrite is not swallowing it.
    assert {i["type"] for i in out["verifyIssues"]} == {"capitalization", "vitals"}
    assert "vitals" in caplog.text


def test_a_substantive_rewrite_that_empties_one_point_is_still_accepted(monkeypatch):
    """WHEN a substantive issue removes ONE bold point, THE SYSTEM SHALL store the audited body.

    The case the ceiling must not break, and the reason `vitals` is excluded from the
    correction-only pair in the first place: house rule 1 strips height and weight, and doing so can
    legitimately take the point that carried them.
    """
    without_exam = _STRUCTURED.replace(
        "**Physical Examination**: Flexion 55 degrees. Height 70 inches. Weight 194 pounds. ", ""
    )
    _stub_verify(monkeypatch, without_exam, [{"type": "vitals", "detail": "Height 70 inches."}])
    monkeypatch.setattr(se, "_generate", _structured_generate)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert "Height 70 inches" not in out["verifiedText"]
    assert "**Diagnoses**" in out["verifiedText"]


# The RATIO, pinned in both directions. The two tests above pin the ENDS (8 -> 1 rejected, 8 -> 7
# accepted) and the floor of 3 is pinned by `_LABELLED` carrying two, but nothing held the "half"
# in place: two mutations of the constant survived the whole suite, and each of the two tests below
# exists to kill one of them. Asserted against `_drops_required_headings` directly, because what is
# under test is the arithmetic rather than the wiring the tests above already cover.
def _bold(n: int) -> str:
    """A body carrying exactly `n` bold point headings."""
    return " ".join(f"**Point {i}**: finding {i}." for i in range(n))


def test_the_floor_keeps_a_small_bodys_rewrite():
    """WHEN a substantive rewrite empties a body carrying FEWER than three headings, THE SYSTEM
    SHALL store it.

    Pins the second conjunct of the ceiling, `raw_headings >= 3`, which nothing else did: delete
    it and every other assertion in this file still passes, so the floor had no decoy at all
    while the ratio beside it had two.

    It is load-bearing rather than decorative. WITH the floor a two-heading body gutted to
    nothing is stored; WITHOUT it, rejected. Storing is the intent - below three, losing one
    heading IS losing a large share, and a vitals fix on a two-point body is exactly the case the
    correction-only exclusion exists to protect.

    `vitals` deliberately, not `unsupported`: the fabrication exemption returns before the floor
    is reached, so an `unsupported` fixture would assert against the exemption and never touch
    the line under test.
    """
    assert se._drops_required_headings(_bold(2), "", {"vitals"}) is False
    assert se._drops_required_headings(_bold(1), "", {"vitals"}) is False
    # ...and one heading above the floor, the same rewrite is refused - so the assertions above
    # are the floor talking rather than the ratio.
    assert se._drops_required_headings(_bold(3), "", {"vitals"}) is True


def test_a_fabrication_fix_is_never_blocked_however_much_it_removes():
    """WHEN the audit reports an unsupported claim, THE SYSTEM SHALL store its rewrite whatever the
    ceiling would say.

    `unsupported` means the source does not support the text. Where a summary is largely fabricated
    its fix legitimately guts the body, and rejecting that fix leaves the FABRICATED text standing -
    the worse of the two failures, which is why the ceiling narrows here.
    """
    assert se._drops_required_headings(_bold(8), _bold(1), {"unsupported"}) is False
    assert se._drops_required_headings(_bold(8), "", {"unsupported"}) is False
    # Still exempt when it arrives alongside another substantive type.
    assert se._drops_required_headings(_bold(8), _bold(1), {"unsupported", "vitals"}) is False


def test_the_reported_failure_is_still_rejected_after_the_exemption():
    """The case this guard exists for carried a `vitals` issue, not `unsupported` - so exempting
    fabrication fixes does not reopen it. That is what makes the narrowing safe, and it is asserted
    rather than assumed."""
    assert se._drops_required_headings(_bold(8), _bold(1), {"vitals"}) is True
    assert se._drops_required_headings(_bold(8), _bold(1), {"capitalization", "vitals"}) is True


def test_a_structured_body_cut_to_just_under_half_is_rejected():
    """WHEN a substantive rewrite leaves FEWER than half the bold points, THE SYSTEM SHALL reject it.

    Kills the mutation `fixed * 2 < raw` -> `fixed * 3 < raw`. At 8 -> 3 the live constant gives
    `3 * 2 = 6 < 8`, True, so the rewrite is rejected; the mutation gives `3 * 3 = 9 < 8`, False,
    and the gutted body would be stored. Nothing else in the suite distinguishes the two.
    """
    # The fixture must carry the count it claims, or the ratio below is asserted against nothing.
    assert se._bold_span_count(_bold(8)) == 8
    assert se._bold_span_count(_bold(3)) == 3
    assert se._drops_required_headings(_bold(8), _bold(3), {"vitals"}) is True


def test_a_structured_body_cut_to_exactly_half_is_accepted():
    """WHEN a substantive rewrite leaves EXACTLY half the bold points, THE SYSTEM SHALL store it.

    The other side of the same constant, and it records which side of "half" the boundary sits on -
    which the docstring leaves to the reader. Kills the mutation `fixed * 2 < raw` ->
    `fixed * 2 <= raw`. At 4 -> 2 the live constant gives `2 * 2 = 4 < 4`, False, so the rewrite is
    stored; the mutation gives `4 <= 4`, True, and a legitimate fix would be thrown away.
    """
    assert se._bold_span_count(_bold(4)) == 4
    assert se._bold_span_count(_bold(2)) == 2
    assert se._drops_required_headings(_bold(4), _bold(2), {"vitals"}) is False


def test_a_renamed_heading_passes_the_guard_untouched(monkeypatch):
    """WHEN the audit RENAMES a heading without reducing the count, THE SYSTEM SHALL store its body.

    The distinction the whole design turns on: correcting a wrong heading is the behaviour being asked
    for. A guard that compared heading TEXT instead of counts would block precisely that.
    """
    renamed = "**Body part treated**: Lower back. **Treatment given**: Shockwave therapy."
    _stub_verify(monkeypatch, renamed, [{"type": "capitalization", "detail": "heading case"}])

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert "**Body Part Treated**" in out["verifiedText"]


def test_a_vitals_fix_that_empties_a_point_may_drop_its_heading(monkeypatch):
    """House rule 1 removes height and weight, so a vitals fix can legitimately empty a point and take
    its heading. `vitals` is excluded from the correction-only set for exactly this reason."""
    _stub_verify(
        monkeypatch,
        "**Body part being treated**: Lower back.",
        [{"type": "vitals", "detail": "height and weight"}],
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert "treatment provided" not in out["verifiedText"].lower()


def test_a_rewrite_that_keeps_every_heading_is_accepted(monkeypatch):
    """Regression guard on today's behaviour: no heading lost, so the guard must not fire."""
    fixed = "**Body part being treated**: Lower back. **Treatment provided**: Shockwave to L4-L5."
    _stub_verify(monkeypatch, fixed, [{"type": "capitalization", "detail": "word case"}])

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert "L4-L5" in out["verifiedText"]


def test_a_rejected_body_still_stores_a_corrected_title(monkeypatch):
    """WHEN the body rewrite is rejected but the title was corrected, THE SYSTEM SHALL store the title.

    effective_title() and effective_text() fall back independently, so a wrong date or laterality in
    the title must still be fixed - it is the first thing a client reads.
    """
    _stub_verify(
        monkeypatch,
        _PROSE,
        [{"type": "capitalization", "detail": "capitalized headers"}],
        fixed_title="CORRECTED PROGRESS NOTE",
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is None  # body rejected
    assert out["verifiedTitle"] == "CORRECTED PROGRESS NOTE (Pages 1-2)"  # title still corrected


# The title-restatement guard. A reviewer reported bodies that read as the document header and
# nothing else, on the self-hosted model, while the same document type summarized correctly
# elsewhere in the same record. The guards above cannot catch it: both stand down whenever the
# audit reports an issue outside `_CORRECTION_ONLY_ISSUES`, so a reply of "unsupported_claim" plus
# the header is accepted wholesale.
_TITLE_BACK = "Progress note - Dr Smith."  # every word of `_labelled_generate`'s title
_SUBSTANTIVE = [{"type": "unsupported", "detail": "a fabricated diagnosis"}]


def test_an_audit_rewrite_that_is_only_the_title_is_refused(monkeypatch, caplog):
    """WHEN the audit returns the row's own title as its correction, THE SYSTEM SHALL keep the raw
    body, store the issues, and warn - whatever reason the audit gave for the rewrite."""
    _stub_verify(monkeypatch, _TITLE_BACK, _SUBSTANTIVE)

    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    # None means effective_text() falls back to the raw body, so the real summary still ships.
    assert out["verifiedText"] is None
    assert "**Body Part Being Treated**" in out["summaryText"]
    # The reviewer still sees what was flagged; refusing the rewrite is not swallowing the finding.
    assert out["verifyIssues"] == _SUBSTANTIVE
    assert "only the title" in caplog.text
    assert "1-2" in caplog.text


def test_a_rejected_rewrite_logs_its_size_and_never_its_text(monkeypatch, caplog):
    """#348: a rejected rewrite leaves no trace in the row, so its shape goes on the warning -
    character and heading counts for the rewrite and the raw body, and not one word of either."""
    _stub_verify(monkeypatch, _TITLE_BACK, _SUBSTANTIVE)

    with caplog.at_level("WARNING"):
        se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    line = next(r.getMessage() for r in caplog.records if "only the title" in r.getMessage())
    shape = re.search(
        r"rewrite (\d+) chars / (\d+) headings, raw (\d+) chars / (\d+) headings", line
    )
    assert shape is not None, line
    assert int(shape.group(1)) == len(_TITLE_BACK)
    assert int(shape.group(2)) == 0
    assert int(shape.group(4)) >= 2, "the raw labelled body carries its bold points"
    assert "Smith" not in line
    assert "Lower back" not in line


def test_a_substantive_issue_cannot_excuse_a_title_only_rewrite(monkeypatch):
    """The hole this closes, stated on its own.

    `_drops_required_headings` returns False for any issue outside the correction-only pair, on the
    reasoning that a substantive complaint earns a substantive rewrite. That holds while a rewrite
    is a correction; it does not hold for a reply that is the header, which is why this guard runs
    FIRST rather than sharing that test.
    """
    assert se._drops_required_headings(_LABELLED, _TITLE_BACK, {"unsupported"}) is False
    assert se._restates_the_title(_TITLE_BACK, "Progress Note - Dr Smith") is True


def test_an_empty_audit_rewrite_is_refused(monkeypatch):
    """An empty rewrite is the same defect at its limit, and it was reachable the same way: with a
    substantive issue type the heading guard stands down and an empty body is stored and shipped."""
    _stub_verify(monkeypatch, "", _SUBSTANTIVE)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is None
    assert "Shockwave therapy" in out["summaryText"]


def test_a_real_correction_is_not_read_as_a_restatement(monkeypatch):
    """Guard on today's behaviour: a rewrite that says anything the title does not must be stored.

    The subset test is what makes this safe without a length threshold - a correction has to state
    something, and anything it states is a word outside the header.
    """
    _stub_verify(monkeypatch, _PROSE, _SUBSTANTIVE)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert "shockwave therapy" in out["verifiedText"].lower()


def test_a_title_only_rewrite_still_lets_the_title_itself_be_corrected(monkeypatch):
    """The body and the title fall back independently, and refusing one must not refuse the other."""
    _stub_verify(monkeypatch, _TITLE_BACK, _SUBSTANTIVE, fixed_title="CORRECTED PROGRESS NOTE")

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is None
    assert out["verifiedTitle"] == "CORRECTED PROGRESS NOTE (Pages 1-2)"


# VLLM_AUDIT_KEEPS_CONTENT: on our model the audit may delete what the pages do not support, but
# not what they do. Its "unsupported" and "contradiction" findings are answered by removing
# statements, and measured on stored summaries most of what our model's audit removed that way IS
# on the pages - except on a runaway draft, which only the audit cut back (config.py).
_KEEPS_HEADINGS = "**Body part being treated**: Lower back. **Treatment provided**: Shockwave."
_WITH_ROM = "**Diagnoses**: Lumbar strain. **Range of motion**: Flexion 40 degrees, extension 15."
_WITHOUT_ROM = "**Diagnoses**: Lumbar strain."


def _audit_on(monkeypatch, backend, keeps_content):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_backend", backend)
    monkeypatch.setattr(settings, "llm_backend_overrides", "")
    monkeypatch.setattr(settings, "vllm_audit_keeps_content", keeps_content)


@pytest.mark.parametrize("issue_type", ["unsupported", "contradiction"])
def test_on_our_model_a_content_deleting_rewrite_keeps_the_draft(monkeypatch, caplog, issue_type):
    """WHEN the switch is on and our model's audit names a content issue and its rewrite deletes no
    number, THE SYSTEM SHALL ship the draft, store the issues and warn - the same remedy as every
    other rejected rewrite. A sentence the audit calls unsupported is not evidence of invention."""
    _audit_on(monkeypatch, "vllm", keeps_content=True)
    issues = [{"type": issue_type, "detail": "a statement the audit wants gone"}]
    _stub_verify(monkeypatch, _KEEPS_HEADINGS, issues)

    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is None
    assert "Shockwave therapy" in out["summaryText"]
    assert out["verifyIssues"] == issues
    assert "would delete content" in caplog.text
    assert "1-2" in caplog.text


def _numbered(monkeypatch, source, issues):
    """The body is `_WITH_ROM`, the audit's rewrite deletes its two range-of-motion numbers, and
    the pages read `source`."""
    _stub_verify(monkeypatch, _WITHOUT_ROM, issues)
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (source, _clean(pages)),
    )

    def generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        return ("Progress Note - Dr Smith" if system_msg == se.TITLE_PROMPT else _WITH_ROM), False

    monkeypatch.setattr(se, "_generate", generate)


@pytest.mark.parametrize(
    ("source", "keeps_draft"),
    [
        ("Lumbar flexion 40 degrees, extension 15 degrees.", True),
        ("Lumbar flexion 40 degrees.", True),
        ("No measurements recorded.", False),
    ],
    ids=["both-on-the-pages", "one-of-two-a-tie", "neither-on-the-pages"],
)
def test_a_content_rewrite_ships_only_when_what_it_deletes_is_not_on_the_pages(
    monkeypatch, source, keeps_draft
):
    """WHEN the rewrite deletes numbers, THE SYSTEM SHALL keep the draft if they are at least as
    often in the source text as not, and ship the rewrite otherwise. The last case is the runaway:
    a draft full of numbers no page carries, which only the audit cuts back."""
    _audit_on(monkeypatch, "vllm", keeps_content=True)
    _numbered(monkeypatch, source, _SUBSTANTIVE)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    if keeps_draft:
        assert out["verifiedText"] is None
        assert "Flexion 40 degrees" in out["summaryText"]
    else:
        assert out["verifiedText"] is not None
        assert out["verifiedText"].endswith("Lumbar strain.")
    assert out["verifyIssues"] == _SUBSTANTIVE


def test_on_our_model_a_style_rewrite_is_still_applied(monkeypatch):
    """Guard: the switch reaches only the two content issues. A house-style finding is a correction
    and its rewrite ships, or the switch would be the same as turning the audit off."""
    _audit_on(monkeypatch, "vllm", keeps_content=True)
    _stub_verify(monkeypatch, _KEEPS_HEADINGS, [{"type": "vitals", "detail": "Height 70 inches."}])

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert out["verifiedText"].endswith("**Treatment Provided**: Shockwave.")


def test_a_kept_draft_still_lets_the_title_be_corrected(monkeypatch):
    """The body and the title fall back independently here too: a wrong date in the title is a
    correction, not a deletion."""
    _audit_on(monkeypatch, "vllm", keeps_content=True)
    _stub_verify(monkeypatch, _KEEPS_HEADINGS, _SUBSTANTIVE, fixed_title="CORRECTED PROGRESS NOTE")

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is None
    assert out["verifiedTitle"] == "CORRECTED PROGRESS NOTE (Pages 1-2)"


@pytest.mark.parametrize(
    ("backend", "keeps_content"), [("vllm", False), ("gemini", True)], ids=["switch-off", "gemini"]
)
def test_a_content_rewrite_ships_when_the_switch_does_not_apply(
    monkeypatch, backend, keeps_content
):
    """Guard on today's behaviour: off by default, and Gemini never reads the switch."""
    _audit_on(monkeypatch, backend, keeps_content)
    _stub_verify(monkeypatch, _KEEPS_HEADINGS, _SUBSTANTIVE)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert out["verifiedText"].endswith("**Treatment Provided**: Shockwave.")


def test_our_models_stored_issues_are_readable_and_the_full_list_still_decides(monkeypatch):
    """WHEN our model's audit returns a long list with long details, THE SYSTEM SHALL store at most
    thirty, each detail cut - and still decide on the FULL list: here the only content issue is the
    31st, and the keep-content switch must still see it."""
    _audit_on(monkeypatch, "vllm", keeps_content=True)
    noisy = [{"type": "capitalization", "detail": "word " * 200}] * 30
    _stub_verify(
        monkeypatch, _KEEPS_HEADINGS, [*noisy, {"type": "unsupported", "detail": "a claim"}]
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is None
    assert len(out["verifyIssues"]) == 30
    assert out["verifyIssues"][0]["detail"].endswith(" ...")


def test_gemini_stores_the_audits_issues_as_they_came(monkeypatch):
    """Guard: Gemini's lists and details never come near the bounds, and are stored untouched."""
    _audit_on(monkeypatch, "gemini", keeps_content=False)
    long_detail = {"type": "capitalization", "detail": "word " * 200}
    _stub_verify(monkeypatch, _KEEPS_HEADINGS, [long_detail])

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifyIssues"] == [long_detail]


def test_the_guard_never_fires_on_a_body_that_had_no_headings(monkeypatch):
    """A prose-format category has nothing to lose, so the guard must stay out of the way entirely."""
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)  # returns "Summary body", no bold
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Summary body, re-cased.",
            "fixed_title": title,
            "issues": [{"type": "capitalization", "detail": "word case"}],
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedText"] is not None
    assert "re-cased" in out["verifiedText"]


def test_the_real_row_252_shape_is_rejected(monkeypatch):
    """Replay of the live defect: two headings to zero, two capitalization issues. This is the exact
    shape that reached the tester as a format inconsistency between four copies of one form."""
    _stub_verify(
        monkeypatch,
        _PROSE,
        [
            {"type": "capitalization", "detail": "Summary contains capitalized headers."},
            {"type": "capitalization", "detail": "facility name in capitals"},
        ],
    )

    out = se.summarize_row(
        "/x.pdf", _row(category="5", start=252, end=258), prompt="P", verify=True
    )

    assert out["verifiedText"] is None
    assert out["summaryText"].count("**") == 4  # both headings intact in the stored raw body


# "Only positives" widened to absences, refusals and inconclusives (plan 2026-07-31 task 3). The
# boundary that must not move is the diagnostic verdict: half of human imaging entries state a normal
# impression and a third contain nothing else, so telling categories 3 and 14 to omit a normal result
# would empty them - the exact regression PR #55 was written to fix.
def test_the_widened_omission_reaches_an_examination_category():
    preamble = se.build_preamble("1")
    assert "REFUSED" in preamble
    assert "INCONCLUSIVE" in preamble
    assert "no known allergies" in preamble


@pytest.mark.parametrize("category", ["3", "14"])
def test_a_verdict_category_is_never_told_to_omit_its_verdict(category):
    """WHEN the category is 3 or 14, THE SYSTEM SHALL ask for the impression even when it is normal."""
    preamble = se.build_preamble(category)
    assert "the verdict IS the content" in preamble
    # The widened omission must not reach it at all - for these documents the verdict is the content.
    assert "REFUSED" not in preamble
    assert "INCONCLUSIVE" not in preamble


def test_an_unknown_category_receives_both_blocks_without_them_contradicting():
    """WHEN build_preamble is called with an id in neither set, THE SYSTEM SHALL emit both blocks and
    the carve-out that reconciles them.

    Unknown ids default to INCLUDE, so a category an admin creates at runtime gets both the widened
    omission and the verdict rule. Without the carve-out sentence it would be told to omit an
    inconclusive result by one block and to report it by the next.
    """
    preamble = se.build_preamble("999")
    assert "INCONCLUSIVE" in preamble  # widened omission present
    assert "the verdict IS the content" in preamble  # verdict rule present
    # The reconciling sentence, and it must come before the verdict rule it defers to.
    assert "that rule wins" in preamble
    assert preamble.index("that rule wins") < preamble.index("the verdict IS the content")


# --- a form's choices: only the marked ones (reviewer report, 2026-11-06) ---------------------
# Every part of the change is behind SUMMARY_FORM_MARKS: on the live box the rule alone took the
# reported row from three unticked procedures to two, so it ships only with the box read.


@pytest.mark.parametrize("category", sorted(se._KNOWN_CATEGORIES) + ["777"])
def test_every_category_gets_the_marked_choices_rule_only_with_the_switch(category):
    """DEMONSTRATES the senior reviewer's report of 2026-11-06: the OCR text prints every choice on
    a form whether or not it is marked, and nothing told the model that. Forms are not one
    category's, so with the switch every category - a known one, the catch-all and an unknown id -
    is told; GUARD: without it, no category is, and the preamble is what it was."""
    preamble = se.build_preamble(category, marked_choices=True)
    assert "report ONLY the choices that are MARKED" in preamble
    assert "A choice whose box is empty was NOT selected" in preamble
    assert "is not evidence that it was selected" in preamble
    assert "Tell which are marked from the page images" in preamble
    # A content rule, so it sits with the content rules, ahead of the formatting section.
    assert preamble.index("report ONLY the choices") < preamble.index("FORMATTING (STRICT")
    off = se.build_preamble(category)
    assert "report ONLY the choices" not in off
    assert preamble.replace(se._C_MARKED_CHOICES, "", 1) == off


@pytest.mark.parametrize("on", [True, False], ids=["switch-on", "switch-off"])
def test_the_body_system_message_follows_the_switch(monkeypatch, on):
    """The worker's system message, and so its prompt fingerprint, carry the rule exactly when
    SUMMARY_FORM_MARKS is on."""
    monkeypatch.setattr(se.get_settings(), "summary_form_marks", on, raising=False)
    system_msg, fingerprint = se._build_system_message(_row(category="5"), "P", None)

    assert ("report ONLY the choices that are MARKED" in system_msg) is on
    monkeypatch.setattr(se.get_settings(), "summary_form_marks", not on, raising=False)
    assert se._build_system_message(_row(category="5"), "P", None)[1] != fingerprint


@pytest.mark.parametrize("on", [True, False], ids=["switch-on", "switch-off"])
def test_the_image_instruction_names_a_forms_marks_only_with_the_switch(monkeypatch, on):
    """DEMONSTRATES: the instruction sent last, after the images and the text, named checkboxes as
    a place to trust the images but not that the OCR text lists the unticked choices too. With the
    switch it says so; GUARD: without it, the instruction is today's text."""
    captured = {}

    def fake_generate(model, system_msg, contents, temperature, max_output_tokens=None):
        if system_msg != se.TITLE_PROMPT:
            captured["contents"] = contents
        return _fake_generate(model, system_msg, contents, temperature)

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR BODY", _clean(pages)),
    )
    monkeypatch.setattr(se, "page_image_parts", lambda path, start, end, cap: ["IMG1"])
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setattr(se.get_settings(), "summary_multimodal", True, raising=False)
    monkeypatch.setattr(se.get_settings(), "summary_form_marks", on, raising=False)

    se.summarize_row("/x.pdf", _row(), prompt="P")  # not flagged, so no box read either way

    instruction = captured["contents"][-1].text
    assert instruction == (se._MULTIMODAL_INSTRUCTION_FORMS if on else se._MULTIMODAL_INSTRUCTION)
    sentence = "the OCR text lists every printed choice whether or not it was marked"
    assert (sentence in instruction) is on
    assert (
        "report a choice only where its mark is visible there" in se._MULTIMODAL_INSTRUCTION_FORMS
    )
    assert sentence not in se._MULTIMODAL_INSTRUCTION


# --- the form check-box read (SUMMARY_FORM_MARKS) -----------------------------------------------


class _BoxReader:
    """The check-box read's provider: records each call, answers with ``choices`` (or raises)."""

    name = "gemini"

    def __init__(self, choices=None, error=None, truncated=False):
        self.choices, self.error, self.truncated, self.calls = choices or [], error, truncated, []

    def generate_structured(self, **kwargs):
        from types import SimpleNamespace

        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text=json.dumps({"choices": self.choices}), truncated=self.truncated)


_SOAP_FORM = [  # synthetic: a therapy form with two of five procedures ticked
    {"label": "Manual Therapy", "marked": False},
    {"label": "Therapeutic Exercises", "marked": True},
    {"label": "Therapeutic Activities", "marked": True},
    {"label": "Massage", "marked": False},
    {"label": "Neuromuscular Reeducation", "marked": False},
]


def _body_parts_with_box_reader(monkeypatch, reader, *, on=True, row=None, pixels=None):
    """Summarize one row with both reads stubbed; returns (body parts, image renders).

    ``pixels`` is what the pixel read (`form_boxes.read_check_boxes`) finds - none by default, so
    the model read runs - or an exception it raises. Its calls are kept on
    ``reader.pixel_calls``."""
    captured, renders = {}, []
    reader.pixel_calls = []

    def fake_pixels(path, start, end):
        reader.pixel_calls.append((path, start, end))
        if isinstance(pixels, Exception):
            raise pixels
        return list(pixels or [])

    def fake_generate(model, system_msg, contents, temperature, max_output_tokens=None):
        if system_msg != se.TITLE_PROMPT:
            captured["contents"] = contents
        return _fake_generate(model, system_msg, contents, temperature)

    def fake_images(path, start, end, cap, long_edge_px=None, max_dpi=None, **_kw):
        renders.append({"cap": cap, "long_edge_px": long_edge_px, "max_dpi": max_dpi})
        return ["IMG"]

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR BODY", _clean(pages)),
    )
    monkeypatch.setattr(se, "page_image_parts", fake_images)
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setattr(se, "get_provider", lambda: reader)
    monkeypatch.setattr(se.form_boxes, "read_check_boxes", fake_pixels)
    monkeypatch.setattr(se.get_settings(), "summary_multimodal", True, raising=False)
    monkeypatch.setattr(se.get_settings(), "summary_form_marks", on, raising=False)
    se.summarize_row("/x.pdf", row or _row(flag="x", category="5"), prompt="P")
    return captured["contents"], renders


def _box_block(parts):
    return [p.text for p in parts if hasattr(p, "text") and p.text.startswith("FORM CHECK BOXES")]


def test_a_flagged_form_has_its_boxes_read_sharp_and_the_body_is_told_which_are_marked(monkeypatch):
    """DEMONSTRATES the live-box measurement of 2026-11-09: at the body's 1024px images the model
    named two unticked procedures as ticked; asked about the boxes alone at 2048px, it named exactly
    the ticked ones. So the boxes are read on their own, sharp, and the body gets the answer -
    after the OCR text, before the instruction, which stays last."""
    reader = _BoxReader(_SOAP_FORM)
    parts, renders = _body_parts_with_box_reader(monkeypatch, reader)

    assert len(reader.calls) == 1
    call = reader.calls[0]
    assert call["stage"] == "summarize"
    assert call["temperature"] == 0.0
    assert call["system"] == se._FORM_MARKS_SYSTEM
    assert renders[0] == {"cap": 2, "long_edge_px": 2048, "max_dpi": 200}
    (block,) = _box_block(parts)
    assert "MARKED: Therapeutic Exercises; Therapeutic Activities" in block
    assert "NOT MARKED: Manual Therapy; Massage; Neuromuscular Reeducation" in block
    assert "never report it" in block
    texts = [p.text for p in parts if hasattr(p, "text")]
    assert texts.index(block) == len(texts) - 2  # after the OCR text, before the instruction
    assert texts[-1] == se._MULTIMODAL_INSTRUCTION_FORMS


@pytest.mark.parametrize(
    ("on", "row"),
    [
        (False, _row(flag="x", category="5")),
        (True, _row(flag="", category="5")),
        (True, _row(flag="x", category="5", start=1, end=3)),
    ],
    ids=["setting-off", "row-not-flagged", "row-of-three-pages"],
)
def test_no_box_read_and_no_change_outside_short_flagged_rows(monkeypatch, on, row):
    """GUARD: with the setting off, on an unflagged row, or on a row longer than two pages, no read
    is made and the body call is exactly what it was."""
    reader = _BoxReader(_SOAP_FORM)
    parts, renders = _body_parts_with_box_reader(
        monkeypatch, reader, on=on, row=row, pixels=_SOAP_FORM
    )

    assert reader.calls == []
    assert reader.pixel_calls == []
    assert _box_block(parts) == []
    assert all(r["long_edge_px"] is None for r in renders)  # only the body's own images


@pytest.mark.parametrize(
    "reader",
    [
        _BoxReader(error=RuntimeError("model unavailable")),
        _BoxReader(_SOAP_FORM, truncated=True),
        _BoxReader([]),
    ],
    ids=["read-raises", "read-cut-off", "no-choices-found"],
)
def test_a_failed_or_empty_box_read_leaves_the_body_as_it_was(monkeypatch, reader):
    """GUARD: a read that fails, is cut off at its cap, or finds no choices (a flagged row that is
    handwriting, not a form) adds nothing, and the row is still summarized."""
    parts, _ = _body_parts_with_box_reader(monkeypatch, reader)

    assert len(reader.calls) == 1
    assert _box_block(parts) == []
    assert parts[-1].text == se._MULTIMODAL_INSTRUCTION_FORMS


def test_a_reviewers_stop_during_the_box_read_is_not_swallowed(monkeypatch):
    """GUARD: the read sits outside the image step's catch-all, so a Stop pressed during it ends
    the row instead of degrading it to an OCR-only summary."""
    from app.worker.failures import JobCancelled

    stopped = _BoxReader(error=JobCancelled(0, 1))
    with pytest.raises(JobCancelled):
        _body_parts_with_box_reader(monkeypatch, stopped)


def test_the_box_list_keeps_each_label_once_and_a_mark_anywhere_wins():
    """A label read twice keeps one entry; read marked anywhere it is marked. Blank labels and
    malformed entries are skipped, and a read with nothing usable gives no block at all."""
    block = se.form_marks_block(
        [
            {"label": "Lumbar  Pain", "marked": False},
            {"label": "Lumbar Pain", "marked": True},
            {"label": "Massage", "marked": False},
            {"label": "Massage", "marked": False},
            {"label": "  ", "marked": True},
            "not a choice",
        ]
    )
    assert "MARKED: Lumbar Pain\n" in block
    assert "NOT MARKED: Massage\n" in block
    assert se.form_marks_block([]) == ""
    assert se.form_marks_block([{"label": "", "marked": True}]) == ""
    assert "MARKED: none" in se.form_marks_block([{"label": "Massage", "marked": False}])


def test_boxes_found_in_the_pixels_are_used_and_the_model_is_not_asked(monkeypatch):
    """DEMONSTRATES the pixel read: the model, even at 2048px, kept calling some empty boxes ticked
    (12 of the 15 mistakes left on the live box on 2026-11-09, the same way every time). A box is a
    printed square and a tick is ink inside it, so the boxes are measured from the pixels first and
    the model read is not made at all."""
    reader = _BoxReader([{"label": "Massage", "marked": True}])  # the model would get it wrong
    parts, _ = _body_parts_with_box_reader(monkeypatch, reader, pixels=_SOAP_FORM)

    assert reader.pixel_calls == [("/x.pdf", 1, 2)]
    assert reader.calls == []
    (block,) = _box_block(parts)
    assert block.startswith("FORM CHECK BOXES, measured on these pages")
    assert "MARKED: Therapeutic Exercises; Therapeutic Activities" in block
    assert "NOT MARKED: Manual Therapy; Massage; Neuromuscular Reeducation" in block


def test_the_pixel_list_rules_out_empty_boxes_and_leaves_unlisted_choices_to_the_images():
    """GUARD: the pixel list holds only choices printed with a box it found. It must never tell the
    body to drop a choice that is not in it (one circled, say) - only the empty boxes."""
    block = se.form_marks_block(_SOAP_FORM, "pixels")

    assert "never report it" in block
    assert "judge it from the images" in block
    assert "only if it is MARKED in this list" not in block
    assert "only if it is MARKED in this list" in se.form_marks_block(_SOAP_FORM)


@pytest.mark.parametrize(
    "pixels",
    [
        [],
        RuntimeError("Poppler unavailable"),
        [{"label": "Massage", "marked": False}, {"label": "Gait Training", "marked": False}],
    ],
    ids=["none", "raises", "none-marked"],
)
def test_the_model_is_asked_only_where_the_pixels_find_no_box(monkeypatch, pixels):
    """GUARD: a page with no box found (a form that circles its choices), a pixel read that fails,
    or boxes found with not one of them inked (marked some other way: measured on the live box,
    such a list called choices a reviewer kept NOT marked) fall back to the model read, whose block
    keeps its own wording."""
    reader = _BoxReader(_SOAP_FORM)
    parts, _ = _body_parts_with_box_reader(monkeypatch, reader, pixels=pixels)

    assert len(reader.pixel_calls) == 1
    assert len(reader.calls) == 1
    (block,) = _box_block(parts)
    assert "read separately from these pages at a higher resolution" in block


def test_one_choice_printed_twice_is_one_entry_whatever_its_case_or_punctuation():
    """A form can print a procedure in two places, ticking one: one entry, marked."""
    block = se.form_marks_block(
        [
            {"label": "97110 Therapeutic Exercises", "marked": True},
            {"label": "97110 therapeutic exercises:", "marked": False},
            {"label": "97124 Massage", "marked": False},
        ],
        "pixels",
    )
    assert "MARKED: 97110 Therapeutic Exercises\n" in block
    assert "NOT MARKED: 97124 Massage\n" in block


# --- the generated title must be a header line, not a paragraph -------------------------------


def test_over_long_generated_title_falls_back_to_the_row_title():
    """Measured on the box 2026-08-14: for one row the title model returned ~620 characters - a
    paragraph, not a header line - and the decorated value overflowed summaries.title (varchar 512),
    killing a 124-row job at row 109 with an unclassified DataError. Identical on 2.5-pro and
    3.5-flash, so this is the title call, not the body model."""
    assert se._usable_title("X" * 620, "PROGRESS NOTE") == "PROGRESS NOTE"


def test_blank_generated_title_falls_back_to_the_row_title():
    # Mirrors summary_verify's existing rule that a blank fixed_title falls back to the original.
    assert se._usable_title("   ", "MRI OF THE LUMBAR SPINE") == "MRI OF THE LUMBAR SPINE"


def test_a_normal_header_line_is_kept():
    good = "JANE SMITH, M.D. VALLEY IMAGING. MRI OF THE CERVICAL SPINE WITHOUT CONTRAST."
    assert se._usable_title(good, "-") == good


def test_a_title_at_the_limit_is_kept_and_one_past_it_is_not():
    at_limit = "A" * se.MAX_GENERATED_TITLE
    assert se._usable_title(at_limit, "FALLBACK") == at_limit
    assert se._usable_title("A" * (se.MAX_GENERATED_TITLE + 1), "FALLBACK") == "FALLBACK"


def test_when_both_are_unusable_the_result_is_the_placeholder():
    # summaries.title is NOT NULL, so there has to be something; "-" is the codebase's own
    # "no value" convention (see ROW_FIELDS defaults).
    assert se._usable_title("X" * 620, "") == "-"


# --------------------------------------------------------------------------------------------------
# Body-model fallback. The body left 2.5-pro for AVAILABILITY, not quality: on 2026-08-13 Vertex
# refused it for this project outright, 0 of 8, and every summarize job failed. `generate_with_retry`
# already rides out transient 429s, so these cover the case where its whole budget is spent and the
# 429 is still coming - the row is answered by a lesser model rather than lost.


class _Rejected(Exception):
    """A 429 as `is_rate_limited` sees it: the status code alone, no SDK type needed."""

    code = 429


class _BadRequest(Exception):
    code = 400


def _fallback_fixtures(monkeypatch, *, fail_for, fallback="gemini-3.5-flash"):
    """Patch OCR + audit, and make `_generate` raise 429 for `fail_for` only. Returns the call log."""
    calls = []

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        calls.append({"model": model, "is_title": system_msg == se.TITLE_PROMPT})
        if model == fail_for and system_msg != se.TITLE_PROMPT:
            raise _Rejected("429 RESOURCE_EXHAUSTED")
        return _fake_generate(model, system_msg, user_text, temperature)

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setenv("SUMMARY_BODY_FALLBACK_MODEL", fallback)
    get_settings.cache_clear()
    return calls


def test_body_falls_back_when_the_configured_model_is_refused(monkeypatch):
    """A spent retry budget on 429 answers the row with the fallback instead of failing it."""
    calls = _fallback_fixtures(monkeypatch, fail_for="gemini-2.5-pro")
    try:
        out = se.summarize_row("/x.pdf", _row(), model="gemini-2.5-pro", prompt="P")
    finally:
        get_settings.cache_clear()

    body_models = [c["model"] for c in calls if not c["is_title"]]
    assert body_models == ["gemini-2.5-pro", "gemini-3.5-flash"], (
        "fallback, not race, and once only"
    )
    # Provenance must name what ANSWERED, not what was asked for - job-level provenance cannot express
    # this, because models.py resolves the three models once at job creation on purpose.
    assert out["model"] == "gemini-3.5-flash"
    assert out["bodyFallbackFrom"] == "gemini-2.5-pro"
    assert "Summary body" in out["summaryText"]


def test_body_does_not_fall_back_on_a_non_429(monkeypatch):
    """Only capacity refusals fall back. A 400 is our bug and must surface, not be papered over."""
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if system_msg != se.TITLE_PROMPT:
            raise _BadRequest("400 INVALID_ARGUMENT")
        return _fake_generate(model, system_msg, user_text, temperature)

    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setenv("SUMMARY_BODY_FALLBACK_MODEL", "gemini-3.5-flash")
    get_settings.cache_clear()
    try:
        row = _row()
        with pytest.raises(_BadRequest):
            se.summarize_row("/x.pdf", row, model="gemini-2.5-pro", prompt="P")
    finally:
        get_settings.cache_clear()


def test_body_does_not_fall_back_to_the_model_that_just_failed(monkeypatch):
    """When the body already IS the fallback there is nowhere below it: raise rather than retry it."""
    calls = _fallback_fixtures(monkeypatch, fail_for="gemini-3.5-flash")
    try:
        row = _row()
        with pytest.raises(_Rejected):
            se.summarize_row("/x.pdf", row, model="gemini-3.5-flash", prompt="P")
    finally:
        get_settings.cache_clear()
    assert [c["model"] for c in calls if not c["is_title"]] == ["gemini-3.5-flash"], (
        "no second call"
    )


def test_body_fallback_can_be_disabled(monkeypatch):
    """ "none" means fail the row, i.e. the pre-existing behaviour.

    Disabling needs an explicit token rather than an empty string: an UNSET key is also "", and that
    has to resolve to the default, so "" cannot carry both meanings.
    """
    calls = _fallback_fixtures(monkeypatch, fail_for="gemini-2.5-pro", fallback="none")
    try:
        row = _row()
        with pytest.raises(_Rejected):
            se.summarize_row("/x.pdf", row, model="gemini-2.5-pro", prompt="P")
    finally:
        get_settings.cache_clear()
    assert [c["model"] for c in calls if not c["is_title"]] == ["gemini-2.5-pro"]


def test_body_falls_back_on_a_spent_daily_quota_too(monkeypatch):
    """The second, less obvious path in - and it is deliberate.

    `generate_with_retry` re-raises a PerDay / free_tier 429 IMMEDIATELY rather than retrying it,
    because backoff cannot refill a daily allowance. But it is still a 429, so it reaches the fallback,
    and answering the row on a model with a different allowance is the behaviour we want. Pinned
    because it is easy to read the DSQ case as the only one and "correct" this away.
    """

    class _DailyQuota(Exception):
        code = 429

        def __str__(self):
            return "429 RESOURCE_EXHAUSTED: quota metric PerDay exceeded"

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if model == "gemini-2.5-pro" and system_msg != se.TITLE_PROMPT:
            raise _DailyQuota()
        return _fake_generate(model, system_msg, user_text, temperature)

    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setenv("SUMMARY_BODY_FALLBACK_MODEL", "gemini-3.5-flash")
    get_settings.cache_clear()
    try:
        out = se.summarize_row("/x.pdf", _row(), model="gemini-2.5-pro", prompt="P")
    finally:
        get_settings.cache_clear()
    assert out["model"] == "gemini-3.5-flash"
    assert out["bodyFallbackFrom"] == "gemini-2.5-pro"
    # Both predicates hold for this exception, which is why it reaches the handler at all.
    assert is_rate_limited(_DailyQuota())
    assert is_daily_quota(_DailyQuota())


def test_a_successful_body_reports_no_fallback(monkeypatch):
    """bodyFallbackFrom is None on the happy path, so a caller can trust it as the downgrade signal."""
    _fallback_fixtures(monkeypatch, fail_for="nothing-fails")
    try:
        out = se.summarize_row("/x.pdf", _row(), model="gemini-2.5-pro", prompt="P")
    finally:
        get_settings.cache_clear()
    assert out["bodyFallbackFrom"] is None
    assert out["model"] == "gemini-2.5-pro"


# --- C9: an unreadable page is STATED in the deliverable rather than vanishing from it -------------


def test_a_clean_audit_still_records_that_it_ran(monkeypatch):
    """WHEN the audit runs and finds nothing, THE SYSTEM SHALL record verified True with no issues.

    `verify_ran` is set OUTSIDE `if result["issues"]`, so an audit that ran cleanly - which is most
    production rows - is verified with verifyIssues left NULL. The obvious way to extract this block
    is an early return when issues is empty, and that flips `verified` to False for exactly those
    rows: a false record on a medical summary, and one no later query could separate from "the audit
    crashed and nobody looked".

    Nothing pinned it. test_verify_populates_verified_fields_when_issues_found is the only test
    asserting `verified is True`, and its stub returns a NON-empty issues list.
    """
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": summary,
            "fixed_title": title,
            "issues": [],
            "ok": True,
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verified"] is True, "the audit ran, so the record must say it ran"
    assert out["verifyIssues"] is None, "a clean audit stores NULL, never an empty list"
    assert out["verifiedText"] is None
    assert out["verifiedTitle"] is None


def test_both_trailing_notices_appear_in_the_documented_order(monkeypatch):
    """WHEN a row is partly unreadable AND carries an excluded review, THE SYSTEM SHALL state the
    unreadable pages FIRST.

    Decreasing relevance to the body: the reader is told what this summary does not cover before
    being told what sits next to it. No test covered the pair - the embedded-review tests stub zero
    errored pages, and the unreadable ones stub the WHOLE row unreadable, which returns early through
    `_unreadable_output` before either notice is built.

    Asserted on both bodies, because the verified one is a separate string that must be rebound by
    whatever builds the notices.
    """
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([2], text="readable text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    partial = se.partial_unreadable_notice(se.notice_pages([2], None))
    embedded = se.embedded_review_notice([46, 65])

    plain = se.summarize_row(
        "/x.pdf", _row(embedded_review_pages=[46, 65]), prompt="P", verify=False
    )["summaryText"]
    assert partial in plain
    assert embedded in plain
    assert plain.index(partial) < plain.index(embedded)

    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Corrected body",
            "fixed_title": title,
            "issues": [{"type": "unsupported"}],
            "ok": True,
        },
    )
    audited = se.summarize_row(
        "/x.pdf", _row(embedded_review_pages=[46, 65]), prompt="P", verify=True
    )["verifiedText"]
    assert audited.index(partial) < audited.index(embedded)


def test_the_page_label_offset_is_zero_when_the_transcript_offset_is_unknown(monkeypatch):
    """WHEN the transcript offset cannot be established, THE SYSTEM SHALL pass 0, not None.

    `page_label_offset=page_offset or 0` has no test distinguishing an unknown offset from a zero
    one: the only offset test uses a non-zero value. An extraction that threaded `page_offset`
    straight through would hand None to the extractor and change how pages are labelled.
    """
    seen = {}

    def capture(path, pages, mark_pages=False, **kw):
        seen["mark_pages"] = mark_pages
        seen["page_label_offset"] = kw.get("page_label_offset")
        return "raw OCR text", _clean(pages)

    monkeypatch.setattr(se, "extract_pages_with_report", capture)
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    se.summarize_row("/x.pdf", _row(), prompt="P")
    assert seen["mark_pages"] is False, "only a deposition gets page markers"
    assert seen["page_label_offset"] == 0

    monkeypatch.setattr(se, "transcript_page_offset", lambda *a, **k: None)
    seen.clear()
    se.summarize_row("/x.pdf", _row(category="9"), prompt="P")
    assert seen["mark_pages"] is True
    assert seen["page_label_offset"] == 0, "an unknown offset is 0, never None"

    monkeypatch.setattr(se, "transcript_page_offset", lambda *a, **k: -419)
    seen.clear()
    se.summarize_row("/x.pdf", _row(category="9"), prompt="P")
    assert seen["page_label_offset"] == -419


def test_the_fallback_branch_still_reports_truncation(monkeypatch):
    """WHEN the FALLBACK model truncates, THE SYSTEM SHALL still flag the row truncated.

    The six fallback tests assert which models were addressed and never `truncated`, and their fake
    `_generate` always returns False - so a helper hardcoding False on the fallback path passes every
    one of them. It would not surface downstream either: `manualCheck` is derived from
    `truncated OR bodyFallbackFrom`, so the second term keeps the row flagged while the stored
    `truncated` quietly says the body was complete.
    """

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if system_msg == se.TITLE_PROMPT:
            return "Progress Note - Dr Smith", False
        if model == "gemini-2.5-pro":
            raise _Rejected("429 RESOURCE_EXHAUSTED")
        return "Summary body", True  # the FALLBACK model hit the token cap

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setenv("SUMMARY_BODY_FALLBACK_MODEL", "gemini-3.5-flash")
    get_settings.cache_clear()
    try:
        out = se.summarize_row("/x.pdf", _row(), model="gemini-2.5-pro", prompt="P")
    finally:
        get_settings.cache_clear()

    assert out["truncated"] is True, "the fallback model's truncation must reach the row"
    assert out["model"] == "gemini-3.5-flash", "provenance names the model that ANSWERED"
    assert out["bodyFallbackFrom"] == "gemini-2.5-pro"


def _boom(*_a, **_kw):
    """Any call here is a test failure. Pins that a path is NOT taken - an unreadable row must reach
    no model, and a row reusing stored OCR must run no extraction."""
    raise AssertionError("this call must not happen")


def _errored(pages, text=""):
    """Stub ocr.extract_pages_with_report: `pages` failed to extract, and the row produced `text`."""
    return lambda path, p, mark_pages=False, **_kw: (text, _clean(p, errored=pages))


def _notice_fixtures(monkeypatch, errored, text=""):
    """A row whose pages errored, with every model seam wired to fail if it is reached."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored(errored, text=text))
    monkeypatch.setattr(se, "_generate", _boom)
    monkeypatch.setattr(se, "verify_summary", _boom)


def test_page_phrase_reads_naturally_for_one_page_and_for_many():
    assert se.page_phrase([7]) == "page 7"
    assert se.page_phrase([7, 8]) == "pages 7 and 8"
    assert se.page_phrase([11, 7, 8]) == "pages 7, 8 and 11"  # sorted into reading order
    assert se.page_phrase([]) == ""


def test_a_row_whose_pages_could_not_be_read_is_delivered_with_a_notice(monkeypatch):
    """WHEN a row's pages fail extraction, THE SYSTEM SHALL return a notice instead of raising.

    That row used to raise EmptyExtractionError, get no Summary, and so vanish from the report
    altogether - the reader was never told the pages existed.
    """
    _notice_fixtures(monkeypatch, errored=[1, 2])

    out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert out["noticeOnly"] is True
    assert out["unreadablePages"] == [1, 2]
    assert out["summaryText"] == se.unreadable_notice([1, 2])
    assert "unintelligible" in out["summaryText"].lower()
    assert "pages 1 and 2" in out["summaryText"]


def test_the_notice_names_only_the_pages_that_actually_failed(monkeypatch):
    """A row can lose one page of several. The notice must name that page, not the row's whole range,
    which is all EmptyExtractionError could ever say."""
    _notice_fixtures(monkeypatch, errored=[2])
    out = se.summarize_row("/x.pdf", _row(start=1, end=4), prompt="P")
    assert out["unreadablePages"] == [2]
    assert "page 2" in out["summaryText"]
    assert "1-4" not in out["summaryText"]


def test_a_notice_row_keeps_the_rows_title_date_and_page_range(monkeypatch):
    """Decision 3: the notice sits in the row's OWN entry, so it keeps the identifying metadata every
    other entry carries."""
    _notice_fixtures(monkeypatch, errored=[1, 2])
    out = se.summarize_row("/x.pdf", _row(title="MRI OF THE KNEE", date="2026-03-04"), prompt="P")
    assert out["summaryTitle"] == "MRI OF THE KNEE (Pages 1-2)"
    assert out["summaryDate"] == "2026-03-04"


@pytest.mark.parametrize("missing", ["", None, "-", "   "])
def test_a_notice_row_without_a_title_degrades_to_the_page_range(monkeypatch, missing):
    """Where segmentation could not read a header either, the entry names its PAGES rather than
    rendering the bare "-" sentinel.

    In the title proper, not the usual "(Pages X-Y)" suffix: `_export_title_and_text` strips that
    suffix from every entry, so a notice row with no header would otherwise reach the deliverable
    identified by nothing at all.
    """
    _notice_fixtures(monkeypatch, errored=[1, 2])
    out = se.summarize_row("/x.pdf", _row(title=missing), prompt="P")
    assert out["summaryTitle"] == "Pages 1-2"
    assert "-" != out["summaryTitle"]


def test_a_notice_row_keeps_the_rows_review_markers(monkeypatch):
    """The decorations are shared with the summary path, so a flagged or diagnostic row still reads
    the same way in the app; the export strips both either way."""
    _notice_fixtures(monkeypatch, errored=[1, 2])
    out = se.summarize_row("/x.pdf", _row(category="3", flag="x", title="CT"), prompt="P")
    assert out["summaryTitle"] == "[ManualCheck] CT [Diagnostic Study] (Pages 1-2)"


def test_a_notice_row_is_attributed_to_no_model(monkeypatch):
    """`model` NULL is what keeps the pro-vs-flash quality cohort clean: no model wrote this body, and
    the `unreadable` flag rather than a `model` sentinel is what records the fact."""
    _notice_fixtures(monkeypatch, errored=[1, 2])
    out = se.summarize_row("/x.pdf", _row(), prompt="P")
    assert out["model"] is None
    assert out["titleModel"] is None
    assert out["auditModel"] is None
    assert out["promptFingerprint"] is None
    assert out["auditFingerprint"] is None
    assert out["verified"] is False
    assert out["verifiedText"] is None
    assert out["truncated"] is False
    # None, not "": storing "" would record an empty extraction as a successful one.
    assert out["sourceText"] is None


def test_a_row_that_read_cleanly_but_holds_no_words_still_says_nothing(monkeypatch):
    """Decision 1: only genuine extraction FAILURES are announced.

    A film, a photograph or a separator sheet reads fine and simply carries no text. It raises exactly
    as it did before, so the deliverable gains no notice about a page there is nothing to explain.
    """
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("   ", _clean(pages, blank=pages)),
    )
    monkeypatch.setattr(se, "_generate", _boom)
    row = _row()
    with pytest.raises(EmptyExtractionError):
        se.summarize_row("/x.pdf", row, prompt="P")


def test_a_partially_unreadable_row_is_summarized_and_names_the_lost_pages(monkeypatch):
    """WHEN some pages fail but the rest produce text, THE SYSTEM SHALL summarize what it could read
    AND state what it could not. A ten-page row that lost one page used to deliver a summary of nine
    with nothing said."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([2], text="readable text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(start=1, end=4), prompt="P")

    assert out["noticeOnly"] is False  # a real summary, not a notice
    assert out["unreadablePages"] == [2]
    assert out["model"] is not None  # a model DID write this body
    assert "Summary body" in out["summaryText"]
    assert out["summaryText"].endswith(se.partial_unreadable_notice([2]))


def test_the_notice_cites_the_same_numbering_the_body_above_it_uses():
    """A deposition body cites the TRANSCRIPT's printed pages; the notice cited RECORD pages.

    `report["errored"]` is always record pages - `extract_pages_with_report` appends the loop
    variable before any offset - while `_deposition_pages_block` hands the model markers already
    shifted and tells it to cite them exactly. So one summary carried two numbering systems with
    nothing marking the change, and on a long transcript they are a hundred apart.
    """
    # Non-deposition, and a deposition whose offset could not be established: record pages are
    # already what the body uses (or the body cites nothing), so nothing shifts.
    assert se.notice_pages([12, 13], None) == [12, 13]
    # Offset established: the notice follows the body into transcript numbering.
    assert se.notice_pages([420, 421], -419) == [1, 2]


def test_the_notice_refuses_to_invent_a_page_zero():
    """A shifted number at or below zero is a page BEFORE the transcript's own page 1.

    Citing "page 0" would be a worse answer than the record number, so the whole notice falls back
    rather than mixing the two numbering systems inside one sentence. #259 is the general form of
    that defect; this only declines to add to it.
    """
    assert se.notice_pages([418, 419], -419) == [418, 419]
    assert se.notice_pages([419], -419) == [419]  # exactly zero, not just negative
    # One bad page takes the whole list back, deliberately - a notice must not be half-shifted.
    assert se.notice_pages([419, 425], -419) == [419, 425]


def test_a_deposition_notice_names_transcript_pages_end_to_end(monkeypatch):
    """The integration, because the unit above cannot show the two halves agreeing.

    Record pages 420-423 print transcript pages 1-4. Page 422 fails. The body cites transcript
    numbers, so the notice must say page 3 - not 422.
    """
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([422], text="readable text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setattr(se, "transcript_page_offset", lambda *a, **k: -419)

    out = se.summarize_row("/x.pdf", _row(start=420, end=423, category="9"), prompt="P")

    assert out["summaryText"].endswith(se.partial_unreadable_notice([3]))
    assert "page 422" not in out["summaryText"]
    # The raw list keeps RECORD pages: it is what the reviewer's row-level tooling matches against.
    assert out["unreadablePages"] == [422]


def test_the_partial_notice_is_never_shown_to_the_faithfulness_audit(monkeypatch):
    """The audit checks the body against its SOURCE TEXT, and this sentence is by definition not in
    that source. Showing it invites the audit to "correct" an unsupported claim, or to record a
    faithfulness issue against wording we wrote ourselves - so it is appended after the pass."""
    audited = {}

    monkeypatch.setattr(se, "extract_pages_with_report", _errored([2], text="readable text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)

    def fake_verify(model, source, summary, title=None, document_date=None):
        audited["body"] = summary
        return {"fixed_text": summary, "fixed_title": title, "issues": [], "ok": True}

    monkeypatch.setattr(se, "verify_summary", fake_verify)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert "unintelligible" not in audited["body"].lower()
    assert "unintelligible" in out["summaryText"].lower()


def test_the_partial_notice_survives_a_body_the_audit_corrected(monkeypatch):
    """effective_text() PREFERS verified_text, so the notice has to reach that body too or a row the
    audit rewrote would silently lose it."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([2], text="readable text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Corrected body",
            "fixed_title": title,
            "issues": [{"type": "unsupported", "detail": "x"}],
            "ok": True,
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert "Corrected body" in out["verifiedText"]
    assert out["verifiedText"].endswith(se.partial_unreadable_notice([2]))


def test_a_clean_row_carries_no_notice_and_no_unreadable_pages(monkeypatch):
    """The happy path is untouched: nothing is appended and the list stays empty, so an ordinary
    deliverable reads exactly as it did."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([], text="readable text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert out["unreadablePages"] == []
    assert out["noticeOnly"] is False
    assert "unintelligible" not in out["summaryText"].lower()


def test_stored_ocr_reuse_takes_the_unreadable_pages_from_the_row(monkeypatch):
    """A row reusing the duplicate check's OCR cannot re-ask what failed without undoing the reuse
    (~45 minutes on a 1500-page record), so the caller supplies it from `page_texts.extract_ok` -
    summarize_engine is DB-free and cannot read that itself."""
    monkeypatch.setattr(se, "extract_pages_with_report", _boom)  # reuse means NO extraction
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row(
        "/x.pdf", _row(source_text="STORED OCR", unreadable_pages=[2]), prompt="P"
    )

    assert out["unreadablePages"] == [2]
    assert out["summaryText"].endswith(se.partial_unreadable_notice([2]))


def test_a_fresh_extraction_overrides_the_rows_unreadable_seed(monkeypatch):
    """The seed records what a PREVIOUS stage failed on, and an errored page is often a transient
    timeout that reads fine on the next attempt. Announcing a page as unintelligible when THIS run
    read it is worse than saying nothing, so what just happened wins."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([], text="read fine this time"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(unreadable_pages=[1, 2]), prompt="P")

    assert out["unreadablePages"] == []
    assert "unintelligible" not in out["summaryText"].lower()


def test_the_notice_text_is_deterministic_and_distinct_per_case(monkeypatch):
    """Built in code, never model-generated: a model asked to describe a page it cannot read is the
    exact shape that invents content, and this text ships in a medical-legal deliverable."""
    # Page 1 is inside the default row's 1-2 range: _clean reports only pages the caller asked for,
    # exactly as the real extractor does, so an out-of-range page would report nothing failed.
    _notice_fixtures(monkeypatch, errored=[1])
    first = se.summarize_row("/x.pdf", _row(), prompt="P")["summaryText"]
    second = se.summarize_row("/x.pdf", _row(), prompt="P")["summaryText"]
    assert first == second == se.unreadable_notice([1])
    # The two notices tell the reader to expect different things, so neither can stand in for the
    # other: one replaces a summary, the other qualifies one.
    assert se.unreadable_notice([3]) != se.partial_unreadable_notice([3])
    assert "not covered by this summary" in se.partial_unreadable_notice([3])


# --- the embedded records-review tag (#159) -------------------------------------------------------
#
# An embedded review is split off as its own row and EXCLUDED, which is what the senior reviewer
# wants. But an excluded row produces no Summary, so those pages vanished from the deliverable with
# nothing said. His answer was a tag rather than inclusion, and these pin the three ways it could go
# wrong: the audit rewriting it, the verified body losing it, and it firing on an ordinary row.


def test_an_embedded_review_is_named_in_the_hosting_evaluations_summary(monkeypatch):
    """WHEN a row is seeded with embedded-review pages, THE SYSTEM SHALL name them in its body.

    The page range is the whole point: the reader is told those pages exist and where, which is what
    "vanished with nothing said" cost them.
    """
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([], text="evaluation text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(embedded_review_pages=[46, 47, 48, 65]), prompt="P")

    assert "Pages 46-65 contain an embedded review of medical records" in out["summaryText"]
    assert "not summarized here" in out["summaryText"]
    assert out["embeddedReviewPages"] == [46, 47, 48, 65]


def test_the_embedded_review_tag_is_never_shown_to_the_faithfulness_audit(monkeypatch):
    """The audit checks the body against the SOURCE TEXT, and this sentence is by definition absent
    from it - so an audit that saw it could "correct" an unsupported claim or flag the row. Same
    reason the partial-unreadable notice is appended after the verify pass."""
    seen = {}

    def capture(model, source, summary, **kwargs):
        seen["summary"] = summary
        return _NO_ISSUES

    monkeypatch.setattr(se, "extract_pages_with_report", _errored([], text="evaluation text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", capture)

    se.summarize_row("/x.pdf", _row(embedded_review_pages=[46, 65]), prompt="P")

    assert "embedded review" not in seen["summary"].lower()


def test_the_embedded_review_tag_survives_a_body_the_audit_corrected(monkeypatch):
    """`effective_text()` prefers the verified body, so a tag applied only to the raw one disappears
    the moment the audit changes anything. Applied to both, or it is lost exactly when the row was
    interesting enough to rewrite."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([], text="evaluation text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda *a, **k: {"fixed_text": "A corrected body.", "issues": ["date"], "ok": False},
    )

    out = se.summarize_row("/x.pdf", _row(embedded_review_pages=[46, 65]), prompt="P")

    assert "embedded review of medical records" in out["verifiedText"]
    assert "embedded review of medical records" in out["summaryText"]


def test_an_ordinary_row_carries_no_embedded_review_tag(monkeypatch):
    """The happy path is untouched. Most rows have no excluded review beside them and must read
    exactly as they did."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([], text="ordinary text"))
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)

    out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert out["embeddedReviewPages"] == []
    assert "embedded review" not in out["summaryText"].lower()


def test_a_notice_only_row_never_carries_an_embedded_review_tag(monkeypatch):
    """Nothing was summarized, so there is no body for the tag to qualify - and "not summarized
    here" beneath "there was no text to summarize" would say the same thing twice about different
    pages."""
    monkeypatch.setattr(se, "extract_pages_with_report", _errored([1, 2]))
    monkeypatch.setattr(se, "_generate", _fake_generate)

    out = se.summarize_row("/x.pdf", _row(embedded_review_pages=[46, 65]), prompt="P")

    assert out["noticeOnly"] is True
    assert out["embeddedReviewPages"] == []
    assert "embedded review" not in out["summaryText"].lower()


def test_page_range_reads_as_a_single_page_when_only_one_is_involved():
    """A one-page review must not render as "Pages 45-45"."""
    assert se.embedded_review_notice([45]).startswith("Page 45 contains")
    assert se.embedded_review_notice([46, 65]).startswith("Pages 46-65 contain")
    assert se.embedded_review_notice([]) == ""


# `presentable_title` is the shared strip used by every path that produces a delivered document. It
# lives beside `_row_tags`, which applies the markers, because the two must agree - and they did not:
# the bundle export took the decorated title raw. None of the three markers appears in any of the
# eight human-written deliverables this output is measured against.
@pytest.mark.parametrize(
    ("decorated", "expected"),
    [
        (
            "[ManualCheck] MRI OF THE CERVICAL SPINE [Diagnostic Study] (Pages 12-19)",
            "MRI OF THE CERVICAL SPINE",
        ),
        ("WORK STATUS REPORT (Pages 3-3)", "WORK STATUS REPORT"),
        ("[ManualCheck] OFFICE VISIT", "OFFICE VISIT"),
        ("MRI LUMBAR SPINE [Diagnostic Study]", "MRI LUMBAR SPINE"),
        # the web view renders ranges with an en dash, so the suffix pattern accepts both
        ("CT CHEST (Pages 4–6)", "CT CHEST"),
        ("A TITLE CARRYING NO MARKERS", "A TITLE CARRYING NO MARKERS"),
        ("", ""),
        (None, ""),
    ],
)
def test_presentable_title_removes_every_internal_marker(decorated, expected):
    assert se.presentable_title(decorated) == expected


def test_presentable_title_keeps_a_page_reference_that_is_not_the_suffix():
    """The pattern is anchored at the END, so a page reference inside the title survives."""
    assert se.presentable_title("REVIEW OF RECORDS (Pages 1-9) ADDENDUM") == (
        "REVIEW OF RECORDS (Pages 1-9) ADDENDUM"
    )


# --- a title names the facility, never where it is --------------------------------------------
# Adam Flake, 2026-09-24, on three of five records: "addresses are being summarized into the
# document titles". 0 of 80 entry headers in the reviewers' three reference MRRs carry a street,
# suite, state or ZIP. The shapes below are the letterhead forms these records actually print.
@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        (
            "JANE ROE, N.P. VALLEY OCCUPATIONAL MEDICAL CENTER, 5300 MAIN AVE, SUITE 105, "
            "SPRINGFIELD, CA 93309. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)",
            "JANE ROE, N.P. VALLEY OCCUPATIONAL MEDICAL CENTER. "
            "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)",
        ),
        (
            "VALLEY RADIOLOGY GROUP, 9330 OAK HWY STE. 100, SPRINGFIELD, CA 93311. "
            "MRI OF THE LEFT ELBOW WITHOUT CONTRAST",
            "VALLEY RADIOLOGY GROUP. MRI OF THE LEFT ELBOW WITHOUT CONTRAST",
        ),
        (
            "JOHN DOE, M.D. 16530 VENTURA BLVD STE 510, ENCINO CA 91436-4504. "
            "QUALIFIED MEDICAL EVALUATION",
            "JOHN DOE, M.D. QUALIFIED MEDICAL EVALUATION",
        ),
        (
            "JOHN DOE, D.C. VALLEY CHIROPRACTIC, TEL: (661) 555-1880. CHIROPRACTIC RE-EVALUATION",
            "JOHN DOE, D.C. VALLEY CHIROPRACTIC. CHIROPRACTIC RE-EVALUATION",
        ),
    ],
)
def test_a_title_loses_the_address_the_letterhead_prints(generated, expected):
    """DEMONSTRATES the fix at generation: the stored title carries the facility's name only."""
    assert se._usable_title(generated, "ROW TITLE") == expected


# Adam Flake, 2026-09-24, on a record already run past the ZIP-anchored rules: "some of the titles
# say lynwood CA". A city with its state and no ZIP - in its own pieces or in one.
@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        (
            "JOHN Q. DOE, D.C., SPRINGFIELD, CA, PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)",
            "JOHN Q. DOE, D.C. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)",
        ),
        ("JOHN DOE, M.D., SPRINGFIELD, CA. PROGRESS NOTE", "JOHN DOE, M.D. PROGRESS NOTE"),
        (
            "JOHN DOE, D.C. VALLEY CHIROPRACTIC. SPRINGFIELD CA. PROGRESS REPORT",
            "JOHN DOE, D.C. VALLEY CHIROPRACTIC. PROGRESS REPORT",
        ),
        (
            "JOHN DOE, M.D., SUITE 105 B, SPRINGFIELD, CA 90262. PROGRESS REPORT",
            "JOHN DOE, M.D. PROGRESS REPORT",
        ),
        # Adrian, #396: a bare suite split off by its own period goes too
        (
            "JANE ROE, M.D. ACME ORTHOPEDICS. 123 MAIN ST. STE. 100. PROGRESS NOTE",
            "JANE ROE, M.D. ACME ORTHOPEDICS. PROGRESS NOTE",
        ),
        # and the facility a city rule once took for a city stays
        (
            "JANE ROE, M.D. SUNRISE MEDICAL GROUP, CA 91367. PROGRESS NOTE",
            "JANE ROE, M.D. SUNRISE MEDICAL GROUP. PROGRESS NOTE",
        ),
    ],
)
def test_a_city_and_state_without_a_zip_come_out_of_the_title(generated, expected):
    """DEMONSTRATES the no-ZIP half, and that no doubled punctuation is left behind."""
    assert se.without_address(generated) == expected


@pytest.mark.parametrize(
    "title",
    [
        # an issuing body on DWC forms, not an address - the replay caught the first cut taking it
        "JANE ROE, M.D. STATE OF CALIFORNIA, DEPARTMENT OF INDUSTRIAL RELATIONS. RFA",
        "JOHN DOE, P.A. STATE OF CALIFORNIA DWC FORM",
        # an organisation is never taken for a city
        "VALLEY MEDICAL GROUP, CA. MRI OF THE LUMBAR SPINE",
        "CALIFORNIA HIGHWAY PATROL. JOB DESCRIPTION",
    ],
)
def test_a_state_named_as_part_of_an_organisation_stays(title):
    """GUARD: only a city standing before the abbreviation is an address."""
    assert se.without_address(title) == title


@pytest.mark.parametrize(
    "title",
    [
        # a bare city is indistinguishable from a facility word, so it is left alone
        "JANE ROE, M.D. SOUTHERN ORTHOPEDIC INSTITUTE - SPRINGFIELD. PROGRESS REPORT",
        "MRI OF THE L4-5 LUMBAR SPINE",
        "EMG/NCS OF THE UPPER EXTREMITIES",
        "DEPOSITION OF JOHN DOE",
        "JANE ROE, C.O.T.A. PAIR & MARTIN PHYSICAL THERAPY. OCCUPATIONAL THERAPY PROGRESS NOTE",
        "JOHN DOE, M.D. 2ND OPINION ORTHOPEDICS. PR-4 PERMANENT AND STATIONARY REPORT",
        "A TITLE CARRYING NO ADDRESS",
        # a number is only address beside one - a report number is content (Adrian, #396)
        "JANE ROE, M.D. ACME ORTHOPEDICS. WORK STATUS REPORT NO. 12345",
    ],
)
def test_a_title_without_an_address_is_returned_unchanged(title):
    """GUARD: everything that is not an address survives byte for byte."""
    assert se.without_address(title) == title


def test_the_export_cleans_a_title_stored_before_this_fix():
    """DEMONSTRATES the export half: a title already stored with an address is cleaned when it is
    delivered, so records summarized before the fix do not need re-running."""
    stored = (
        "[ManualCheck] VALLEY RADIOLOGY GROUP, 9330 OAK HWY, SPRINGFIELD, CA 93311. "
        "MRI OF THE CERVICAL SPINE [Diagnostic Study] (Pages 12-19)"
    )
    assert se.presentable_title(stored) == "VALLEY RADIOLOGY GROUP. MRI OF THE CERVICAL SPINE"


# The senior reviewer, 2026-11-23, on both models: "the AI for some reason doesn't want to type the
# name Steve or Steven". The suite rule read `STEVE K` as `STE` + `VE` + `K` and took the piece out.
_NAMES_THAT_START_LIKE_A_SUITE = [
    "STEVE K. DOE, M.D. VALLEY ORTHOPEDICS. PROGRESS NOTES",
    "STEVEN K. DOE, M.D. VALLEY ORTHOPEDICS. PROGRESS NOTES",
    # with a short surname the whole name went, leaving the title opening on its credential
    "STEVEN DOE, M.D. VALLEY CLINIC. PROGRESS NOTE",
    "STEPHEN ROE, D.C. VALLEY CHIROPRACTIC. PROGRESS NOTE",
    "STELLA ROE, P.T. ACME PHYSICAL THERAPY. PROGRESS NOTE",
    # `STE` + `N` + `DOE`: a one-letter "number" needs the space in front of it
    "STEN DOE, M.D. VALLEY CLINIC. PROGRESS NOTE",
    # `UNIT` + `ED` + `HEALTH`
    "JOHN DOE, M.D. UNITED HEALTH. PROGRESS NOTE",
    # a bare `STE` is a suite only with its number after it, and a word is not a number
    "JOHN DOE, M.D. STE. MARIE MEDICAL CENTER. PROGRESS NOTE",
    "JOHN DOE, M.D. STE. MARIE. PROGRESS NOTE",
]


@pytest.mark.parametrize("title", _NAMES_THAT_START_LIKE_A_SUITE)
def test_a_name_that_starts_like_a_suite_stays_in_the_title(title):
    """DEMONSTRATES the fix: no name is read as a suite, at generation or in a typed title."""
    assert se.without_address(title) == title
    assert se._usable_title(title, "ROW TITLE") == title
    # the export runs the address rule over a reviewer's own title too, so a typed name went as well
    assert se.presentable_title(title, reviewer_edited=True) == title


@pytest.mark.parametrize(
    ("generated", "expected"),
    [
        (
            "JOHN DOE, M.D. ACME CLINIC, STE 2B. PROGRESS NOTE",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. ACME CLINIC, #200. PROGRESS NOTE",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. ACME CLINIC, UNIT 4. PROGRESS NOTE",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. ACME CLINIC, SUITE A. PROGRESS NOTE",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. ACME CLINIC, STE. A. PROGRESS NOTE",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. ACME CLINIC, SUITE 2ND FLOOR. PROGRESS NOTE",
            "JOHN DOE, M.D. ACME CLINIC. PROGRESS NOTE",
        ),
        (
            "JOHN DOE, M.D. 9330 OAK HWY SUITE A-1. PROGRESS NOTE",
            "JOHN DOE, M.D. PROGRESS NOTE",
        ),
    ],
)
def test_a_suite_still_comes_out_of_the_title(generated, expected):
    """GUARD: every suite form - a number, a letter, split off by its own period - still goes."""
    assert se.without_address(generated) == expected


def test_the_title_prompt_asks_for_the_facility_name_only():
    """The prompt half: the model is told, not only filtered after."""
    assert "NAME only" in se.TITLE_PROMPT
    assert "street address" in se.TITLE_PROMPT


# --- one spelling per provider across a record ------------------------------------------------
# Adam Flake, 2026-09-24: "inconsistencies with the provider name with some titles including a
# middle name while others are not". One provider, printed three ways across one record's forms.
def test_every_spelling_of_one_provider_becomes_the_same():
    """DEMONSTRATES the fix: the majority spelling wins, and only the name changes."""
    titles = [
        "JOHN DOE, M.D. VALLEY CLINIC. PROGRESS REPORT",
        "JOHN Q. DOE, M.D. VALLEY CLINIC. PROGRESS REPORT",
        "JOHN QUINCY DOE, M.D. VALLEY CLINIC. WORK STATUS",
        "JOHN Q. DOE, M.D. VALLEY CLINIC. REQUEST FOR AUTHORIZATION",
    ]
    assert se.consistent_authors(titles) == [
        "JOHN Q. DOE, M.D. VALLEY CLINIC. PROGRESS REPORT",
        "JOHN Q. DOE, M.D. VALLEY CLINIC. PROGRESS REPORT",
        "JOHN Q. DOE, M.D. VALLEY CLINIC. WORK STATUS",
        "JOHN Q. DOE, M.D. VALLEY CLINIC. REQUEST FOR AUTHORIZATION",
    ]


def test_a_tie_goes_to_the_fuller_spelling():
    """A first name written out beats an initial, and a middle initial beats none."""
    assert se.consistent_authors(["JANE ROE, P.T. A", "J. ROE, P.T. B"]) == [
        "JANE ROE, P.T. A",
        "JANE ROE, P.T. B",
    ]
    assert se.consistent_authors(["JANE ROE, P.T. A", "JANE K. ROE, P.T. B"])[0] == (
        "JANE K. ROE, P.T. A"
    )


def test_different_providers_are_not_merged():
    """GUARD: a different surname, a different first initial or a different credential is a
    different person, and a title with no author element is left exactly as it came."""
    titles = [
        "JOHN DOE, M.D. CLINIC. PR-2",
        "MARY DOE, M.D. CLINIC. PR-2",
        "JOHN DOE, D.C. CLINIC. CHIROPRACTIC NOTE",
        "JOHN ROE, M.D. CLINIC. PR-2",
        "MRI OF THE LEFT KNEE",
        "DEPOSITION OF JOHN DOE",
        "",
    ]
    assert se.consistent_authors(titles) == titles


def test_two_first_names_sharing_an_initial_stay_two_people():
    """GUARD: a shared surname, credential and first initial is not enough, and nor is a near
    spelling - JOHN and JAMES stay apart, and so do JEFFERY and JEFFREY."""
    titles = ["JOHN DOE, M.D. A", "JAMES DOE, M.D. B", "JEFFERY ROE, M.D. C", "JEFFREY ROE, M.D. D"]
    assert se.consistent_authors(titles) == titles


# Adrian's review of #396 reproduced four ways the first cut joined different people. Each pair
# below is one of them; every title must come back exactly as it went in.
@pytest.mark.parametrize(
    "titles",
    [
        # a suffix is not the surname: father and son can both practise
        ["JOHN SMITH JR., M.D. A", "JOHN DAVIS JR., M.D. B", "JOHN DAVIS JR., M.D. C"],
        # a near first name is a different person
        ["MARIA GARCIA, M.D. A", "MARIO GARCIA, M.D. B", "MARIO GARCIA, M.D. C"],
        # so is a prefix of one
        ["CHRIS LOPEZ, P.T. A", "CHRISTINA LOPEZ, P.T. B", "CHRISTINA LOPEZ, P.T. C"],
        # an initial that fits two first names states neither
        ["J. SMITH, M.D. A", "JAMES SMITH, M.D. B", "JAMES SMITH, M.D. C", "JOHN SMITH, M.D. D"],
        # two different middle initials are two people, and a bare name could be either
        ["JOHN Q. DOE, M.D. A", "JOHN R. DOE, M.D. B", "JOHN DOE, M.D. C"],
        ["ANNA KIM, M.D. A", "PAUL KIM, M.D. B"],
    ],
)
def test_names_that_could_be_two_people_are_left_alone(titles):
    """GUARD on finding 2 of Adrian's review: joining the wrong provider is worse than two
    spellings of the right one."""
    assert se.consistent_authors(titles) == titles


def test_a_reviewer_edited_title_is_never_outvoted():
    """DEMONSTRATES the lock: a reviewer's spelling is never rewritten, and it wins its group."""
    titles = ["JOHN ROE, M.D. A", "JOHN K. ROE, M.D. B", "JOHN K. ROE, M.D. C"]
    assert se.consistent_authors(titles, [True, False, False]) == [
        "JOHN ROE, M.D. A",
        "JOHN ROE, M.D. B",
        "JOHN ROE, M.D. C",
    ]


def test_the_export_locks_the_titles_a_reviewer_edited():
    """The export passes the lock from `edited_title`, so a correction survives the record pass."""
    from types import SimpleNamespace

    from app.api.documents import _record_pass

    summaries = [
        SimpleNamespace(row_category="3", edited_title="JOHN ROE, M.D. A"),
        SimpleNamespace(row_category="3", edited_title=None),
        SimpleNamespace(row_category="3", edited_title=None),
    ]
    titles = ["JOHN ROE, M.D. A", "JOHN K. ROE, M.D. B", "JOHN K. ROE, M.D. C"]
    entries = [{"summaryTitle": t, "summaryText": "x", "summaryDate": "-"} for t in titles]
    out = _record_pass(entries, summaries, "summaryTitle")
    assert [e["summaryTitle"].split(",")[0] for e in out] == ["JOHN ROE"] * 3


def test_both_export_renderers_name_a_provider_alike():
    """The Word and PDF entry lists go through the same pass, so the two deliverables agree."""
    from types import SimpleNamespace

    from app.api.documents import _record_pass

    summaries = [SimpleNamespace(row_category="3", edited_title=None) for _ in range(2)]
    word = [{"summaryTitle": "JOHN DOE, M.D. A"}, {"summaryTitle": "JOHN Q. DOE, M.D. B"}]
    pdf = [{"linkTitle": "JOHN DOE, M.D. A"}, {"linkTitle": "JOHN Q. DOE, M.D. B"}]
    assert [e["summaryTitle"] for e in _record_pass(word, summaries, "summaryTitle")] == [
        e["linkTitle"] for e in _record_pass(pdf, summaries, "linkTitle")
    ]


# --- one spelling per facility for each provider across a record ------------------------------
# The reviewers, 2026-10-06: one entry by a doctor named his institute correctly, the next carried
# letters from its logo instead - "Maybe we can make sure that it only types real words". Synthetic
# names below; the shapes are the ones the live-box replay found.
_ORTHO = "JANE ROE, M.D. VALLEY ORTHOPAEDIC INSTITUTE. "


def test_a_garbled_facility_takes_the_spelling_its_doctor_s_other_entries_carry():
    """DEMONSTRATES the fix: the minority spelling moves to the majority, and only the facility
    span changes - the author and the document type come back exactly as they went in."""
    titles = [
        _ORTHO + "RE-EXAMINATION REPORT",
        "JANE ROE, M.D. VALLEY ORTHOPAEDIC INSTITVTE. PROGRESS REPORT",
        _ORTHO + "WORK STATUS",
    ]
    assert se.consistent_facilities(titles) == [
        _ORTHO + "RE-EXAMINATION REPORT",
        _ORTHO + "PROGRESS REPORT",
        _ORTHO + "WORK STATUS",
    ]


@pytest.mark.parametrize(
    ("variant", "other"),
    [
        ("BWORK HEALTH SERVICES", "WORK HEALTH SERVICES"),  # a stray letter from a logo
        ("METRA HEALTHCARE GROUP", "METRO HEALTHCARE GROUP"),  # a misread letter
        ("SPINE AND SPORT", "SPINE & SPORT"),  # the same words, spelled two ways
        ("VALLEY ORTHOPEDIC GROUP", "VALLEY ORTHOPAEDIC GROUP"),
    ],
)
def test_the_near_spellings_the_replay_found_are_joined(variant, other):
    """DEMONSTRATES: shapes taken from the read-only replay over the live box, 2026-10-07."""
    titles = [
        f"JANE ROE, M.D. {other}. A",
        f"JANE ROE, M.D. {other}. B",
        f"JANE ROE, M.D. {variant}. C",
    ]
    assert se.consistent_facilities(titles)[2] == f"JANE ROE, M.D. {other}. C"


@pytest.mark.parametrize(
    ("variant", "other"),
    [
        ("NORTH VALLEY CLINIC", "SOUTH VALLEY CLINIC"),
        ("EAST CLINIC", "WEST CLINIC"),  # exactly 0.75, under the 0.80 bound
        ("WESTSIDE ORTHOPEDICS", "EASTSIDE ORTHOPEDICS"),  # 0.88: why the compass rule exists
        ("VALLEY DENTAL GROUP", "VALLEY MEDICAL GROUP"),
        ("UPLAND MEDICAL GROUP", "OAKLAND MEDICAL GROUP"),  # 0.62: only the 0.80 bound parts these
        ("CITY CLINIC 1", "CITY CLINIC 2"),
        # A garble that changes the word count is NOT joined: on the whole string it is as close
        # to the right name as a second site of the same practice is, so no rule here can tell them
        # apart. That is the shape the reviewers reported; the prompts carry it instead.
        ("SANTA MONICA ORTHOPAEDIC INSTITUTE", "LOS ANGELES ORTHOPAEDIC INSTITUTE"),
        ("GLEN X ALE ORTHOPAEDIC INSTITUTE", "GLENDALE ORTHOPAEDIC INSTITUTE"),
    ],
)
def test_places_that_could_be_two_are_left_alone(variant, other):
    """GUARD: the wrong facility on an entry is worse than two spellings of the right one. The
    majority sits on `other`, so a join - if the rule allowed one - would happen."""
    titles = [
        f"JANE ROE, M.D. {other}. A",
        f"JANE ROE, M.D. {other}. B",
        f"JANE ROE, M.D. {variant}. C",
    ]
    assert se.consistent_facilities(titles) == titles


def test_only_one_doctor_s_entries_vote_on_that_doctor_s_facility():
    """GUARD: the author anchors the practice. A near spelling under a DIFFERENT doctor is left
    alone, and so is a title with no author or no facility element."""
    titles = [
        _ORTHO + "A",
        _ORTHO + "B",
        "JOHN DOE, D.C. VALLEY ORTHOPAEDIC INSTITVTE. C",
        "VALLEY ORTHOPAEDIC INSTITVTE. MRI OF THE LEFT KNEE",
        "JANE ROE, M.D. PROGRESS REPORT",
        "DEPOSITION OF JOHN DOE",
        "",
    ]
    assert se.consistent_facilities(titles) == titles


def test_a_facility_after_an_abbreviation_is_read_whole():
    """GUARD: `ST. MARY'S` is one facility, not `ST` - the split the cover page already relies on -
    and the whole name is what gets replaced."""
    titles = [
        "JANE ROE, M.D. ST. MARY'S HOSPITAL. A",
        "JANE ROE, M.D. ST. MARY'S HOSPITAL. B",
        "JANE ROE, M.D. ST. MARY'S HOSPLTAL. C",
    ]
    assert se.consistent_facilities(titles)[2] == "JANE ROE, M.D. ST. MARY'S HOSPITAL. C"


def test_a_middle_initial_is_part_of_the_author_not_the_facility():
    """GUARD on a bug the first cut had: `JANE K. ROE, M.D.` splits at the initial's period, and
    reading the second element as the facility took the surname for it and left the real facility
    unjoined."""
    titles = [
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITUTE. A",
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITUTE. B",
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITVTE. C",
    ]
    assert se.consistent_facilities(titles)[2] == titles[0][:-1] + "C"


def test_a_reviewer_s_facility_is_never_outvoted():
    """DEMONSTRATES the lock, as for authors: a reviewer-edited title is never rewritten and its
    spelling wins - so editing ONE entry corrects every near spelling of it in the record."""
    titles = [
        _ORTHO + "A",
        "JANE ROE, M.D. VALLEY ORTHOPAEDIC INSTITVTE. B",
        "JANE ROE, M.D. VALLEY ORTHOPAEDIC INSTITVTE. C",
    ]
    assert se.consistent_facilities(titles, [True, False, False]) == [
        _ORTHO + "A",
        _ORTHO + "B",
        _ORTHO + "C",
    ]
    assert se.consistent_facilities(titles, [False, True, False])[1] == titles[1]


def test_an_unedited_title_spelled_as_the_reviewer_spelled_it_stays_put():
    """GUARD: the reviewer's spelling is pinned for every title carrying it, not only the one
    they edited - so an unedited title that agrees with them is not pulled to a commoner garble."""
    garble = "JANE ROE, M.D. VALLEY ORTHOPAEDIC INSTITVTE. "
    titles = [_ORTHO + "A", _ORTHO + "B", garble + "C", garble + "D", garble + "E"]
    out = se.consistent_facilities(titles, [True, False, False, False, False])
    assert out[1] == _ORTHO + "B"
    assert out[2:] == [_ORTHO + "C", _ORTHO + "D", _ORTHO + "E"]


def test_the_export_joins_facilities_after_it_joins_authors():
    """The export runs the facility pass after the author pass, because it groups by author: the
    middle initial below would otherwise split one doctor's entries into two groups of one."""
    from types import SimpleNamespace

    from app.api.documents import _record_pass

    titles = [
        _ORTHO + "A",
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITUTE. B",
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITVTE. C",
    ]
    summaries = [SimpleNamespace(row_category="3", edited_title=None) for _ in titles]
    entries = [{"summaryTitle": t, "summaryText": "x", "summaryDate": "-"} for t in titles]
    out = [e["summaryTitle"] for e in _record_pass(entries, summaries, "summaryTitle")]
    assert out == [
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITUTE. A",
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITUTE. B",
        "JANE K. ROE, M.D. VALLEY ORTHOPAEDIC INSTITUTE. C",
    ]


def test_the_bundle_export_joins_facilities_too(monkeypatch):
    """The third path into a delivered Word document makes the same spellings agree - the class of
    defect where two export paths decided independently (#158, #162)."""
    from app.services import bundles

    titles = iter([_ORTHO + "A", _ORTHO + "B", "JANE ROE, M.D. VALLEY ORTHOPAEDIC INSTITVTE. C"])
    monkeypatch.setattr(
        bundles.summarize_engine,
        "summarize_row",
        lambda *a, **k: {"summaryDate": "-", "summaryTitle": next(titles), "summaryText": "x"},
    )
    rows = [{"start": n, "end": n, "category": "3", "flag": "-"} for n in (1, 2, 3)]
    entries = bundles.bundle_summary_entries("/x.pdf", rows)
    assert entries[2]["summaryTitle"] == _ORTHO + "C"


def test_the_title_call_reads_the_facility_from_the_image_or_omits_it():
    """The prompt half, which cannot be tested without a model: the call that wrote 38 of the 45
    garbled facilities measured is told to read the facility from the image, and to leave it out
    rather than write letters it cannot read as words. Its image instruction names it too."""
    assert "Read the facility from the page IMAGE" in se.TITLE_PROMPT
    assert "omit the FACILITY rather than write a fragment or a guess" in se.TITLE_PROMPT
    assert "or the facility's name" in se._TITLE_IMAGE_INSTRUCTION


def test_the_audit_never_writes_a_garbled_name_into_the_title():
    """The audit is text-only, so it sees the logo as broken letters. It may still correct a
    spelling - reviewers kept its re-spellings about as often as not - but never into non-words."""
    from app.services.summary_verify import VERIFY_PROMPT

    assert "must read as a name or as real words" in VERIFY_PROMPT
    assert "leave the title's name as it is" in VERIFY_PROMPT


# --- one entry per visit: a doctor's category 1 documents on one date become one entry ----------
def _entry(title, text, date="02/04/2026"):
    return {"summaryDate": date, "summaryTitle": title, "summaryText": text}


_PR2 = "JANE ROE, N.P. VALLEY CLINIC. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)"
_SLIP = "JANE ROE, N.P. VALLEY CLINIC. WORK STATUS"


def test_a_same_visit_work_status_slip_folds_into_its_pr2():
    """DEMONSTRATES the fold: the reviewers want one entry per visit, the PR-2 giving the header."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain. **Work Status**: Full duty."),
        _entry(_SLIP, "**Work Status**: Full duty."),
    ]
    out = se.fold_record_entries(entries, ["1", "1"], "summaryTitle")
    assert [e["summaryTitle"] for e in out] == [_PR2]
    assert out[0]["summaryText"] == "**Diagnoses**: strain. **Work Status**: Full duty."


def test_a_pr2_without_a_work_status_point_takes_the_slips_text():
    """DEMONSTRATES that folding never loses the work status: it is appended when the PR-2 has none."""
    entries = [_entry(_PR2, "**Diagnoses**: strain."), _entry(_SLIP, "**Work Status**: Modified.")]
    out = se.fold_record_entries(entries, ["1", "1"], "summaryTitle")
    assert [e["summaryTitle"] for e in out] == [_PR2]
    assert "**Diagnoses**: strain." in out[0]["summaryText"]
    assert "**Work Status**: Modified." in out[0]["summaryText"]


@pytest.mark.parametrize(
    ("slip", "date", "categories"),
    [
        ("JOHN DOE, M.D. OTHER CLINIC. WORK STATUS", "02/04/2026", ["1", "1"]),  # another doctor
        (_SLIP, "03/11/2026", ["1", "1"]),  # another visit
        (_SLIP, "02/04/2026", ["1", "3"]),  # filed a diagnostic study, which never folds
    ],
)
def test_a_slip_from_another_doctor_or_visit_stays_its_own_entry(slip, date, categories):
    """GUARD on the reviewers' own limit: the same doctor and the same date - or no fold."""
    entries = [_entry(_PR2, "**Work Status**: Full duty."), _entry(slip, "x", date=date)]
    assert se.fold_record_entries(entries, categories, "summaryTitle") == entries


_NOTE = "JANE ROE, N.P. VALLEY CLINIC. PROGRESS NOTE"


def test_a_pr2_form_and_the_visits_progress_note_become_one_entry():
    """DEMONSTRATES the Camarillo shape Adam Flake called a duplicate on 2026-09-24: a short PR-2
    form and the full progress note of the same visit. One entry, headed by the PR-2, carrying the
    fuller body and every section only the form states."""
    note = "**Subjective**: neck pain. **Diagnoses**: strain. **Treatment Plan**: PT."
    form = "**Work Status**: Modified duty."
    out = se.fold_record_entries(
        [_entry(_NOTE, note), _entry(_PR2, form)], ["1", "1"], "summaryTitle"
    )
    assert [e["summaryTitle"] for e in out] == [_PR2]
    assert out[0]["summaryText"] == f"{note} {form}"


def test_two_same_day_notes_by_one_doctor_keep_every_section():
    """Two category 1 notes, no PR-2: headed by the fuller one, no section lost."""
    long_note = "**Subjective**: pain. **Diagnoses**: strain. **Physical Examination**: tender."
    short_note = "**Diagnoses**: strain. **Treatment Plan**: PT twice weekly."
    out = se.fold_record_entries(
        [_entry(_NOTE, short_note), _entry(_NOTE + " ADDENDUM", long_note)],
        ["1", "1"],
        "summaryTitle",
    )
    assert len(out) == 1
    assert out[0]["summaryTitle"] == _NOTE + " ADDENDUM"
    assert out[0]["summaryText"] == f"{long_note} **Treatment Plan**: PT twice weekly."


def test_both_export_renderers_fold_the_same_entries():
    """The Word and PDF lists go through one record-level pass, so they list the same entries."""
    from types import SimpleNamespace

    from app.api.documents import _record_pass

    summaries = [
        SimpleNamespace(row_category="1", edited_title=None),
        SimpleNamespace(row_category="1", edited_title=None),
    ]
    word = [_entry(_PR2, "**Work Status**: a."), _entry(_SLIP, "b")]
    pdf = [{**e, "linkTitle": e.pop("summaryTitle")} for e in (dict(x) for x in word)]
    assert len(_record_pass(word, summaries, "summaryTitle")) == 1
    assert len(_record_pass(pdf, summaries, "linkTitle")) == 1


# --- the two title paths that could still overflow varchar(512) -------------------------------


def _decorated_len(title: str) -> int:
    """Widest decoration the engine adds to a stored title."""
    return len(f"[ManualCheck] {title} [Diagnostic Study] (Pages 9999-9999)")


def test_an_over_long_row_title_cannot_overflow_the_column(monkeypatch):
    """DEMONSTRATES the bug, and asserts the PROPERTY rather than the new constant, so it fails on
    origin/main for the real reason: the decorated title is longer than the column.

    `_usable_title` bounds the value from the TITLE call - that is its whole reason for existing,
    after an over-long title "exceeded summaries.title (varchar 512), Postgres refused the row, and
    the per-row commit killed a 124-row job at row 109". Its FALLBACK branch had no length test.
    `row["title"]` is a review_rows.title varchar(512) stored verbatim, so a 500-character
    segmentation title plus the decoration is over the limit again - and the worker's persist sits
    OUTSIDE the per-row try/except, so that DataError kills the whole job rather than one row.
    """
    kept = se._usable_title("unusable prose " * 40, "A" * 500)
    assert _decorated_len(kept) <= 512


def test_a_row_title_that_fits_is_not_truncated():
    """GUARDS against cutting a normal header: only an over-long one is bounded."""
    normal = "SAMPLE, M.D. ACME CLINIC. PROGRESS REPORT."
    assert se._usable_title("   ", normal) == normal


def test_a_generated_title_at_its_limit_still_fits_the_column():
    """The two bounds have to be consistent, or one of them is decoration."""
    widest = "A" * se.MAX_GENERATED_TITLE
    assert se._usable_title(widest, "FALLBACK") == widest
    assert _decorated_len(widest) <= 512


def test_an_over_long_audited_title_is_not_stored(monkeypatch):
    """DEMONSTRATES the second hole, through summarize_row - which is the only place it shows.

    `_usable_title` was never APPLIED to the audit's title, so a unit test on it cannot show this.
    `verify_summary`'s schema declares a plain {"type": "string"} with no maxLength - and Gemini
    ignores maxLength anyway - and the result is written to verified_title, the sibling varchar(512)
    the original guard never covered. On origin/main this stores a ~600-character title.

    Rejected rather than truncated: an unusable correction resolves to the current title, so no
    verifiedTitle is stored - the same remedy a rejected BODY rewrite gets.
    """
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("Source text", _clean(pages)),
    )
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Summary body",
            "fixed_title": "X" * 600,
            "issues": [{"type": "unsupported", "detail": "d"}],
            "ok": True,
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedTitle"] is None or _decorated_len(out["verifiedTitle"]) <= 512
    # The issues are still reported, so the reviewer sees the audit ran.
    assert out["verifyIssues"]


def test_a_usable_audited_title_still_comes_through(monkeypatch):
    """GUARDS the other direction: bounding the audit must not discard a real correction."""
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("Source text", _clean(pages)),
    )
    # No date and no spaced dash in it: neither survives into a title (`without_dates`,
    # `without_dashes`).
    corrected = "PROGRESS NOTE, DR SMITH."
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Summary body",
            "fixed_title": corrected,
            "issues": [{"type": "wrong_date", "detail": "d"}],
            "ok": True,
        },
    )

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verifiedTitle"] is not None
    assert corrected in out["verifiedTitle"]


# #216: the catch-all was getting the MINIMAL preamble - the same one as category 10 - and it is the
# one category selected for misfiled clinical content. 100 seeds `summarize_default = False`, so a
# row there is unchecked unless a reviewer deliberately ticks it, which they do when the content is
# worth summarizing. Measured 2026-09-02: 16 of 1,834 rows at 100 are ticked (0.9%) and 141
# summaries have been produced there - so the population that reaches the summarizer at 100 is
# selected FOR being clinical, and received none of the clinical instructions.
def test_the_catch_all_keeps_the_content_a_reviewer_ticked_it_for():
    """Withholding a block requires knowing what the documents contain. 100 is the one category
    about which nothing can be said, so it takes the default-INCLUDE path for the CONTENT rules."""
    catch_all = se.build_preamble("100")
    for block in (
        "Do NOT infer",
        "Report positive and abnormal findings",  # an H&P has been found at 100
        "verdict IS the content",  # so has a misfiled diagnostic study
        "review of earlier medical records",  # excerpt wrappers land here by rule (#229)
        "ONE continuous paragraph",
        "ordinary sentence case",
    ):
        assert block in catch_all, block
    # ...but NOT the deposition format, which contradicts the paragraph rule - not a transcript.
    assert "one line per transcript page" not in catch_all


def test_the_catch_all_is_not_instructed_about_measurements_and_that_is_deliberate():
    """The scope question #216 reserves, kept OUT of this change rather than answered by it.

    Splitting the `exam` flag is what makes that possible: one flag used to gate normal-findings and
    the three measurement blocks together, so the catch-all could not have the first without the
    other three. Instructing 100 about vitals, pain scales and range of motion is a scope change for
    a reviewer to weigh, and it is not needed to stop a normal finding being dropped.

    So 100 and an unrecognised id are deliberately NOT identical. They differ by exactly these three
    blocks, and an unknown id keeps them because default-INCLUDE for a brand-new category is a
    separate policy with its own reasoning.
    """
    catch_all = se.build_preamble("100")
    unknown = se.build_preamble("777")

    for measurement in ("height or weight", "For pain, give frequency", "Range of motion"):
        assert measurement not in catch_all, measurement
        assert measurement in unknown, measurement
    assert catch_all != unknown
    # Nothing ELSE separates them: strip the EXAMINATION blocks from the unknown id and they agree,
    # so a future block added to the default-INCLUDE path still reaches the catch-all without anyone
    # remembering to add it. The list grew on 2026-12-22 with three more blocks that take the same
    # `measurements` gate for the same reason - they are rules about an examination and about an
    # encounter that documents one - which leaves the scope question this test reserves untouched.
    stripped = unknown
    for block in (
        se._C_VITALS,
        se._C_PAIN,
        se._C_RANGE_OF_MOTION,
        se._C_VISIT_DETAILS,
        se._C_PERMANENT_AND_STATIONARY,
        se._C_EACH_SIDE,
        se._C_PRIOR_AND_STUDIES,
        se._C_WORK_STATUS,
    ):
        stripped = stripped.replace(block, "")
    assert stripped == catch_all


def test_no_other_category_is_disturbed_by_the_catch_all_change():
    """The whole risk here is over-reach: every other id earns its reduced preamble because
    its documents structurally cannot contain the withheld thing, and those must not move."""
    # A laboratory result still has no examination, pain scale or joint.
    lab = se.build_preamble("14")
    for absent in ("Range of motion", "For pain, give frequency", "height or weight"):
        assert absent not in lab, absent
    assert "verdict IS the content" in lab
    # An authorization request keeps the minimal preamble - the one category 100 used to share.
    rfa = se.build_preamble("10")
    for absent in (
        "Report positive and abnormal findings",
        "verdict IS the content",
        "review of earlier medical records",
        "Range of motion",
    ):
        assert absent not in rfa, absent
    # A treating report still gets the exam blocks and not the verdict rule.
    treating = se.build_preamble("1")
    assert "Range of motion" in treating
    assert "verdict IS the content" not in treating
    # And 15 keeps the minimal preamble it was deliberately given (see _KNOWN_CATEGORIES) - the
    # same as 10's but for the form's request and response section, which only an authorization
    # request prints.
    assert se.build_preamble("15") == rfa.replace(se._C_RFA_REQUEST, "").replace(
        se._C_RFA_RESPONSE, ""
    )


def test_every_catalog_category_is_registered_in_the_preamble_sets():
    """WHEN the catalog ships a category, THE SYSTEM SHALL choose its preamble deliberately.

    THE GUARD THIS FILE WAS MISSING. `_KNOWN_CATEGORIES`'s own comment is "Every id the catalog
    ships", and `build_preamble` withholds blocks only from a KNOWN id - so an id absent from the
    set silently takes the default written for a category that does not exist yet.

    That is exactly how category 16 shipped: the constant, the guarded migration, the prompt and
    the classification rule all landed together, and this set was the one place a new category has
    to be named by hand with nothing checking that it was. Category 15, added the same way five
    weeks earlier, DID include this edit - so the omission was invisible by comparison too.
    """
    from app.services.taxonomy import CATEGORIES

    missing = sorted(set(CATEGORIES) - se._KNOWN_CATEGORIES, key=int)
    assert not missing, (
        f"catalog categories missing from _KNOWN_CATEGORIES: {missing}. Each one silently receives "
        "the every-block default meant for an id the catalog does not ship - pick its blocks in "
        "summarize_engine and say why, as categories 15 and 16 do."
    )


def test_the_two_embedded_review_category_sets_agree():
    """WHEN a category hosts an embedded records review, THE SYSTEM SHALL give it the rule AND the
    data - which takes two modules agreeing.

    The feature is split across three consumers and TWO independently-declared frozensets:

        summarize_engine._EMBEDDED_REVIEW_CATEGORIES   the rule (`_C_EMBEDDED_REVIEW` in the
                                                       preamble) and the standalone-studies list
        worker.tasks._EMBEDDED_REVIEW_HOSTS            the embedded_review_pages seeded onto the row

    They answer subtly different questions - "whose prompt mentions a review" against "what a review
    sits inside" - which is why they are not collapsed into one. But the feature only works when
    they agree, and it fails silently in BOTH directions:

      rule without data   the model is instructed about a list it is never handed. This is not
                          hypothetical - it is exactly what category 16 did before #272, where an
                          unregistered id took the default and got `_C_EMBEDDED_REVIEW` while
                          absent from `_EMBEDDED_REVIEW_CATEGORIES`.
      data without rule   the row carries embedded_review_pages and nothing tells the model what
                          to do with them.

    Neither shows up as an error, so this asserts the coupling instead.
    """
    from app.worker.tasks import _EMBEDDED_REVIEW_HOSTS

    assert se._EMBEDDED_REVIEW_CATEGORIES == _EMBEDDED_REVIEW_HOSTS, (
        "summarize_engine._EMBEDDED_REVIEW_CATEGORIES and worker.tasks._EMBEDDED_REVIEW_HOSTS have "
        "drifted. A category in the first but not the second is told about a studies list it never "
        "receives; one in the second but not the first is handed pages nothing instructs it to use."
    )


def test_a_discharge_summary_is_not_told_to_drop_a_reassuring_condition():
    """WHEN summarizing a discharge summary, THE SYSTEM SHALL not withhold an unremarkable one.

    The reviewers defined this category as two things and the first is the patient's condition at
    discharge. `_C_NORMAL_FINDINGS` instructs the model to omit anything "recorded as normal,
    negative, unremarkable, or within normal limits" whenever it is "describing an examination, a
    history, or a clinical assessment" - which a condition at discharge is - and its only carve-out
    is the verdict of a diagnostic study or a laboratory result, which a discharge summary is not.

    So while 16 was unregistered it received that block and was instructed to drop precisely the
    content the category exists to report. Most admissions end uneventfully, so that empties most
    of these summaries rather than trimming them.
    """
    preamble = se.build_preamble("16")
    assert se._C_NORMAL_FINDINGS not in preamble
    assert se._C_VERDICT not in preamble  # worded for a study or lab result; this is neither
    assert se._C_EMBEDDED_REVIEW not in preamble  # and it is never handed the studies list either
    # The minimal preamble, the same one category 15 was deliberately given.
    assert preamble == se.build_preamble("15")
    # And no longer byte-identical to an id the catalog does not ship, which is what it was.
    assert preamble != se.build_preamble("999")


def test_the_qme_prompt_asks_for_the_treatment_plan():
    """The senior reviewer, on a delivered record: "Initial evaluations are treating reports they
    should always include treatment plan, and so should AME/QME reports."

    It was not in the lettered list, so it was never asked for and never emitted - the mechanism
    this repo has measured before, that a point absent from the list is absent from the output
    however plainly the surrounding guidance implies it. And it WAS implied: the same prompt
    already says "Include the treatment summary too" in its narrative section, which the model
    does not follow the way it follows the list.

    "(if specified)" like every other point, NOT "always". The reported failure was that nothing
    asked for it; a stronger instruction risks inventing a plan the report does not state, which
    is the one thing a faithfulness pipeline must not do.
    """
    from app.services.prompts import prompts

    points = [
        line.strip()
        for line in prompts["category_13"].splitlines()
        if re.match(r"\s*[a-z]{1,2}[.)]\s", line)
    ]
    assert any("treatment plan" in point.lower() for point in points)
    # Still a conditional point, so a report that states none does not gain an invented one.
    plan = next(point for point in points if "treatment plan" in point.lower())
    assert "(if specified)" in plan


def test_the_discharge_prompt_carries_the_requirement_the_preamble_no_longer_states():
    """The other half of the same fix, and the reason the minimal preamble is safe.

    Category 15 states its own "ALWAYS report the determination, even when the request was
    approved" because `_C_VERDICT` is worded for studies and labs and could not carry it. Category
    16 is in the same position for the same reason, so the requirement is stated in its prompt
    rather than left to a shared block that would have to be reworded to reach it.
    """
    from app.services.prompts import prompts as code_prompts

    prompt = code_prompts["category_16"]
    assert "ALWAYS report the condition at discharge" in prompt
    assert "even when it is unremarkable" in prompt
    # The escapes have to resolve, or the model receives one run-on line. This caught a literal
    # backslash-n collapsing into a real newline mid-edit.
    assert "\\n" not in prompt
    assert prompt.count("\n") > 20


# The _page_dpi tests MOVED to tests/test_rasterise.py when that function was extracted into
# app/services/rasterise.py, so the shared rasteriser and its unit tests live together. They were
# moved unchanged; segmentation now renders through the same code on the vLLM path.


def _audit_returning(**over):
    """The post-#285 `verify_summary` shape: its failure paths carry `truncated` and the counts."""
    shape = {
        "fixed_text": "Summary body",
        "fixed_title": "Title - Dr",
        "issues": [],
        "ok": False,
        "truncated": False,
        "input_tokens": None,
        "output_tokens": None,
    }
    shape.update(over)
    return lambda *a, **k: shape


def test_the_caller_records_why_an_audit_did_not_complete(monkeypatch, caplog):
    """WHEN the audit does not complete, THE SYSTEM SHALL record the row and the reason.

    #285 put `truncated` and the token counts on EVERY `verify_summary` return path, for the stated
    reason that "the caller that most needs these numbers is the one handling a FAILURE". This
    caller read neither, so the three events `ok` False folds together - nothing to audit, the reply
    hit the cap, and something raised - stopped being distinguishable at the function boundary.

    `summary_verify` logs the cap case itself but names no ROW, so a production log could not say
    which summary shipped unaudited. `test_a_failed_audit_is_not_recorded_as_verified` above covers
    the stored outcome; this covers the CAUSE, which nothing persists.
    """
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", _audit_returning(truncated=True, output_tokens=8192))

    with caplog.at_level(logging.WARNING):
        out = se.summarize_row("/x.pdf", _row(start=12, end=19), prompt="P", verify=True)

    logged = " ".join(r.getMessage() for r in caplog.records if "audit" in r.getMessage())
    assert "12-19" in logged  # WHICH summary, the question summary_verify's own line cannot answer
    assert "truncated=True" in logged  # WHICH of the three events
    assert "8192" in logged  # and the evidence for it, rather than an unbacked assertion
    assert out["verified"] is False  # unchanged: the body still ships, unaudited


def test_a_completed_audit_logs_nothing(monkeypatch, caplog):
    """A GUARD - it passes on `origin/main` too, which logs nothing on either path.

    It is here because the warning is only worth reading while it stays rare: 3.1% of audited rows
    (box, 2026-09-10). Logging the success path as well would make it noise, which is how the review
    flag ended up on 79% of rows and stopped meaning anything.
    """
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", _audit_returning(ok=True))

    with caplog.at_level(logging.WARNING):
        se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert not [r for r in caplog.records if "audit did not complete" in r.getMessage()]


def test_the_caller_survives_an_audit_shape_without_the_new_keys(monkeypatch, caplog):
    """Guards the NEW code rather than demonstrating the old defect, though it fails on
    `origin/main` for the incidental reason that there is no log line there at all.

    Every other stub in this file predates #285 and returns the four original keys only. The new
    fields are read with `.get()` for that reason - a provider path or a test double that has not
    caught up must degrade to "reason unknown" rather than raising inside the summarize loop, which
    would turn a diagnostic into a lost row. Switching either read to `[...]` fails here.
    """
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda *a, **k: {
            "fixed_text": "Summary body",
            "fixed_title": "T",
            "issues": [],
            "ok": False,
        },
    )

    with caplog.at_level(logging.WARNING):
        out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert out["verified"] is False
    assert "truncated=None" in " ".join(r.getMessage() for r in caplog.records)


# --- A body cut off at the token cap is re-asked, not shipped half-written -----------------------
#
# Reported by a reviewer on a 74-page deposition: the summary "is getting cut off partway through
# even after redrafting twice", ending mid-clause. Re-drafting regenerates the body, so a cause that
# survives two re-drafts is a CEILING rather than a flake.
#
# `summary_max_output_tokens`' own comment records the same failure one category over, at the
# previous value: 2048 "cut long category-1 narratives off mid-sentence and the partial reply was
# stored as if it were finished". Raising it to 8192 moved the threshold instead of removing it, and
# it was sized against "the longest real NOTES" - while `human_baselines.json` puts category 9's
# delivered length at a 27,758-character median and a 39,382-character p90.


def _truncating_body(monkeypatch, replies, multiplier="2.0"):
    """Drive summarize_row with a scripted sequence of BODY replies.

    `replies` is a list of (text, truncated) consumed in order by the body calls; the title call is
    answered separately and never consumes one. Returns the list of recorded body calls, so a test
    can assert BOTH how many were made and what cap each carried - "it retried" and "it retried at a
    wider cap" are different claims and the second is the one that matters.
    """
    body_calls = []
    pending = list(replies)

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if system_msg == se.TITLE_PROMPT:
            return "Progress Note - Dr Smith", False
        body_calls.append({"model": model, "cap": max_output_tokens})
        return pending.pop(0)

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setenv("SUMMARY_TRUNCATION_RETRY_MULTIPLIER", multiplier)
    get_settings.cache_clear()
    return body_calls


def test_a_truncated_body_is_re_asked_at_a_wider_cap(monkeypatch):
    """The reviewer's case: a half summary is re-asked and the fuller reply is what ships.

    The second cap is asserted explicitly. Re-asking at the SAME budget would be a pure re-roll -
    the model would be as free to stop in the same place - so the widening IS the mechanism.
    """
    calls = _truncating_body(
        monkeypatch,
        [("On pages 4 to 6, denied that", True), ("the fuller second reply. " * 200, False)],
    )
    try:
        out = se.summarize_row("/x.pdf", _row(), prompt="P")
    finally:
        get_settings.cache_clear()

    assert len(calls) == 2
    assert calls[0]["cap"] == 8192
    assert calls[1]["cap"] == 16384
    assert out["summaryText"].startswith("the fuller second reply")
    assert len(out["summaryText"]) > 4000
    assert out["truncated"] is False


EMPTY_REPLIES = ["", "   "]


@pytest.mark.parametrize("empty_reply", EMPTY_REPLIES)
def test_an_empty_wider_re_ask_keeps_the_truncated_body(monkeypatch, caplog, empty_reply):
    """WHEN the wider re-ask comes back empty but reports itself FINISHED, THE SYSTEM SHALL keep
    the truncated body.

    Without the emptiness check `not still_truncated` accepts it, so the usable partial body is
    discarded and NOTHING ships - worse than the truncation this function exists to fix.

    The asymmetry is what makes it an oversight rather than a trade: empty-AND-truncated was
    already safe, because len("") > len(partial) is False. Only the finished arm let it through.

    Reachable rather than theoretical - both providers normalise a missing reply to "" and never
    None, and neither sets `truncated` unless the finish reason says so, so a safety block or a
    model that simply stops lands exactly here.
    """
    partial = "On pages 1 to 4, the witness described the collision."
    calls = _truncating_body(monkeypatch, [(partial, True), (empty_reply, False)])

    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert out["summaryText"] == partial
    assert len(calls) == 2  # it DID re-ask; it refused the answer
    assert "came back empty" in caplog.text


def test_a_shorter_but_real_wider_re_ask_is_still_kept(monkeypatch):
    """The guard is emptiness, NOT length. A finished reply shorter than the partial is the case
    the preference order already decided in its favour, and must not be caught by the new check."""
    long_partial = "On pages 1 to 9, a long partial that was cut off mid-"
    _truncating_body(monkeypatch, [(long_partial, True), ("Short but complete.", False)])

    out = se.summarize_row("/x.pdf", _row(), prompt="P")

    assert out["summaryText"] == "Short but complete."


def test_a_complete_body_is_never_re_asked(monkeypatch):
    """GUARD, and it is the cost argument: the retry must be free on a row that finished.

    97% of rows are this case, so a retry that fired unconditionally would double the most expensive
    stage in the pipeline to fix a minority.
    """
    calls = _truncating_body(monkeypatch, [("Summary body", False)])
    try:
        se.summarize_row("/x.pdf", _row(), prompt="P")
    finally:
        get_settings.cache_clear()
    assert len(calls) == 1


def test_a_finished_retry_wins_even_when_it_is_shorter(monkeypatch):
    """Preference order: a reply that FINISHED beats one that did not, length notwithstanding.

    For a deposition that is the substantive choice rather than a tidy one - a complete summary
    covers every transcript page tersely, while a longer truncated one covers the opening pages and
    silently abandons the rest. A reviewer navigating testimony needs the whole span.
    """
    calls = _truncating_body(
        monkeypatch,
        [("first attempt. " * 300, True), ("second attempt. " * 50, False)],
    )
    try:
        out = se.summarize_row("/x.pdf", _row(), prompt="P")
    finally:
        get_settings.cache_clear()
    assert len(calls) == 2
    assert out["summaryText"].startswith("second attempt")
    assert out["truncated"] is False


def test_between_two_truncated_replies_the_longer_one_is_kept(monkeypatch):
    """A retry that ALSO hits the cap still wins when it got further through the transcript."""
    calls = _truncating_body(
        monkeypatch,
        [("first attempt. " * 60, True), ("second attempt. " * 400, True)],
    )
    try:
        out = se.summarize_row("/x.pdf", _row(), prompt="P")
    finally:
        get_settings.cache_clear()
    assert len(calls) == 2
    assert out["summaryText"].startswith("second attempt")
    # Still flagged: the row really is incomplete, and saying otherwise would be the defect again.
    assert out["truncated"] is True


def test_a_shorter_truncated_retry_is_discarded(monkeypatch):
    """Model variance must not make the delivered summary WORSE than the first attempt."""
    calls = _truncating_body(
        monkeypatch,
        [("first attempt. " * 400, True), ("second attempt. " * 10, True)],
    )
    try:
        out = se.summarize_row("/x.pdf", _row(), prompt="P")
    finally:
        get_settings.cache_clear()
    assert len(calls) == 2
    assert out["summaryText"].startswith("first attempt")


# VLLM_SUMMARY_TRUNCATION_MODEL: on vLLM a cut-off body is re-asked on the named model instead of
# the model that was cut off. Measured 2026-10-20: the summary adapter hit the cap on 13 of 220
# exam bodies, 12 of them loops, the base model on none (config.vllm_summary_truncation_model).
_LOOP = ("the patient reports pain. " * 400, True)
_FINISHED = ("Low back pain after a fall; physical therapy was recommended.", False)


def _truncation_model_on(monkeypatch, backend, name):
    settings = get_settings()
    monkeypatch.setattr(settings, "llm_backend", backend)
    monkeypatch.setattr(settings, "llm_backend_overrides", "")
    monkeypatch.setattr(settings, "vllm_summary_truncation_model", name)


def test_on_our_model_a_cut_off_body_is_re_asked_on_the_truncation_model(monkeypatch):
    """WHEN summarize runs on vLLM and VLLM_SUMMARY_TRUNCATION_MODEL is set, THE SYSTEM SHALL re-ask
    a cut-off body on that model, ship its finished reply, and name it as the row's model."""
    calls = _truncating_body(monkeypatch, [_LOOP, _FINISHED])
    _truncation_model_on(monkeypatch, "vllm", "base-model")
    try:
        out = se.summarize_row("/x.pdf", _row(), model="adapter", prompt="P")
    finally:
        get_settings.cache_clear()

    assert [c["model"] for c in calls] == ["adapter", "base-model"]
    assert calls[1]["cap"] == 16384, "the re-ask keeps the wider cap"
    assert out["summaryText"].startswith("Low back pain")
    assert out["truncated"] is False
    assert out["model"] == "base-model"


@pytest.mark.parametrize(("backend", "name"), [("vllm", ""), ("gemini", "base-model")])
def test_without_the_setting_or_off_vllm_the_same_model_is_re_asked(monkeypatch, backend, name):
    """GUARD: empty, or summarize not on vLLM, is exactly the old behaviour - the same model again."""
    calls = _truncating_body(monkeypatch, [_LOOP, _FINISHED])
    _truncation_model_on(monkeypatch, backend, name)
    try:
        out = se.summarize_row("/x.pdf", _row(), model="adapter", prompt="P")
    finally:
        get_settings.cache_clear()

    assert [c["model"] for c in calls] == ["adapter", "adapter"]
    assert out["model"] == "adapter"


def test_a_discarded_re_ask_keeps_the_cut_off_models_name(monkeypatch):
    """Provenance follows the text: when the re-ask on the other model is discarded (here a shorter
    reply that is also cut off), the row still names the model that wrote what ships."""
    calls = _truncating_body(monkeypatch, [_LOOP, ("short and cut", True)])
    _truncation_model_on(monkeypatch, "vllm", "base-model")
    try:
        out = se.summarize_row("/x.pdf", _row(), model="adapter", prompt="P")
    finally:
        get_settings.cache_clear()

    assert len(calls) == 2
    assert out["summaryText"].startswith("the patient reports pain")
    assert out["model"] == "adapter"


def test_a_failing_re_ask_keeps_the_truncated_body(monkeypatch):
    """A partial summary beats losing the row.

    The re-ask is an improvement attempt on a body we already hold, so letting it raise would turn a
    degraded row into a failed job - strictly worse for the reviewer than the thing being fixed.
    """
    body_calls = []

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if system_msg == se.TITLE_PROMPT:
            return "Progress Note - Dr Smith", False
        body_calls.append(max_output_tokens)
        if len(body_calls) == 1:
            return "On pages 4 to 6, denied that", True
        raise RuntimeError("the wider re-ask blew up")

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("raw OCR text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setenv("SUMMARY_TRUNCATION_RETRY_MULTIPLIER", "2.0")
    get_settings.cache_clear()
    try:
        out = se.summarize_row("/x.pdf", _row(), prompt="P")
    finally:
        get_settings.cache_clear()

    assert body_calls == [8192, 16384]
    assert out["summaryText"].endswith("denied that")
    assert out["truncated"] is True


def test_the_re_ask_can_be_turned_off(monkeypatch):
    """1.0 is the escape hatch, and it restores today's behaviour exactly.

    An operator watching the token bill needs to be able to stop this from a box without a redeploy,
    which is why the multiplier is a setting and reaches a container through the compose anchor.
    """
    calls = _truncating_body(
        monkeypatch,
        [("On pages 4 to 6, denied that", True)],
        multiplier="1.0",
    )
    try:
        out = se.summarize_row("/x.pdf", _row(), prompt="P")
    finally:
        get_settings.cache_clear()
    assert len(calls) == 1
    assert out["truncated"] is True


# --- Separating "hit the cap" from "the model just stopped" ---------------------------------------
#
# Both deliver a half summary and only one is visible from the code. The provider reports the cap as
# `truncated`; a model that emits end-of-reply after four paragraphs of seventy reports
# `finish_reason=stop`, which is indistinguishable from a finished summary at every layer above.
# These pin the instrument that tells them apart. It logs and changes nothing.


def _marked_source(last_page):
    """Source text as `extract_pages_with_report(mark_pages=True)` writes it, one marker per page."""
    return "".join(f"Page {n}:\nsome testimony\n" for n in range(4, last_page + 1))


def _cited_through(last_page):
    """A deposition body in house form, three-page groups, stopping after `last_page`."""
    return "".join(
        f"On pages {n} to {n + 2}, the witness answered questions.\n\n"
        for n in range(4, last_page - 1, 3)
    )


def test_a_deposition_that_abandons_the_transcript_is_logged(caplog):
    """The reviewer's shape: cites through page 15 of a transcript running to 77."""
    with caplog.at_level(logging.WARNING, logger="app.services.summarize_engine"):
        se._log_incomplete_deposition(
            _cited_through(15), _marked_source(77), _row(start=58, end=131)
        )
    assert "cites through page 15 of 77" in caplog.text
    assert "covers part of the transcript" in caplog.text


def test_a_deposition_that_reaches_the_end_is_not_logged(caplog):
    """GUARD. A transcript legitimately closes on exhibits and signatures, so the floor is half -
    this must not fire on a body that merely stops a few pages short."""
    with caplog.at_level(logging.WARNING, logger="app.services.summarize_engine"):
        se._log_incomplete_deposition(
            _cited_through(70), _marked_source(77), _row(start=58, end=131)
        )
    assert caplog.text == ""


def test_the_check_is_silent_when_there_is_nothing_to_compare(caplog):
    """GUARD. Unmarked source or an uncited body means no signal, not a warning and not a crash.

    Reached for real: `mark_pages` is False for every non-deposition, and a deposition whose page
    offset could not be established still gets markers but may produce a body with no citations.
    """
    with caplog.at_level(logging.WARNING, logger="app.services.summarize_engine"):
        se._log_incomplete_deposition(
            "A plain summary with no citations.", _marked_source(77), _row()
        )
        se._log_incomplete_deposition(_cited_through(15), "unmarked source text", _row())
        se._log_incomplete_deposition("", "", _row())
    assert caplog.text == ""


def test_a_repeated_label_with_different_text_is_kept_beside_it():
    """DEMONSTRATES finding B of the re-review: a slip whose work status differs from the PR-2's is
    carried into the entry, not dropped because the label already exists."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain. **Work Status**: Modified duty."),
        _entry(_SLIP, "**Work Status**: Off work until 03/16/2026."),
    ]
    out = se.fold_record_entries(entries, ["1", "1"], "summaryTitle")
    assert len(out) == 1
    assert "Modified duty." in out[0]["summaryText"]
    assert "Off work until 03/16/2026." in out[0]["summaryText"]


def test_unlabelled_text_is_carried_into_the_entry():
    """DEMONSTRATES finding C of the re-review: a note written without labels is not skipped."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain. **Work Status**: Modified duty."),
        _entry(_NOTE, "Patient reports new numbness in the left hand."),
    ]
    out = se.fold_record_entries(entries, ["1", "1"], "summaryTitle")
    assert len(out) == 1
    assert "new numbness in the left hand" in out[0]["summaryText"]


def test_the_same_section_is_not_repeated_whatever_its_case():
    """GUARD: only text the kept body already says is dropped, compared without case or spacing."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain. **Work Status**: Modified duty."),
        _entry(_SLIP, "**Work status**: modified duty"),
    ]
    out = se.fold_record_entries(entries, ["1", "1"], "summaryTitle")
    assert out[0]["summaryText"] == "**Diagnoses**: strain. **Work Status**: Modified duty."


def test_two_doctors_with_one_suffix_do_not_share_a_visit():
    """GUARD on finding 4 of Adrian's review: SMITH JR.'s slip is not folded into DAVIS JR.'s PR-2,
    so neither doctor's work status is lost."""
    smith = "JOHN SMITH JR., M.D. VALLEY CLINIC. WORK STATUS"
    davis = "JOHN DAVIS JR., M.D. VALLEY CLINIC. PROGRESS REPORT (PR-2)"
    entries = [
        _entry(smith, "**Work Status**: Off work until 03/16/2026."),
        _entry(davis, "**Diagnoses**: Strain. **Work Status**: Modified duty."),
    ]
    titles = se.consistent_authors([e["summaryTitle"] for e in entries])
    entries = [{**e, "summaryTitle": t} for e, t in zip(entries, titles, strict=True)]
    out = se.fold_record_entries(entries, ["1", "1"], "summaryTitle")
    assert [e["summaryTitle"] for e in out] == [smith, davis]


def test_a_job_description_gets_the_minimal_preamble():
    """A job description describes a job, not a patient: "report positive and abnormal findings only"
    would strip the physical demands, which are the content. So 17 is registered with the minimal
    preamble 15 and 16 have, not the every-block default an unregistered id gets."""
    preamble = se.build_preamble("17")
    assert se._C_NORMAL_FINDINGS not in preamble
    assert preamble == se.build_preamble("16")
    assert preamble != se.build_preamble("999")


def test_the_deposition_checker_expects_the_grouping_the_prompt_asks_for():
    """GUARD: scripts/dev/verify_deposition_format.py still checked three-page steps after the prompt
    moved to ten (Adrian's review of #412), so it would have called every correct deposition wrong.
    Pinned to the prompt so the two cannot drift apart again."""
    import importlib.util
    from pathlib import Path

    from app.services import prompts

    path = Path(__file__).resolve().parents[1] / "scripts" / "dev" / "verify_deposition_format.py"
    spec = importlib.util.spec_from_file_location("verify_deposition_format", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    words = {3: "THREE", 10: "TEN"}
    assert f"GROUPS OF {words[module._GROUP_PAGES]}" in prompts.prompts["category_09"]
    assert f"GROUPS OF {words[module._GROUP_PAGES]}" in se.build_preamble("9")


# --- the author reads first-name-first, and a health system is named without its site -------------
# Reviewer feedback, 2026-10-01. All names here are invented.


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (
            "SMITH, JOHN PAUL III, M.D. KAISER PERMANENTE. URGENT CARE REPORT.",
            "JOHN PAUL SMITH III, M.D. KAISER PERMANENTE. URGENT CARE REPORT.",
        ),
        (
            "DOE, JANE, D.C. VALLEY CHIROPRACTIC. PROGRESS NOTE.",
            "JANE DOE, D.C. VALLEY CHIROPRACTIC. PROGRESS NOTE.",
        ),
        (
            "DE LA CRUZ, MARIA, P.T. COAST PHYSICAL THERAPY.",
            "MARIA DE LA CRUZ, P.T. COAST PHYSICAL THERAPY.",
        ),
        (
            "LEE, ANNA B., N.P. CITY CLINIC. FOLLOW-UP VISIT.",
            "ANNA B. LEE, N.P. CITY CLINIC. FOLLOW-UP VISIT.",
        ),
    ],
)
def test_a_surname_first_author_is_written_first_name_first(title, expected):
    assert se.tidy_title(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # already first-name-first
        "JANE DOE, M.D. CITY CLINIC. PROGRESS REPORT.",
        # a suffix after a comma is not a surname-first name
        "JOHN A SMITH, JR., M.D. CITY CLINIC. PROGRESS REPORT.",
        # a second credential or a degree in the middle slot
        "JANE DOE, M.D., PH.D. CITY CLINIC. CONSULTATION.",
        "JANE DOE, MPH, M.D. CITY CLINIC. CONSULTATION.",
        # no credential: "DOE, JANE" cannot be told from "DOE, D.C."
        "DOE, JANE. CITY CLINIC. PROGRESS NOTE.",
        # no author at all
        "CITY IMAGING. MRI OF THE LUMBAR SPINE WITHOUT CONTRAST.",
    ],
)
def test_an_author_already_in_order_or_ambiguous_is_left_alone(title):
    assert se.tidy_title(title) == title


# --- a credential between the surname and the given name ----------------------------------------
# A reviewer, 2026-12-11, on a title copied from a hospital system's "Surname RES, Given" signature:
# "Still an occasional issue where the name is Last name, First name". All names here are invented.


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (
            "WALKER RES, OWEN. CITY HOSPITAL. ORTHOPEDIC SURGERY IP PROGRESS NOTE",
            "OWEN WALKER, RES. CITY HOSPITAL. ORTHOPEDIC SURGERY IP PROGRESS NOTE",
        ),
        ("WALKER RESIDENT, OWEN. CITY HOSPITAL.", "OWEN WALKER, RESIDENT. CITY HOSPITAL."),
        (
            "WALKER MD, OWEN. CITY CLINIC. CONSULTATION",
            "OWEN WALKER, MD. CITY CLINIC. CONSULTATION",
        ),
        ("WALKER M.D., OWEN. CITY CLINIC.", "OWEN WALKER, M.D. CITY CLINIC."),
        ("DE LA CRUZ PA-C, MARIA. CITY CLINIC.", "MARIA DE LA CRUZ, PA-C. CITY CLINIC."),
        # a middle initial, whose period also ends the element
        ("WALKER RES, OWEN J. CITY HOSPITAL.", "OWEN J. WALKER, RES. CITY HOSPITAL."),
        ("WALKER RES, OWEN J. CITY HOSPITAL. NOTE", "OWEN J. WALKER, RES. CITY HOSPITAL. NOTE"),
        # a later comma in the title (a facility's site) does not hide the author's shape
        (
            "WALKER MD, OWEN. CITY CLINIC, WESTSIDE. PROGRESS NOTE",
            "OWEN WALKER, MD. CITY CLINIC, WESTSIDE. PROGRESS NOTE",
        ),
        # the author alone, and a stored title's decoration
        ("WALKER RN, ANNA", "ANNA WALKER, RN"),
        (
            "[ManualCheck] WALKER RES, OWEN. CITY HOSPITAL. NOTE (Pages 3-4)",
            "[ManualCheck] OWEN WALKER, RES. CITY HOSPITAL. NOTE (Pages 3-4)",
        ),
        ("WALKER RES, OWEN [Diagnostic Study]", "OWEN WALKER, RES [Diagnostic Study]"),
        # a title stored before titles were capitalised
        ("Walker Res, Owen. City Hospital. Note", "Owen Walker, Res. City Hospital. Note"),
    ],
)
def test_a_credential_after_the_surname_is_turned_first_name_first(title, expected):
    """DEMONSTRATES: "SURNAME CREDENTIAL, GIVEN" reads "GIVEN SURNAME, CREDENTIAL"."""
    assert se.tidy_title(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # a whole name before the credential: the comma starts a second credential, or another
        # name - either way not a surname to turn round
        "ANNA WALKER PT, OCS. CITY THERAPY. PT NOTE",
        "ANNA WALKER MD, OWEN. CITY CLINIC. CONSULTATION",
        # a second credential or a degree after the comma, not a given name
        "WALKER PT, OCS. CITY THERAPY. PT NOTE",
        "WALKER PT, MSPT. CITY THERAPY. PT NOTE",
        "WALKER PT, CHT. CITY THERAPY.",
        # not a credential before the comma
        "WALKER CLINIC, OWEN. NOTE",
        "KAISER PERMANENTE, WESTSIDE. PROGRESS NOTE",
        "CT, LUMBAR SPINE",
        # more than one given name, or the element going on after the initial: left as it came
        "WALKER RES, OWEN JAMES. CITY HOSPITAL. NOTE",
        "WALKER RES, OWEN J CITY HOSPITAL. NOTE",
        # already first-name-first
        "OWEN WALKER, RES. CITY HOSPITAL. NOTE",
    ],
)
def test_a_credential_after_the_surname_rule_leaves_other_titles_alone(title):
    """GUARD: every title here came out of `tidy_title` unchanged before the rule existed."""
    assert se.tidy_title(title) == title


def test_two_credentials_are_not_a_surname_and_a_given_name():
    """GUARD: "WALKER DO, MD." is a surname with two credentials, not a name to turn round.

    It sits apart from the list above because the house spelling now rewrites its credential
    (2026-12-29), so `tidy_title` no longer returns it untouched - but the AUTHOR is unchanged,
    which is what this rule is about."""
    assert se.tidy_title("WALKER DO, MD. CITY CLINIC.") == "WALKER DO, M.D. CITY CLINIC."


# --- a credential closing the name, and a credential in both places -----------------------------
# A reviewer, 2026-12-28, on two titles from one record: "<SURNAME>, <GIVEN> MD. <FACILITY>" and
# "<SURNAME> MD, <GIVEN> <MIDDLE>, M.D." - "Write names first-last with one credential." Neither
# reached the shapes above: the first has one comma, the second a credential in both places and a
# middle NAME where only an initial was allowed. All names here are invented.


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # the reported shapes
        ("WALKER, TIMOTHY MD. CITY HOSPITAL", "TIMOTHY WALKER, MD. CITY HOSPITAL"),
        ("WALKER MD, OWEN JAMES, M.D.", "OWEN JAMES WALKER, M.D."),
        # a middle initial, with and without its period
        ("WALKER, MARIA L. PT. CITY THERAPY", "MARIA L. WALKER, PT. CITY THERAPY"),
        ("WALKER MD, LINH T., M.D.", "LINH T. WALKER, M.D."),
        # the credential already spelled with periods, and a particled surname
        ("DE LA CRUZ, MARIA PA-C. CITY CLINIC", "MARIA DE LA CRUZ, PA-C. CITY CLINIC"),
        # the author alone, and the rest of the title carried through untouched
        ("WALKER, ANNA RN", "ANNA WALKER, RN"),
        (
            "WALKER, OWEN MD. CITY CLINIC, WESTSIDE. PROGRESS NOTE",
            "OWEN WALKER, MD. CITY CLINIC, WESTSIDE. PROGRESS NOTE",
        ),
    ],
)
def test_a_credential_closing_the_name_turns_it_first_name_first(title, expected):
    """DEMONSTRATES: a credential marks the end of the name, so the comma before it is the
    surname-first comma."""
    assert se.tidy_title(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # GUARD. No credential, so the comma proves nothing: "WALKER, OWEN" could be two people,
        # and "SMITH, JOHN" is how a records list writes one.
        "WALKER, OWEN. PROGRESS NOTE",
        "WALKER, OWEN JAMES. CITY HOSPITAL. NOTE",
        # GUARD. Already first-name-first: a whole name is not a surname.
        "ANNA WALKER, M.D. CITY CLINIC",
        "ANNA WALKER MD, OWEN JAMES, M.D.",
        # GUARD. A town and its state read as "<something>, <two letters>." and must not move.
        "SAN DIEGO, CA. CITY CLINIC",
        # GUARD. A facility with a site, which is the commonest second comma in a title.
        "CITY CLINIC, WESTSIDE. PROGRESS NOTE",
        # GUARD. A suffix is not a credential.
        "WALKER, OWEN A. JR. CITY CLINIC",
        # GUARD. Not a credential in the first slot either: a facility with a site reads the
        # same way round as the two-credential shape.
        "WALKER CLINIC, OWEN JAMES, M.D.",
        # GUARD. A suffix is not a given name, so there is nothing to put in front.
        "WALKER, JR MD. CITY CLINIC",
    ],
)
def test_a_credential_closing_the_name_leaves_other_titles_alone(title):
    """GUARD: every title here came out of `tidy_title` unchanged before the rule existed."""
    assert se.tidy_title(title) == title


# --- a surname-first author the RECORD proves is written first name first ------------------------
# The senior reviewer, 2026-11-10: "occasionally the names would be Last Name, First Name instead of
# First Name, Last Name". All names here are invented.
_PROOF = "JOHN A. SMITH, M.D. CITY CLINIC. PROGRESS REPORT."


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # a credential printed without the comma before it, which `_first_name_first` cannot read;
        # turned round, it is one of the provider's spellings and takes the record's fuller one
        (
            "SMITH, JOHN MD. CITY CLINIC. OFFICE VISIT.",
            "JOHN A. SMITH, MD. CITY CLINIC. OFFICE VISIT.",
        ),
        # no credential at all
        ("SMITH, JOHN. CITY CLINIC. PROGRESS NOTE.", "JOHN SMITH. CITY CLINIC. PROGRESS NOTE."),
        # a middle initial keeps its place, with its period
        ("SMITH, JOHN A. CITY CLINIC.", "JOHN A. SMITH. CITY CLINIC."),
        ("SMITH, JOHN A MD. CITY CLINIC.", "JOHN A. SMITH, MD. CITY CLINIC."),
        # the name alone
        ("SMITH, JOHN", "JOHN SMITH"),
    ],
)
def test_a_surname_first_author_the_record_names_first_name_first_is_turned_round(title, expected):
    # DEMONSTRATES: each of these reached the reviewer as printed.
    assert se.consistent_titles([title, _PROOF], ["1", "1"])[0] == expected


def test_the_turned_name_then_takes_the_records_one_spelling():
    # consistent_authors runs after it, so the turned name joins its provider's group
    titles = ["SMITH, JOHN, MD. CITY CLINIC.", _PROOF, "JOHN A. SMITH, MD. CITY CLINIC."]
    turned = se.consistent_titles(titles, ["1", "1", "1"])[0]
    assert turned.startswith("JOHN A. SMITH, M")


@pytest.mark.parametrize(
    "title",
    [
        # no proof: another person's name in the record
        "DOE, JANE. CITY CLINIC. PROGRESS NOTE.",
        # the same surname, a different first name is a different person
        "SMITH, JANE. CITY CLINIC. PROGRESS NOTE.",
        # a credential where the given name would be
        "SMITH, D.C. CITY CHIROPRACTIC.",
        # a suffix: left as printed
        "SMITH JR, JOHN. CITY CLINIC.",
        # not a name at all
        "CITY IMAGING. MRI OF THE LUMBAR SPINE WITHOUT CONTRAST.",
    ],
)
def test_without_the_records_proof_a_surname_first_title_is_left_alone(title):
    # GUARD: reviewers kept "X, Y" as it was 354 times where the record held no proof.
    assert se.first_name_first_in_record([title, _PROOF]) == [title, _PROOF]


def test_a_title_with_no_first_name_first_proof_anywhere_is_left_alone():
    # GUARD: one title alone proves nothing
    assert se.first_name_first_in_record(["SMITH, JOHN. CITY CLINIC."]) == [
        "SMITH, JOHN. CITY CLINIC."
    ]


def test_a_reviewer_edited_title_is_never_turned_but_its_name_counts_as_proof():
    # GUARD and DEMONSTRATES: "a reviewer's own edit is theirs", and it still proves the order
    titles = ["SMITH, JOHN MD. CITY CLINIC.", "JOHN SMITH, MD. CITY CLINIC."]
    assert se.first_name_first_in_record(titles, [True, False]) == titles
    assert se.first_name_first_in_record(titles, [False, True]) == [
        "JOHN SMITH, MD. CITY CLINIC.",
        "JOHN SMITH, MD. CITY CLINIC.",
    ]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # the reported title, with the letterhead's site and the stray wrapped letter
        (
            "JANE DOE, M.D. KAISER PERMANENTE HARBOR NO. MEDICAL OFFICE U. URGENT CARE REPORT.",
            "JANE DOE, M.D. KAISER PERMANENTE. URGENT CARE REPORT.",
        ),
        (
            "JANE DOE, M.D. KAISER PERMANENTE GARDEN MEDICAL OFFICES. PROGRESS REPORT (PR-2).",
            "JANE DOE, M.D. KAISER PERMANENTE. "
            "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2).",
        ),
        ("KAISER PERMANENTE SPINE CENTER. OFFICE VISIT.", "KAISER PERMANENTE. OFFICE VISIT."),
        (
            "KAISER PERMANENTE ON-THE-JOB REGIONAL BUSINESS UNIT. REQUEST FOR AUTHORIZATION.",
            "KAISER PERMANENTE. REQUEST FOR AUTHORIZATION.",
        ),
    ],
)
def test_a_health_system_is_named_without_its_site(title, expected):
    assert se.tidy_title(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # already the bare name; the next piece is a lab test, not a fragment
        "KAISER PERMANENTE. PTH, INTACT.",
        # the facility and the document type run together - the document type stays
        "KAISER PERMANENTE PROGRESS REPORT.",
        # the words after the name are the DOCUMENT's own name
        "Kaiser Permanente Release of Medical Information",
        # a one-site clinic keeps every word of its name
        "JANE DOE, M.D. VALLEY MEDICAL GROUP FONTANA. PROGRESS REPORT.",
    ],
)
def test_a_health_system_title_that_names_no_site_is_left_alone(title):
    assert se.tidy_title(title) == title


def test_tidy_title_keeps_the_manual_check_tag_where_it_was():
    title = "[ManualCheck] DOE, JANE, M.D. KAISER PERMANENTE FONTANA. OFFICE VISIT. (Pages 3-5)"
    assert se.tidy_author_and_facility(title) == (
        "[ManualCheck] JANE DOE, M.D. KAISER PERMANENTE. OFFICE VISIT. (Pages 3-5)"
    )


def test_a_generated_title_is_tidied_before_it_is_stored():
    stored = se._usable_title("DOE, JANE, M.D. KAISER PERMANENTE FONTANA. OFFICE VISIT.", "-")
    assert stored == "JANE DOE, M.D. KAISER PERMANENTE. OFFICE VISIT."


def test_presentable_title_tidies_a_stored_title_but_not_a_reviewer_typed_one():
    stored = "[ManualCheck] DOE, JANE, M.D. KAISER PERMANENTE FONTANA. OFFICE VISIT. (Pages 3-5)"
    assert se.presentable_title(stored) == "JANE DOE, M.D. KAISER PERMANENTE. OFFICE VISIT."
    typed = "DOE, JANE, M.D. KAISER PERMANENTE FONTANA. OFFICE VISIT."
    assert se.presentable_title(typed, reviewer_edited=True) == typed


# THE TITLE CALL SEES THE SIGNATURE PAGE. Reviewer feedback, 2026-10-02: two titles on one record
# carried a wrong author - a typed name under a signature drawn across it, which OCR read only as
# the tail of the surname, and a cursive signature OCR turned into letters while the printed name
# sat in the form's own physician field. The title call was text-only, so it could not read the
# first, and the prompt sent it to the signature block for the second.


def _title_call(monkeypatch, row, *, multimodal=True, raster=None):
    """Run summarize_row and return (contents the TITLE call was given, page ranges rasterised)."""
    captured, rasterised = {}, []

    def fake_generate(model, system_msg, contents, temperature, max_output_tokens=None):
        if system_msg == se.TITLE_PROMPT:
            captured["contents"] = contents
        return _fake_generate(model, system_msg, contents, temperature)

    def fake_raster(path, start, end, cap):
        rasterised.append((start, end, cap))
        if raster is not None:
            return raster(start, end, cap)
        return [f"IMG{start}"] if cap == 1 else ["BODYIMG"]

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("OCR BODY", _clean(pages)),
    )
    monkeypatch.setattr(se, "page_image_parts", fake_raster)
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    monkeypatch.setattr(se.get_settings(), "summary_multimodal", multimodal, raising=False)
    se.summarize_row("/x.pdf", row, prompt="P")
    return captured["contents"], rasterised


def test_the_title_call_is_given_the_first_and_last_page_images(monkeypatch):
    """DEMONSTRATES the fix: letterhead (first page) and signature block (last page), then the
    OCR text, then the instruction - and only those two pages, not the body's fifteen."""
    contents, rasterised = _title_call(monkeypatch, _row(start=4, end=9))

    assert contents[:2] == ["IMG4", "IMG9"]
    assert contents[2].text == se._OCR_TEXT_HEADER + "OCR BODY"
    assert contents[-1].text == se._TITLE_IMAGE_INSTRUCTION
    assert (4, 4, 1) in rasterised
    assert (9, 9, 1) in rasterised


def test_a_one_page_row_sends_its_page_once(monkeypatch):
    contents, _ = _title_call(monkeypatch, _row(start=7, end=7))
    images = [c for c in contents if isinstance(c, str)]
    assert images == ["IMG7"]


def test_the_title_stays_text_only_when_multimodal_is_off(monkeypatch):
    """GUARD - the same switch as the body: off means no images anywhere."""
    contents, rasterised = _title_call(monkeypatch, _row(start=4, end=9), multimodal=False)
    assert contents == "OCR BODY"
    assert rasterised == []


def test_a_rasterize_failure_costs_the_title_its_images_not_the_title(monkeypatch):
    """GUARD - a page that will not render degrades to the OCR text, exactly as the body does."""

    def raster(start, end, cap):
        if cap == 1:
            raise RuntimeError("poppler could not render the page")
        return ["BODYIMG"]

    contents, _ = _title_call(monkeypatch, _row(start=4, end=9), raster=raster)
    assert contents == "OCR BODY"


def test_the_title_prompt_reads_the_printed_name_never_the_signature():
    """DEMONSTRATES the prompt half. The old rule sent the model to "the signature block", which is
    where it copied OCR's reading of a cursive signature from."""
    prompt = se.TITLE_PROMPT
    assert "read from the signature block" not in prompt
    assert "PRINTED" in prompt
    assert "never transcribe the strokes of a signature" in prompt
    assert "omit the AUTHOR and its credentials rather than write a fragment" in prompt


# AN ILLEGIBLE DOCUMENT IS NOTED, NOT DROPPED. A reviewer marks the row category 18 and the summary
# reads only "Document was illegible." - nothing is read, rendered or sent to a model.


def _forbid(*_a, **_k):
    raise AssertionError("an illegible row must not be read, rendered or sent to a model")


def _illegible(monkeypatch, **over):
    monkeypatch.setattr(se, "extract_pages_with_report", _forbid)
    monkeypatch.setattr(se, "page_image_parts", _forbid)
    monkeypatch.setattr(se, "_generate", _forbid)
    monkeypatch.setattr(se, "verify_summary", _forbid)
    return se.summarize_row("/x.pdf", _row(category="18", **over))


def test_an_illegible_row_says_so_and_calls_no_model(monkeypatch):
    out = _illegible(monkeypatch, title="Progress Note", start=4, end=6)
    assert out["summaryText"] == se.ILLEGIBLE_SUMMARY == "Document was illegible."
    assert out["summaryTitle"] == "Progress Note (Pages 4-6)"
    assert out["model"] is None
    assert out["auditModel"] is None
    assert out["verified"] is False


def test_an_illegible_row_is_not_reported_as_a_failure(monkeypatch):
    """noticeOnly True would make the worker end the job needs_attention, and non-empty
    unreadablePages would make every summarize run delete and redo it."""
    out = _illegible(monkeypatch, title="Progress Note")
    assert out["noticeOnly"] is False
    assert out["unreadablePages"] == []


def test_an_untitled_illegible_row_is_named_by_its_pages(monkeypatch):
    out = _illegible(monkeypatch, title="-", start=7, end=9)
    assert out["summaryTitle"] == "Pages 7-9"


# Category 7 titles drop the state agency (reviewer feedback, 2026-10-05). Synthetic titles only.
_AGENCY = "STATE OF CALIFORNIA DIVISION OF WORKERS' COMPENSATION"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (
            f"{_AGENCY} WORKERS' COMPENSATION APPEALS BOARD. COMPROMISE AND RELEASE.",
            "WORKERS' COMPENSATION APPEALS BOARD. COMPROMISE AND RELEASE.",
        ),
        (
            "STATE OF CALIFORNIA, DEPARTMENT OF INDUSTRIAL RELATIONS, DIVISION OF WORKERS\u2019 "
            "COMPENSATION. APPLICATION FOR ADJUDICATION OF CLAIM.",
            "APPLICATION FOR ADJUDICATION OF CLAIM.",
        ),
        (
            f"EXAMPLE LEGAL GROUP. {_AGENCY}. ANSWER TO APPLICATION FOR ADJUDICATION OF CLAIM.",
            "EXAMPLE LEGAL GROUP. ANSWER TO APPLICATION FOR ADJUDICATION OF CLAIM.",
        ),
        (
            f"JANE DOE, ATTORNEY, {_AGENCY}: APPLICATION FOR ADJUDICATION OF CLAIM",
            "JANE DOE, ATTORNEY. APPLICATION FOR ADJUDICATION OF CLAIM",
        ),
        (
            f"JOHN ROE, EMPLOYEE, {_AGENCY}, WORKERS' COMPENSATION CLAIM FORM (DWC 1)",
            "JOHN ROE, EMPLOYEE. WORKERS' COMPENSATION CLAIM FORM (DWC 1)",
        ),
        (
            "DIVISION OF WORKERS\ufffd COMPENSATION. APPLICATION FOR ADJUDICATION OF CLAIM.",
            "APPLICATION FOR ADJUDICATION OF CLAIM.",
        ),
    ],
)
def test_a_workers_comp_title_loses_the_state_agency(title, expected):
    assert se.without_wc_agency(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        "WORKERS' COMPENSATION CLAIM FORM (DWC 1).",
        "WORKERS' COMPENSATION APPEALS BOARD. COMPROMISE AND RELEASE.",
        "JOHN SMITH, M.D. ACME CLINIC. PR-2.",
        f"{_AGENCY}.",
    ],
)
def test_a_title_the_rule_has_nothing_to_take_from_is_returned_as_is(title):
    """GUARD: a document type, the Board alone, an unrelated title, and a title that is ONLY the
    agency (never emptied) all come back byte for byte."""
    assert se.without_wc_agency(title) is title


def _agency_titled(monkeypatch, category):
    def generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if system_msg == se.TITLE_PROMPT:
            return f"{_AGENCY}. COMPROMISE AND RELEASE.", False
        return "Summary body", False

    monkeypatch.setattr(se, "extract_pages_with_report", _stub_extract)
    monkeypatch.setattr(se, "_generate", generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    return se.summarize_row("/x.pdf", _row(category=category), prompt="P")["summaryTitle"]


def test_a_category_7_summary_is_titled_without_the_agency(monkeypatch):
    title = _agency_titled(monkeypatch, "7")
    assert "STATE OF CALIFORNIA" not in title
    assert "COMPROMISE AND RELEASE" in title


def test_another_category_keeps_the_agency_in_its_title(monkeypatch):
    """GUARD: the reviewer asked about category 7 only, and 35 titles in other categories name the
    agency on the live box."""
    assert "STATE OF CALIFORNIA" in _agency_titled(monkeypatch, "2")


def test_a_category_7_audited_title_loses_the_agency_too(monkeypatch):
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "extract_pages_with_report", _stub_extract)
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Summary body",
            "fixed_title": f"{_AGENCY}. ANSWER TO APPLICATION FOR ADJUDICATION OF CLAIM.",
            "issues": [{"type": "wrong_title", "detail": "d"}],
            "ok": True,
        },
    )
    out = se.summarize_row("/x.pdf", _row(category="7"), prompt="P", verify=True)
    assert out["verifiedTitle"] is not None
    assert "STATE OF CALIFORNIA" not in out["verifiedTitle"]
    assert "ANSWER TO APPLICATION" in out["verifiedTitle"]


# The Application for Adjudication of Claim drops the Appeals Board too (reviewer feedback,
# 2026-10-09); every other category-7 title keeps it (#535). Synthetic names only.
_BOARD = "WORKERS' COMPENSATION APPEALS BOARD"
_APPLICATION = "APPLICATION FOR ADJUDICATION OF CLAIM"


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        (
            f"JANE DOE, ATTORNEY. {_AGENCY} {_BOARD}. {_APPLICATION}.",
            f"JANE DOE, ATTORNEY. {_APPLICATION}.",
        ),
        (f"JANE DOE, ESQ. {_BOARD}. {_APPLICATION}.", f"JANE DOE, ESQ. {_APPLICATION}."),
        (
            f"EXAMPLE LAW GROUP, P.C. {_BOARD}. {_APPLICATION}.",
            f"EXAMPLE LAW GROUP, P.C. {_APPLICATION}.",
        ),
        (f"JANE DOE, ATTORNEY, {_BOARD}, {_APPLICATION}", f"JANE DOE, ATTORNEY. {_APPLICATION}"),
        (f"{_BOARD}. AMENDED {_APPLICATION}.", f"AMENDED {_APPLICATION}."),
    ],
)
def test_an_application_for_adjudication_loses_the_board(title, expected):
    assert se.without_wc_agency(title) == expected


@pytest.mark.parametrize("board", [_BOARD, f"{_AGENCY} {_BOARD}", f"THE {_AGENCY}, {_BOARD}"])
def test_an_application_with_only_the_board_is_just_the_document_type(board):
    """No attorney named: the title is the document type alone - the Board is implied."""
    assert se.without_wc_agency(f"{board}. {_APPLICATION}.") == f"{_APPLICATION}."


@pytest.mark.parametrize(
    "title",
    [
        f"{_BOARD}. COMPROMISE AND RELEASE.",
        f"{_BOARD}. ANSWER TO {_APPLICATION}.",
        f"{_BOARD}. PROOF OF SERVICE OF {_APPLICATION}.",
        f"{_BOARD}. NOTICE OF HEARING.",
    ],
)
def test_every_other_category_7_title_keeps_the_board(title):
    """GUARD (#535): only the Application loses the Board. An Answer to it, or a proof of serving
    it, is a different document that names the Application as its object."""
    assert se.without_wc_agency(title) is title


def test_category_title_applies_to_category_7_only_and_keeps_the_tag():
    stored = f"[ManualCheck] {_BOARD}. {_APPLICATION}. (Pages 3-4)"
    assert se.category_title(stored, "7") == f"[ManualCheck] {_APPLICATION}. (Pages 3-4)"
    assert se.category_title(stored, "2") is stored
    assert se.category_title(stored, None) is stored


def test_a_category_7_application_is_generated_without_the_board(monkeypatch):
    def generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        if system_msg == se.TITLE_PROMPT:
            return f"JANE DOE, ATTORNEY. {_AGENCY} {_BOARD}. {_APPLICATION}.", False
        return "Summary body", False

    monkeypatch.setattr(se, "extract_pages_with_report", _stub_extract)
    monkeypatch.setattr(se, "_generate", generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    title = se.summarize_row("/x.pdf", _row(category="7"), prompt="P")["summaryTitle"]
    assert title.startswith(f"JANE DOE, ATTORNEY. {_APPLICATION}.")
    assert "APPEALS BOARD" not in title


def test_a_stored_title_is_delivered_under_its_category_rule():
    """DEMONSTRATES the export half: the category rule ran at generation only, so a title stored
    before it shipped kept the agency in every delivered document."""
    stored = f"[ManualCheck] JANE DOE, ATTORNEY. {_AGENCY} {_BOARD}. {_APPLICATION}. (Pages 3-4)"
    assert se.presentable_title(stored, category="7") == f"JANE DOE, ATTORNEY. {_APPLICATION}."
    assert _AGENCY in se.presentable_title(stored, category="1")


def test_a_reviewer_typed_application_title_is_never_rewritten():
    typed = f"{_BOARD}. {_APPLICATION}."
    assert se.presentable_title(typed, reviewer_edited=True, category="7") == typed


# The author's own practice is not a second facility (reviewer feedback, 2026-10-09). Synthetic
# names only.
@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("JOHN SMITH, M.D. JOHN SMITH MD, INC. OFFICE VISIT.", "JOHN SMITH, M.D. OFFICE VISIT."),
        ("JOHN SMITH, M.D. JOHN SMITH, M.D., INC. PR-2.", "JOHN SMITH, M.D. PR-2."),
        (
            "JOHN SMITH, D.C. JOHN SMITH DC APC. PROGRESS REPORT.",
            "JOHN SMITH, D.C. PROGRESS REPORT.",
        ),
        (
            "JOHN A. SMITH, M.D. J. SMITH, M.D., A MEDICAL CORPORATION. PR-2.",
            "JOHN A. SMITH, M.D. PR-2.",
        ),
        ("JOHN SMITH, M.D. SMITH MD INC. NURSE VISIT.", "JOHN SMITH, M.D. NURSE VISIT."),
        (
            "DR. JOHN SMITH, M.D. JOHN SMITH MD INC. OFFICE VISIT.",
            "DR. JOHN SMITH, M.D. OFFICE VISIT.",
        ),
        # the name repeated with no corporate word at all
        ("JOHN SMITH, M.D. JOHN SMITH, M.D. PROGRESS REPORT.", "JOHN SMITH, M.D. PROGRESS REPORT."),
        # a corporate word the element split cut off is dropped with the name
        ("JOHN SMITH, M.D. JOHN SMITH, M.D. INC. RFA.", "JOHN SMITH, M.D. RFA."),
        # a middle initial's period splits the facility too; it is judged whole
        (
            "JOHN A. SMITH, M.D. JOHN A. SMITH, M.D., INC. PROGRESS NOTE.",
            "JOHN A. SMITH, M.D. PROGRESS NOTE.",
        ),
        # surname-first is turned first, then the practice reads as the author's own
        ("SMITH, JOHN, M.D. JOHN SMITH MD INC. OFFICE VISIT.", "JOHN SMITH, M.D. OFFICE VISIT."),
        (
            "[ManualCheck] JOHN SMITH, M.D. JOHN SMITH MD INC. MRI. [Diagnostic Study] (Pages 4-6)",
            "[ManualCheck] JOHN SMITH, M.D. MRI. [Diagnostic Study] (Pages 4-6)",
        ),
    ],
)
def test_a_facility_that_is_the_authors_own_name_is_dropped(title, expected):
    assert se.tidy_author_and_facility(title) == expected


@pytest.mark.parametrize(
    "title",
    [
        # a named practice: words that are not the author's name
        "JOHN SMITH, M.D. JOHN SMITH ORTHOPEDIC GROUP. PR-2.",
        # a different person's practice, by first name, middle initial, suffix or surname
        "JOHN SMITH, M.D. JANE SMITH MD INC. PR-2.",
        "JOHN A. SMITH, M.D. JOHN B. SMITH MD INC. PR-2.",
        "JOHN SMITH JR., M.D. JOHN SMITH MD INC. PR-2.",
        "JANE ROE, P.A. JOHN SMITH MD INC. OFFICE VISIT.",
        # the same surname under another credential: not shown to be the same person
        "JOHN SMITH, D.C. SMITH MD INC. PROGRESS REPORT.",
        "JANE SMITH, P.A. SMITH MD INC. OFFICE VISIT.",
        # a practice named with a credential's period, split by the element cut
        "DR. JOHN SMITH, M.D. JOHN SMITH, M.D. MEDICAL GROUP. RFA.",
        "JOHN SMITH, M.D., QME. SMITH, M.D. A MEDICAL CORPORATION PRIMARY TREATING REPORT.",
        # no document type after it, so no certain facility
        "JOHN SMITH, M.D. JOHN SMITH MD INC.",
    ],
)
def test_a_practice_that_is_not_only_the_authors_name_is_kept(title):
    """GUARD: named practices, other people's corporations and uncertain shapes stay as they are."""
    assert se.tidy_author_and_facility(title) == title


def test_a_reviewer_typed_title_keeps_its_own_practice():
    typed = "JOHN SMITH, M.D. JOHN SMITH MD INC. OFFICE VISIT."
    assert se.presentable_title(typed, reviewer_edited=True) == typed
    assert se.presentable_title(typed) == "JOHN SMITH, M.D. OFFICE VISIT."


def test_category_7_asks_for_the_settlement_and_the_denials():
    prompt = se.prompts["category_07"]
    assert "### Compromise and Release ###" in prompt
    assert "Settlement" in prompt
    assert "### Answer to Application for Adjudication of Claim ###" in prompt
    assert "Denials" in prompt
    assert "never calculate an amount" in prompt


# ONE NAME PER CLINIC AND ONE NAME FOR A PR-2 (reviewer feedback, 2026-10-13). Synthetic names only.
_PR2_NAME = se.PR2_REPORT_TYPE


@pytest.mark.parametrize(
    ("facility", "expected"),
    [
        ("CONCENTRA OCCUPATIONAL MEDICAL CENTER", "CONCENTRA"),
        ("CONCENTRA MEDICAL CENTERS", "CONCENTRA"),
        ("CONCENTRA MEDICAL CENTER-SPRINGFIELD", "CONCENTRA"),
        # a town whose own name carries "OF", joined by a dash with or without spaces
        ("CONCENTRA MEDICAL CENTER-CITY OF SPRINGFIELD", "CONCENTRA"),
        ("CONCENTRA MEDICAL CENTER - CITY OF SPRINGFIELD", "CONCENTRA"),
        # a department, not a "history and physical"
        ("CONCENTRA PHYSICAL THERAPY", "CONCENTRA"),
        ("CONCENTRA", "CONCENTRA"),
    ],
)
def test_concentra_is_named_without_its_site(facility, expected):
    title = f"JANE ROE, M.D. {facility}. OFFICE VISIT."
    assert se.tidy_title(title) == f"JANE ROE, M.D. {expected}. OFFICE VISIT."


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        # after a dash, the LAST piece is the document type and is never cut; the spaced dash
        # stood for the period (`without_dashes`)
        (
            "JANE ROE, M.D. KAISER PERMANENTE - URGENT CARE.",
            "JANE ROE, M.D. KAISER PERMANENTE. URGENT CARE.",
        ),
        # a document named after the system, with "OF" in it
        (
            "KAISER PERMANENTE-RELEASE OF INFORMATION. LETTER.",
            "KAISER PERMANENTE-RELEASE OF INFORMATION. LETTER.",
        ),
        (
            "KAISER PERMANENTE - RELEASE OF INFORMATION. LETTER.",
            "KAISER PERMANENTE. RELEASE OF INFORMATION. LETTER.",
        ),
    ],
)
def test_a_dash_after_a_health_system_cuts_no_document(title, expected):
    """GUARD: relaxing "OF" for a town after a dash must not reach a document's own name."""
    assert se.tidy_title(title) == expected


def test_cutting_a_site_leaves_the_author_line_as_it_came():
    """DEMONSTRATES: the rejoin after a cut collapsed doubled separators across the WHOLE line, so a
    credential's comma in front of the system went too ("M.D., JANE ROE" read "M.D. JANE ROE")."""
    title = "JOHN DOE, M.D., JANE ROE, D.C. KAISER PERMANENTE FONTANA. OFFICE VISIT."
    assert se.tidy_title(title) == "JOHN DOE, M.D., JANE ROE, D.C. KAISER PERMANENTE. OFFICE VISIT."


@pytest.mark.parametrize(
    "document_type",
    [
        "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT",
        "PRIMARY TREATING PHYSICIAN\u2019S PROGRESS REPORT (PR-2)",
        "PRIMARY TREATING PHYSICIANS PROGRESS REPORT",
        "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT PR-2",
        "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT - PR2",
        "PHYSICIAN'S PROGRESS REPORT (PR-2)",
        "PROGRESS REPORT (PR-2)",
        "PR-2",
        "PR 2 REPORT",
        "DWC FORM PR-2",
        # a specialist's heading puts the specialty inside the form's name
        "PRIMARY TREATING PHYSICIAN ORTHOPAEDIC HAND/UPPER EXTREMITY SPECIALIST PROGRESS REPORT",
    ],
)
def test_a_document_type_naming_the_pr2_form_takes_the_form_s_name(document_type):
    title = f"JANE ROE, M.D. CITY CLINIC. {document_type}."
    assert se.tidy_title(title) == f"JANE ROE, M.D. CITY CLINIC. {_PR2_NAME}."


@pytest.mark.parametrize(
    "document_type",
    [
        # not the form by its words alone - the record-level pass decides these
        "PROGRESS REPORT",
        # with the same anchor it sat on PR-2 pages only 19 times in 51: another document
        "PHYSICIAN PROGRESS REPORT",
        # a combined document keeps its wording
        "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2) AND REQUEST FOR AUTHORIZATION",
        "PRIMARY TREATING PHYSICIAN'S SUPPLEMENTAL PROGRESS REPORT",
        "PRIMARY TREATING PHYSICIAN'S PERMANENT AND STATIONARY REPORT (PR-4)",
        "WORK STATUS REPORT",
    ],
)
def test_a_document_type_that_is_not_the_pr2_form_keeps_its_wording(document_type):
    """GUARD: only a type that names the form is renamed."""
    title = f"JANE ROE, M.D. CITY CLINIC. {document_type}."
    assert se.tidy_title(title) == title


def test_the_pr2_name_keeps_a_stored_title_s_decoration():
    stored = "[ManualCheck] JANE ROE, M.D. CITY CLINIC. PR-2. [Diagnostic Study] (Pages 1-4)"
    assert se.tidy_report_type(stored) == (
        f"[ManualCheck] JANE ROE, M.D. CITY CLINIC. {_PR2_NAME}. [Diagnostic Study] (Pages 1-4)"
    )


def test_a_title_of_one_element_has_no_document_type_to_rename():
    assert se.tidy_report_type("PR-2") == "PR-2"


def test_split_decoration_round_trips():
    stored = "[ManualCheck] JANE ROE, M.D. CITY CLINIC. MRI. [Diagnostic Study] (Pages 1-4)"
    head, core, tail = se.split_decoration(stored)
    assert (head, core) == ("[ManualCheck] ", "JANE ROE, M.D. CITY CLINIC. MRI.")
    assert head + core + tail == stored


_CMC = "JOHN DOE, M.D. CMC - SPRINGFIELD. X-RAY OF THE CHEST."
_NAMES_IT = "JANE ROE, M.D. CONCENTRA. OFFICE VISIT."


@pytest.mark.parametrize(
    ("abbreviated", "expected"),
    [
        (_CMC, "JOHN DOE, M.D. CONCENTRA. X-RAY OF THE CHEST."),
        ("JOHN DOE, M.D. CMC-SPRINGFIELD. X-RAY.", "JOHN DOE, M.D. CONCENTRA. X-RAY."),
        ("JOHN DOE, M.D. CMC. X-RAY.", "JOHN DOE, M.D. CONCENTRA. X-RAY."),
    ],
)
def test_the_system_s_abbreviation_is_the_system_where_the_record_names_it(abbreviated, expected):
    assert se.consistent_systems([_NAMES_IT, abbreviated]) == [_NAMES_IT, expected]


def test_the_abbreviation_alone_is_left_where_the_record_does_not_name_the_system():
    """GUARD: an abbreviation alone could be another place (3 of the 36 records naming CMC)."""
    assert se.consistent_systems([_CMC]) == [_CMC]
    assert se.consistent_systems(["JOHN DOE, M.D. CMCH CLINIC. NOTE.", _NAMES_IT])[0] == (
        "JOHN DOE, M.D. CMCH CLINIC. NOTE."
    )


def test_a_reviewer_s_abbreviation_is_kept_and_a_reviewer_s_system_counts():
    typed = "JOHN DOE, M.D. CMC. X-RAY."
    assert se.consistent_systems([_NAMES_IT, typed], [False, True]) == [_NAMES_IT, typed]
    # a reviewer-typed title naming the system is evidence for the others
    assert se.consistent_systems([_NAMES_IT, _CMC], [True, False])[1] == (
        "JOHN DOE, M.D. CONCENTRA. X-RAY OF THE CHEST."
    )


_PTP = f"JANE ROE, M.D. CITY CLINIC. {_PR2_NAME}."
_BARE = "JANE ROE, M.D. CITY CLINIC. PROGRESS REPORT."


def test_a_bare_progress_report_joins_the_pr2_name_where_its_author_writes_pr2s():
    out = se.consistent_report_types([_PTP, _BARE], ["1", "1"])
    assert out == [_PTP, _PTP]


@pytest.mark.parametrize(
    ("titles", "categories", "locked"),
    [
        # another author's PR-2 says nothing about this one
        ([_PTP, "JOHN DOE, M.D. CITY CLINIC. PROGRESS REPORT."], ["1", "1"], None),
        # a therapist's progress report is not a PR-2
        ([_PTP, _BARE], ["1", "5"], None),
        # a reviewer-typed bare progress report stays as typed
        ([_PTP, _BARE], ["1", "1"], [False, True]),
        # no PR-2 by this author anywhere in the record
        ([_BARE, _BARE], ["1", "1"], None),
        # with the same anchor this one sat on PR-2 pages only 19 times in 51
        ([_PTP, "JANE ROE, M.D. CITY CLINIC. PHYSICIAN PROGRESS REPORT."], ["1", "1"], None),
    ],
)
def test_a_bare_progress_report_is_left_where_nothing_ties_it_to_a_pr2(titles, categories, locked):
    """GUARD: each case is one way the record-level rule could reach a document it should not."""
    assert se.consistent_report_types(titles, categories, locked) == titles


def test_a_reviewer_typed_pr2_title_counts_as_its_author_writing_pr2s():
    typed = "JANE ROE, M.D. CITY CLINIC. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT."
    assert se.consistent_report_types([typed, _BARE], ["1", "1"], [True, False]) == [typed, _PTP]


def test_the_reported_record_reads_one_clinic_and_one_pr2():
    """The shape the reviewer reported, end to end: one doctor's PR-2s at one clinic named three
    ways each, plus another doctor's study under the clinic's abbreviation."""
    titles = [
        "JANE ROE, M.D. CONCENTRA OCCUPATIONAL MEDICAL CENTER. PRIMARY TREATING PHYSICIAN'S "
        "PROGRESS REPORT (PR-2).",
        "JANE ROE, M.D. CONCENTRA. PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT.",
        "JANE ROE, M.D. CONCENTRA MEDICAL CENTER-SPRINGFIELD. PROGRESS REPORT.",
        "JOHN DOE, M.D. CMC - SPRINGFIELD. X-RAY OF THE CHEST.",
    ]
    shown = [se.presentable_title(t, category=c) for t, c in zip(titles, "1113", strict=True)]
    out = se.consistent_titles(shown, list("1113"))
    assert out == [f"JANE ROE, M.D. CONCENTRA. {_PR2_NAME}."] * 3 + [
        "JOHN DOE, M.D. CONCENTRA. X-RAY OF THE CHEST."
    ]


def test_the_export_and_the_bundle_run_the_same_title_passes(monkeypatch):
    """The Word letter and a bundle both reach the abbreviation and the PR-2 rules - the class of
    defect where two export paths decided independently (#158, #162)."""
    from types import SimpleNamespace

    from app.api.documents import _record_pass
    from app.services import bundles

    titles = [_NAMES_IT, _CMC, _PTP, _BARE]
    categories = ["1", "3", "1", "1"]
    summaries = [SimpleNamespace(row_category=c, edited_title=None) for c in categories]
    entries = [{"summaryTitle": t, "summaryText": "x", "summaryDate": "-"} for t in titles]
    exported = [e["summaryTitle"] for e in _record_pass(entries, summaries, "summaryTitle")]

    feed = iter(titles)
    monkeypatch.setattr(
        bundles.summarize_engine,
        "summarize_row",
        lambda *a, **k: {"summaryDate": "-", "summaryTitle": next(feed), "summaryText": "x"},
    )
    rows = [{"start": n, "end": n, "category": c, "flag": "-"} for n, c in enumerate(categories)]
    bundled = [e["summaryTitle"] for e in bundles.bundle_summary_entries("/x.pdf", rows)]
    expected = [_NAMES_IT, "JOHN DOE, M.D. CONCENTRA. X-RAY OF THE CHEST.", _PTP, _PTP]
    assert exported == expected
    assert bundled == expected


# --- the reviewers' visit-paperwork rule, 2026-10-16: an RFA joins its visit, a date's labs are one ---
_RFA = "JANE ROE, N.P. VALLEY CLINIC. REQUEST FOR AUTHORIZATION"
_ORDERS = "JANE ROE, N.P. VALLEY CLINIC. ORDERS"
_OTHER_RFA = "JOHN DOE, M.D. OTHER CLINIC. REQUEST FOR AUTHORIZATION"


def test_a_same_date_rfa_by_the_same_doctor_folds_into_the_visits_pr2():
    """DEMONSTRATES: "I try to put the Request for Authorizations with the PR-2 if they are the same
    date". The PR-2 heads the entry and the RFA adds what the report does not already say."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain. **Treatment Plan**: MRI."),
        _entry(_RFA, "**Requested**: MRI of the lumbar spine."),
    ]
    out = se.fold_record_entries(entries, ["1", "10"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == [_PR2]
    assert out[0]["summaryText"] == (
        "**Diagnoses**: strain. **Treatment Plan**: MRI. **Requested**: MRI of the lumbar spine."
    )


def test_an_rfa_folds_in_even_when_other_documents_sit_between_them():
    """DEMONSTRATES the second half of the answer: "if we can combine them even if they aren't
    subsequent pages, that would be good as well" - which merging rows cannot do."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain."),
        _entry("RAY LEE, D.C. SPINE CENTER. TREATMENT NOTE", "**Treatment**: adjustment."),
        _entry(_RFA, "**Requested**: physical therapy."),
    ]
    out = se.fold_record_entries(entries, ["1", "5", "10"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == [_PR2, entries[1]["summaryTitle"]]
    assert "**Requested**: physical therapy." in out[0]["summaryText"]


def test_the_report_leads_the_entry_even_when_the_rfa_is_longer():
    """The RFA is folded in BECAUSE the report already says it, so it never leads the body."""
    report = "**Diagnoses**: strain."
    rfa = (
        "**Requested**: a long list of physical therapy, an MRI, a TENS unit and a follow-up visit."
    )
    out = se.fold_record_entries(
        [_entry(_PR2, report), _entry(_RFA, rfa)], ["1", "10"], "summaryTitle"
    )

    assert out[0]["summaryText"].startswith(report)


@pytest.mark.parametrize(
    ("title", "date", "categories"),
    [
        (_OTHER_RFA, "02/04/2026", ["1", "10"]),  # another doctor's RFA
        (_RFA, "03/11/2026", ["1", "10"]),  # another date
        (_ORDERS, "02/04/2026", ["1", "10"]),  # orders share category 10 but were not in the answer
        (_RFA, "-", ["1", "10"]),  # an undated RFA cannot be placed in a visit
    ],
    ids=["another doctor", "another date", "orders, not an RFA", "undated"],
)
def test_an_rfa_that_is_not_the_visits_stays_its_own_entry(title, date, categories):
    """GUARD: the fold needs the same doctor and the same date, and an RFA by name."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain."),
        _entry(title, "**Requested**: x.", date=date),
    ]
    assert se.fold_record_entries(entries, categories, "summaryTitle") == entries


def test_rfas_with_no_report_that_day_are_not_a_visit():
    """GUARD: an RFA joins a visit; two RFAs alone are not one."""
    entries = [_entry(_RFA, "**Requested**: MRI."), _entry(_RFA, "**Requested**: PT.")]
    assert se.fold_record_entries(entries, ["10", "10"], "summaryTitle") == entries


def test_a_dates_lab_results_become_one_entry_headed_as_a_laboratory_report():
    """DEMONSTRATES: "combine all the labs from the same date and have it come out as one summary".
    Panels with different names take the human reviews' own heading for a lab entry."""
    entries = [
        _entry("LABCORP. LIPID PANEL", "**Results**: LDL 130."),
        _entry("QUEST DIAGNOSTICS. COMPLETE BLOOD COUNT", "**Results**: WBC 7.1."),
        _entry("LABCORP. HEMOGLOBIN A1C", "**Results**: A1c 5.6.", date="05/01/2026"),
    ]
    out = se.fold_record_entries(entries, ["14", "14", "14"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == [
        "LABCORP. LABORATORY REPORT",
        "LABCORP. HEMOGLOBIN A1C",
    ]
    assert "LDL 130" in out[0]["summaryText"]
    assert "WBC 7.1" in out[0]["summaryText"]


def test_lab_pages_with_one_heading_keep_it_and_their_page_suffix():
    entries = [
        _entry("LABCORP. CBC (Pages 3-4)", "**Results**: WBC 7.1."),
        _entry("LABCORP. CBC (Pages 5-5)", "**Results**: platelets 250."),
    ]
    out = se.fold_record_entries(entries, ["14", "14"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == ["LABCORP. CBC (Pages 3-4)"]


def test_a_combined_lab_heading_keeps_the_first_entrys_page_suffix():
    entries = [
        _entry("JOHN SMITH, M.D. LABCORP. CBC (Pages 3-4)", "a"),
        _entry("QUEST. CMP (Pages 5-5)", "b"),
    ]
    out = se.fold_record_entries(entries, ["14", "14"], "summaryTitle")

    assert out[0]["summaryTitle"] == "JOHN SMITH, M.D. LABCORP. LABORATORY REPORT (Pages 3-4)"


def test_undated_labs_and_other_categories_are_never_folded_as_labs():
    """GUARD: an undated lab has no date to group by, and a diagnostic study is not a lab."""
    undated = [_entry("LABCORP. CBC", "a", date="-"), _entry("LABCORP. CMP", "b", date="-")]
    assert se.fold_record_entries(undated, ["14", "14"], "summaryTitle") == undated
    studies = [_entry("CITY IMAGING. MRI", "a"), _entry("CITY IMAGING. X-RAY", "b")]
    assert se.fold_record_entries(studies, ["3", "3"], "summaryTitle") == studies


# --- the reviewers' answer of 2026-10-28: a therapy visit folds, a work status joins its visit ---
_THERAPY = "RAY LEE, D.C. SPINE CENTER. CHIROPRACTIC TREATMENT NOTE"
_THERAPY_SLIP = "RAY LEE, D.C. SPINE CENTER. WORK STATUS"


def test_an_authors_therapy_notes_of_one_date_become_one_entry():
    """DEMONSTRATES: "for visits you can always merge them if it's from the same doctor" -
    category 5 (therapy, chiropractic, acupuncture) as category 1 does. The fuller note heads the
    entry and no section of the other is lost."""
    short = "**Treatment**: adjustment C5-C6."
    full = "**Subjective**: neck pain 6/10. **Treatment**: adjustment C5-C6. **Plan**: weekly."
    entries = [
        _entry(_THERAPY, short),
        _entry(_PR2, "**Diagnoses**: strain.", date="03/11/2026"),
        _entry(_THERAPY + " (CONTINUED)", full),
    ]
    out = se.fold_record_entries(entries, ["5", "1", "5"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == [_PR2, _THERAPY + " (CONTINUED)"]
    assert out[1]["summaryText"] == full


@pytest.mark.parametrize("category", ["1", "5", "10", "100"])
def test_a_work_status_joins_its_visit_whatever_its_category(category):
    """DEMONSTRATES: "if there is an RFA (category 10) or a Work Status from the same doctor and the
    same date, you can also merge them with the PR-2/Visit". The PR-2 heads the entry and its body
    leads even when the slip's is longer."""
    report = "**Diagnoses**: strain."
    slip = "**Work Status**: Modified duty, no lifting over 10 lbs, no overhead work for 4 weeks."
    entries = [_entry(_SLIP, slip), _entry(_PR2, report)]
    out = se.fold_record_entries(entries, [category, "1"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == [_PR2]
    assert out[0]["summaryText"] == f"{report} {slip}"


def test_a_therapists_work_status_joins_the_therapy_visit():
    """DEMONSTRATES the same for a category 5 visit: the therapist's own work status joins it."""
    entries = [
        _entry(_THERAPY, "**Treatment**: adjustment."),
        _entry(_THERAPY_SLIP, "**Work Status**: Full duty."),
    ]
    out = se.fold_record_entries(entries, ["5", "100"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == [_THERAPY]
    assert "**Work Status**: Full duty." in out[0]["summaryText"]


def test_a_work_status_joins_the_category_1_visit_when_its_author_has_both():
    """A work status joins one entry, never two: the category 1 visit first."""
    entries = [
        _entry("JANE ROE, N.P. VALLEY CLINIC. TREATMENT NOTE", "**Treatment**: massage."),
        _entry(_PR2, "**Diagnoses**: strain."),
        _entry(_SLIP, "**Work Status**: Full duty."),
    ]
    out = se.fold_record_entries(entries, ["5", "1", "100"], "summaryTitle")

    assert [e["summaryTitle"] for e in out] == [entries[0]["summaryTitle"], _PR2]
    assert "**Work Status**: Full duty." in out[1]["summaryText"]
    assert "Work Status" not in out[0]["summaryText"]


@pytest.mark.parametrize("categories", [["1", "100"], ["5", "5"], ["100", "100"]])
def test_a_work_status_with_no_visit_that_day_stays_its_own_entry(categories):
    """GUARD: a work status only JOINS a visit; slips alone are not one."""
    entries = [
        _entry(_SLIP, "**Work Status**: Full duty."),
        _entry(_SLIP, "**Work Status**: Modified duty."),
    ]
    assert se.fold_record_entries(entries, categories, "summaryTitle") == entries


@pytest.mark.parametrize(
    ("titles", "categories"),
    [
        (["JOHN DOE, M.D. CITY IMAGING. MRI", "JOHN DOE, M.D. CITY IMAGING. X-RAY"], ["3", "3"]),
        ([_PR2, "JANE ROE, N.P. VALLEY CLINIC. X-RAY OF THE LUMBAR SPINE"], ["1", "3"]),
        ([_THERAPY, "RAY LEE, D.C. SPINE CENTER. X-RAY OF THE CERVICAL SPINE"], ["5", "3"]),
    ],
    ids=["two studies", "a visit and its study", "a therapy visit and its study"],
)
def test_a_diagnostic_study_never_folds(titles, categories):
    """GUARD: "Diagnostics are always separate" - even by the visit's own author on its date."""
    entries = [_entry(titles[0], "**Findings**: a."), _entry(titles[1], "**Impression**: b.")]
    assert se.fold_record_entries(entries, categories, "summaryTitle") == entries


@pytest.mark.parametrize(
    ("second", "date"),
    [
        (_THERAPY, "03/11/2026"),  # another date: one page's visits split by #581 land here
        ("ANN POE, P.T. MOTION THERAPY. PHYSICAL THERAPY NOTE", "02/04/2026"),  # another provider
    ],
    ids=["another date", "another provider"],
)
def test_therapy_notes_of_another_date_or_provider_stay_apart(second, date):
    """GUARD: the same provider and the same date - or no fold."""
    entries = [_entry(_THERAPY, "**Treatment**: a."), _entry(second, "**Plan**: b.", date=date)]
    assert se.fold_record_entries(entries, ["5", "5"], "summaryTitle") == entries


def test_one_authors_category_1_and_category_5_documents_stay_apart():
    """GUARD: whether a doctor's report and a therapy note of one date are one visit was not in the
    answer and has not been measured, so they are left as two entries."""
    entries = [
        _entry(_PR2, "**Diagnoses**: strain."),
        _entry("JANE ROE, N.P. VALLEY CLINIC. ACUPUNCTURE NOTE", "**Treatment**: acupuncture."),
    ]
    assert se.fold_record_entries(entries, ["1", "5"], "summaryTitle") == entries


# --- VLLM_SUMMARY_CATEGORY_MODELS reaches summarize_row ------------------------------------------
#
# The setting itself is tested in test_openai_config_guards.py; this pins that summarize_row asks the
# named model for a named category's body AND title, keeps the job's models for every other
# category, never moves the audit, and reports per row what answered.


def _category_model_calls(monkeypatch, named):
    calls, audits = [], []

    def fake_generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        calls.append(model)
        return _fake_generate(model, system_msg, user_text, temperature)

    def fake_verify(audit_model, *a, **k):
        audits.append(audit_model)
        return _NO_ISSUES

    monkeypatch.setattr(se, "extract_pages_with_report", _stub_extract)
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", fake_verify)
    monkeypatch.setattr(
        type(get_settings()),
        "summary_model_for_category",
        lambda self, category: named.get(str(category)),
    )
    return calls, audits


def test_a_named_category_is_written_by_its_model_body_and_title(monkeypatch):
    calls, audits = _category_model_calls(monkeypatch, {"100": "base-model"})
    out = se.summarize_row(
        "/x.pdf",
        _row(category="100"),
        model="adapter",
        title_model="adapter",
        audit_model="auditor",
        prompt="P",
        verify=True,
    )

    assert calls, "no model was called"
    assert set(calls) == {"base-model"}
    assert (out["model"], out["titleModel"]) == ("base-model", "base-model")
    assert audits == ["auditor"], "the audit keeps its own model"


def test_an_unnamed_category_keeps_the_jobs_models(monkeypatch):
    """GUARD: only a named category moves."""
    calls, _ = _category_model_calls(monkeypatch, {"100": "base-model"})
    out = se.summarize_row(
        "/x.pdf",
        _row(category="1"),
        model="adapter",
        title_model="adapter",
        audit_model="auditor",
        prompt="P",
        verify=True,
    )

    assert calls, "no model was called"
    assert set(calls) == {"adapter"}
    assert out["model"] == "adapter"


def test_a_document_too_long_for_one_request_is_summarized_in_parts(monkeypatch):
    """2026-10-23: two whole hospital stays (149 and 253 pages) overflowed our model's window and their
    rows failed. Now the body is read in parts and summarized once more from the parts, the title is
    read off the first part, and the audit - whose source would not fit either - is not attempted."""
    from app.errors import ContextTooLongError

    long_text = "\n".join(f"line {i} " + "x" * 90 for i in range(4000))  # ~400k characters
    calls = []

    def fake_generate(model, system_msg, contents, temperature, max_output_tokens=None):
        sent = (
            contents
            if isinstance(contents, str)
            else " ".join(getattr(p, "text", "") for p in contents)
        )
        calls.append((system_msg == se.TITLE_PROMPT, sent))
        if len(sent) > 200_000:
            raise ContextTooLongError("too long", input_tokens=180_000, limit=131_072)
        if system_msg == se.TITLE_PROMPT:
            return "Hospital Records - Dr Smith", False
        if "SUMMARIES OF THE CONSECUTIVE PARTS" in sent:
            return "The merged summary.", False
        return "A part summary.", False

    def no_audit(*_a, **_k):
        raise AssertionError("the audit must not run on a body written in parts")

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (long_text, _clean(pages)),
    )
    monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: [])
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", no_audit)

    out = se.summarize_row(
        "/x.pdf", _row(start=1, end=253, category="16"), prompt="CATEGORY PROMPT"
    )

    assert "The merged summary." in out["summaryText"]
    bodies = [sent for is_title, sent in calls if not is_title]
    parts = [b for b in bodies if "is part " in b]
    assert len(parts) >= 2, "the document must be read in more than one part"
    assert all(len(p) < 200_000 for p in parts)
    assert sum(1 for b in bodies if "SUMMARIES OF THE CONSECUTIVE PARTS" in b) == 1
    titles = [sent for is_title, sent in calls if is_title]
    assert len(titles[-1]) < 200_000, "the title is read off the first part"
    assert out["auditModel"] is None


def test_text_parts_cut_at_line_breaks_and_lose_nothing():
    from app.errors import ContextTooLongError

    text = "\n".join(f"page line {i}" for i in range(50_000))
    pieces = se._text_parts(text, ContextTooLongError("x", input_tokens=None, limit=20_000))
    assert len(pieces) > 1
    assert "".join(pieces) == text
    assert all(p.endswith("\n") for p in pieces[:-1])
    assert max(len(p) for p in pieces) <= int(20_000 * se._PART_SHARE / se._TOKENS_PER_CHAR)


def test_a_document_that_fits_is_written_in_one_call(monkeypatch):
    """The parts path is ONLY for a refused prompt: every ordinary row keeps its single call."""
    calls = []

    def fake_generate(model, system_msg, contents, temperature, max_output_tokens=None):
        calls.append(system_msg == se.TITLE_PROMPT)
        return ("Title - Dr", False) if system_msg == se.TITLE_PROMPT else ("Body", False)

    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: ("short text", _clean(pages)),
    )
    monkeypatch.setattr(se, "_generate", fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    out = se.summarize_row("/x.pdf", _row(), prompt="CATEGORY PROMPT")
    assert calls.count(False) == 1
    assert calls.count(True) == 1
    assert out["auditModel"] is not None


# VLLM_AUDIT_IMAGE_CHECK: the audit reads the OCR text only, and OCR misses handwriting, so on a
# hand-filled page a number the body read correctly looks unsupported. Asked beside a near miss of
# each value, the model said true to 74% of the deleted numbers on hand-filled rows and 7% of the
# near misses (2026-10-28, summarize_engine._ON_THE_PAGE_SYSTEM).
class _PageChecker:
    """A provider stand-in for the image check: answers true for the values it 'sees' and false for
    every other value listed, and records the ask (the instruction line, then one value per line)."""

    name = "vllm"

    def __init__(self, present, extra=()):
        self.present = present
        self.extra = list(extra)  # (value, written) answers for values nobody asked about
        self.asked = []

    def values(self, n=-1):
        return self.asked[n].splitlines()[1:]

    def generate_structured(
        self, *, model, system, parts, schema, temperature, stage, max_output_tokens
    ):
        from types import SimpleNamespace

        self.asked.append(parts[-1].text)
        answers = [{"value": v, "written": v.strip() in self.present} for v in self.values()]
        answers += [{"value": v, "written": w} for v, w in self.extra]
        return SimpleNamespace(text=json.dumps({"answers": answers}))


def _image_check_on(monkeypatch, present):
    _audit_on(monkeypatch, "vllm", keeps_content=True)
    monkeypatch.setattr(get_settings(), "vllm_audit_image_check", True)
    checker = _PageChecker(present)
    monkeypatch.setattr(se, "get_provider", lambda: checker)
    monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: [])
    return checker


@pytest.mark.parametrize(
    ("seen", "keeps_draft"),
    [(["40", "15"], True), (["40"], True), ([], False)],
    ids=["both-seen", "one-of-two-a-tie", "none-seen"],
)
def test_a_handwritten_number_the_pages_show_keeps_the_draft(monkeypatch, seen, keeps_draft):
    """WHEN the OCR lacks the numbers the rewrite deletes and the image check sees them written on
    the page, THE SYSTEM SHALL count them as on the pages and keep the draft; unseen ones still
    count against it, so a draft whose numbers are on no page is still cut back."""
    checker = _image_check_on(monkeypatch, seen)
    _numbered(monkeypatch, "No measurements recorded.", _SUBSTANTIVE)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert len(checker.asked) == 1
    assert "40" in checker.asked[0]
    assert "15" in checker.asked[0]
    if keeps_draft:
        assert out["verifiedText"] is None
        assert "Flexion 40 degrees" in out["summaryText"]
    else:
        assert out["verifiedText"].endswith("Lumbar strain.")


def test_the_image_check_is_not_asked_when_the_text_already_keeps_the_draft(monkeypatch):
    """One extra call only where it can change the answer: numbers the OCR already carries need no
    second look."""
    checker = _image_check_on(monkeypatch, [])
    _numbered(monkeypatch, "Lumbar flexion 40 degrees, extension 15 degrees.", _SUBSTANTIVE)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert checker.asked == []
    assert out["verifiedText"] is None


def test_with_the_image_check_off_nothing_is_asked(monkeypatch):
    """Guard on today's behaviour: off by default, the rule reads the OCR text alone."""
    _audit_on(monkeypatch, "vllm", keeps_content=True)
    checker = _PageChecker(["40", "15"])
    monkeypatch.setattr(se, "get_provider", lambda: checker)
    _numbered(monkeypatch, "No measurements recorded.", _SUBSTANTIVE)

    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)

    assert checker.asked == []
    assert out["verifiedText"].endswith("Lumbar strain.")


def test_the_image_check_confirms_only_what_it_was_asked(monkeypatch):
    """A reply naming a value nobody asked about cannot add it, and the asked list is what counts."""
    checker = _PageChecker(["40", "15"], extra=[("999", True), (" 15 ", True)])
    monkeypatch.setattr(se, "get_provider", lambda: checker)
    monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: [])

    assert se._numbers_on_the_page("m", "/x.pdf", _row(), {"40", "15"}) == {"40", "15"}


def test_each_number_is_asked_beside_a_near_miss_of_it(monkeypatch):
    """WHEN the image check asks about the deleted numbers THE SYSTEM SHALL list each beside a made-up
    near miss (its last digit moved by one), every value once, in one list - so a model that says
    true to whatever it is asked shows it on the near misses."""
    checker = _PageChecker([])
    monkeypatch.setattr(se, "get_provider", lambda: checker)
    monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: [])

    se._numbers_on_the_page("m", "/x.pdf", _row(), {"40", "15", "1.9", "09/12/2024"})

    assert sorted(checker.values()) == sorted(
        ["40", "41", "15", "16", "1.9", "1.8", "09/12/2024", "09/12/2025"]
    )


@pytest.mark.parametrize(
    ("value", "taken", "control"),
    [("40", set(), "41"), ("9", set(), "8"), ("41", {"42"}, "40"), ("3/4", set(), "3/5")],
)
def test_a_near_miss_moves_the_last_digit_and_never_repeats_an_asked_value(value, taken, control):
    assert se._near_miss(value, {value, *taken}) == control


def test_no_near_miss_without_a_free_neighbour():
    assert se._near_miss("5", {"5", "6", "4"}) is None
    assert se._near_miss("40", {"40", "41"}) is None
    assert se._near_miss("abc", {"abc"}) is None


def test_a_near_miss_said_written_confirms_nothing(monkeypatch, caplog):
    """WHEN the check says a made-up near miss is written THE SYSTEM SHALL confirm nothing from that
    call - it cannot tell a reading from an invention there - so the text-only rule decides."""
    checker = _PageChecker(["40", "41", "15"])
    monkeypatch.setattr(se, "get_provider", lambda: checker)
    monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: [])

    with caplog.at_level("INFO"):
        assert se._numbers_on_the_page("m", "/x.pdf", _row(), {"40", "15"}) == set()
    assert "said a made-up value is written" in caplog.text


def test_the_order_mixes_values_and_is_stable():
    values = {"40", "41", "15", "16"}
    first = se._mixed(values)
    assert sorted(first) == sorted(values)
    assert se._mixed(set(reversed(sorted(values)))) == first


@pytest.mark.parametrize("failure", ["render", "reply"])
def test_a_failed_image_check_confirms_nothing(monkeypatch, caplog, failure):
    """WHEN the check cannot run - a render error, a reply that is not the expected JSON - THE
    SYSTEM SHALL confirm nothing, so today's text-only rule decides and nothing extra ships."""

    class _Broken:
        name = "vllm"

        def generate_structured(self, **_kw):
            from types import SimpleNamespace

            return SimpleNamespace(text="not json")

    def no_render(*_a, **_k):
        raise RuntimeError("render failed")

    monkeypatch.setattr(se, "get_provider", lambda: _Broken())
    if failure == "render":
        monkeypatch.setattr(se, "page_image_parts", no_render)
    else:
        monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: [])

    with caplog.at_level("WARNING"):
        assert se._numbers_on_the_page("m", "/x.pdf", _row(), {"40"}) == set()
    assert "image check failed for pages 1-2" in caplog.text


def test_the_image_check_needs_a_record_and_numbers(monkeypatch):
    calls = []
    monkeypatch.setattr(se, "get_provider", lambda: calls.append(1))
    assert se._numbers_on_the_page("m", None, _row(), {"40"}) == set()
    assert se._numbers_on_the_page("m", "/x.pdf", _row(), set()) == set()
    assert calls == []


# --- one entry per date: a Kaiser or hospital record the reviewer marked (2026-10-30) -------------
_KAISER_NOTE = "JANE ROE, M.D. KAISER PERMANENTE. PROGRESS NOTE"
_NURSE_CALL = "JOHN DOE, R.N. KAISER PERMANENTE. TELEPHONE ENCOUNTER"
_KAISER_THERAPY = "MARY MAJOR, P.T. KAISER PERMANENTE. PHYSICAL THERAPY NOTE"


def test_on_a_marked_record_every_entry_of_a_date_folds_into_one():
    """DEMONSTRATES the answer: "keep everything from one date as one entry". Different authors and
    categories, not next to each other in the record, one entry - headed by the progress note."""
    entries = [
        _entry(_KAISER_THERAPY, "**Treatment**: Heat."),
        _entry(_KAISER_THERAPY, "**Treatment**: Exercises.", date="03/09/2026"),
        _entry(_KAISER_NOTE, "**Diagnoses**: strain. **Plan**: Rest."),
        _entry(_NURSE_CALL, "**Plan**: Call back."),
    ]
    out = se.fold_record_entries(entries, ["5", "5", "1", "100"], "summaryTitle", by_date=True)
    assert [e["summaryTitle"] for e in out] == [_KAISER_THERAPY, _KAISER_NOTE]
    body = out[1]["summaryText"]
    assert body.startswith("**Diagnoses**: strain. **Plan**: Rest.")
    assert "**Plan**: Call back." in body
    assert "**Treatment**: Heat." in body


def test_on_a_marked_record_a_date_without_a_progress_note_is_headed_by_its_first_entry():
    """DEMONSTRATES: with no category 1 entry that day, the first entry heads the date."""
    entries = [
        _entry(_KAISER_THERAPY, "**Treatment**: Heat."),
        _entry(_NURSE_CALL, "**Plan**: Rest."),
    ]
    out = se.fold_record_entries(entries, ["5", "100"], "summaryTitle", by_date=True)
    assert [e["summaryTitle"] for e in out] == [_KAISER_THERAPY]


def test_on_a_marked_record_a_work_status_filed_1_does_not_head_its_date():
    """DEMONSTRATES 2026-11-24: a work status filed as a progress note is still the form, so the
    date's report heads the entry and leads its body even when the work status comes first."""
    work_status = "JANE ROE, M.D. KAISER PERMANENTE. WORK STATUS REPORT"
    entries = [
        _entry(work_status, "**Work Status**: Modified duty."),
        _entry(_KAISER_NOTE, "**Diagnoses**: strain. **Plan**: Rest and return in two weeks."),
    ]
    out = se.fold_record_entries(entries, ["1", "1"], "summaryTitle", by_date=True)
    assert [e["summaryTitle"] for e in out] == [_KAISER_NOTE]
    assert out[0]["summaryText"].startswith("**Diagnoses**: strain.")
    assert "**Work Status**: Modified duty." in out[0]["summaryText"]


def test_on_a_marked_record_diagnostics_and_labs_keep_their_own_entries():
    """GUARD: "The exception would be for diagnostics" - a study never joins the date's entry, and a
    lab joins only the date's other labs, as on every record."""
    study = "JOHN DOE, M.D. KAISER PERMANENTE. MRI LUMBAR SPINE"
    lab = "KAISER PERMANENTE. CBC"
    entries = [
        _entry(_KAISER_NOTE, "**Plan**: Rest."),
        _entry(study, "**Impression**: Normal."),
        _entry(lab, "Results were unremarkable."),
        _entry(_NURSE_CALL, "**Plan**: Call back."),
        _entry("KAISER PERMANENTE. BMP", "Results were unremarkable."),
    ]
    out = se.fold_record_entries(entries, ["1", "3", "14", "1", "14"], "summaryTitle", by_date=True)
    assert [e["summaryTitle"] for e in out] == [
        _KAISER_NOTE,
        study,
        "KAISER PERMANENTE. LABORATORY REPORT",
    ]
    assert out[1]["summaryText"] == "**Impression**: Normal."


def test_on_a_marked_record_an_operative_report_keeps_its_own_entry():
    """DEMONSTRATES the 2026-11-04 answer: "the only things that should be its own entry would be
    Operative Reports (Category 8) and Diagnostics (Category 3)". The date's other entries fold; the
    operative report stays its own entry with its own body."""
    surgery = "JOHN DOE, M.D. KAISER PERMANENTE. OPERATIVE REPORT"
    entries = [
        _entry(_KAISER_NOTE, "**Plan**: Surgery today."),
        _entry(surgery, "**Procedure**: Arthroscopy."),
        _entry(_NURSE_CALL, "**Plan**: Call back."),
    ]
    out = se.fold_record_entries(entries, ["1", "8", "1"], "summaryTitle", by_date=True)
    assert [e["summaryTitle"] for e in out] == [_KAISER_NOTE, surgery]
    assert out[1]["summaryText"] == "**Procedure**: Arthroscopy."
    assert "**Plan**: Call back." in out[0]["summaryText"]


def test_on_a_marked_record_a_discharge_summary_still_folds_into_its_date():
    """GUARD: "for discharge summaries, those can be merged together"."""
    discharge = "KAISER PERMANENTE. DISCHARGE SUMMARY"
    entries = [
        _entry(_KAISER_NOTE, "**Plan**: Home."),
        _entry(discharge, "**Discharge Diagnosis**: Strain."),
    ]
    out = se.fold_record_entries(entries, ["1", "16"], "summaryTitle", by_date=True)
    assert [e["summaryTitle"] for e in out] == [_KAISER_NOTE]
    assert "**Discharge Diagnosis**: Strain." in out[0]["summaryText"]


def test_an_unmarked_record_keeps_the_visit_fold():
    """GUARD: without the reviewer's choice, two authors' entries of one date stay apart."""
    entries = [_entry(_KAISER_NOTE, "**Plan**: Rest."), _entry(_NURSE_CALL, "**Plan**: Call.")]
    assert se.fold_record_entries(entries, ["1", "1"], "summaryTitle") == entries


def test_on_a_marked_record_an_undated_entry_never_folds():
    """GUARD: only a known date joins entries."""
    entries = [_entry(_KAISER_NOTE, "a", date="-"), _entry(_NURSE_CALL, "b", date="-")]
    assert se.fold_record_entries(entries, ["1", "1"], "summaryTitle", by_date=True) == entries


# SUMMARY_AUDIT_PAGE_RECHECK (2026-11-16): an audit that cuts most of a summary is asked again with
# the page images. The reported case: a Request for Authorization whose OCR text had lost the form's
# table cells, so the text-only audit deleted the diagnoses and services the draft had read from the
# page images. Synthetic text below. The rows are a treating report (1): a Request for
# Authorization (10) is audited with its pages from the first look (tests further down).
_RFA_DRAFT = (
    "**Diagnoses**: Wrist sprain, elbow strain, shoulder strain, neck strain. Requested physical "
    "therapy, six visits, and a functional capacity evaluation."
)
_RFA_CUT = "**Diagnoses**: Wrist sprain."
_PAGES = ["page image"]
_SECOND_LOOK = "1"


def _rfa_audit(monkeypatch, second, *, switch=True, first=_RFA_CUT, first_issues=None):
    """A category 10 row whose draft is `_RFA_DRAFT`; the text-only audit answers `first` and the
    second look (with images) answers `second` (a dict, or an exception to raise). Returns the
    list of `images=` each audit call received."""
    monkeypatch.setattr(get_settings(), "summary_audit_page_recheck", switch)
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (
            "Diagnosis. Service. Wrist sprain.",
            _clean(pages),
        ),
    )

    def generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        return (
            "Request For Authorization - Dr Smith" if system_msg == se.TITLE_PROMPT else _RFA_DRAFT
        ), False

    monkeypatch.setattr(se, "_generate", generate)
    monkeypatch.setattr(se, "page_image_parts", lambda *a, **k: _PAGES)
    seen = []
    issues = (
        first_issues
        if first_issues is not None
        else [{"type": "unsupported", "detail": "a diagnosis not in the source"}]
    )

    def audit(model, source, summary, title=None, document_date=None, images=None):
        seen.append(images)
        if images is None:
            return {"fixed_text": first, "fixed_title": title, "issues": issues, "ok": True}
        if isinstance(second, Exception):
            raise second
        return {"fixed_title": title, **second}

    monkeypatch.setattr(se, "verify_summary", audit)
    return seen


def test_an_audit_that_cuts_most_of_a_summary_is_asked_again_with_the_pages(monkeypatch, caplog):
    """WHEN the switch is on and the text-only audit calls statements unsupported and cuts the
    summary to less than half, THE SYSTEM SHALL ask the same audit again with the row's page images
    and use that answer - here the pages show everything, so the draft ships whole."""
    seen = _rfa_audit(monkeypatch, {"fixed_text": _RFA_DRAFT, "issues": [], "ok": True})

    with caplog.at_level("INFO"):
        out = se.summarize_row("/x.pdf", _row(category=_SECOND_LOOK), prompt="P", verify=True)

    assert seen == [None, _PAGES]
    assert out["verifiedText"] is None
    assert "functional capacity evaluation" in out["summaryText"]
    assert "asked again with the page images" in caplog.text
    assert "Wrist sprain" not in caplog.text  # counts only, never the text


def test_a_cut_the_pages_confirm_still_ships(monkeypatch):
    """WHEN the second look with the pages cuts as well, THE SYSTEM SHALL ship that cut - the pages
    are the evidence, and a statement neither they nor the text show is still removed."""
    second = {
        "fixed_text": _RFA_CUT,
        "issues": [{"type": "unsupported", "detail": "services not on the page"}],
        "ok": True,
    }
    seen = _rfa_audit(monkeypatch, second)

    out = se.summarize_row("/x.pdf", _row(category=_SECOND_LOOK), prompt="P", verify=True)

    assert seen == [None, _PAGES]
    assert out["verifiedText"].endswith("Wrist sprain.")
    assert out["verifyIssues"] == second["issues"]


def test_with_the_switch_off_the_cut_ships_after_one_look(monkeypatch):
    """Guard on today's behaviour: off by default, one text-only audit and its cut ships."""
    seen = _rfa_audit(
        monkeypatch, {"fixed_text": _RFA_DRAFT, "issues": [], "ok": True}, switch=False
    )

    out = se.summarize_row("/x.pdf", _row(category=_SECOND_LOOK), prompt="P", verify=True)

    assert seen == [None]
    assert out["verifiedText"].endswith("Wrist sprain.")


def test_a_small_cut_is_not_asked_again(monkeypatch):
    """Guard: a rewrite that keeps more than half the summary costs no second call."""
    kept = _RFA_DRAFT.replace(", and a functional capacity evaluation", "")
    seen = _rfa_audit(monkeypatch, {"fixed_text": _RFA_DRAFT, "issues": [], "ok": True}, first=kept)

    out = se.summarize_row("/x.pdf", _row(category=_SECOND_LOOK), prompt="P", verify=True)

    assert seen == [None]
    assert "functional capacity" not in out["verifiedText"]


def test_a_cut_for_a_house_rule_is_not_asked_again(monkeypatch):
    """Guard: only an unsupported or contradicted statement is about the pages; a house-rule fix
    (here capitalisation) is not asked again whatever its size."""
    seen = _rfa_audit(
        monkeypatch,
        {"fixed_text": _RFA_DRAFT, "issues": [], "ok": True},
        first_issues=[{"type": "capitalization", "detail": "capital letters"}],
    )

    se.summarize_row("/x.pdf", _row(category=_SECOND_LOOK), prompt="P", verify=True)

    assert seen == [None]


@pytest.mark.parametrize("failure", ["render", "audit"])
def test_a_second_look_that_fails_leaves_the_first_answer(monkeypatch, caplog, failure):
    """WHEN the pages cannot be rendered, or the second audit does not complete, THE SYSTEM SHALL
    ship the first answer - what ships today - and warn naming the pages."""
    seen = _rfa_audit(monkeypatch, {"fixed_text": "", "issues": [], "ok": False})
    if failure == "render":

        def broken(*_a, **_k):
            raise RuntimeError("render failed")

        monkeypatch.setattr(se, "page_image_parts", broken)

    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(category=_SECOND_LOOK), prompt="P", verify=True)

    assert seen == ([None] if failure == "render" else [None, _PAGES])
    assert out["verifiedText"].endswith("Wrist sprain.")
    stands = "could not be rendered" if failure == "render" else "the first answer stands"
    assert stands in caplog.text
    assert "1-2" in caplog.text


def test_a_stop_during_the_second_look_is_not_swallowed(monkeypatch):
    """A reviewer's Stop raised while the pages render propagates; it is not a failed render."""
    from app.worker.failures import JobCancelled

    _rfa_audit(monkeypatch, {"fixed_text": _RFA_DRAFT, "issues": [], "ok": True})

    def stopped(*_a, **_k):
        raise JobCancelled(0, 1)

    monkeypatch.setattr(se, "page_image_parts", stopped)
    row = _row(category=_SECOND_LOOK)

    with pytest.raises(JobCancelled):
        se.summarize_row("/x.pdf", row, prompt="P", verify=True)


def test_without_a_pdf_there_is_no_second_look(monkeypatch):
    """Guard: no file to render, no second call - the first answer ships."""
    seen = _rfa_audit(monkeypatch, {"fixed_text": _RFA_DRAFT, "issues": [], "ok": True})

    assert (
        se._audit_against_the_pages(
            {"fixed_text": _RFA_CUT, "issues": [{"type": "unsupported"}], "ok": True},
            lambda **_k: seen.append("called"),
            None,
            _row(),
            _RFA_DRAFT,
        )["fixed_text"]
        == _RFA_CUT
    )
    assert seen == []


# The answer printed on a Request for Authorization (the senior reviewer, 2026-11-18): the summary
# names the marked box of the form's response section and its date, read from the page images, and
# a category-10 audit reads the same images from its first look.
_RFA_WITH_RESPONSE = _RFA_DRAFT + " **Utilization Review**: Denied or modified on 03/14/2025."


def test_a_request_for_authorization_is_told_to_report_the_forms_response():
    """WHEN a category 10 summary is prompted, THE SYSTEM SHALL tell it to end with the marked box
    of the form's response section and its date, read from the page images, and to say nothing
    when no box is marked."""
    preamble = se.build_preamble("10")
    assert se._C_RFA_RESPONSE in preamble
    assert "**Utilization Review**" in preamble
    assert "Approved, Denied or modified, and Delay" in preamble
    assert "from the page images" in preamble
    assert "write nothing about the response" in preamble


def test_a_request_for_authorization_is_told_to_give_the_request_its_own_heading():
    """WHEN a category 10 summary is prompted, THE SYSTEM SHALL tell it to write what the form
    requests under its own **Service/Good Requested** point after the diagnoses - never as a plain
    sentence, never without the heading (a reviewer's report, 2026-12-03) - before the response
    point that ends the summary."""
    preamble = se.build_preamble("10")
    assert se._C_RFA_REQUEST in preamble
    assert "**Service/Good Requested**" in preamble
    assert "Never write the request as a plain sentence" in preamble
    assert "never leave it without its heading" in preamble
    assert preamble.index(se._C_RFA_REQUEST) < preamble.index(se._C_RFA_RESPONSE)


@pytest.mark.parametrize("category", ["1", "5", "15", "100", "99"])
def test_no_other_category_is_told_about_the_request_heading(category):
    """GUARD: the rule is about one state form - not a treating report that also requests
    treatment (1, 5), not a utilization review letter (15), not the catch-all, not an unknown id."""
    assert se._C_RFA_REQUEST not in se.build_preamble(category)


@pytest.mark.parametrize("category", ["1", "15", "100", "99"])
def test_no_other_category_is_told_about_the_response_section(category):
    """GUARD: the rule is about one state form - not utilization review letters (15), not the
    catch-all, not an id the catalog does not ship."""
    assert se._C_RFA_RESPONSE not in se.build_preamble(category)


def test_a_request_for_authorization_is_audited_with_its_pages(monkeypatch, caplog):
    """WHEN a category 10 summary is audited, THE SYSTEM SHALL ask the audit once, with the row's
    page images, and use that answer - the text-only audit, which cannot see the marked box, is
    never asked."""
    seen = _rfa_audit(monkeypatch, {"fixed_text": _RFA_WITH_RESPONSE, "issues": [], "ok": True})

    def generate(model, system_msg, user_text, temperature, max_output_tokens=None):
        title = "Request For Authorization - Dr Smith"
        return (title if system_msg == se.TITLE_PROMPT else _RFA_WITH_RESPONSE), False

    monkeypatch.setattr(se, "_generate", generate)

    with caplog.at_level("INFO"):
        out = se.summarize_row("/x.pdf", _row(category="10"), prompt="P", verify=True)

    assert seen == [_PAGES]
    assert out["verifiedText"] is None
    assert out["summaryText"].endswith("Denied or modified on 03/14/2025.")
    assert "Wrist sprain" not in caplog.text  # counts only, never the text


def test_a_box_the_pages_do_not_show_is_removed(monkeypatch):
    """WHEN the audit with the pages finds the response the summary names is not marked, THE SYSTEM
    SHALL ship its correction."""
    second = {
        "fixed_text": _RFA_DRAFT,
        "issues": [{"type": "unsupported", "detail": "no response box is marked"}],
        "ok": True,
    }
    seen = _rfa_audit(monkeypatch, second)

    out = se.summarize_row("/x.pdf", _row(category="10"), prompt="P", verify=True)

    assert seen == [_PAGES]
    assert "Utilization Review" not in out["verifiedText"]
    assert out["verifyIssues"] == second["issues"]


@pytest.mark.parametrize("failure", ["render", "audit"])
def test_a_request_for_authorization_falls_back_to_the_text_audit(monkeypatch, caplog, failure):
    """WHEN the pages cannot be rendered, or the audit with them does not complete, THE SYSTEM SHALL
    audit with the text alone, as before, and warn naming the pages."""
    seen = _rfa_audit(monkeypatch, {"fixed_text": "", "issues": [], "ok": False})
    if failure == "render":

        def broken(*_a, **_k):
            raise RuntimeError("render failed")

        monkeypatch.setattr(se, "page_image_parts", broken)

    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(category="10"), prompt="P", verify=True)

    # The text-only answer cuts most of the draft; its second look fails the same way.
    assert seen == ([None] if failure == "render" else [_PAGES, None, _PAGES])
    assert out["verifiedText"].endswith("Wrist sprain.")
    reason = "could not be rendered" if failure == "render" else "asking with the text alone"
    assert reason in caplog.text
    assert "1-2" in caplog.text


def test_with_the_switch_off_a_request_for_authorization_is_audited_on_its_text(monkeypatch):
    """Guard: SUMMARY_AUDIT_PAGE_RECHECK off - one text-only audit, as before it existed."""
    seen = _rfa_audit(
        monkeypatch, {"fixed_text": _RFA_WITH_RESPONSE, "issues": [], "ok": True}, switch=False
    )

    se.summarize_row("/x.pdf", _row(category="10"), prompt="P", verify=True)

    assert seen == [None]


def test_without_a_pdf_a_request_for_authorization_is_audited_on_its_text():
    """Guard: no file to render - the caller asks with the text alone."""
    calls = []
    assert se._audit_from_the_pages(lambda **k: calls.append(k), None, _row(category="10")) is None
    assert calls == []


def test_a_stop_while_a_request_for_authorizations_pages_render_is_not_swallowed(monkeypatch):
    """A reviewer's Stop raised while the audit's pages render propagates."""
    from app.worker.failures import JobCancelled

    _rfa_audit(monkeypatch, {"fixed_text": _RFA_DRAFT, "issues": [], "ok": True})

    def stopped(*_a, **_k):
        raise JobCancelled(0, 1)

    monkeypatch.setattr(se, "page_image_parts", stopped)
    row = _row(category="10")

    with pytest.raises(JobCancelled):
        se.summarize_row("/x.pdf", row, prompt="P", verify=True)
