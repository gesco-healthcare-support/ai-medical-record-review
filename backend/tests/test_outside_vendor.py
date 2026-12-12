"""Records for an OUTSIDE VENDOR (the office's ask, 2026-12-10): the uploader puts a record
together and makes its billing sheet here, but nobody in house reviews it, so it stays in the
uploader's own records and never enters the team queue. Synthetic records only.

Routes: POST /api/documents/combine and GET/PUT /api/documents/{id}/upload (api/documents.py); the
sheet's title line: services/billing_sheet.py; the queue: services/team_queue.py."""

import io

import pymupdf
import pytest
from pypdf import PdfWriter
from rq import Queue
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.config import get_settings
from app.db import get_sessionmaker
from app.models import AuditLog, Document, Job, User
from app.services import billing_sheet, received_files
from app.worker.queues import OCR_QUEUE, get_redis
from tests.conftest import lanes, unique_test_email

_PASSWORD = "Str0ng#pw1"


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


def _pdf(pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _user(*, is_admin: bool = False) -> tuple[int, str]:
    email = unique_test_email()
    with get_sessionmaker()() as session:
        user = User(
            email=email,
            name="Synthetic",
            password=MrrPasswordHelper().hash(_PASSWORD),
            active=True,
            is_admin=is_admin,
        )
        session.add(user)
        session.commit()
        return user.id, email


async def _login(client, email: str) -> None:
    await client.post("/api/auth/logout")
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
_FILES = [("advocacy_letter", _pdf(1)), ("records", _pdf(3))]


async def _combine(client, **overrides):
    """Stage each file as the dialog does, then put the record together; the response."""
    tokens = []
    for i, (_, body) in enumerate(_FILES):
        staged = await client.post(
            "/api/documents/combine/files", files={"pdf": (f"part{i}.pdf", body, "application/pdf")}
        )
        assert staged.status_code == 201, staged.text
        tokens.append(staged.json()["token"])
    fields = {key: value for key, value in {**_FIELDS, **overrides}.items() if value is not None}
    data = {**fields, "kinds": [kind for kind, _ in _FILES], "tokens": tokens}
    return await client.post("/api/documents/combine", data=data)


async def _edit(client, doc_id: str, **changes):
    """Edit upload as the form sends it: everything GET answered, with ``changes``."""
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    body = {key: got[key] for key in (*_FIELDS, "claim_numbers", "location", "doctor")}
    body |= {"previous_visit": got["previous_visit"], "declared_pages": got["declared_pages"]}
    body |= {"review_source": got["review_source"], "files_version": got["files_version"]}
    return await client.put(f"/api/documents/{doc_id}/upload", json=body | changes)


def _document(doc_id: str) -> Document:
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        assert document is not None
        session.expunge(document)
        return document


def _audit(doc_id: str, action: str) -> list[str | None]:
    with get_sessionmaker()() as session:
        return list(
            session.scalars(
                select(AuditLog.detail)
                .where(AuditLog.document_id == doc_id, AuditLog.action == action)
                .order_by(AuditLog.id)
            ).all()
        )


def _ids(listing: list[dict]) -> set[str]:
    return {doc["id"] for doc in listing}


# --- POST /api/documents/combine -----------------------------------------------------------------


async def test_an_outside_vendors_record_stays_with_its_uploader(client):
    """DEMONSTRATES the office's ask: a record for an outside vendor is not in the team queue -
    no reviewer sees it - and is in the uploader's own records, marked."""
    uploader_id, uploader = _user()
    _, reviewer = _user()
    await _login(client, uploader)

    resp = await _combine(client, review_source="outside_vendor")

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["in_team_queue"], body["outside_vendor"]) == (False, True)
    document = _document(body["id"])
    assert (document.user_id, document.team_queue_since) == (uploader_id, None)
    assert document.review_source == "outside_vendor"
    assert _audit(document.id, "combine_upload") == ["2 files, outside vendor"]
    own = (await client.get("/api/documents")).json()
    assert [doc["outside_vendor"] for doc in own if doc["id"] == document.id] == [True]

    await _login(client, reviewer)
    assert document.id not in _ids((await client.get("/api/documents/queue")).json())
    assert (await client.get(f"/api/documents/{document.id}")).status_code == 404


