"""Which documents of a record share one FORMAT: the labels printed at the top of their first page.

The senior reviewer, 2026-12-10, on three chiropractic notes of one record titled "... CHIROPRACTIC
VISIT NOTE.", "... CONCENTRA. CHIROPRACTIC PROGRESS NOTE." and "... CHIROPRACTIC REPORT": "These
three reports are the exact same format, but one of them includes Concentra as the facility while
the other two don't. Also, the titles are different". Each title is written from its own pages, one
call at a time, so a form that prints no document type ("Transcription") is named a different way
every time. `summarize_engine.same_format_titles` gives such documents one wording; this module only
says which documents are the same format.

A document's format is the set of LABELS printed in the header block of its first page - the words
before a colon at the start of a line ("Patient:", "Service Date:", "Dictator:", "Service
Location:"), in its first `_HEADER_LINES` lines. A form prints the same labels on every copy, while
the notes under them change. Two pages are one format when each carries at least `_MIN_LABELS`
labels and they share at least `_SAME_FORMAT` of them (the Jaccard index of the two sets).

Measured read-only on the live box (category 5 notes of every record, 2026-12-10): with section
headings counted too, or with the whole first page, two notes of one form scored 0.48 to 0.73 and
were often split; with the header labels alone they scored 1.0 while a physician's note on the same
clinic's form, or another clinic's therapy note, stayed apart. Where a reviewer retyped two or more
notes of one format, they gave them one document type in 101 of 126 groups - the model had in 37.

Database-free apart from `first_page_formats`, which reads the stored page text. Nothing here logs
page text: it never leaves this module except as label words.
"""

import re
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PageText

# "Label:" at the start of a line: letters first, then up to 40 characters of a label's own.
_LABEL = re.compile(r"^\s*([A-Za-z][A-Za-z .#/&'()-]{1,40}?)\s*:")
_HEADER_LINES = 30
_MAX_LABEL_WORDS = 5
_MIN_LABELS = 5
_SAME_FORMAT = 0.6

PageFormat = frozenset[str]


def page_format(text: str | None) -> PageFormat:
    """The labels printed in the header block of a page: each label's words, lower-cased and
    joined by one space ("soc sec", "service location"). Empty for no text."""
    labels = set()
    for line in (text or "").splitlines()[:_HEADER_LINES]:
        match = _LABEL.match(line)
        if not match:
            continue
        words = re.findall(r"[a-z]+", match.group(1).lower())
        if words and len(words) <= _MAX_LABEL_WORDS:
            labels.add(" ".join(words))
    return frozenset(labels)


def same_format(a: PageFormat | None, b: PageFormat | None) -> bool:
    """Whether two first pages are one form - see the note above."""
    if not a or not b or len(a) < _MIN_LABELS or len(b) < _MIN_LABELS:
        return False
    return len(a & b) / len(a | b) >= _SAME_FORMAT


def first_page_formats(
    session: Session, document_id: str, first_pages: Sequence[int]
) -> list[PageFormat | None]:
    """The format of each of ``first_pages`` of a record, from its stored page text, in the order
    given; None for a page not read (or not stored)."""
    wanted = {int(page) for page in first_pages}
    if not wanted:
        return []
    rows = session.execute(
        select(PageText.page, PageText.text).where(
            PageText.document_id == document_id, PageText.page.in_(wanted)
        )
    ).all()
    texts: dict[int, str] = {int(page): text for page, text in rows}
    return [page_format(texts[page]) if page in texts else None for page in first_pages]
