"""A study or a lab is dated by the day it was done, not the day it was reported.

The senior reviewer's error log, 2026-12-17, three records in one day: "For imaging, the date of
service is the study (exam) date, not the report, dictation or approval date. The report header
lists 'Study date: ...' and 'Report date: ...'". One MRI in the same record had taken its study
date, so he also asked that the rule be applied consistently.

MEASURED read-only on the live box (2026-12-18), on draft rows of category 3 and 14 whose first
page labels one study, exam, service, procedure or collection date and one different report,
approval, dictation or release date:

    the draft took the STUDY date       215 rows - the reviewer moved NONE of them to the report date
    the draft took the REPORT date      192 rows - the reviewer moved 34 to the study date and
                                        retyped none the other way

So the study date is never the wrong one and the report date sometimes is: 150 of the 192 the
reviewer left alone, which is what rows of a record mostly get (dates are rarely retyped at all),
and nothing in the corpus argues for the report date.

THE RULE, deterministic, on the stored page text, after segmentation. A row is re-dated when every
one of these holds:
- it is a diagnostic study or a lab result (category 3 or 14);
- its first page labels exactly one study date, and exactly one different report date;
- its own date is that report date.
Anything less certain keeps the date it has. No model call.
"""

import re
from collections.abc import Callable

from app.services.admission_dates import _DATE, _day, _GAP, _row_day, _same_day

# Only a study and a lab: a visit's note carries a report date too, and its date of service is the
# day of the visit, which the model reads from the visit's own heading.
_DATED_BY_THE_STUDY = frozenset({"3", "14"})


def _labelled(label: str) -> re.Pattern:
    """A pattern for ``label`` followed by a date. The label is bracketed: an alternation left
    bare would match without a date at all."""
    return re.compile("(?:" + label + ")" + _GAP + "(?:" + _DATE + ")")


_STUDY = _labelled(
    r"\b(?:STUDY|EXAM(?:INATION)?|SERVICE|PROCEDURE|COLLECTION|ACQUISITION)\s{0,2}DATE\b"
    r"|\bDATES?\s{1,2}OF\s{1,2}(?:STUDY|EXAM(?:INATION)?|SERVICE|PROCEDURE|COLLECTION)\b"
    r"|\bCOLLECTED\b"
)
_REPORTED = _labelled(
    r"\b(?:REPORT|REPORTED|DICTAT\w*|TRANSCRIB\w*|APPROV\w*|SIGNED|RESULT\w*|RELEASE\w*"
    r"|VERIFIED|FINALI[SZ]ED|INTERPRET\w*)\s{0,2}(?:DATE|ON)?\b"
)


def _one_day(pattern: re.Pattern, page: str):
    """The single day ``pattern`` labels on ``page`` (repeats allowed), else None."""
    days = [day for match in pattern.finditer(page) if (day := _day(match)) is not None]
    if not days or any(not _same_day(day, days[0]) for day in days):
        return None
    return next((day for day in days if day[3] is not None), days[0])


def study_date(row: dict, page_text_fn: Callable[[int], str]) -> str | None:
    """The study date to give ``row``, or None to leave its date alone. Returns MM/DD/YYYY."""
    if str(row.get("category")) not in _DATED_BY_THE_STUDY:
        return None
    current = _row_day(row.get("date") or "")
    if current is None:
        return None
    first = (page_text_fn(int(row["start"])) or "").upper()
    if not first:
        return None
    study = _one_day(_STUDY, first)
    reported = _one_day(_REPORTED, first)
    if study is None or reported is None or _same_day(study, reported):
        return None
    if not _same_day(current, reported):
        return None
    year = study[3] if study[3] is not None else current[3]
    if year is None:
        return None
    return f"{study[0]:02d}/{study[1]:02d}/{year:04d}"


def date_studies_by_their_study_date(
    rows: list[dict], page_text_fn: Callable[[int], str]
) -> tuple[list[dict], int]:
    """Re-date each row `study_date` answers for; return the rows and how many moved."""
    moved = 0
    out = []
    for row in rows:
        date = study_date(row, page_text_fn)
        if date is not None:
            row = {**row, "date": date}
            moved += 1
        out.append(row)
    return out, moved
