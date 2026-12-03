"""Pages received follows the office count (a reviewer's ask, 2026-12-02): on a record put together
from received files, the header's Pages received shows - and the letter counts - the office count
the upload already has, until a reviewer types another number. Synthetic records only.

Model: `Document.office_pages`, `Document.letter_pages_received`, `Document.listing`. Routes: PUT
/api/documents/{id}/header (api/documents.py `_typed_pages_received`), and the letter's count
(`_letter_pages`, `_record_accounting`). Prefill: services/extraction.py."""

import io
from datetime import date
from types import SimpleNamespace

import docx
import pymupdf
import pytest
from rq import Queue
from sqlalchemy import select

from app.api import documents as documents_api
from app.auth.password import MrrPasswordHelper
from app.config import get_settings
from app.db import get_sessionmaker
from app.models import NOT_COUNTED_KINDS, AuditLog, Document, ReviewRow, User
from app.schemas.documents import ExportPayload
from app.services import billing_sheet, extraction, received_files
from app.worker.queues import OCR_QUEUE, get_redis
from tests.conftest import lanes, unique_test_email

_PASSWORD = "Str0ng#pw1"
_DAY = date(2026, 11, 3)


@pytest.fixture(autouse=True)
def _tmp_uploads(tmp_path, monkeypatch):
    # Uploads are PHI at rest: keep them in a per-test tmp dir that pytest removes.
    monkeypatch.setattr(get_settings(), "upload_folder", str(tmp_path))


@pytest.fixture(autouse=True)
def _no_model_no_ocr(monkeypatch):
    """No model call and no Tesseract run leave a test: the keyword rules guess each file."""
    monkeypatch.setattr(received_files, "extract_text_from_selected_pages", lambda *a, **k: "")

    def off(stage):
        raise ConnectionError("no model in tests")

    monkeypatch.setattr(received_files, "provider_for_stage", off)


@pytest.fixture(autouse=True)
def _empty_queues():
    queue = Queue(OCR_QUEUE, connection=get_redis())
    queue.empty()
    yield
    queue.empty()
    lanes("segment").empty()


def _pdf(pages: int) -> bytes:
    with pymupdf.open() as doc:
        for _ in range(pages):
            doc.new_page(width=72, height=72)
        return doc.tobytes()


def _part(kind: str, start: int, end: int) -> dict:
    return {"kind": kind, "start": start, "end": end}


def _received(**fields) -> Document:
    """A record put together from received files: a letter, 5 pages of records, a 2-page internal
    email and an envelope - 9 pages, 6 of them counted."""
    parts = [
        _part("advocacy_letter", 1, 1),
        _part("records", 2, 6),
        _part("email", 7, 8),
        _part("envelope", 9, 9),
    ]
    return Document(**({"page_count": 9, "received_on": _DAY, "received_parts": parts} | fields))


# --- the model ------------------------------------------------------------------------------------


def test_the_office_count_is_every_page_received_but_the_email_and_the_envelope():
    """DEMONSTRATES: the count the office makes - the letter and the records, not the pages the
    office adds (its internal email) nor the envelope."""
    assert _received().office_pages() == 6


def test_a_count_typed_on_the_billing_sheet_is_the_office_count():
    """DEMONSTRATES: the uploader's own count wins over the worked-out one. GUARD: a typed 0 is
    no count of pages received at all."""
    assert _received(office_count=5).office_pages() == 5
    assert _received(office_count=0).office_pages() is None


def test_one_file_uploaded_with_the_form_is_counted_whole():
    """GUARD: one file sent as records counts every page; a record put together before its files
    were listed counts the file."""
    assert _received(page_count=7, received_parts=[_part("records", 1, 7)]).office_pages() == 7
    assert _received(page_count=7, received_parts=None).office_pages() == 7


def test_a_record_uploaded_as_one_pdf_before_the_form_has_no_office_count():
    """GUARD: no received files, no office count - such a record reads as it always did."""
    old = Document(page_count=40, received_on=None, received_parts=None)
    assert old.office_pages() is None
    assert old.letter_pages_received() is None
    assert old.listing()["pages_received"] == ""


def test_a_count_the_reviewer_typed_wins_over_the_office_count():
    """GUARD: Pages received typed in the header is what the reviewer said, and stays so."""
    typed = _received(pages_received=12)
    assert typed.letter_pages_received() == 12
    assert typed.listing()["pages_received"] == 12


