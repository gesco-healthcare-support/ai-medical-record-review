"""P3b integration tests for the /api/documents router, driving the ASGI app on docker Postgres.

Covers ownership/IDOR (404 on a non-owner), upload/list/get/delete, row validation + persistence,
summaries + export, category bundles, and the sync-AI routes (resummarize / bundle-summarize) with
the Vertex boundary MOCKED - proving both the happy docx path and the friendly PipelineError
response, without a live model call. Uploads are redirected to a tmp dir so no files leak.
"""

import io
import zipfile
from functools import partial

import pytest
from pypdf import PdfReader
from sqlalchemy import event, select

from app.api import documents as documents_api
from app.api.documents import (
    _JOB_ALREADY_RUNNING_DETAIL,
    _JOB_RUNNING_DETAIL,
    _NOT_FOUND_DETAIL,
    _REDRAFT_STALE_DETAIL,
    _pages_received,
    _separate_filename,
)
from app.auth.password import MrrPasswordHelper
from app.config import get_settings
from app.db import get_sessionmaker
from app.errors import OcrUnavailableError
from app.models import AuditLog, Document, Job, PageText, ReviewRow, Summary, User
from app.services.jobs import JobConflict
from app.services.reporting import DOCTORS, LETTER_TYPES
from app.services.seed_catalog import constants_categories
from tests.conftest import unique_test_email

_VALID_CATEGORY = constants_categories()[0]["id"]
_OTHER_CATEGORY = next(c["id"] for c in constants_categories() if c["id"] != _VALID_CATEGORY)


@pytest.fixture(autouse=True)
def _tmp_uploads(tmp_path, monkeypatch):
    # Redirect PHI-at-rest uploads to a per-test tmp dir (pytest cleans it up).
    monkeypatch.setattr(get_settings(), "upload_folder", str(tmp_path))


@pytest.fixture
async def authed(client, seeded_user):
    """The shared client, logged in as the seeded dev-salt user; yields (client, user_id)."""
    email, password = seeded_user
    resp = await client.post("/api/auth/login", data={"username": email, "password": password})
    assert resp.status_code == 204
    with get_sessionmaker()() as session:
        user_id = session.scalar(select(User.id).where(User.email == email))
    return client, user_id


def _pdf_bytes(pages: int = 1) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


async def _upload(client, pages: int = 1) -> str:
    resp = await client.post(
        "/api/documents",
        files={"pdf": ("scan.pdf", _pdf_bytes(pages), "application/pdf")},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _download(client, url: str, json=None):
    """POST an export, then fetch the file it prepared - the two requests a browser makes (#389).

    A POST that does not succeed is returned as it is, so error-status tests still read the export's
    own response. A successful one must answer with where to download, and the GET's response - the
    file itself - is what comes back."""
    resp = await client.post(url, json=json)
    if resp.status_code != 200:
        return resp
    prepared = resp.json()
    assert set(prepared) == {"token", "filename", "size", "url"}, prepared
    return await client.get(prepared["url"])


async def test_documents_require_auth(client):
    # No login -> the app-level gate denies (JSON client -> 401).
    assert (await client.get("/api/documents")).status_code == 401
    assert (await client.get("/api/documents/whatever")).status_code == 401


async def test_nonexistent_document_is_404(authed):
    client, _ = authed
    assert (await client.get("/api/documents/does-not-exist")).status_code == 404
    assert (await client.delete("/api/documents/does-not-exist")).status_code == 404
    assert (await client.get("/api/documents/does-not-exist/pdf")).status_code == 404


async def test_idor_other_users_document_is_404(authed, client):
    client, _ = authed
    doc_id = await _upload(client, pages=1)

    # A second user cannot see the first user's document -> 404 (never 403).
    email_b, password_b = unique_test_email(), "Str0ng#pw1"
    with get_sessionmaker()() as session:
        session.add(
            User(
                email=email_b, name="B", password=MrrPasswordHelper().hash(password_b), active=True
            )
        )
        session.commit()
    await client.post("/api/auth/logout")
    await client.post("/api/auth/login", data={"username": email_b, "password": password_b})
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 404


async def test_upload_list_get_status_delete(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=2)

    listing = await client.get("/api/documents")
    assert any(d["id"] == doc_id and d["page_count"] == 2 for d in listing.json())

    got = await client.get(f"/api/documents/{doc_id}")
    assert got.status_code == 200
    body = got.json()
    assert body["id"] == doc_id
    assert body["rows"] == []
    assert "categories" in body

    status = await client.get(f"/api/documents/{doc_id}/status")
    assert status.json() == {
        "status": "uploaded",
        "job": None,
        "unreviewed_duplicate_groups": 0,
    }

    assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 200
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 404


async def test_a_document_that_has_been_ocrd_can_still_be_deleted(authed):
    """DEMONSTRATES the defect a reviewer hit: no record on the server could be deleted.

    The test above deletes a document that was uploaded and never identified, so it has no
    stored page text - and that is the ONLY shape that ever worked. `page_texts` is the fourth
    table with a foreign key to `documents` and the only one with no relationship on the model,
    so the ORM cascade removed jobs, rows and summaries and Postgres then refused the parent
    row. Measured on the box: the last successful delete was 2026-07-30, eight days before
    `page_texts` arrived, and 90 of ~94 documents carry page text.

    One page row is enough - the constraint does not care how many - and reaching it through
    the ROUTE is the point, because the endpoint is where the cascade is claimed."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        session.add(PageText(document_id=doc_id, page=1, text="ocr", char_count=3))
        session.commit()

    resp = await client.delete(f"/api/documents/{doc_id}")
    assert resp.status_code == 200, resp.text
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 404
    with get_sessionmaker()() as session:
        left = session.query(PageText).filter(PageText.document_id == doc_id).count()
    assert left == 0, "the page text outlived its document"


async def test_deleting_a_worked_record_leaves_nothing_behind(authed):
    """A live record has EVERY child table populated at once, which the two tests above do not.

    It matters because `summaries` has two parents - `document_id` AND `job_id` - so the unit of
    work has to delete the summaries before the jobs or the second foreign key fails. That
    ordering is SQLAlchemy's to get right, and nothing here asserted it; this is the shape a
    reviewer actually presses Delete on.

    Small counts on purpose. The same shape was run at the widest real size on the box - 668
    page rows, the largest any document there has - and completed in 493 ms, so nothing about
    this is scale-sensitive and CI need not pay for it."""
    from anyio import Path

    from app.models import SegmentRow

    client, _ = authed
    doc_id = await _upload(client, pages=3)
    with get_sessionmaker()() as session:
        stored_path = session.get(Document, doc_id).stored_path
        job = Job(document_id=doc_id, kind="segment", state="done", model="m", prompt_version="v")
        session.add(job)
        session.flush()
        job_id = job.id
        for i in range(3):
            session.add(SegmentRow(job_id=job_id, idx=i, start=i + 1, end=i + 1, category="1"))
            session.add(ReviewRow(document_id=doc_id, idx=i, start=i + 1, end=i + 1, category="1"))
            session.add(
                Summary(
                    document_id=doc_id,
                    job_id=job_id,
                    idx=i,
                    title="t",
                    text="x",
                    row_start=i + 1,
                    row_end=i + 1,
                    row_category="1",
                )
            )
            session.add(PageText(document_id=doc_id, page=i + 1, text="ocr", char_count=3))
        session.commit()

    assert await Path(stored_path).exists(), "the upload should be on disk before the delete"
    assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 200
    # The scanned record is PHI, so an orphaned file is not merely untidy. `os.remove` is wrapped
    # in `except OSError` - correctly, an already-missing file must not block the delete - which
    # also means a removal that silently stopped working would look exactly like success.
    assert not await Path(stored_path).exists(), "the stored PDF outlived its record"

    with get_sessionmaker()() as session:
        left = {
            "jobs": session.query(Job).filter(Job.document_id == doc_id).count(),
            "segment_rows": session.query(SegmentRow).filter(SegmentRow.job_id == job_id).count(),
            "review_rows": session.query(ReviewRow).filter(ReviewRow.document_id == doc_id).count(),
            "summaries": session.query(Summary).filter(Summary.document_id == doc_id).count(),
            "page_texts": session.query(PageText).filter(PageText.document_id == doc_id).count(),
        }
        audited = (
            session.query(AuditLog)
            .filter(AuditLog.action == "delete", AuditLog.document_id == doc_id)
            .count()
        )
    assert left == dict.fromkeys(left, 0), f"orphans left behind: {left}"
    # The trail is written AFTER the row is gone, which is the one ordering that could silently
    # drop it - `AuditLog.document_id` carries no foreign key, so nothing would complain.
    assert audited == 1, "the delete was not recorded in the audit trail"


async def test_upload_rejects_non_pdf(authed):
    client, _ = authed
    resp = await client.post(
        "/api/documents", files={"pdf": ("x.pdf", b"not a pdf", "application/pdf")}
    )
    assert resp.status_code == 400


async def test_rows_put_validation_and_persistence(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=3)

    ok = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY}]},
    )
    assert ok.status_code == 200
    assert ok.json()["count"] == 1

    bad_range = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 5, "end": 2, "category": _VALID_CATEGORY}]},
    )
    assert bad_range.status_code == 400

    got = await client.get(f"/api/documents/{doc_id}")
    assert len(got.json()["rows"]) == 1  # the valid PUT persisted; the bad one did not replace it


async def test_rows_carry_the_rule_verdict_on_the_title(authed):
    """Each row reports whether a high-precision rule named its TITLE as administrative paperwork.

    This is what lets the review editor separate "a rule said this is paperwork" from "nothing
    identified this document" inside category 100 - the same value on screen today (issue #144).
    Title-derived only; the editor combines it with the live `category`.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    saved = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                # A rule answers 100: genuinely administrative, not part of the set to check by hand.
                {"start": 1, "end": 1, "category": "100", "title": "Proof of Service"},
                # No rule answers at all: the cascade guessed, which is the set #144 is about.
                {"start": 2, "end": 2, "category": "100", "title": "Placeholder Report"},
                # A rule answers something OTHER than 100. The row sits at 100 only because it was
                # segmented before that rule shipped (#161 sent History & Physical to 1), so it is
                # not settled paperwork and has to stay in the reviewer's list.
                {"start": 3, "end": 3, "category": "100", "title": "History and Physical"},
            ]
        },
    )
    assert saved.status_code == 200, saved.text

    rows = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert [row["ruled_paperwork"] for row in rows] == [True, False, False]


async def test_rows_round_trip_with_the_rule_verdict_attached(authed):
    """The read-only field must survive a save: the client's stripKeys removes only `_key`, so
    every autosave echoes `ruled_paperwork` back to the server."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    saved = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                {
                    "start": 1,
                    "end": 2,
                    "category": _VALID_CATEGORY,
                    "title": "Placeholder Report",
                    "ruled_paperwork": False,
                }
            ]
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["count"] == 1

    rows = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert len(rows) == 1
    assert rows[0]["title"] == "Placeholder Report"


def _set_method(doc_id, value, start=1, end=2):
    """Stamp a stored method onto one row, as the classifier would have."""
    with get_sessionmaker()() as session:
        row = session.scalar(
            select(ReviewRow).where(
                ReviewRow.document_id == doc_id, ReviewRow.start == start, ReviewRow.end == end
            )
        )
        row.method = value
        session.commit()


def _methods(doc_id):
    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        return [row.method for row in rows]


async def test_an_autosave_preserves_the_stored_classification_method(authed):
    """WHEN rows are saved with their ranges unchanged, THE SYSTEM SHALL keep each row's method.

    `_store_rows` DELETES every row and rebuilds it from the client payload, so anything the server
    owns is destroyed by an ordinary autosave unless it is carried across explicitly - which is why
    the dedup fields have been preserved by page range since they were added. `method` is written by
    the classifier and cannot be recovered without re-running it at model cost, so losing it on the
    reviewer's first keystroke would quietly empty the column the #188 filter reads.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": "100", "title": "Placeholder Report"},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY, "title": "Office Visit Note"},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_method(doc_id, "llm-disagree", 1, 2)
    _set_method(doc_id, "rules", 3, 4)

    # An ordinary autosave: same ranges, one edited title.
    rows[0]["title"] = "Placeholder Report (edited)"
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200

    assert _methods(doc_id) == ["llm-disagree", "rules"]


async def test_changing_a_rows_page_range_clears_its_method(authed):
    """A row whose range moved is different content, so the old verdict no longer describes it.

    Same rule the dedup fields follow, and for the same reason: the method was decided from THESE
    pages. Carrying it onto a re-spanned row would attach a classification to text that was never
    classified.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [{"start": 1, "end": 2, "category": "100", "title": "Placeholder Report"}]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_method(doc_id, "llm-disagree", 1, 2)

    rows[0]["end"] = 3  # the reviewer widened the document
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200

    assert _methods(doc_id) == [None]


async def test_a_client_cannot_write_the_classification_method(authed):
    """`method` is server-owned. The payload round-trips it, so it must be IGNORED on the way in.

    Otherwise a client could mark any row as confidently-classified and remove it from the very list
    the reviewers asked for.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    rows = [{"start": 1, "end": 2, "category": "100", "title": "Placeholder Report"}]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_method(doc_id, "llm-disagree", 1, 2)

    rows[0]["method"] = "llm+embedding"  # a client claiming the row is settled paperwork
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200

    assert _methods(doc_id) == ["llm-disagree"]


async def test_rows_carry_the_stored_method_in_the_payload(authed):
    """The editor needs the stored verdict to narrow its filter, so the GET must return it."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": "100", "title": "Placeholder Report"},
        {"start": 3, "end": 4, "category": "100", "title": "Sample Report"},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_method(doc_id, "llm+embedding", 1, 2)

    payload = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    # NULL for the untouched row: every row segmented before this column existed reads the same way,
    # and the filter shows those unchanged.
    assert [row["method"] for row in payload] == ["llm+embedding", None]


async def _rows_ready(client, doc_id, pages=4):
    """Two included rows, so summarize is not blocked by the "nothing selected" check."""
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY, "title": "A"},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY, "title": "B"},
    ]
    resp = await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    assert resp.status_code == 200, resp.text
    return rows


def _completed_dedup(doc_id, with_text=True):
    """A finished dedup job, plus the source_text such a run always leaves on every in-scope row."""
    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind="dedup",
                state="done",
                stage="deduping",
                current=1,
                total=1,
                model="m",
                title_model="m",
                audit_model="m",
                prompt_version="1",
                prompt_fingerprint="1",
                build_sha="test",
                catalog_revision=0,
            )
        )
        if with_text:
            for row in session.scalars(
                select(ReviewRow).where(ReviewRow.document_id == doc_id)
            ).all():
                row.source_text = "text"
        session.commit()


async def test_summarize_is_refused_when_no_duplicate_check_has_run(authed):
    """WHEN no dedup has ever completed, THE SYSTEM SHALL refuse to summarize.

    The defect this closes (#125): a record could go upload -> segment -> summarize with the
    duplicate check never running, and nothing said so - measured at 14 of 44 summarized documents
    on the box. The pipeline reported done, so duplicate copies reached a deliverable unseen.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _rows_ready(client, doc_id)

    resp = await client.post(f"/api/documents/{doc_id}/summarize/start", json={})
    assert resp.status_code == 409
    assert "not been checked for duplicates" in resp.json()["detail"]
    with get_sessionmaker()() as session:
        assert not session.scalars(
            select(Job).where(Job.document_id == doc_id, Job.kind == "summarize")
        ).all(), "nothing may be enqueued when the gate refuses"


async def test_summarize_is_refused_when_the_check_no_longer_covers_the_rows(authed):
    """A completed check whose coverage has moved is not a check of THESE rows.

    A completed dedup leaves source_text on every in-scope row, so a row without it means a
    boundary changed, a row appeared, or a row was newly included since. The message says which of
    the two refusals this is, because the reviewer's next action differs.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _rows_ready(client, doc_id)
    _completed_dedup(doc_id, with_text=False)  # ran, but covers none of the current rows

    resp = await client.post(f"/api/documents/{doc_id}/summarize/start", json={})
    assert resp.status_code == 409
    assert "changed since the last duplicate check" in resp.json()["detail"]


async def test_summarize_proceeds_once_a_current_check_exists(authed):
    """The ordinary path: check first, then summarize, with no flag and no audit needed."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _rows_ready(client, doc_id)
    _completed_dedup(doc_id)

    resp = await client.post(f"/api/documents/{doc_id}/summarize/start", json={})
    assert resp.status_code == 200, resp.text


async def test_the_summarize_route_stamps_the_backend_resolved_model(authed, monkeypatch):
    """WHEN a summarize job is enqueued, THE SYSTEM SHALL stamp the model resolved for the backend
    that will answer it - `model_for("body")` - and never `summary_model`.

    The two hold the SAME string on Gemini, which is why reverting this route would look harmless
    locally and fail only against a pod. `config._derive` defaults `summary_model` to a Gemini name
    for EVERY backend, so a route reading it sent that name to vLLM and 404'd on the first call.
    The config tests pin the resolver; only a test driving the ROUTE sees a call site regress.

    The sentinel is patched onto `summary_body_model` rather than flipping `llm_backend`, and that
    is load-bearing: `_apply_vllm_call_defaults` runs in `_derive` at CONSTRUCTION, so setting the
    backend on a built Settings re-resolves nothing and the triple keeps its Gemini names. Measured,
    not assumed - a test written that way passes while exercising none of this.
    """
    from tests.conftest import lanes

    settings = get_settings()
    monkeypatch.setattr(settings, "summary_body_model", "served-by-the-pod/model")
    # Control: the two must differ, or the assertion cannot tell which setting was read.
    assert settings.summary_model != "served-by-the-pod/model"

    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _rows_ready(client, doc_id)
    _completed_dedup(doc_id)
    queue = lanes("summarize")
    queue.empty()
    try:
        resp = await client.post(f"/api/documents/{doc_id}/summarize/start", json={})
        assert resp.status_code == 200, resp.text
        with get_sessionmaker()() as session:
            job = session.scalars(
                select(Job).where(Job.document_id == doc_id, Job.kind == "summarize")
            ).one()
            assert job.model == "served-by-the-pod/model"
    finally:
        queue.empty()


async def test_a_reviewer_can_skip_the_check_and_the_choice_is_recorded(authed):
    """The gate is SOFT by design: skipping is allowed, but it must be a decision with a trace.

    Without the audit row this is indistinguishable from the omission the gate exists to stop.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _rows_ready(client, doc_id)

    resp = await client.post(
        f"/api/documents/{doc_id}/summarize/start", json={"skip_duplicate_check": True}
    )
    assert resp.status_code == 200, resp.text
    with get_sessionmaker()() as session:
        actions = [
            a.action
            for a in session.scalars(select(AuditLog).where(AuditLog.document_id == doc_id)).all()
        ]
    assert "summarize.skip_duplicate_check" in actions


async def test_an_invalid_row_is_reported_before_the_duplicate_gate(authed):
    """Order matters: a reviewer cannot act on the duplicate gate while their rows are invalid."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    resp = await client.post(
        f"/api/documents/{doc_id}/summarize/start",
        json={"rows": [{"start": 9, "end": 2, "category": _VALID_CATEGORY}]},
    )
    assert resp.status_code == 400
    assert "duplicate" not in resp.json()["detail"].lower()


def _set_dedup_fields(doc_id, ranges, group=1):
    """Mark the given (start, end) rows as a confirmed duplicate cluster with stored OCR text."""
    with get_sessionmaker()() as session:
        for start, end in ranges:
            row = session.scalar(
                select(ReviewRow).where(
                    ReviewRow.document_id == doc_id,
                    ReviewRow.start == start,
                    ReviewRow.end == end,
                )
            )
            row.source_text = f"ocr text {start}-{end}"
            row.dupe_group = group
            row.dupe_primary = start == ranges[0][0]
            row.dupe_dismissed = False
        session.commit()


def _dedup_state(doc_id):
    """[(start, end, source_text is not None, dupe_group, dupe_primary, dupe_dismissed)] by idx."""
    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        return [
            (
                r.start,
                r.end,
                r.source_text is not None,
                r.dupe_group,
                r.dupe_primary,
                r.dupe_dismissed,
            )
            for r in rows
        ]


async def test_row_save_preserves_dedup_fields_on_unchanged_ranges(authed):
    # WHEN only category/include/title change, THE SYSTEM SHALL retain the dedup annotations.
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_dedup_fields(doc_id, [(1, 2), (3, 4)])

    edited = [
        {"start": 1, "end": 2, "category": "3", "include": False, "title": "Renamed"},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY, "include": True},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": edited})
    ).status_code == 200

    state = _dedup_state(doc_id)
    assert state[0] == (1, 2, True, 1, True, False)
    assert state[1] == (3, 4, True, 1, False, False)


async def test_summarize_start_sees_rows_written_in_the_same_request(authed):
    """Regression: _store_rows loads document.review_rows to snapshot the dedup fields, so the
    collection must be expired after the rewrite - otherwise summarize_start's "at least one row is
    included" check reads the stale (pre-delete) collection and wrongly 400s."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    resp = await client.post(
        f"/api/documents/{doc_id}/summarize/start",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )
    assert resp.status_code != 400, resp.text  # must not be "no rows are marked for summarization"


async def test_row_save_drops_dedup_fields_when_boundary_changes(authed):
    # WHEN a row's (start,end) no longer matches a pre-save row, its dedup fields reset; untouched
    # rows keep theirs (the merge case: three copies -> one merged row leaves a 2-copy cluster).
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY},
        {"start": 5, "end": 5, "category": _VALID_CATEGORY},
        {"start": 6, "end": 6, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_dedup_fields(doc_id, [(1, 2), (3, 4), (5, 5)])

    # Merge pages 5-6 into one row: that row is new, so it loses the grouping.
    merged = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY},
        {"start": 5, "end": 6, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": merged})
    ).status_code == 200

    state = _dedup_state(doc_id)
    assert state[0] == (1, 2, True, 1, True, False)  # untouched copy keeps its group
    assert state[1] == (3, 4, True, 1, False, False)  # untouched copy keeps its group
    assert state[2] == (5, 6, False, None, False, False)  # merged row: defaults


async def test_duplicates_hides_single_member_groups(authed):
    # WHEN a group has one member it is not a cluster; >=2 members are returned.
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 3, "category": _VALID_CATEGORY},
        {"start": 4, "end": 4, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_dedup_fields(doc_id, [(1, 2)], group=7)  # a lone member -> must not surface
    body = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert body["clusters"] == []

    _set_dedup_fields(doc_id, [(3, 3), (4, 4)], group=8)  # a real pair -> surfaces
    body = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert [c["group"] for c in body["clusters"]] == [8]
    assert len(body["clusters"][0]["rows"]) == 2


async def test_unreviewed_count_follows_inclusion_not_the_primary_mark(authed):
    """A cluster needs the reviewer only while 2+ of its copies would still be summarized, so a
    keep-one stays resolved even after a re-check clears the group and re-derives it."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_dedup_fields(doc_id, [(1, 2), (3, 4)])

    async def count():
        return (await client.get(f"/api/documents/{doc_id}/status")).json()[
            "unreviewed_duplicate_groups"
        ]

    def patch(**values):
        with get_sessionmaker()() as session:
            for row in session.scalars(
                select(ReviewRow).where(ReviewRow.document_id == doc_id, ReviewRow.start == 3)
            ).all():
                for key, value in values.items():
                    setattr(row, key, value)
            session.commit()

    patch(dupe_primary=False)  # two included copies, no primary marked -> needs review
    assert await count() == 1

    patch(include=False)  # only one copy would be summarized -> resolved
    assert await count() == 0

    patch(include=True, dupe_dismissed=True)  # "not duplicates" -> never advised again
    assert await count() == 0


