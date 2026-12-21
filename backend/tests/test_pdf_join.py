"""Joining a PDF whose form fields are broken (`services/pdf_join`).

The live failure, 2026-12-21: a record that arrived as a filled-in billing form carried a field
whose /Parent points at an object the file does not hold, and `insert_pdf` died with
``FzErrorFormat: cannot find object in xref``. Word and the memo downloaded; the linked PDF and the
zip that holds it answered 500 nine times. The fixtures below build that corruption rather than
describe it: a form PDF with a field pointed at an xref number the file never had.
"""

import pymupdf
import pytest

from app.services import pdf_join
from app.services.pdf_join import BAKED, PLAIN, WITHOUT_FIELDS, insert_pages

VALUE = "TYPED VALUE"


def _form_pdf(pages: int = 3) -> bytes:
    """A PDF whose pages carry a filled-in text field each - the shape of an e-billed form."""
    doc = pymupdf.open()
    for n in range(pages):
        page = doc.new_page()
        page.insert_text((72, 72), f"page {n + 1}")
        widget = pymupdf.Widget()
        widget.field_name = f"field{n}"
        widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        widget.rect = pymupdf.Rect(72, 100, 300, 120)
        widget.field_value = f"{VALUE} {n}"
        page.add_widget(widget)
    data = doc.tobytes()
    doc.close()
    return data


def _broken(data: bytes) -> bytes:
    """``data`` with its first field pointing at an object the file does not hold."""
    doc = pymupdf.open("pdf", data)
    xrefs = [widget.xref for page in doc for widget in page.widgets()]
    doc.xref_set_key(xrefs[0], "Parent", f"{doc.xref_length() + 500} 0 R")
    out = doc.tobytes()
    doc.close()
    return out


def _text_of(document: pymupdf.Document) -> str:
    return "".join(page.get_text() for page in pymupdf.open("pdf", document.tobytes()))


def test_a_plain_join_of_a_broken_form_really_does_fail():
    """The premise. Without it the rest of this file proves nothing."""
    source = pymupdf.open("pdf", _broken(_form_pdf()))
    target = pymupdf.open()
    with pytest.raises(Exception):  # noqa: B017, PT011 - mupdf raises more than one type
        target.insert_pdf(source)


def test_a_broken_form_is_joined_by_drawing_its_fields_into_the_pages():
    source = pymupdf.open("pdf", _broken(_form_pdf()))
    target = pymupdf.open()

    assert insert_pages(target, source) == BAKED
    assert target.page_count == 3


def test_the_typed_values_survive_the_repair():
    """Why we bake rather than drop the fields: on the live record 39 of 40 values stayed readable
    this way, against 28 with the fields dropped."""
    source = pymupdf.open("pdf", _broken(_form_pdf()))
    target = pymupdf.open()

    insert_pages(target, source)

    text = _text_of(target)
    assert all(f"{VALUE} {n}" in text for n in range(3))


def test_the_pages_a_failed_attempt_left_behind_are_not_kept():
    """PyMuPDF copies the pages before the fields, so the failure leaves them in the target."""
    target = pymupdf.open()
    target.insert_pdf(pymupdf.open("pdf", _form_pdf(2)))  # something already there
    source = pymupdf.open("pdf", _broken(_form_pdf()))

    insert_pages(target, source)

    assert target.page_count == 5  # 2 + 3, not 2 + 3 + 3


def test_a_page_range_is_still_a_page_range_after_the_repair():
    source = pymupdf.open("pdf", _broken(_form_pdf()))
    target = pymupdf.open()

    assert insert_pages(target, source, from_page=0, to_page=1) == BAKED
    assert target.page_count == 2


def test_a_sound_file_is_joined_exactly_as_before(monkeypatch):
    """The repair is reached by a failure and nothing else: one record of the live box's 1,143."""
    repaired = []
    monkeypatch.setattr(pymupdf.Document, "bake", lambda *a, **k: repaired.append(1), raising=True)
    source = pymupdf.open("pdf", _form_pdf())
    target = pymupdf.open()

    assert insert_pages(target, source) == PLAIN
    assert target.page_count == 3
    assert repaired == []


