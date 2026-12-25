"""Edit upload (the office's ask, 2026-11-30): what was given when a record was uploaded is changed
afterwards - its fields at once, its files (order, kinds, added, removed) by rebuilding the record's
PDF from its own file, until identification has started. Synthetic records only.

Routes: GET/PUT /api/documents/{id}/upload and GET .../upload/files/{part}/preview
(api/documents.py); the work: services/upload_edit.py; the reading that must never store an old
page after the file changed: services/page_text.py."""

import hashlib
import io
import os
from datetime import date, timedelta
from pathlib import Path

import pymupdf
import pytest
from pypdf import PdfReader, PdfWriter
from rq import Queue
from sqlalchemy import select

from app.auth.password import MrrPasswordHelper
from app.config import get_settings
from app.db import get_sessionmaker
from app.models import AuditLog, Document, Job, PageText, ReviewRow, SegmentRow, User
from app.services import page_text, received_files, upload_edit
from app.services.received_files import Part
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


def _pdf(pages: int = 1, width: int = 72) -> bytes:
    """A PDF whose pages are ``width`` points wide: the width says which file a page came from."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=width, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _widths(path: str) -> list[int]:
    return [round(float(page.mediabox.width)) for page in PdfReader(path).pages]


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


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

# Three files, as they arrived: the letter (1 page), the records (3 pages), the email (2 pages).
_LETTER, _RECORDS, _EMAIL = _pdf(1, width=101), _pdf(3, width=102), _pdf(2, width=103)
_FILES = [("advocacy_letter", _LETTER), ("records", _RECORDS), ("email", _EMAIL)]


async def _stage(client, body: bytes, name: str = "part.pdf") -> str:
    resp = await client.post(
        "/api/documents/combine/files", files={"pdf": (name, body, "application/pdf")}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["token"]


async def _upload(client, files=_FILES, **overrides) -> str:
    """Upload a record as the dialog does; its id."""
    tokens = [await _stage(client, body, f"part{i}.pdf") for i, (_, body) in enumerate(files)]
    data = {**_FIELDS, **overrides, "kinds": [kind for kind, _ in files], "tokens": tokens}
    resp = await client.post("/api/documents/combine", data=data)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _edit_body(got: dict, **changes) -> dict:
    """What the form sends back: everything GET answered, with ``changes``; its files as they are
    unless ``files`` is given."""
    body = {key: got[key] for key in (*_FIELDS, "claim_numbers", "location", "doctor")}
    body |= {"previous_visit": got["previous_visit"], "declared_pages": got["declared_pages"]}
    body["files"] = [{"part": f["part"], "kind": f["kind"]} for f in got["files"]]
    body["files_version"] = got["files_version"]
    return body | changes


async def _edit(client, doc_id: str, **changes):
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    return await client.put(f"/api/documents/{doc_id}/upload", json=_edit_body(got, **changes))


def _document(doc_id: str) -> Document:
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        assert document is not None
        session.expunge(document)
        return document


def _audit(doc_id: str) -> list[str | None]:
    with get_sessionmaker()() as session:
        return list(
            session.scalars(
                select(AuditLog.detail)
                .where(AuditLog.document_id == doc_id, AuditLog.action == "upload.edit")
                # In the order written: two rows can carry the same instant.
                .order_by(AuditLog.id)
            ).all()
        )


def _read_pages(doc_id: str, texts: dict[int, str]) -> None:
    """Store page text as the reading at upload would have."""
    with get_sessionmaker()() as session:
        for page, text in texts.items():
            session.add(PageText(document_id=doc_id, page=page, text=text, char_count=len(text)))
        session.commit()


def _page_texts(doc_id: str) -> dict[int, str]:
    with get_sessionmaker()() as session:
        rows = session.execute(
            select(PageText.page, PageText.text).where(PageText.document_id == doc_id)
        ).all()
        return dict(rows)


def _ocr_jobs() -> list[tuple]:
    return [job.args for job in Queue(OCR_QUEUE, connection=get_redis()).jobs]


def _job(doc_id: str, state: str) -> int:
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="segment", state=state, model="m", prompt_version="p")
        session.add(job)
        session.commit()
        return job.id


# --- services/upload_edit.py ----------------------------------------------------------------------


def test_a_record_without_its_list_of_files_is_one_file_of_records():
    """GUARD: a record stored before its files were listed counts as one file, all its pages."""
    document = Document(page_count=7, received_parts=None)
    assert upload_edit.current_parts(document) == [Part("records", 1, 7)]


def test_the_pdf_is_rebuilt_from_its_own_pages_in_the_new_order(tmp_path):
    """DEMONSTRATES: each of the record's files is a page range of its own PDF; the rebuilt PDF puts
    them in the edit's order, drops a file removed, adds a file staged now - and says where each
    kept page went."""
    record = tmp_path / "record.pdf"
    record.write_bytes(_join(_LETTER, _RECORDS, _EMAIL))
    current = [Part("advocacy_letter", 1, 1, "a"), Part("records", 2, 4, "b"), Part("email", 5, 6)]
    added = tmp_path / "added.pdf"
    added.write_bytes(_pdf(2, width=104))
    sources = [
        upload_edit.Source("records", part=1, sha256="b"),
        upload_edit.Source("declaration", path=added, sha256="c"),
        upload_edit.Source("advocacy_letter", part=0, sha256="a"),
    ]
    out = tmp_path / "new.pdf"

    parts, moves = upload_edit.rebuild(str(record), current, sources, str(out))

    assert _widths(str(out)) == [102, 102, 102, 104, 104, 101]
    assert parts == [
        Part("records", 1, 3, "b"),
        Part("declaration", 4, 5, "c"),
        Part("advocacy_letter", 6, 6, "a"),
    ]
    assert moves == [(2, 4, 1), (1, 1, 6)]


def test_one_file_added_alone_is_that_file_as_it_is(tmp_path):
    """GUARD: as on an upload of one file, the record IS the file, byte for byte."""
    record = tmp_path / "record.pdf"
    record.write_bytes(_LETTER)
    added = tmp_path / "added.pdf"
    added.write_bytes(_RECORDS)
    out = tmp_path / "new.pdf"

    parts, moves = upload_edit.rebuild(
        str(record),
        [Part("records", 1, 1)],
        [upload_edit.Source("records", path=added, sha256="s")],
        str(out),
    )

    assert out.read_bytes() == _RECORDS
    assert (parts, moves) == ([Part("records", 1, 3, "s")], [])


def test_an_unreadable_added_file_leaves_nothing_behind(tmp_path):
    record = tmp_path / "record.pdf"
    record.write_bytes(_LETTER)
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf at all")
    out = tmp_path / "new.pdf"
    sources = [upload_edit.Source("records", part=0), upload_edit.Source("records", path=bad)]
    current = [Part("records", 1, 1)]
    record_path, out_path = str(record), str(out)

    with pytest.raises(received_files.UnreadableFile) as caught:
        upload_edit.rebuild(record_path, current, sources, out_path)

    assert caught.value.position == 2
    assert not out.exists()


def test_same_files_means_every_file_where_it_was_and_none_added():
    current = [Part("records", 1, 2), Part("email", 3, 3)]
    kept = [upload_edit.Source("records", part=0), upload_edit.Source("email", part=1)]
    assert upload_edit.same_files(current, kept)
    assert upload_edit.same_kinds(current, kept)
    relabelled = [upload_edit.Source("records", part=0), upload_edit.Source("envelope", part=1)]
    assert upload_edit.same_files(current, relabelled)
    assert not upload_edit.same_kinds(current, relabelled)
    swapped = [upload_edit.Source("email", part=1), upload_edit.Source("records", part=0)]
    assert not upload_edit.same_files(current, swapped)
    removed = [upload_edit.Source("records", part=0)]
    assert not upload_edit.same_files(current, removed)


def _join(*bodies: bytes) -> bytes:
    out = pymupdf.open()
    for body in bodies:
        with pymupdf.open(stream=body, filetype="pdf") as part:
            out.insert_pdf(part)
    data = out.tobytes()
    out.close()
    return data


def _plain_document(pages: int) -> str:
    """A record in the database with ``pages`` pages and no file - for the page-text tests."""
    user_id, _ = _user()
    with get_sessionmaker()() as session:
        document = Document(
            user_id=user_id,
            original_filename="synthetic.pdf",
            stored_path="/nowhere/synthetic.pdf",
            sha256="0" * 64,
            page_count=pages,
        )
        session.add(document)
        session.commit()
        return document.id


def test_the_pages_already_read_move_with_their_file_and_removed_pages_go():
    """DEMONSTRATES: nothing is read twice. Pages 2-4 become 1-3, page 1 becomes 6, and pages 5-6
    (a file removed) lose their text - all inside the (document, page) uniqueness."""
    doc_id = _plain_document(6)
    _read_pages(doc_id, {page: f"text of old page {page}" for page in range(1, 7)})

    with get_sessionmaker()() as session:
        upload_edit.move_page_texts(session, doc_id, [(2, 4, 1), (1, 1, 6)])
        session.commit()

    assert _page_texts(doc_id) == {
        1: "text of old page 2",
        2: "text of old page 3",
        3: "text of old page 4",
        6: "text of old page 1",
    }


def test_the_files_lock_once_identification_has_left_anything():
    """DEMONSTRATES the office's rule (2026-11-30): the files change only until identification
    has started - a job under way, the machine's rows, or the reviewer's rows lock them; a run that
    failed before producing a row does not."""
    with get_sessionmaker()() as session:
        doc_id = _plain_document(3)
        assert not upload_edit.files_locked(session, doc_id)
        _job(doc_id, "error")
        assert not upload_edit.files_locked(session, doc_id)
        running = _job(doc_id, "running")
        assert upload_edit.files_locked(session, doc_id)

        with get_sessionmaker()() as writer:
            writer.get(Job, running).state = "done"
            writer.add(SegmentRow(job_id=running, idx=0, start=1, end=3, category="1"))
            writer.commit()
        assert upload_edit.files_locked(session, doc_id)

        other = _plain_document(3)
        with get_sessionmaker()() as writer:
            writer.add(ReviewRow(document_id=other, idx=0, start=1, end=3, category="1"))
            writer.commit()
        assert upload_edit.files_locked(session, other)


# --- services/page_text.py: a reading never stores an old page after the file changed ------------


def test_a_page_is_not_stored_once_the_record_reads_another_file():
    """DEMONSTRATES: a reading that began before the record's files changed read the OLD file -
    its page 2 may be page 5 now - so nothing it reads is stored once the path changed."""
    doc_id = _plain_document(2)
    with get_sessionmaker()() as session:
        assert page_text._store(session, doc_id, 1, "one", pdf_path="/nowhere/synthetic.pdf")
        session.get(Document, doc_id).stored_path = "/nowhere/rebuilt.pdf"
        session.commit()
        assert not page_text._store(session, doc_id, 2, "two", pdf_path="/nowhere/synthetic.pdf")

    assert _page_texts(doc_id) == {1: "one"}


def test_a_reading_pass_stops_when_the_file_changes_under_it(monkeypatch):
    """DEMONSTRATES: the pass stops at the first page it cannot store, instead of reading the
    whole old file for nothing."""
    doc_id = _plain_document(5)
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).stored_path = "/nowhere/rebuilt.pdf"
        session.commit()
    read: list[int] = []

    def extract(pdf_path, page):
        read.append(page)
        return f"page {page}", True, page_text.ENGINE_TESSERACT

    monkeypatch.setattr(page_text, "_extract", extract)

    with get_sessionmaker()() as session:
        stored = page_text.populate_document(
            session, doc_id, "/nowhere/synthetic.pdf", 5, workers=1
        )

    assert stored == 0
    assert _page_texts(doc_id) == {}


def test_a_reading_of_the_records_own_file_stores_every_page(monkeypatch):
    """GUARD: with the file unchanged every page is stored, as before."""
    doc_id = _plain_document(3)
    monkeypatch.setattr(
        page_text,
        "_extract",
        lambda pdf_path, page: (f"page {page}", True, page_text.ENGINE_TESSERACT),
    )

    with get_sessionmaker()() as session:
        stored = page_text.populate_document(
            session, doc_id, "/nowhere/synthetic.pdf", 3, workers=2
        )

    assert stored == 3
    assert _page_texts(doc_id) == {1: "page 1", 2: "page 2", 3: "page 3"}


# --- GET /api/documents/{id}/upload ---------------------------------------------------------------


async def test_the_form_opens_with_everything_typed_at_upload(client):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client, claim_numbers="CL-1", location="Office A", declared_pages="40")

    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()

    assert {key: got[key] for key in _FIELDS} == _FIELDS
    assert (got["claim_numbers"], got["location"], got["declared_pages"]) == (
        "CL-1",
        "Office A",
        "40",
    )
    files = [(f["part"], f["kind"], f["start"], f["end"], f["pages"]) for f in got["files"]]
    assert files == [
        (0, "advocacy_letter", 1, 1, 1),
        (1, "records", 2, 4, 3),
        (2, "email", 5, 6, 2),
    ]
    assert [f["sha256"] for f in got["files"]] == [_sha(_LETTER), _sha(_RECORDS), _sha(_EMAIL)]
    assert got["files_locked"] is False
    assert got["files_version"] == _document(doc_id).sha256


async def test_the_counts_typed_at_upload_are_edited_kept_or_cleared(client):
    """DEMONSTRATES: Edit upload shows the billing sheet's counts and reason as typed, changes
    them, and a blank one goes back to the count worked out from the record. GUARD: a form that
    does not send them - a page opened before the upload asked for them - leaves them as they
    are."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(
        client, office_count="5", depo_pages="40", discrepancy_reason="One page short"
    )
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()

    kept = await _edit(client, doc_id)
    after_kept = _document(doc_id)
    changed = await client.put(
        f"/api/documents/{doc_id}/upload",
        json=_edit_body(got, office_count="4", depo_pages="40, 12", discrepancy_reason=""),
    )
    after_changed = _document(doc_id)
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    cleared = await client.put(
        f"/api/documents/{doc_id}/upload", json=_edit_body(got, office_count="")
    )

    assert (kept.status_code, changed.status_code, cleared.status_code) == (200, 200, 200)
    assert (after_kept.office_count, after_kept.depo_pages) == (5, "40")
    assert after_kept.discrepancy_reason == "One page short"
    assert (after_changed.office_count, after_changed.depo_pages) == (4, "40, 12")
    assert after_changed.discrepancy_reason is None
    assert (got["office_count"], got["depo_pages"], got["discrepancy_reason"]) == (
        "4",
        "40, 12",
        "",
    )
    assert _document(doc_id).office_count is None
    assert _audit(doc_id) == [
        "unchanged",
        "changed=depo_pages,discrepancy_reason,office_count",
        "changed=office_count",
    ]


