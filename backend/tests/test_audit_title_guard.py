"""An audit's title correction that breaks the title is not applied, and a generated title that is
garbled or only an author is repaired from the row's own title.

Two reviewer reports of 2026-12-11, both on summaries whose audit had been refused for the body: a
title that was only "<NAME>, MD", and a CT title holding the patient's name and OCR garble. See
`summarize_engine.audit_title_breaks`. Every name here is invented.
"""

import pytest

from app.api import documents
from app.models import Document, Summary
from app.services import summarize_engine as se

_TITLE = "JANE ROE, M.D. ACME IMAGING. CT OF THE LUMBAR SPINE WITHOUT CONTRAST"


# --- what an audit's correction may not do -----------------------------------------------------


@pytest.mark.parametrize(
    ("corrected", "why"),
    [
        # the document type gone: only the author left, or the author and the facility
        ("JANE ROE, M.D.", "dropped the document type"),
        ("JANE ROE, M.D. ACME HEALTH", "dropped the document type"),
        # OCR garble from a header block: a digit inside letters, a ";", a "_"
        (
            "JANE ROE, M.D. XK4QTRB ACME. CT OF THE LUMBAR SPINE WITHOUT CONTRAST",
            "added garbled text",
        ),
        ("JANE ROE, M.D. ACME; IMAGING. CT OF THE LUMBAR SPINE", "added garbled text"),
        ("JANE ROE, M.D. ACME _ IMAGING. CT OF THE LUMBAR SPINE", "added garbled text"),
        # the patient's name brought into the title
        ("DOE, JOHN S. ACME IMAGING. CT OF THE LUMBAR SPINE", "added the patient's name"),
        ("JANE ROE, M.D. CT OF THE LUMBAR SPINE - DOE", "added the patient's name"),
    ],
)
def test_a_correction_that_breaks_the_title_is_named(corrected, why):
    """DEMONSTRATES: each of the three is refused, with its reason."""
    assert se.audit_title_breaks(_TITLE, corrected, "Doe") == why


@pytest.mark.parametrize(
    "corrected",
    [
        # what the audit is for: a wrong side, a wrong study, a wrong author or facility
        "JANE ROE, M.D. ACME IMAGING. CT OF THE THORACIC SPINE WITHOUT CONTRAST",
        "JOHN POE, M.D. ACME IMAGING. CT OF THE LUMBAR SPINE WITHOUT CONTRAST",
        "JANE ROE, M.D. CT OF THE LUMBAR SPINE WITHOUT CONTRAST",
        # a test name with a digit inside it is not garble
        "JANE ROE, M.D. ACME LAB. HBA1C RESULTS",
        # a surname inside a longer word is not the patient's name
        "JANE ROE, M.D. DOERING IMAGING. CT OF THE LUMBAR SPINE",
    ],
)
def test_a_correction_that_keeps_the_title_whole_may_apply(corrected):
    """GUARD: the audit's real corrections still apply."""
    assert se.audit_title_breaks(_TITLE, corrected, "Doe") is None


def test_what_the_title_already_held_is_not_held_against_the_correction():
    """GUARD: a title that named the patient, had a ";" or named no document is not refused for
    keeping it - only for adding it."""
    named = "JOHN DOE. PATIENT STATEMENT"
    assert se.audit_title_breaks(named, "JOHN DOE. PATIENT STATEMENT OF INJURY", "Doe") is None
    listed = "JANE ROE, M.D. MRI OF THE LEFT KNEE; MRI OF THE RIGHT KNEE"
    assert se.audit_title_breaks(listed, listed.replace("LEFT", "RIGHT", 1)) is None
    bare = "JANE ROE, M.D. ACME HEALTH"
    assert se.audit_title_breaks(bare, "JANE ROE, M.D. VALLEY HEALTH") is None
    # no patient surname known, or too short to tell from a word
    assert se.audit_title_breaks(_TITLE, "DOE, JOHN. ACME IMAGING. CT OF THE LUMBAR SPINE") is None
    assert se.audit_title_breaks(_TITLE, "JANE ROE, M.D. LI IMAGING. CT OF THE SPINE", "Li") is None


# --- at generation -----------------------------------------------------------------------------


def _stub_audit(monkeypatch, fixed_title):
    monkeypatch.setattr(
        se,
        "extract_pages_with_report",
        lambda path, pages, mark_pages=False, **_kw: (
            "raw OCR text",
            {"pages": sorted(pages), "errored": [], "blank": []},
        ),
    )
    monkeypatch.setattr(
        se,
        "_generate",
        lambda model, system_msg, user_text, temperature, max_output_tokens=None: (
            (_TITLE if system_msg == se.TITLE_PROMPT else "Summary body"),
            False,
        ),
    )
    monkeypatch.setattr(
        se,
        "verify_summary",
        lambda model, source, summary, title=None, document_date=None: {
            "fixed_text": "Summary body",
            "fixed_title": fixed_title,
            "issues": [{"type": "unsupported", "detail": "x"}],
            "ok": True,
        },
    )


def _row():
    return {
        "start": 1,
        "end": 2,
        "category": "3",
        "date": "2026-01-01",
        "injury_date": "-",
        "flag": "",
        "title": "CT Lumbar Spine",
    }