async def test_duplicates_stale_flag_tracks_unchecked_included_rows(authed):
    # stale = a dedup finished AND an included row has no stored OCR text (boundary change).
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_dedup_fields(doc_id, [(1, 2), (3, 4)])

    # No dedup job yet -> nothing to be stale against.
    assert (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["stale"] is False

    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind="dedup",
                state="done",
                stage="deduping",
                model="m",
                prompt_version="1",
            )
        )
        session.commit()

    # Every included row still has stored text -> not stale.
    assert (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["stale"] is False

    # A boundary change leaves an included row with no stored text -> stale.
    changed = [
        {"start": 1, "end": 3, "category": _VALID_CATEGORY},
        {"start": 4, "end": 4, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": changed})
    ).status_code == 200
    assert (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["stale"] is True


async def test_duplicates_stale_flag_ignores_rows_the_reviewer_excluded(authed):
    """Staleness follows the dedup SCOPE, which is the rows the reviewer CHECKED.

    Rewritten 2026-08-06 with the scope change; it previously asserted the opposite, because dedup
    read every row. Without this the flag would be permanently true on any record with an exclusion:
    an excluded row is never OCR'd, so its source_text stays None forever and the tab would offer a
    re-check that could not change anything.

    A row the reviewer LATER includes is a different matter - dedup has genuinely not seen it, so the
    offer is real.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY, "include": False},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_dedup_fields(
        doc_id, [(1, 2)]
    )  # only the included row was checked, which is the whole scope
    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind="dedup",
                state="done",
                stage="deduping",
                model="m",
                prompt_version="1",
            )
        )
        session.commit()

    async def stale():
        return (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["stale"]

    # Every INCLUDED row has stored text; the excluded one never will. Not stale.
    assert await stale() is False

    # Including that row puts it in scope, and dedup has not read it -> the re-check offer is real.
    included = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY, "include": True},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": included})
    ).status_code == 200
    assert await stale() is True


async def test_duplicates_stale_flag_still_counts_a_dismissed_but_included_row(authed):
    """A DISMISSED cluster is not an EXCLUDED row - dismissing says "not duplicates", not "do not
    summarize" - so a dismissed row that is still checked stays in dedup's scope and still counts."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_dedup_fields(doc_id, [(1, 2)])  # row 2 has no stored text
    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind="dedup",
                state="done",
                stage="deduping",
                model="m",
                prompt_version="1",
            )
        )
        row = session.scalar(
            select(ReviewRow).where(ReviewRow.document_id == doc_id, ReviewRow.start == 3)
        )
        row.dupe_dismissed = True
        session.commit()

    resp = await client.get(f"/api/documents/{doc_id}/duplicates")
    assert resp.json()["stale"] is True


async def test_summaries_empty_and_export_conflict(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    assert (await client.get(f"/api/documents/{doc_id}/summaries")).json() == []
    export = await _download(
        client, f"/api/documents/{doc_id}/export", json={"patientName": "Synthetic Patient"}
    )
    assert export.status_code == 409  # no summaries to export yet


async def test_export_pdf_conflict_when_no_summaries(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    resp = await _download(
        client, f"/api/documents/{doc_id}/export/pdf", json={"patientName": "Synthetic Patient"}
    )
    assert resp.status_code == 409  # no summaries to export yet


async def test_export_pdf_returns_linked_pdf_with_working_links(authed):
    """The runnable link-proof: summary letter first + source appended, one GOTO link per summary
    with a non-zero hotspot targeting its source page (row_start)."""
    import pymupdf

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title="Progress Report",
                text="summary body text",
                row_start=2,
                row_end=2,
                row_category=_VALID_CATEGORY,
            )
        )
        session.commit()

    resp = await _download(
        client, f"/api/documents/{doc_id}/export/pdf", json={"patientName": "Synthetic Patient"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/pdf"

    doc = pymupdf.open(stream=resp.content, filetype="pdf")
    src_pages = 2
    summ = doc.page_count - src_pages
    assert summ >= 1  # a summary letter precedes the source
    gotos = [
        link
        for pno in range(doc.page_count)
        for link in doc[pno].get_links()
        if link.get("kind") == pymupdf.LINK_GOTO
    ]
    assert len(gotos) == 1
    link = gotos[0]
    assert link["page"] == summ + (2 - 1)  # source page row_start=2 -> combined index
    # real, clickable hotspot
    assert link["from"].width > 1
    assert link["from"].height > 1
    doc.close()


async def test_the_excluded_flag_survives_a_summary_edit(authed):
    """`summary.excluded` is the SOLE server-side control of what reaches a deliverable - the export
    takes `document.summaries` filtered only by this flag - and nothing asserted it round-trips.

    Grepping `backend/tests/` for `excluded` returns only a duplicates-staleness test and comments,
    so the one write path for the flag, `PUT /summaries/{idx}`, was unpinned. Written before the
    surrounding handler is refactored, so it characterizes today's behaviour rather than the change.

    Scope is deliberately the round-trip, not the export contents: proving a title is absent from a
    generated .docx needs the document parsed, and the untested seam is the write, not the render.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        for idx in (0, 1):
            session.add(
                Summary(
                    document_id=doc_id,
                    job_id=job.id,
                    idx=idx,
                    title=f"Report {idx}",
                    text=f"summary body {idx}",
                    row_start=idx + 1,
                    row_end=idx + 1,
                    row_category=_VALID_CATEGORY,
                )
            )
        session.commit()

    resp = await client.put(f"/api/documents/{doc_id}/summaries/1", json={"excluded": True})
    assert resp.status_code == 200, resp.text

    with get_sessionmaker()() as session:
        flags = {
            s.idx: bool(s.excluded)
            for s in session.scalars(select(Summary).where(Summary.document_id == doc_id))
        }
    assert flags == {0: False, 1: True}

    # And it clears again, so the flag is a toggle rather than a one-way door.
    assert (
        await client.put(f"/api/documents/{doc_id}/summaries/1", json={"excluded": False})
    ).status_code == 200
    with get_sessionmaker()() as session:
        again = session.scalar(
            select(Summary).where(Summary.document_id == doc_id, Summary.idx == 1)
        )
        assert bool(again.excluded) is False


def test_manualcheck_flag_is_stripped_from_both_exports():
    """The [ManualCheck] review flag never appears in the Word title or the linked-PDF link title
    (it stays an in-app flag only; a finished report/PDF cannot be edited to remove it)."""
    from app.api.documents import _export_entry, _pdf_entry

    summary = Summary(
        document_id="d",
        job_id=1,
        idx=0,
        title="[ManualCheck] Dr Scan. MRI Report (Pages 3-5)",
        text="body",
        row_start=3,
        row_end=5,
        row_category="3",
        manual_check=True,
        date="-",
    )
    word = _export_entry(summary)
    pdf = _pdf_entry(summary)
    assert "[ManualCheck]" not in word["summaryTitle"]
    assert "[ManualCheck]" not in pdf["linkTitle"]
    assert "MRI Report" in word["summaryTitle"]
    assert "MRI Report" in pdf["linkTitle"]


# One decorated title, one date, one body, shared by the three tests below. `summarize_row` returns
# titles in this shape because the app displays all three markers; every path that produces a
# DELIVERED document has to take them off again.
_DECORATED_TITLE = "[ManualCheck] MRI OF THE CERVICAL SPINE [Diagnostic Study] (Pages 12-19)"
_PRESENTABLE_TITLE = "MRI OF THE CERVICAL SPINE"
_ENTRY_DATE = "01/02/2020"
_ENTRY_BODY = "body text"
_BUNDLE_ROW = {"start": 12, "end": 19, "category": "3", "flag": "x"}


def _stub_decorated_summarize_row(monkeypatch):
    """Make `bundles`' summarize_row return the decorated shape, and hand back the bundle entry."""
    from app.services import bundles

    monkeypatch.setattr(
        bundles.summarize_engine,
        "summarize_row",
        lambda *a, **k: {
            "summaryDate": _ENTRY_DATE,
            "summaryTitle": _DECORATED_TITLE,
            "summaryText": _ENTRY_BODY,
        },
    )
    return bundles.bundle_summary_entries("/x.pdf", [_BUNDLE_ROW])


def test_the_bundle_export_strips_the_same_markers_as_the_review_export(monkeypatch):
    """The THIRD path into a delivered Word document, and it was the one that did not strip.

    `bundles.bundle_summary_entries` built its entries straight from `summarize_row`'s decorated
    `summaryTitle`, so a bundle-summarize download shipped `[ManualCheck] `, ` [Diagnostic Study]`
    and ` (Pages X-Y)` to the client while the review export stripped all three. The test above
    pinned the invariant for the Word and linked-PDF paths - two of the three - which is how the
    asymmetry survived.
    """
    entries = _stub_decorated_summarize_row(monkeypatch)

    assert len(entries) == 1
    title = entries[0]["summaryTitle"]
    for marker in ("[ManualCheck]", "[Diagnostic Study]", "(Pages"):
        assert marker not in title, f"the bundle export still ships {marker}: {title!r}"
    assert title == _PRESENTABLE_TITLE


def test_one_blank_document_does_not_discard_the_rest_of_the_bundle(monkeypatch):
    """DEMONSTRATES the bug: an unreadable row threw away every summary generated before it.

    `summarize_row` raises EmptyExtractionError for a row whose pages read cleanly and yield no
    words - a photograph, a film, a separator sheet. With no per-row isolation that propagated out
    of `bundle_summary_entries`, and the caller's `except PipelineError` discarded the `entries`
    list, throwing away real model calls already spent and failing a bundle that was mostly fine.
    `_pipeline_error_response` already classifies that exception 422, "a property of the document".
    """
    from app.errors import EmptyExtractionError
    from app.services import bundles

    rows = [
        {"start": 1, "end": 2, "category": "3", "flag": "-"},
        {"start": 3, "end": 3, "category": "3", "flag": "-"},  # the blank one
        {"start": 4, "end": 5, "category": "3", "flag": "-"},
    ]

    def fake(pdf_path, row, *a, **k):
        if int(row["start"]) == 3:
            raise EmptyExtractionError("no OCR text for pages 3-3")
        return {"summaryDate": _ENTRY_DATE, "summaryTitle": _DECORATED_TITLE, "summaryText": "b"}

    monkeypatch.setattr(bundles.summarize_engine, "summarize_row", fake)

    entries = bundles.bundle_summary_entries("/x.pdf", rows)

    # The two readable documents survive; the blank one is omitted rather than sinking the bundle.
    assert len(entries) == 2


def test_an_all_blank_bundle_raises_rather_than_downloading_an_empty_report(monkeypatch):
    """The regression the per-row skip introduced, and the reason it needs a floor.

    Skipping every blank row leaves `entries == []`, which `bundle_summarize` would hand to
    `build_mrr_document` and stream as a 200 - a Word file with a letterhead and no summaries. That
    converts a clear error into a silently empty client deliverable. Re-raising restores the 422
    "No readable text was found in this document" the un-isolated loop produced, which is the honest
    answer when there is nothing to deliver. Caught on review by @adrian-g.
    """
    from app.errors import EmptyExtractionError
    from app.services import bundles

    def fake(pdf_path, row, *a, **k):
        raise EmptyExtractionError("no OCR text")

    monkeypatch.setattr(bundles.summarize_engine, "summarize_row", fake)

    with pytest.raises(EmptyExtractionError):
        bundles.bundle_summary_entries("/x.pdf", [_BUNDLE_ROW, dict(_BUNDLE_ROW, start=20, end=21)])

    # An EMPTY row list is not the same situation - nothing was asked for, so nothing is wrong.
    assert bundles.bundle_summary_entries("/x.pdf", []) == []


def test_one_unreadable_transcript_does_not_discard_the_rest_of_the_bundle(monkeypatch):
    """IF one row raises TranscriptPagesUnreadableError, THEN the system SHALL omit that row and
    RETAIN every entry already built.

    Same argument as the blank-document case above, different trigger. Without the per-row catch the
    exception leaves `bundle_summary_entries` and the caller's `except PipelineError` discards
    `entries` - throwing away summaries that each cost a real model call, over one deposition whose
    printed page numbers could not be read.

    THE ROW THAT RAISES IS DELIBERATELY NOT FIRST. With it first there are no prior entries to lose,
    so the test would pass with the retention broken - it would only be asserting that the loop
    continues. The entry built BEFORE it is the whole point.
    """
    from app.errors import TranscriptPagesUnreadableError
    from app.services import bundles

    rows = [
        {"start": 1, "end": 2, "category": "9", "flag": "-"},  # summarized BEFORE the failure
        {"start": 3, "end": 3, "category": "9", "flag": "-"},  # the truncated page-number read
        {"start": 4, "end": 5, "category": "9", "flag": "-"},
    ]

    def fake(pdf_path, row, *a, **k):
        if int(row["start"]) == 3:
            raise TranscriptPagesUnreadableError("truncated at 2048 output tokens")
        return {"summaryDate": _ENTRY_DATE, "summaryTitle": _DECORATED_TITLE, "summaryText": "b"}

    monkeypatch.setattr(bundles.summarize_engine, "summarize_row", fake)

    entries = bundles.bundle_summary_entries("/x.pdf", rows)

    assert len(entries) == 2, "the summaries built before and after the bad row must both survive"


def test_a_wholly_unreadable_transcript_bundle_names_the_page_numbers_not_blank_text(monkeypatch):
    """WHEN every row is skipped for unreadable transcript pages, THE SYSTEM SHALL raise
    TranscriptPagesUnreadableError rather than the blank-text one.

    The floor must still refuse to stream an empty Word file, but the message it refuses WITH has to
    describe what happened. "No readable text was found" sends the reader to check the scan quality
    of pages that read perfectly well; the text was fine, the printed page numbers were not.
    """
    from app.errors import TranscriptPagesUnreadableError
    from app.services import bundles

    def fake(pdf_path, row, *a, **k):
        raise TranscriptPagesUnreadableError("truncated")

    monkeypatch.setattr(bundles.summarize_engine, "summarize_row", fake)

    with pytest.raises(TranscriptPagesUnreadableError):
        bundles.bundle_summary_entries("/x.pdf", [_BUNDLE_ROW, dict(_BUNDLE_ROW, start=20, end=21)])


def test_a_mixture_of_skip_causes_falls_back_to_the_blank_text_message(monkeypatch):
    """WHEN rows are skipped for DIFFERENT reasons and none survives, THE SYSTEM SHALL raise
    EmptyExtractionError.

    Only a single unanimous cause can honestly be named. This is the control for the test above: it
    is what stops "name the cause" from degenerating into "name whichever cause was seen last",
    which would be arbitrary and order-dependent on the row sequence.
    """
    from app.errors import EmptyExtractionError, TranscriptPagesUnreadableError
    from app.services import bundles

    def fake(pdf_path, row, *a, **k):
        if int(row["start"]) == 20:
            raise TranscriptPagesUnreadableError("truncated")
        raise EmptyExtractionError("no OCR text")

    monkeypatch.setattr(bundles.summarize_engine, "summarize_row", fake)

    with pytest.raises(EmptyExtractionError):
        bundles.bundle_summary_entries("/x.pdf", [_BUNDLE_ROW, dict(_BUNDLE_ROW, start=20, end=21)])


def test_a_missing_ocr_binary_still_aborts_the_whole_bundle(monkeypatch):
    """GUARDS the carve-out, and it is the half that makes the fix safe.

    OcrUnavailableError means Tesseract or Poppler is absent, which fails identically on every
    remaining row - continuing would spend the rest of the loop rediscovering that one row at a
    time and hand back a bundle silently missing everything. Only the per-document failure is
    skipped.
    """
    from app.errors import OcrUnavailableError
    from app.services import bundles

    def fake(pdf_path, row, *a, **k):
        raise OcrUnavailableError("Tesseract not found")

    monkeypatch.setattr(bundles.summarize_engine, "summarize_row", fake)

    with pytest.raises(OcrUnavailableError):
        bundles.bundle_summary_entries("/x.pdf", [_BUNDLE_ROW])


def test_all_three_export_paths_agree_on_the_same_decorated_title(monkeypatch):
    """Asserts the paths AGREE rather than checking each alone.

    Each was internally consistent and they still disagreed - the same shape as the Word/PDF
    formatting split. A one-sided test catches none of this.
    """
    from app.api.documents import _export_entry, _pdf_entry

    summary = Summary(
        document_id="d",
        job_id=1,
        idx=0,
        title=_DECORATED_TITLE,
        text=_ENTRY_BODY,
        row_start=_BUNDLE_ROW["start"],
        row_end=_BUNDLE_ROW["end"],
        row_category=_BUNDLE_ROW["category"],
        manual_check=True,
        date=_ENTRY_DATE,
    )
    bundle_title = _stub_decorated_summarize_row(monkeypatch)[0]["summaryTitle"]

    assert _export_entry(summary)["summaryTitle"] == bundle_title
    assert _pdf_entry(summary)["linkTitle"] == bundle_title


def _diagnostic_summary(**over):
    """A stored diagnostic summary whose title already carries an engine page suffix."""
    fields = dict(
        document_id="d",
        job_id=1,
        idx=0,
        title="Dr Scan. MRI Report (Pages 3-5)",
        text="body",
        row_start=3,
        row_end=5,
        row_category="3",
        date="-",
    )
    fields.update(over)
    return Summary(**fields)


def test_page_range_is_omitted_by_default_and_included_on_request():
    """A presentable report carries no per-record page ranges; the reviewer opts in per export."""
    from app.api.documents import _export_entry, _export_title_and_text, _pdf_entry

    summary = _diagnostic_summary()
    plain, _ = _export_title_and_text(summary)
    with_pages, _ = _export_title_and_text(summary, with_pages=True)

    assert "(Pages" not in plain
    # The internal [Diagnostic Study] tag no longer survives either: like [ManualCheck] it is a
    # review marker, and the human-written deliverables this output is measured against carry none.
    assert "[Diagnostic Study]" not in plain
    assert with_pages == "Dr Scan. MRI Report (Pages 3-5)"

    assert _export_entry(summary)["summaryTitle"] == plain
    assert _export_entry(summary, with_pages=True)["summaryTitle"] == with_pages
    assert _pdf_entry(summary)["linkTitle"] == plain
    assert _pdf_entry(summary, with_pages=True)["linkTitle"] == with_pages
    # Dropping the text must not disturb the hyperlink target.
    assert _pdf_entry(summary)["startPage"] == 3


def test_stale_page_suffix_is_stripped_either_way():
    """A stored suffix can be stale (wrong range after a row edit, or an en-dash range from the web
    view), so the export rebuilds it from row_start/row_end instead of trusting the title."""
    from app.api.documents import _export_title_and_text

    stale = _diagnostic_summary(edited_title="MRI Report (Pages 1-9)")
    assert "(Pages" not in _export_title_and_text(stale)[0]
    assert _export_title_and_text(stale, with_pages=True)[0].endswith("(Pages 3-5)")
    en_dash = _diagnostic_summary(edited_title="MRI Report (Pages 1\u20139)")
    assert "(Pages" not in _export_title_and_text(en_dash)[0]


def _exported(**over):
    """One Summary through the shared export path -> its exported body."""
    from app.api.documents import _export_title_and_text

    fields = dict(
        document_id="d",
        job_id=1,
        idx=0,
        title="Work Status Report (Pages 1-2)",
        text="**DOI**:05/08/2022, Body.",
        row_start=1,
        row_end=2,
        row_category="1",
        date="-",
    )
    fields.update(over)
    return _export_title_and_text(Summary(**fields))[1]


def test_export_restores_every_stated_injury_date():
    """The Summaries UI strips the DOI prefix into its edit box, so an edited body has none and the
    export re-applies it from the raw text - it must carry EVERY date the document stated, not just
    the first."""
    body = _exported(
        text="**DOI**:05/08/2022, 06/01/2023, Body.", edited_text="Reviewer's rewrite."
    )
    assert body == "**DOI**:05/08/2022, 06/01/2023, Reviewer's rewrite."


def test_export_does_not_double_up_or_invent_a_doi():
    # The effective text already carries the prefix -> no second one.
    assert _exported() == "**DOI**:05/08/2022, Body."
    # Nothing stated -> nothing added.
    assert _exported(text="Body with no injury date.") == "Body with no injury date."


def test_export_restores_a_house_grammar_prefix():
    # WHEN a summary stored in the house grammar has its prefix stripped by a reviewer edit,
    # THE SYSTEM SHALL restore it in the same grammar, including a cumulative-trauma period.
    assert (
        _exported(text="**DOI**: 05/08/22. Body.", edited_text="Rewrite.")
        == "**DOI**: 05/08/22. Rewrite."
    )
    assert (
        _exported(text="**DOI**: CT 01/02/20-03/04/21. Body.", edited_text="Rewrite.")
        == "**DOI**: CT 01/02/20-03/04/21. Rewrite."
    )


def test_export_puts_a_stored_summarys_labels_in_title_case_but_never_a_reviewers_own():
    # DEMONSTRATES: a summary stored before the labels rule reads right in the deliverable without a
    # re-run. GUARD: a reviewer's own edit is theirs.
    stored = "**Subjective complaints**: neck pain. **Range of motion**: full."
    expected = "**Subjective Complaints**: neck pain. **Range of Motion**: full."
    assert _exported(text=stored) == expected
    assert _exported(text="Body.", edited_text=stored).endswith(stored)


def test_export_title_carries_no_internal_tags():
    # WHEN a category-3 summary is exported, THE SYSTEM SHALL emit a title with neither internal
    # tag: [Diagnostic Study] used to be re-applied here, and the human-written deliverables this
    # output is measured against carry neither marker.
    from app.api.documents import _export_title_and_text

    tagged = _diagnostic_summary(title="[ManualCheck] MRI OF THE LUMBAR SPINE [Diagnostic Study]")
    title = _export_title_and_text(tagged)[0]
    assert "[Diagnostic Study]" not in title
    assert "[ManualCheck]" not in title
    assert title == "MRI OF THE LUMBAR SPINE"


async def test_bundle_pdf_and_category_errors(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}]},
    )

    ok = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "Diagnostic & Operative"},
    )
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "application/pdf"

    empty = await _download(client, f"/api/documents/{doc_id}/bundle/pdf", json={"categories": []})
    assert empty.status_code == 400  # non-empty list required

    unmatched = await _download(
        client, f"/api/documents/{doc_id}/bundle/pdf", json={"categories": [_OTHER_CATEGORY]}
    )
    assert unmatched.status_code == 409  # nothing in this record matches


async def test_a_bundle_omits_a_copy_the_reviewer_resolved_away(authed):
    """DEMONSTRATES the bug: a confirmed duplicate copy was bundled a second time.

    `resolve_duplicate`'s keep_one marks one member `dupe_primary` and leaves the CATEGORY alone, so
    the other copies still look like ordinary rows of that category. Selecting purely on category
    put their pages into the combined PDF again, and made bundle-summarize pay to write an
    independent summary of a document already being delivered once.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": p, "end": p, "category": _VALID_CATEGORY} for p in (1, 2, 3)]},
    )
    # The state keep_one leaves: one cluster, page 2 the primary, page 3 a resolved-away copy.
    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.start)
        ).all()
        for row, primary in ((rows[1], True), (rows[2], False)):
            row.dupe_group = 1
            row.dupe_primary = primary
            row.dupe_dismissed = False
        session.commit()

    got = await _download(
        client, f"/api/documents/{doc_id}/bundle/pdf", json={"categories": [_VALID_CATEGORY]}
    )

    from pypdf import PdfReader

    assert got.status_code == 200
    # The standalone row and the cluster's primary - not the copy resolved away.
    assert len(PdfReader(io.BytesIO(got.content)).pages) == 2


async def test_an_unresolved_cluster_keeps_every_member_in_the_bundle(authed):
    """The state a cluster spends MOST of its life in, and the one a row-only test missed.

    `worker/tasks.py` writes `dupe_group`, `dupe_similarity` and `dupe_dismissed` on each member and
    never touches `dupe_primary` - that becomes true only in `resolve_duplicate`'s keep_one. So a
    cluster nobody has opened has no primary, and judging a row in isolation reads that as "resolved
    away" and drops EVERY member: the document is delivered zero times instead of once, strictly
    worse than the double delivery this fix is for.

    Measured on the box: 48 of 138 clusters (35%) are in this state, and 125 of the 165 rows the
    row-only test removed came from them. Caught on review by @adrian-g; the keep_one and dismiss
    tests both passed while this was broken.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": p, "end": p, "category": _VALID_CATEGORY} for p in (1, 2)]},
    )
    # Exactly what the dedup worker leaves behind: grouped, no primary, not dismissed.
    with get_sessionmaker()() as session:
        for row in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all():
            row.dupe_group = 1
            row.dupe_primary = False
            row.dupe_dismissed = False
        session.commit()

    got = await _download(
        client, f"/api/documents/{doc_id}/bundle/pdf", json={"categories": [_VALID_CATEGORY]}
    )

    from pypdf import PdfReader

    assert got.status_code == 200, "an unopened cluster is a question, not a resolution"
    assert len(PdfReader(io.BytesIO(got.content)).pages) == 2


async def test_a_dismissed_cluster_keeps_both_copies_in_the_bundle(authed):
    """GUARDS the carve-out, and it is what stops this over-reaching.

    "Dismiss" means the reviewer looked and said these are NOT duplicates - both rows are real
    documents again and both belong in the bundle. Filtering on `dupe_group` alone would drop one.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": p, "end": p, "category": _VALID_CATEGORY} for p in (1, 2)]},
    )
    with get_sessionmaker()() as session:
        for row in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all():
            row.dupe_group = 1
            row.dupe_primary = False
            row.dupe_dismissed = True
        session.commit()

    got = await _download(
        client, f"/api/documents/{doc_id}/bundle/pdf", json={"categories": [_VALID_CATEGORY]}
    )

    from pypdf import PdfReader

    assert got.status_code == 200
    assert len(PdfReader(io.BytesIO(got.content)).pages) == 2


async def test_an_unchecked_row_is_still_bundled(authed):
    """GUARDS against the fix I nearly shipped, which would have broken the Depositions bundle.

    Filtering on `include` looks like the natural rule and is wrong: migration `a7c3f2e9b1d4` ran
    `UPDATE review_rows SET include = false WHERE category IN ('9','100')`, and `a9c4e13f70b2`
    turned depositions back on WITHOUT backfilling the rows. Measured on the box, an `include`
    filter would have returned nothing for 11 of 30 documents holding depositions - so the
    Depositions preset would have stopped working on older records. Caught on review by @adrian-g.

    (Diagnostic/operative would have been emptied for 0 of 67, not the 30 an earlier version of this
    note claimed - that came from a `bool_and(include)` query, which answers "has ANY unchecked row"
    where it needed `bool_or`.)
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                {"start": 1, "end": 1, "category": _VALID_CATEGORY, "include": False},
                {"start": 2, "end": 2, "category": _VALID_CATEGORY, "include": False},
            ]
        },
    )

    got = await _download(
        client, f"/api/documents/{doc_id}/bundle/pdf", json={"categories": [_VALID_CATEGORY]}
    )

    from pypdf import PdfReader

    assert got.status_code == 200, "an unchecked row is not a duplicate and still belongs here"
    assert len(PdfReader(io.BytesIO(got.content)).pages) == 2


async def test_bundle_summarize_ocr_unavailable_returns_friendly_503(authed, monkeypatch):
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}]},
    )

    import app.services.summarize_engine as se

    def boom(*_args, **_kwargs):
        raise OcrUnavailableError("no tesseract")

    monkeypatch.setattr(se, "summarize_row", boom)
    resp = await _download(
        client, f"/api/documents/{doc_id}/bundle/summarize", json={"categories": [_VALID_CATEGORY]}
    )
    assert resp.status_code == 503
    assert "OCR" in resp.json()["error"]  # friendly message, never the raw vendor error


async def test_bundle_summarize_happy_path_returns_docx(authed, monkeypatch):
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}]},
    )

    import app.services.summarize_engine as se

    def fake(_pdf_path, row, _model=None, prompt=None, verify=None, standalone_studies=None):
        return {
            "summaryDate": row.get("date", "-"),
            "summaryTitle": "T (Pages 1-1)",
            "summaryText": "body",
            "manualCheck": "",
            "sourceText": "x",
        }

    monkeypatch.setattr(se, "summarize_row", fake)
    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/summarize",
        json={"categories": [_VALID_CATEGORY], "patientName": "Synthetic Patient"},
    )
    assert resp.status_code == 200
    assert "wordprocessingml" in resp.headers["content-type"]


async def test_resummarize_mocked_happy_path(authed, monkeypatch):
    client, _ = authed
    doc_id = await _upload(client, pages=1)

    # A resummarize target needs an existing Summary (and its owning Job).
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title="old title",
                text="old text",
                row_start=1,
                row_end=1,
                row_category=_VALID_CATEGORY,
            )
        )
        session.commit()

    import app.api.documents as documents_module

    def fake(_pdf_path, _row, _model=None, prompt=None, standalone_studies=None):
        return {
            "summaryTitle": "New Title (Pages 1-1)",
            "summaryDate": "-",
            "summaryText": "new body",
            "manualCheck": "",
            "sourceText": "x",
        }

    monkeypatch.setattr(documents_module, "summarize_row", fake)
    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")
    assert resp.status_code == 200
    assert resp.json()["summaryTitle"].startswith("New Title")


def _seed_summary(doc_id, *, verified_title=None, row_category=None, idx=0, pages=(1, 1)):
    """Seed one Summary (and its owning Job) as a resummarize / category-change target."""
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=idx,
                title="old title",
                text="old text",
                verified=verified_title is not None,
                verified_title=verified_title,
                row_start=pages[0],
                row_end=pages[1],
                row_category=row_category or _VALID_CATEGORY,
            )
        )
        session.commit()


def _fake_summarize(**over):
    """A summarize_row stand-in returning a fresh draft; `over` adds or replaces output keys."""

    def fake(_pdf_path, _row, _model=None, prompt=None, standalone_studies=None):
        return {
            "summaryTitle": "New Title (Pages 1-1)",
            "summaryDate": "-",
            "summaryText": "new body",
            "manualCheck": "",
            "sourceText": "x",
            **over,
        }

    return fake


async def test_resummarize_drops_a_stale_verified_title(authed, monkeypatch):
    """WHEN a summary carrying a verified_title is re-drafted and the new output has none, THE SYSTEM
    SHALL return the new raw title.

    effective_title() prefers verified_title over title, and resummarize reset verified/verified_text/
    verify_issues but not verified_title - so a re-draft showed the NEW body under the OLD verified
    header. It is the only one of the fifteen fields _build_summary sets that resummarize missed.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    _seed_summary(doc_id, verified_title="STALE verified title")

    import app.api.documents as documents_module

    monkeypatch.setattr(documents_module, "summarize_row", _fake_summarize())
    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 200
    assert resp.json()["summaryTitle"].startswith("New Title")
    with get_sessionmaker()() as session:
        assert (
            session.scalar(select(Summary.verified_title).where(Summary.document_id == doc_id))
            is None
        )


# The five provenance columns `_build_summary` sets and resummarize did not. The docstring above
# claims verified_title was "the only one of the fifteen fields _build_summary sets that resummarize
# missed" - that claim was itself wrong, and `model` is the one that costs content rather than
# attribution.
_FALLBACK_MODEL = "gemini-3.5-flash"
_CONFIGURED_MODEL = "gemini-2.5-pro"


async def test_a_re_draft_that_can_read_nothing_stays_retryable(authed, monkeypatch):
    """WHEN a re-draft comes back as a notice-only row, THE SYSTEM SHALL leave `model` NULL.

    `_unreadable_output` returns `model=None` deliberately - it is what distinguishes a notice-only
    row from one summarized off its readable pages - and `_is_retryable_notice` requires
    `summary.model is None` before it will re-attempt the row. Leaving the PREVIOUS draft's model in
    place produced the one combination the retry logic cannot recognise, so a row that OCR'd cleanly
    first time and hit a transient extraction failure on re-draft became permanently un-retryable:
    the next Summarize reuses it and the pages are never re-read.
    """
    from app.worker.tasks import _is_retryable_notice

    client, _ = authed
    doc_id = await _upload(client, pages=1)
    _seed_summary(doc_id)
    with get_sessionmaker()() as session:  # the first draft was answered by a real model
        summary = session.scalar(select(Summary).where(Summary.document_id == doc_id))
        summary.model = _CONFIGURED_MODEL
        session.commit()

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "summarize_row",
        _fake_summarize(model=None, unreadablePages=[1], sourceText=None),
    )
    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 200
    with get_sessionmaker()() as session:
        summary = session.scalar(select(Summary).where(Summary.document_id == doc_id))
        assert summary.unreadable is True
        assert summary.model is None, (
            "a notice-only re-draft must clear `model`, or the row can never be retried"
        )
        assert _is_retryable_notice(summary), "the next Summarize would skip this row forever"


async def test_a_re_draft_answered_by_the_fallback_model_is_flagged_and_attributed(
    authed, monkeypatch
):
    """WHEN the body was answered by the fallback after the configured model refused, THE SYSTEM
    SHALL flag the row and record which model actually answered.

    Both are how the downgrade surfaces at all: the worker path does exactly this, and the measured
    gap between the two models on a long row is 6 of 18 required points versus 16.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    _seed_summary(doc_id)

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "summarize_row",
        _fake_summarize(model=_FALLBACK_MODEL, bodyFallbackFrom=_CONFIGURED_MODEL),
    )
    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 200
    with get_sessionmaker()() as session:
        summary = session.scalar(select(Summary).where(Summary.document_id == doc_id))
        assert summary.manual_check is True, "a fallback-answered re-draft must be flagged"
        assert summary.model == _FALLBACK_MODEL, "the model that ANSWERED must be recorded"


async def test_a_re_draft_rewrites_every_provenance_column(authed, monkeypatch):
    """None of the five may survive from the previous draft - they would describe a body that no
    longer exists."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    _seed_summary(doc_id)
    with get_sessionmaker()() as session:
        summary = session.scalar(select(Summary).where(Summary.document_id == doc_id))
        summary.model = "stale-body"
        summary.title_model = "stale-title"
        summary.audit_model = "stale-audit"
        summary.prompt_fingerprint = "stalefp1"
        summary.audit_fingerprint = "stalefp2"
        session.commit()

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "summarize_row",
        _fake_summarize(
            model="fresh-body",
            titleModel="fresh-title",
            auditModel="fresh-audit",
            promptFingerprint="freshfp1",
            auditFingerprint="freshfp2",
        ),
    )
    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 200
    with get_sessionmaker()() as session:
        summary = session.scalar(select(Summary).where(Summary.document_id == doc_id))
        assert summary.model == "fresh-body"
        assert summary.title_model == "fresh-title"
        assert summary.audit_model == "fresh-audit"
        assert summary.prompt_fingerprint == "freshfp1"
        assert summary.audit_fingerprint == "freshfp2"


async def test_resummarize_keeps_a_fresh_verified_title(authed, monkeypatch):
    """WHEN a re-draft's output carries a verifiedTitle, THE SYSTEM SHALL store and return it - the
    same assignment must not throw the corrected header away."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    _seed_summary(doc_id, verified_title="STALE verified title")

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module, "summarize_row", _fake_summarize(verifiedTitle="Corrected Title")
    )
    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 200
    assert resp.json()["summaryTitle"] == "Corrected Title"


async def test_put_summary_category_writes_through_to_the_row(authed):
    """WHEN a valid category is PUT, THE SYSTEM SHALL set ReviewRow.category, leave the summary's
    generating snapshot alone, and audit the change with both ids.

    The snapshot must NOT move: the gap between it and the row IS the staleness signal the badge
    reads, so updating both would erase the very thing that says "re-draft me".
    """
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))

    resp = await client.put(
        f"/api/documents/{doc_id}/summaries/0", json={"category": _OTHER_CATEGORY}
    )

    assert resp.status_code == 200, resp.text
    with get_sessionmaker()() as session:
        assert (
            session.scalar(select(ReviewRow.category).where(ReviewRow.document_id == doc_id))
            == _OTHER_CATEGORY
        )
        assert (
            session.scalar(select(Summary.row_category).where(Summary.document_id == doc_id))
            == _VALID_CATEGORY
        )  # snapshot untouched
        entry = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "summary.category", AuditLog.document_id == doc_id
            )
        )
        assert entry is not None
        assert _VALID_CATEGORY in entry.detail
        assert _OTHER_CATEGORY in entry.detail


async def test_a_row_save_records_the_boundary_work(authed):
    """WHEN a reviewer saves a changed row set, THE SYSTEM SHALL record rows before and after and
    the boundaries removed and added.

    Counted on boundary SETS rather than by pairing rows, because a merge renumbers every row after
    it - pairing by index would report the whole tail as changed.
    """
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None), (5, 6, None)])

    merged = [
        {"start": 1, "end": 4, "category": _VALID_CATEGORY},
        {"start": 5, "end": 6, "category": _VALID_CATEGORY},
    ]
    resp = await client.put(f"/api/documents/{doc_id}/rows", json={"rows": merged})

    assert resp.status_code == 200, resp.text
    with get_sessionmaker()() as session:
        entry = session.scalar(
            select(AuditLog).where(AuditLog.action == "rows.edit", AuditLog.document_id == doc_id)
        )
        assert entry is not None
        assert entry.detail == "rows 3->2 (merges 1, splits 0, pages 6->6)"