async def test_a_files_first_page_is_shown(client):
    """The preview of the record's second file is ITS first page: 600 wide, the page's shape."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)

    resp = await client.get(f"/api/documents/{doc_id}/upload/files/1/preview")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    picture = pymupdf.Pixmap(resp.content)
    # The second file's pages are 102 points wide and 72 high (the first file's are 101 wide).
    assert picture.width == 600
    assert abs(picture.height - 600 * 72 / 102) <= 1
    missing = await client.get(f"/api/documents/{doc_id}/upload/files/3/preview")
    assert missing.status_code == 404


# --- PUT /api/documents/{id}/upload: the fields --------------------------------------------------


async def test_a_record_entered_as_a_visit_becomes_late_meds(client):
    """DEMONSTRATES the case that started it: late meds entered as a regular visit with an old
    appointment date. Changed to Late Meds, the date goes and the record is due 40 days after it
    was received - at once, its file untouched."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    before = _document(doc_id)
    Queue(OCR_QUEUE, connection=get_redis()).empty()  # the upload's own reading

    resp = await _edit(client, doc_id, visit_type="LATE")

    assert resp.status_code == 200, resp.text
    after = _document(doc_id)
    assert (after.visit_type, after.appointment_date) == ("LATE", None)
    assert after.due_on() == date(2026, 11, 3) + timedelta(days=40)
    assert (after.stored_path, after.sha256) == (before.stored_path, before.sha256)
    assert resp.json()["rebuilt"] is False
    assert _ocr_jobs() == []
    assert _audit(doc_id) == ["changed=appointment_date,visit_type"]


