"""A health insurance claim form is filed General from its pages, whatever its title says.

A reviewer, 2026-12-21: "This is still an issue where AI marks health insurance claim form and in
this case, mistakes it for something else" - a CMS-1500 titled "Daily Patient Treatment Report",
filed 1 and ticked for summary, right under a claim form the title rule had caught. Measured
read-only on the live box: over 1,135 records 475 such rows are named by their title and already
General; 21 are not, and no reviewer kept one of those as its own ticked entry. See
`app/services/claim_forms.py`. Synthetic pages only; no model is called.
"""

import pytest

from app.services import claim_forms as cf
from app.services import segment_engine as se
from app.worker.failures import JobCancelled

# The top of the form, as it prints and as OCR reads it.
_FORM = (
    "Ebill Date 06/15/2026\n\nHEALTH INSURANCE CLAIM FORM\n"
    "APPROVED BY NATIONAL UNIFORM CLAIM COMMITTEE (NUCC) 02/12\n"
    "PICA     CLAIM # 00000000A\n1. MEDICARE MEDICAID TRICARE CHAMPVA GROUP HEALTH PLAN\n"
)
_HOSPITAL_FORM = "UB-04 CMS-1450\n1 PROVIDER NAME\n4 TYPE OF BILL\n"
_NOTE = (
    "DAILY PATIENT TREATMENT REPORT\n\nSubjective: the patient reports improvement.\n"
    "Objective: range of motion improved.\nPlan: continue therapy twice weekly.\n"
)


class _Result:
    def __init__(self, category, method="llm+embedding"):
        self.category = category
        self.needs_review = False
        self.confidence = "high"
        self.method = method


def _row(start, end, title="Daily Patient Treatment Report", flag="-"):
    return {"start": start, "end": end, "title": title, "date": "-", "flag": flag}


def _filed(monkeypatch, category, method="llm+embedding"):
    monkeypatch.setattr(se, "classify", lambda title, page_text=None: _Result(category, method))


def _pages(pages, start=1, reads=None):
    def read(page):
        if reads is not None:
            reads.append(page)
        return pages.get(page - start + 1, "")

    return read


# --- the rule -----------------------------------------------------------------------------------


@pytest.mark.parametrize("text", [_FORM, _HOSPITAL_FORM, "HCFA-1500 ...", "... cms 1500 ..."])
def test_a_claim_form_is_read_from_the_top_of_the_page(text):
    """DEMONSTRATES: the form's printed name, the committee line, or the form's id."""
    assert cf.is_a_claim_form(text)


@pytest.mark.parametrize(
    "text",
    [
        _NOTE,
        "",
        None,
        # the words, but not at the top: a letter that talks about billing is not a bill
        "A" * cf.HEADER_CHARS + " HEALTH INSURANCE CLAIM FORM",
        # the workers' compensation claim form, which reviewers do summarize (rule 7)
        "WORKERS' COMPENSATION CLAIM FORM (DWC 1) ... employee: ...",
    ],
)
def test_what_is_not_a_claim_form(text):
    """GUARD: a DWC-1 is a claim form reviewers summarize, and it does not name these forms."""
    assert not cf.is_a_claim_form(text)


# --- in categorization --------------------------------------------------------------------------


def test_the_reported_bill_is_filed_general_and_named_for_the_form(monkeypatch):
    """DEMONSTRATES the report: a CMS-1500 the cascade filed 1 and ticked."""
    _filed(monkeypatch, "1")

    row = se._categorize("x.pdf", _row(89, 89, flag="x"), _pages({1: _FORM}, start=89))

    assert row["category"] == "100"
    assert row["method"] == "rules"
    assert row["title"] == cf.CLAIM_FORM_TITLE
    assert row["flag"] == "x", "the check decides the category only; the segmenter's flag stands"


def test_a_run_of_bills_is_one_general_row(monkeypatch):
    _filed(monkeypatch, "10")

    row = se._categorize("x.pdf", _row(4, 6), _pages({1: _FORM, 2: _FORM, 3: _HOSPITAL_FORM}, 4))

    assert (row["category"], row["title"]) == ("100", cf.CLAIM_FORM_TITLE)