@pytest.mark.parametrize(
    ("corrected", "logged"),
    [
        ("JANE ROE, M.D.", "audited title dropped the document type"),
        # garble is refused already by `_usable_title`, as for an over-long correction
        (
            "JANE ROE, M.D. XK4QTRB ACME. CT OF THE LUMBAR SPINE WITHOUT CONTRAST",
            "audited title garbled",
        ),
    ],
)
def test_a_breaking_correction_is_not_stored(monkeypatch, caplog, corrected, logged):
    """DEMONSTRATES: at generation the model's title stays, and the refusal is logged without
    the title's text."""
    _stub_audit(monkeypatch, corrected)
    with caplog.at_level("WARNING"):
        out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)
    assert out["verifiedTitle"] is None
    assert out["summaryTitle"].startswith(_TITLE)
    line = next(r.getMessage() for r in caplog.records if logged in r.getMessage())
    assert "ROE" not in line


def test_a_real_correction_is_still_stored(monkeypatch):
    """GUARD: the audit's correction of the study still replaces the title."""
    corrected = "JANE ROE, M.D. ACME IMAGING. CT OF THE THORACIC SPINE WITHOUT CONTRAST"
    _stub_audit(monkeypatch, corrected)
    out = se.summarize_row("/x.pdf", _row(), prompt="P", verify=True)
    assert out["verifiedTitle"] == f"{corrected} [Diagnostic Study] (Pages 1-2)"


@pytest.mark.parametrize(
    ("generated", "row_title", "expected"),
    [
        # garbled: the row's own title instead, as for an over-long reply
        (
            "DOE, JOHN S, XK4QTRB; 7QPLW Z91, X _ Y CT OF LUMBAR SPINE WITHOUT CONTRAST",
            "CT Lumbar Spine",
            "CT LUMBAR SPINE",
        ),
        # only an author: the row's title as the document type
        (
            "JANE ROE, MD.",
            "Infectious Disease Progress Note",
            "JANE ROE, M.D. INFECTIOUS DISEASE PROGRESS NOTE",
        ),
        ("JANE ROE, M.D.", "Progress Notes 08/07/2022", "JANE ROE, M.D. PROGRESS NOTES"),
    ],
)
def test_a_generated_title_is_repaired_from_the_row_title(generated, row_title, expected):
    """DEMONSTRATES: a garbled title falls back, an author-only one is completed."""
    assert se._usable_title(generated, row_title) == expected


@pytest.mark.parametrize(
    ("generated", "row_title"),
    [
        # a row title that names no document leaves the author as it is. Written PA-C because
        # a house credential is respelled by `with_credentials_spelled` (2026-12-29), which is a
        # change of its own and would make this guard test two things at once.
        ("JANE ROE, PA-C", "-"),
        ("JANE ROE, PA-C", "Jane Roe"),
        # a title that names its document already, a deposition's included
        ("JANE ROE, M.D. ACME CLINIC. PROGRESS NOTE", "Progress Note"),
        ("DEPOSITION OF JANE ROE, M.D.", "Deposition Transcript"),
        # an author and a facility: the facility cannot be told from a document type here
        ("JANE ROE, M.D. ACME CLINIC", "Progress Note"),
        # a ";" alone is two studies listed, not garble; a test name is not garble either
        ("JANE ROE, M.D. MRI OF THE LEFT KNEE; MRI OF THE RIGHT KNEE", "MRI"),
        ("ACME LAB. HBA1C RESULTS", "Lab Results"),
        ("ACME LAB. H1N1 PANEL", "Lab Results"),
    ],
)
def test_a_generated_title_that_is_whole_is_left_as_it_came(generated, row_title):
    """GUARD: every title here came out of `_usable_title` as it went in before this change."""
    assert se._usable_title(generated, row_title) == generated


def test_an_audited_title_is_never_completed_from_the_row_title():
    """GUARD: only a GENERATED title takes the row title; the audit's is judged against the title
    it would replace."""
    assert se._usable_title("JANE ROE, M.D.", _TITLE, source="audited") == "JANE ROE, M.D."


# --- on the Summaries tab and at export --------------------------------------------------------


def _stored(verified, edited=None):
    summary = Summary(
        title=f"{_TITLE} [Diagnostic Study] (Pages 1-2)",
        verified_title=f"{verified} [Diagnostic Study] (Pages 1-2)" if verified else None,
        edited_title=edited,
        row_category="3",
        row_start=1,
        row_end=2,
        text="body",
    )
    summary.document = Document(patient_last_name="Doe")
    return summary


@pytest.mark.parametrize(
    "verified",
    [
        "DOE, JOHN S. ACME IMAGING. CT OF THE LUMBAR SPINE",
        "JANE ROE, M.D.",
        "JANE ROE, M.D. XK4QTRB ACME. CT OF THE LUMBAR SPINE WITHOUT CONTRAST",
    ],
)
def test_a_stored_breaking_correction_shows_the_models_own_title(verified):
    """DEMONSTRATES: a correction stored before this change shows the model's title, on the tab
    and in the Word letter and linked PDF, without a re-run."""
    summary = _stored(verified)
    assert documents._tab_title(summary).startswith(_TITLE)
    assert documents._export_title_and_text(summary)[0] == _TITLE


def test_a_stored_real_correction_and_a_reviewers_title_still_show():
    """GUARD: a good correction still wins over the model's title, and a reviewer's over both."""
    corrected = "JANE ROE, M.D. ACME IMAGING. CT OF THE THORACIC SPINE WITHOUT CONTRAST"
    assert documents._tab_title(_stored(corrected)).startswith(corrected)
    typed = "MY OWN TITLE"
    assert documents._tab_title(_stored("JANE ROE, M.D.", edited=typed)) == typed