async def test_a_mistyped_name_is_fixed_and_the_record_renamed(client):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)

    resp = await _edit(client, doc_id, last_name="Synthetica", date_received="2026-11-04")

    assert resp.status_code == 200, resp.text
    after = _document(doc_id)
    assert after.patient_last_name == "Synthetica"
    assert after.received_on == date(2026, 11, 4)
    assert after.original_filename == "Synthetica_Patient-801234-11042026.pdf"


async def test_saving_unchanged_fields_changes_nothing(client):
    """GUARD: "no interpreter" is an answer, not a blank - saving it again is no change."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)

    resp = await _edit(client, doc_id)

    assert resp.status_code == 200, resp.text
    assert _audit(doc_id) == ["unchanged"]


async def test_a_count_of_zero_cleared_is_a_change(client):
    """GUARD: a declaration stating 0 pages is an answer; clearing the box changes it."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client, declared_pages="0")

    resp = await _edit(client, doc_id, declared_pages="")

    assert resp.status_code == 200, resp.text
    assert _document(doc_id).declared_pages is None
    assert _audit(doc_id) == ["changed=declared_pages"]


async def test_a_changed_patient_id_reads_earlier_reviews_again(client, monkeypatch):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    reread: list[str] = []
    monkeypatch.setattr(
        "app.api.documents.previous_reviews.mark_reviewed_before",
        lambda session, document: reread.append(document.id) or 0,
    )

    await _edit(client, doc_id, patient_id="809999")

    assert _document(doc_id).patient_id == "809999"
    assert reread == [doc_id]