async def test_a_row_save_that_changes_nothing_is_still_recorded(authed):
    """WHEN a reviewer saves a row set identical to the stored one, THE SYSTEM SHALL still record
    the event with zero counts.

    "Opened it and confirmed it" is a different fact from "nobody has looked at it", and the rows
    carry no timestamp of their own - _store_rows recreates them - so only the event separates the
    two.
    """
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None)])

    same = [
        {"start": 1, "end": 2, "category": _VALID_CATEGORY},
        {"start": 3, "end": 4, "category": _VALID_CATEGORY},
    ]
    resp = await client.put(f"/api/documents/{doc_id}/rows", json={"rows": same})

    assert resp.status_code == 200, resp.text
    with get_sessionmaker()() as session:
        entry = session.scalar(
            select(AuditLog).where(AuditLog.action == "rows.edit", AuditLog.document_id == doc_id)
        )
        assert entry is not None
        assert entry.detail == "rows 2->2 (merges 0, splits 0, pages 4->4)"


async def test_a_summary_edit_is_recorded_and_stamps_the_row(authed):
    """WHEN a reviewer edits a summary field, THE SYSTEM SHALL record which fields changed and set
    updated_at."""
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))  # text is "old text", 8 characters

    resp = await client.put(
        f"/api/documents/{doc_id}/summaries/0", json={"summaryText": "a corrected body"}
    )

    assert resp.status_code == 200, resp.text
    with get_sessionmaker()() as session:
        entry = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "summary.edit", AuditLog.document_id == doc_id
            )
        )
        assert entry is not None
        assert "edited_text" in entry.detail
        assert "body chars +8" in entry.detail  # 16 - 8
        assert session.scalar(select(Summary.updated_at).where(Summary.document_id == doc_id))


async def test_no_edit_audit_detail_carries_document_text(authed):
    """THE SYSTEM SHALL NOT write a title, body, date or filename into audit_log.detail.

    The column is read by humans and is not covered by the upload-and-delete lifecycle, so anything
    landing in it is PHI that persists indefinitely. A character COUNT is a length, not content,
    which is why the summary event carries a delta rather than the text.
    """
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])  # seeds title "Doc 0", date "01/01/2026"
    _seed_summary(doc_id, pages=(1, 2))

    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "title": "Doc 0"}]},
    )
    await client.put(
        f"/api/documents/{doc_id}/summaries/0",
        json={"summaryTitle": "a patient name", "summaryText": "a clinical finding"},
    )

    with get_sessionmaker()() as session:
        details = session.scalars(
            select(AuditLog.detail).where(
                AuditLog.document_id == doc_id,
                AuditLog.action.in_(("rows.edit", "summary.edit")),
            )
        ).all()
        assert details, "expected both edit events"
        for detail in details:
            for leak in ("Doc 0", "01/01/2026", "a patient name", "a clinical finding", "scan.pdf"):
                assert leak not in detail, f"{leak!r} reached audit_log.detail"


async def test_audit_detail_defaults_to_null_for_existing_callers(authed):
    """WHEN audit() is called without detail, THE SYSTEM SHALL write NULL there.

    The parameter is keyword-only precisely so the fourteen positional callers cannot be broken by
    adding it; upload is one of them.
    """
    from app.models import AuditLog

    client, _ = authed
    await _upload(client, pages=1)

    with get_sessionmaker()() as session:
        entry = session.scalar(select(AuditLog).where(AuditLog.action == "upload"))
        assert entry is not None
        assert entry.detail is None


async def test_put_summary_rejects_an_unknown_category(authed):
    """IF the category is not an active catalog id, THEN THE SYSTEM SHALL return 400 and change
    nothing - an unknown id would resolve to no prompt and the next re-draft would fail opaquely."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))

    resp = await client.put(
        f"/api/documents/{doc_id}/summaries/0", json={"category": "not-a-category"}
    )

    assert resp.status_code == 400
    with get_sessionmaker()() as session:
        assert (
            session.scalar(select(ReviewRow.category).where(ReviewRow.document_id == doc_id))
            == _VALID_CATEGORY
        )


async def test_put_summary_category_refuses_while_a_job_runs(authed):
    """IF any job is active, THEN THE SYSTEM SHALL return 409 for a category write.

    Stricter than this endpoint's existing summarize-only guard, and deliberately so: a category write
    lands on a ReviewRow, and a finishing SEGMENT job replaces the whole row set via _store_rows, so
    the edit would be silently overwritten.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))
    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind="segment",
                state="running",
                model="m",
                prompt_version="1",
            )
        )
        session.commit()

    resp = await client.put(
        f"/api/documents/{doc_id}/summaries/0", json={"category": _OTHER_CATEGORY}
    )

    assert resp.status_code == 409
    with get_sessionmaker()() as session:
        assert (
            session.scalar(select(ReviewRow.category).where(ReviewRow.document_id == doc_id))
            == _VALID_CATEGORY
        )


async def test_put_summary_category_refuses_when_no_row_matches(authed):
    """IF no ReviewRow matches the summary's stored page range, THEN THE SYSTEM SHALL return 409.

    Writing only the snapshot would leave Review & correct and Summaries permanently disagreeing,
    which is worse than an error the reviewer can act on by re-segmenting.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_rows(doc_id, [(1, 1, None)])  # the summary below covers 2-3, so nothing matches
    _seed_summary(doc_id, pages=(2, 3))

    resp = await client.put(
        f"/api/documents/{doc_id}/summaries/0", json={"category": _OTHER_CATEGORY}
    )

    assert resp.status_code == 409
    assert "boundar" in resp.json()["detail"].lower()


async def test_get_summaries_reports_the_rows_live_category(authed):
    """WHEN a row's category changed after generation, THE SYSTEM SHALL return the CURRENT value as
    rowCategoryLive while row.category still holds the generating snapshot."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))

    before = (await client.get(f"/api/documents/{doc_id}/summaries")).json()
    assert before[0]["rowCategoryLive"] == _VALID_CATEGORY  # in step -> no badge
    assert before[0]["row"]["category"] == _VALID_CATEGORY

    await client.put(f"/api/documents/{doc_id}/summaries/0", json={"category": _OTHER_CATEGORY})
    after = (await client.get(f"/api/documents/{doc_id}/summaries")).json()

    assert after[0]["rowCategoryLive"] == _OTHER_CATEGORY  # diverged -> badge
    assert after[0]["row"]["category"] == _VALID_CATEGORY


async def test_every_summary_response_carries_the_live_category(authed, monkeypatch):
    """WHEN any route returns a summary, THE SYSTEM SHALL include rowCategoryLive.

    The client patches its cache with whatever a mutation returns, replacing the item wholesale. A
    single route answering with the bare listing() therefore DELETES this field from the cache - which
    is how the badge failed to appear after a successful category save, with the write itself correct
    in the database. Three routes return a summary; all three must agree on the shape.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))

    import app.api.documents as documents_module

    monkeypatch.setattr(documents_module, "summarize_row", _fake_summarize())

    listing = (await client.get(f"/api/documents/{doc_id}/summaries")).json()[0]
    put = (
        await client.put(f"/api/documents/{doc_id}/summaries/0", json={"category": _OTHER_CATEGORY})
    ).json()
    redraft = (await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")).json()

    for name, body in (("get", listing), ("put", put), ("resummarize", redraft)):
        assert "rowCategoryLive" in body, f"{name} dropped rowCategoryLive"
        # Same invariant, same reason: the client replaces the cached item wholesale, so a route
        # answering with the bare listing() would delete the stranded-summary badge from the cache
        # after a save - the exact failure this test was written for, on the newer field.
        assert "rowMissing" in body, f"{name} dropped rowMissing"
        assert "rowMethodLive" in body, f"{name} dropped rowMethodLive"
    # The PUT must report the category it just wrote, not the pre-change value it was holding.
    assert put["rowCategoryLive"] == _OTHER_CATEGORY
    # A re-draft re-snapshots row_category from the row, so the two agree again -> badge clears.
    assert redraft["rowCategoryLive"] == redraft["row"]["category"] == _OTHER_CATEGORY


async def test_redraft_after_a_category_change_uses_the_new_categorys_prompt(authed, monkeypatch):
    """WHEN a summary is re-drafted after its category changed, THE SYSTEM SHALL resolve the prompt for
    the NEW category and re-snapshot row_category, so the badge clears.

    This is the whole feature, and the other tests do not cover it: row_category could be updated
    correctly while the prompt lookup still used the old id, and every assertion would still pass. So
    capture the prompt actually handed to summarize_row and prove it is the new category's.
    """
    from app.db import get_sessionmaker as _sm
    from app.services import catalog

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))

    with _sm()() as session:
        old_prompt = catalog.get_prompt(session, "summary", _VALID_CATEGORY)
        new_prompt = catalog.get_prompt(session, "summary", _OTHER_CATEGORY)
    assert old_prompt != new_prompt, (
        "fixture categories must have distinct prompts for this to prove anything"
    )

    seen = {}

    def fake(_pdf_path, row, _model=None, prompt=None, standalone_studies=None):
        seen["prompt"] = prompt
        seen["row_category"] = row["category"]
        return _fake_summarize()(_pdf_path, row, _model, prompt, standalone_studies)

    import app.api.documents as documents_module

    monkeypatch.setattr(documents_module, "summarize_row", fake)

    await client.put(f"/api/documents/{doc_id}/summaries/0", json={"category": _OTHER_CATEGORY})
    redraft = (await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")).json()

    assert seen["row_category"] == _OTHER_CATEGORY  # the engine was handed the NEW category
    assert seen["prompt"] == new_prompt  # ...and the NEW category's prompt, not the old one
    # Snapshot caught up with the row -> the two agree -> the frontend badge condition goes false.
    assert redraft["row"]["category"] == redraft["rowCategoryLive"] == _OTHER_CATEGORY


async def test_get_summaries_reports_null_when_no_row_matches(authed):
    """WHEN no ReviewRow matches a summary's page range, THE SYSTEM SHALL return rowCategoryLive as
    null - there is no live category to compare against, so the UI must not claim a mismatch."""
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_rows(doc_id, [(1, 1, None)])
    _seed_summary(doc_id, pages=(2, 3))

    body = (await client.get(f"/api/documents/{doc_id}/summaries")).json()

    assert body[0]["rowCategoryLive"] is None


async def test_cancel_flags_a_running_job(authed):
    """WHEN cancel is posted for a running job, THE SYSTEM SHALL set cancel_requested, publish the
    Redis signal the retry backoff reads, and return the job."""
    from app.models import AuditLog
    from app.worker import cancel as cancel_mod

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        job = Job(
            document_id=doc_id, kind="segment", state="running", model="m", prompt_version="1"
        )
        session.add(job)
        session.commit()
        job_id = job.id

    try:
        resp = await client.post(f"/api/documents/{doc_id}/jobs/{job_id}/cancel")
        assert resp.status_code == 200, resp.text
        assert resp.json()["kind"] == "segment"
        assert cancel_mod.is_cancel_requested(job_id) is True
        with get_sessionmaker()() as session:
            assert session.get(Job, job_id).cancel_requested is True
            entry = session.scalar(select(AuditLog).where(AuditLog.action == "job.cancel"))
            assert entry is not None
            assert "force False" in entry.detail
    finally:
        cancel_mod.clear_cancel(job_id)


async def test_cancel_of_another_documents_job_is_404(authed):
    """IF the job belongs to a different document, THEN THE SYSTEM SHALL return 404 - the job id is
    guessable, so it must be scoped to the document the ownership guard already checked."""
    client, _ = authed
    mine = await _upload(client, pages=1)
    other = await _upload(client, pages=1)
    with get_sessionmaker()() as session:
        job = Job(document_id=other, kind="segment", state="running", model="m", prompt_version="1")
        session.add(job)
        session.commit()
        job_id = job.id

    assert (await client.post(f"/api/documents/{mine}/jobs/{job_id}/cancel")).status_code == 404


async def test_cancel_of_a_finished_job_is_a_no_op_not_an_error(authed):
    """IF the job is already terminal, THEN THE SYSTEM SHALL return 200 and change nothing.

    A job can finish between the reviewer's click and the request landing. That race is normal, and
    answering it with a 409 would show an alarming message for a stop that merely arrived late.
    """
    from app.worker import cancel as cancel_mod

    client, _ = authed
    doc_id = await _upload(client, pages=1)
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="segment", state="done", model="m", prompt_version="1")
        session.add(job)
        session.commit()
        job_id = job.id

    resp = await client.post(f"/api/documents/{doc_id}/jobs/{job_id}/cancel")

    assert resp.status_code == 200
    with get_sessionmaker()() as session:
        assert session.get(Job, job_id).cancel_requested is False  # untouched
    assert cancel_mod.is_cancel_requested(job_id) is False  # no signal published either


async def _running_segment(client) -> tuple[str, int]:
    """A record mid-Identify: its job `running`, the record `segmenting`."""
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        job = Job(
            document_id=doc_id,
            kind="segment",
            state="running",
            stage="reading",
            model="m",
            prompt_version="1",
        )
        session.add(job)
        session.get(Document, doc_id).status = "segmenting"
        session.commit()
        return doc_id, job.id


@pytest.mark.parametrize("rq_left", ["nothing", "a failed job"])
async def test_stop_ends_a_job_no_worker_runs_any_more(authed, rq_left):
    """DEMONSTRATES the reported freeze (2026-11-13): "stuck at identifying documents 195/399 ...
    I cannot stop nor delete it". The system had killed the work-horse, so nothing was left to read
    the stop flag, and the active job also made Delete answer 409. RQ then holds the job as failed
    (or, later, nothing at all); Stop now finalizes such a job at once, and the record can be
    deleted or run again."""
    from rq.job import JobStatus

    from app.services.jobs import STATUS_ON_CANCEL
    from app.worker import cancel as cancel_mod
    from app.worker.queues import queue_for

    client, _ = authed
    doc_id, job_id = await _running_segment(client)
    queue = queue_for("segment")
    if rq_left == "a failed job":
        rq_job = queue.enqueue("app.worker.tasks.segment_document", job_id, job_id=str(job_id))
        rq_job.set_status(JobStatus.FAILED)
    try:
        resp = await client.post(f"/api/documents/{doc_id}/jobs/{job_id}/cancel")
        assert resp.status_code == 200, resp.text
        assert resp.json()["state"] == "cancelled"
        with get_sessionmaker()() as session:
            assert session.get(Job, job_id).state == "cancelled"
            assert session.get(Document, doc_id).status == STATUS_ON_CANCEL["segment"]
        assert (await client.delete(f"/api/documents/{doc_id}")).status_code == 200
    finally:
        queue.empty()
        cancel_mod.clear_cancel(job_id)


async def test_stop_leaves_a_job_its_worker_still_runs(authed):
    """GUARD: a job RQ still holds as waiting or running is only flagged - its worker reads the
    flag and stops cleanly. Finalizing it here would run the job on after it was reported over."""
    from app.worker import cancel as cancel_mod
    from app.worker.queues import queue_for

    client, _ = authed
    doc_id, job_id = await _running_segment(client)
    queue = queue_for("segment")
    queue.enqueue("app.worker.tasks.segment_document", job_id, job_id=str(job_id))
    try:
        resp = await client.post(f"/api/documents/{doc_id}/jobs/{job_id}/cancel")
        assert resp.status_code == 200
        with get_sessionmaker()() as session:
            job = session.get(Job, job_id)
            assert job.state == "running"
            assert job.cancel_requested is True
    finally:
        queue.empty()
        cancel_mod.clear_cancel(job_id)


async def test_force_cancel_still_succeeds_when_the_work_horse_is_gone(authed, monkeypatch):
    """WHEN force is posted and the stop command cannot be delivered, THE SYSTEM SHALL still return
    200 - the DB row and the cooperative flag are already set, and orphan recovery reaps the rest."""
    import app.api.documents as documents_module
    from app.models import AuditLog
    from app.worker import cancel as cancel_mod

    client, _ = authed
    doc_id = await _upload(client, pages=1)
    with get_sessionmaker()() as session:
        job = Job(
            document_id=doc_id, kind="summarize", state="running", model="m", prompt_version="1"
        )
        session.add(job)
        session.commit()
        job_id = job.id

    def boom(*_a, **_k):
        raise RuntimeError("no such work-horse")

    monkeypatch.setattr(documents_module, "send_stop_job_command", boom)
    try:
        resp = await client.post(
            f"/api/documents/{doc_id}/jobs/{job_id}/cancel", json={"force": True}
        )
        assert resp.status_code == 200
        with get_sessionmaker()() as session:
            entry = session.scalar(
                select(AuditLog).where(
                    AuditLog.action == "job.cancel", AuditLog.document_id == doc_id
                )
            )
            assert "force True" in entry.detail
    finally:
        cancel_mod.clear_cancel(job_id)


async def test_dedup_start_fresh_clears_the_stored_ocr(authed):
    """WHEN dedup is started with fresh, THE SYSTEM SHALL clear each row's source_text so the run
    re-OCRs. Reusing that text is exactly what makes a Continue nearly free, so Start over has to
    discard it or the two buttons would do the same thing."""
    from tests.conftest import lanes

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 1, None), (2, 2, None)])
    with get_sessionmaker()() as session:
        for row in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all():
            row.source_text = "previous extraction"
        session.commit()
    lanes("segment")  # the dedup enqueue lands on the segment lane; keep the fixture consistent

    resp = await client.post(f"/api/documents/{doc_id}/dedup/start", json={"fresh": True})

    assert resp.status_code == 200
    with get_sessionmaker()() as session:
        texts = [
            r.source_text
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        ]
    assert texts == [None, None]


async def test_dedup_start_without_fresh_keeps_the_stored_ocr(authed):
    """WHEN dedup is started without fresh, THE SYSTEM SHALL keep source_text - the default is a
    continue."""
    from tests.conftest import lanes

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 1, None)])
    with get_sessionmaker()() as session:
        row = session.scalar(select(ReviewRow).where(ReviewRow.document_id == doc_id))
        row.source_text = "previous extraction"
        session.commit()
    lanes("segment")

    resp = await client.post(f"/api/documents/{doc_id}/dedup/start")

    assert resp.status_code == 200
    with get_sessionmaker()() as session:
        assert (
            session.scalar(select(ReviewRow.source_text).where(ReviewRow.document_id == doc_id))
            == "previous extraction"
        )


async def test_segment_start_enqueues_then_conflicts(authed):
    """P4b: segment/start enqueues a job; a second start while it's active returns 409."""
    from tests.conftest import lanes

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    queue = lanes("segment")
    queue.empty()
    try:
        first = await client.post(f"/api/documents/{doc_id}/segment/start")
        assert first.status_code == 200
        assert first.json() == {"ok": True}
        assert queue.count == 1

        # The DB one-active-job index rejects a second enqueue while the first is queued.
        second = await client.post(f"/api/documents/{doc_id}/segment/start")
        assert second.status_code == 409
    finally:
        queue.empty()


async def test_summarize_start_requires_included_rows(authed):
    """P4b: with nothing marked for summarization, summarize/start is a 400 (not an empty job)."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    resp = await client.post(f"/api/documents/{doc_id}/summarize/start", json={})
    assert resp.status_code == 400


async def test_summarize_start_enqueues_with_rows(authed):
    """P4b: passing rows flushes them, then summarize/start enqueues on the summarize queue."""
    from tests.conftest import lanes

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    queue = lanes("summarize")
    queue.empty()
    # skip_duplicate_check because these rows are CREATED by this very call, so no earlier
    # duplicate check could cover them and the #125 gate would refuse. The gate's own behaviour
    # is covered by the four tests above; this one is about the row flush.
    try:
        resp = await client.post(
            f"/api/documents/{doc_id}/summarize/start",
            json={
                "rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}],
                "skip_duplicate_check": True,
            },
        )
        assert resp.status_code == 200
        assert queue.count == 1
        assert queue.jobs[0].func_name.endswith("summarize_document")
    finally:
        queue.empty()


async def test_summarize_start_fresh_clears_existing_summaries(authed):
    """Item 7: fresh=true wipes prior summaries before enqueue so the run regenerates every row;
    without it the summaries are left for the resumable worker to reuse."""
    from app.db import get_sessionmaker
    from app.models import Job, Summary
    from tests.conftest import lanes

    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        prior = Job(
            document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1"
        )
        session.add(prior)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=prior.id,
                idx=0,
                title="stale",
                date="-",
                text="old",
                row_start=1,
                row_end=1,
                row_category=_VALID_CATEGORY,
            )
        )
        session.commit()

    queue = lanes("summarize")
    queue.empty()
    try:
        resp = await client.post(
            f"/api/documents/{doc_id}/summarize/start",
            json={
                "rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}],
                "fresh": True,
                # See the note above: these rows are created by this call, so the #125 duplicate
                # gate has nothing that could cover them. This test is about `fresh`.
                "skip_duplicate_check": True,
            },
        )
        assert resp.status_code == 200
    finally:
        queue.empty()

    with get_sessionmaker()() as session:
        remaining = session.scalars(select(Summary).where(Summary.document_id == doc_id)).all()
        assert remaining == []  # fresh cleared the stale summary


def test_merge_pdfs_computes_page_ranges():
    """P6: merge concatenates in order, tiles the page ranges, and skips unreadable files."""
    import io

    from pypdf import PdfReader

    from app.services.aggregate import merge_pdfs

    merged, records = merge_pdfs(
        [("a.pdf", _pdf_bytes(2)), ("b.pdf", _pdf_bytes(3)), ("bad.pdf", b"not a pdf")]
    )
    assert records == [
        {"filename": "a.pdf", "start": 1, "end": 2, "pages": 2},
        {"filename": "b.pdf", "start": 3, "end": 5, "pages": 3},
    ]
    assert len(PdfReader(io.BytesIO(merged)).pages) == 5


async def test_extract_header_mocked(authed, monkeypatch):
    """P6: extract-header returns the Vertex-extracted header fields (Vertex mocked).

    The date of birth comes back EMPTY here, where it used to come back "-": the record prints no
    date of birth, so there is nothing for "-" to be, and the box a reviewer reads as the patient's
    date of birth is better empty than holding a dash. The live box stores "Not Found" in it.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "Synthetic",
            "last_name": "Patient",
            "dob": "-",
            "lawfirm": "Example Law",
        },
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200
    assert resp.json() == {
        "patient_first_name": "Synthetic",
        "patient_last_name": "Patient",
        "patient_dob": "",
        "law_firm": "Example Law",
    }


def _header_call(monkeypatch, dob: str) -> None:
    """Answer the header call with ``dob`` and nothing else that matters."""
    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "Synthetic",
            "last_name": "Patient",
            "dob": dob,
            "lawfirm": "",
        },
    )


async def test_the_date_of_birth_the_record_prints_beats_the_call(authed, monkeypatch):
    """The header call is shown the first 15 pages; this record prints its date of birth on page
    20, where 123 of the 150 records a reviewer corrected by hand print theirs."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).page_count = 20
        session.add(PageText(document_id=doc_id, page=20, text="DOB: 01/02/1980", char_count=15))
        session.commit()

    _header_call(monkeypatch, "05/06/1990")
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200
    assert resp.json()["patient_dob"] == "01/02/1980"
    got = await client.get(f"/api/documents/{doc_id}")
    assert got.json()["patient_dob"] == "01/02/1980"


async def test_a_date_of_birth_that_is_not_a_date_is_cleared_by_a_re_detect(authed, monkeypatch):
    """ "Not Found" is stored on the live box. A detect that finds nothing clears it - the one
    field where a stored value does not beat an empty answer, because it is the stored value that
    is the fault being reported."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).patient_dob = "Not Found"
        session.commit()

    _header_call(monkeypatch, "")
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200
    assert resp.json()["patient_dob"] == ""
    got = await client.get(f"/api/documents/{doc_id}")
    assert got.json()["patient_dob"] == ""


async def test_a_date_of_birth_a_reviewer_typed_survives_a_detect_that_finds_nothing(
    authed, monkeypatch
):
    """GUARD: clearing is for a value that is not a date. A real one a reviewer typed stays."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).patient_dob = "07/08/1975"
        session.commit()

    _header_call(monkeypatch, "")
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200
    assert resp.json()["patient_dob"] == "07/08/1975"


async def test_extract_header_persists_on_the_document(authed, monkeypatch):
    """Detect-once: a successful extract-header saves the fields onto the document, so a later GET
    reflects them without a separate PUT /header (Vertex mocked)."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "Synthetic",
            "last_name": "Patient",
            "dob": "01/02/1990",
            "lawfirm": "Example Law",
        },
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200

    got = (await client.get(f"/api/documents/{doc_id}")).json()
    assert got["patient_first_name"] == "Synthetic"
    assert got["patient_last_name"] == "Patient"
    assert got["patient_dob"] == "01/02/1990"
    assert got["law_firm"] == "Example Law"


async def test_extract_header_ocr_unavailable_does_not_persist(authed, monkeypatch):
    """A PipelineError leaves the stored header untouched (nothing half-saved)."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)

    import app.api.documents as documents_module

    def boom(pdf_path, pages):
        raise OcrUnavailableError("no tesseract")

    monkeypatch.setattr(documents_module, "extract_header", boom)
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 503

    got = (await client.get(f"/api/documents/{doc_id}")).json()
    assert got["patient_first_name"] == ""
    assert got["law_firm"] == ""


async def test_extract_header_ocr_unavailable_returns_503(authed, monkeypatch):
    client, _ = authed
    doc_id = await _upload(client, pages=1)

    import app.api.documents as documents_module

    def boom(pdf_path, pages):
        raise OcrUnavailableError("no tesseract")

    monkeypatch.setattr(documents_module, "extract_header", boom)
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 503


async def _put_header(client, doc_id, **fields):
    """Seed a stored header the way a reviewer does - through PUT /header, not the ORM."""
    body = {
        "patient_first_name": "",
        "patient_last_name": "",
        "patient_dob": "",
        "law_firm": "",
        "attorney_name": "",
        "doctor": "",
        "letter_type": "",
        "letter_date": "",
        "pages_received": "",
        **fields,
    }
    resp = await client.put(f"/api/documents/{doc_id}/header", json=body)
    assert resp.status_code == 200, resp.text


async def test_extract_header_does_not_erase_a_stored_header_when_it_finds_nothing(
    authed, monkeypatch
):
    """A detection that found NOTHING must not replace a header a reviewer typed.

    `extract_header` returns "" per field for "not found" - `_HEADER_SCHEMA` asks the model for ''
    when a field is absent, and `_BLANK` is that shape for the whole response when the OCR came back
    empty (a documented, deliberate return). The route used to persist all four unconditionally, so
    one click on a re-detect blanked four reviewer-facing fields that travel into the deliverable -
    and both callers then reported success.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _put_header(
        client,
        doc_id,
        patient_first_name="Typed",
        patient_last_name="ByHand",
        patient_dob="01/02/1990",
        law_firm="Example Law",
    )

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {"first_name": "", "last_name": "", "dob": "", "lawfirm": ""},
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200

    got = (await client.get(f"/api/documents/{doc_id}")).json()
    assert got["patient_first_name"] == "Typed"
    assert got["patient_last_name"] == "ByHand"
    assert got["patient_dob"] == "01/02/1990"
    assert got["law_firm"] == "Example Law"


async def test_extract_header_returns_the_merged_header_not_the_bare_extraction(
    authed, monkeypatch
):
    """The response is what is STORED, so the form does not show a field vanishing that survived.

    Both callers set their fields straight from this response - `header-bar` also calls `onSaved`
    with it and clears its dirty flag - so returning the raw extraction would blank the form while
    the database kept the value, and the next save would then write the blank back.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _put_header(client, doc_id, patient_dob="01/02/1990")

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {"first_name": "", "last_name": "", "dob": "", "lawfirm": ""},
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.json()["patient_dob"] == "01/02/1990"


async def test_extract_header_keeps_only_the_fields_it_could_not_find(authed, monkeypatch):
    """A PARTIAL answer is the likely case, not the exotic one, and it needs no OCR failure at all.

    Measured on the box 2026-09-10: 17 of 87 documents carry no `patient_dob` while only 1 lacks
    each of the other three, so the date of birth is the field extraction misses - and therefore the
    one a reviewer supplies. A re-detect run for the law firm must not take the DOB with it.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _put_header(
        client,
        doc_id,
        patient_first_name="Synthetic",
        patient_last_name="Patient",
        patient_dob="01/02/1990",
    )

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "Synthetic",
            "last_name": "Patient",
            "dob": "",
            "lawfirm": "Found This Time LLP",
        },
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200

    got = (await client.get(f"/api/documents/{doc_id}")).json()
    assert got["law_firm"] == "Found This Time LLP"
    assert got["patient_dob"] == "01/02/1990"


async def test_extract_header_still_corrects_a_stored_field_it_does_find(authed, monkeypatch):
    """GUARDS the new code rather than demonstrating the bug - it passes on origin/main too.

    The point of the guard is that "do not overwrite" is the WRONG reading of the fix: a value the
    extraction found still wins over a stored one, which is the re-detect `header-bar`'s comment
    describes ("the button re-detects (overwrites) rather than first-fills"). Only the absence of a
    detection loses.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _put_header(client, doc_id, patient_last_name="Misread", law_firm="Wrong Firm")

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "",
            "last_name": "Corrected",
            "dob": "",
            "lawfirm": "Right Firm LLP",
        },
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200

    got = (await client.get(f"/api/documents/{doc_id}")).json()
    assert got["patient_last_name"] == "Corrected"
    assert got["law_firm"] == "Right Firm LLP"


async def test_an_upload_queues_the_reading_of_its_pages(authed):
    """WHEN a record is uploaded, THE SYSTEM SHALL queue the reading of its pages at once (no model),
    so Identify no longer spends the rented model server's time reading them."""
    from rq import Queue

    from app.worker.queues import OCR_QUEUE, get_redis

    client, _ = authed
    queue = Queue(OCR_QUEUE, connection=get_redis())
    queue.empty()
    try:
        doc_id = await _upload(client, pages=3)
        assert queue.count == 1
        assert queue.jobs[0].func_name == "app.worker.tasks.ocr_uploaded_document"
        assert queue.jobs[0].args == (doc_id,)
    finally:
        queue.empty()


async def test_an_upload_still_succeeds_when_its_reading_cannot_be_queued(authed, monkeypatch):
    from rq import Queue

    def refuse(*_args, **_kwargs):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(Queue, "enqueue", refuse)
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 200


async def test_an_aggregate_upload_queues_the_reading_of_its_pages(authed):
    from rq import Queue

    from app.worker.queues import OCR_QUEUE, get_redis
    from tests.conftest import lanes

    client, _ = authed
    queue = Queue(OCR_QUEUE, connection=get_redis())
    queue.empty()
    classify = lanes("segment")
    classify.empty()
    try:
        resp = await client.post(
            "/api/documents/aggregate",
            files=[("pdfs", ("a.pdf", _pdf_bytes(2), "application/pdf"))],
        )
        assert resp.status_code == 201
        assert queue.count == 1
        assert queue.jobs[0].args == (resp.json()["id"],)
    finally:
        queue.empty()
        classify.empty()


