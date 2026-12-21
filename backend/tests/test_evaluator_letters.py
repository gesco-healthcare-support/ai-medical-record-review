"""A letter to the evaluator is filed General and titled ADVOCACY LETTER, not as the evaluation.

The senior reviewer, 2026-12-15, on the Gemini box: a six-page letter from counsel to the panel QME,
titled from its subject line and filed 13 (QME/AME evaluation), ticked for summary. Measured
read-only on the live box (2026-12-16): over 1,004 finished records the rule matches 269 draft rows
filed 12 or 13 in a record's first twelve pages, and reviewers had unticked 263 of them. See
`app/services/evaluator_letters.py`. Synthetic pages only; no model is called.
"""

import pytest

from app.services import evaluator_letters as el
from app.services import segment_engine as se
from app.worker.failures import JobCancelled

_HEAD = (
    "EXAMPLE & PARTNERS, LLP\n1 Main Plaza, Springfield\n\nRe: Applicant Jane Roe\n"
    "Panel Qualified Medical Examination\n\nDear Dr. Smith:\n\n"
    "This office represents the applicant in the above matter. Enclosed are the records.\n"
)
_ASKS = "Please address the following issues: causation, apportionment and future care.\n"
_SIGNED = "Very truly yours,\n\nJOHN DOE, ESQ.\nAttorneys for Applicant\n"
_LETTER = {1: _HEAD, 2: _ASKS, 3: "Further history as reported.", 4: _SIGNED}
# The evaluator's own report, addressed to counsel as many are: no question put to the evaluator.
_REPORT = {
    1: "Dear Mr. Doe:\n\nI saw the applicant today for a panel qualified medical evaluation.\n",
    2: "HISTORY OF INJURY\nPHYSICAL EXAMINATION\nDIAGNOSES:\n",
    3: "Sincerely,\nJANE ROE, M.D., QME\n",
}


class _Result:
    def __init__(self, category, method="llm+embedding"):
        self.category = category
        self.needs_review = False
        self.confidence = "high"
        self.method = method


def _row(start, end, title="PANEL QUALIFIED MEDICAL EXAMINATION", flag="-"):
    return {"start": start, "end": end, "title": title, "date": "-", "flag": flag}


def _filed(monkeypatch, category, method="llm+embedding"):
    monkeypatch.setattr(se, "classify", lambda title, page_text=None: _Result(category, method))


def _pages(pages, start=1, reads=None):
    def read(page):
        if reads is not None:
            reads.append(page)
        return pages.get(page - start + 1, "")

    return read


# --- the rule ---------------------------------------------------------------------------------


def test_a_letter_to_the_evaluator_is_recognised():
    """DEMONSTRATES: a greeting to a doctor, a letter's signature and a question for the evaluator."""
    letter = "\n".join(_LETTER.values())
    assert el.is_letter_to_the_evaluator(_HEAD, letter)


@pytest.mark.parametrize(
    ("first", "letter"),
    [
        # no greeting to a doctor on the first page
        (_HEAD.replace("Dear Dr. Smith:", "To all parties:"), _HEAD + _ASKS + _SIGNED),
        # not signed or closed as a letter
        (_HEAD.replace("LLP", "Inc."), _HEAD.replace("LLP", "Inc.") + _ASKS),
        # nothing asked of the evaluator
        (_HEAD, _HEAD + _SIGNED),
        # the evaluator's own report, addressed to counsel
        (_REPORT[1], "\n".join(_REPORT.values())),
    ],
)
def test_what_is_not_a_letter_to_the_evaluator(first, letter):
    """GUARD: all three signals are needed - one alone is in many evaluators' own reports."""
    assert not el.is_letter_to_the_evaluator(first, letter)


@pytest.mark.parametrize(
    ("category", "start", "read"),
    [("13", 1, True), ("12", 12, True), ("13", 13, False), ("2", 1, False), ("100", 1, False)],
)
def test_only_an_evaluation_at_the_front_of_the_record_is_read(category, start, read):
    """GUARD: past page twelve the rule was no better than a coin (5 letters, 6 reports)."""
    assert el.may_be_a_letter({"category": category, "start": start}) is read


# --- in categorization --------------------------------------------------------------------------