def test_the_header_shows_the_office_count_when_nobody_typed_one():
    """DEMONSTRATES: the reviewer's ask - Pages received is filled from the upload."""
    record = _received()
    assert record.letter_pages_received() == 6
    assert record.listing()["pages_received"] == 6


def test_the_billing_sheet_and_the_header_count_the_same_pages():
    """GUARD: one rule. The sheet's worked-out count of a record with no condensed transcript is
    the header's, and both leave out the same kinds of file."""
    record = _received()
    assert billing_sheet.NOT_COUNTED_KINDS is NOT_COUNTED_KINDS
    assert len(billing_sheet.counted_pages(record.received_parts, 9)) == record.office_pages()


def test_a_letter_stated_count_is_never_filled_over_the_office_count():
    """GUARD: the header's prefill (HEADER_PREFILL_FIELDS) leaves Pages received to the office
    count where there is one; its other fields still fill."""
    found = {"doctor": "Pelton", "pages_received": "7"}
    empty = dict.fromkeys(("attorney_name", "doctor", "letter_date", "pages_received"))
    counted = SimpleNamespace(page_count=9, office_pages=lambda: 6, **empty)
    uncounted = SimpleNamespace(page_count=9, office_pages=lambda: None, **empty)

    assert extraction.prefill_letter_fields(counted, found) == ["doctor"]
    assert counted.pages_received is None
    assert extraction.prefill_letter_fields(uncounted, found) == ["doctor", "pages_received"]
    assert uncounted.pages_received == 7


# --- through the routes ---------------------------------------------------------------------------


def _user() -> str:
    email = unique_test_email()
    with get_sessionmaker()() as session:
        session.add(
            User(
                email=email,
                name="Synthetic",
                password=MrrPasswordHelper().hash(_PASSWORD),
                active=True,
                is_admin=False,
            )
        )
        session.commit()
    return email


async def _login(client) -> None:
    await client.post("/api/auth/logout")
    email = _user()
    resp = await client.post("/api/auth/login", data={"username": email, "password": _PASSWORD})
    assert resp.status_code == 204


_FIELDS = {
    "last_name": "Synthetic",
    "first_name": "Patient",
    "patient_id": "801234",
    "date_received": "2026-11-03",
    "appointment_date": "2026-12-01",
    "records_from": "applicant",
    "visit_type": "QME",
    "interpreter": "no",
}

# A 1-page letter, 3 pages of records and a 2-page internal email: 6 pages, office count 4.
_FILES = [("advocacy_letter", _pdf(1)), ("records", _pdf(3)), ("email", _pdf(2))]


async def _upload(client) -> str:
    tokens = []
    for i, (_, body) in enumerate(_FILES):
        resp = await client.post(
            "/api/documents/combine/files",
            files={"pdf": (f"part{i}.pdf", body, "application/pdf")},
        )
        assert resp.status_code == 201, resp.text
        tokens.append(resp.json()["token"])
    data = {**_FIELDS, "kinds": [kind for kind, _ in _FILES], "tokens": tokens}
    resp = await client.post("/api/documents/combine", data=data)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


_HEADER = (
    "patient_first_name",
    "patient_last_name",
    "patient_dob",
    "law_firm",
    "attorney_name",
    "doctor",
    "letter_type",
    "letter_date",
    "pages_received",
)