async def test_aggregate_merges_creates_rows_and_enqueues_classify(authed):
    """P6: multi-file upload merges into one Document, seeds a row per record, enqueues classify."""
    from tests.conftest import lanes

    client, _ = authed
    queue = lanes("segment")  # classify routes to the segment queue
    queue.empty()
    try:
        resp = await client.post(
            "/api/documents/aggregate",
            files=[
                ("pdfs", ("a.pdf", _pdf_bytes(2), "application/pdf")),
                ("pdfs", ("b.pdf", _pdf_bytes(3), "application/pdf")),
            ],
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["page_count"] == 5
        assert len(body["records"]) == 2

        got = await client.get(f"/api/documents/{body['id']}")
        rows = got.json()["rows"]
        assert len(rows) == 2
        assert (rows[0]["start"], rows[0]["end"]) == (1, 2)
        assert (rows[1]["start"], rows[1]["end"]) == (3, 5)
        # General (100) seeds off-by-default (classify re-derives per row afterwards).
        assert rows[0]["include"] is False
        assert rows[1]["include"] is False

        assert queue.count == 1
        assert queue.jobs[0].func_name.endswith("classify_document")
    finally:
        queue.empty()


def _seed_rows(doc_id, specs):
    """Seed ReviewRows for a document. `specs` = list of (start, end, dupe_group)."""
    with get_sessionmaker()() as session:
        for idx, (start, end, group) in enumerate(specs):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=start,
                    end=end,
                    category=_VALID_CATEGORY,
                    title=f"Doc {idx}",
                    date=f"0{idx + 1}/01/2026",
                    injury_date="-",
                    flag="-",
                    include=True,
                    dupe_group=group,
                )
            )
        session.commit()


async def test_a_copy_declared_distinct_after_keep_one_returns_to_the_report(authed):
    """WHEN a reviewer keeps one copy and THEN declares another a distinct document, THE SYSTEM SHALL
    put that row back in the report.

    `keep_one` sets `include = is_primary and wanted`, so every non-primary copy is left unchecked -
    correct while they ARE copies. "Not a duplicate" then cleared the group and never touched
    `include`, and a row with no `dupe_group` is invisible to `_dupe_groups`. So the copy vanished from
    the Duplicates tab while staying excluded from the report: the cluster reads "Resolved", nothing on
    that surface mentions the row, and the only trace is an unchecked box on an unrelated-looking row
    in the editor.

    `test_duplicates_remove_member_leaves_the_rest_grouped` asserts the removed copy stays included,
    but its fixture seeds `include=True` and never runs keep_one first, so the ORDERING that breaks it
    was untested. Both buttons are live on the same card at once - "Not a duplicate" is gated only on
    the cluster not being dismissed and on `busy`, so it stays enabled on a card already showing
    "Resolved".
    """
    client, _ = authed
    doc_id = await _upload(client, pages=8)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, 1)])

    kept = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "keep_one", "primary_idx": 0},
    )
    assert kept.status_code == 200
    with get_sessionmaker()() as session:
        rows = {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
        assert rows[2].include is False, "premise: keep_one leaves the non-primary copies excluded"

    removed = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "remove_member", "idx": 2},
    )
    assert removed.status_code == 200

    with get_sessionmaker()() as session:
        rows = {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
    assert rows[2].dupe_group is None
    assert rows[2].include is True, (
        "a row declared a distinct document is invisible in the Duplicates tab, so leaving it "
        "excluded drops its pages from the report with nothing on screen to say so"
    )
    # The surviving pair is untouched: still one cluster, still resolved to the kept copy.
    assert rows[0].dupe_group == 1
    assert rows[1].dupe_group == 1
    assert rows[0].include is True
    assert rows[1].include is False


async def test_the_last_copy_of_a_collapsed_cluster_also_returns_to_the_report(authed):
    """Removing a member from a PAIR collapses the cluster, and the row left behind has its group
    cleared too - so it needs the same restoration. If it was the non-primary of an earlier keep_one
    it would otherwise be both groupless and excluded."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])

    await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "keep_one", "primary_idx": 0},
    )
    removed = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "remove_member", "idx": 0},
    )
    assert removed.status_code == 200

    with get_sessionmaker()() as session:
        rows = {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
    assert all(r.dupe_group is None for r in rows.values()), (
        "a cluster of one is not a duplicate set"
    )
    assert rows[1].include is True, (
        "the row left behind must not stay excluded once it has no cluster"
    )


async def test_duplicates_list_status_and_keep_one(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, None)])

    dup = await client.get(f"/api/documents/{doc_id}/duplicates")
    assert dup.status_code == 200
    clusters = dup.json()["clusters"]
    assert len(clusters) == 1
    assert clusters[0]["group"] == 1
    assert {r["idx"] for r in clusters[0]["rows"]} == {0, 1}

    status = await client.get(f"/api/documents/{doc_id}/status")
    assert status.json()["unreviewed_duplicate_groups"] == 1  # advisory count

    resolved = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "keep_one", "primary_idx": 0},
    )
    assert resolved.status_code == 200
    with get_sessionmaker()() as session:
        rows = {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
    assert rows[0].dupe_primary is True
    assert rows[0].include is True
    assert rows[1].include is False  # the other copy is excluded from summarization

    status2 = await client.get(f"/api/documents/{doc_id}/status")
    assert status2.json()["unreviewed_duplicate_groups"] == 0  # resolved -> no longer advised


def _set_include(doc_id, include):
    with get_sessionmaker()() as session:
        for row in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all():
            row.include = include
        session.commit()


async def test_editing_one_copys_pages_reopens_the_whole_dismissed_cluster(authed):
    """WHEN a dismissed cluster loses a copy to a boundary edit, the copies that remain SHALL drop the
    dismissal - otherwise the eroded cluster still looks intact and the next re-check silently
    re-dismisses a set the reviewer never judged (found live, 2026-07-28)."""
    client, _ = authed
    doc_id = await _upload(client, pages=9)
    rows = [
        {"start": 1, "end": 3, "category": _VALID_CATEGORY},
        {"start": 4, "end": 6, "category": _VALID_CATEGORY},
        {"start": 7, "end": 9, "category": _VALID_CATEGORY},
    ]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    with get_sessionmaker()() as session:
        for row in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all():
            row.source_text = "same scanned text"
            row.dupe_group = 1
            row.dupe_dismissed = True
            row.dupe_similarity = 1.0
        session.commit()

    # Shrink the third copy: same cluster, different membership.
    shrunk = [*rows[:2], {"start": 7, "end": 8, "category": _VALID_CATEGORY}]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": shrunk})
    ).status_code == 200

    with get_sessionmaker()() as session:
        by_range = {
            (r.start, r.end): r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
    assert by_range[(1, 3)].dupe_dismissed is False  # surviving copies reopened
    assert by_range[(4, 6)].dupe_dismissed is False
    assert by_range[(7, 8)].dupe_group is None  # the edited row starts fresh
    # The grouping itself is kept so the tab still shows the cluster until the re-check runs.
    assert by_range[(1, 3)].dupe_group == 1
    assert by_range[(1, 3)].dupe_similarity == 1.0  # the score survives an unrelated metadata edit


async def test_keep_one_does_not_opt_an_excluded_cluster_into_the_report(authed):
    """WHEN every copy in a cluster is excluded and the reviewer keeps one, all copies stay excluded.
    Three copies of a routing slip are category 100 (unchecked by default); turning the kept one on
    would summarize paperwork nobody asked for."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, None)])
    _set_include(doc_id, False)

    resolved = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "keep_one", "primary_idx": 0},
    )
    assert resolved.status_code == 200
    with get_sessionmaker()() as session:
        rows = {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
    assert rows[0].dupe_primary is True  # the kept copy is still recorded
    # but nothing was opted in
    assert rows[0].include is False
    assert rows[1].include is False
    # Resolving still clears the cluster from the advisory count.
    status = await client.get(f"/api/documents/{doc_id}/status")
    assert status.json()["unreviewed_duplicate_groups"] == 0


async def test_duplicates_report_the_cluster_similarity(authed):
    """The API returns the stored score per cluster (null before a re-run has computed one)."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, None)])

    before = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["clusters"]
    assert before[0]["similarity"] is None

    with get_sessionmaker()() as session:
        for row in session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id, ReviewRow.dupe_group == 1)
        ).all():
            row.dupe_similarity = 0.97
        session.commit()

    after = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["clusters"]
    assert after[0]["similarity"] == 0.97


async def test_duplicates_dismiss_and_error_paths(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, 2), (3, 4, 2)])

    dismissed = await client.post(
        f"/api/documents/{doc_id}/duplicates/2/resolve", json={"action": "dismiss"}
    )
    assert dismissed.status_code == 200
    with get_sessionmaker()() as session:
        rows = session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
    assert all(r.dupe_dismissed for r in rows)

    missing = await client.post(
        f"/api/documents/{doc_id}/duplicates/999/resolve", json={"action": "dismiss"}
    )
    assert missing.status_code == 404
    bad = await client.post(
        f"/api/documents/{doc_id}/duplicates/2/resolve", json={"action": "nope"}
    )
    assert bad.status_code == 400

    started = await client.post(f"/api/documents/{doc_id}/dedup/start")
    assert started.status_code == 200
    assert started.json()["ok"] is True


async def test_duplicates_keep_one_bad_primary_is_400(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 1, 6), (2, 2, 6)])
    bad = await client.post(
        f"/api/documents/{doc_id}/duplicates/6/resolve",
        json={"action": "keep_one", "primary_idx": 999},  # not a member of the cluster
    )
    assert bad.status_code == 400


async def test_duplicates_paths_while_a_job_is_active(authed):
    """A queued job makes the document active: GET /duplicates still surfaces the dedup job's
    progress, but resolve and dedup/start are blocked (409)."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 1, 5), (2, 2, 5)])
    with get_sessionmaker()() as session:
        session.add(
            Job(document_id=doc_id, kind="dedup", state="queued", model="m", prompt_version="1")
        )
        session.commit()

    dup = await client.get(f"/api/documents/{doc_id}/duplicates")
    assert dup.status_code == 200
    assert dup.json()["job"] is not None  # progress surfaced

    resolved = await client.post(
        f"/api/documents/{doc_id}/duplicates/5/resolve", json={"action": "dismiss"}
    )
    assert resolved.status_code == 409  # blocked while a job runs

    started = await client.post(f"/api/documents/{doc_id}/dedup/start")
    assert started.status_code == 409  # one-active-job conflict


def _finish_dedup(doc_id):
    """A completed dedup job, so the derived `unreadable` count is reported."""
    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind="dedup",
                state="done",
                stage="deduping",
                model="m",
                prompt_version="1",
            )
        )
        session.commit()


async def test_remove_member_drops_one_copy_and_keeps_the_rest_clustered(authed):
    """WHEN a reviewer removes one copy from a 3-member cluster, THE SYSTEM SHALL clear only that
    row's group and leave the other two clustered - the mixed-cluster case a whole-group dismiss
    cannot express."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, 1)])

    removed = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "remove_member", "idx": 2},
    )
    assert removed.status_code == 200

    with get_sessionmaker()() as session:
        rows = {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }
    assert rows[2].dupe_group is None
    assert rows[0].dupe_group == 1
    assert rows[1].dupe_group == 1
    # The removed copy stays in the report: it is a distinct document, not an excluded duplicate.
    assert rows[2].include is True

    clusters = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["clusters"]
    assert {r["idx"] for r in clusters[0]["rows"]} == {0, 1}


async def test_remove_member_clears_the_group_when_one_copy_would_remain(authed):
    """A cluster of one is not a duplicate set, so removing the second-to-last member SHALL clear the
    group outright rather than leave a row pointing at a group no surface will render."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])

    assert (
        await client.post(
            f"/api/documents/{doc_id}/duplicates/1/resolve",
            json={"action": "remove_member", "idx": 1},
        )
    ).status_code == 200

    with get_sessionmaker()() as session:
        groups = [
            r.dupe_group
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        ]
    assert groups == [None, None]
    assert (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["clusters"] == []


async def test_remove_member_rejects_an_idx_outside_the_cluster(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, None)])

    bad = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve",
        json={"action": "remove_member", "idx": 2},  # idx 2 is not in group 1
    )
    assert bad.status_code == 400
    missing = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve", json={"action": "remove_member"}
    )
    assert missing.status_code == 400


async def test_unknown_resolve_action_names_all_three(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])

    bad = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve", json={"action": "explode"}
    )
    assert bad.status_code == 400
    assert "remove_member" in bad.json()["detail"]
    assert "keep_another" in bad.json()["detail"]
    assert "unkeep" in bad.json()["detail"]


def _dupe_rows(doc_id):
    with get_sessionmaker()() as session:
        return {
            r.idx: r
            for r in session.scalars(select(ReviewRow).where(ReviewRow.document_id == doc_id)).all()
        }


async def test_keep_another_keeps_a_second_copy_and_the_cluster_reads_resolved(authed):
    """WHEN a cluster holds two genuinely different documents (a left and a right study on one
    date), THE SYSTEM SHALL let the reviewer keep one copy of each, and the cluster SHALL stop being
    advised. Before this, keep_one could keep only one, so the other study reached no report."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, 1)])

    url = f"/api/documents/{doc_id}/duplicates/1/resolve"
    assert (
        await client.post(url, json={"action": "keep_one", "primary_idx": 0})
    ).status_code == 200
    kept = await client.post(url, json={"action": "keep_another", "idx": 2})
    assert kept.status_code == 200

    rows = _dupe_rows(doc_id)
    assert rows[0].dupe_primary is True
    assert rows[0].include is True
    assert rows[2].dupe_primary is True
    assert rows[2].include is True
    assert rows[1].dupe_primary is False
    assert rows[1].include is False
    status = await client.get(f"/api/documents/{doc_id}/status")
    assert status.json()["unreviewed_duplicate_groups"] == 0


async def test_keep_another_needs_a_kept_copy_first(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])

    bad = await client.post(
        f"/api/documents/{doc_id}/duplicates/1/resolve", json={"action": "keep_another", "idx": 1}
    )
    assert bad.status_code == 400
    assert _dupe_rows(doc_id)[1].dupe_primary is False


async def test_keep_another_rejects_an_idx_outside_the_cluster(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, None)])
    url = f"/api/documents/{doc_id}/duplicates/1/resolve"
    await client.post(url, json={"action": "keep_one", "primary_idx": 0})

    assert (await client.post(url, json={"action": "keep_another", "idx": 2})).status_code == 400
    assert (await client.post(url, json={"action": "keep_another"})).status_code == 400


async def test_keep_another_does_not_opt_an_excluded_cluster_into_the_report(authed):
    """The same rule keep_one follows: keeping must not push a cluster the reviewer excluded back
    into the report."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, 1)])
    _set_include(doc_id, False)
    url = f"/api/documents/{doc_id}/duplicates/1/resolve"
    await client.post(url, json={"action": "keep_one", "primary_idx": 0})
    await client.post(url, json={"action": "keep_another", "idx": 2})

    rows = _dupe_rows(doc_id)
    assert rows[2].dupe_primary is True
    assert rows[2].include is False


async def test_unkeep_returns_an_extra_copy_to_excluded(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, 1)])
    url = f"/api/documents/{doc_id}/duplicates/1/resolve"
    await client.post(url, json={"action": "keep_one", "primary_idx": 0})
    await client.post(url, json={"action": "keep_another", "idx": 2})

    assert (await client.post(url, json={"action": "unkeep", "idx": 2})).status_code == 200
    rows = _dupe_rows(doc_id)
    assert rows[2].dupe_primary is False
    assert rows[2].include is False
    assert rows[0].dupe_primary is True
    assert rows[0].include is True


async def test_unkeep_refuses_the_last_kept_copy(authed):
    """Un-keeping the only kept copy would leave every copy excluded with no kept mark - a cluster
    that reads resolved while nothing from it reaches the report."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])
    url = f"/api/documents/{doc_id}/duplicates/1/resolve"
    await client.post(url, json={"action": "keep_one", "primary_idx": 0})

    assert (await client.post(url, json={"action": "unkeep", "idx": 0})).status_code == 400
    assert (await client.post(url, json={"action": "unkeep", "idx": 1})).status_code == 400
    assert _dupe_rows(doc_id)[0].dupe_primary is True


async def test_a_second_included_copy_nobody_kept_is_still_advised(authed):
    """GUARD: the widened resolved rule must not hide a real duplicate. Two kept copies plus a third
    copy the reviewer re-ticked by hand is still a cluster that needs a decision."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1), (5, 6, 1)])
    url = f"/api/documents/{doc_id}/duplicates/1/resolve"
    await client.post(url, json={"action": "keep_one", "primary_idx": 0})
    await client.post(url, json={"action": "keep_another", "idx": 2})
    with get_sessionmaker()() as session:
        row = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id, ReviewRow.idx == 1)
        ).one()
        row.include = True
        session.commit()

    status = await client.get(f"/api/documents/{doc_id}/status")
    assert status.json()["unreviewed_duplicate_groups"] == 1


async def test_duplicates_report_sub_documents_that_could_not_be_read(authed):
    """WHEN a completed check left a row with no OCR text, THE SYSTEM SHALL report it as unreadable.

    Empty text matches nothing (the word-set signature is a null set), so such a row was never
    compared against anything - measured live at 18 of 91 rows on one record, where the run still
    presented as clean.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None), (5, 6, None)])

    # No completed dedup run yet -> nothing to report against.
    assert (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["unreadable"] == 0
    _finish_dedup(doc_id)

    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        rows[0].source_text = "readable scanned text"
        rows[1].source_text = "   \n "  # read cleanly, carried no words
        rows[2].source_text = None  # never attempted -> `stale`'s business, not this count
        session.commit()

    body = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert body["unreadable"] == 1
    assert body["stale"] is True  # the untouched row is what staleness is for


async def test_duplicates_say_whether_a_check_has_ever_completed(authed):
    """WHEN no duplicate check has completed, THE SYSTEM SHALL NOT present the record as clean.

    Empty `clusters` means two different things and the payload carried no way to tell them apart: a
    completed run that found nothing, and no run at all. The second is the DEFAULT state of every
    record, because dedup only runs when someone asks - so the tab was reporting "No duplicate
    documents found" on records nothing had looked at. Measured 2026-08-19 across four records taken
    end to end, two of whose human deliverables count 6 and 2 pages of duplicate copies.

    `stale` and `unreadable` cannot stand in for this: both are themselves gated on a completed dedup
    job, so on a never-checked document all three of clusters/stale/unreadable are empty or falsy.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None)])

    body = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert body["checked"] is False, "no dedup job has ever run on this document"
    # The three fields that previously had to carry this meaning, and could not.
    assert body["clusters"] == []
    assert body["stale"] is False
    assert body["unreadable"] == 0

    _finish_dedup(doc_id)
    body = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert body["checked"] is True, "a completed run reports as checked even with no clusters"
    assert body["clusters"] == []


def test_dupe_date_key_parses_dates_and_defaults_unknown():
    from app.api.documents import _dupe_date_key

    assert _dupe_date_key("03/10/2026") == (2026, 3, 10)
    assert _dupe_date_key("1/2/26") == (2026, 1, 2)  # 2-digit year -> 2000s
    assert _dupe_date_key("-") == (9999, 12, 31)  # unknown sorts last
    assert _dupe_date_key("") == (9999, 12, 31)


# --- C9 (T4): the notice reaches BOTH deliverables through the ordinary Summary render path --------


def _notice_summary(**over):
    """A delivered notice row. No model, no source text and no verify pass - the three things an
    export path could reasonably assume exist, which is why T4 asserts rather than assumes."""
    from app.services.summarize_engine import unreadable_notice

    fields = dict(
        document_id="d",
        job_id=1,
        idx=0,
        title="MRI OF THE KNEE (Pages 3-5)",
        text=unreadable_notice([4]),
        row_start=3,
        row_end=5,
        row_category="3",
        date="2026-03-04",
        unreadable=True,
        model=None,
        source_text=None,
        verified=False,
        verified_text=None,
        verified_title=None,
    )
    fields.update(over)
    return Summary(**fields)


def test_both_exports_render_an_unreadable_notice_with_no_export_side_change():
    """The notice reaches the deliverable through the SAME path as every other entry, because it is
    stored as a real Summary rather than synthesized at export time."""
    from app.api.documents import _export_entry, _pdf_entry
    from app.services.summarize_engine import unreadable_notice

    summary = _notice_summary()
    word = _export_entry(summary)
    pdf = _pdf_entry(summary)

    assert word["summaryText"] == unreadable_notice([4])
    assert pdf["summaryText"] == unreadable_notice([4])
    assert "unintelligible" in word["summaryText"].lower()
    assert "page 4" in word["summaryText"]
    # The entry keeps its identity: its title, its date, and a working link target.
    assert "MRI OF THE KNEE" in word["summaryTitle"]
    assert "MRI OF THE KNEE" in pdf["linkTitle"]
    assert word["summaryDate"] == "2026-03-04"
    assert pdf["startPage"] == 3


def test_an_untitled_notice_entry_still_names_its_pages_after_the_suffix_strip():
    """The page range has to survive into the deliverable. Every export strips a trailing
    "(Pages X-Y)", so an untitled notice row carries the label in its title PROPER - otherwise the
    entry would reach the client identified by nothing at all."""
    from app.api.documents import _export_entry, _pdf_entry

    summary = _notice_summary(title="Pages 5-6", row_start=5, row_end=6)

    assert _export_entry(summary)["summaryTitle"] == "Pages 5-6"
    assert _pdf_entry(summary)["linkTitle"] == "Pages 5-6"
    assert _pdf_entry(summary)["startPage"] == 5


def test_a_notice_entry_gains_no_fabricated_doi_prefix():
    """Every summarized entry opens with "**DOI**: ..." and a notice deliberately does not - the
    prefix qualifies summary content, and there is none. _export_title_and_text re-adds a DOI only
    when the STORED body already carries one, so this must come through clean rather than as a bare
    "**DOI**:" with nothing after it."""
    from app.api.documents import _export_entry

    assert "**DOI**" not in _export_entry(_notice_summary())["summaryText"]


def test_a_reviewer_edit_still_wins_over_a_notice():
    """effective_text precedence is untouched: a reviewer who reads the page themselves and writes the
    entry by hand is not overwritten by the notice."""
    from app.api.documents import _export_entry

    summary = _notice_summary(edited_text="Read by hand: lumbar MRI, disc protrusion at L4-L5.")
    text = _export_entry(summary)["summaryText"]
    assert "unintelligible" not in text.lower()
    assert "disc protrusion" in text


def test_a_partial_notice_survives_both_exports():
    """The appended sentence is part of the stored body, so it needs no export-side handling either -
    and the DOI a partial row really does carry is still restored."""
    from app.api.documents import _export_entry, _pdf_entry
    from app.services.summarize_engine import partial_unreadable_notice

    tail = partial_unreadable_notice([4])
    summary = _notice_summary(
        text=f"**DOI**: 01/02/2026. Lumbar tenderness on palpation. {tail}",
        model="gemini-2.5-pro",
    )

    assert _export_entry(summary)["summaryText"].endswith(tail)
    assert _pdf_entry(summary)["summaryText"].endswith(tail)
    assert "**DOI**: 01/02/2026." in _export_entry(summary)["summaryText"]


def _dedup_job(doc_id, state: str, error: str | None = None) -> None:
    """A dedup job in a terminal state, appended after any existing ones."""
    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind="dedup",
                state=state,
                stage="deduping",
                model="m",
                prompt_version="1",
                error=error,
            )
        )
        session.commit()


async def test_a_cancelled_recheck_does_not_erase_the_completed_check_before_it(authed):
    """DEMONSTRATES the bug. The derived flags read the newest dedup job of ANY state, but
    `dedup_document` rewrites the grouping in one transaction at the very end - deliberately, so a
    run that dies leaves the previous clusters intact. So after a cancelled re-check the stored
    clusters still came from the last COMPLETED run while `checked`, `stale` and `unreadable` all
    reported as though nothing had ever run.

    What the reviewer saw: "No duplicate check has run on this record yet" printed directly above
    the groups it was asking them to resolve.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=8)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])
    _finish_dedup(doc_id)

    before = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert before["checked"] is True
    assert len(before["clusters"]) == 1

    # The reviewer starts a re-check on a large record and presses Stop.
    _dedup_job(doc_id, "cancelled")

    after = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert after["clusters"] == before["clusters"], "premise: the stored clusters survive"
    assert after["checked"] is True, "a completed run happened, whatever the newest job did"
    # `job` still reports the NEWEST job, so the tab can say what just happened.
    assert after["job"]["state"] == "cancelled"


async def test_a_failed_recheck_still_reports_what_the_completed_run_found(authed):
    """The same for an errored re-check, and it carries the warning too: `unreadable` was zeroed, so
    the "N sub-documents could not be read and were not compared" notice disappeared - which is the
    exact wrong conclusion that count exists to prevent."""
    client, _ = authed
    doc_id = await _upload(client, pages=8)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])
    with get_sessionmaker()() as session:
        row = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id, ReviewRow.idx == 1)
        ).first()
        row.source_text = "   "  # read, but no text recognized
        session.commit()
    _finish_dedup(doc_id)
    assert (await client.get(f"/api/documents/{doc_id}/duplicates")).json()["unreadable"] == 1

    _dedup_job(doc_id, "error", error="Vertex quota exhausted")

    body = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert body["checked"] is True
    assert body["unreadable"] == 1, "the completed run's warning must survive a failed re-check"
    assert body["job"]["state"] == "error"
    assert body["job"]["error"]


async def test_a_record_whose_only_dedup_failed_still_reports_as_unchecked(authed):
    """The guard must not turn every failure into "checked". With no completed run behind it, a
    failed job means nothing has been compared - and the tab has a separate banner for that."""
    client, _ = authed
    doc_id = await _upload(client, pages=8)
    _seed_rows(doc_id, [(1, 2, 1), (3, 4, 1)])
    _dedup_job(doc_id, "error", error="boom")

    body = (await client.get(f"/api/documents/{doc_id}/duplicates")).json()
    assert body["checked"] is False
    assert body["stale"] is False
    assert body["unreadable"] == 0
    assert body["job"]["state"] == "error"


async def test_the_listing_timestamps_carry_their_utc_offset(authed):
    """DEMONSTRATES the bug: on origin/main these come back with no Z and no offset.

    Every domain timestamp column is a bare `DateTime` (TIMESTAMP WITHOUT TIME ZONE), so a value
    read back can never carry tzinfo even though `_utcnow` wrote an aware UTC one. A bare
    `isoformat()` therefore produced "2026-08-27T01:00:00", and the ECMAScript date-time grammar
    reads that form as LOCAL time - so `new Date(doc.created_at)` shifted every timestamp by the
    viewer's offset.

    Measured in Pacific (UTC-7): the Uploaded column was a day late for anything uploaded after
    17:00 local, and Last activity read "Just now" for a record whose last job finished up to seven
    hours ago - so it could not distinguish a stalled record from a fresh one, which is what it is
    for.
    """
    from datetime import UTC, datetime

    client, _ = authed
    doc_id = await _upload(client, pages=2)

    body = (await client.get("/api/documents")).json()
    row = next(d for d in body if d["id"] == doc_id)

    for field in ("created_at", "updated_at"):
        value = row[field]
        parsed = datetime.fromisoformat(value)
        assert parsed.tzinfo is not None, f"{field} has no offset, so a browser reads it as local"
        assert parsed.utcoffset().total_seconds() == 0, f"{field} is not UTC"
        # Within a few minutes of now, i.e. the instant is right as well as the marker.
        assert abs((datetime.now(UTC) - parsed).total_seconds()) < 300


async def test_the_audit_separates_a_deleted_sub_document_from_a_merge(authed):
    """WHEN a reviewer deletes a sub-document, THE SYSTEM SHALL record that its pages left the
    deliverable, rather than logging it identically to a merge.

    On row and boundary arithmetic alone the two acts are indistinguishable. Deleting [3-3] from
    1-2 / 3-3 / 4-5 drops end 3 and one row; merging [3-3] into [4-5] drops end 3 and one row. Both
    audited as `rows 3->2 (merges 1, splits 0)` - and `_store_rows` DELETES the row set rather than
    updating it, so nothing afterwards can tell them apart either.

    They are not the same act. A merge keeps every page in the deliverable; a delete takes those
    pages out of it, and nothing then covers them. Gaps are legal on purpose - reviewers skip junk
    pages - so this is not something to reject, it is something the trail has to be able to say.

    Found reconciling a 247-page record whose audit read as ten merges and whose saved rows had a
    one-page hole nothing accounted for.
    """
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=5)
    _seed_rows(doc_id, [(1, 2, None), (3, 3, None), (4, 5, None)])

    # The reviewer deletes the middle sub-document: page 3 is now covered by nothing.
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                {"start": 1, "end": 2, "category": _VALID_CATEGORY},
                {"start": 4, "end": 5, "category": _VALID_CATEGORY},
            ]
        },
    )

    with get_sessionmaker()() as session:
        entry = session.scalar(
            select(AuditLog).where(AuditLog.action == "rows.edit", AuditLog.document_id == doc_id)
        )
    assert entry.detail == "rows 3->2 (merges 1, splits 0, pages 5->4)"


async def test_a_merge_of_the_same_shape_keeps_every_page(authed):
    """The other half of the pin, and the reason the page count is the right discriminator: a merge
    with IDENTICAL row and boundary arithmetic to the delete above leaves the coverage untouched."""
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=5)
    _seed_rows(doc_id, [(1, 2, None), (3, 3, None), (4, 5, None)])

    # Same row count change, same dropped boundary - but [3-3] is merged into its neighbour.
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                {"start": 1, "end": 2, "category": _VALID_CATEGORY},
                {"start": 3, "end": 5, "category": _VALID_CATEGORY},
            ]
        },
    )

    with get_sessionmaker()() as session:
        entry = session.scalar(
            select(AuditLog).where(AuditLog.action == "rows.edit", AuditLog.document_id == doc_id)
        )
    assert entry.detail == "rows 3->2 (merges 1, splits 0, pages 5->5)"


async def test_shrinking_a_sub_document_is_recorded_even_though_no_row_is_lost(authed):
    """A reviewer who pulls a boundary in loses pages without losing a row, so `rows N->N` says
    nothing happened. The page count is the only field that reports it."""
    from app.models import AuditLog

    client, _ = authed
    doc_id = await _upload(client, pages=5)
    _seed_rows(doc_id, [(1, 5, None)])

    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 3, "category": _VALID_CATEGORY}]},
    )

    with get_sessionmaker()() as session:
        entry = session.scalar(
            select(AuditLog).where(AuditLog.action == "rows.edit", AuditLog.document_id == doc_id)
        )
    assert entry.detail == "rows 1->1 (merges 1, splits 1, pages 5->3)"


def test_covered_page_count_counts_pages_not_span_lengths():
    """Deliberately a set of page numbers rather than a sum of span lengths. The saved rows are
    validated non-overlapping so the two agree today; a sum would double-count if that ever
    changed, and this number's whole job is to be trustworthy in an audit trail."""
    from app.api.documents import _covered_page_count

    assert _covered_page_count([]) == 0
    assert _covered_page_count([(1, 1)]) == 1
    assert _covered_page_count([(1, 2), (4, 5)]) == 4  # the gap at 3 is not counted
    assert _covered_page_count([(1, 3), (2, 5)]) == 5  # overlap counted once, not 3 + 4


