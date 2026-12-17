"""What the pages behind a summary say about it: a scan too hard to read, or pages that seem
missing.

Two of the reasons the Summaries tab's "Needs a look" flag names (the third is the manual check,
`Summary.manual_check`). The senior reviewer, 2026-12-09: "Maybe we don't need a specific flag for
Poor Scan or Missing Pages, but definitely these would be things that would get a flag on the
summarization page. Could be a generic 'Needs a Look' flag or something along those lines."

- ``hard_to_read``: at least half the row's pages did not read as text - the page could not be
  read, holds almost no letters (a handwritten or faint page reads that way), or fewer than half of
  its words look like words (garbled OCR). The summary then rests mostly on what the model made of
  the images.
- ``pages_missing``: every page of the row prints a page label of one total ("Page 2 of 5", "2 of
  5"), the numbers skip or stop before the last, and the pages they skip are on no page of the
  record with that total. A label that only starts after 1 is not counted: a first page is often
  unnumbered.

MEASURED 2026-12-09 on the live box, read-only: 259 records delivered since 2026-11-01, 7,266
ticked rows, 55,066 pages read. Pages by this module's reading: 45,199 read well, 7,915 middling,
1,051 garbled, 901 almost empty. Ticked rows with at least half their pages hard to read: about 1%;
with a quarter, 3%. Of 1,017 ticked rows whose every page prints a "k of n" label, 8 skip a number
and 57 stop short with the missing pages on no page of the record. Neither reason could be checked
against what reviewers did (no row was filed "Illegible document" in that time and the summaries
say "illegible" six times), which is why both only ask for a look and change nothing else.

A third reason reads the record's other summaries, not the pages:

- ``like_flagged``: the summary has no manual check, but at least two thirds of the record's
  summaries by the same author in the same category (three or more; the author is the title's
  ``NAME, CREDENTIAL`` element) do. The
  senior reviewer's error log, 2026-12-17: hand-written chart notes, a doctor's note and medical
  certificates of one chiropractor "summarized without the 'Needs a look' flag ... Most of the other
  [chart notes of that author] in this record are flagged; these were missed, so a reviewer relying
  on the flag would skip them. Suggestion: flag every handwritten chart note automatically." The
  manual check is the segmentation model's reading of the pages (hand-filled, a form), page by page,
  so one author's notes get it unevenly; the OCR read those pages as text (300 to 1,300 letters,
  mostly words), so ``hard_to_read`` could not see them. The category is part of the group because
  one author's typed reports and hand-written chart notes are different documents: grouped by
  author alone the reported chart notes were outvoted by their author's typed reports and none was
  marked. Measured on the live box the same day over every stored summary (26,293 in 1,056
  records): 310 author-and-category groups hold an unmarked summary, adding the reason to 479 in
  213 records (category 1 317, 5 122, 10 18, the rest 22), including the reported chart notes. It
  cannot be checked against what reviewers did (they do not set the manual check), so it only asks
  for a look.

Worked out once per summarize run for every summary of the record (`mark_page_checks`), because
the second reason needs every page of the record and the third every summary; the Summaries tab
reads the stored answer.
"""

import re
from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Document, PageText, Summary
from app.services.evaluation_pieces import page_labels

HARD_TO_READ = "hard_to_read"
PAGES_MISSING = "pages_missing"
LIKE_FLAGGED = "like_flagged"
# An author's group in one category: at least this share of its summaries manual-checked. Two
# thirds with one summary unmarked takes three summaries, so a pair is never a group.
_FLAGGED_SHARE = 2 / 3

# A page with fewer letters than this read as almost nothing.
_FEW_LETTERS = 60
# A page whose share of word-like tokens is under this is garbled.
_WORDS_SHARE = 0.5
# The largest page total believed: bigger "totals" are fax and Bates counters, not a document's.
_MAX_TOTAL = 60
_TOKEN_WORD = re.compile(r"^[A-Za-z][A-Za-z'\-]{1,24}[.,;:)]?$")
_VOWEL = re.compile(r"[aeiouyAEIOUY]")
_CONSONANT_RUN = re.compile(r"[bcdfghjklmnpqrstvwxzBCDFGHJKLMNPQRSTVWXZ]{5,}")