def test_a_bill_inside_a_report_leaves_the_report_alone(monkeypatch):
    """GUARD: a bill stapled into a treatment note - the note is the document (47 such rows live)."""
    _filed(monkeypatch, "1")

    row = se._categorize("x.pdf", _row(1, 3), _pages({1: _NOTE, 2: _FORM, 3: _NOTE}))

    assert (row["category"], row["title"]) == ("1", "Daily Patient Treatment Report")


def test_a_row_that_only_opens_on_a_bill_is_left_to_the_cascade(monkeypatch):
    """GUARD: four such rows live; the pages after it are a different document."""
    _filed(monkeypatch, "1")

    row = se._categorize("x.pdf", _row(1, 2), _pages({1: _FORM, 2: _NOTE}))

    assert row["category"] == "1"


def test_a_row_the_cascade_already_filed_general_is_not_read_at_all(monkeypatch):
    """GUARD on the cost: the rule would leave it where it is, so it does not pay for a page."""
    _filed(monkeypatch, "100")
    reads = []

    row = se._categorize("x.pdf", _row(1, 1), _pages({1: _FORM}, reads=reads))

    assert row["category"] == "100"
    assert row["title"] == "Daily Patient Treatment Report", "nothing was decided here"
    assert reads == []


def test_an_ordinary_row_costs_its_first_page(monkeypatch):
    """GUARD on the cost: the read stops at the first page that is not a claim form."""
    _filed(monkeypatch, "1")
    reads = []

    se._categorize("x.pdf", _row(1, 40), _pages({1: _NOTE}, reads=reads))

    assert reads == [1]


def test_a_page_that_cannot_be_read_leaves_the_cascades_answer(monkeypatch, caplog):
    """GUARD: an unreadable page answers no; the log names the page, never its text."""
    _filed(monkeypatch, "1")

    def boom(page):
        raise RuntimeError("store unavailable")

    row = se._categorize("x.pdf", _row(7, 7), boom)

    assert row["category"] == "1"
    assert "claim-form check could not read page 7: RuntimeError" in caplog.text


def test_a_page_with_no_text_leaves_the_cascades_answer(monkeypatch):
    """GUARD: a blank page cannot say the row is a bill."""
    _filed(monkeypatch, "1")

    row = se._categorize("x.pdf", _row(1, 2), _pages({1: _FORM, 2: ""}))

    assert row["category"] == "1"


def test_a_reviewers_stop_is_not_swallowed(monkeypatch):
    _filed(monkeypatch, "1")

    def stopped(page):
        raise JobCancelled(1, 1)

    row = _row(1, 1)

    with pytest.raises(JobCancelled):
        se._categorize("x.pdf", row, stopped)


def test_our_model_gets_the_same_rule(monkeypatch):
    """DEMONSTRATES both models: on vLLM the check runs after the cascade the same way."""
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "llm_backend", "vllm")
    monkeypatch.setattr(get_settings(), "llm_backend_overrides", "")
    monkeypatch.setattr(get_settings(), "vllm_classify_from_pages", False)
    _filed(monkeypatch, "1")

    row = se._categorize("x.pdf", _row(1, 1), _pages({1: _FORM}))

    assert (row["category"], row["title"]) == ("100", cf.CLAIM_FORM_TITLE)


def test_the_title_rule_still_answers_a_bill_that_names_itself():
    """GUARD: #798 keeps the 475 rows whose title names the form - no page is read for them."""
    from app.services.classification import match_rules

    assert match_rules("Health Insurance Claim Form") == "100"
    assert match_rules("UB-04 Billing Statement") == "100"


def test_one_row_reads_one_page_once(monkeypatch):
    """GUARD on the cost: the checks over a row's first page share the read, so this rule adds a
    page read to a row only where nothing else had opened it (`_reads_each_page_once`)."""
    _filed(monkeypatch, "13")
    reads = []
    # A letter to the evaluator: that check reads the first page, and so would this one.
    letter = {1: "Dear Dr. Smith:\n\nThis office represents the applicant.\n"}

    se._categorize("x.pdf", _row(1, 6), _pages(letter, reads=reads))

    assert reads.count(1) == 1
