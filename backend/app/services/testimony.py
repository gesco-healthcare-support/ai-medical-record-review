"""What a page of deposition testimony is, and a transcript's span of it.

One definition, two users:
- the billing sheet's DEPOSITION PAGES, the pages of testimony only - from a transcript's first page
  of questions and answers to its last, leaving out its cover, appearances and index before and the
  reporter's certificate, errata and exhibits after (the office's answer, 2026-11-19);
- a deposition's SUMMARY, which is written from the same span (`testimony_span`). The senior
  reviewer, 2026-12-15: after he merged a deposition with its closing paperwork, its summary ended
  "On pages 31 to 33, the transcript contains the reporter's certificate, a cover letter for
  transcript review, and a blank errata sheet" - "Could we ensure it only includes the actual
  deposition in the summary". Measured read-only on the live box the next day: 50 of the 224
  deposition summaries there held a paragraph about nothing but such pages (45 of them the last
  paragraph, 10 the first), and 106 more opened a paragraph on them; in the deposition rows the
  first page of testimony came 4 to 6 pages in at the median, and the last 1 to 6 pages before the
  row's end (38 rows ran on 15 pages or more - exhibits).

A page with at least ``_MIN_QA_LINES`` lines that start with ``Q`` or ``A`` (after the transcript's
own line number) is a page of questions and answers, and such pages close together are one
transcript (`runs_of`). Measured on the live box (2026-11-19) against the reviewers' deposition
rows of 740 finished records: the count from the pages alone matched the count inside the
reviewers' rows exactly on 732 records and was off by more than 5 pages on 6.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from app.services.ocr import FRONT_MATTER_MARKER, UNNUMBERED_MARKER

# A line of questions and answers: an optional transcript line number, then Q or A and the words.
_QA_LINE = re.compile(r"(?m)^\s*(?:\d{1,2}\s+)?[QA][\.:]?\s+\S")
# A page with at least this many such lines is testimony. A transcript page holds 25 numbered
# lines; on the 228 deposition rows of the live box a page of testimony reads 4 or more, while
# outside them only 86 of 33,000 pages did (a report quoting a deposition, a page beside one).
_MIN_QA_LINES = 4
# Pages of testimony belong to one transcript when no more than this many pages without questions
# and answers lie between them: colloquy, a break, an exhibit read into the record. Between two
# transcripts lie the first one's certificate and errata and the next one's cover, appearances
# and index - on the live box 4 and 5 pages at the median.
_RUN_GAP = 6
# A run needs this many pages of testimony to be a transcript; fewer is a report quoting one. With
# 3 the live box counted 11 runs outside any deposition, with 5 only 3, and missed the same one row.
_MIN_RUN_PAGES = 5

# The line that opens each page of a deposition's marked text (`ocr.page_marker`, and the condensed
# reader's own markers): ``Page <n>:`` or the line naming a page with no printed number.
_MARKER = re.compile(
    r"(?m)^(?:Page (\d+):|"
    + re.escape(FRONT_MATTER_MARKER)
    + "|"
    + re.escape(UNNUMBERED_MARKER)
    + r")[ \t]*$"
)


def is_testimony(text: str) -> bool:
    """Whether a page's text is a page of a transcript's questions and answers."""
    return len(_QA_LINE.findall(text or "")) >= _MIN_QA_LINES


def runs_of(testimony: Iterable[int]) -> list[tuple[int, int]]:
    """``(first, last)`` page of each transcript's testimony, from its pages of testimony."""
    runs: list[list[int]] = []
    for page in sorted(set(testimony)):
        if runs and page - runs[-1][1] - 1 <= _RUN_GAP:
            runs[-1][1] = page
            runs[-1][2] += 1
        else:
            runs.append([page, page, 1])
    return [(first, last) for first, last, found in runs if found >= _MIN_RUN_PAGES]


def testimony_runs(texts: Mapping[int, str], pages: Iterable[int]) -> list[tuple[int, int]]:
    """``(first, last)`` page of each transcript's testimony among ``pages``, in page order."""
    return runs_of(p for p in pages if is_testimony(texts.get(p, "")))


@dataclass(frozen=True)
class Testimony:
    """A deposition's marked text cut to its testimony. ``first`` and ``last`` are the marker
    numbers of the first and last page kept, None for a page marked without one."""

    text: str
    first: int | None
    last: int | None


def testimony_span(marked: str) -> Testimony | None:
    """``marked`` - a deposition's text with a marker line opening each page - from its first page
    of testimony to its last, the pages between kept whole; None when it holds no transcript's worth
    of testimony (fewer than ``_MIN_RUN_PAGES`` pages), or nothing lies outside that span, so the
    caller keeps the text as it is."""
    starts = list(_MARKER.finditer(marked or ""))
    pages = []
    for i, start in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(marked)
        label = int(start.group(1)) if start.group(1) else None
        pages.append((label, marked[start.start() : end], marked[start.end() : end]))
    runs = runs_of(i for i, (_, _, body) in enumerate(pages) if is_testimony(body))
    if not runs:
        return None
    first, last = runs[0][0], runs[-1][1]
    if first == 0 and last == len(pages) - 1 and not marked[: starts[0].start()].strip():
        return None
    kept = pages[first : last + 1]
    return Testimony("".join(block for _, block, _ in kept), kept[0][0], kept[-1][0])
