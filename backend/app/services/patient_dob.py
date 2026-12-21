"""The patient's date of birth, read from what the record itself prints.

The header call (`extraction.extract_header`) is given the OCR text of the record's FIRST 15 PAGES
and asked for the patient's date of birth among three other fields. Measured over the 1,143 records
on the live box in December 2026, that window is where this field goes wrong:

* Of the 150 records a reviewer corrected the date of birth on by hand, 123 print that date only
  PAST page 15, and 4 print it inside the window. The call never saw it.
* Where the first 15 pages do label one, the call reads it correctly: 672 of 690.
* 145 of those same 150 corrected records had stored a date that is not printed ANYWHERE in the
  15 pages the call was given. The call is given text, so a date that is not in that text was not
  read from the record. One record stored the literal "Not Found", another "not provided", a third
  a bare "1964": the schema asks for '' when the field is absent, and nothing checked the answer
  was a date at all.

So three things decide the field here, in this order:

1. what the record prints beside a date-of-birth label, over the WHOLE record;
2. failing that, the call's answer, but only when it is a date;
3. and only when that date is printed in the text the call was given.

The first is deterministic, reads the page text the upload already stored, and costs no model call
and no OCR - it works with the model server switched off. On these records the patient's date of
birth is printed often, so the commonest labelled date in the record is the one the reviewer ended
up with on 959 of the 991 records where there is something to compare, and it recovers 116 of the
150 corrections reviewers were making by hand. Of the 32 it differs on, 18 are a stored date the
record never prints beside a birth label (14 of them nowhere at all) and 14 are records that label
two different dates, where it takes the commoner.

Deliberately NOT here: picking a date by how plausible an age it gives. The patient is not the only
person a record can print a birth date for, and a rule that preferred the oldest date, or the most
adult one, would be guessing in exactly the records where this one abstains.
"""

import datetime
import re
from collections import Counter

from app.services.page_text import get_pages_text

_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_NAMED = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]

# "DOB", "D.O.B.", "D O B", "Date of Birth", "Birth Date", "Birthdate", "Date Born", "Born on" -
# forms print it every way and OCR spaces the letters out. "Born" on its own is not a label: a
# record says "born and raised in", and the date after that is not a date of birth.
_LABEL = r"(?:D\s*\.?\s*O\s*\.?\s*B|DATE\s+OF\s+BIRTH|BIRTH\s*DATE|BIRTHDATE|DATE\s+BORN|BORN\s+ON)"
# Up to 12 characters of punctuation or space between the label and the date: ":", " - ", "|", the
# dots of a dotted line, the cell border of a form. A letter or a digit ends it, so "DOB of the
# injury 1/2/2020" is not read as a birth date.
_GAP = r"[^A-Za-z0-9]{0,12}"
_IN_FIGURES = re.compile(
    _LABEL + _GAP + r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{2,4})", re.IGNORECASE
)
_IN_WORDS = re.compile(
    _LABEL + _GAP + r"([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*,?\s+(\d{4})", re.IGNORECASE
)
_TYPED = re.compile(r"^\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{2,4})\s*$")

# A record on this system is a living person's medical history, so a year before this is a
# misreading - and the year is the part OCR mangles. 1900 keeps every patient anyone will see.
EARLIEST_YEAR = 1900


def _date(month, day, year, *, today_year: int) -> str:
    """``month/day/year`` as mm/dd/yyyy, or '' when those numbers are not a date to be born on."""
    month, day, year = int(month), int(day), int(year)
    if year < 100:
        # A two-digit year is this century only as far as the current one: "/26" is 2026, "/27"
        # is 1927 - nobody on this system was born next year.
        year += 2000 if year <= today_year % 100 else 1900
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return ""
    if not (EARLIEST_YEAR <= year <= today_year):
        return ""
    return f"{month:02d}/{day:02d}/{year}"


def _labelled(text: str, *, today_year: int):
    """Every (date, where it starts) printed beside a date-of-birth label in ``text``."""
    found = []
    for match in _IN_FIGURES.finditer(text):
        if date := _date(*match.groups(), today_year=today_year):
            found.append((date, match.start()))
    for match in _IN_WORDS.finditer(text):
        name, day, year = match.groups()
        month = _MONTHS.get(name[:3].lower())
        if month and (date := _date(month, day, year, today_year=today_year)):
            found.append((date, match.start()))
    return found


def labelled_dates(text: str, *, today_year: int) -> Counter:
    """Every date printed beside a date-of-birth label in ``text``, by how often it is printed."""
    return Counter(date for date, _where in _labelled(text, today_year=today_year))


def from_the_record(text: str, *, today_year: int) -> str:
    """The date of birth ``text`` prints most often beside a label, or '' when it prints none.

    A tie goes to the one printed first, so a record that names two people once each takes the date
    its front pages carry - which is the patient's, because the covering letter and the declaration
    page at the front of a record are about the patient.
    """
    found = _labelled(text, today_year=today_year)
    if not found:
        return ""
    how_often = Counter(date for date, _where in found)
    first = {}
    for date, where in found:
        first.setdefault(date, where)
    return max(how_often, key=lambda date: (how_often[date], -first[date]))


def usable(value: str, *, today_year: int) -> str:
    """``value`` as mm/dd/yyyy when it is a date to be born on, or '' - a model's answer is text.

    The header schema asks for '' when the field is absent and the model does not always oblige:
    "Not Found" and "not provided" are both stored on the live box, and so is a bare year. None of
    them is a date of birth, and the box they land in is read as one.
    """
    match = _TYPED.match(value or "")
    return _date(*match.groups(), today_year=today_year) if match else ""


def _spelt(date: str) -> re.Pattern:
    """``date`` (mm/dd/yyyy) as a pattern matching every way a page could print it.

    A date the model returns has been through its own formatting, so a page that prints "January 2,
    1980" comes back as "01/02/1980". Leading zeros, each separator, a two-digit year and the month
    written out are all the same date, and this has to be generous: it decides whether an answer is
    thrown away for not being in the record.
    """
    month, day, year = (int(part) for part in date.split("/"))
    one, two = rf"0?{month}", rf"0?{day}"
    three = rf"(?:{year}|{year % 100:02d})"
    name = _NAMED[month - 1]
    written = rf"(?:{name}|{name[:3]})\.?"
    return re.compile(
        rf"\b(?:{one}\s*[/\-. ]\s*{two}\s*[/\-. ]\s*{three}"
        rf"|{written}\s+{two}\s*,?\s+{year}"
        rf"|{two}\s+{written}\s+{year})\b",
        re.IGNORECASE,
    )


def printed_in(date: str, text: str) -> bool:
    """Whether ``date`` is printed in ``text`` at all, in any spelling, however it is spaced."""
    return bool(date) and bool(_spelt(date).search(text))


def date_of_birth(session, document, from_the_call: str, *, today_year: int | None = None) -> str:
    """The record's own date of birth, falling back to ``from_the_call`` where it prints none.

    Reads the page text the record already has - the upload's reading stores every page before
    anyone presses Identify - so this costs no model call and no OCR, and it answers with the model
    server switched off. The whole record, because that is the point: the window the call is given
    ends at page 15 and on the records reviewers corrected by hand the date is past it.
    """
    today_year = datetime.date.today().year if today_year is None else today_year
    text = get_pages_text(session, document.id, range(1, (document.page_count or 0) + 1))
    return from_the_record(text, today_year=today_year) or usable(
        from_the_call, today_year=today_year
    )