async def test_a_record_reviewed_in_house_goes_to_the_team_queue_as_before(client):
    """GUARD: in house - chosen, or not sent by a page from before the choice - is the queue."""
    _, uploader = _user()
    _, reviewer = _user()
    await _login(client, uploader)

    chosen = (await _combine(client, review_source="in_house")).json()
    unsent = (await _combine(client)).json()

    for body in (chosen, unsent):
        assert (body["in_team_queue"], body["outside_vendor"]) == (True, False)
        assert _document(body["id"]).review_source == "in_house"
    # The same two files twice: the second record's row also counts them as uploaded before.
    assert _audit(chosen["id"], "combine_upload") == ["2 files, to the team queue"]
    assert _audit(unsent["id"], "combine_upload") == [
        "2 files, 2 uploaded before, to the team queue"
    ]
    await _login(client, reviewer)
    assert {chosen["id"], unsent["id"]} <= _ids((await client.get("/api/documents/queue")).json())


async def test_an_unknown_choice_of_reviewer_is_refused(client):
    _, uploader = _user()
    await _login(client, uploader)

    resp = await _combine(client, review_source="edata")

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Choose who reviews the records."


async def test_an_admins_upload_for_a_reviewer_stays_in_that_account(client):
    """GUARD: an admin's choice of account stands, for an outside vendor too."""
    reviewer_id, _ = _user()
    _, admin = _user(is_admin=True)
    await _login(client, admin)

    body = (await _combine(client, review_source="outside_vendor", owner=reviewer_id)).json()

    document = _document(body["id"])
    assert (document.user_id, document.team_queue_since) == (reviewer_id, None)


async def test_the_uploader_may_delete_an_outside_vendors_record(client):
    """The office's ask, the same day: the uploader removes a record uploaded by mistake."""
    _, uploader = _user()
    _, reviewer = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client, review_source="outside_vendor")).json()["id"]

    await _login(client, reviewer)
    assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 404
    await _login(client, uploader)
    assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 200
    with get_sessionmaker()() as session:
        assert session.get(Document, doc_id) is None


# --- Edit upload ----------------------------------------------------------------------------------


async def test_the_choice_is_shown_and_moves_the_record_out_of_the_queue_and_back(client):
    """DEMONSTRATES: an uploader who chose wrong fixes it with Edit upload. Outside vendor takes a
    record nobody has started out of the queue, into the uploader's records; in house puts it back
    in the queue, at its upload time."""
    uploader_id, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client)).json()["id"]
    queued_at = _document(doc_id).team_queue_since
    assert (await client.get(f"/api/documents/{doc_id}/upload")).json()["review_source"] == (
        "in_house"
    )

    out = await _edit(client, doc_id, review_source="outside_vendor")

    assert out.status_code == 200, out.text
    assert (out.json()["in_team_queue"], out.json()["review_source"]) == (False, "outside_vendor")
    document = _document(doc_id)
    assert (document.user_id, document.team_queue_since) == (uploader_id, None)

    back = await _edit(client, doc_id, review_source="in_house")

    assert back.json()["in_team_queue"] is True
    document = _document(doc_id)
    assert document.team_queue_since is not None
    assert document.team_queue_since == document.created_at
    assert queued_at is not None
    assert _audit(doc_id, "upload.edit") == [
        "changed=review_source; out of the team queue",
        "changed=review_source; to the team queue",
    ]


async def test_a_value_asked_before_reads_as_in_house(client):
    """GUARD: E-DATA and LEONARDO, asked until 2026-11-20, show as in house on Edit upload, the
    two choices it offers - and saving that moves nothing."""
    _, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client)).json()["id"]
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).review_source = "edata"
        session.commit()

    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()

    assert got["review_source"] == "in_house"
    assert (await _edit(client, doc_id)).json()["in_team_queue"] is True


async def test_a_started_record_stays_with_its_reviewer_when_marked_in_house(client):
    """GUARD: in house puts back in the queue only a record nobody has started."""
    uploader_id, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client, review_source="outside_vendor")).json()["id"]
    with get_sessionmaker()() as session:
        session.add(
            Job(document_id=doc_id, kind="segment", state="done", model="m", prompt_version="p")
        )
        session.commit()

    resp = await _edit(client, doc_id, review_source="in_house")

    assert resp.json()["in_team_queue"] is False
    document = _document(doc_id)
    assert (document.user_id, document.team_queue_since) == (uploader_id, None)
    assert document.review_source == "in_house"
    assert _audit(doc_id, "upload.edit") == ["changed=review_source"]


