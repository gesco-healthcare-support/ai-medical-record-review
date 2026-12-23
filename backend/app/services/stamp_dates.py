"""A form's date is the day it was signed or served, never the day someone stamped it.

The senior reviewer's logs of 2026-12-18, 12-21 and 12-22 report the same mistake five times, on
both models and on four different document types:

- a Request for Authorization dated 09/16/2026, the insurer's received stamp ("SCIF RECD DATE"),
  where the form is signed 08/14/2026: "Take the DOS from the signature date on the form, never a
  received or bill stamp";
- a second RFA dated from a bill header, signed the day before;
- a Request for Authorization dated by the fax transmission date in the page header: "The date of
  an RFA is the signature date on the form. Never use the fax header date";
- a Work Activity Status Report dated by its fax transmission date instead of its Service Date:
  "DOS = the form's Service Date, not the fax header or transmission date";
- a charting note dated by the print date in the page footer instead of the visit date the
  Charting Summary gives.

His changelog puts it as one rule: "Never use a fax header, print, received or transmission date
as the date of service. For an RFA, use the signature date on the form."

Three passes already date a row from its own pages - `admission_dates` for a hospital paper with
no date of service, `date_order` for a day and month read the wrong way round, `study_dates` for a
study dated by the day it was reported. This is the fourth and the same shape: deterministic, on
the stored page text, after segmentation, no model call.

THE RULE. A row is re-dated to the date its first page gives as the document's OWN when every one
of these holds:

- its first page labels exactly ONE own-date - a date of service, visit, exam or encounter date, a
  signature date, or the date the form was served - and exactly ONE different STAMP date: a fax,
  received, printed, entered, scanned, transmitted or bill date;
- the row's date is that stamp date, so the pass only ever moves a row OFF a stamp;
- the stamp date is printed nowhere on the row's pages except right after a stamp label, so a day
  that is also the day of the visit is left alone. That guard is also what makes a page whose own
  date and stamp date are the SAME day abstain, so there is no separate check for it: such a page
  always prints that day at its own label, which is outside every stamp span. A mutation run
  showed the separate check could never change an answer, and it was taken out rather than left as
  code no test can reach;
- the row is at most `_MAX_PAGES` pages. A long report has many dates and its own heading; this
  answers the one-page and two-page forms the reviewer reported.

`study_dates` runs first and owns categories 3 and 14, so a study's report date is settled there;
this pass leaves those two alone rather than second-guessing it. Anything less certain keeps the
date it has.
"""

import logging
import re
from collections.abc import Callable

from app.services.admission_dates import _DATE, _day, _GAP, _row_day, _same_day

logger = logging.getLogger(__name__)

# The reported forms are one or two pages; the charting note was six. A long report carries dates
# of every kind and takes its own from its heading, which the model reads well.
_MAX_PAGES = 8

# Dated by the day the study or test was done, which `study_dates` settles from the same labels.
_SETTLED_ELSEWHERE = frozenset({"3", "14"})


def _labelled(label: str) -> re.Pattern:
    """A pattern for ``label``, an optional trailing "DATE" or "ON", then a date.

    The label is bracketed: an alternation left bare would match without a date at all. The
    optional word is why this is not `admission_dates._labelled` - a received stamp prints
    "SCIF RECD DATE 09/15/2026", where the keyword and its date have a whole word between them,
    and that word is not in `_GAP`.
    """
    return re.compile(
        "(?:" + label + r")(?:\s{1,2}(?:DATE|DATED|ON))?" + _GAP + "(?:" + _DATE + ")"
    )