@pytest.mark.parametrize(
    ("changes", "detail"),
    [
        ({"last_name": " "}, "Enter the patient's last and first name."),
        ({"patient_id": ""}, "Enter the patient ID."),
        ({"date_received": ""}, "Enter the date the records were received."),
        ({"visit_type": "QME", "appointment_date": ""}, "Enter the appointment date."),
        ({"interpreter": ""}, "Choose whether an interpreter is needed."),
        ({"records_from": ""}, "Choose who sent the records."),
        ({"doctor": "Dr. Nobody"}, "Choose the doctor from the list."),
        ({"office_count": "4.5"}, "Enter the office count as a whole number."),
        (
            {"depo_pages": "forty"},
            "Enter the deposition pages as whole numbers, separated by commas when there are "
            "several.",
        ),
        (
            {"discrepancy_reason": "A" * 256},
            "The reason for the discrepancy is at most 255 characters.",
        ),
    ],
)
async def test_a_field_the_record_cannot_hold_changes_nothing(client, changes, detail):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    before = _document(doc_id)

    resp = await _edit(client, doc_id, **changes)

    assert resp.status_code == 400
    assert resp.json()["detail"] == detail
    assert _document(doc_id).patient_last_name == before.patient_last_name
    assert _audit(doc_id) == []


