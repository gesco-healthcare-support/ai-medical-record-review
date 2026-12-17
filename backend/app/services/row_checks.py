"""Which rows' CATEGORY the reviewer should look at first on the identification step.

The workbench's "Needs a look" filter (`frontend/lib/review-rows.ts` `needsALook()`) lists the rows
the system was unsure about. The senior reviewer, 2026-12-09: "my idea to make things smoother was
to make the first check (identification step) much faster, and then have a more thorough check on
the summarization phase ... right now there are probably too many flags. I think we should have it
be stricter to only flag things that it really isn't sure about, like ... where the split was
uncertain or it wasn't sure about the category."

The split half is a row's merge suggestion (`suggest_merge`), which the client already holds. This
module answers the category half for one SAVED row: is its category one the reviewers often change?
The answer is a reason, or None:

- ``visit_title``: a category-1 row whose title's only category-1 evidence is a bare "progress
  note", "follow-up" or "progress report" (`classification.bare_progress_note` and its two
  siblings). The title cannot tell a treating physician's report from a therapy note.
- ``model_category``: a row in 1, 2, 4, 10, 11 or 13 that the model placed there, not a title rule
  (`method` recorded and not ``rules``).
- ``no_findings``: a category-3 row none of whose pages prints the words a report of findings
  carries (impression, findings, conclusion, interpretation, results, technique): often the ORDER
  for a study, filed as the study (the senior reviewer's "an order for an MRI gets flagged as a
  diagnostic, when it is only the order").
- ``blank_pages``: a row outside General (100) every page of which has been read and carries almost
  no text (under `_FEW_LETTERS` letters a page): blank pages, a page holding only its stamp, or a
  form nobody filled in. The senior reviewer's error log, 2026-12-17, on our model: 18 pages
  "blank apart from the Bates/page stamp" filed as a Doctor's First Report and summarized, and a
  blank first-report form summarized "with no 'Needs a look' flag". A title rule placed both, so no
  other reason listed them. Measured read-only on the live box the same day, finished records: of
  the 33 such draft rows outside General, the reviewer unticked 22, joined 2 into a neighbour and
  ticked 8 (a photograph or a hand-written page the reading could not read). Checked first: it says
  more than the reasons below about such a row.

MEASURED 2026-12-09 on the live box, read-only: 259 records uploaded since 2026-11-01 and delivered,
18,071 rows of the machine's drafts against the reviewers' final rows.

- ``visit_title``: 1,773 rows; the reviewer re-filed 276 of them (37% of every category change in
  the set; 1 -> 5 is most of them) and joined 617 into a neighbour.
- ``model_category``: 2,154 rows; re-filed 268, joined 904, unticked 344. These six categories are
  the ones whose model-placed rows were re-filed most (13 24%, 4 26%, 2 16-18%, 10 12-15%, 11 49% of
  35 rows, 1 9%); the model's rows in 5, 3, 14, 7, 8 and 12 were re-filed 0-6% of the time.
- ``no_findings``: 145 rows; unticked 84, re-filed 2, joined or re-cut 26, kept as a ticked
  study 33. With the findings words on the page, category-3 rows were unticked or re-filed 19% of
  the time.

With the merge suggestions (the verify pass's and VISIT_MERGE_HINTS'), the first two reasons list
a third of a record (median 30% of its rows) and hold 69% of the fixes that reach the letter - 69%
of the joins (paperwork joined to paperwork not counted) and 74% of the category changes - with
42% of the listed rows owning such a fix, against 20% of all rows. The same on two halves of the
records separately: 69% and 69%. With the verify pass's suggestions only (VISIT_MERGE_HINTS off):
30% of rows, 55% of those fixes. What the filter leaves out is mostly joins nothing pointed at
(paperwork onto a visit, visits of different dates) and the reviewers' choice of what to summarize
- the Summaries tab is where those show.

The category the reason was worked out for travels with it (`category_checks` returns both), so the
client drops the reason as soon as the reviewer re-files the row, without waiting for a save.
Measured too and left out: the cascade's own "guessed" verdict (`llm-disagree`) on its own - its
rows hold fixes at the rate of any other row outside General - and the summary's own title naming
another category (527 summaries; none re-filed to the category it named).
"""

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import PageText
from app.services.classification import bare_follow_up, bare_progress_note, bare_progress_report