def test_the_reported_letter_is_filed_general_and_titled_as_a_letter(monkeypatch):
    """DEMONSTRATES the report: the cascade answered 13 from the subject line; the pages decide."""
    _filed(monkeypatch, "13")
    row = se._categorize("x.pdf", _row(1, 6, flag="x"), _pages(_LETTER))
    assert row["category"] == "100"
    assert row["method"] == "rules"
    assert row["title"] == el.LETTER_TITLE
    assert row["flag"] == "x", "the check decides the category only; the segmenter's flag stands"


def test_a_supplemental_filed_letter_is_caught_too(monkeypatch):
    _filed(monkeypatch, "12", method="rules")
    row = se._categorize("x.pdf", _row(3, 8), _pages(_LETTER, start=3))
    assert (row["category"], row["title"]) == ("100", el.LETTER_TITLE)


def test_a_signature_on_the_eighth_page_is_read_and_no_further(monkeypatch):
    """DEMONSTRATES: a letter signs on its last page, past the cascade's three."""
    _filed(monkeypatch, "13")
    # A letterhead that names no firm, so the signature is the only sign of counsel.
    head = _HEAD.replace("EXAMPLE & PARTNERS, LLP", "EXAMPLE & PARTNERS")
    letter = {1: head, 2: _ASKS, **{p: "More argument." for p in range(3, 8)}, 8: _SIGNED}
    reads = []
    row = se._categorize("x.pdf", _row(1, 12), _pages(letter, reads=reads))
    assert row["category"] == "100"
    assert max(reads) == 8
    late = {1: head, 2: _ASKS, **{p: "More argument." for p in range(3, 9)}, 9: _SIGNED}
    row = se._categorize("x.pdf", _row(1, 12), _pages(late))
    assert row["category"] == "13"


def test_the_evaluators_own_report_keeps_its_category(monkeypatch):
    """GUARD: a report addressed to counsel asks the evaluator nothing."""
    _filed(monkeypatch, "13")
    row = se._categorize("x.pdf", _row(1, 3), _pages(_REPORT))
    assert (row["category"], row["title"]) == ("13", "PANEL QUALIFIED MEDICAL EXAMINATION")


@pytest.mark.parametrize(("category", "start"), [("13", 20), ("2", 1)])
def test_a_row_the_rule_does_not_read_is_never_read_for_it(monkeypatch, category, start):
    """GUARD: later in the record, or filed anything else, this rule opens no page of its own.

    The one page read here is the claim-form check's (`test_claim_forms.py`), which asks every row
    the cascade did not file General whether its first page is a bill; it is not this rule's, and
    the memo in `_categorize` means the two never read one page twice."""
    _filed(monkeypatch, category)
    reads = []
    row = se._categorize("x.pdf", _row(start, start + 5), _pages(_LETTER, start, reads))
    assert row["category"] == category
    assert reads == [start]


def test_a_first_page_with_no_greeting_is_the_only_page_read(monkeypatch):
    _filed(monkeypatch, "13")
    reads = []
    se._categorize(
        "x.pdf", _row(1, 6), _pages(_REPORT | {1: "Report of the evaluation."}, 1, reads)
    )
    assert reads == [1]


def test_a_page_that_cannot_be_read_leaves_the_cascades_answer(monkeypatch, caplog):
    """GUARD: an unreadable page answers no; the log names the page, never its text."""
    _filed(monkeypatch, "13")

    def boom(page):
        raise RuntimeError("store unavailable")

    row = se._categorize("x.pdf", _row(1, 6), boom)
    assert row["category"] == "13"
    assert "letter check could not read page 1: RuntimeError" in caplog.text


def test_a_reviewers_stop_is_not_swallowed(monkeypatch):
    _filed(monkeypatch, "13")

    def stopped(page):
        raise JobCancelled(1, 6)

    row = _row(1, 6)
    with pytest.raises(JobCancelled):
        se._categorize("x.pdf", row, stopped)


def test_our_model_gets_the_same_rule(monkeypatch):
    """DEMONSTRATES both models: on vLLM the check runs after the cascade the same way."""
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "llm_backend", "vllm")
    monkeypatch.setattr(get_settings(), "llm_backend_overrides", "")
    monkeypatch.setattr(get_settings(), "vllm_classify_from_pages", False)
    _filed(monkeypatch, "13")
    row = se._categorize("x.pdf", _row(1, 6), _pages(_LETTER))
    assert (row["category"], row["title"]) == ("100", el.LETTER_TITLE)
