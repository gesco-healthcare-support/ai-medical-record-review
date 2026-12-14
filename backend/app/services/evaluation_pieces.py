"""A QME/AME evaluation cut into pieces is given back to the reviewer as one row.

The senior reviewer, 2026-11-02: "for QME/AME reports (or any report that has a Medical Record
Review as part of the report), the segmentation is splitting the individual summaries as different
entries, despite just being a summary as part of the larger report." And again 2026-11-05, on a
record cut into some thirty pieces across three evaluations. The segmentation prompt already says to
keep an evaluation whole, but a window that starts inside the evaluation's records review sees a run
of dated summaries of other records, each looking like a document of its own.

A PIECE is a draft row that follows a category 12 or 13 row (an evaluation) and whose first page
CONTINUES it: the page label in the first or last lines of the page ("Page 7", "Page 7 of 40",
"7 of 40") is one more than the label of the page before, under the same total when both state one.
The walk forward from the evaluation goes on while the labels run on and stops at the first cut
where they do not - the next document starts its own numbering, or carries none. A summary of an
earlier evaluation inside the records review is filed 12 or 13 itself; it is a piece like any other
and the walk goes on through it.

The evaluation's numbering must be ITS OWN: the first label among its first three pages is no
higher than that page's place in it (its first page 1, its second 1 or 2, ...). A higher number is a
stamp across the whole bundle - a fax transmission or Bates numbers - which runs on through every
document after the evaluation too, and no walk starts there.

The first version (#656) also required evaluator wording (QME, AME, medical-legal) on both pages of
every cut. A records review rarely names the evaluator on its pages, so that version found 69 of the
382 pieces reviewers had merged into evaluations on the live box; see "MEASURED" below.

MEASURED, read-only on the live box (2026-11-05): the newest draft of 502 records holding a category
12/13 row, against the reviewer's final rows. A draft start strictly inside a final 12/13 row is a
piece the reviewer merged in: 382 of them. This rule marks 325 rows: 267 such pieces (70%; 97 of
the 131 on exported records), 43 rows reviewers kept as unticked rows of their own, 3 they merged
elsewhere, and 12 they kept as ticked documents (6 of them in one record). #656's rule marked 108:
69 pieces (18%), 31 unticked, 8 ticked. On the email's record this rule marks all 33 pieces of its
three evaluations and nothing else. Without the "its own numbering" check the walk found 294 pieces
but marked 73 ticked documents, most in records stamped page by page across every document. Most
pieces it still misses sit at a cut where a page carries no label (the footer was not read, or the
review is unnumbered); bridging one unlabelled page found 10 more and was left out for the extra
rules it needs.

A REPORT NUMBERED "N T". Some evaluations number their pages with a bare footer - two numbers alone
on one of the last lines, the page and the report's total ("37 72") - which the labels above do not
read. Such a footer also says where the report ENDS: page N of T, on its own numbering, puts its
first page at N - 1 pages back and its last at T - N pages on. When at least three pages agree on
one start (the evaluation's first page, or one of the two after it when the cover is unnumbered)
and one total, and a page near the end carries the footer too, every row starting inside those
pages is a piece (`_numbered_extent`). A reviewer, 2026-12-11, on a QME whose records summary
was cut into 27 rows of earlier dates: "basically MRR instead of breaking down keep it together
under cat. 13 - they have page numbers and heading to recognize". The walk above found none of
them: the footer reads "37 72", and the OCR dropped it on a few pages, which stops a walk at that
cut.

MEASURED, read-only on the live box (2026-12-11): the newest draft of every finished record with a
category 12/13 row. Of the 700 draft starts reviewers had merged into an evaluation, the walk marks
494 (with 54 rows reviewers kept as unticked rows of their own, 4 kept as ticked documents, 3 merged
elsewhere); the bare footer marks 27 more, all in that one evaluation, all merged by the reviewer,
and nothing else. Reading "N T" pairs from the first lines as well, or "Page N of T" labels for the
extent, marked 77 ticked documents reviewers kept - a fax or Bates stamp numbering the whole bundle
from the evaluation on - so the extent reads the bare footer only.

MARKED, THEN MERGED. A piece is marked `suggest_merge`, the flag the verify pass sets, and
`evaluation_piece` (`mark_evaluation_pieces`, ``SUGGEST_EVALUATION_PIECES``, on by default since
2026-12-11: it was off on the live box, so none of the 494 pieces above was offered there); no
boundary moves in segmentation, and nothing already marked is cleared. The senior reviewer then
said the merge itself may be automatic (2026-12-14: "the QME/AME review of records should always
be merged together with the rest of the report, so yes it can be automatic"), so with
``AUTO_MERGE_EVALUATION_PIECES`` (on by default) the reviewer's copy of the draft holds each
evaluation and its pieces as one row (`auto_merge_evaluation_pieces`), while the machine's copy,
`segment_rows`, keeps every piece - so the editor can offer "Split back" on that row
(`merged_evaluation_pieces`) and every measurement of the draft stays honest. Measured above:
of the rows the merge would take, reviewers had merged 521 into their evaluation, kept 54 as
unticked rows of their own, 4 as ticked documents (now behind Split back) and merged 3
elsewhere. Deterministic and on stored page text: no model call.
"""