# --- PUT /api/documents/{id}/upload: the files ---------------------------------------------------


async def test_the_files_are_put_in_a_new_order_without_reading_again(client):
    """DEMONSTRATES: moving a file rebuilds the record's PDF from its own pages; the text of every
    page already read moves with it; the previous file is deleted; the reading is queued only for
    whatever is still missing."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    before = _document(doc_id)
    _read_pages(doc_id, {page: f"old page {page}" for page in range(1, 7)})
    Queue(OCR_QUEUE, connection=get_redis()).empty()

    resp = await _edit(
        client,
        doc_id,
        files=[
            {"part": 1, "kind": "records"},
            {"part": 0, "kind": "advocacy_letter"},
            {"part": 2, "kind": "email"},
        ],
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["rebuilt"] is True
    after = _document(doc_id)
    assert _widths(after.stored_path) == [102, 102, 102, 101, 103, 103]
    assert after.received_parts == [
        {"kind": "records", "start": 1, "end": 3, "sha256": _sha(_RECORDS)},
        {"kind": "advocacy_letter", "start": 4, "end": 4, "sha256": _sha(_LETTER)},
        {"kind": "email", "start": 5, "end": 6, "sha256": _sha(_EMAIL)},
    ]
    assert after.sha256 != before.sha256
    assert not os.path.exists(before.stored_path)
    assert _page_texts(doc_id) == {
        1: "old page 2",
        2: "old page 3",
        3: "old page 4",
        4: "old page 1",
        5: "old page 5",
        6: "old page 6",
    }
    assert _ocr_jobs() == [(doc_id,)]
    assert _audit(doc_id) == ["files: 3 put together again"]


async def test_a_forgotten_file_is_added_and_a_wrong_one_removed(client, tmp_path):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    forgotten = _pdf(2, width=104)
    token = await _stage(client, forgotten, "declaration.pdf")

    resp = await _edit(
        client,
        doc_id,
        files=[
            {"part": 0, "kind": "advocacy_letter"},
            {"token": token, "kind": "declaration"},
            {"part": 1, "kind": "records"},
        ],
    )

    assert resp.status_code == 200, resp.text
    after = _document(doc_id)
    assert _widths(after.stored_path) == [101, 104, 104, 102, 102, 102]
    assert [part["kind"] for part in after.received_parts] == [
        "advocacy_letter",
        "declaration",
        "records",
    ]
    assert after.received_parts[1]["sha256"] == _sha(forgotten)
    assert after.page_count == 6
    assert resp.json()["page_count"] == 6
    user_folder = Path(after.stored_path).parent
    assert list((user_folder / "staged").glob("*")) == []


async def test_a_kind_changed_alone_keeps_the_file(client):
    """GUARD: a kind fixed with the files where they were changes the list only - the PDF and its
    pages stay as they are."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    before = _document(doc_id)

    resp = await _edit(
        client,
        doc_id,
        files=[
            {"part": 0, "kind": "advocacy_letter"},
            {"part": 1, "kind": "records"},
            {"part": 2, "kind": "envelope"},
        ],
    )

    assert resp.status_code == 200, resp.text
    after = _document(doc_id)
    assert after.stored_path == before.stored_path
    assert [part["kind"] for part in after.received_parts] == [
        "advocacy_letter",
        "records",
        "envelope",
    ]
    assert after.received_parts[2]["sha256"] == _sha(_EMAIL)
    assert _audit(doc_id) == ["files: kinds"]


