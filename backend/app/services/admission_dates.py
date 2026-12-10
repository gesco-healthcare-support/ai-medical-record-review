"""A hospital paper with no date of service and no signed date is dated by its admission date.

The senior reviewer, 2026-12-09, on which date a document gets - for every kind of report: "First
of all if there is a Date of Service (DOS) we should take that date, otherwise we should look for a
date next to a doctor signature ... that is the time when report was signed, then third priority
comes admit date, then discharge date." Asked after a reviewer found one hospital stay's discharge
papers dated by the admission date on one row and the discharge date on the next.

MEASURED, read-only on the live box (2026-12-09), on draft rows whose first page labels an admission
date and a different discharge date. The model already follows the first two steps: where one of the
two dates is printed beside a signature, the draft took that date (117 of 120 rows signed on
admission, 74 of 77 signed on discharge) - so one stay's papers signed on different days rightly
carry different dates. The error is the third step. On 414 such rows of November and December drafts
with no date-of-service label, 74 neither date beside a signature took the DISCHARGE date, and on 58
of them the discharge date is printed only beside its own "discharge" label - nothing on the pages
dates the paper to that day. Telling the model the order in the segmentation prompt did not fix it:
replayed on the production windows of those records, today's wording took admission 37 and 36 times
and discharge 35 and 38 (two runs), the reviewer's order 30 and 44.

THE RULE, deterministic, on the stored page text, after segmentation: a row is re-dated to its
admission date only when every one of these holds.
- Its first page labels exactly one admission date and one different, later discharge date.
- No date anywhere on its pages follows a date-of-service label (date of service, DOS, visit,
  exam, evaluation, encounter or appointment date, date seen, and the date of a surgery,
  operation, procedure, study or collection).
- It is not a diagnostic study, an operative report or a lab result (3, 8, 14): those are dated
  by the day the study, operation or test was done.
- Neither of the two dates is printed beside a signature word (signed, signature, e-signed,
  authenticated, attested, verified, finalized, dictated, transcribed, cosigned).
- The row's date is the discharge date, and on the row's pages that date is printed only right
  after a "discharge" label - never on its own, in a note's heading or beside a name.
- It is at most `_MAX_PAGES` pages, the length measured.
Anything less certain keeps the date it has. No model call.
"""

import logging
import re
from collections.abc import Callable

logger = logging.getLogger(__name__)

_MAX_PAGES = 20

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("JAN", "JANUARY"),
            ("FEB", "FEBRUARY"),
            ("MAR", "MARCH"),
            ("APR", "APRIL"),
            ("MAY",),
            ("JUN", "JUNE"),
            ("JUL", "JULY"),
            ("AUG", "AUGUST"),
            ("SEP", "SEPT", "SEPTEMBER"),
            ("OCT", "OCTOBER"),
            ("NOV", "NOVEMBER"),
            ("DEC", "DECEMBER"),
        ),
        start=1,
    )
    for name in names
}
_MONTH_NAMES = "|".join(sorted(_MONTHS, key=len, reverse=True))
_DATE = (
    r"(?<!\d)(?P<m>\d{1,2})\s{0,2}[/.\-]\s{0,2}(?P<d>\d{1,2})\s{0,2}[/.\-]\s{0,2}"
    + r"(?P<y>\d{4}|\d{2})(?!\d)"
    + rf"|\b(?P<mn>{_MONTH_NAMES})\.?\s{{1,2}}(?P<dn>\d{{1,2}})(?:ST|ND|RD|TH)?,?\s{{1,2}}"
    + r"(?P<yn>\d{4})\b"
)
_DATE_RE = re.compile(_DATE)
# What may stand between a label and its date: a colon, a hash, a dash, brackets, a little space.
_GAP = r"[\s:#.\-)(]{0,6}"


def _labelled(label: str) -> re.Pattern:
    return re.compile(label + _GAP + "(?:" + _DATE + ")")


_ADMISSION = _labelled(r"\bADMI(?:T|TTED|SSION)(?:\s{1,2}DATE)?\b")
_DISCHARGE = _labelled(r"\bDISCH(?:ARGE|ARGED|\.)?(?:\s{1,2}DATE)?\b")
_SERVICE = _labelled(
    r"\b(?:DATES?\s{1,2}OF\s{1,2}SERVICE|D\.?\s?O\.?\s?S\.?|SERVICE\s{1,2}DATE"
    + r"|DATE\s{1,2}OF\s{1,2}VISIT|VISIT\s{1,2}DATE|DATE\s{1,2}OF\s{1,2}EXAM(?:INATION)?"
    + r"|EXAM(?:INATION)?\s{1,2}DATE|DATE\s{1,2}OF\s{1,2}EVALUATION|EVALUATION\s{1,2}DATE"
    + r"|ENCOUNTER\s{1,2}DATE|DATE\s{1,2}OF\s{1,2}ENCOUNTER|APPOINTMENT\s{1,2}DATE|DATE\s{1,2}SEEN"
    # The day of a procedure, a study or a test is that document's date of service too.
    + r"|DATE\s{1,2}OF\s{1,2}(?:SURGERY|OPERATION|PROCEDURE|STUDY|COLLECTION)"
    + r"|(?:SURGERY|OPERATION|PROCEDURE|STUDY|COLLECTION)\s{1,2}DATE|COLLECTED)\b"
)
# A study, an operation or a test is dated by the day it was done, whatever its first page says.
_DATED_BY_THE_PROCEDURE = frozenset({"3", "8", "14"})
_SIGNATURE = re.compile(
    r"\b(?:E-?SIGN\w*|SIGN(?:ED|ATURE)|COSIGN\w*|CO-SIGN\w*|AUTHENTICAT\w*|ATTEST\w*|VERIFIED"
    + r"|FINALI[SZ]ED|DICTAT\w*|TRANSCRIB\w*)\b"
)
# How near a signature word a date must sit to count as the date it was signed.
_SIGNED_BEFORE = 80
_SIGNED_AFTER = 40