import logging
import re
from collections.abc import Callable, Iterator

logger = logging.getLogger(__name__)

_EVALUATION_CATEGORIES = frozenset({"12", "13"})
# Where a page label is printed: the running header or the footer. A page number quoted in the body
# ("see page 247 of the records") is not the page's own.
_EDGE_LINES = 4
_PAGE_LABEL = re.compile(
    r"\bpage\s{0,9}[:#.]?\s{0,9}(\d{1,3})(?:\s{0,9}(?:of|/)\s{0,9}(\d{1,3}))?\b", re.IGNORECASE
)
_N_OF_M = re.compile(r"\b(\d{1,3})\s{1,9}of\s{1,9}(\d{1,3})\b", re.IGNORECASE)
# How far into the evaluation its first page label may sit (a cover page is often unnumbered).
_FIRST_PAGES = 3
# A bare footer: the page's number and the report's total, alone on one of the page's last lines.
_BARE_FOOTER = re.compile(r"^\s*(\d{1,3})\s{1,9}(\d{1,3})\s*$")
# How many pages must agree on one start and total, and how far past its first page the footer is
# looked for.
_EXTENT_VOTES = 3
_EXTENT_SCAN = 400
# The transient row key that marks a piece between segmentation and the writing of the reviewer's
# copy. It is not stored: `segment_rows` keep only `suggest_merge`.
EVALUATION_PIECE = "evaluation_piece"

type Label = tuple[int, int | None]


def page_labels(text: str) -> set[Label]:
    """The page labels printed in the page's first and last lines: (number, total or None)."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    found: set[Label] = set()
    for line in lines[:_EDGE_LINES] + lines[-_EDGE_LINES:]:
        for match in _PAGE_LABEL.finditer(line):
            found.add((int(match[1]), int(match[2]) if match[2] else None))
        for match in _N_OF_M.finditer(line):
            found.add((int(match[1]), int(match[2])))
    return {(number, total) for number, total in found if total is None or 0 < number <= total}


def footer_labels(text: str) -> set[tuple[int, int]]:
    """The bare footers in the page's last lines: (number, total), the number no higher than the
    total and the total at least 2."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    found: set[tuple[int, int]] = set()
    for line in lines[-_EDGE_LINES:]:
        match = _BARE_FOOTER.match(line)
        if match and 0 < int(match[1]) <= int(match[2]) and int(match[2]) >= 2:
            found.add((int(match[1]), int(match[2])))
    return found


def _numbered_extent(start: int, last_page: int, page_text_fn: Callable[[int], str]) -> int | None:
    """The last page of the evaluation starting at ``start``, from its own bare footer ("N T") - or
    None when its pages do not say. See the module: at least ``_EXTENT_VOTES`` pages agree on one
    first page (``start`` or one of the next two) and one total, the end lies inside the record, and
    a page within two of the end carries the footer."""
    votes: dict[tuple[int, int], set[int]] = {}
    for page in range(start, min(last_page, start + _EXTENT_SCAN) + 1):
        for number, total in footer_labels(page_text_fn(page) or ""):
            first = page - number + 1
            if start <= first < start + _FIRST_PAGES:
                votes.setdefault((first, total), set()).add(page)
    if not votes:
        return None
    (first, total), pages = max(votes.items(), key=lambda vote: (len(vote[1]), -vote[0][0]))
    end = first + total - 1
    if len(pages) < _EXTENT_VOTES or not start < end <= last_page or max(pages) < end - 2:
        return None
    return end


def _runs_on(before: set[Label], page: set[Label], step: int = 1) -> bool:
    """Does a label on ``page`` follow one on ``before`` by ``step``, under the same total?"""
    return any(
        number == previous + step
        and (total is None or previous_total is None or total == previous_total)
        for previous, previous_total in before
        for number, total in page
    )


def _is_evaluation(row: dict) -> bool:
    return str(row.get("category")) in _EVALUATION_CATEGORIES


def _numbering_starts_with_it(start: int, page_text_fn: Callable[[int], str]) -> bool:
    """The evaluation's numbering is its own: the first labelled page among its first
    ``_FIRST_PAGES`` is numbered no higher than its place (page 1 as 1, page 2 as 1 or 2, ...).
    A bundle-wide stamp numbers it from wherever the bundle had got to."""
    for offset in range(_FIRST_PAGES):
        labels = page_labels(page_text_fn(start + offset) or "")
        if labels:
            return min(number for number, _total in labels) <= offset + 1
    return False