async def test_once_identification_started_only_the_files_are_locked(client):
    """DEMONSTRATES the office's rule: with the reviewer's rows in place a change of files is
    refused and nothing is saved - the same files with other fields still save."""
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    with get_sessionmaker()() as session:
        session.add(ReviewRow(document_id=doc_id, idx=0, start=1, end=6, category="1"))
        session.commit()
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    assert got["files_locked"] is True
    moved = [
        {"part": 2, "kind": "email"},
        {"part": 0, "kind": "advocacy_letter"},
        {"part": 1, "kind": "records"},
    ]

    refused = await client.put(
        f"/api/documents/{doc_id}/upload", json=_edit_body(got, files=moved, location="Office B")
    )
    saved = await client.put(
        f"/api/documents/{doc_id}/upload", json=_edit_body(got, location="Office B")
    )

    assert refused.status_code == 409
    assert refused.json()["detail"].startswith("The files can no longer be changed")
    assert saved.status_code == 200, saved.text
    assert _document(doc_id).location == "Office B"
    assert _audit(doc_id) == ["changed=location"]


async def test_a_form_older_than_the_records_files_is_refused(client):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    got = (await client.get(f"/api/documents/{doc_id}/upload")).json()
    moved = [
        {"part": 1, "kind": "records"},
        {"part": 0, "kind": "advocacy_letter"},
        {"part": 2, "kind": "email"},
    ]

    first = await client.put(f"/api/documents/{doc_id}/upload", json=_edit_body(got, files=moved))
    second = await client.put(f"/api/documents/{doc_id}/upload", json=_edit_body(got, files=moved))

    assert first.status_code == 200, first.text
    assert second.status_code == 409
    assert second.json()["detail"].startswith("This record's files were changed a moment ago")