# A day: month, day, the year's last two digits - and the full year when the page printed one.
type Day = tuple[int, int, int, int | None]


def _day(match: re.Match) -> Day | None:
    """The day a date match names, or None when it names no real day."""
    if match.group("m"):
        month, day, year = int(match.group("m")), int(match.group("d")), match.group("y")
    else:
        month, day, year = _MONTHS[match.group("mn")], int(match.group("dn")), match.group("yn")
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    full = int(year) if len(year) == 4 else None
    return (month, day, int(year) % 100, full)


def _same_day(a: Day, b: Day) -> bool:
    return a[:3] == b[:3]


def _labelled_days(pattern: re.Pattern, text: str) -> list[Day]:
    return [day for match in pattern.finditer(text) if (day := _day(match)) is not None]


def _row_day(value: str) -> Day | None:
    match = re.fullmatch(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*", value or "")
    if match is None:
        return None
    month, day, year = (int(match.group(i)) for i in (1, 2, 3))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return (month, day, year % 100, year)


def _one(days: list[Day]) -> Day | None:
    """The single day a list names (repeats allowed), or None when it names none or several."""
    if not days or any(not _same_day(day, days[0]) for day in days):
        return None
    return next((day for day in days if day[3] is not None), days[0])


def _occurrences(day: Day, pages: list[str]):
    """Every place `day` is printed on the pages: (page text, start, end)."""
    for text in pages:
        for match in _DATE_RE.finditer(text):
            found = _day(match)
            if found is not None and _same_day(found, day):
                yield text, match.start(), match.end()


def _beside_a_signature(day: Day, pages: list[str]) -> bool:
    return any(
        _SIGNATURE.search(text[max(0, start - _SIGNED_BEFORE) : start])
        or _SIGNATURE.search(text[end : end + _SIGNED_AFTER])
        for text, start, end in _occurrences(day, pages)
    )


def _date_start(match: re.Match) -> int:
    """Where the date in a match begins (a labelled match begins at its label)."""
    return match.start("m") if match.group("m") else match.start("mn")


def _only_at_the_discharge_label(day: Day, pages: list[str]) -> bool:
    """True when every place `day` is printed is the date a discharge label reads."""
    for text in pages:
        labelled = {
            _date_start(match)
            for match in _DISCHARGE.finditer(text)
            if (found := _day(match)) is not None and _same_day(found, day)
        }
        if any(start not in labelled for _text, start, _end in _occurrences(day, [text])):
            return False
    return True


def _full_year(day: Day, near: int) -> int:
    """The four-digit year of `day`, taking the century from `near` when the page printed two."""
    if day[3] is not None:
        return day[3]
    year = near // 100 * 100 + day[2]
    return year - 100 if year > near else year


def admission_date(row: dict, page_text_fn: Callable[[int], str]) -> str | None:
    """The admission date to give `row` under the senior reviewer's order, or None to leave it.

    None unless every condition in the module docstring holds. Returns MM/DD/YYYY."""
    start, end = int(row["start"]), int(row["end"])
    if end - start >= _MAX_PAGES or str(row.get("category")) in _DATED_BY_THE_PROCEDURE:
        return None
    current = _row_day(row.get("date") or "")
    if current is None:
        return None
    first = (page_text_fn(start) or "").upper()
    admitted = _one(_labelled_days(_ADMISSION, first))
    discharged = _one(_labelled_days(_DISCHARGE, first))
    if admitted is None or discharged is None or _same_day(admitted, discharged):
        return None
    if not _same_day(current, discharged):
        return None
    year_of_discharge = _full_year(discharged, current[3] or 0)
    year_of_admission = _full_year(admitted, year_of_discharge)
    if (year_of_admission, admitted[0], admitted[1]) >= (
        year_of_discharge,
        discharged[0],
        discharged[1],
    ):
        return None
    pages = [first] + [(page_text_fn(page) or "").upper() for page in range(start + 1, end + 1)]
    if any(_labelled_days(_SERVICE, text) for text in pages):
        return None
    if _beside_a_signature(admitted, pages) or _beside_a_signature(discharged, pages):
        return None
    if not _only_at_the_discharge_label(discharged, pages):
        return None
    return f"{admitted[0]:02d}/{admitted[1]:02d}/{year_of_admission:04d}"


def date_unsigned_hospital_papers(
    rows: list[dict], page_text_fn: Callable[[int], str]
) -> tuple[list[dict], int]:
    """Re-date each row `admission_date` answers for; return the rows and how many moved."""
    moved = 0
    out = []
    for row in rows:
        date = admission_date(row, page_text_fn)
        if date is not None:
            row = {**row, "date": date}
            moved += 1
        out.append(row)
    return out, moved