VISIT_TITLE = "visit_title"
MODEL_CATEGORY = "model_category"
NO_FINDINGS = "no_findings"
BLANK_PAGES = "blank_pages"

_TREATING_REPORT = "1"
_GENERAL = "100"
# A page with fewer letters than this carries almost no text (`blank_pages`).
_FEW_LETTERS = 20
_DIAGNOSTIC = "3"
# The categories whose MODEL-placed rows the reviewers re-filed most (see the module).
MODEL_CATEGORIES = frozenset({"1", "2", "4", "10", "11", "13"})
_RULES = "rules"
# The words a report of findings prints and an order, a requisition or a referral does not.
_FINDINGS = re.compile(
    r"\bimpressions?\b|\bfindings?\b|\bconclusions?\b"
    r"|\binterpretation\b|\bresults?\b|\btechnique\b",
    re.IGNORECASE,
)


def visit_title_only(title) -> bool:
    """Is a bare visit word the only category-1 evidence in this title?"""
    return bool(bare_progress_note(title) or bare_follow_up(title) or bare_progress_report(title))


def has_findings(text) -> bool:
    """Does this page text print any word a report of findings carries?"""
    return bool(_FINDINGS.search(text or ""))


def category_check(category, title, method, page_text=None, blank=False) -> str | None:
    """Why this row's category needs a look, or None.

    ``page_text`` is the row's stored page text, joined; None means not every page has been read,
    and then ``no_findings`` is never answered (an unread page is not a page without findings).
    ``blank``: every page of the row has been read and carries almost no text.
    """
    category = str(category)
    if blank and category != _GENERAL:
        return BLANK_PAGES
    if category == _TREATING_REPORT and visit_title_only(title):
        return VISIT_TITLE
    if category in MODEL_CATEGORIES and method and method != _RULES:
        return MODEL_CATEGORY
    if category == _DIAGNOSTIC and page_text is not None and not has_findings(page_text):
        return NO_FINDINGS
    return None


def _diagnostic_texts(session: Session, document_id: str, rows) -> dict[tuple[int, int], str]:
    """The stored text of every category-3 row whose pages have all been read, by page range."""
    spans = [
        (int(row["start"]), int(row["end"])) for row in rows if str(row["category"]) == _DIAGNOSTIC
    ]
    pages = sorted({page for start, end in spans for page in range(start, end + 1)})
    if not pages:
        return {}
    found = {
        stored.page: stored.text or ""
        for stored in session.scalars(
            select(PageText).where(
                PageText.document_id == document_id,
                PageText.page.in_(pages),
                PageText.extract_ok.is_(True),
            )
        )
    }
    texts = {}
    for start, end in spans:
        span_pages = range(start, end + 1)
        if all(page in found for page in span_pages):
            texts[(start, end)] = "\n".join(found[page] for page in span_pages)
    return texts


def _blank_spans(session: Session, document_id: str, rows) -> set[tuple[int, int]]:
    """The page ranges of the rows outside General every page of which has been read and carries
    almost no text. One query: each read page's count of letters, worked out by the database."""
    spans = [
        (int(row["start"]), int(row["end"])) for row in rows if str(row["category"]) != _GENERAL
    ]
    if not spans:
        return set()
    letters = func.length(
        func.regexp_replace(func.coalesce(PageText.text, ""), "[^A-Za-z]", "", "g")
    )
    few = {
        page
        for page, count in session.execute(
            select(PageText.page, letters).where(
                PageText.document_id == document_id, PageText.extract_ok.is_(True)
            )
        )
        if count < _FEW_LETTERS
    }
    return {(start, end) for start, end in spans if all(p in few for p in range(start, end + 1))}


def category_checks(session: Session, document_id: str, rows) -> dict[tuple[int, int], dict]:
    """``{"reason": ..., "category": ...}`` for every row whose category needs a look, by page
    range. ``category`` is the one the reason was worked out for. Two queries: the category-3 rows'
    pages' text, and every read page's count of letters."""
    texts = _diagnostic_texts(session, document_id, rows)
    blank = _blank_spans(session, document_id, rows)
    checks = {}
    for row in rows:
        span = (int(row["start"]), int(row["end"]))
        reason = category_check(
            row["category"],
            row.get("title") or "",
            row.get("method"),
            texts.get(span),
            blank=span in blank,
        )
        if reason:
            checks[span] = {"reason": reason, "category": str(row["category"])}
    return checks