@pytest.mark.parametrize(
    "files",
    [
        [{"part": 0, "kind": "advocacy_letter"}, {"part": 0, "kind": "advocacy_letter"}],
        [{"part": 0, "kind": "advocacy_letter"}, {"token": "LETTER", "kind": "records"}],
    ],
    ids=["one of the record's files twice", "a file added that the record holds"],
)
async def test_the_same_file_twice_is_refused(client, files):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)
    letter = await _stage(client, _LETTER, "letter-again.pdf")
    files = [{**f, "token": letter} if f.get("token") == "LETTER" else f for f in files]

    resp = await _edit(client, doc_id, files=files)

    assert resp.status_code == 400
    assert resp.json()["detail"] == "File 2 is the same file as file 1. Remove one of them."


async def test_a_record_needs_a_file_and_each_file_a_kind(client):
    _, email = _user()
    await _login(client, email)
    doc_id = await _upload(client)

    empty = await _edit(client, doc_id, files=[])
    unknown = await _edit(client, doc_id, files=[{"part": 0, "kind": "cover"}])

    assert (empty.status_code, empty.json()["detail"]) == (400, "A record needs at least one file.")
    assert (unknown.status_code, unknown.json()["detail"]) == (400, "Choose what each file is.")


# --- who may edit --------------------------------------------------------------------------------


async def test_another_reviewer_sees_a_record_in_the_queue_but_cannot_change_it(client):
    """DEMONSTRATES: the uploader (whose record waits in the queue), the reviewer who has it and an
    admin may edit; another reviewer, who may open it in the queue, gets 404."""
    _, uploader = _user()
    _, other = _user()
    _, admin = _user(is_admin=True)
    await _login(client, uploader)
    doc_id = await _upload(client)

    await _login(client, other)
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 200
    assert (await client.get(f"/api/documents/{doc_id}/upload")).status_code == 404
    refused = await client.put(f"/api/documents/{doc_id}/upload", json={**_FIELDS})
    assert refused.status_code == 404

    await _login(client, admin)
    assert (await _edit(client, doc_id, location="Office C")).status_code == 200


async def test_the_reviewer_who_took_the_record_may_edit_it(client):
    _, uploader = _user()
    taker_id, taker = _user()
    await _login(client, uploader)
    doc_id = await _upload(client)
    with get_sessionmaker()() as session:
        document = session.get(Document, doc_id)
        document.user_id, document.team_queue_since = taker_id, None
        session.commit()

    await _login(client, taker)
    assert (await _edit(client, doc_id, visit_type="SUPP")).status_code == 200

    await _login(client, uploader)
    assert (await client.get(f"/api/documents/{doc_id}/upload")).status_code == 404


async def test_a_record_not_made_with_the_form_has_no_upload_to_edit(client):
    user_id, email = _user()
    await _login(client, email)
    resp = await client.post(
        "/api/documents", files={"pdf": ("record.pdf", _pdf(2), "application/pdf")}
    )
    doc_id = resp.json()["id"]

    got = await client.get(f"/api/documents/{doc_id}/upload")

    assert got.status_code == 409
    assert got.json()["detail"] == "Only a record made with Upload records can be edited this way."
    assert user_id == _document(doc_id).user_id
