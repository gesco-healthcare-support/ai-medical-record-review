"""Why a summary carries the manual check, for the Summaries tab's "Needs a look" hover (a
reviewer, 2026-12-11: "sometimes it is flagged but reviewers are not aware of the reason").
Pure: summaries built in memory. Code: `app.models.manual_check_reason`, sent by
`Summary.listing()` as `manualCheckReason`."""

import pytest

from app.models import Summary


def _summary(**over) -> Summary:
    fields = {
        "manual_check": True,
        "title": "[ManualCheck] PROGRESS NOTE",
        "row_category": "1",
        "text": "Body.",
        "row_start": 1,
        "row_end": 2,
    }
    return Summary(**(fields | over))


@pytest.mark.parametrize(
    "title, category, reason",
    [
        # The identification step's AI marked the row: the title carries the tag.
        ("[ManualCheck] PANEL QUALIFIED MEDICAL EVALUATION", "13", "evaluator_report"),
        ("[ManualCheck] SUPPLEMENTAL REPORT", "12", "evaluator_report"),
        ("[ManualCheck] WORK STATUS REPORT", "1", "work_status"),
        ("[ManualCheck] Work Activity Status Report", "1", "work_status"),
        ("[ManualCheck] ACTIVITY STATUS AND RESTRICTIONS", "1", "work_status"),
        ("[ManualCheck] CHIROPRACTIC TREATMENT NOTE", "5", "identification"),
        ("[ManualCheck] PROGRESS NOTE", "1", "identification"),
        # No tag: the summary itself was cut off, or the fallback model wrote it.
        ("PROGRESS NOTE", "1", "cut_short"),
        ("PANEL QUALIFIED MEDICAL EVALUATION", "13", "cut_short"),
    ],
)
def test_the_reason_names_why_the_manual_check_is_set(title, category, reason):
    """DEMONSTRATES: each source of the manual check has its own reason."""
    summary = _summary(title=title, row_category=category)

    assert summary.listing()["manualCheckReason"] == reason


def test_no_manual_check_has_no_reason():
    """GUARD: a summary without the check says nothing, whatever its title or category."""
    for summary in (
        _summary(manual_check=False),
        _summary(manual_check=False, title="[ManualCheck] QME REPORT", row_category="13"),
    ):
        assert summary.listing()["manualCheckReason"] is None


def test_the_title_shown_decides_a_work_status_report():
    """DEMONSTRATES: the title as shown (a reviewer's or the audit's) is read, the stored tag only
    says the row was marked."""
    summary = _summary(title="[ManualCheck] FORM", edited_title="WORK STATUS REPORT")

    assert summary.listing()["manualCheckReason"] == "work_status"


def test_the_evaluator_category_wins_over_a_work_status_title():
    """DEMONSTRATES: an evaluator's report that names a work status is the evaluator's report."""
    summary = _summary(title="[ManualCheck] QME - WORK STATUS", row_category="13")

    assert summary.listing()["manualCheckReason"] == "evaluator_report"