def _set_document_status(doc_id, status):
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).status = status
        session.commit()


def _document_status(doc_id):
    with get_sessionmaker()() as session:
        return session.get(Document, doc_id).status


async def test_a_row_edit_that_strands_a_summary_reopens_a_finished_record(authed):
    """WHEN a reviewer merges sub-documents on a finished record, THE SYSTEM SHALL move it back to
    `reviewing`.

    A summary is bound to its row by the page range stored on it, and that binding is a snapshot.
    `put_rows` never touched `status`, so merging two sub-documents on a `done` record left the
    record reporting Done while its stored text described pages nothing claimed any more - and the
    export takes `document.summaries` filtered on `excluded` alone, so the client received the
    PRE-edit split with the reviewer's merge nowhere in it.

    Observed on the box 2026-08-28: a 247-page record marked `done` whose reviewer merged pages
    223-226 and 227-227 at 19:56, 49 minutes after the summarize run finished - leaving two
    summaries for rows that no longer exist and one row with no summary at all.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None)])
    _seed_summary(doc_id, idx=0, pages=(1, 2))
    _seed_summary(doc_id, idx=1, pages=(3, 4))
    _set_document_status(doc_id, "done")

    merged = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 4, "category": _VALID_CATEGORY}]},
    )

    assert merged.status_code == 200
    assert merged.json()["reopened"] is True
    assert _document_status(doc_id) == "reviewing"


async def test_needs_attention_reopens_the_same_way(authed):
    """`needs_attention` makes the same claim `done` does - the deliverable is built - so a row edit
    that strands a summary has to move it too, or the record keeps offering the old entry list."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None)])
    _seed_summary(doc_id, idx=0, pages=(1, 2))
    _set_document_status(doc_id, "needs_attention")

    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 4, "category": _VALID_CATEGORY}]},
    )

    assert _document_status(doc_id) == "reviewing"


async def test_an_edit_that_leaves_every_summary_bound_keeps_the_record_finished(authed):
    """IF the saved rows still match every stored summary, THEN the record SHALL stay `done`.

    The demotion has to be driven by the summaries actually being stranded, not by the reviewer
    having saved at all - retitling or re-dating a finished record must not reopen it, and the
    editor autosaves the whole row set on every such edit.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None)])
    _seed_summary(doc_id, idx=0, pages=(1, 2))
    _seed_summary(doc_id, idx=1, pages=(3, 4))
    _set_document_status(doc_id, "done")

    resaved = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                {"start": 1, "end": 2, "category": _VALID_CATEGORY, "title": "renamed"},
                {"start": 3, "end": 4, "category": _VALID_CATEGORY},
            ]
        },
    )

    assert resaved.json()["reopened"] is False
    assert _document_status(doc_id) == "done"


async def test_an_included_row_with_no_summary_also_reopens_the_record(authed):
    """A SPLIT strands nothing but leaves a new sub-document with no text, whose pages then reach no
    deliverable at all. Both halves of `stranded_summaries` have to demote, not just the orphan half
    - otherwise splitting a summarized row on a finished record silently drops content."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, idx=0, pages=(1, 2))
    _set_document_status(doc_id, "done")

    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                {"start": 1, "end": 2, "category": _VALID_CATEGORY},
                {"start": 3, "end": 4, "category": _VALID_CATEGORY},
            ]
        },
    )

    assert _document_status(doc_id) == "reviewing"


async def test_the_reopen_never_promotes_an_unfinished_record(authed):
    """IT SHALL only ever demote OUT of a finished stage. A mid-review record has stranded summaries
    constantly - that is what reviewing IS - and writing `reviewing` over `uploaded` would claim
    segmentation had produced rows it has not."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, idx=0, pages=(1, 2))
    _set_document_status(doc_id, "uploaded")

    resp = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 4, "category": _VALID_CATEGORY}]},
    )

    assert resp.json()["reopened"] is False
    assert _document_status(doc_id) == "uploaded"


async def test_get_summaries_reports_a_summary_whose_row_is_gone(authed):
    """WHEN no sub-document covers a summary's stored pages, THE SYSTEM SHALL say so positively.

    `rowCategoryLive` already goes null here, but the client deliberately coalesces null with
    undefined so an older backend cannot flag every card during a rolling deploy - which left this
    failure with no signal at all. A separate boolean gets both: absent reads falsy, True is real.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_rows(doc_id, [(1, 1, None)])
    _seed_summary(doc_id, pages=(2, 3))

    body = (await client.get(f"/api/documents/{doc_id}/summaries")).json()

    assert body[0]["rowMissing"] is True
    assert body[0]["rowCategoryLive"] is None


async def test_get_summaries_reports_a_bound_summary_as_present(authed):
    """The other half of the pin: a summary whose row still exists must NOT be flagged, or every
    card on a healthy record carries the badge."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))

    body = (await client.get(f"/api/documents/{doc_id}/summaries")).json()

    assert body[0]["rowMissing"] is False


async def test_stranded_summaries_counts_both_losses_separately(authed):
    """The two halves are different losses and are reported apart: an orphan still EXPORTS (the
    pre-edit split reaches the client), an unsummarized row exports nothing."""
    from app.api.documents import stranded_summaries

    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_rows(doc_id, [(1, 2, None), (5, 6, None)])
    _seed_summary(doc_id, idx=0, pages=(1, 2))
    _seed_summary(doc_id, idx=1, pages=(3, 4))

    with get_sessionmaker()() as session:
        orphaned, unsummarized = stranded_summaries(session.get(Document, doc_id))

    assert (orphaned, unsummarized) == (1, 1)


async def test_stranded_summaries_ignores_a_row_the_reviewer_excluded(authed):
    """An EXCLUDED row with no summary is not a loss - the reviewer said not to summarize it, and
    counting it would reopen every record that has one. Only included rows are owed text."""
    from app.api.documents import stranded_summaries

    client, _ = authed
    doc_id = await _upload(client, pages=4)
    _seed_rows(doc_id, [(1, 2, None), (3, 4, None)])
    _seed_summary(doc_id, idx=0, pages=(1, 2))
    with get_sessionmaker()() as session:
        excluded = session.scalar(
            select(ReviewRow).where(ReviewRow.document_id == doc_id, ReviewRow.start == 3)
        )
        excluded.include = False
        session.commit()

    with get_sessionmaker()() as session:
        assert stranded_summaries(session.get(Document, doc_id)) == (0, 0)


async def test_get_summaries_reports_how_the_rows_category_was_decided(authed):
    """WHEN a summary is listed, THE SYSTEM SHALL report which cascade path decided its row's
    CURRENT category, so the Summaries tab can flag a guessed one.

    Adam, 2026-08-31: "an extra tag to show that it wasn't confident would be useful". This is the
    surface that needed it - the defect he reported was an EMG report written up with the evaluation
    checklist, and reading a summary against its source pages is done from here, not from the row
    table.

    The raw method rather than a boolean, so the client keeps ONE definition of "guessed"
    (`review-rows.categoryWasGuessed`) instead of a server copy free to drift from it.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    _seed_rows(doc_id, [(1, 2, None)])
    _seed_summary(doc_id, pages=(1, 2))
    with get_sessionmaker()() as session:
        row = session.scalar(select(ReviewRow).where(ReviewRow.document_id == doc_id))
        row.method = "llm-disagree"
        session.commit()

    body = (await client.get(f"/api/documents/{doc_id}/summaries")).json()

    assert body[0]["rowMethodLive"] == "llm-disagree"


async def test_a_summary_with_no_live_row_reports_no_method(authed):
    """IF no row covers the summary's pages, THEN the method SHALL be null - there is no live row to
    read one from, and the same absence is already reported by `rowMissing`."""
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_rows(doc_id, [(1, 1, None)])
    _seed_summary(doc_id, pages=(2, 3))

    body = (await client.get(f"/api/documents/{doc_id}/summaries")).json()

    assert body[0]["rowMissing"] is True
    assert body[0]["rowMethodLive"] is None
    assert body[0]["rowCategoryLive"] is None


def test_an_unopenable_pdf_answers_422_not_503():
    """#201. `PdfUnreadableError` subclasses `OcrUnavailableError` so every internal layer keeps
    refusing to degrade on it - but at the HTTP boundary the two part company. A bad upload is not a
    service outage, and 503 tells the caller to wait for someone to fix the server when what they
    need to do is re-upload the file.

    The isinstance ORDER in `_pipeline_error_response` is what makes this work, so it is pinned."""
    import json

    from app.api.documents import _pipeline_error_response
    from app.errors import EmptyExtractionError, OcrUnavailableError, PdfUnreadableError

    bad_file = _pipeline_error_response("doc-1", PdfUnreadableError("truncated"))
    assert bad_file.status_code == 422
    assert "could not be opened" in json.loads(bad_file.body)["error"]

    # The config failure keeps 503: it IS a server problem and retrying the upload will not help.
    no_binary = _pipeline_error_response("doc-1", OcrUnavailableError("no poppler"))
    assert no_binary.status_code == 503

    # And the sibling document-property error is unchanged.
    assert _pipeline_error_response("doc-1", EmptyExtractionError("blank")).status_code == 422


def test_a_switched_off_model_server_answers_503_with_a_plain_message():
    """WHEN a model call from the web app finds our model server switched off, THE SYSTEM SHALL
    answer 503 with the class's user_message and never the connection detail.

    503 because it is the server that is down, not the document: the same request succeeds once the
    pod is up. The technical text names the server root, which is no business of the reviewer's."""
    import json

    from app.api.documents import _pipeline_error_response
    from app.errors import ModelServerOfflineError

    response = _pipeline_error_response(
        "doc-1", ModelServerOfflineError("the vLLM server at http://127.0.0.1:8000 did not answer")
    )
    assert response.status_code == 503
    shown = json.loads(response.body)["error"]
    assert shown == ModelServerOfflineError.user_message
    assert "127.0.0.1" not in shown


def test_unreadable_transcript_pages_answer_422_and_never_leak_the_vendor_error():
    """WHEN _pipeline_error_response is given a TranscriptPagesUnreadableError, THE SYSTEM SHALL
    answer 422 with the class's user_message and never the technical detail.

    422 for the same reason EmptyExtractionError is: a property of THIS document's pages, not a
    server fault, and nothing an administrator can act on. Without the classification it falls to
    the `else` branch and answers 500, telling the reader the server is broken when the scan is
    simply unclear.

    The leak assertion is the half that is easy to lose: `PipelineError.__init__` puts the technical
    string into `str(exc)`, so a handler returning that instead of `user_message` would still be 422
    and would still look right.
    """
    import json

    from app.api.documents import _pipeline_error_response
    from app.errors import TranscriptPagesUnreadableError

    response = _pipeline_error_response(
        "doc-1", TranscriptPagesUnreadableError("the reply was truncated at 2048 output tokens")
    )

    assert response.status_code == 422
    body = json.loads(response.body)["error"]
    assert "page numbers printed on this transcript" in body
    assert "2048" not in body, "the technical detail must not reach the user"


# #202: `get_status` answered two different questions with one row. "What is happening now" is the
# newest job of any kind; "which sub-documents could not be summarized" belongs to the summarize run
# that recorded it. Reading both off the newest job meant ANY later job hid the row list - measured
# before the fix, 5 of the 6 jobs holding an attention payload were already buried, and the reviewer
# saw "Some documents need attention." with an empty list and no way back.
def _seed_job(doc_id, kind, state, *, attention=None, error=None, stage=None, current=0, total=0):
    with get_sessionmaker()() as session:
        session.add(
            Job(
                document_id=doc_id,
                kind=kind,
                state=state,
                stage=stage,
                current=current,
                total=total,
                error=error,
                attention=attention,
                model="m",
                prompt_version="1",
            )
        )
        session.commit()


# The shape `_finalize_needs_attention` actually stores: `pages` as a string, not start/end. The
# first version of this fixture invented start/end and only the FRONTEND typechecker caught it -
# these tests had passed against the fiction, because the endpoint just passes the JSON through.
_ATTENTION = {
    "rows": [{"idx": 2, "pages": "5-6", "reason": "unreadable"}],
    "message": "2 could not be read",
}


async def test_a_later_dedup_no_longer_hides_the_needs_attention_row_list(authed):
    """The bug. A dedup after a failed summarize displaced the payload entirely."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_job(
        doc_id, "summarize", "needs_attention", attention=_ATTENTION, error="2 could not be read"
    )
    _seed_job(doc_id, "dedup", "done", stage="deduping", current=1, total=1)

    job = (await client.get(f"/api/documents/{doc_id}/status")).json()["job"]

    assert job["kind"] == "dedup"  # progress still describes what is happening NOW
    assert job["state"] == "done"
    assert job["attention"]["rows"][0]["idx"] == 2  # ...and the row list survives
    assert job["attention"]["message"] == "2 could not be read"


async def test_a_successful_re_summarize_clears_the_payload_rather_than_resurrecting_it(authed):
    """The trap in the tempting version. "Newest job that CARRIES attention" would surface the old
    payload forever, because a successful run records none - so the reviewer would keep being told
    about rows they have already fixed. Keying on the summarize KIND gets this right."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_job(
        doc_id, "summarize", "needs_attention", attention=_ATTENTION, error="2 could not be read"
    )
    _seed_job(doc_id, "summarize", "done", stage="summarizing", current=3, total=3)
    _seed_job(doc_id, "dedup", "done", stage="deduping")

    job = (await client.get(f"/api/documents/{doc_id}/status")).json()["job"]

    assert job["kind"] == "dedup"
    assert job["attention"] is None


async def test_the_newest_summarize_wins_when_it_also_needs_attention(authed):
    """A second failed run supersedes the first: its list is the current one."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_job(doc_id, "summarize", "needs_attention", attention=_ATTENTION, error="old")
    later = {
        "rows": [{"idx": 0, "pages": "1-1", "reason": "blank"}],
        "message": "1 could not be read",
    }
    _seed_job(doc_id, "summarize", "needs_attention", attention=later, error="1 could not be read")
    _seed_job(doc_id, "dedup", "done")

    job = (await client.get(f"/api/documents/{doc_id}/status")).json()["job"]

    assert [r["idx"] for r in job["attention"]["rows"]] == [0]
    assert job["attention"]["message"] == "1 could not be read"


async def test_a_running_job_still_reports_its_own_progress(authed):
    """The splice must not disturb the poller: a dedup running after a failed summarize shows its
    own state and stage, which is what drives the progress bar."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_job(doc_id, "summarize", "needs_attention", attention=_ATTENTION)
    _seed_job(doc_id, "dedup", "running", stage="deduping", current=2, total=5)

    job = (await client.get(f"/api/documents/{doc_id}/status")).json()["job"]

    assert (job["kind"], job["state"], job["stage"]) == ("dedup", "running", "deduping")
    assert (job["current"], job["total"]) == (2, 5)
    # The frontend reads `attention` only when state is needs_attention, so carrying it here is
    # inert - but it must be the summarize's, not an empty one.
    assert job["attention"]["rows"][0]["idx"] == 2


async def test_a_document_with_no_summarize_job_reports_no_attention(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_job(doc_id, "segment", "done", stage="segmenting")
    _seed_job(doc_id, "dedup", "done", stage="deduping")

    job = (await client.get(f"/api/documents/{doc_id}/status")).json()["job"]

    assert job["kind"] == "dedup"
    assert job["attention"] is None


async def test_the_summarize_job_itself_is_unchanged_when_it_is_newest(authed):
    """Guard: the common case must not move. When the needs_attention summarize IS the newest job,
    every field comes from it exactly as before."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    _seed_job(
        doc_id, "summarize", "needs_attention", attention=_ATTENTION, error="2 could not be read"
    )

    job = (await client.get(f"/api/documents/{doc_id}/status")).json()["job"]

    assert job["kind"] == "summarize"
    assert job["state"] == "needs_attention"
    assert job["error"] == "2 could not be read"
    assert job["attention"]["rows"][0]["idx"] == 2


def _seed_documents_with_jobs(user_id, n_documents, jobs_each=3):
    """`n_documents` documents for `user_id`, each carrying `jobs_each` finished jobs."""
    with get_sessionmaker()() as session:
        for i in range(n_documents):
            document = Document(
                user_id=user_id,
                original_filename=f"n1-{n_documents}-{i}.pdf",
                stored_path="/x",
                sha256=f"{n_documents:04d}{i:060d}",
                page_count=1,
            )
            session.add(document)
            session.flush()
            for _ in range(jobs_each):
                session.add(
                    Job(
                        document_id=document.id,
                        kind="segment",
                        state="done",
                        stage="segmenting",
                        model="m",
                        prompt_version=1,
                    )
                )
        session.commit()


async def _selects_listing(authed, n_documents):
    """SELECTs issued by GET /api/documents once `n_documents` documents exist."""
    client, user_id = authed
    _seed_documents_with_jobs(user_id, n_documents)
    # Local import, matching the two other local `app.db` imports in this file.
    from app.db import get_engine

    statements: list[str] = []
    engine = get_engine()

    def record(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = await client.get("/api/documents")
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert resp.status_code == 200
    assert len(resp.json()) >= n_documents
    return len([s for s in statements if s.lstrip().upper().startswith("SELECT")])


async def test_the_landing_list_does_not_query_once_per_document(authed):
    """WHEN the landing list is fetched, THE SYSTEM SHALL NOT issue a query per document.

    `Document.listing()` reads `active_job`, which iterates the lazily-loaded `jobs` relationship,
    so the list comprehension fired one SELECT per document. Counted before the fix: 1 document ->
    3 SELECTs, 5 -> 7, 20 -> 22, 45 -> 47. Exactly linear, and 45 documents is a real account on the
    box today; the volume target is 500k pages a month, so it only grows.

    Asserts the COUNT rather than a duration - a timing assertion moves when the machine is busy
    (two of these were thrown away for that in #155), while the query count is a property of the
    query plan and is the thing that was actually wrong.

    The grouped `counts` query beside it exists for exactly this reason on `review_rows`; the jobs
    relationship was the one that was missed, which is why the endpoint looked like it had already
    been thought about.
    """
    few = await _selects_listing(authed, 3)
    many = await _selects_listing(authed, 30)
    assert many == few, f"query count grew with the document count: {few} -> {many}"


async def test_the_landing_list_still_reports_the_active_job(authed):
    """A GUARD, and the reason the loader option is not filtered.

    Eager-loading must not change the ANSWER. A document with a running job still reports it, and
    one whose jobs are all finished still reports None - `active_job` re-filters the collection
    either way, which is what makes loading the honest full relationship safe.
    """
    client, user_id = authed
    # TWO documents: one gets a running job below, the other must still report None.
    _seed_documents_with_jobs(user_id, 2, jobs_each=2)
    with get_sessionmaker()() as session:
        document = session.scalars(
            select(Document).where(Document.user_id == user_id).order_by(Document.id.desc())
        ).first()
        session.add(
            Job(
                document_id=document.id,
                kind="summarize",
                state="running",
                stage="summarizing",
                model="m",
                prompt_version=1,
            )
        )
        session.commit()
        target = document.id

    resp = await client.get("/api/documents")
    assert resp.status_code == 200
    listed = {row["id"]: row for row in resp.json()}
    assert listed[target]["active_job"] is not None
    assert listed[target]["active_job"]["kind"] == "summarize"
    # ...and a document whose jobs all finished reports no active job, from the same eager load.
    quiet = [
        row
        for row in resp.json()
        if row["id"] != target and row["original_filename"].startswith("n1-")
    ]
    assert quiet, "expected at least one seeded document with only finished jobs"
    assert all(row["active_job"] is None for row in quiet)


async def _seed_one_summary(doc_id):
    """One stored summary, so an export has something to ship."""
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title="A REPORT",
                text="body",
                date="03/14/2026",
                row_start=1,
                row_end=1,
                row_category="1",
            )
        )
        session.commit()


async def test_the_zip_carries_the_same_word_document_the_export_button_does(authed):
    """DEMONSTRATES the point of the shared builder: the archive is not a second rendering.

    Compares `word/document.xml`, which is the Word document's CONTENT, rather than the two
    files byte for byte. A .docx is itself a zip and python-docx stamps each member with the
    current time to 2-second resolution, so whole-file equality holds only when both requests
    land in the same bucket - it passed alone and failed under load, which is a property of
    the machine rather than of the code.

    A zip whose Word document drifts from the one the button hands over is the defect this
    endpoint was written to avoid, and it is what happened when the bundle export grew its
    own title handling."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _seed_one_summary(doc_id)
    fields = {"patientName": "Synthetic Patient", "lawfirm": "Example Law Firm"}

    single = await _download(client, f"/api/documents/{doc_id}/export", json=fields)
    assert single.status_code == 200, single.text

    zipped = await _download(client, f"/api/documents/{doc_id}/export/zip", json=fields)
    assert zipped.status_code == 200, zipped.text
    assert zipped.headers["content-type"] == "application/zip"

    with zipfile.ZipFile(io.BytesIO(zipped.content)) as archive:
        names = archive.namelist()
        docx_name = next(n for n in names if n.endswith(".docx"))
        zipped_docx = archive.read(docx_name)
    part = "word/document.xml"
    with (
        zipfile.ZipFile(io.BytesIO(zipped_docx)) as a,
        zipfile.ZipFile(io.BytesIO(single.content)) as b,
    ):
        assert a.read(part) == b.read(part)
    # and the linked PDF rides along, so one download really is the whole hand-over
    assert any(n.endswith(".pdf") for n in names)


def _assert_sent_whole(resp) -> None:
    """A download must go out as ONE body with its length declared.

    Pins the GET in api/downloads.py (#389), whose docstring carries the measurements. Every
    download used to be `StreamingResponse(io.BytesIO(...))`, which iterates the buffer line by
    line: a 50.2 MB linked PDF trickled out over 25.6 s, and a tester's side cut it off at about
    5 s, every time, near 10.78 MB. Only a body sent whole can declare its length, so a missing
    `content-length` here is that regression coming back."""
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("content-length") == str(len(resp.content)), (
        "a download must be sent whole with its length declared - see api/downloads.py"
    )


@pytest.mark.parametrize("endpoint", ["export", "export/pdf", "export/memo", "export/zip"])
async def test_a_record_download_is_sent_whole(authed, endpoint):
    """The Word summary, the linked PDF, the memo and the zip - the export dialog's buttons."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _seed_one_summary(doc_id)
    resp = await _download(
        client, f"/api/documents/{doc_id}/{endpoint}", json={"patientName": "Synthetic Patient"}
    )
    _assert_sent_whole(resp)


@pytest.mark.parametrize("endpoint", ["bundle/pdf", "bundle/summarize"])
async def test_a_bundle_download_is_sent_whole(authed, monkeypatch, endpoint):
    """The bundle PDF and the bundle summary. The summary call is faked the same way
    `test_bundle_summarize_happy_path_returns_docx` fakes it, so no model runs."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}]},
    )

    import app.services.summarize_engine as se

    def fake(_pdf_path, row, _model=None, prompt=None, verify=None, standalone_studies=None):
        return {
            "summaryDate": row.get("date", "-"),
            "summaryTitle": "T (Pages 1-1)",
            "summaryText": "body",
            "manualCheck": "",
            "sourceText": "x",
        }

    monkeypatch.setattr(se, "summarize_row", fake)
    resp = await _download(
        client, f"/api/documents/{doc_id}/{endpoint}", json={"categories": [_VALID_CATEGORY]}
    )
    _assert_sent_whole(resp)


# The three record-level deliverables every archive carries, whatever bundles were asked
# for. Named rather than counted: a count reports "4 == 3" and says nothing about which
# member arrived or went missing.
_ZIP_ALWAYS = {"scan_MRR.docx", "scan_linked.pdf", "scan_memo.docx"}


async def test_a_bundle_that_matches_nothing_is_left_out_rather_than_failing_the_zip(authed):
    """The one behaviour that differs from /bundle/pdf, which answers 409 on an empty match.

    A record with no depositions still has an MRR and a linked PDF worth downloading, so an
    unmatched bundle drops out of the archive instead of taking the whole request down.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _seed_one_summary(doc_id)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export/zip",
        json={
            "patientName": "Synthetic Patient",
            "bundles": [{"label": "Depositions", "categories": [_OTHER_CATEGORY]}],
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = archive.namelist()
    assert not any("deposition" in n.lower() for n in names)
    assert set(names) == _ZIP_ALWAYS  # the record-level deliverables, and nothing else


async def test_a_matching_bundle_rides_in_the_zip_under_its_own_label(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _seed_one_summary(doc_id)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export/zip",
        json={
            "patientName": "Synthetic Patient",
            "bundles": [{"label": "Diagnostic & Operative", "categories": [_VALID_CATEGORY]}],
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = archive.namelist()
        assert "diagnostic-operative.pdf" in names
        assert archive.read("diagnostic-operative.pdf").startswith(b"%PDF")
    assert set(names) == _ZIP_ALWAYS | {"diagnostic-operative.pdf"}


async def test_the_zip_refuses_a_record_with_no_summaries(authed):
    """GUARD: the same 409 the two single-file exports answer, so one download cannot quietly
    hand over an archive holding nothing worth sending."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    resp = await _download(
        client, f"/api/documents/{doc_id}/export/zip", json={"patientName": "Synthetic Patient"}
    )
    assert resp.status_code == 409


async def test_the_archive_is_named_after_the_patient_like_its_members(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    await _seed_one_summary(doc_id)
    with get_sessionmaker()() as session:
        doc = session.get(Document, doc_id)
        doc.patient_first_name = "Ada"
        doc.patient_last_name = "Lovelace"
        session.commit()

    resp = await _download(client, f"/api/documents/{doc_id}/export/zip", json={})
    assert resp.status_code == 200, resp.text
    assert "Lovelace_Ada_Medical_Records.zip" in resp.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        assert "Lovelace_Ada_Medical_Records_MRR.docx" in archive.namelist()


def test_the_cover_sheet_page_count_is_coerced_rather_than_rejected():
    """The form sends what was typed, so the route decides what an unusable value means.

    None, not 0, and they are different answers: None means nobody has said and the export falls
    back to the PDF's own count exactly as it did before this field existed. A stored 0 would
    instead assert that zero pages arrived - a claim that would ship in a sentence a client reads.

    A 422 was the alternative and is worse: it would throw away the rest of the header the reviewer
    had just filled in, over a typo in one box.
    """
    assert _pages_received("418") == 418
    assert _pages_received("  418  ") == 418
    assert _pages_received("") is None
    assert _pages_received("   ") is None
    assert _pages_received("four hundred") is None
    assert _pages_received("0") is None
    assert _pages_received("-5") is None


async def test_the_header_round_trips_the_letter_the_doctor_and_the_page_count(authed):
    """DEMONSTRATES the new fields end to end - saved through the route a reviewer uses, read back
    off the document detail the screen loads."""
    client, _ = authed
    doc_id = await _upload(client)
    await _put_header(
        client,
        doc_id,
        attorney_name="Mitchell Garrett",
        law_firm="Blitstein, Young & Blinder",
        doctor="Pelton",
        letter_type="interrogatory",
        letter_date="08/12/2026",
        pages_received="418",
    )

    detail = (await client.get(f"/api/documents/{doc_id}")).json()
    assert detail["attorney_name"] == "Mitchell Garrett"
    assert detail["law_firm"] == "Blitstein, Young & Blinder"
    assert detail["doctor"] == "Pelton"
    assert detail["letter_type"] == "interrogatory"
    assert detail["letter_date"] == "08/12/2026"
    assert detail["pages_received"] == 418


async def test_an_unset_page_count_reads_back_as_empty_not_zero(authed):
    """GUARDS the difference the coercion exists to keep. The screen renders this straight into a
    text box, and a 0 there would read as a real answer of zero pages received."""
    client, _ = authed
    doc_id = await _upload(client)
    await _put_header(client, doc_id, patient_first_name="Jane")

    detail = (await client.get(f"/api/documents/{doc_id}")).json()
    assert detail["pages_received"] == ""


async def test_an_unrecognised_letter_type_is_dropped_not_refused(authed):
    """DEMONSTRATES. The value only selects a phrase in the opening paragraph, and an unknown one
    already degrades to today's sentence. Refusing the whole PUT would cost the reviewer the rest of
    the header they had just typed, for a field that cannot break anything."""
    client, _ = authed
    doc_id = await _upload(client)
    await _put_header(client, doc_id, patient_first_name="Jane", letter_type="something-else")

    detail = (await client.get(f"/api/documents/{doc_id}")).json()
    assert detail["letter_type"] == ""
    assert detail["patient_first_name"] == "Jane"  # the rest of the header survived


async def test_the_record_serves_the_doctor_list_so_nothing_keeps_a_second_copy(authed):
    """The dropdown needs the names and the Word renderer needs the fonts. One list in the backend
    is what stops the two drifting, so the record ships it the way it already ships categories."""
    client, _ = authed
    doc_id = await _upload(client)

    detail = (await client.get(f"/api/documents/{doc_id}")).json()
    assert detail["doctors"] == list(DOCTORS)
    assert "Falkinstein" in detail["doctors"]
    assert detail["letter_types"] == list(LETTER_TYPES)


async def test_the_export_writes_the_letter_paragraph_and_the_doctors_typeface(authed, monkeypatch):
    """DEMONSTRATES requests 1 and 2 through the route a reviewer actually clicks.

    The letter fields and the doctor come from the RECORD, not the export dialog - they are facts
    about the record rather than choices made at export time. The reviewer name is whoever is signed
    in, and it is the only thing standing between this and the Labor Code sentences.
    """
    import docx as docxlib

    client, user_id = authed
    doc_id = await _upload(client)
    await _put_header(
        client,
        doc_id,
        attorney_name="Mitchell Garrett",
        law_firm="Blitstein, Young & Blinder",
        doctor="Pelton",
        letter_type="advocacy",
        letter_date="08/12/2026",
    )

    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title="A REPORT",
                text="**Diagnoses**: Lumbar strain.",
                date="03/14/2026",
                row_start=1,
                row_end=1,
                row_category="1",
            )
        )
        session.query(User).filter(User.id == user_id).update({"name": "Jane Roe"})
        session.commit()

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export",
        json={
            "patientName": "Pat",
            "patientdob": "",
            "QMEorAME": "",
            "lawfirm": "Blitstein, Young & Blinder",
        },
    )
    assert resp.status_code == 200, resp.text

    built = docxlib.Document(io.BytesIO(resp.content))
    intro = next(p.text for p in built.paragraphs if p.text.startswith("I have received"))
    assert "an advocacy letter dated 08/12/2026 along with" in intro
    assert "from Mitchell Garrett, of Blitstein, Young & Blinder" in intro
    assert "performed by Jane Roe, Medical Record Processor" in intro
    assert "4628" in intro

    fonts = {r.font.name for p in built.paragraphs for r in p.runs if r.font.name}
    assert fonts == {"Tahoma"}


