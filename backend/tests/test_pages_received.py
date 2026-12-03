"""Pages received follows the office count (a reviewer's ask, 2026-12-02): on a record uploaded with
"Upload records", the header's Pages received shows - and the letter counts - the office count the
uploader typed, until a reviewer types another number. Never the count worked out from the files:
on the live records the reviewers' Pages received was the typed office count on 36 of 36 records
and the worked-out one on 4 of 18 (2026-12-03). Synthetic records only.

Model: `Document.office_pages`, `Document.letter_pages_received`, `Document.listing`. Routes: PUT
/api/documents/{id}/header (api/documents.py `_typed_pages_received`), the office count typed at
upload, in Edit upload and on the billing sheet, and the letter's count (`_letter_pages`,
`_record_accounting`, the memo). Prefill: services/extraction.py."""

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
from app.models import AuditLog, Document, ReviewRow, User
from app.schemas.documents import ExportPayload
from app.services import extraction, received_files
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
    email and an envelope - 9 pages, 6 of them the worked-out office count."""
    parts = [
        _part("advocacy_letter", 1, 1),
        _part("records", 2, 6),
        _part("email", 7, 8),
        _part("envelope", 9, 9),
    ]
    return Document(**({"page_count": 9, "received_on": _DAY, "received_parts": parts} | fields))


# --- the model ------------------------------------------------------------------------------------


def test_the_office_count_is_the_one_the_uploader_typed():
    """DEMONSTRATES: the count typed at upload or on the billing sheet. GUARD: a typed 0 is no
    count of pages received at all."""
    assert _received(office_count=5).office_pages() == 5
    assert _received(office_count=0).office_pages() is None


def test_the_count_worked_out_from_the_files_is_never_used():
    """GUARD: with no office count typed, the header stays empty and the letter counts the file as
    before - the worked-out count is usually 1-2 pages high, because the office's internal email
    is inside the one PDF uploaded as records."""
    for record in (_received(), _received(received_parts=[_part("records", 1, 9)])):
        assert record.office_pages() is None
        assert record.letter_pages_received() is None
        assert record.listing()["pages_received"] == ""


def test_a_record_uploaded_as_one_pdf_before_the_form_has_no_office_count():
    """GUARD: no received files, no office count - such a record reads as it always did."""
    old = Document(page_count=40, received_on=None, received_parts=None)
    assert old.office_pages() is None
    assert old.letter_pages_received() is None
    assert old.listing()["pages_received"] == ""


def test_a_count_the_reviewer_typed_wins_over_the_office_count():
    """GUARD: Pages received typed in the header is what the reviewer said, and stays so."""
    typed = _received(office_count=5, pages_received=12)
    assert typed.letter_pages_received() == 12
    assert typed.listing()["pages_received"] == 12


def test_the_header_shows_the_typed_office_count_when_nobody_typed_one():
    """DEMONSTRATES: the reviewer's ask - Pages received is filled from the upload."""
    record = _received(office_count=5)
    assert record.letter_pages_received() == 5
    assert record.listing()["pages_received"] == 5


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


async def _upload(client, office_count: str = "4") -> str:
    """Upload the files with "Upload records", the office count typed as given ("" = none)."""
    tokens = []
    for i, (_, body) in enumerate(_FILES):
        resp = await client.post(
            "/api/documents/combine/files",
            files={"pdf": (f"part{i}.pdf", body, "application/pdf")},
        )
        assert resp.status_code == 201, resp.text
        tokens.append(resp.json()["token"])
    data = {
        **_FIELDS,
        "office_count": office_count,
        "kinds": [kind for kind, _ in _FILES],
        "tokens": tokens,
    }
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


async def _shown(client, doc_id: str):
    return (await client.get(f"/api/documents/{doc_id}")).json()["pages_received"]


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


async def _type_on_the_billing_sheet(client, doc_id: str, value: str) -> None:
    """The uploader types the office count on the billing sheet."""
    got = (await client.get(f"/api/documents/{doc_id}/billing")).json()
    fields = (
        "visit_type",
        "appointment_date",
        "doctor",
        "interpreter",
        "claim_numbers",
        "location",
        "previous_visit",
        "declared_pages",
        "discrepancy_reason",
        "records_from",
        "depo_pages",
    )
    body = {key: got[key] for key in fields} | {"office_count": value}
    resp = await client.put(f"/api/documents/{doc_id}/billing", json=body)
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


async def test_an_uploaded_records_header_shows_the_office_count_typed_at_upload(client):
    """DEMONSTRATES: the reviewer opens the record and Pages received already says 4 - the count
    the uploader typed, not the file's 6 pages."""
    await _login(client)
    doc_id = await _upload(client, office_count="4")

    shown = (await client.get(f"/api/documents/{doc_id}")).json()

    assert (shown["page_count"], shown["pages_received"]) == (6, 4)
    assert _stored(doc_id) is None


async def test_without_a_typed_office_count_the_header_waits_for_one(client):
    """GUARD: an upload with the office count left blank shows nothing in Pages received (not the
    worked-out 4); a count typed later on the billing sheet then reaches the header."""
    await _login(client)
    doc_id = await _upload(client, office_count="")
    assert await _shown(client, doc_id) == ""

    await _type_on_the_billing_sheet(client, doc_id, "4")

    assert await _shown(client, doc_id) == 4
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
    assert await _shown(client, doc_id) == 5


async def test_a_typed_count_wins_and_clearing_it_brings_the_office_count_back(client):
    """DEMONSTRATES: a reviewer's own number is stored and stays when the office count changes;
    an emptied box shows the office count again."""
    await _login(client)
    doc_id = await _upload(client)

    saved = await _save_header(client, doc_id, pages_received="10")
    assert (saved["pages_received"], _stored(doc_id)) == (10, 10)
    await _set_office_count(client, doc_id, "5")
    assert await _shown(client, doc_id) == 10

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


async def test_without_an_office_count_the_letter_counts_the_file(client):
    """GUARD: no office count typed and no Pages received - the letter counts the file's own
    pages, exactly as before."""
    await _login(client)
    doc_id = await _upload(client, office_count="")
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        assert document is not None
        assert documents_api._letter_pages(document) == 6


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