def _pieces_after(rows: list[dict], i: int, page_text_fn: Callable[[int], str]) -> Iterator[int]:
    """The pieces of the evaluation at row ``i``: the walk forward described in the module."""
    for j in range(i + 1, len(rows)):
        start = int(rows[j]["start"])
        before, page = (
            page_labels(page_text_fn(start - 1) or ""),
            page_labels(page_text_fn(start) or ""),
        )
        if not _runs_on(before, page):
            return
        yield j


def _rows_inside(rows: list[dict], i: int, end: int) -> Iterator[int]:
    """The rows after row ``i`` that start no later than page ``end``."""
    for j in range(i + 1, len(rows)):
        if int(rows[j]["start"]) > end:
            return
        yield j


def evaluation_piece_indices(rows: list[dict], page_text_fn: Callable[[int], str]) -> list[int]:
    """Indices of the rows that continue the evaluation before them - see the module."""
    read: dict[int, str] = {}

    def page_text(page: int) -> str:
        if page not in read:
            read[page] = page_text_fn(page) or ""
        return read[page]

    last_page = max((int(row["end"]) for row in rows), default=0)
    pieces: set[int] = set()
    for i, row in enumerate(rows):
        if i in pieces or not _is_evaluation(row):
            continue
        start = int(row["start"])
        if _numbering_starts_with_it(start, page_text):
            pieces.update(_pieces_after(rows, i, page_text))
        end = _numbered_extent(start, last_page, page_text)
        if end is not None:
            pieces.update(_rows_inside(rows, i, end))
    return sorted(pieces)


def mark_evaluation_pieces(
    rows: list[dict], page_text_fn: Callable[[int], str]
) -> tuple[list[dict], dict]:
    """``rows`` with every evaluation piece marked as a suggested merge and as a piece
    (``EVALUATION_PIECE``), and counts for the log."""
    indices = set(evaluation_piece_indices(rows, page_text_fn))
    out = [
        {**row, "suggest_merge": True, EVALUATION_PIECE: True} if i in indices else row
        for i, row in enumerate(rows)
    ]
    return out, {"evaluation_pieces": len(indices)}


def _marked(row: dict) -> bool:
    return bool(row.get(EVALUATION_PIECE))


def _runs(rows: list[dict]) -> list[list[int]]:
    """Each evaluation row (12 or 13, not itself a piece) with the marked pieces right after it, as
    row indices: two rows or more. A piece that follows no evaluation is left alone."""
    runs: list[list[int]] = []
    current: list[int] | None = None
    for i, row in enumerate(rows):
        if current is not None and _marked(row):
            current.append(i)
            continue
        if current is not None and len(current) > 1:
            runs.append(current)
        current = [i] if _is_evaluation(row) and not _marked(row) else None
    if current is not None and len(current) > 1:
        runs.append(current)
    return runs


def auto_merge_evaluation_pieces(rows: list[dict]) -> tuple[list[dict], dict]:
    """``rows`` with each evaluation and its marked pieces (`mark_evaluation_pieces`) as one row -
    the evaluation's category, title, date and classification, its start and its own merge hint,
    the last piece's end, flagged if any of them was - and ``{"evaluations": n, "merged": m}``.
    No model call; the caller's rows are not changed, and the marks are not carried on."""
    runs = _runs(rows)
    first = {run[0]: run for run in runs}
    merged_away = {j for run in runs for j in run[1:]}
    out = []
    for i, row in enumerate(rows):
        if i in merged_away:
            continue
        kept = {key: value for key, value in row.items() if key != EVALUATION_PIECE}
        if i in first:
            run = first[i]
            kept["end"] = rows[run[-1]]["end"]
            if any(str(rows[j].get("flag")).strip().lower() == "x" for j in run):
                kept["flag"] = "x"
            logger.info(
                "auto evaluation merge: pages %s-%s from %d pieces",
                row["start"],
                kept["end"],
                len(run),
            )
        out.append(kept)
    return out, {"evaluations": len(runs), "merged": len(merged_away)}


def merged_evaluation_pieces(rows: list[dict]) -> dict[tuple[int, int], list[dict]]:
    """``{(start, end): [piece, ...]}`` for every row the automatic evaluation merge can have made
    from ``rows`` - the machine's pieces, `segment_rows`, which keep each piece's `suggest_merge`
    but not its mark: an evaluation row followed by rows to be merged into it, ending at any of
    them. The merged row is one of these whatever else was suggested after its last piece, so
    "Split back" is offered on a reviewer row whose pages still match one; a reviewer row an
    evaluation and the suggestions after it were merged into by hand matches too, and splitting
    it back gives the same rows."""
    spans: dict[tuple[int, int], list[dict]] = {}
    for i, row in enumerate(rows):
        # Every evaluation row starts a span, whatever its own merge hint says: that hint is about
        # the row above it.
        if not _is_evaluation(row):
            continue
        j = i + 1
        while j < len(rows) and rows[j].get("suggest_merge"):
            spans[(int(row["start"]), int(rows[j]["end"]))] = [dict(r) for r in rows[i : j + 1]]
            j += 1
    return spans