def test_fields_that_cannot_be_drawn_in_are_dropped_rather_than_the_pages(monkeypatch):
    def no_bake(self, *args, **kwargs):
        raise RuntimeError("cannot bake")

    monkeypatch.setattr(pymupdf.Document, "bake", no_bake)
    source = pymupdf.open("pdf", _broken(_form_pdf()))
    target = pymupdf.open()

    assert insert_pages(target, source) == WITHOUT_FIELDS
    assert target.page_count == 3


def test_the_first_failure_is_what_the_caller_is_told_about(monkeypatch):
    """When no repair works the caller sees the real cause, not whatever the last attempt said."""

    tries = []

    def never(self, *args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            raise pymupdf.mupdf.FzErrorFormat("cannot find object in xref (1886 0 R)")
        raise RuntimeError("whatever the repair ran into")

    monkeypatch.setattr(pymupdf.Document, "insert_pdf", never)
    source = pymupdf.open("pdf", _form_pdf())
    target = pymupdf.open()

    with pytest.raises(pymupdf.mupdf.FzErrorFormat, match="1886"):
        insert_pages(target, source)


def test_a_source_that_was_already_asked_for_without_fields_is_not_baked(monkeypatch):
    """`widgets=False` from the caller is the caller's decision; a failure there is not ours to
    repair by baking the fields in."""
    baked = []
    monkeypatch.setattr(pymupdf.Document, "bake", lambda *a, **k: baked.append(1))

    def fails(self, *args, **kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(pymupdf.Document, "insert_pdf", fails)
    target = pymupdf.open()
    source = pymupdf.open("pdf", _form_pdf())

    with pytest.raises(RuntimeError):
        insert_pages(target, source, widgets=False)

    assert baked == []


def test_the_module_says_which_path_it_took():
    """The three answers are the module's contract: tests and logs read them."""
    assert (PLAIN, BAKED, WITHOUT_FIELDS) == ("plain", "baked", "without form fields")
    assert pdf_join.insert_pages.__doc__


def test_the_linked_pdf_of_a_record_with_broken_form_fields_is_built(tmp_path):
    """End to end over the export that failed: the summary letter, then every page of the record."""
    from app.services.linked_pdf import build_linked_pdf
    from app.services.reporting import ReportDetails

    source = tmp_path / "record.pdf"
    source.write_bytes(_broken(_form_pdf()))
    entries = [
        {
            "summaryDate": "01/01/2020",
            "linkTitle": "HEALTH INSURANCE CLAIM FORM (Pages 1-1)",
            "summaryText": "Body text.",
            "startPage": 1,
        }
    ]

    data = build_linked_pdf(
        str(source),
        entries,
        num_pages=3,
        patient_name="Synthetic Patient",
        patient_dob="01/01/1990",
        qme_or_ame="QME",
        details=ReportDetails(lawfirm="Example Firm"),
    )

    built = pymupdf.open("pdf", data)
    assert built.page_count > 3  # the letter's pages and the record's three
    text = "".join(page.get_text() for page in built)
    assert all(f"{VALUE} {n}" in text for n in range(3))


def test_a_record_is_still_put_together_from_a_file_with_broken_form_fields(tmp_path):
    """The same corruption at the other end: a file the office received. It was refused as
    unreadable before, so the record could not be uploaded at all."""
    from app.services.received_files import combine

    first = tmp_path / "letter.pdf"
    first.write_bytes(_form_pdf(1))
    second = tmp_path / "bills.pdf"
    second.write_bytes(_broken(_form_pdf()))
    out = tmp_path / "joined.pdf"

    parts = combine([(str(first), "advocacy_letter"), (str(second), "records")], str(out))

    assert [(p.kind, p.start, p.end) for p in parts] == [
        ("advocacy_letter", 1, 1),
        ("records", 2, 4),
    ]
    joined = pymupdf.open(str(out))
    assert joined.page_count == 4
