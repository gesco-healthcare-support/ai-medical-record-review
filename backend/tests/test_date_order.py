"""A row's date that reads its day and month the wrong way round is put right (`date_order`).

The senior reviewer's error log, 2026-12-17, on our model: a page headed "Date of Visit:
03-Sep-2024" was dated 03/09/2024. Measured on the live box the same day: Gemini's drafts carried
such a swap on 2 of 1,238 rows whose first page prints a day-month-name date. Synthetic text.
"""

import pytest

from app.services import date_order
from app.services.date_order import date_swapped_rows, swapped_date


def _pages(*texts):
    return {n: text for n, text in enumerate(texts, start=1)}.get


def _row(date, start=1, end=1):
    return {"start": start, "end": end, "category": "1", "title": "Note", "date": date}


@pytest.mark.parametrize(
    "page",
    [
        "WC Payor Note\nDate of Visit: 03-Sep-2024\nPatient seen.",
        "Date of Visit 3 SEP 2024",
        "Date of Visit: 03 Sept. 2024",
        "Seen on Sep 3, 2024 for follow-up.",
        "Seen on September 03 2024.",
    ],
)
def test_a_swapped_day_and_month_is_put_back(page):
    """DEMONSTRATES: the first page prints 3 September by the month's name; the row reads 03/09."""
    assert swapped_date(_row("03/09/2024"), _pages(page)) == "09/03/2024"


@pytest.mark.parametrize(
    ("date", "page"),
    [
        # the row's own date is printed too, in figures or by the month's name
        ("03/09/2024", "Date of Visit: 03-Sep-2024; signed 03/09/2024"),
        ("03/09/2024", "Date of Visit: 03-Sep-2024; follow up March 9, 2024"),
        ("03/09/2024", "03-Sep-2024 and 3/9/24"),
        # the row already reads it right
        ("09/03/2024", "Date of Visit: 03-Sep-2024"),
        # no swap can be read: day over 12, or day and month alike
        ("03/13/2024", "Date of Visit: 13-Mar-2024"),
        ("03/03/2024", "Date of Visit: 03-Mar-2024"),
        # another year
        ("03/09/2023", "Date of Visit: 03-Sep-2024"),
        # no date by the month's name on the page
        ("03/09/2024", "Date of Visit: 09/03/2024"),
        # a date the row does not carry
        ("03/09/2024", "Date of Visit: 04-Sep-2024"),
        # not a figure date at all
        ("-", "Date of Visit: 03-Sep-2024"),
        ("2024-03-09", "Date of Visit: 03-Sep-2024"),
    ],
)
def test_anything_less_certain_keeps_its_date(date, page):
    """GUARD: each condition of the rule, one at a time."""
    assert swapped_date(_row(date), _pages(page)) is None


def test_only_the_first_page_is_read():
    """GUARD: the date the row's first page prints, not a later page's."""
    pages = _pages("Progress note, no date here.", "Date of Visit: 03-Sep-2024")
    assert swapped_date(_row("03/09/2024", end=2), pages) is None
    assert swapped_date(_row("03/09/2024", start=2, end=2), pages) == "09/03/2024"


def test_the_rows_are_copied_and_counted():
    """DEMONSTRATES the pass: a re-dated row is a copy; the caller's rows are not written to."""
    rows = [_row("03/09/2024"), _row("01/02/2024", start=2, end=2)]
    out, moved = date_swapped_rows(rows, _pages("Date of Visit: 03-Sep-2024", "Jan 2, 2024"))
    assert moved == 1
    assert [r["date"] for r in out] == ["09/03/2024", "01/02/2024"]
    assert rows[0]["date"] == "03/09/2024"


def test_a_missing_page_keeps_its_date():
    """GUARD: no stored text for the page, nothing to read."""
    assert swapped_date(_row("03/09/2024"), _pages()) is None


# --- the wiring ---------------------------------------------------------------------------------


def _segment(monkeypatch, page_text_fn):
    import app.services.segment_engine as se

    monkeypatch.setattr(se, "extract_injury_date", lambda *a, **k: "-")
    monkeypatch.setattr(se, "byte_budgeted_windows", lambda *a, **k: [(1, 2)])
    monkeypatch.setattr(
        se,
        "_window_rows",
        lambda *_a: [_row("03/09/2024"), _row("01/02/2024", start=2, end=2)],
    )
    monkeypatch.setattr(se, "_categorize", lambda pdf_path, row, *_a, **_kw: row)
    monkeypatch.setattr(se.get_settings(), "verify_merge", False)
    return se.run_segmentation("/x.pdf", total_pages=2, page_text_fn=page_text_fn)


def test_segmentation_puts_the_day_and_month_back(monkeypatch):
    """DEMONSTRATES the wiring, on the stored page text."""
    rows = _segment(monkeypatch, _pages("Date of Visit: 03-Sep-2024", "Note of 01/02/2024"))
    assert [r["date"] for r in rows] == ["09/03/2024", "01/02/2024"]


def test_segmentation_without_page_text_keeps_the_dates(monkeypatch):
    """GUARD: no stored page text, nothing moves."""
    rows = _segment(monkeypatch, None)
    assert [r["date"] for r in rows] == ["03/09/2024", "01/02/2024"]


def test_the_month_names_read_every_spelling():
    """GUARD on the table: every abbreviation and full name reads its month."""
    assert {date_order._month(name) for name in ("Sep", "SEPT", "september", "May")} == {9, 5}