async def test_a_form_that_sends_no_choice_leaves_it_as_it_is(client):
    """GUARD: a page opened before the choice existed sends none; the record keeps its own."""
    _, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client, review_source="outside_vendor")).json()["id"]
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    body = {key: got[key] for key in (*_FIELDS, "claim_numbers", "location", "doctor")}
    body |= {"previous_visit": got["previous_visit"], "declared_pages": got["declared_pages"]}
    body["files_version"] = got["files_version"]

    resp = await client.put(f"/api/documents/{doc_id}/upload", json=body)

    assert resp.status_code == 200, resp.text
    document = _document(doc_id)
    assert (document.review_source, document.team_queue_since) == ("outside_vendor", None)
    assert _audit(doc_id, "upload.edit") == ["unchanged"]


# --- the billing sheet ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored, title",
    [
        ("outside_vendor", "OUTSIDE VENDOR"),
        ("in_house", "IN-HOUSE"),
        (None, "IN-HOUSE"),
        # Asked until 2026-11-20 and printed IN-HOUSE since: unchanged.
        ("edata", "IN-HOUSE"),
        ("leonardo", "IN-HOUSE"),
    ],
)
def test_the_sheet_says_who_reviews_the_records(stored, title):
    """DEMONSTRATES: the sheet's title line is OUTSIDE VENDOR for an outside vendor's record, and
    IN-HOUSE for every other, as before."""
    document = Document(review_source=stored, patient_last_name="Synthetic")
    sheet = billing_sheet.sheet_for(document, None)

    assert sheet.reviewed_by == title
    with pymupdf.open(stream=billing_sheet.render(sheet), filetype="pdf") as pdf:
        assert pdf[0].get_text().splitlines()[0] == title


# --- how long the sub rosas were (2026-12-11) -----------------------------------------------------


@pytest.mark.parametrize(
    "stored, typed, printed",
    [
        ("outside_vendor", "1:30", "1:30"),
        ("outside_vendor", "2, 45", "2, 45"),
        # Optional: left blank, the box says None, as for every record before.
        ("outside_vendor", None, "None"),
        # Never printed for a record reviewed in house, which is never asked it.
        ("in_house", "1:30", "None"),
        (None, None, "None"),
    ],
)
def test_the_sub_rosa_box_prints_how_long_they_were_for_an_outside_vendor(stored, typed, printed):
    """DEMONSTRATES (Levon, 2026-12-11): the sheet's Sub-rosa box prints what the uploader typed for
    an outside vendor's record; otherwise "None", as before."""
    document = Document(
        review_source=stored, sub_rosa=typed, patient_last_name="Synthetic", records_from="defense"
    )
    sheet = billing_sheet.sheet_for(document, None)

    assert sheet.sub_rosa == printed
    with pymupdf.open(stream=billing_sheet.render(sheet), filetype="pdf") as pdf:
        assert printed in pdf[0].get_text()


async def test_an_outside_vendors_upload_keeps_how_long_the_sub_rosas_were(client):
    """DEMONSTRATES: typed at upload for an outside vendor, it is stored as typed, shown on Edit
    upload and on the billing sheet, and printed on the sheet."""
    _, uploader = _user()
    await _login(client, uploader)

    resp = await _combine(client, review_source="outside_vendor", sub_rosa=" 1:30, 0:45 ")

    assert resp.status_code == 201, resp.text
    doc_id = resp.json()["id"]
    assert _document(doc_id).sub_rosa == "1:30, 0:45"
    assert (await client.get(f"/api/documents/{doc_id}/upload")).json()["sub_rosa"] == "1:30, 0:45"
    sheet = (await client.get(f"/api/documents/{doc_id}/billing")).json()
    assert (sheet["outside_vendor"], sheet["sub_rosa"]) == (True, "1:30, 0:45")
    pdf_bytes = (await client.get(f"/api/documents/{doc_id}/billing-sheet")).content
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as pdf:
        assert "1:30, 0:45" in pdf[0].get_text()


