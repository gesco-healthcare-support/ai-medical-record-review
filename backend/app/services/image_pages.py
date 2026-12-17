"""Which pages of a long row the summary is shown as images.

The summary body is sent the row's OCR text - every page of it - and its page images, at most
`summary_image_max_pages` (15) of them: a request must stay inside a rented model's per-prompt image
limit, and quick. Until 2026-12-17 those were the row's FIRST fifteen pages. The senior reviewer's
error log of that day: a 25-page physical demands analysis was summarized with the wrong lifting,
carrying and pushing figures for one job task, whose table sits on pages 17 and 18 of the row,
after the fifteen the model saw. The OCR text carries every page, but a table read as text loses
its columns: the figures are there, which row and column each belongs to is not.

So a row longer than the cap shows the model the pages its text cannot carry (`chosen_pages`):

- its first page, always (the heading, the author, the date);
- every page that does not read as text (`summary_checks.page_hard_to_read`), and every page whose
  read failed;
- every TABLE page: at least `_FIGURE_PERCENT` percent of its words hold a digit, over at least
  `_TABLE_WORDS` words (a twenty-word cover page with a date on it is not a table);
- then the earliest pages left, until the cap is reached;

all in page order. When there are more such pages than the cap allows, the pages that do not read as
text come first, then the tables, each in page order. A page with no stored text is not judged. A
row within the cap is unchanged (all its pages), and a deposition is left to its own rule: its
images follow its testimony (`summarize_engine._image_pages`). The audit's looks at the pages read
the same pages as the body (`summarize_engine._row_images`).
"""

import re

from sqlalchemy import select

from app.config import get_settings
from app.models import PageText
from app.services.summarize_engine import _DEPOSITION_CATEGORIES
from app.services.summary_checks import page_hard_to_read

# A table: at least this percent of a page's words hold a digit, over at least this many words. The
# reported analysis's table pages run 0.16-0.22 over 150-200 words; its narrative and notes pages
# 0.02-0.09, its covers 0.10-0.13 over 23-29 words.
_FIGURE_PERCENT = 15
_TABLE_WORDS = 40
_WORD = re.compile(r"\S+")
_DIGIT = re.compile(r"\d")


def is_table(text: str | None) -> bool:
    """Is this page mostly figures - see the module?"""
    words = _WORD.findall(text or "")
    if len(words) < _TABLE_WORDS:
        return False
    return 100 * sum(bool(_DIGIT.search(word)) for word in words) >= _FIGURE_PERCENT * len(words)


def chosen_pages(start: int, end: int, texts: dict[int, str | None], cap: int) -> list[int] | None:
    """The pages of a row ``start``-``end`` to show as images, in page order, or None when the row
    is within ``cap`` pages and shows them all. ``texts`` holds the stored text of each page that
    has been read, None for a page whose read failed; a page not in it is not judged."""
    pages = range(int(start), int(end) + 1)
    if len(pages) <= cap:
        return None
    unreadable = [p for p in pages if p in texts and page_hard_to_read(texts[p])]
    tables = [p for p in pages if p in texts and p not in unreadable and is_table(texts[p])]
    chosen = [pages[0]]
    for page in (*unreadable, *tables, *pages):
        if len(chosen) >= cap:
            break
        if page not in chosen:
            chosen.append(page)
    return sorted(chosen)


def seed_image_pages(session, document_id, rows) -> None:
    """Give each row longer than `summary_image_max_pages` - a deposition aside - the pages it is
    shown as images (``image_pages``, `chosen_pages`), as row data for `summarize_engine`, which is
    database-free. Other rows are left alone."""
    cap = get_settings().summary_image_max_pages
    long_rows = [
        row
        for row in rows
        if int(row["end"]) - int(row["start"]) + 1 > cap
        and str(row.get("category")) not in _DEPOSITION_CATEGORIES
    ]
    if not long_rows:
        return
    wanted = {p for row in long_rows for p in range(int(row["start"]), int(row["end"]) + 1)}
    stored = session.execute(
        select(PageText.page, PageText.text, PageText.extract_ok).where(
            PageText.document_id == document_id, PageText.page.in_(wanted)
        )
    ).all()
    texts = {page: (text if ok else None) for page, text, ok in stored}
    for row in long_rows:
        row["image_pages"] = chosen_pages(row["start"], row["end"], texts, cap)