async def _save_header(client, doc_id: str, **changes):
    """What the header bar sends: every field as it shows them, with ``changes``."""
    shown = (await client.get(f"/api/documents/{doc_id}")).json()
    body = {field: str(shown.get(field) or "") for field in _HEADER} | changes
    resp = await client.put(f"/api/documents/{doc_id}/header", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _set_office_count(client, doc_id: str, value: str) -> None:
    """The uploader corrects the office count (Edit upload)."""
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    body = {key: got[key] for key in (*_FIELDS, "claim_numbers", "location", "doctor")}
    body |= {"previous_visit": got["previous_visit"], "declared_pages": got["declared_pages"]}
    body["files"] = [{"part": f["part"], "kind": f["kind"]} for f in got["files"]]
    body |= {"files_version": got["files_version"], "office_count": value}
    resp = await client.put(f"/api/documents/{doc_id}/upload", json=body)
    assert resp.status_code == 200, resp.text


def _stored(doc_id: str) -> int | None:
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        assert document is not None
        return document.pages_received


def _header_edits(doc_id: str) -> list[str | None]:
    with get_sessionmaker()() as session:
        return list(
            session.scalars(
                select(AuditLog.detail)
                .where(AuditLog.document_id == doc_id, AuditLog.action == "header.edit")
                .order_by(AuditLog.id)
            ).all()
        )


async def test_an_uploaded_records_header_shows_its_office_count(client):
    """DEMONSTRATES: the reviewer opens the record and Pages received already says 4 - the
    letter and the records, not the office's email."""
    await _login(client)
    doc_id = await _upload(client)

    shown = (await client.get(f"/api/documents/{doc_id}")).json()

    assert (shown["page_count"], shown["pages_received"]) == (6, 4)
    assert _stored(doc_id) is None


async def test_the_header_saving_itself_keeps_following_the_office_count(client):
    """DEMONSTRATES: the header saves itself whole, so it sends the shown count back on any edit.
    That is stored as "not typed" - no change in the audit - and a later correction of the office
    count still reaches the header."""
    await _login(client)
    doc_id = await _upload(client)

    await _save_header(client, doc_id, law_firm="Synthetic Firm")
    assert _stored(doc_id) is None
    assert _header_edits(doc_id) == ["changed=law_firm"]

    await _set_office_count(client, doc_id, "5")
    assert (await client.get(f"/api/documents/{doc_id}")).json()["pages_received"] == 5


async def test_a_typed_count_wins_and_clearing_it_brings_the_office_count_back(client):
    """DEMONSTRATES: a reviewer's own number is stored and stays when the office count changes;
    an emptied box shows the office count again."""
    await _login(client)
    doc_id = await _upload(client)

    saved = await _save_header(client, doc_id, pages_received="10")
    assert (saved["pages_received"], _stored(doc_id)) == (10, 10)
    await _set_office_count(client, doc_id, "5")
    assert (await client.get(f"/api/documents/{doc_id}")).json()["pages_received"] == 10

    cleared = await _save_header(client, doc_id, pages_received="")
    assert (cleared["pages_received"], _stored(doc_id)) == (5, None)
    assert _header_edits(doc_id) == ["changed=pages_received", "changed=pages_received"]


async def test_the_letter_counts_the_office_count(client):
    """DEMONSTRATES: "Of the N pages received" counts the office count, not the file's 6 pages
    with the office's email in them - in the opening paragraph and in the closing sentences."""
    await _login(client)
    doc_id = await _upload(client)
    with get_sessionmaker()() as session:
        rows = [(1, 1, True), (2, 4, True), (5, 6, False)]
        for idx, (start, end, include) in enumerate(rows):
            session.add(
                ReviewRow(
                    document_id=doc_id, idx=idx, start=start, end=end, category="1", include=include
                )
            )
        session.commit()
        document = session.get(Document, doc_id)
        assert document is not None

        assert documents_api._letter_pages(document) == 4
        accounting = documents_api._record_accounting(session, document)

    assert accounting is not None
    assert (accounting.pages_received, accounting.pages_remarked) == (4, 4)


async def test_the_memo_says_the_office_count_arrived(client):
    """DEMONSTRATES: the covering memo of a record not yet reviewed - no rows - says the office
    count of pages arrived, not the file's 6."""
    await _login(client)
    doc_id = await _upload(client)
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        assert document is not None
        memo = documents_api._memo_docx_bytes(
            session, document, ExportPayload(), SimpleNamespace(name="Synthetic")
        )

    text = " ".join(p.text for p in docx.Document(io.BytesIO(memo)).paragraphs)
    assert "received 4 pages of medical records" in text


async def test_a_count_typed_before_that_equals_the_office_count_is_not_a_change(client):
    """GUARD: a record whose reviewer typed the office count itself (before the header showed it)
    keeps showing that number when the header saves; it then follows the count, and the audit
    names only what the reviewer changed."""
    await _login(client)
    doc_id = await _upload(client)
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        assert document is not None
        document.pages_received = 4
        session.commit()

    saved = await _save_header(client, doc_id, law_firm="Synthetic Firm")

    assert (saved["pages_received"], _stored(doc_id)) == (4, None)
    assert _header_edits(doc_id) == ["changed=law_firm"]
