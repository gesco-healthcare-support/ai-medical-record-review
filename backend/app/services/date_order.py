"""A row's date that reads its day and month the wrong way round is put right.

The senior reviewer's error log, 2026-12-17, on our model: a page headed "Date of Visit:
03-Sep-2024" was dated 03/09/2024 - "The day-month-year format was misread as month/day, flipping
the date to March 9 - which is also before the June 2024 injury. Dates written as DD-Mon-YYYY must
be parsed with the month name."

MEASURED read-only on the live box the same day, on Gemini's drafts: of 1,238 rows whose first page
prints a day-month-name date, 2 carried it with day and month swapped. Gemini reads these right; the
rule is for our model.

THE RULE, deterministic, on the stored page text, after segmentation. A row is re-dated to the date
its first page prints by the month's name when every one of these holds:
- its date is MM/DD/YYYY, both numbers 12 or less and not equal (else no swap can be read);
- its first page prints a date by the month's name whose day is the row's month and whose month is
  the row's day, in the row's year;
- the row's own date is printed nowhere on its first page, in figures or by the month's name.
Anything less certain keeps the date it has. No model call.
"""

import re
from collections.abc import Callable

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
_MONTH = r"(JAN(?:UARY)?|FEB(?:RUARY)?|MAR(?:CH)?|APR(?:IL)?|MAY|JUNE?|JULY?|AUG(?:UST)?" + (
    r"|SEPT?(?:EMBER)?|OCT(?:OBER)?|NOV(?:EMBER)?|DEC(?:EMBER)?)"
)
# "03-Sep-2024", "3 SEP 2024", "03 Sept. 2024"
_DAY_MONTH_YEAR = re.compile(rf"\b(\d{{1,2}})[-\s]{{1,3}}{_MONTH}\.?[-\s,]{{1,3}}(\d{{4}})\b", re.I)
# "Sep 3, 2024", "September 03 2024"
_MONTH_DAY_YEAR = re.compile(rf"\b{_MONTH}\.?\s{{1,3}}(\d{{1,2}}),?\s{{1,3}}(\d{{4}})\b", re.I)
# "09/03/2024", "9-3-24", "09.03.2024"
_FIGURES = re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2}|\d{4})\b")
_ROW_DATE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")


def _named_dates(text: str) -> set[tuple[int, int, int]]:
    """Every date the text prints by the month's name, as (month, day, year)."""
    found = set()
    for day, month, year in _DAY_MONTH_YEAR.findall(text):
        found.add((_month(month), int(day), int(year)))
    for month, day, year in _MONTH_DAY_YEAR.findall(text):
        found.add((_month(month), int(day), int(year)))
    return found


def _month(name: str) -> int:
    upper = name.upper()
    return _MONTHS.get(upper) or _MONTHS[upper[:3]]


def _figure_dates(text: str) -> set[tuple[int, int, int]]:
    """Every date the text prints in figures, read month first, as (month, day, year)."""
    found = set()
    for month, day, year in _FIGURES.findall(text):
        y = int(year)
        found.add((int(month), int(day), y + 2000 if y < 100 else y))
    return found


def swapped_date(row: dict, page_text_fn: Callable[[int], str]) -> str | None:
    """The date the row's first page prints by the month's name, when the row carries it with day
    and month swapped - see the module - else None."""
    match = _ROW_DATE.fullmatch(str(row.get("date") or "").strip())
    if match is None:
        return None
    month, day, year = (int(part) for part in match.groups())
    if month > 12 or day > 12 or month == day:
        return None
    text = page_text_fn(int(row["start"])) or ""
    named = _named_dates(text)
    if (day, month, year) not in named:
        return None
    if (month, day, year) in named | _figure_dates(text):
        return None
    return f"{day:02d}/{month:02d}/{year}"


def date_swapped_rows(
    rows: list[dict], page_text_fn: Callable[[int], str]
) -> tuple[list[dict], int]:
    """Re-date each row `swapped_date` answers for; return the rows and how many moved. The
    caller's rows are not changed."""
    moved = 0
    out = []
    for row in rows:
        date = swapped_date(row, page_text_fn)
        if date is not None:
            row = {**row, "date": date}
            moved += 1
        out.append(row)
    return out, moved
