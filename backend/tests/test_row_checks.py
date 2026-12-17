"""The category half of the workbench's "Needs a look" filter (`app/services/row_checks.py`).

DEMONSTRATES: a category-1 row whose title is only a bare visit word, a model-placed row in a
category reviewers often re-file, and a category-3 row whose pages carry no findings each get their
reason, with the category it was worked out for; the editor's rows carry it.
GUARDS: a rule-decided row, a therapy title, a primary treating physician's report, a model-placed
row in a category reviewers rarely re-file, a study with an impression, and a study with a page not
read yet get nothing.
"""

import pytest
from sqlalchemy import select

from app.db import get_sessionmaker
from app.models import PageText, ReviewRow
from app.services.row_checks import (
    BLANK_PAGES,
    MODEL_CATEGORY,
    NO_FINDINGS,
    VISIT_TITLE,
    category_check,
    category_checks,
    has_findings,
    visit_title_only,
)
from tests.test_documents_api import _upload, authed  # noqa: F401 - authed is a fixture

_ORDER_TEXT = "Requisition\nPlease schedule MRI lumbar spine without contrast.\nOrdering physician"
_REPORT_TEXT = "MRI LUMBAR SPINE\nIMPRESSION: Mild degenerative disc disease at L4-5."


# --- the reasons, one saved row at a time ---------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    ["Progress Note", "Follow-Up Visit", "Progress Report", "progress note - office"],
)
def test_a_bare_visit_title_on_a_treating_report_needs_a_look(title):
    """DEMONSTRATES: the title cannot tell a PR-2 from a therapy note, whatever decided it."""
    assert visit_title_only(title)
    assert category_check("1", title, "rules") == VISIT_TITLE
    assert category_check(1, title, "llm-disagree") == VISIT_TITLE


@pytest.mark.parametrize(
    "title",
    [
        "Primary Treating Physician's Progress Report",  # a PR-2 by definition
        "Physical Therapy Progress Note",  # rule 5 answers it
        "PR-2 Progress Report",  # another category-1 token
    ],
)
def test_a_title_that_names_the_document_is_not_a_bare_visit_title(title):
    """GUARD: only the bare word is ambiguous."""
    assert not visit_title_only(title)
    assert category_check("1", title, "rules") is None


def test_a_bare_visit_title_already_refiled_is_left_alone():
    """GUARD: on a row the reviewer (or the pages) put in 5, the title asks nothing more."""
    assert category_check("5", "Progress Note", "rules") is None


@pytest.mark.parametrize("category", ["1", "2", "4", "10", "11", "13"])
@pytest.mark.parametrize("method", ["llm-disagree", "llm+embedding", "llm-only"])
def test_a_model_placed_row_in_a_category_often_refiled_needs_a_look(category, method):
    """DEMONSTRATES: no title rule decided it, and these categories are re-filed most."""
    assert category_check(category, "Consultation", method) == MODEL_CATEGORY


@pytest.mark.parametrize("category", ["5", "3", "14", "7", "8", "12", "9", "16", "100"])
def test_a_model_placed_row_in_a_category_rarely_refiled_is_left_alone(category):
    """GUARD: the model's rows in these categories were re-filed 0-6% of the time."""
    assert category_check(category, "Consultation", "llm-disagree", _REPORT_TEXT) is None


@pytest.mark.parametrize("method", ["rules", None, ""])
def test_a_rule_decided_or_unrecorded_row_is_not_a_model_placed_one(method):
    """GUARD: a title rule decided it, or nothing recorded how (rows from before the column)."""
    assert category_check("13", "Consultation", method) is None


def test_a_study_whose_pages_carry_no_findings_needs_a_look():
    """DEMONSTRATES: an order for a study filed as the study (the senior reviewer's MRI order)."""
    assert not has_findings(_ORDER_TEXT)
    assert category_check("3", "MRI Lumbar Spine", "rules", _ORDER_TEXT) == NO_FINDINGS
    assert category_check("3", "X-Ray", "rules", "") == NO_FINDINGS


@pytest.mark.parametrize(
    "text",
    [
        _REPORT_TEXT,
        "FINDINGS: no fracture.",
        "Conclusion: normal study",
        "Interpretation: normal",
        "Results reviewed",
        "Technique: axial images",
        "IMPRESSIONS:\n1. Normal",
    ],
)
def test_a_study_whose_pages_print_findings_is_left_alone(text):
    """GUARD: the words a report of findings prints."""
    assert has_findings(text)
    assert category_check("3", "MRI Lumbar Spine", "rules", text) is None


def test_a_study_with_a_page_not_read_yet_is_not_judged():
    """GUARD: no text yet is not a page without findings."""
    assert category_check("3", "MRI Lumbar Spine", "rules", None) is None


def test_the_findings_words_are_whole_words():
    """GUARD: "resultant", "conclusive" are not findings."""
    assert not has_findings("resultant pain, inconclusive request")


# --- a record's rows ------------------------------------------------------------------------------


def _store_pages(doc_id, texts, failed=()):
    with get_sessionmaker()() as session:
        for page, body in texts.items():
            session.add(
                PageText(
                    document_id=doc_id,
                    page=page,
                    text=body,
                    char_count=len(body),
                    extract_ok=page not in failed,
                )
            )
        session.commit()


async def _record(client, rows, pages):
    doc_id = await _upload(client, pages=pages)
    saved = await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    assert saved.status_code == 200, saved.text
    return doc_id


