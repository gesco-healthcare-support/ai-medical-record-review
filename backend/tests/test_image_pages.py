"""Which pages of a long row the summary is shown as images (`app/services/image_pages.py`).

The senior reviewer's error log, 2026-12-17: a 25-page physical demands analysis was summarized
with the wrong figures for one job task, whose table sat after the first fifteen pages - the only
ones the model saw as images. A row longer than the cap now shows its first page, the pages that do
not read as text and its table pages, then the earliest left.

DEMONSTRATES: the reported layout (cover, three table pages and a notes page per job task), the
unreadable pages first when there are too many, the seeding of a long row, and the body's and the
audit's images following the choice.
GUARDS: a row within the cap, a page with no stored text, a short or prose page is no table, a
deposition and a short row are not seeded, chosen pages outside the row or past the cap.
Synthetic text only; no model call.
"""

import uuid

import pytest

from app.config import get_settings
from app.db import get_sessionmaker
from app.models import Document, PageText, User
from app.services import image_pages
from app.services import summarize_engine as se
from app.services.image_pages import chosen_pages, is_table, seed_image_pages
from tests.conftest import unique_test_email
from tests.test_summarize_engine import _NO_ISSUES, _fake_generate, _row

_PROSE = (
    "The employee cleans the break room and empties the waste baskets on each floor of the "
    "building before the office opens. The work is done alone and at a steady pace. "
) * 3
_TABLE = " ".join(
    f"Lift {n}-25 lbs {n}% 0 to {n * 10} in" if n % 2 else "occasional frequent constant"
    for n in range(1, 31)
)
_COVER = "JOB TASK ANALYSIS housekeeping task three of five, prepared 03/04/2026 for the employer"


# --- what a table is -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_TABLE, True),
        (" ".join(["word"] * 42 + ["7"] * 8), True),  # 8 of 50 is 0.16
        (" ".join(["word"] * 43 + ["7"] * 7), False),  # 7 of 50 is 0.14
        (" ".join(["7"] * 39), False),  # all figures, but too short to be a table
        (_COVER, False),
        (_PROSE, False),
        ("", False),
        (None, False),
    ],
    ids=["table", "just over", "just under", "too short", "cover", "prose", "empty", "none"],
)
def test_a_table_is_a_page_of_figures(text, expected):
    assert is_table(text) is expected


# --- the choice ----------------------------------------------------------------------------------


def test_a_row_within_the_cap_shows_every_page():
    """GUARD: fifteen pages or fewer, nothing changes."""
    assert chosen_pages(1, 15, {}, 15) is None
    assert chosen_pages(4, 6, {4: _TABLE}, 15) is None


def test_the_reported_analysis_shows_its_tables():
    """DEMONSTRATES the reported layout: pages 18-42, a cover, three table pages and a notes page
    per job task. The housekeeping task's table (pages 34-35) was past the first fifteen."""
    tables = {19, 20, 24, 25, 26, 29, 30, 31, 34, 35, 39, 40, 41}
    covers = {18, 23, 28, 33, 38}
    texts = {p: _TABLE if p in tables else _COVER if p in covers else _PROSE for p in range(18, 43)}
    chosen = chosen_pages(18, 42, texts, 15)
    assert chosen == sorted({18, 21} | tables)
    assert {34, 35} <= set(chosen)


def test_unreadable_pages_come_first_when_there_are_too_many():
    """DEMONSTRATES: a page that does not read as text, or whose read failed, before the tables."""
    texts = {p: _TABLE for p in range(1, 41)}
    texts[30] = "~~ |l1 ,: ;; rn' 7Zx vvq ## 0O0"
    texts[35] = None
    chosen = chosen_pages(1, 40, texts, 15)
    assert len(chosen) == 15
    assert {1, 30, 35} <= set(chosen)
    assert chosen == sorted(chosen)
    assert chosen[:13] == [1, *range(2, 14)]  # then the earliest tables


def test_no_stored_text_shows_the_first_pages():
    """GUARD: a page with no stored text is not judged, so a row with none is shown as before."""
    assert chosen_pages(1, 30, {}, 15) == list(range(1, 16))


def test_the_first_page_is_always_shown():
    """GUARD: even when it is prose and the tables alone would fill the cap."""
    texts = {p: _TABLE for p in range(2, 41)}
    texts[1] = _PROSE
    chosen = chosen_pages(1, 40, texts, 15)
    assert chosen[0] == 1
    assert len(chosen) == 15


# --- handed down from the database ----------------------------------------------------------------


def _record(pages: dict[int, str | None]) -> str:
    with get_sessionmaker()() as session:
        user = User(email=unique_test_email(), name="Images", password="x", active=True)
        session.add(user)
        session.flush()
        doc_id = str(uuid.uuid4())
        session.add(
            Document(
                id=doc_id,
                user_id=user.id,
                original_filename="synthetic.pdf",
                stored_path="/nonexistent/synthetic.pdf",
                sha256="0" * 64,
                page_count=max(pages),
            )
        )
        session.flush()
        for page, text in pages.items():
            session.add(
                PageText(
                    document_id=doc_id,
                    page=page,
                    text=text or "",
                    char_count=len(text or ""),
                    extract_ok=text is not None,
                )
            )
        session.commit()
    return doc_id