def page_hard_to_read(text: str | None) -> bool:
    """Did this page fail to read as text? ``None`` is a page that could not be read at all."""
    if text is None:
        return True
    if sum(char.isalpha() for char in text) < _FEW_LETTERS:
        return True
    tokens = [token for token in text.split() if len(token) >= 2]
    words = sum(
        1
        for token in tokens
        if _TOKEN_WORD.match(token) and _VOWEL.search(token) and not _CONSONANT_RUN.search(token)
    )
    return words / max(len(tokens), 1) < _WORDS_SHARE


def hard_to_read(texts: list[str | None]) -> bool:
    """Did at least half of these pages fail to read as text?"""
    if not texts:
        return False
    return 2 * sum(page_hard_to_read(text) for text in texts) >= len(texts)


def _record_numbers(pages: dict[int, str | None]) -> dict[int, set[int]]:
    """Every page number printed anywhere in the record, by the total it was printed with."""
    found: dict[int, set[int]] = {}
    for text in pages.values():
        for number, total in page_labels(text or ""):
            if total:
                found.setdefault(total, set()).add(number)
    return found


def pages_missing(row_texts: list[str | None], record_numbers: dict[int, set[int]]) -> bool:
    """Does the row's own page numbering skip or stop short, with the missing pages nowhere in the
    record? Every page of the row must carry a label of the one total."""
    labels = [{(n, t) for n, t in page_labels(text or "") if t} for text in row_texts]
    totals = Counter(total for found in labels for _, total in found)
    if not totals:
        return False
    total, pages_with_it = totals.most_common(1)[0]
    if total > _MAX_TOTAL or pages_with_it < 2:
        return False
    if not all(any(t == total for _, t in found) for found in labels):
        return False
    seen = {n for found in labels for n, t in found if t == total}
    absent = set(range(min(seen), total + 1)) - seen
    return bool(absent) and not absent & record_numbers.get(total, set())


def page_checks(session: Session, document: Document) -> dict[tuple[int, int], list[str]]:
    """The reasons for every summarized page range of this record, by range (empty list: none).
    Reads every stored page of the record once; a page not read yet counts as not readable."""
    spans = {(s.row_start, s.row_end) for s in document.summaries}
    if not spans:
        return {}
    pages: dict[int, str | None] = {
        stored.page: (stored.text or "") if stored.extract_ok else None
        for stored in session.scalars(select(PageText).where(PageText.document_id == document.id))
    }
    numbers = _record_numbers(pages)
    checks = {}
    for start, end in spans:
        texts = [pages.get(page) for page in range(start, end + 1)]
        reasons = []
        if hard_to_read(texts):
            reasons.append(HARD_TO_READ)
        if pages_missing(texts, numbers):
            reasons.append(PAGES_MISSING)
        checks[(start, end)] = reasons
    return checks


def _author(summary: Summary) -> str | None:
    """The ``NAME, CREDENTIAL`` element of a summary's title as shown, normalised, or None."""
    # Imported here: `ocr` imports this module, and `summarize_engine` imports `ocr`.
    from app.services.summarize_engine import split_decoration, tidy_title, title_elements

    title = summary.edited_title or summary.verified_title or summary.title
    elements = title_elements(tidy_title(split_decoration(title or "")[1]))
    if not elements or ", " not in elements[0]:
        return None
    return re.sub(r"[^A-Z0-9, ]", "", elements[0].upper())


def like_flagged(summaries: list[Summary]) -> set[int]:
    """The ``id`` of every summary with no manual check whose author's other summaries in its
    category mostly carry one - see the module."""
    groups: dict[tuple[str, str], list[Summary]] = {}
    for summary in summaries:
        author = _author(summary)
        if author:
            groups.setdefault((author, summary.row_category), []).append(summary)
    found = set()
    for group in groups.values():
        flagged = sum(1 for s in group if s.manual_check)
        if flagged >= _FLAGGED_SHARE * len(group):
            found.update(s.id for s in group if not s.manual_check)
    return found


def mark_page_checks(session: Session, document: Document) -> int:
    """Store each summary's reasons (`Summary.page_checks`); returns how many have any. The caller
    commits."""
    checks = page_checks(session, document)
    alike = like_flagged(list(document.summaries))
    flagged = 0
    for summary in document.summaries:
        reasons = list(checks.get((summary.row_start, summary.row_end), []))
        if summary.id in alike:
            reasons.append(LIKE_FLAGGED)
        summary.page_checks = reasons
        flagged += bool(reasons)
    return flagged