async def test_an_in_house_upload_drops_the_sub_rosas(client):
    """GUARD: the box is never shown for a record reviewed in house; a value sent anyway is not
    stored, and the sheet says None as before."""
    _, uploader = _user()
    await _login(client, uploader)

    resp = await _combine(client, review_source="in_house", sub_rosa="1:30")

    doc_id = resp.json()["id"]
    assert _document(doc_id).sub_rosa is None
    sheet = (await client.get(f"/api/documents/{doc_id}/billing")).json()
    assert (sheet["outside_vendor"], sheet["sub_rosa"]) == (False, "")


async def test_the_billing_fields_are_checked_in_the_forms_order(client):
    """GUARD: who reviews the records is checked after the doctor, as before the sub rosas were
    asked, so the uploader reads the first wrong field of the form."""
    _, uploader = _user()
    await _login(client, uploader)

    resp = await _combine(client, doctor="Not On The List", review_source="somebody else")

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Choose the doctor from the list."


async def test_a_sub_rosa_too_long_for_the_sheet_is_refused(client):
    _, uploader = _user()
    await _login(client, uploader)

    resp = await _combine(client, review_source="outside_vendor", sub_rosa="1" * 256)

    assert resp.status_code == 400
    assert resp.json()["detail"] == "How long the sub rosas were is at most 255 characters."


async def test_the_sub_rosas_are_changed_on_the_billing_sheet_and_kept_when_not_sent(client):
    """DEMONSTRATES: the billing sheet changes it for an outside vendor's record; a form that does
    not send it (a page opened before it was asked) leaves it as it is; blank clears it."""
    _, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client, review_source="outside_vendor")).json()["id"]

    changed = await client.put(f"/api/documents/{doc_id}/billing", json={"sub_rosa": "3:00"})

    assert changed.status_code == 200, changed.text
    assert changed.json()["sub_rosa"] == "3:00"
    await client.put(f"/api/documents/{doc_id}/billing", json={"visit_type": "QME"})
    assert _document(doc_id).sub_rosa == "3:00"
    await client.put(f"/api/documents/{doc_id}/billing", json={"sub_rosa": ""})
    assert _document(doc_id).sub_rosa is None
    # Only the field is named in the audit row, never what was typed.
    first = _audit(doc_id, "billing.edit")[0] or ""
    assert "sub_rosa" in first.split("=")[1].split(",")
    assert "3:00" not in first


async def test_the_billing_sheet_keeps_no_sub_rosas_for_an_in_house_record(client):
    """GUARD: an in-house record's sheet never holds them, whatever is sent."""
    _, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client, review_source="in_house")).json()["id"]

    await client.put(f"/api/documents/{doc_id}/billing", json={"sub_rosa": "3:00"})

    assert _document(doc_id).sub_rosa is None


async def test_edit_upload_changes_the_sub_rosas_and_in_house_clears_them(client):
    """DEMONSTRATES: Edit upload changes them; marking the record in house clears them (never
    asked there); a form that does not send them keeps them."""
    _, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client, review_source="outside_vendor", sub_rosa="1:00")).json()["id"]

    changed = await _edit(client, doc_id, sub_rosa="2:15")

    assert changed.status_code == 200, changed.text
    assert _document(doc_id).sub_rosa == "2:15"
    await _edit(client, doc_id)
    assert _document(doc_id).sub_rosa == "2:15"
    await _edit(client, doc_id, review_source="in_house", sub_rosa="2:15")
    assert _document(doc_id).sub_rosa is None


async def test_a_form_that_sends_no_reviewer_keeps_the_sub_rosas_it_sends(client):
    """GUARD: with who reviews it not sent, the sub rosas are judged by the record's own reviewer."""
    _, uploader = _user()
    await _login(client, uploader)
    doc_id = (await _combine(client, review_source="outside_vendor")).json()["id"]
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    body = {key: got[key] for key in (*_FIELDS, "claim_numbers", "location", "doctor")}
    body |= {"previous_visit": got["previous_visit"], "declared_pages": got["declared_pages"]}
    body |= {"files_version": got["files_version"], "sub_rosa": "0:50"}

    resp = await client.put(f"/api/documents/{doc_id}/upload", json=body)

    assert resp.status_code == 200, resp.text
    assert _document(doc_id).sub_rosa == "0:50"