async def test_an_account_with_no_display_name_omits_the_labor_code_claim(authed):
    """GUARDS the legal assertion. Those sentences name who performed the record work - with no name
    to put in them the paragraph stops before them rather than asserting a blank."""
    import docx as docxlib

    client, user_id = authed
    doc_id = await _upload(client)

    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title="A REPORT",
                text="text",
                date="03/14/2026",
                row_start=1,
                row_end=1,
                row_category="1",
            )
        )
        session.query(User).filter(User.id == user_id).update({"name": ""})
        session.commit()

    resp = await _download(client, f"/api/documents/{doc_id}/export", json={})
    assert resp.status_code == 200, resp.text
    built = docxlib.Document(io.BytesIO(resp.content))
    intro = next(p.text for p in built.paragraphs if p.text.startswith("I have received"))
    assert "4628" not in intro
    assert "Medical Record Processor" not in intro


def _pdf_text(blob):
    """Every page's text with whitespace collapsed.

    Collapsed because a table cell WRAPS: "ACME IMAGING CENTER" comes back as three lines when
    it lands in the narrow PROVIDER column, so a substring match on the raw extraction asserts
    where the layout engine happened to break a line rather than what the page says.
    """
    import pymupdf

    doc = pymupdf.open(stream=blob, filetype="pdf")
    return " ".join(" ".join(page.get_text().split()) for page in doc)


async def test_the_letter_states_the_cover_sheet_count_not_the_files_length(authed):
    """DEMONSTRATES the defect the review found: `pages_received` was captured, stored and never
    read, so the delivered sentence still counted the PDF.

    The seven parser tests and the header round-trip all passed because none of them RENDERS the
    sentence. This one does, and it does it through both artifacts - the reviewers were explicit
    that the file's own length is the wrong number, and against four human deliverables it ran
    311/309, 293/290, 244/241 and 229/226.
    """
    import docx as docxlib

    client, _ = authed
    doc_id = await _upload(client, pages=244)
    await _put_header(client, doc_id, pages_received="241")
    await _seed_one_summary(doc_id)

    resp = await _download(client, f"/api/documents/{doc_id}/export", json={})
    assert resp.status_code == 200, resp.text
    built = docxlib.Document(io.BytesIO(resp.content))
    intro = next(p.text for p in built.paragraphs if p.text.startswith("I have received"))
    assert "241 pages of medical records" in intro
    assert "244" not in intro

    pdf = await _download(client, f"/api/documents/{doc_id}/export/pdf", json={})
    assert pdf.status_code == 200, pdf.text
    assert "241 pages of medical records" in _pdf_text(pdf.content)


async def test_with_no_cover_sheet_count_the_letter_falls_back_to_the_file(authed):
    """GUARD. `pages_received` is NULL until somebody types it, and a record nobody has filled in
    must read exactly as it did before the field existed."""
    import docx as docxlib

    client, _ = authed
    doc_id = await _upload(client, pages=244)
    await _seed_one_summary(doc_id)

    resp = await _download(client, f"/api/documents/{doc_id}/export", json={})
    assert resp.status_code == 200, resp.text
    built = docxlib.Document(io.BytesIO(resp.content))
    intro = next(p.text for p in built.paragraphs if p.text.startswith("I have received"))
    assert "244 pages of medical records" in intro


_COVER_HEADING = "LIST OF DIAGNOSTIC AND OPERATIVE REPORTS"


async def _seed_titled_summary(doc_id, title, *, date="05/16/11", row_start=1, row_end=2):
    """A summary carrying the DELIVERED header line, which is what the cover list splits."""
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title=title,
                text="body",
                date=date,
                row_start=row_start,
                row_end=row_end,
                row_category=_VALID_CATEGORY,
            )
        )
        session.commit()


async def test_the_diagnostics_download_opens_on_a_list_of_the_reports(authed):
    """DEMONSTRATES what the reviewers asked for: "for the diagnostics we just want a PDF with
    the documents together. Preferably with a cover page that includes a list of reports".

    The list is built from the DELIVERED title, so it carries the provider and the study rather
    than whatever segmentation read off the page."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _seed_titled_summary(
        doc_id, "JANE SMITH, M.D. ACME IMAGING CENTER. MRI OF THE CERVICAL SPINE."
    )
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={
            "categories": [_VALID_CATEGORY],
            "label": "diagnostic-operative",
            "coverHeading": _COVER_HEADING,
        },
    )
    assert resp.status_code == 200, resp.text
    text = _pdf_text(resp.content)
    assert _COVER_HEADING in text
    assert "ACME IMAGING CENTER" in text
    assert "MRI OF THE CERVICAL SPINE" in text
    assert "05/16/11" in text


async def test_a_bundle_download_carries_the_patient_name(authed):
    """DEMONSTRATES the reviewers' request: the diagnostic download was the one deliverable
    named only for its own category - `diagnostic-operative.pdf` - so in a folder of four files
    for one record it was the only one that did not say whose record it was, and two patients'
    bundles collided in a downloads directory.

    Asserted against the OTHER deliverables' own prefix rather than a hand-written string, so
    this fails if the bundle stops following the convention it was asked to join."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _put_header(client, doc_id, patient_first_name="Ada", patient_last_name="Lovelace")
    await _seed_titled_summary(doc_id, "JANE SMITH, M.D. ACME IMAGING. MRI OF THE SPINE.")
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={
            "categories": [_VALID_CATEGORY],
            "label": "diagnostic-operative",
            "coverHeading": _COVER_HEADING,
            "downloadName": "List of Diagnostic and Operative Reports",
        },
    )
    assert resp.status_code == 200, resp.text
    assert (
        "Lovelace_Ada_Medical_Records_List_of_Diagnostic_and_Operative_Reports.pdf"
        in resp.headers["content-disposition"]
    )


async def test_a_bundle_from_a_client_that_sends_no_download_name_keeps_the_old_filename(authed):
    """GUARD on the compatibility branch. `downloadName` is new, and a page served from a cached
    bundle during a rolling deploy sends the old body - which must keep working rather than
    producing a nameless file. Every other field in this payload has the same contract."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _put_header(client, doc_id, patient_first_name="Ada", patient_last_name="Lovelace")
    await _seed_titled_summary(doc_id, "JANE SMITH, M.D. ACME IMAGING. MRI OF THE SPINE.")
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "diagnostic-operative"},
    )
    assert resp.status_code == 200, resp.text
    assert "diagnostic-operative.pdf" in resp.headers["content-disposition"]


async def test_the_archive_names_its_bundle_like_its_other_three_members(authed):
    """The archive must hand over the file the button hands over, names included. Three of the
    four members already carried the patient name and the bundle did not, so one folder held
    `Lovelace_Ada_Medical_Records_summary.docx` beside a bare `diagnostic-operative.pdf`."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _put_header(client, doc_id, patient_first_name="Ada", patient_last_name="Lovelace")
    await _one_summary(doc_id)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export/zip",
        json={
            "bundles": [
                {
                    "label": "diagnostic-operative",
                    "categories": [_VALID_CATEGORY],
                    "downloadName": "List of Diagnostic and Operative Reports",
                }
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = archive.namelist()
    prefix = "Lovelace_Ada_Medical_Records"
    assert all(n.startswith(prefix) for n in names), names
    assert f"{prefix}_List_of_Diagnostic_and_Operative_Reports.pdf" in names


async def test_a_bundle_asking_for_no_cover_page_does_not_get_one(authed):
    """GUARD. Depositions was not asked for a list page, so it sends no heading and the download
    stays exactly the documents."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _seed_titled_summary(doc_id, "A DOE, M.D. SOME FACILITY. DEPOSITION TRANSCRIPT.")
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "depositions"},
    )
    assert resp.status_code == 200, resp.text
    assert "LIST OF" not in _pdf_text(resp.content)
    assert len(PdfReader(io.BytesIO(resp.content)).pages) == 2


async def test_the_copy_in_the_folder_carries_the_same_cover_page(authed):
    """The archive must hand over the file the button hands over - the defect this whole export
    path keeps rediscovering. One builder, so the cover cannot be on one and not the other."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _seed_titled_summary(
        doc_id, "JANE SMITH, M.D. ACME IMAGING CENTER. MRI OF THE CERVICAL SPINE."
    )
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export/zip",
        json={
            "patientName": "Synthetic Patient",
            "bundles": [
                {
                    "label": "diagnostic-operative",
                    "categories": [_VALID_CATEGORY],
                    "coverHeading": _COVER_HEADING,
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        member = archive.read("diagnostic-operative.pdf")
    assert _COVER_HEADING in _pdf_text(member)


async def test_a_record_with_nothing_to_list_gets_no_empty_table(authed):
    """GUARD. A bordered table of blank cells in front of the documents is worse than no cover
    page, so a record whose rows carry no dates and no titles skips it."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 2, "category": _VALID_CATEGORY, "include": True}]},
    )

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={
            "categories": [_VALID_CATEGORY],
            "label": "diagnostic-operative",
            "coverHeading": _COVER_HEADING,
        },
    )
    assert resp.status_code == 200, resp.text
    assert _COVER_HEADING not in _pdf_text(resp.content)


async def _one_summary(doc_id, user_id=None, name=None):
    """A record with one delivered summary, so the letter has something to close."""
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title="A REPORT",
                text="text",
                date="03/14/2026",
                row_start=1,
                row_end=1,
                row_category="1",
            )
        )
        if user_id is not None:
            session.query(User).filter(User.id == user_id).update({"name": name or ""})
        session.commit()


async def _rows(client, doc_id, rows):
    resp = await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    assert resp.status_code == 200, resp.text


async def test_the_memo_asks_for_nothing_the_record_already_holds(authed):
    """DEMONSTRATES the correction the reviewers' answer forced.

    A first version put a "Doctor (memo only)" box and a "Documents received on" box in the
    export dialog. Both were wrong: the doctor is already a dropdown on the review page (it
    picks the report's typeface) and the reviewer is already signed in. This posts a body
    carrying NEITHER and still gets an addressed, signed memo.
    """
    import docx as docxlib

    client, user_id = authed
    doc_id = await _upload(client, pages=8)
    await _put_header(client, doc_id, doctor="Pelton", attorney_name="Mitchell Garrett")
    await _one_summary(doc_id, user_id, "Jane Roe")
    await _rows(client, doc_id, [{"start": 1, "end": 8, "category": "1", "include": True}])

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export/memo",
        json={"patientName": "Pat", "lawfirm": "Acme LLP"},
    )
    assert resp.status_code == 200, resp.text
    assert "_memo.docx" in resp.headers["content-disposition"]

    text = [p.text for p in docxlib.Document(io.BytesIO(resp.content)).paragraphs if p.text.strip()]
    assert text[0] == "TO:\tDR. PELTON\u2019S OFFICE"
    assert text[1] == "FROM:\tJane Roe"
    assert any("from Mitchell Garrett, of Acme LLP" in t for t in text)
    assert text[-2] == "Jane Roe"


async def _letter_and_pdf_intros(client, doc_id):
    """The Labor Code paragraph as the Word letter and the linked PDF print it."""
    import docx as docxlib

    word = await _download(client, f"/api/documents/{doc_id}/export", json={})
    assert word.status_code == 200, word.text
    built = docxlib.Document(io.BytesIO(word.content))
    intro = next(p.text for p in built.paragraphs if p.text.startswith("I have received"))
    pdf = await _download(client, f"/api/documents/{doc_id}/export/pdf", json={})
    assert pdf.status_code == 200, pdf.text
    return intro, _pdf_text(pdf.content)


async def test_the_named_processor_is_credited_whoever_downloads(authed, monkeypatch):
    """DEMONSTRATES the senior reviewer's request of 2026-12-08: with REPORT_PROCESSOR_NAME set,
    the letter and the linked PDF credit that name with the record work even when another
    reviewer (here the signed-in "Jane Roe") downloads the record."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "report_processor_name", "  Sam Example  ")
    doc_id = await _upload(client, pages=8)
    await _one_summary(doc_id, user_id, "Jane Roe")

    intro, pdf_text = await _letter_and_pdf_intros(client, doc_id)
    assert "performed by Sam Example, Medical Record Processor." in intro
    assert "Jane Roe" not in intro
    assert "performed by Sam Example, Medical Record Processor." in pdf_text
    assert "Jane Roe" not in pdf_text


async def test_the_named_processor_stands_in_for_an_account_with_no_name(authed, monkeypatch):
    """DEMONSTRATES that the named processor keeps the Labor Code sentences on a record downloaded
    by an account with no display name - they name the processor, who has a name."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "report_processor_name", "Sam Example")
    doc_id = await _upload(client, pages=8)
    await _one_summary(doc_id, user_id, "")

    intro, pdf_text = await _letter_and_pdf_intros(client, doc_id)
    assert "performed by Sam Example, Medical Record Processor." in intro
    assert "4628" in pdf_text


async def test_without_a_named_processor_the_downloading_reviewer_is_credited(authed, monkeypatch):
    """GUARD. REPORT_PROCESSOR_NAME empty or blank (the default) leaves things as they were: the
    signed-in reviewer's display name, in both renderers."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "report_processor_name", "   ")
    doc_id = await _upload(client, pages=8)
    await _one_summary(doc_id, user_id, "Jane Roe")

    intro, pdf_text = await _letter_and_pdf_intros(client, doc_id)
    assert "performed by Jane Roe, Medical Record Processor." in intro
    assert "performed by Jane Roe, Medical Record Processor." in pdf_text


async def test_the_named_processor_carries_their_own_qualification(authed, monkeypatch):
    """DEMONSTRATES the senior reviewer's request of 2026-12-09: with REPORT_PROCESSOR_CREDENTIAL
    set beside the name, the letter and the linked PDF print that qualification after it."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "report_processor_name", "Sam Example")
    monkeypatch.setattr(get_settings(), "report_processor_credential", " Doctor of Examples ")
    doc_id = await _upload(client, pages=8)
    await _one_summary(doc_id, user_id, "Jane Roe")

    intro, pdf_text = await _letter_and_pdf_intros(client, doc_id)
    assert "performed by Sam Example, Doctor of Examples. I personally" in intro
    assert "Medical Record Processor" not in intro
    assert "performed by Sam Example, Doctor of Examples." in pdf_text


async def test_a_qualification_never_follows_the_downloading_reviewers_name(authed, monkeypatch):
    """GUARD: with no named processor the downloading account is credited, with the shared
    wording - one person's qualification must not follow another person's name."""
    client, user_id = authed
    monkeypatch.setattr(get_settings(), "report_processor_name", "")
    monkeypatch.setattr(get_settings(), "report_processor_credential", "Doctor of Examples")
    doc_id = await _upload(client, pages=8)
    await _one_summary(doc_id, user_id, "Jane Roe")

    intro, pdf_text = await _letter_and_pdf_intros(client, doc_id)
    assert "performed by Jane Roe, Medical Record Processor." in intro
    assert "Doctor of Examples" not in intro
    assert "performed by Jane Roe, Medical Record Processor." in pdf_text
    assert "Doctor of Examples" not in pdf_text


async def test_the_memo_is_signed_by_its_writer_not_the_named_processor(authed, monkeypatch):
    """GUARD. The setting names who did the record work in the letter; the memo's FROM line and
    signature stay the account that writes it."""
    import docx as docxlib

    client, user_id = authed
    monkeypatch.setattr(get_settings(), "report_processor_name", "Sam Example")
    doc_id = await _upload(client, pages=8)
    await _one_summary(doc_id, user_id, "Jane Roe")
    await _rows(client, doc_id, [{"start": 1, "end": 8, "category": "1", "include": True}])

    resp = await _download(client, f"/api/documents/{doc_id}/export/memo", json={})
    assert resp.status_code == 200, resp.text
    text = [p.text for p in docxlib.Document(io.BytesIO(resp.content)).paragraphs if p.text.strip()]
    assert "FROM:\tJane Roe" in text
    assert not any("Sam Example" in t for t in text)


async def test_the_memo_does_not_compare_the_cover_sheet_against_the_file(authed):
    """DEMONSTRATES the removal the reviewers asked for, through the ROUTE rather than the
    builder - the memo is a download, and that is where they read it.

    The header field holds 6 while the PDF is 8 pages long, so the two counts DIFFER. That is
    deliberate: it is the only shape that can tell a removed sentence from one that merely had
    nothing to compare, and it is the shape the memo used to report as "2 more than stated".

    The rows FIT inside the cover-sheet count on purpose, exactly as
    `test_the_letter_counts_the_pages_the_cover_sheet_states` does. Marking up all 8 would make
    `_pages_received` prefer the file - the guard against a mistyped figure - and the memo would
    then count 8, which is correct behaviour but a different thing from what this pins.
    """
    import docx as docxlib

    client, _ = authed
    doc_id = await _upload(client, pages=8)
    await _put_header(client, doc_id, pages_received="6")
    await _rows(client, doc_id, [{"start": 1, "end": 6, "category": "1", "include": True}])

    resp = await _download(client, f"/api/documents/{doc_id}/export/memo", json={})
    assert resp.status_code == 200, resp.text
    text = [p.text for p in docxlib.Document(io.BytesIO(resp.content)).paragraphs if p.text.strip()]
    assert not any("cover sheet" in t for t in text)
    assert not any("than stated" in t for t in text)
    # The memo still says what arrived - only the reconciliation went.
    assert any("6 pages of medical records" in t for t in text)


async def test_the_letter_counts_the_pages_the_cover_sheet_states(authed):
    """`pages_received` was STORED by the header work and read by nothing. The accounting is
    its first consumer, and it is the right one: the reviewers said the file's own length is
    the wrong number because pages are attached to it downstream. Measured against four human
    deliverables the file ran 311/309, 293/290, 244/241 and 229/226.
    """
    import docx as docxlib

    client, _ = authed
    doc_id = await _upload(client, pages=8)
    await _put_header(client, doc_id, pages_received="6")
    await _one_summary(doc_id)
    # The rows FIT inside the cover-sheet count on purpose. Marking up 8 pages of a record whose
    # cover sheet says 6 makes the closing sentence contradict itself, and `accounting_sentences`
    # now ships nothing at all rather than "exactly 8 pages were remarked upon" of 6 received.
    await _rows(client, doc_id, [{"start": 1, "end": 6, "category": "1", "include": True}])

    resp = await _download(client, f"/api/documents/{doc_id}/export", json={})
    assert resp.status_code == 200, resp.text
    text = [p.text for p in docxlib.Document(io.BytesIO(resp.content)).paragraphs if p.text.strip()]
    assert any(t.startswith("Of the 6 pages received") for t in text)


async def test_with_no_cover_sheet_figure_the_letter_falls_back_to_the_file(authed):
    """GUARD. `pages_received` is NULL until somebody types it, and on a record where nobody
    has the accounting must read exactly as it did before that field existed."""
    import docx as docxlib

    client, _ = authed
    doc_id = await _upload(client, pages=8)
    await _one_summary(doc_id)
    await _rows(client, doc_id, [{"start": 1, "end": 8, "category": "1", "include": True}])

    resp = await _download(client, f"/api/documents/{doc_id}/export", json={})
    assert resp.status_code == 200, resp.text
    text = [p.text for p in docxlib.Document(io.BytesIO(resp.content)).paragraphs if p.text.strip()]
    assert any(t.startswith("Of the 8 pages received") for t in text)


async def test_a_record_with_no_report_yet_still_has_a_memo(authed):
    """The two exports 409 without summaries; the memo does not. It reports what ARRIVED,
    which is answerable from the reviewer's rows alone - a record still being worked has a
    memo, it just does not have a report yet."""
    client, _ = authed
    doc_id = await _upload(client, pages=8)
    await _rows(client, doc_id, [{"start": 1, "end": 8, "category": "1", "include": True}])

    assert (await _download(client, f"/api/documents/{doc_id}/export", json={})).status_code == 409
    assert (
        await _download(client, f"/api/documents/{doc_id}/export/memo", json={})
    ).status_code == 200


async def test_the_zip_carries_the_same_memo_the_button_does(authed):
    """The memo joins the archive under the rule the other two follow: ONE builder, so the file in
    the folder is the file the button hands over rather than a second rendering.

    Compares `word/document.xml` - the document's CONTENT - not the two files byte for byte. A
    .docx is itself a zip and python-docx stamps each member with the current time to 2-second
    resolution, so whole-file equality holds only when both requests land in the same bucket; it
    passes alone and fails under load, which is a property of the machine rather than the code.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _rows(client, doc_id, [{"start": 1, "end": 4, "category": "1", "include": True}])
    fields = {"patientName": "Synthetic Patient", "lawfirm": "Example Law Firm"}

    single = await _download(client, f"/api/documents/{doc_id}/export/memo", json=fields)
    assert single.status_code == 200, single.text
    zipped = await _download(client, f"/api/documents/{doc_id}/export/zip", json=fields)
    assert zipped.status_code == 200, zipped.text

    with zipfile.ZipFile(io.BytesIO(zipped.content)) as archive:
        from_zip = archive.read("scan_memo.docx")
    with (
        zipfile.ZipFile(io.BytesIO(single.content)) as a,
        zipfile.ZipFile(io.BytesIO(from_zip)) as b,
    ):
        assert a.read("word/document.xml") == b.read("word/document.xml")


async def test_the_archive_counts_the_pages_the_cover_sheet_states(authed):
    """DEMONSTRATES the point of folding the memo in: one download carries it instead of it
    being a fourth click somebody forgets.

    Pinned on the COUNT rather than on the cover-sheet comparison the memo used to carry - that
    paragraph was removed at the reviewers' request, but which number the memo counts is the
    part that still matters. The header says 6 against a file of 8, and the memo follows the
    header, because the file's own length includes pages attached downstream."""
    client, _ = authed
    doc_id = await _upload(client, pages=8)
    await _put_header(client, doc_id, pages_received="6")
    await _one_summary(doc_id)
    await _rows(client, doc_id, [{"start": 1, "end": 6, "category": "1", "include": True}])

    resp = await _download(client, f"/api/documents/{doc_id}/export/zip", json={})
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        memo = archive.read("scan_memo.docx")

    import docx as docxlib

    text = [p.text for p in docxlib.Document(io.BytesIO(memo)).paragraphs if p.text.strip()]
    assert any("6 pages of medical records" in t for t in text)
    assert not any("8 pages of medical records" in t for t in text)
    assert not any("cover sheet" in t for t in text)


# ---------------------------------------------------------------------------------------------
# THE GUARD CLAUSES.
#
# Thirteen `raise`s in this router had never executed. They are its error semantics - what a
# reviewer gets when two things happen at once, when a summary index does not exist, when an upload
# carries nothing readable - and each is the branch a caller hits on a bad day. The success paths
# around them were already well covered, which is exactly how a gap like this survives: the file
# reads as tested.


def _seed_active_job(doc_id, kind="segment", state="running"):
    """Seed an IN-FLIGHT job, which is what every 409 guard in this router actually reads.

    `Document.active_job` is the first job whose state is queued, running or PAUSED - a paused
    summarize run still blocks. A test that seeds `state="done"` exercises none of these guards
    while looking exactly like one that does, which is why this helper exists rather than an
    inline `Job(...)`.
    """
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind=kind, state=state, model="m", prompt_version="1")
        session.add(job)
        session.commit()
        return job.id


def _audit_actions(doc_id):
    """Every audit action recorded against a document, in insertion order."""
    with get_sessionmaker()() as session:
        return [
            row.action
            for row in session.scalars(
                select(AuditLog).where(AuditLog.document_id == doc_id).order_by(AuditLog.id)
            )
        ]


async def _one_row(client, doc_id, category=None):
    """Store a single valid review row, which several guards below need to exist first."""
    resp = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 1, "category": category or _VALID_CATEGORY}]},
    )
    assert resp.status_code == 200, resp.text
    return resp


async def test_a_document_cannot_be_deleted_while_a_job_is_running(authed):
    """WHEN a job is in flight, THE SYSTEM SHALL refuse the delete with 409 and keep the record.

    Deleting mid-job would cascade rows out from under a running worker, and the worker would fail
    on rows that vanished rather than on anything a reviewer could act on.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_active_job(doc_id)

    resp = await client.delete(f"/api/documents/{doc_id}")

    assert resp.status_code == 409
    assert resp.json()["detail"] == _JOB_RUNNING_DETAIL
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 200, "the record was lost"


async def test_rows_cannot_be_stored_while_a_job_is_running(authed):
    """WHEN a job is in flight, THE SYSTEM SHALL refuse a row write with 409.

    A finishing segment job replaces the whole row set, so a write accepted here would be
    overwritten with no error at all - the reviewer's edit would simply disappear.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_active_job(doc_id)

    resp = await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}]},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == _JOB_RUNNING_DETAIL


async def test_summarize_start_carrying_rows_is_refused_while_a_job_is_running(authed):
    """WHEN a summarize start carries rows and a job is in flight, THE SYSTEM SHALL answer 409.

    Distinct from the guard above and reached by a different route: this one is the row-carrying
    variant of the start call, which stores before it enqueues.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_active_job(doc_id)

    resp = await client.post(
        f"/api/documents/{doc_id}/summarize/start",
        json={"rows": [{"start": 1, "end": 1, "category": _VALID_CATEGORY}]},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == _JOB_ALREADY_RUNNING_DETAIL


async def test_a_job_conflict_at_enqueue_answers_409(authed, monkeypatch):
    """IF the job service rejects the enqueue, THEN THE SYSTEM SHALL answer 409, not 500.

    The race the earlier guard cannot close: a second job can be created between that check and
    this enqueue, so the service's own uniqueness constraint is the real gate and this is where its
    refusal is translated for the caller.
    """
    client, _ = authed
    doc_id = await _upload(client)
    await _one_row(client, doc_id)

    def conflict(*_args, **_kwargs):
        raise JobConflict("a job is already running")

    monkeypatch.setattr(documents_api, "enqueue", conflict)

    resp = await client.post(
        f"/api/documents/{doc_id}/summarize/start", json={"skip_duplicate_check": True}
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == _JOB_ALREADY_RUNNING_DETAIL


async def test_a_summary_cannot_be_edited_while_summarization_rewrites_it(authed):
    """WHEN a SUMMARIZE job is in flight, THE SYSTEM SHALL refuse a summary edit with 409.

    Asserted against a segment job too, because this guard is deliberately narrower than the rest
    of the router's: only summarization rewrites these rows, so a segment run must NOT block an
    edit. A test of the 409 alone would pass against code that blocked on any job at all.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)

    _seed_active_job(doc_id, kind="summarize", state="running")
    blocked = await client.put(f"/api/documents/{doc_id}/summaries/0", json={"excluded": True})
    assert blocked.status_code == 409
    assert "rewriting" in blocked.json()["detail"]

    with get_sessionmaker()() as session:
        session.query(Job).filter(Job.document_id == doc_id, Job.state == "running").delete()
        session.commit()
    _seed_active_job(doc_id, kind="segment", state="running")
    allowed = await client.put(f"/api/documents/{doc_id}/summaries/0", json={"excluded": True})
    assert allowed.status_code == 200, "a segment job must not block a summary edit"


async def test_a_row_cannot_be_resummarized_while_any_job_is_running(authed):
    """WHEN any job is in flight, THE SYSTEM SHALL refuse a single-row re-draft with 409.

    Wider than the edit guard above on purpose: re-summarizing spends a model call and writes the
    same rows a running job may be writing, so any job blocks it, not only a summarize one.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)
    _seed_active_job(doc_id, kind="segment", state="running")

    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 409
    assert resp.json()["detail"] == _JOB_RUNNING_DETAIL


def _changed_during_the_call(change):
    """A summarize_row stand-in that runs ``change`` - a write from ANOTHER session, standing in for a
    summarize run - while the draft is being computed, then returns a fresh draft. That gap is where
    the race lives: the route's job check has already passed and the model call holds nothing."""
    draft = _fake_summarize()

    def fake(*args, **kwargs):
        change()
        return draft(*args, **kwargs)

    return fake


def _summary_texts(doc_id):
    """(idx, text) of the document's stored summaries, read from a fresh session."""
    with get_sessionmaker()() as session:
        summaries = session.scalars(
            select(Summary).where(Summary.document_id == doc_id).order_by(Summary.idx)
        )
        return [(s.idx, s.text) for s in summaries]


def _alter_summaries(doc_id, *, remove=False, move_to=None):
    """Remove the document's summaries, or move them to another index, as a summarize run does."""
    with get_sessionmaker()() as session:
        for summary in session.scalars(select(Summary).where(Summary.document_id == doc_id)):
            if remove:
                session.delete(summary)
            else:
                summary.idx = move_to
        session.commit()


async def test_a_redraft_does_not_write_over_a_run_that_started_while_it_computed(
    authed, monkeypatch
):
    """WHEN a summarize run starts while a re-draft's model call is in flight, THE SYSTEM SHALL
    refuse the re-draft with 409 and write nothing.

    The job check at the top of the route runs before the call, which takes seconds; a reviewer
    pressing Summarize in that gap started a run the re-draft could not see (live box, 2026-10-19).
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)
    start_a_run = partial(_seed_active_job, doc_id, kind="summarize")
    monkeypatch.setattr(documents_api, "summarize_row", _changed_during_the_call(start_a_run))

    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 409
    assert resp.json()["detail"] == _REDRAFT_STALE_DETAIL
    assert _summary_texts(doc_id) == [(0, "old text")]


async def test_a_redraft_whose_summary_was_removed_meanwhile_is_refused_not_a_500(
    authed, monkeypatch
):
    """WHEN the summary a re-draft was computed for is gone by the time the draft is ready, THE
    SYSTEM SHALL answer 409, not fail.

    The live case: duplicates resolved, then Summarize pressed while a re-draft computed; the run
    laid the summaries out again without that one, and the route's search for its row came back
    empty and raised (`min()` of nothing) - a 500 the reviewer could do nothing with.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)
    remove = partial(_alter_summaries, doc_id, remove=True)
    monkeypatch.setattr(documents_api, "summarize_row", _changed_during_the_call(remove))

    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 409
    assert resp.json()["detail"] == _REDRAFT_STALE_DETAIL
    assert _summary_texts(doc_id) == []


async def test_a_redraft_whose_summary_moved_meanwhile_is_refused(authed, monkeypatch):
    """WHEN a run renumbers the summary while its re-draft computes, THE SYSTEM SHALL answer 409.

    Writing anyway would place the draft at the index this request loaded - one the run had just
    given to something else."""
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)
    move = partial(_alter_summaries, doc_id, move_to=3)
    monkeypatch.setattr(documents_api, "summarize_row", _changed_during_the_call(move))

    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 409
    assert _summary_texts(doc_id) == [(3, "old text")]