# What the document says about ITSELF: when the service happened, when it was signed, when it was
# served. `admission_dates._SERVICE` is the same list of service labels; the signature and service
# labels are this pass's own, because a stamp never carries them.
_OWN = _labelled(
    r"\b(?:DATES?\s{1,2}OF\s{1,2}SERVICE|D\.?\s?O\.?\s?S\.?|SERVICE\s{1,2}DATE"
    r"|DATE\s{1,2}OF\s{1,2}VISIT|VISIT\s{1,2}DATE|DATE\s{1,2}OF\s{1,2}EXAM(?:INATION)?"
    r"|EXAM(?:INATION)?\s{1,2}DATE|DATE\s{1,2}OF\s{1,2}EVALUATION|EVALUATION\s{1,2}DATE"
    r"|ENCOUNTER\s{1,2}DATE|DATE\s{1,2}OF\s{1,2}ENCOUNTER|APPOINTMENT\s{1,2}DATE|DATE\s{1,2}SEEN"
    r"|REQUESTING\s{1,2}PHYSICIAN\s{1,2}SIGNATURE\s{1,2}DATE"
    r"|SIGNATURE\s{1,2}DATE|DATE\s{1,2}SIGNED|SIGNED\s{1,2}(?:ON|DATE)|DATE\s{1,2}OF\s{1,2}SERVICE"
    r"|DATE\s{1,2}SERVED|DATE\s{1,2}OF\s{1,2}SERVICE\s{1,2}OF\s{1,2}THIS\s{1,2}DOCUMENT)\b"
)

# What someone did to the PAPER afterwards. "RECD" is how a received stamp usually prints.
_STAMP = _labelled(
    r"\bFAX(?:ED)?\s{0,2}(?:DATE|SENT|TRANSMI\w*)?|DATE\s{1,2}FAXED|TRANSMI\w*\s{1,2}DATE"
    r"|RECEIVED|RECD|REC'?D|DATE\s{1,2}RECEIVED|RECEIVED\s{1,2}DATE"
    r"|PRINT(?:ED)?\s{0,2}(?:ON|DATE)?|DATE\s{1,2}PRINTED"
    r"|ENTERED\s{0,2}(?:ON|DATE)?|DATE\s{1,2}ENTERED|SCAN(?:NED)?\s{1,2}(?:ON|DATE)"
    r"|BILL\s{1,2}DATE|DATE\s{1,2}BILLED|STATEMENT\s{1,2}DATE\b"
)


def _one_day(pattern: re.Pattern, page: str):
    """The single day ``pattern`` labels on ``page`` (repeats allowed), else None."""
    days = [day for match in pattern.finditer(page) if (day := _day(match)) is not None]
    if not days or any(not _same_day(day, days[0]) for day in days):
        return None
    return next((day for day in days if day[3] is not None), days[0])


def _printed_away_from_a_stamp(day, text: str) -> bool:
    """True where ``text`` prints ``day`` somewhere that is NOT a stamp's own date.

    The guard that keeps the pass off a form faxed the day of the visit: there the same day is
    printed beside the service label too, and nothing says the row took it from the stamp.
    """
    stamped = [(match.start(), match.end()) for match in _STAMP.finditer(text)]
    for match in re.finditer(_DATE, text):
        here = _day(match)
        if here is None or not _same_day(here, day):
            continue
        if not any(start <= match.start() and match.end() <= end for start, end in stamped):
            return True
    return False


def own_date(row: dict, page_text_fn: Callable[[int], str]) -> str | None:
    """The date to give ``row``, or None to leave its date alone. Returns MM/DD/YYYY."""
    if str(row.get("category")) in _SETTLED_ELSEWHERE:
        return None
    start, end = int(row["start"]), int(row["end"])
    if end - start + 1 > _MAX_PAGES:
        return None
    current = _row_day(row.get("date") or "")
    if current is None:
        return None
    first = (page_text_fn(start) or "").upper()
    if not first:
        return None
    own = _one_day(_OWN, first)
    stamp = _one_day(_STAMP, first)
    if own is None or stamp is None:
        return None
    if not _same_day(current, stamp):
        return None
    for page in range(start, end + 1):
        if _printed_away_from_a_stamp(stamp, (page_text_fn(page) or "").upper()):
            return None
    year = own[3] if own[3] is not None else current[3]
    if year is None:
        return None
    return f"{own[0]:02d}/{own[1]:02d}/{year:04d}"


def date_forms_by_their_own_date(
    rows: list[dict], page_text_fn: Callable[[int], str]
) -> tuple[list[dict], int]:
    """Re-date each row `own_date` answers for; return the rows and how many moved."""
    moved = 0
    out = []
    for row in rows:
        date = own_date(row, page_text_fn)
        if date is not None:
            row = {**row, "date": date}
            moved += 1
        out.append(row)
    return out, moved
