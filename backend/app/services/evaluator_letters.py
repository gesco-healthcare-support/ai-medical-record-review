"""A letter to the evaluator is not the evaluator's report.

The senior reviewer, 2026-12-15, on the Gemini box: advocacy and interrogatory letters still come out
as QME/AME evaluations (13). His example is a six-page letter from counsel to the panel QME, which
the segmenter titled from its subject line ("PANEL QUALIFIED MEDICAL EXAMINATION"); the title rule
for the evaluator then filed it 13 and ticked it for summary. He asked whether such letters could
have a category of their own that starts unticked, "so that it can distinguish them better".

The title cannot tell them apart - the subject line names the evaluation the letter is about - but
the pages can. MEASURED, read-only on the live box (2026-12-16), over the 1,004 finished records: of
the draft rows filed 12 or 13 that start in a record's first `FRONT_PAGES` pages, reviewers unticked
509 and kept 42 as the evaluator's report (14 more were re-filed and ticked). The rule below matches
269 of those rows, and reviewers had unticked 263 (97.8%). Past that point it matched 11 rows, 5
unticked and 6 kept - no better than a coin - so it does not apply there. Its three signals, read
from the row's first `LETTER_PAGES` pages (a letter signs on its last page; the cascade's own three
pages missed the signature on 72 of these letters):
- the first page greets a doctor: "Dear Dr.", "Dear Doctor", "Dear Sir", "Dear Mr./Ms./Mrs.";
- it is signed by counsel or closes as a letter: Esq., attorneys for, law office, LLP, APC;
  sincerely, very truly, respectfully;
- it asks the evaluator for something: "please address / comment / provide / discuss / opine",
  "questions for the QME", "we ask that you".
The uploader's own "advocacy letter" file label was no help: of the 38 rows filed 12 or 13 inside
such a file, 12 were reports reviewers kept.

Such a row is filed General (100), which starts unticked, and titled ADVOCACY LETTER - the words
reviewers most often retyped it with (a joint or interrogatory letter they titled "advocacy" too,
36 times against 14). Rows filed anything else are left alone: a letter already filed General needs
nothing (356 rows), and the 5 filed as requests (10) are the request rules' business. No model
call. Both models.
"""

import re

EVALUATOR_CATEGORIES = frozenset({"12", "13"})
FRONT_PAGES = 12
LETTER_PAGES = 8
# Eight pages of a dense letter run past the cascade's 12,000 characters; the signature is on the
# last of them.
LETTER_CHARS = 40_000
LETTER_TITLE = "ADVOCACY LETTER"

_SALUTATION = re.compile(r"\bdear\s+(?:dr|doctor|sir|madam|mr|ms|mrs)\b", re.IGNORECASE)
_SIGNED_AS_A_LETTER = re.compile(
    r"\besq\b|\besquire\b|\battorneys?\s+(?:for|at\s+law)\b|\blaw\s+(?:offices?|group|firm)\b"
    r"|\bllp\b|\bapc\b|\bsincerely\b|\bvery\s+truly\b|\brespectfully\b",
    re.IGNORECASE,
)
_ASKS_THE_EVALUATOR = re.compile(
    r"please\s+(?:address|comment|provide|discuss|opine)"
    r"|\bquestions?\s+(?:for|to)\s+(?:the\s+)?(?:qme|ame|evaluator|doctor)"
    r"|we\s+(?:ask|request)\s+that\s+you",
    re.IGNORECASE,
)


def may_be_a_letter(row) -> bool:
    """Whether ``row`` is one the rule reads at all: filed as an evaluation (12, 13) and starting
    in the record's first `FRONT_PAGES` pages."""
    return str(row.get("category")) in EVALUATOR_CATEGORIES and int(row["start"]) <= FRONT_PAGES


def greets_a_doctor(first_page: str) -> bool:
    """Whether a row's first page opens a letter to a doctor - the first signal, asked first so a
    row that does not is never read further."""
    return bool(_SALUTATION.search(first_page or ""))


def is_letter_to_the_evaluator(first_page: str, letter: str) -> bool:
    """Whether a row whose first page is ``first_page`` and whose first `LETTER_PAGES` pages read
    ``letter`` is a letter to the evaluator - see the note above."""
    return (
        greets_a_doctor(first_page)
        and bool(_SIGNED_AS_A_LETTER.search(letter or ""))
        and bool(_ASKS_THE_EVALUATOR.search(letter or ""))
    )