async def test_a_redraft_still_lands_when_a_run_came_and_went_without_moving_it(
    authed, monkeypatch
):
    """GUARD: a run that started and FINISHED during the call, leaving the summary where it was,
    SHALL NOT block the re-draft - the check is about the summary moving, not about a run having
    happened. Passes before the fix too; it stops the fix over-refusing."""
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)
    finished_run = partial(_seed_active_job, doc_id, kind="summarize", state="done")
    monkeypatch.setattr(documents_api, "summarize_row", _changed_during_the_call(finished_run))

    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 200
    assert _summary_texts(doc_id) == [(0, "new body")]


async def test_a_bundle_larger_than_the_cap_is_refused(authed, monkeypatch):
    """WHEN more rows match than the cap allows, THE SYSTEM SHALL answer 409 and name the limit.

    The cap exists because a bundle summarizes synchronously inside the request: without it a wide
    category selection holds a worker for minutes and the client times out with no way to tell
    whether anything was written.

    The under-cap side is already covered by test_bundle_summarize_happy_path_returns_docx.
    """
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={
            "rows": [
                {"start": 1, "end": 1, "category": _VALID_CATEGORY},
                {"start": 2, "end": 2, "category": _VALID_CATEGORY},
                {"start": 3, "end": 3, "category": _VALID_CATEGORY},
            ]
        },
    )
    monkeypatch.setattr(get_settings(), "bundle_summarize_cap", 2)

    resp = await _download(
        client, f"/api/documents/{doc_id}/bundle/summarize", json={"categories": [_VALID_CATEGORY]}
    )

    assert resp.status_code == 409
    assert "2" in resp.json()["detail"], "the refusal does not tell the reviewer what the cap is"


async def test_editing_a_summary_that_does_not_exist_is_a_404(authed):
    """IF no summary exists at the index, THEN THE SYSTEM SHALL answer 404 rather than create one."""
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)

    resp = await client.put(f"/api/documents/{doc_id}/summaries/7", json={"excluded": True})

    assert resp.status_code == 404
    assert resp.json()["detail"] == _NOT_FOUND_DETAIL


async def test_resummarizing_a_summary_that_does_not_exist_is_a_404(authed):
    """IF no summary exists at the index, THEN re-summarize SHALL answer 404 and spend no model call.

    A separate arm from the edit route's 404 above, in a separate handler.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)

    resp = await client.post(f"/api/documents/{doc_id}/summaries/7/resummarize")

    assert resp.status_code == 404
    assert resp.json()["detail"] == _NOT_FOUND_DETAIL


async def test_an_upload_with_no_file_at_all_is_a_400(authed):
    """IF no PDF part is present, THEN THE SYSTEM SHALL answer 400 and create nothing.

    The part is optional in the signature so that this produces a stated 400 rather than FastAPI's
    generic 422 - the message is read by a reviewer, not by a developer.
    """
    client, _ = authed
    before = (await client.get("/api/documents")).json()

    resp = await client.post("/api/documents", data={"name": "no file here"})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "no PDF uploaded"
    assert (await client.get("/api/documents")).json() == before, "a row was created anyway"


async def test_an_aggregate_upload_carrying_no_files_is_a_400(authed):
    """IF the form carries no PDF parts, THEN aggregate SHALL answer 400 with a stated message.

    `pdfs` defaults to an empty list rather than being required, so this lands as a 400 the reviewer
    can read instead of FastAPI's generic 422.

    MEASURED WHILE WRITING THIS, and worth knowing before anyone tries to cover it: the handler's
    own `if f.filename` filter is NOT reachable over HTTP. A part with an empty filename is rejected
    by FastAPI's validation with a 422 before the handler runs, so the only way to reach an empty
    `sources` is an absent list. The filter is defensive, not a live branch.
    """
    client, _ = authed

    resp = await client.post("/api/documents/aggregate", data={"name": "nothing attached"})

    assert resp.status_code == 400
    assert resp.json()["detail"] == "no PDFs uploaded"


async def test_an_aggregate_upload_of_unreadable_files_is_a_400(authed):
    """IF nothing in the upload parses as a PDF, THEN aggregate SHALL answer 400.

    A different arm from the one above: the filenames are fine and the BYTES are not, so the merge
    runs and returns no records. Without this the caller would get a document with zero pages.
    """
    client, _ = authed

    resp = await client.post(
        "/api/documents/aggregate",
        files=[("pdfs", ("scan.pdf", b"not a pdf at all", "application/pdf"))],
    )

    assert resp.status_code == 400
    assert resp.json()["detail"] == "no readable PDFs uploaded"


async def test_an_upload_is_never_failed_by_a_job_conflict(authed, monkeypatch):
    """IF the classify enqueue conflicts, THEN the upload SHALL still succeed.

    A brand-new document cannot already have an active job, so a conflict here means something is
    wrong with the job service rather than with this upload - and failing the upload would lose the
    reviewer's file for a reason that has nothing to do with it. The auto-categorize job is a
    convenience; the stored record is not.
    """
    client, _ = authed

    def conflict(*_args, **_kwargs):
        raise JobConflict("a job is already running")

    monkeypatch.setattr(documents_api, "enqueue", conflict)

    resp = await client.post(
        "/api/documents/aggregate",
        files=[("pdfs", ("scan.pdf", _pdf_bytes(2), "application/pdf"))],
    )

    assert resp.status_code == 201, resp.text
    doc_id = resp.json()["id"]
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 200


async def test_a_stored_file_that_cannot_be_removed_does_not_strand_the_record(authed, monkeypatch):
    """IF os.remove raises, THEN the delete SHALL still succeed and the row SHALL be gone.

    The file may already be absent - a cleaned volume, a half-finished earlier delete. Refusing the
    delete would leave a record the reviewer cannot get rid of, pointing at a file that is not
    there. The opposite failure (a removal that silently stopped working) is caught by the
    full-cascade delete test above, which asserts the file is actually gone.
    """
    client, _ = authed
    doc_id = await _upload(client)

    def unremovable(_path):
        raise OSError("the volume went away")

    monkeypatch.setattr(documents_api.os, "remove", unremovable)

    resp = await client.delete(f"/api/documents/{doc_id}")

    assert resp.status_code == 200
    assert (await client.get(f"/api/documents/{doc_id}")).status_code == 404, "the row survived"
    assert "delete" in _audit_actions(doc_id)


def test_an_unmapped_pipeline_error_becomes_a_500_that_still_speaks_to_the_reviewer():
    """WHERE a pipeline error matches no mapped class, THE SYSTEM SHALL answer 500 with its message.

    The fallback matters more than the mapped cases: a new PipelineError subclass added later lands
    here by default, and the thing that must survive is `user_message` - the reviewer-facing text.
    Answering 500 with a raw exception string would put pipeline internals on their screen.
    """
    import json

    from app.errors import PipelineError

    class _NovelFailure(PipelineError):
        pass

    response = documents_api._pipeline_error_response(
        "doc-1", _NovelFailure("internal detail nobody should read")
    )

    assert response.status_code == 500
    assert json.loads(bytes(response.body))["error"] == _NovelFailure("x").user_message


async def test_a_pipeline_failure_during_resummarize_is_answered_not_raised(authed, monkeypatch):
    """IF the re-draft raises a PipelineError, THEN THE SYSTEM SHALL answer with its mapped status.

    The arm a reviewer meets most often - a page that will not OCR - and it must come back as the
    friendly message rather than a 500 carrying pipeline internals. `_pipeline_error_response` maps
    the class; this pins that re-summarize actually routes through it instead of letting the
    exception escape to the framework.
    """
    client, _ = authed
    doc_id = await _upload(client)
    _seed_summary(doc_id)

    def boom(*_args, **_kwargs):
        raise OcrUnavailableError("no tesseract")

    monkeypatch.setattr(documents_api, "summarize_row", boom)

    resp = await client.post(f"/api/documents/{doc_id}/summaries/0/resummarize")

    assert resp.status_code == 503
    assert "OCR" in resp.json()["error"], "the reviewer got a raw vendor error"


async def test_fetching_the_pdf_returns_it_and_records_the_view(authed):
    """WHEN an owner fetches the PDF, THE SYSTEM SHALL serve it and record one view_pdf audit row.

    The whole endpoint was untested apart from its 404. The audit row is the half that matters: this
    is the route that puts raw PHI on a screen, so the trail is the only record that it happened.
    """
    client, _ = authed
    doc_id = await _upload(client)

    resp = await client.get(f"/api/documents/{doc_id}/pdf")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.content.startswith(b"%PDF")
    assert _audit_actions(doc_id).count("view_pdf") == 1


async def test_the_source_pdf_is_never_cached(authed):
    """WHEN the source PDF is served, THE SYSTEM SHALL send Cache-Control: no-store.

    It is the patient record itself. The prepared-download route already refuses caching ("no
    browser or proxy cache may keep a copy"); this one did not, and reviewers work on shared
    remote-desktop hosts where a browser cache outlives the session.
    """
    client, _ = authed
    doc_id = await _upload(client)

    resp = await client.get(f"/api/documents/{doc_id}/pdf")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"


async def test_a_queue_outage_answers_503_with_a_sentence(authed, monkeypatch):
    """WHEN the job queue cannot be reached, THE SYSTEM SHALL answer a job-start route with 503
    and a sentence the page can show, not a bare 500.

    The route caught only JobConflict, so the dispatch failure surfaced as an unhandled 500 with no
    body, and the page could only say "Could not start identification."
    """
    client, _ = authed
    doc_id = await _upload(client, pages=2)

    def boom(*_a, **_kw):
        raise RuntimeError("redis is down")

    monkeypatch.setattr("app.worker.queues.queue_for", boom)

    resp = await client.post(f"/api/documents/{doc_id}/segment/start")

    assert resp.status_code == 503
    assert "queue" in resp.json()["detail"].lower()


async def test_setting_a_category_to_the_value_it_already_has_writes_no_audit_row(authed):
    """WHEN a category is set to its current value, THE SYSTEM SHALL write no audit row.

    The trail is read by a human looking for what a reviewer actually changed, so a row saying
    "1 -> 1" is worse than no row: it is noise that has to be read before it can be dismissed.
    Asserted in both directions - a real change must still be recorded, or this test would pass
    against code that had stopped auditing category changes altogether.
    """
    client, _ = authed
    doc_id = await _upload(client)
    await _one_row(client, doc_id)
    _seed_summary(doc_id, row_category=_VALID_CATEGORY)

    unchanged = await client.put(
        f"/api/documents/{doc_id}/summaries/0", json={"category": _VALID_CATEGORY}
    )
    assert unchanged.status_code == 200
    assert _audit_actions(doc_id).count("summary.category") == 0

    changed = await client.put(
        f"/api/documents/{doc_id}/summaries/0", json={"category": _OTHER_CATEGORY}
    )
    assert changed.status_code == 200
    assert _audit_actions(doc_id).count("summary.category") == 1, "a real change went unrecorded"


# --- Depositions download one file each, dated ------------------------------------------------
# The reviewers: "When we download the depos, if it could download them each separately and have
# them dated. IE: Deposition of <name> 12-04-25, Deposition of <name> 03-22-25."


def _patient(first="Ada", last="Lovelace"):
    return Document(patient_first_name=first, patient_last_name=last)


def test_a_bare_deposition_title_is_named_for_the_patient_and_dated():
    row = {"title": "Deposition", "date": "12/04/2025"}
    assert (
        _separate_filename(row, _patient(), "Deposition")
        == "Deposition of Ada Lovelace 12-04-25.pdf"
    )


def test_a_title_that_names_the_deponent_is_named_for_them_not_the_patient():
    """A deposition of a doctor is not the patient's. The title says whose it is, when it says."""
    row = {"title": "DEPOSITION OF JANE ROE", "date": "03/22/2025"}
    assert (
        _separate_filename(row, _patient(), "Deposition") == "Deposition of Jane Roe 03-22-25.pdf"
    )


@pytest.mark.parametrize(
    "title",
    ["Deposition Summary", "Deposition Transcript Volume 2", "DEPOSITION VOLUME II", "Depo"],
)
def test_a_word_that_describes_the_document_is_never_taken_for_a_name(title):
    """Only the words after "of" can be a name. Taking whatever was left once a few words were
    stripped named a file "Deposition of Summary" - in a document the client receives."""
    row = {"title": title, "date": "12/04/2025"}
    assert (
        _separate_filename(row, _patient(), "Deposition")
        == "Deposition of Ada Lovelace 12-04-25.pdf"
    )


def test_the_name_after_of_is_kept_whatever_comes_before_it():
    row = {"title": "Continued Deposition of John Doe", "date": "12/04/2025"}
    assert (
        _separate_filename(row, _patient(), "Deposition") == "Deposition of John Doe 12-04-25.pdf"
    )


def test_a_title_that_says_of_deposition_names_no_one_and_falls_back_to_the_patient():
    """A title seen on the test instance puts the name first: "<name> of Deposition". Nothing
    after "of" is a name there, so the patient is used rather than an empty "Deposition of"."""
    row = {"title": "Transcript of Deposition", "date": "12/04/2025"}
    assert (
        _separate_filename(row, _patient(), "Deposition")
        == "Deposition of Ada Lovelace 12-04-25.pdf"
    )


@pytest.mark.parametrize(
    ("title", "who"),
    [
        ("Transcript of the Deposition of John Doe", "John Doe"),
        ("Transcript of Deposition of John Doe", "John Doe"),
        ("TRANSCRIPT OF THE DEPOSITION OF JOHN DOE", "John Doe"),
        ("Deposition Transcript of John Doe", "John Doe"),
    ],
)
def test_a_second_of_before_the_name_is_not_read_as_part_of_it(title, who):
    """The first "of" can belong to "Transcript of", so reading after it named a file
    "Deposition of the of John Doe". The name follows the LAST "<kind> of" pair."""
    row = {"title": title, "date": "12/04/2025"}
    assert _separate_filename(row, _patient(), "Deposition") == f"Deposition of {who} 12-04-25.pdf"


def test_a_name_that_holds_an_of_is_kept_whole():
    """Guards against a "words after the last of" shortcut, which would give "Records"."""
    row = {"title": "Deposition of Custodian of Records", "date": "12/04/2025"}
    assert (
        _separate_filename(row, _patient(), "Deposition")
        == "Deposition of Custodian of Records 12-04-25.pdf"
    )


def test_an_of_that_follows_no_deposition_word_names_no_one():
    row = {"title": "Summary of Deposition", "date": "12/04/2025"}
    assert (
        _separate_filename(row, _patient(), "Deposition")
        == "Deposition of Ada Lovelace 12-04-25.pdf"
    )


def test_an_undated_deposition_is_named_without_a_date_not_with_a_placeholder():
    row = {"title": "Deposition", "date": "-"}
    assert _separate_filename(row, _patient(), "Deposition") == "Deposition of Ada Lovelace.pdf"


def test_a_record_with_no_patient_name_still_gets_a_usable_name():
    row = {"title": "Deposition", "date": "12/04/2025"}
    assert _separate_filename(row, _patient("", ""), "Deposition") == "Deposition 12-04-25.pdf"


def test_a_name_keeps_nothing_that_breaks_a_download_header():
    """The name goes into a quoted Content-Disposition value and onto a Windows disk."""
    row = {"title": 'DEPOSITION OF "JANE" ROE/SMITH', "date": "12/04/2025"}
    name = _separate_filename(row, _patient(), "Deposition")
    assert '"' not in name
    assert "/" not in name
    assert name.endswith(" 12-04-25.pdf")


# --- ...named for the deponent the SUMMARY title names --------------------------------------
# Reviewer feedback, 2026-12-03: a doctor's deposition downloaded as "Deposition of <the patient>".
# The row's title is what segmentation read off the first page - often the bare word "Deposition"
# or the case caption, which names the patient. "Could you make it so it grabs the proper name,
# such as in the summary title?"


def test_the_summary_title_names_the_deponent_where_the_row_title_names_the_patient():
    """DEMONSTRATES: the row read the caption, the summary read the deponent."""
    row = {"title": "DEPOSITION OF ADA LOVELACE", "date": "12/04/2025"}
    name = _separate_filename(row, _patient(), "Deposition", "DEPOSITION OF JANE ROE, M.D.")
    assert name == "Deposition of Jane Roe, M.D. 12-04-25.pdf"


def test_a_bare_row_title_takes_the_deponent_from_the_summary_title_not_the_patient():
    """DEMONSTRATES: the common shape - the row says only "Deposition"."""
    row = {"title": "Deposition", "date": "12/04/2025"}
    name = _separate_filename(row, _patient(), "Deposition", "DEPOSITION OF JOHN DOE")
    assert name == "Deposition of John Doe 12-04-25.pdf"


@pytest.mark.parametrize(
    ("summary_title", "who"),
    [
        ("DEPOSITION OF JOHN DOE, VOLUME II", "John Doe, Volume II"),
        ("DEPOSITION OF JOHN DOE, MD", "John Doe, MD"),
        ("DEPOSITION OF JOHN DOE, PH.D.", "John Doe, Ph.D."),
        ("DEPOSITION OF DR. JOHN DOE", "Dr. John Doe"),
        ("DEPOSITION OF JOHN DOE JR., VOLUME IV", "John Doe Jr., Volume IV"),
        ("DEPOSITION OF MARY O'BRIEN-SMITH", "Mary O'Brien-Smith"),
    ],
)
def test_a_name_in_capitals_keeps_its_numerals_and_credentials(summary_title, who):
    """A summary title in capitals carries a volume and a credential, which `str.title()` over the
    whole name wrote "Volume Ii" and "Md"."""
    row = {"title": "Deposition", "date": "12/04/2025"}
    name = _separate_filename(row, _patient(), "Deposition", summary_title)
    assert name == f"Deposition of {who} 12-04-25.pdf"


def test_a_summary_title_a_reviewer_typed_in_mixed_case_is_kept_as_written():
    row = {"title": "Deposition", "date": "12/04/2025"}
    name = _separate_filename(row, _patient(), "Deposition", "Deposition of Dr. Jane deRoe")
    assert name == "Deposition of Dr. Jane deRoe 12-04-25.pdf"


@pytest.mark.parametrize("summary_title", ["", "DEPOSITION TRANSCRIPT", "-"])
def test_a_summary_title_that_names_no_one_falls_back_to_the_row_title(summary_title):
    """GUARD: a summary title with no name after "of" is no better than none."""
    row = {"title": "Deposition of Jane Roe", "date": "12/04/2025"}
    name = _separate_filename(row, _patient(), "Deposition", summary_title)
    assert name == "Deposition of Jane Roe 12-04-25.pdf"


async def _two_depositions(client, doc_id, *, second_date="03/22/2025"):
    await _put_header(client, doc_id, patient_first_name="Ada", patient_last_name="Lovelace")
    rows = [
        {
            "start": 1,
            "end": 2,
            "category": _VALID_CATEGORY,
            "title": "Deposition",
            "date": "12/04/2025",
            "include": True,
        },
        {
            "start": 3,
            "end": 4,
            "category": _VALID_CATEGORY,
            "title": "Deposition",
            "date": second_date,
            "include": True,
        },
    ]
    resp = await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    assert resp.status_code == 200, resp.text


async def test_the_zip_carries_each_deposition_as_its_own_dated_file(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export/zip",
        json={
            "bundles": [
                {
                    "label": "depositions",
                    "categories": [_VALID_CATEGORY],
                    "downloadName": "Depositions",
                    "separateAs": "Deposition",
                }
            ]
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = archive.namelist()
        first = archive.read("Deposition of Ada Lovelace 12-04-25.pdf")
        second = archive.read("Deposition of Ada Lovelace 03-22-25.pdf")
    assert first.startswith(b"%PDF")
    assert second.startswith(b"%PDF")
    # ...and no combined file beside them.
    assert not any(n.endswith("_Depositions.pdf") for n in names), names


async def test_each_separate_deposition_holds_only_its_own_pages(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "depositions", "separateAs": "Deposition"},
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        pages = {n: len(PdfReader(io.BytesIO(archive.read(n))).pages) for n in archive.namelist()}
    assert pages == {
        "Deposition of Ada Lovelace 12-04-25.pdf": 2,
        "Deposition of Ada Lovelace 03-22-25.pdf": 2,
    }


async def test_the_depositions_button_hands_over_a_zip_when_there_are_several(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={
            "categories": [_VALID_CATEGORY],
            "label": "depositions",
            "downloadName": "Depositions",
            "separateAs": "Deposition",
        },
    )
    assert resp.status_code == 200, resp.text
    assert "Lovelace_Ada_Medical_Records_Depositions.zip" in resp.headers["content-disposition"]


async def test_the_depositions_button_hands_over_the_pdf_itself_when_there_is_one(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _one_summary(doc_id)
    await _put_header(client, doc_id, patient_first_name="Ada", patient_last_name="Lovelace")
    row = {
        "start": 1,
        "end": 2,
        "category": _VALID_CATEGORY,
        "title": "Deposition",
        "date": "12/04/2025",
        "include": True,
    }
    await client.put(f"/api/documents/{doc_id}/rows", json={"rows": [row]})

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "depositions", "separateAs": "Deposition"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.content.startswith(b"%PDF")
    assert "Deposition of Ada Lovelace 12-04-25.pdf" in resp.headers["content-disposition"]


async def test_two_depositions_that_would_share_a_name_do_not_overwrite_each_other(authed):
    """Two undated transcripts of one person come out with one name; a zip holding two entries of
    the same name silently keeps only one when unpacked."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id, second_date="12/04/2025")

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "depositions", "separateAs": "Deposition"},
    )
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        names = archive.namelist()
    assert names == [
        "Deposition of Ada Lovelace 12-04-25.pdf",
        "Deposition of Ada Lovelace 12-04-25 (2).pdf",
    ]


def _deposition_summary(doc_id, pages, title, *, edited_title=None, excluded=False, part=0, idx=1):
    """A summary of the deposition on ``pages``, titled ``title`` (category 9, as delivered)."""
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=idx,
                part=part,
                title=title,
                edited_title=edited_title,
                text="text",
                date="12/04/2025",
                excluded=excluded,
                row_start=pages[0],
                row_end=pages[1],
                row_category="9",
            )
        )
        session.commit()


async def _separate_names(client, doc_id):
    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "depositions", "separateAs": "Deposition"},
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        return archive.namelist()


async def test_each_deposition_file_is_named_for_the_deponent_its_summary_names(authed):
    """DEMONSTRATES end to end: the first deposition has a summary naming a doctor, the second has
    none yet and keeps the old rule (its row's bare title -> the patient)."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)
    _deposition_summary(doc_id, (1, 2), "[ManualCheck] DEPOSITION OF JOHN DOE, M.D. (Pages 1-2)")

    assert await _separate_names(client, doc_id) == [
        "Deposition of John Doe, M.D. 12-04-25.pdf",
        "Deposition of Ada Lovelace 03-22-25.pdf",
    ]


async def test_the_file_name_follows_the_title_the_summaries_tab_shows(authed):
    """A title stored before the deposition rule ran on past the name, into the reporter and her
    licence; the tab and the letter show "DEPOSITION OF <NAME>", and so does the file."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)
    stored = "DEPOSITION OF JOHN DOE TAKEN BEFORE JANE ROE, CSR NO. 1234"
    _deposition_summary(doc_id, (3, 4), stored)

    assert await _separate_names(client, doc_id) == [
        "Deposition of Ada Lovelace 12-04-25.pdf",
        "Deposition of John Doe 03-22-25.pdf",
    ]


async def test_a_title_the_reviewer_corrected_names_the_file(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)
    _deposition_summary(
        doc_id, (1, 2), "DEPOSITION OF JOHN DOE", edited_title="DEPOSITION OF MARY MAJOR"
    )

    assert (await _separate_names(client, doc_id))[0] == "Deposition of Mary Major 12-04-25.pdf"


async def test_a_summary_left_out_of_the_export_still_names_its_deponent(authed):
    """Leaving the summary out of the letter does not change whose deposition the pages are."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)
    _deposition_summary(doc_id, (3, 4), "DEPOSITION OF MARY MAJOR", excluded=True)

    assert (await _separate_names(client, doc_id))[1] == "Deposition of Mary Major 03-22-25.pdf"


async def test_a_delivered_summary_names_the_file_before_one_left_out(authed):
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)
    _deposition_summary(doc_id, (1, 2), "DEPOSITION OF MARY MAJOR", excluded=True, idx=1)
    _deposition_summary(doc_id, (1, 2), "DEPOSITION OF JOHN DOE", part=1, idx=2)

    assert (await _separate_names(client, doc_id))[0] == "Deposition of John Doe 12-04-25.pdf"


async def test_a_summary_of_other_pages_never_names_a_deposition(authed):
    """GUARD: a summary binds to its row by the exact page range. One that starts on the same page
    but ends elsewhere is another document (or a stale range) and says nothing about this one."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)
    _deposition_summary(doc_id, (1, 1), "DEPOSITION OF JOHN DOE", idx=1)
    _deposition_summary(doc_id, (3, 5), "DEPOSITION OF MARY MAJOR", idx=2)

    assert await _separate_names(client, doc_id) == [
        "Deposition of Ada Lovelace 12-04-25.pdf",
        "Deposition of Ada Lovelace 03-22-25.pdf",
    ]


async def test_a_bundle_that_does_not_ask_to_separate_is_still_one_combined_pdf(authed):
    """GUARD: Diagnostic & Operative sends no `separateAs` and must keep its single PDF."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await _one_summary(doc_id)
    await _two_depositions(client, doc_id)

    resp = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "label": "diagnostic-operative"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.content.startswith(b"%PDF")
    assert len(PdfReader(io.BytesIO(resp.content)).pages) == 4


async def _three_rows_page_3_unticked(client):
    doc_id = await _upload(client, pages=3)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": p, "end": p, "category": _VALID_CATEGORY} for p in (1, 2, 3)]},
    )
    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.start)
        ).all()
        for row in rows:
            row.include = row.start != 3
        session.commit()
    return doc_id


async def test_a_summarized_only_bundle_leaves_out_an_unticked_document(authed):
    """WHEN a bundle asks for summarized documents only, an unticked one is not in its PDF.

    Reviewer feedback, 2026-10-01: the diagnostic list "is still including files that we unchecked
    (due to being duplicates)". On the live box 121 of 126 such rows were unticked by hand, in no
    duplicate group, so the duplicate fields alone cannot leave them out."""
    client, _ = authed
    doc_id = await _three_rows_page_3_unticked(client)

    got = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "summarizedOnly": True},
    )

    from pypdf import PdfReader

    assert got.status_code == 200
    assert len(PdfReader(io.BytesIO(got.content)).pages) == 2


async def test_a_bundle_that_does_not_ask_keeps_an_unticked_document(authed):
    """GUARD: without the flag the old rule holds. Depositions rely on it - a migration unticked
    that whole category on older records, so filtering on the tick would empty that bundle."""
    client, _ = authed
    doc_id = await _three_rows_page_3_unticked(client)

    got = await _download(
        client, f"/api/documents/{doc_id}/bundle/pdf", json={"categories": [_VALID_CATEGORY]}
    )

    from pypdf import PdfReader

    assert got.status_code == 200
    assert len(PdfReader(io.BytesIO(got.content)).pages) == 3


async def test_a_summarized_only_bundle_with_nothing_ticked_says_so(authed):
    """Every match unticked is its own 409, naming the reason. "No matching documents" would send
    the reviewer looking for documents that are right there on screen, unticked."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": p, "end": p, "category": _VALID_CATEGORY} for p in (1, 2)]},
    )
    _set_include(doc_id, False)

    got = await client.post(
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "summarizedOnly": True},
    )

    assert got.status_code == 409
    assert "ticked for summary" in got.json()["detail"]


def test_matched_rows_drops_an_unticked_row_only_when_asked():
    from app.services import bundles

    rows = [
        {"start": 1, "category": "3", "include": True},
        {"start": 2, "category": "3", "include": False},
        {"start": 3, "category": "8", "include": True},
        {"start": 4, "category": "9", "include": False},
    ]
    assert [r["start"] for r in bundles.matched_rows(rows, ["3", "8"])] == [1, 2, 3]
    assert [r["start"] for r in bundles.matched_rows(rows, ["3", "8"], summarized_only=True)] == [
        1,
        3,
    ]
    assert [r["start"] for r in bundles.matched_rows(rows, ["9"])] == [4]


# --- a document left out of the export on the Summaries tab (2026-11-13) -------------------------


def _summaries_on(doc_id, spans):
    """One stored summary per ``(start, end, excluded)``, as a summarize run leaves them; a page
    given twice is one page written as two visits."""
    with get_sessionmaker()() as session:
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        for idx, (start, end, excluded) in enumerate(spans):
            session.add(
                Summary(
                    document_id=doc_id,
                    job_id=job.id,
                    idx=idx,
                    part=sum(1 for s, e, _ in spans[:idx] if (s, e) == (start, end)),
                    title="A REPORT",
                    text="text",
                    date="03/14/2026",
                    row_start=start,
                    row_end=end,
                    row_category=_VALID_CATEGORY,
                    excluded=excluded,
                )
            )
        session.commit()


async def _three_ticked_rows(client, spans):
    """Pages 1-3 as three ticked documents, summarized as ``spans`` say."""
    doc_id = await _upload(client, pages=3)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": p, "end": p, "category": _VALID_CATEGORY} for p in (1, 2, 3)]},
    )
    _set_include(doc_id, True)
    _summaries_on(doc_id, spans)
    return doc_id


async def _bundle_pages(client, doc_id, **spec) -> int:
    got = await _download(
        client,
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], **spec},
    )
    assert got.status_code == 200, got.text
    return len(PdfReader(io.BytesIO(got.content)).pages)


async def test_a_summarized_only_bundle_leaves_out_a_document_left_out_of_the_export(authed):
    """DEMONSTRATES the reviewers' 2026-11-13 request: "make it so Depos or Diagnostics that are
    unticked are not being exported in the Depo and Diagnostics PDFs". Unticked on the Summaries
    tab, the document's row stays ticked, and the bundle took it."""
    client, _ = authed
    doc_id = await _three_ticked_rows(client, [(1, 1, False), (2, 2, False), (3, 3, True)])
    assert await _bundle_pages(client, doc_id, summarizedOnly=True) == 2