def _checks(doc_id, rows):
    with get_sessionmaker()() as session:
        return category_checks(session, doc_id, rows)


async def test_a_records_rows_get_their_reasons_and_their_category(authed):  # noqa: F811
    """DEMONSTRATES: one call over the record; the study's reason needs every page read."""
    client, _ = authed
    rows = [
        {"start": 1, "end": 1, "category": "1", "title": "Progress Note"},
        {"start": 2, "end": 3, "category": "3", "title": "MRI Lumbar Spine"},
        {"start": 4, "end": 4, "category": "3", "title": "X-Ray Knee"},
        {"start": 5, "end": 6, "category": "3", "title": "CT Head"},
        {"start": 7, "end": 7, "category": "5", "title": "Chiropractic Note"},
    ]
    doc_id = await _record(client, rows, pages=7)
    _store_pages(doc_id, {2: _ORDER_TEXT, 3: "Signature", 4: _REPORT_TEXT, 5: _ORDER_TEXT})

    checks = _checks(doc_id, rows)

    assert checks == {
        (1, 1): {"reason": VISIT_TITLE, "category": "1"},
        (2, 3): {"reason": NO_FINDINGS, "category": "3"},
    }  # 4: an impression; 5-6: page 6 not read yet; 7: nothing to ask


async def test_a_page_that_failed_to_read_is_not_a_page_without_findings(authed):  # noqa: F811
    """GUARD: a failed extraction is stored as empty text with `extract_ok` false."""
    client, _ = authed
    rows = [{"start": 1, "end": 2, "category": "3", "title": "MRI Lumbar Spine"}]
    doc_id = await _record(client, rows, pages=2)
    _store_pages(doc_id, {1: _ORDER_TEXT, 2: ""}, failed={2})

    assert _checks(doc_id, rows) == {}


async def test_the_editor_rows_carry_the_check_and_a_save_does_not_store_it(authed):  # noqa: F811
    """DEMONSTRATES: GET /api/documents/{id} sends `category_check` on the rows that need a look.
    GUARD: the client echoes it back on autosave and nothing about the row changes."""
    client, _ = authed
    rows = [
        {"start": 1, "end": 1, "category": "1", "title": "Progress Note"},
        {"start": 2, "end": 2, "category": "1", "title": "PR-2 Progress Report"},
    ]
    doc_id = await _record(client, rows, pages=2)

    got = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert got[0]["category_check"] == {"reason": VISIT_TITLE, "category": "1"}
    assert "category_check" not in got[1]

    echoed = await client.put(f"/api/documents/{doc_id}/rows", json={"rows": got})
    assert echoed.status_code == 200, echoed.text
    with get_sessionmaker()() as session:
        stored = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
    assert [(r.category, r.title) for r in stored] == [
        ("1", "Progress Note"),
        ("1", "PR-2 Progress Report"),
    ]


async def test_a_model_placed_row_carries_its_check_until_it_is_refiled(authed):  # noqa: F811
    """DEMONSTRATES: the reason follows the SAVED category: re-filed and saved, it is gone."""
    client, _ = authed
    rows = [{"start": 1, "end": 1, "category": "13", "title": "Consultation"}]
    doc_id = await _record(client, rows, pages=1)
    with get_sessionmaker()() as session:
        row = session.scalar(select(ReviewRow).where(ReviewRow.document_id == doc_id))
        row.method = "llm-disagree"
        session.commit()

    got = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert got[0]["category_check"] == {"reason": MODEL_CATEGORY, "category": "13"}

    refiled = [got[0] | {"category": "12"}]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": refiled})
    ).status_code == 200
    got = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert "category_check" not in got[0]


# --- pages with almost no text (2026-12-17) -------------------------------------------------------


def test_a_blank_row_outside_general_needs_a_look_first():
    """DEMONSTRATES: the reason is checked first, ahead of a bare visit title or a model category."""
    assert category_check("2", "Doctor's First Report", "rules", blank=True) == BLANK_PAGES
    assert category_check("1", "Progress Note", "llm-disagree", blank=True) == BLANK_PAGES
    assert category_check("100", "Blank Pages", "rules", blank=True) is None


async def test_a_record_s_blank_rows_get_the_reason(authed):  # noqa: F811
    """DEMONSTRATES: every page read and almost empty - a stamp only, an unfilled form's lines.
    GUARDS: General, a page with text, a page not read yet, a page that failed to read."""
    client, _ = authed
    rows = [
        {"start": 1, "end": 2, "category": "2", "title": "Doctor's First Report"},
        {"start": 3, "end": 3, "category": "100", "title": "Blank Page"},
        {"start": 4, "end": 5, "category": "2", "title": "Doctor's First Report"},
        {"start": 6, "end": 7, "category": "1", "title": "PR-2 Progress Report"},
        {"start": 8, "end": 8, "category": "1", "title": "PR-2 Progress Report"},
    ]
    doc_id = await _record(client, rows, pages=8)
    stamp = "000181"
    _store_pages(
        doc_id,
        {
            1: stamp,
            2: "Name: ____ Date: ____",
            3: stamp,
            4: stamp,
            5: _REPORT_TEXT,
            6: stamp,
            8: "",
        },
        failed={8},
    )

    checks = _checks(doc_id, rows)

    assert checks == {(1, 2): {"reason": BLANK_PAGES, "category": "2"}}