def test_a_long_row_is_seeded_with_its_pages():
    """DEMONSTRATES the seeding; GUARDS a short row and a deposition, which are left alone."""
    texts = {p: (_TABLE if p in (25, 26) else _PROSE) for p in range(1, 61)}
    texts[27] = None
    doc_id = _record(texts)
    rows = [
        {"start": 1, "end": 30, "category": "13"},
        {"start": 31, "end": 35, "category": "1"},
        {"start": 36, "end": 60, "category": "9"},
    ]
    with get_sessionmaker()() as session:
        seed_image_pages(session, doc_id, rows)
    assert rows[0]["image_pages"] == [1, *range(2, 13), 25, 26, 27]
    assert "image_pages" not in rows[1]
    assert "image_pages" not in rows[2]


# --- the images sent -----------------------------------------------------------------------------


def _renders(monkeypatch):
    calls = []

    def fake(_path, start, end, cap, **_kw):
        calls.append((start, end, cap))
        return [f"IMG{start}"]

    monkeypatch.setattr(se, "page_image_parts", fake)
    return calls


def test_the_chosen_pages_are_rendered_one_by_one(monkeypatch):
    calls = _renders(monkeypatch)
    parts = se._row_images("/x.pdf", {"start": 1, "end": 30, "image_pages": [1, 5, 9]})
    assert calls == [(1, 1, 1), (5, 5, 1), (9, 9, 1)]
    assert parts == ["IMG1", "IMG5", "IMG9"]


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"start": 1, "end": 30}, [(1, 30, 15)]),  # nothing chosen: the first fifteen, as before
        ({"start": 1, "end": 30, "image_pages": []}, [(1, 30, 15)]),
        ({"start": 1, "end": 30, "image_pages": [0, 31, 40]}, [(1, 30, 15)]),  # all outside
        ({"start": 1, "end": 30, "image_pages": [2, 31]}, [(2, 2, 1)]),  # one outside
    ],
    ids=["none", "empty", "outside", "one outside"],
)
def test_pages_outside_the_row_are_not_rendered(monkeypatch, row, expected):
    calls = _renders(monkeypatch)
    se._row_images("/x.pdf", row)
    assert calls == expected


def test_never_more_than_the_cap(monkeypatch):
    calls = _renders(monkeypatch)
    se._row_images("/x.pdf", {"start": 1, "end": 40, "image_pages": list(range(1, 41))})
    assert len(calls) == get_settings().summary_image_max_pages


def test_the_body_and_the_audit_read_the_chosen_pages(monkeypatch):
    """DEMONSTRATES end to end: the body call and the audit's look at the pages render the chosen
    pages, not the row's first fifteen."""
    calls = _renders(monkeypatch)
    monkeypatch.setattr(get_settings(), "summary_multimodal", True)
    monkeypatch.setattr(se, "_generate", _fake_generate)
    monkeypatch.setattr(se, "verify_summary", lambda *a, **k: _NO_ISSUES)
    row = _row(start=1, end=30, category="13", source_text="OCR BODY " * 20)
    row["image_pages"] = [1, 17, 29]
    se.summarize_row("/x.pdf", row, prompt="P")
    assert (17, 17, 1) in calls
    assert (29, 29, 1) in calls
    assert (1, 30, 15) not in calls
    calls.clear()
    assert se._audit_images("/x.pdf", row) == ["IMG1", "IMG17", "IMG29"]
    assert calls == [(1, 1, 1), (17, 17, 1), (29, 29, 1)]


def test_a_deposition_keeps_its_testimony_pages(monkeypatch):
    """GUARD: a deposition is never seeded, and its body images follow the span it is given."""
    calls = _renders(monkeypatch)
    se._row_images("/x.pdf", {"start": 418, "end": 440}, 422, 433)
    assert calls == [(422, 433, 15)]
    assert "9" in image_pages._DEPOSITION_CATEGORIES


def test_the_image_check_reads_the_chosen_pages(monkeypatch):
    """DEMONSTRATES: the audit's check of deleted numbers against the pages renders the chosen
    pages, the body's own."""
    calls = _renders(monkeypatch)
    sent = []

    class _Provider:
        def generate_structured(self, **kwargs):
            sent.append(kwargs["parts"])
            raise RuntimeError("stub: the reply is not what this test is about")

    monkeypatch.setattr(se, "get_provider", lambda: _Provider())
    row = {"start": 1, "end": 30, "image_pages": [1, 22]}
    assert se._numbers_on_the_page("m", "/x.pdf", row, {"42"}) == set()
    assert calls == [(1, 1, 1), (22, 22, 1)]
    assert sent[0][:2] == ["IMG1", "IMG22"]