async def test_the_zip_s_bundle_leaves_it_out_too(authed):
    """DEMONSTRATES the same for the bundle the export zip carries (`_bundle_members`)."""
    client, _ = authed
    doc_id = await _three_ticked_rows(client, [(1, 1, False), (2, 2, True), (3, 3, False)])
    resp = await _download(
        client,
        f"/api/documents/{doc_id}/export/zip",
        json={
            "patientName": "Synthetic Patient",
            "bundles": [
                {
                    "label": "Diagnostic & Operative",
                    "categories": [_VALID_CATEGORY],
                    "summarizedOnly": True,
                }
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as archive:
        bundle = archive.read("diagnostic-operative.pdf")
    assert len(PdfReader(io.BytesIO(bundle)).pages) == 2


async def test_a_page_with_one_visit_still_in_the_export_stays_in_the_bundle(authed):
    """GUARD: a page written as several visits is left out only when every visit is."""
    client, _ = authed
    doc_id = await _three_ticked_rows(
        client, [(1, 1, False), (2, 2, False), (3, 3, True), (3, 3, False)]
    )
    assert await _bundle_pages(client, doc_id, summarizedOnly=True) == 3


async def test_a_bundle_that_does_not_ask_keeps_a_document_left_out_of_the_export(authed):
    """GUARD: without `summarizedOnly` the bundle is every document of its categories, as before."""
    client, _ = authed
    doc_id = await _three_ticked_rows(client, [(1, 1, False), (2, 2, False), (3, 3, True)])
    assert await _bundle_pages(client, doc_id) == 3


async def test_a_bundle_whose_every_document_is_left_out_says_so(authed):
    client, _ = authed
    doc_id = await _three_ticked_rows(client, [(1, 1, True), (2, 2, True), (3, 3, True)])
    got = await client.post(
        f"/api/documents/{doc_id}/bundle/pdf",
        json={"categories": [_VALID_CATEGORY], "summarizedOnly": True},
    )
    assert got.status_code == 409
    assert got.json()["detail"] == (
        "none of the matching documents is ticked for summary and in the export"
    )


async def test_the_record_marks_a_row_whose_summaries_are_all_left_out(authed):
    """DEMONSTRATES the flag the bundle page lists by: on the row whose every summary is out of the
    export, and on no other - a row with a kept visit, a kept summary, or none at all."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    await client.put(
        f"/api/documents/{doc_id}/rows",
        json={"rows": [{"start": p, "end": p, "category": _VALID_CATEGORY} for p in (1, 2, 3, 4)]},
    )
    _summaries_on(doc_id, [(1, 1, False), (2, 2, True), (3, 3, True), (3, 3, False)])
    rows = (await client.get(f"/api/documents/{doc_id}")).json()["rows"]
    assert [row.get("left_out_of_export", False) for row in rows] == [False, True, False, False]


def test_left_out_spans_and_matched_rows():
    from app.services import bundles

    spans = bundles.left_out_spans([(1, 1, False), (2, 3, True), (4, 4, True), (4, 4, False)])
    assert spans == {(2, 3)}
    # A split page's visits in either order: one still in the export keeps the page.
    assert bundles.left_out_spans([(4, 4, False), (4, 4, True)]) == set()
    assert bundles.left_out_spans([(4, 4, True), (4, 4, True)]) == {(4, 4)}
    rows = [
        {"start": 1, "end": 1, "category": "3", "include": True},
        {"start": 2, "end": 3, "category": "3", "include": True},
        {"start": 4, "end": 4, "category": "3", "include": True},
    ]
    picked = bundles.matched_rows(rows, ["3"], summarized_only=True, left_out=spans)
    assert [r["start"] for r in picked] == [1, 4]
    assert len(bundles.matched_rows(rows, ["3"], left_out=spans)) == 3


_SURNAME_FIRST_TITLE = (
    "[ManualCheck] DOE, JANE, M.D. KAISER PERMANENTE FONTANA. OFFICE VISIT. (Pages 3-5)"
)


def _titled_summary(**over):
    fields = dict(
        document_id="d",
        job_id=1,
        idx=0,
        title=_SURNAME_FIRST_TITLE,
        text="body",
        row_start=3,
        row_end=5,
        row_category="1",
        date="01/02/2026",
    )
    fields.update(over)
    return Summary(**fields)


def test_the_summaries_tab_and_the_export_show_a_stored_title_tidied():
    """A title stored before the name-order and health-system rules reads tidy on the Summaries tab
    and in the Word letter alike, with no re-run (reviewer feedback, 2026-10-01)."""
    from app.api.documents import _export_entry, _summary_response

    summary = _titled_summary()
    shown = _summary_response(Document(review_rows=[]), summary)["summaryTitle"]
    assert shown == "[ManualCheck] JANE DOE, M.D. KAISER PERMANENTE. OFFICE VISIT. (Pages 3-5)"
    assert (
        _export_entry(summary)["summaryTitle"] == "JANE DOE, M.D. KAISER PERMANENTE. OFFICE VISIT."
    )


def test_a_reviewer_typed_title_is_shown_and_exported_as_typed():
    from app.api.documents import _export_entry, _summary_response

    typed = "DOE, JANE, M.D. KAISER PERMANENTE FONTANA. OFFICE VISIT."
    summary = _titled_summary(edited_title=typed)
    assert _summary_response(Document(review_rows=[]), summary)["summaryTitle"] == typed
    assert _export_entry(summary)["summaryTitle"] == typed


_STORED_APPLICATION = (
    "[ManualCheck] JANE DOE, ATTORNEY. STATE OF CALIFORNIA DIVISION OF WORKERS' COMPENSATION "
    "WORKERS' COMPENSATION APPEALS BOARD. APPLICATION FOR ADJUDICATION OF CLAIM. (Pages 3-5)"
)


def test_a_stored_application_is_shown_and_exported_without_the_agency_or_the_board():
    """The category-7 rule ran at generation only, so a title stored before it shipped kept the
    agency on this tab and in every deliverable (reviewer feedback, 2026-10-09)."""
    from app.api.documents import _export_entry, _summary_response

    summary = _titled_summary(title=_STORED_APPLICATION, row_category="7")
    shown = _summary_response(Document(review_rows=[]), summary)["summaryTitle"]
    assert shown == (
        "[ManualCheck] JANE DOE, ATTORNEY. APPLICATION FOR ADJUDICATION OF CLAIM. (Pages 3-5)"
    )
    exported = _export_entry(summary)["summaryTitle"]
    assert exported == "JANE DOE, ATTORNEY. APPLICATION FOR ADJUDICATION OF CLAIM."


def test_the_agency_rule_follows_the_category_the_summary_was_written_under():
    """GUARD: outside category 7 the same words are left alone, as at generation."""
    from app.api.documents import _export_entry

    summary = _titled_summary(title=_STORED_APPLICATION, row_category="1")
    assert "APPEALS BOARD" in _export_entry(summary)["summaryTitle"]


def test_a_reviewer_typed_application_title_is_shown_and_exported_as_typed():
    from app.api.documents import _export_entry, _summary_response

    typed = "WORKERS' COMPENSATION APPEALS BOARD. APPLICATION FOR ADJUDICATION OF CLAIM."
    summary = _titled_summary(title=_STORED_APPLICATION, row_category="7", edited_title=typed)
    assert _summary_response(Document(review_rows=[]), summary)["summaryTitle"] == typed
    assert _export_entry(summary)["summaryTitle"] == typed


def test_a_stored_title_naming_the_authors_own_practice_is_shown_and_exported_without_it():
    from app.api.documents import _export_entry, _summary_response

    stored = "[ManualCheck] JOHN SMITH, M.D. JOHN SMITH MD, INC. OFFICE VISIT. (Pages 3-5)"
    summary = _titled_summary(title=stored)
    shown = _summary_response(Document(review_rows=[]), summary)["summaryTitle"]
    assert shown == "[ManualCheck] JOHN SMITH, M.D. OFFICE VISIT. (Pages 3-5)"
    assert _export_entry(summary)["summaryTitle"] == "JOHN SMITH, M.D. OFFICE VISIT."


# The Summaries tab runs the export's record-level title passes (reviewer feedback, 2026-10-13: one
# clinic and one doctor's PR-2s were each named three ways in one record, read off this tab).
_PR2_NAME = "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT (PR-2)"


def _record_of(*summaries):
    return Document(review_rows=[], summaries=list(summaries))


def test_the_summaries_tab_names_one_clinic_and_one_pr2_across_the_record():
    """DEMONSTRATES: the record-level passes ran at export only, so the tab showed every variant."""
    from app.api.documents import _summary_response, _tab_titles

    ptp = _titled_summary(
        idx=0,
        title="[ManualCheck] JANE ROE, M.D. CONCENTRA OCCUPATIONAL MEDICAL CENTER. "
        "PRIMARY TREATING PHYSICIAN'S PROGRESS REPORT. (Pages 3-5)",
    )
    bare = _titled_summary(
        idx=1,
        title="JANE ROE, M.D. CONCENTRA. PROGRESS REPORT. (Pages 6-8)",
        row_start=6,
        row_end=8,
    )
    xray = _titled_summary(
        idx=2,
        title="JOHN DOE, M.D. CMC - SPRINGFIELD. X-RAY OF THE CHEST. "
        "[Diagnostic Study] (Pages 9-9)",
        row_category="3",
        row_start=9,
        row_end=9,
    )
    document = _record_of(ptp, bare, xray)
    titles = _tab_titles(document)
    shown = [_summary_response(document, s, titles)["summaryTitle"] for s in (ptp, bare, xray)]
    assert shown == [
        f"[ManualCheck] JANE ROE, M.D. CONCENTRA. {_PR2_NAME}. (Pages 3-5)",
        f"JANE ROE, M.D. CONCENTRA. {_PR2_NAME}. (Pages 6-8)",
        "JOHN DOE, M.D. CONCENTRA. X-RAY OF THE CHEST. [Diagnostic Study] (Pages 9-9)",
    ]
    # a single-summary response (an edit, a re-draft) replaces the cached item, so it must carry
    # the title the list did
    assert _summary_response(document, bare)["summaryTitle"] == shown[1]


def test_an_excluded_summary_does_not_vote_on_the_record_s_names():
    """GUARD: the tab runs over the summaries the export ships, as the export does - an excluded
    summary keeps its own tidied title and names nothing for the others."""
    from app.api.documents import _summary_response

    excluded = _titled_summary(
        idx=0, title="JANE ROE, M.D. CONCENTRA MEDICAL CENTERS. OFFICE VISIT.", excluded=True
    )
    xray = _titled_summary(
        idx=1, title="JOHN DOE, M.D. CMC - SPRINGFIELD. X-RAY.", row_category="3"
    )
    document = _record_of(excluded, xray)
    # CMC stays CMC: the only title naming Concentra is left out. Its site after the dash goes
    # (`without_dashes`).
    assert _summary_response(document, xray)["summaryTitle"] == "JOHN DOE, M.D. CMC. X-RAY."
    assert _summary_response(document, excluded)["summaryTitle"] == (
        "JANE ROE, M.D. CONCENTRA. OFFICE VISIT."
    )


def test_a_reviewer_typed_title_on_the_tab_is_kept_and_still_names_the_clinic():
    from app.api.documents import _summary_response

    typed = "JANE ROE, M.D. CONCENTRA. OFFICE VISIT."
    edited = _titled_summary(idx=0, title="anything", edited_title=typed)
    xray = _titled_summary(
        idx=1, title="JOHN DOE, M.D. CMC - SPRINGFIELD. X-RAY.", row_category="3"
    )
    document = _record_of(edited, xray)
    assert _summary_response(document, edited)["summaryTitle"] == typed
    assert _summary_response(document, xray)["summaryTitle"] == "JOHN DOE, M.D. CONCENTRA. X-RAY."


# --- One entry per date (Kaiser / hospital records), the senior reviewer's answer of 2026-10-30 ---
def _dated(start, end, category="1", title="Progress Note", date="03/02/2026"):
    return {"start": start, "end": end, "category": category, "title": title, "date": date}


def _stored_rows(doc_id):
    with get_sessionmaker()() as session:
        rows = session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == doc_id).order_by(ReviewRow.idx)
        ).all()
        return [(r.start, r.end, r.category, r.include, r.method) for r in rows]


async def test_one_entry_per_date_merges_the_rows_and_marks_the_record(authed):
    """DEMONSTRATES the action: neighbouring same-date rows made one progress note, a lab unticked,
    a study left alone, the record marked for the letter, and one audit row with the counts."""
    client, _ = authed
    doc_id = await _upload(client, pages=6)
    rows = [
        _dated(1, 1, category="100", title="Facesheet"),
        _dated(2, 3),
        _dated(4, 4, category="3", title="Chest X-Ray"),
        _dated(5, 5, category="14", title="CBC"),
        _dated(6, 6, date="03/03/2026"),
    ]
    # The client's CURRENT rows go with the request, so an edit still waiting for its autosave is
    # part of what is merged rather than written back over it later.
    resp = await client.post(
        f"/api/documents/{doc_id}/rows/one-entry-per-date", json={"rows": rows}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["runs"], body["rows_folded"], body["labs_unticked"]) == (1, 1, 1)
    assert [(r["start"], r["end"], r["category"], r["include"]) for r in body["rows"]] == [
        (1, 3, "1", True),
        (4, 4, "3", True),
        (5, 5, "14", False),
        (6, 6, "1", True),
    ]
    assert [row[:4] for row in _stored_rows(doc_id)] == [
        (1, 3, "1", True),
        (4, 4, "3", True),
        (5, 5, "14", False),
        (6, 6, "1", True),
    ]
    assert (await client.get(f"/api/documents/{doc_id}")).json()["one_entry_per_date"] is True
    with get_sessionmaker()() as session:
        details = session.scalars(
            select(AuditLog.detail).where(
                AuditLog.document_id == doc_id, AuditLog.action == "rows.one_entry_per_date"
            )
        ).all()
    assert details == ["rows 5->4 (runs 1, labs unticked 1)"]


async def test_one_entry_per_date_stores_through_the_hand_merge_save(authed):
    """GUARD: the merge is stored the way a reviewer's hand merge is (`_store_rows`): a row whose
    pages did not change keeps what the server owns, and the merged row starts fresh."""
    client, _ = authed
    doc_id = await _upload(client, pages=4)
    rows = [_dated(1, 1), _dated(2, 2), _dated(3, 4, category="3", title="MRI")]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    _set_method(doc_id, "rules", 1, 1)
    _set_method(doc_id, "llm+embedding", 3, 4)

    resp = await client.post(
        f"/api/documents/{doc_id}/rows/one-entry-per-date", json={"rows": rows}
    )

    assert resp.status_code == 200, resp.text
    assert [(row[0], row[1], row[4]) for row in _stored_rows(doc_id)] == [
        (1, 2, None),
        (3, 4, "llm+embedding"),
    ]


async def test_an_ordinary_record_is_never_marked_without_the_action(authed):
    """GUARD: neither rule applies to a record nobody chose it for - its rows save as sent and its
    letter keeps the ordinary fold."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    rows = [_dated(1, 1), _dated(2, 2, category="14", title="CBC")]
    assert (
        await client.put(f"/api/documents/{doc_id}/rows", json={"rows": rows})
    ).status_code == 200
    assert (await client.get(f"/api/documents/{doc_id}")).json()["one_entry_per_date"] is False
    assert [row[:4] for row in _stored_rows(doc_id)] == [
        (1, 1, "1", True),
        (2, 2, "14", True),
    ]


async def test_one_entry_per_date_is_refused_while_a_job_runs(authed):
    """GUARD: a finishing segment job would replace the merge; a summarize job is reading the
    rows. Nothing is merged and the record is not marked."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _one_row(client, doc_id)
    _seed_active_job(doc_id)

    resp = await client.post(
        f"/api/documents/{doc_id}/rows/one-entry-per-date",
        json={"rows": [_dated(1, 1), _dated(2, 2)]},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == _JOB_RUNNING_DETAIL
    assert (await client.get(f"/api/documents/{doc_id}")).json()["one_entry_per_date"] is False


async def test_one_entry_per_date_refuses_invalid_rows_and_marks_nothing(authed):
    """GUARD: rows the editor would refuse to save are refused here too, before anything changes."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _one_row(client, doc_id)

    resp = await client.post(
        f"/api/documents/{doc_id}/rows/one-entry-per-date", json={"rows": [_dated(1, 9)]}
    )

    assert resp.status_code == 400
    assert (await client.get(f"/api/documents/{doc_id}")).json()["one_entry_per_date"] is False
    assert [row[:2] for row in _stored_rows(doc_id)] == [(1, 1)]


async def test_one_entry_per_date_can_be_turned_off_without_touching_the_rows(authed):
    """DEMONSTRATES the way back for the letter: the flag goes, audited; the rows stay merged, and
    a reviewer splits them by hand like any other row."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await client.post(
        f"/api/documents/{doc_id}/rows/one-entry-per-date",
        json={"rows": [_dated(1, 1), _dated(2, 2)]},
    )

    resp = await client.delete(f"/api/documents/{doc_id}/one-entry-per-date")

    assert resp.status_code == 200
    assert (await client.get(f"/api/documents/{doc_id}")).json()["one_entry_per_date"] is False
    assert [row[:2] for row in _stored_rows(doc_id)] == [(1, 2)]
    with get_sessionmaker()() as session:
        actions = session.scalars(
            select(AuditLog.action).where(AuditLog.document_id == doc_id).order_by(AuditLog.id)
        ).all()
    assert actions[-2:] == ["rows.one_entry_per_date", "one_entry_per_date.off"]


@pytest.mark.parametrize("marked", [True, False])
async def test_the_letter_folds_by_date_only_on_a_marked_record(authed, monkeypatch, marked):
    """GUARD on the wiring: the Word letter passes the record's choice to the fold, so an ordinary
    record keeps the ordinary visit fold."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    await _one_row(client, doc_id)
    _seed_summary(doc_id)
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).one_entry_per_date = marked
        session.commit()
    seen = []

    def recording_fold(entries, categories, title_key, *, by_date=False):
        seen.append(by_date)
        return entries

    monkeypatch.setattr(documents_api, "fold_record_entries", recording_fold)

    resp = await _download(client, f"/api/documents/{doc_id}/export", json={})

    assert resp.status_code == 200
    assert seen == [marked]


async def test_extract_header_first_fills_the_letter_fields_and_returns_them(authed, monkeypatch):
    """WHEN HEADER_PREFILL_FIELDS turns letter fields on, THE SYSTEM SHALL store each found one
    only where the record has none, never over a typed value, and return the stored view - the page
    count as text, like every other header field on the wire."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _put_header(client, doc_id, attorney_name="Typed Person")

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {
            "first_name": "",
            "last_name": "",
            "dob": "",
            "lawfirm": "",
            "attorney_name": "Found Person",
            "doctor": "Pelton",
            "letter_date": "",
            "pages_received": "2",
        },
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["attorney_name"] == "Typed Person"
    assert body["doctor"] == "Pelton"
    assert body["letter_date"] == ""
    assert body["pages_received"] == "2"

    got = (await client.get(f"/api/documents/{doc_id}")).json()
    assert got["attorney_name"] == "Typed Person"
    assert got["doctor"] == "Pelton"
    assert got["pages_received"] == 2


async def test_extract_header_without_letter_fields_replies_with_the_four(authed, monkeypatch):
    """GUARD: the default four-field extraction keeps the four-key reply the callers know."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)

    import app.api.documents as documents_module

    monkeypatch.setattr(
        documents_module,
        "extract_header",
        lambda pdf_path, pages: {"first_name": "A", "last_name": "B", "dob": "", "lawfirm": ""},
    )
    resp = await client.post(f"/api/documents/{doc_id}/extract-header")
    assert sorted(resp.json()) == [
        "law_firm",
        "patient_dob",
        "patient_first_name",
        "patient_last_name",
    ]


# --- the reviewer's Completed mark, and when the review was last downloaded (2026-11-05) ---------
#
# A reviewer asked for a mark like Outlook's "Categorize" on the records list, to see which records
# are fully reviewed and downloaded without searching the log for the patient.


def _audit_rows(doc_id, action):
    """The record's audit rows for `action`, in the order they were written. By id, not by time: two
    rows written in the same instant come back in either order otherwise (the Completed test failed
    on that in CI, 2026-11-25)."""
    with get_sessionmaker()() as session:
        return session.scalars(
            select(AuditLog)
            .where(AuditLog.document_id == doc_id, AuditLog.action == action)
            .order_by(AuditLog.id)
        ).all()


async def test_a_reviewer_marks_a_record_completed_and_clears_it(authed):
    """DEMONSTRATES: the mark is set, shows on the records list, and clears again."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    listed = (await client.get("/api/documents")).json()
    assert next(d for d in listed if d["id"] == doc_id)["completed_at"] is None

    on = await client.put(f"/api/documents/{doc_id}/completed", json={"completed": True})
    assert on.status_code == 200, on.text
    assert on.json()["completed_at"]
    listed = (await client.get("/api/documents")).json()
    assert next(d for d in listed if d["id"] == doc_id)["completed_at"] == on.json()["completed_at"]

    off = await client.put(f"/api/documents/{doc_id}/completed", json={"completed": False})
    assert off.status_code == 200, off.text
    assert off.json()["completed_at"] is None
    assert [row.detail for row in _audit_rows(doc_id, "record.completed")] == ["on", "off"]


async def test_marking_a_completed_record_again_keeps_its_first_date(authed):
    """GUARD: a second click on an already marked record does not move the date."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    first = await client.put(f"/api/documents/{doc_id}/completed", json={"completed": True})
    again = await client.put(f"/api/documents/{doc_id}/completed", json={"completed": True})
    assert again.json()["completed_at"] == first.json()["completed_at"]


async def test_the_mark_needs_a_completed_value(authed):
    """GUARD: a body that says neither set nor clear is refused, and nothing changes."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    resp = await client.put(f"/api/documents/{doc_id}/completed", json={})
    assert resp.status_code == 422
    assert _audit_rows(doc_id, "record.completed") == []


async def test_downloading_the_review_stamps_the_record_and_the_memo_does_not(authed):
    """DEMONSTRATES: the Word letter, the linked PDF and the ZIP stamp `downloaded_at`; the memo,
    which is not the review, leaves it alone."""
    client, _ = authed
    doc_id = await _upload(client, pages=2)
    await _seed_one_summary(doc_id)
    fields = {"patientName": "Synthetic Patient", "lawfirm": "Example Law Firm"}

    memo = await _download(client, f"/api/documents/{doc_id}/export/memo", json=fields)
    assert memo.status_code == 200, memo.text
    assert (await client.get(f"/api/documents/{doc_id}")).json()["downloaded_at"] is None

    stamps = []
    for url in ("export", "export/pdf", "export/zip"):
        resp = await _download(client, f"/api/documents/{doc_id}/{url}", json=fields)
        assert resp.status_code == 200, resp.text
        stamps.append((await client.get(f"/api/documents/{doc_id}")).json()["downloaded_at"])
    assert all(stamps)
    assert stamps == sorted(stamps)


async def test_a_refused_export_does_not_stamp_a_download(authed):
    """GUARD: with no summaries the export is refused (409), and the record is not downloaded."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    resp = await _download(client, f"/api/documents/{doc_id}/export", json={"patientName": "X"})
    assert resp.status_code == 409
    assert (await client.get(f"/api/documents/{doc_id}")).json()["downloaded_at"] is None


def test_the_migration_fills_the_download_date_from_the_audit_log():
    """DEMONSTRATES the backfill in `f2c7a4e81b39`: a document's latest Word, PDF or ZIP export
    in the log, never a memo or a view. Run on synthetic rows, rolled back."""
    import importlib.util
    from datetime import datetime
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / "f2c7a4e81b39_documents_completed_and_downloaded.py"
    )
    spec = importlib.util.spec_from_file_location("completed_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    with get_sessionmaker()() as session:
        user = User(
            email=unique_test_email(),
            name="Backfill",
            password=MrrPasswordHelper().hash("Str0ng#pw1"),
            active=True,
        )
        session.add(user)
        session.flush()
        kept, never = (
            Document(
                id=f"bf{n}-{user.id}",
                user_id=user.id,
                original_filename="synthetic.pdf",
                stored_path="/nonexistent/synthetic.pdf",
                sha256="0" * 64,
                page_count=1,
            )
            for n in (1, 2)
        )
        session.add_all([kept, never])
        session.flush()
        for action, day in (
            ("export", 1),
            ("export_pdf", 3),
            ("export_zip", 2),
            ("export_memo", 5),
            ("view_record", 6),
        ):
            session.add(
                AuditLog(
                    user_id=user.id, action=action, document_id=kept.id, at=datetime(2026, 10, day)
                )
            )
        session.add(
            AuditLog(
                user_id=user.id,
                action="export_memo",
                document_id=never.id,
                at=datetime(2026, 10, 9),
            )
        )
        session.flush()

        migration.fill_downloaded_at(session.connection())
        session.expire_all()

        assert session.get(Document, kept.id).downloaded_at == datetime(2026, 10, 3)
        assert session.get(Document, never.id).downloaded_at is None
        session.rollback()


async def test_a_stored_audit_title_naming_the_patient_shows_the_models_own(authed):
    """DEMONSTRATES, end to end: an audit correction that brings the record's patient into the
    title (a reviewer, 2026-12-11) shows the model's own title on the Summaries tab and on the
    cover page, without a re-run. The patient's name is read from the record. Names invented."""
    client, _ = authed
    doc_id = await _upload(client, pages=1)
    original = "JANE ROE, M.D. ACME HEALTH. CT OF THE LUMBAR SPINE"
    with get_sessionmaker()() as session:
        session.get(Document, doc_id).patient_last_name = "Doe"
        job = Job(document_id=doc_id, kind="summarize", state="done", model="m", prompt_version="1")
        session.add(job)
        session.flush()
        session.add(
            Summary(
                document_id=doc_id,
                job_id=job.id,
                idx=0,
                title=f"{original} (Pages 1-1)",
                verified_title="DOE, JOHN. ACME HEALTH. CT OF THE LUMBAR SPINE (Pages 1-1)",
                verified=True,
                text="body",
                row_start=1,
                row_end=1,
                row_category="3",
            )
        )
        session.commit()

    listed = (await client.get(f"/api/documents/{doc_id}/summaries")).json()

    assert listed[0]["summaryTitle"].startswith(original)
    with get_sessionmaker()() as session:
        cover = documents_api._delivered_entries(session, session.get(Document, doc_id))
    assert [title for _, title in cover[1]] == [original]


# --- a record with nothing to review still exports its MRR ---------------------------------------
# The senior reviewer, 2026-12-11: records sometimes arrive with nothing pertinent in them, and the
# office still needs the MRR "so we have evidence that we received the records, just that there was
# nothing to review". Every title below is invented.

_NOTHING_TITLES = ("Letter to PQME", "Attestation to Number of Pages", "Proof of Service by Mail")


def _seed_unticked_rows(doc_id, *, ticked_first=False):
    """Three rows covering pages 1-3, none ticked for summary (or the first one only)."""
    with get_sessionmaker()() as session:
        for idx, title in enumerate(_NOTHING_TITLES):
            session.add(
                ReviewRow(
                    document_id=doc_id,
                    idx=idx,
                    start=idx + 1,
                    end=idx + 1,
                    category="100",
                    title=title,
                    date="-",
                    injury_date="-",
                    flag="-",
                    include=ticked_first and idx == 0,
                )
            )
        session.commit()


def _letter_text(docx_bytes: bytes) -> list[str]:
    from docx import Document as DocxDocument

    letter = DocxDocument(io.BytesIO(docx_bytes))
    assert not letter.tables
    return [p.text for p in letter.paragraphs if p.text.strip()]


async def test_a_record_with_nothing_ticked_exports_its_review(authed):
    """DEMONSTRATES: the Word letter says the documents hold nothing pertinent, counts 0 pages
    remarked upon, and lists what was received - in Adam's order."""
    from app.services.reporting import NO_PERTINENT_RECORDS

    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_unticked_rows(doc_id)
    fields = {"patientName": "Synthetic Patient", "lawfirm": "Example Law Firm"}

    resp = await _download(client, f"/api/documents/{doc_id}/export", json=fields)

    assert resp.status_code == 200, resp.text
    text = _letter_text(resp.content)
    intro = text.index("The following is a summary of records from Example Law Firm:")
    assert text[intro + 1] == NO_PERTINENT_RECORDS
    assert text[intro + 2] == (
        "Of the 3 pages received, exactly 0 pages were remarked upon, as the remaining 3 pages "
        "are other documents such as:"
    )
    assert text[intro + 3 : intro + 6] == list(_NOTHING_TITLES)


async def test_the_linked_pdf_and_the_archive_carry_it_too(authed):
    """DEMONSTRATES: the linked PDF (letter, then the record) and Download all work the same way."""
    import pymupdf

    from app.services.reporting import NO_PERTINENT_RECORDS

    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_unticked_rows(doc_id)
    fields = {"patientName": "Synthetic Patient"}

    pdf = await _download(client, f"/api/documents/{doc_id}/export/pdf", json=fields)
    assert pdf.status_code == 200, pdf.text
    combined = pymupdf.open(stream=pdf.content, filetype="pdf")
    letter = " ".join(combined[0].get_text().split())
    assert NO_PERTINENT_RECORDS in letter
    assert combined.page_count == 1 + 3  # the letter, then the record

    zipped = await _download(client, f"/api/documents/{doc_id}/export/zip", json=fields)
    assert zipped.status_code == 200, zipped.text
    with zipfile.ZipFile(io.BytesIO(zipped.content)) as archive:
        docx_name = next(n for n in archive.namelist() if n.endswith(".docx"))
        assert NO_PERTINENT_RECORDS in _letter_text(archive.read(docx_name))


async def test_summaries_all_left_out_with_nothing_ticked_export_the_same_way(authed):
    """DEMONSTRATES: summaries the reviewer left out of the export do not ship either - with
    nothing ticked, the letter is the no-pertinent-records one."""
    from app.services.reporting import NO_PERTINENT_RECORDS

    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_unticked_rows(doc_id)
    _seed_summary(doc_id, pages=(1, 1))
    with get_sessionmaker()() as session:
        for summary in session.scalars(select(Summary).where(Summary.document_id == doc_id)):
            summary.excluded = True
        session.commit()

    resp = await _download(
        client, f"/api/documents/{doc_id}/export", json={"patientName": "Synthetic Patient"}
    )

    assert resp.status_code == 200, resp.text
    assert NO_PERTINENT_RECORDS in _letter_text(resp.content)


@pytest.mark.parametrize("route", ["export", "export/pdf", "export/zip"])
async def test_a_ticked_document_not_summarized_yet_still_cannot_export(authed, route):
    """GUARD: one ticked document with no summary is work not done, never "no pertinent medical
    records" - the export still answers 409."""
    client, _ = authed
    doc_id = await _upload(client, pages=3)
    _seed_unticked_rows(doc_id, ticked_first=True)

    resp = await _download(
        client, f"/api/documents/{doc_id}/{route}", json={"patientName": "Synthetic Patient"}
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == "no summaries to export yet"
