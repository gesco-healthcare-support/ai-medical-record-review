"""Document-scoped JSON API (ported from the Flask documents_api blueprint).

The /api/documents router (the prepared-download routes live in api/downloads.py). The job-start
routes enqueue RQ jobs via app.services.jobs on the owner's segment/summarize lane; the full route
list is docs/reference/http-api.md, which a drift test keeps in step. Every id route depends on
get_owned_document -> 404 on a non-owner (IDOR guard). Handlers are sync `def` on the sync session
(get_db); FastAPI runs them in its threadpool, so the OCR/Vertex work in resummarize/bundle-summarize
blocks a worker thread, not the event loop. Logging is ids-only; original_filename is PHI, never
logged.
"""

import hashlib
import io
import logging
import os
import re
import uuid
import zipfile
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, Response
from rq.command import send_stop_job_command
from sqlalchemy import CursorResult, delete, func, inspect, select, update
from starlette.background import BackgroundTask
from sqlalchemy.orm import Session, object_session, selectinload

from app.api.deps import get_owned_document
from app.api.downloads import DOWNLOADS_UNAVAILABLE
from app.api.ownership import duplicate_conflict, same_file, upload_owner, uploaded_anywhere
from app.auth.deps import current_active_user
from app.config import HEADER_LETTER_FIELDS, get_settings
from app.db import get_db
from app.errors import (
    EmptyExtractionError,
    ModelServerOfflineError,
    OcrUnavailableError,
    PdfUnreadableError,
    PipelineError,
    TranscriptPagesUnreadableError,
)
from app.models import AuditLog, Document, Job, ReviewRow, Summary, User
from app.schemas.documents import (
    BillingPayload,
    BundlePayload,
    CancelPayload,
    CompletedPayload,
    DedupStartPayload,
    DuplicateResolvePayload,
    ExportPayload,
    ExportZipPayload,
    HeaderPayload,
    PatientIdPayload,
    ResummarizePayload,
    RowsPayload,
    SegmentStartPayload,
    SummarizeStartPayload,
    SummaryEditPayload,
    UploadEditPayload,
)
from app.services import (
    billing_sheet,
    bundles,
    catalog,
    downloads,
    patient_ids,
    previous_reviews,
    received_files,
    team_queue,
    title_formats,
    upload_edit,
)
from app.services.aggregate import merge_pdfs
from app.services.audit import audit
from app.services.classification import DEFAULT_ID, match_rules
from app.services.date_entries import merge_by_date
from app.services.extraction import extract_header, prefill_letter_fields
from app.services.patient_dob import date_of_birth, usable as usable_date_of_birth
from app.services.files import safe_name
from app.services.gemini import PROMPT_VERSION
from app.services.house_style import one_paragraph, title_case_labels
from app.services.jobs import (
    ACTIVE_STATES,
    STATUS_ON_CANCEL,
    SUMMARIZED_DOCUMENT_STATUSES,
    JobConflict,
    active_job,
    enqueue,
    mark_terminal,
)
from app.services.linked_pdf import build_linked_pdf
from app.services.pdf import get_pdf_page_count
from app.services.reporting import (
    DOCTORS,
    DOCX_MIMETYPE,
    LETTER_TYPES,
    MemoDetails,
    ReportDetails,
    build_memo_document,
    build_mrr_document,
    bold_throughout,
    parsed_date,
    record_accounting,
)
from app.services.row_checks import category_checks
from app.services.rows import validate_rows
from app.services.summarize_engine import (
    audit_title_breaks,
    category_title,
    consistent_titles,
    fold_record_entries,
    presentable_title,
    split_decoration,
    standalone_studies_from_rows,
    summarize_row,
    tidy_title,
    visit_outputs,
)
from app.services.summary_doi import doi_prefix
from app.services.evaluation_pieces import merged_evaluation_pieces
from app.services.visit_merge import (
    auto_merge_pieces,
    newest_draft_pieces,
    seed_title_pages,
)
from app.worker.cancel import request_cancel
from app.worker.queues import enqueue_upload_ocr, get_redis
from app.worker.recovery import worker_is_gone

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/documents", tags=["documents"])

_JOB_RUNNING_DETAIL = "a job is running for this document; wait for it"
_JOB_ALREADY_RUNNING_DETAIL = "a job is already running for this document"
_REDRAFT_STALE_DETAIL = (
    "this record's summaries changed while the summary was being re-drafted (a summarize run, or "
    "another re-draft that found more or fewer visits); nothing was changed - reload the "
    "summaries and try again"
)
_PDF_MEDIA_TYPE = "application/pdf"
# The name a record falls back to when its own would be empty once made safe.
_RECORD_FALLBACK_NAME = "record.pdf"
_NOT_FOUND_DETAIL = "not found"
# A bundle that lists only the documents being summarized, when every one it matches is unticked
# in Review & correct or left out of the export on the Summaries tab (`_matched_rows`).
_NONE_TICKED_DETAIL = "none of the matching documents is ticked for summary and in the export"


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pipeline_error_response(document_id: str, exc: PipelineError) -> JSONResponse:
    """Surface a sync-AI failure as a friendly message (never the raw vendor error). Log the
    technical detail server-side (ids only). OCR-unavailable is a server config problem and a
    switched-off model server is a server that is down, so both are 503; an unopenable PDF and an
    empty extraction are properties of the document (422).

    `PdfUnreadableError` is tested BEFORE `OcrUnavailableError` and the order is load-bearing: it
    subclasses it, because every internal layer that refuses to degrade on unreadable pages must
    refuse for a corrupt file too (#201). Here the two part company - a bad upload is not a service
    outage, and answering 503 tells the caller to wait for someone to fix the server when what they
    need to do is re-upload the file.
    """
    logger.warning("pipeline error on document %s: %s", document_id, exc)
    if isinstance(exc, (PdfUnreadableError, EmptyExtractionError, TranscriptPagesUnreadableError)):
        code = status.HTTP_422_UNPROCESSABLE_ENTITY
    elif isinstance(exc, (OcrUnavailableError, ModelServerOfflineError)):
        code = status.HTTP_503_SERVICE_UNAVAILABLE
    else:
        code = status.HTTP_500_INTERNAL_SERVER_ERROR
    return JSONResponse(status_code=code, content={"error": exc.user_message})


def _covered_page_count(ranges) -> int:
    """How many pages of the document some sub-document covers, over ``(start, end)`` pairs.

    A set of page numbers rather than a sum of span lengths: the incoming rows are validated
    non-overlapping so the two agree today, but a sum would quietly double-count if that ever
    changed, and this number's whole job is to be trustworthy in an audit trail.
    """
    pages: set[int] = set()
    for start, end in ranges:
        pages.update(range(int(start), int(end) + 1))
    return len(pages)


def _store_rows(session: Session, document: Document, rows) -> tuple[str | None, dict]:
    """Replace the document's ReviewRows with ``rows``; returns ``(error, stats)``.

    ``stats`` counts the reviewer's boundary work - rows before and after, and boundaries removed
    (merges) or added (splits). It exists because this function DELETES the row set rather than
    updating it, so nothing survives afterwards from which the edit could be reconstructed; the
    caller audits it. The previous boundary set is already materialised below to preserve the dedup
    fields, so the counts are free. Empty dict when validation failed and nothing was written.
    """
    error = validate_rows(session, rows, document.page_count)
    if error:
        return error, {}
    # The editor payload carries no dedup fields, so a plain delete+recreate would wipe the
    # duplicate clustering on every autosave. Carry them across by page range: the same (start, end)
    # is the same pages, hence the same OCR text the grouping was computed from. A row whose range
    # changed (merge/split/boundary edit) is genuinely different content and correctly starts fresh.
    #
    # `method` rides along for the same reason and by the same rule: the classifier decided it from
    # THESE pages, so it travels with them, and a re-spanned row correctly starts from nothing. It
    # is also why the payload's own `method` is ignored below - the field is server-owned, and a
    # client that could set it could remove any row from the "could not identify" list.
    preserved = {
        (row.start, row.end): (
            row.source_text,
            row.dupe_group,
            row.dupe_primary,
            row.dupe_dismissed,
            row.dupe_similarity,
            row.method,
        )
        for row in document.review_rows
    }
    # Editing ONE copy's boundaries reopens the whole duplicate question, so the surviving copies drop
    # their dismissal too. Otherwise the eroded cluster still looks like an intact dismissed one
    # until the next re-check (which clears every answer anyway).
    incoming_ranges = {(int(row["start"]), int(row["end"])) for row in rows}
    reopened_groups = {
        group
        for (start, end), (_text, group, _primary, _dismissed, _sim, _method) in preserved.items()
        if group is not None and (start, end) not in incoming_ranges
    }
    # Count the boundary work before the rows are gone. A boundary is a row's last page, so a
    # boundary the reviewer dropped is a merge and one they introduced is a split. Computed on
    # sets rather than by pairing rows, because a merge renumbers every row after it.
    #
    # `pages` is the count of pages some sub-document covers, and it is what separates a MERGE from
    # a DELETE. On the end-set arithmetic alone the two are identical - deleting [20-20] from
    # 13-19 / 20-20 / 21-21 drops end 20 and one row, and merging 20-20 into 21-21 drops end 20 and
    # one row - so both audit as "merges 1" and nothing distinguishes them afterwards, because this
    # function DELETES the row set rather than updating it. They are not the same act: a merge keeps
    # every page in the deliverable, a delete removes those pages from it entirely, and the deleted
    # pages are then covered by nothing and reach no output. Gaps are legal on purpose (reviewers
    # skip junk pages), so this is not a validation error - it is the one thing the trail has to be
    # able to say. Found while reconciling a 247-page record whose audit read as ten merges and
    # whose rows had a one-page hole nothing accounted for.
    before_ends = {row.end for row in document.review_rows}
    after_ends = {end for _start, end in incoming_ranges}
    stats = {
        "before": len(document.review_rows),
        "after": len(rows),
        "merges": len(before_ends - after_ends),
        "splits": len(after_ends - before_ends),
        "pages_before": _covered_page_count((row.start, row.end) for row in document.review_rows),
        "pages_after": _covered_page_count(incoming_ranges),
    }
    session.execute(delete(ReviewRow).where(ReviewRow.document_id == document.id))
    for idx, row in enumerate(rows):
        start, end = int(row["start"]), int(row["end"])
        source_text, dupe_group, dupe_primary, dupe_dismissed, dupe_similarity, method = (
            preserved.get((start, end), (None, None, False, False, None, None))
        )
        if dupe_group in reopened_groups:
            dupe_dismissed = False
        session.add(
            ReviewRow(
                document_id=document.id,
                idx=idx,
                start=start,
                end=end,
                category=str(row["category"]),
                title=str(row.get("title") or "-"),
                date=str(row.get("date") or "-"),
                injury_date=str(row.get("injury_date") or "-"),
                flag=str(row.get("flag") or "-"),
                suggest_merge=bool(row.get("suggest_merge")),
                include=bool(row.get("include", True)),
                source_text=source_text,
                dupe_group=dupe_group,
                dupe_primary=dupe_primary,
                dupe_dismissed=dupe_dismissed,
                dupe_similarity=dupe_similarity,
                method=method,
            )
        )
    session.commit()
    # Snapshotting above LOADED document.review_rows, so the collection is cached and now stale
    # (its rows were deleted and replaced). Expire it so callers that read it next - e.g.
    # summarize_start's "at least one row is included" check - see the rows just written.
    session.expire(document, ["review_rows"])
    return None, stats


def _rows_edit_detail(stats: dict) -> str:
    """Non-PHI audit detail for a row-set save: counts only, never a title or a date.

    The page counts are what make a DELETE readable. `merges` cannot say it - dropping a row and
    merging it into its neighbour produce identical row and boundary arithmetic (see `_store_rows`)
    - and a delete takes those pages out of the deliverable, so it is the edit most worth being able
    to find later. `pages A->B` is unchanged by a merge and falls by exactly the pages dropped.
    """
    return (
        f"rows {stats['before']}->{stats['after']} "
        f"(merges {stats['merges']}, splits {stats['splits']}, "
        f"pages {stats['pages_before']}->{stats['pages_after']})"
    )


def stranded_summaries(document: Document) -> tuple[int, int]:
    """``(summaries whose pages match no row, included rows with no summary)``.

    A summary is bound to its row by the page range stored on it, and that binding is a SNAPSHOT: a
    reviewer who merges or re-spans a row after summarizing leaves the stored text describing pages
    that no sub-document claims any more, and the row they created with no text at all.

    Both halves are counted because they are different losses. An orphaned summary still SHIPS -
    the export takes `document.summaries` filtered only by `summary.excluded`, and never consults
    the row set - so the client receives the pre-edit split while the reviewer's merge is nowhere in
    it. An unsummarized row ships nothing, so its pages reach no deliverable at all.

    Measured on the box 2026-08-28 over 49 documents holding summaries: 7 carried an orphan and 7
    carried an unsummarized included row. Most were mid-review, which is fine - but two were
    `done`, one of them a 498-page record with 26 orphans and 4 unsummarized rows, and nothing in
    the app said so.

    Compared on the exact ``(start, end)`` pair rather than by overlap, matching how
    `worker.tasks.summarize_document` reconciles reused summaries and how `_apply_row_category`
    finds a summary's row: a re-spanned row is a different sub-document, not a moved one.
    """
    spans = {(row.start, row.end) for row in document.review_rows}
    stored = {(summary.row_start, summary.row_end) for summary in document.summaries}
    included = {(row.start, row.end) for row in document.review_rows if row.include}
    orphaned = sum(
        1 for summary in document.summaries if (summary.row_start, summary.row_end) not in spans
    )
    return orphaned, len(included - stored)


def _reopen_if_summaries_stranded(session: Session, document: Document) -> bool:
    """Move a summarized document back to ``reviewing`` when a row edit strands its summaries.

    ``done`` and ``needs_attention`` both assert that the deliverable is built, and that is a claim
    about the CURRENT row set. Nothing used to revisit it: `put_rows` never touched `status`, so a
    reviewer could merge two sub-documents on a finished record and the record went on reporting
    Done, opening on Summaries, and exporting the pre-edit entries. The next summarize run does
    reconcile (`summarize_document` deletes stale summaries and generates the new row), but nothing
    asked for one.

    Demoting is honest rather than cosmetic: the summarize stage has not run against these rows, so
    the stepper, the landing-page filter and the export warning all key off a true statement again.
    Only ever a demotion out of a finished stage - it cannot promote, and it cannot touch a document
    mid-job because `put_rows` already refuses while one is active.
    """
    if document.status not in SUMMARIZED_DOCUMENT_STATUSES:
        return False
    if not any(stranded_summaries(document)):
        return False
    document.status = "reviewing"
    session.commit()
    return True


def _apply_row_category(
    session: Session, document: Document, summary: Summary, category: str, user: User
) -> None:
    """Re-classify the ReviewRow behind ``summary``. Raises the 4xx itself; commits nothing.

    Three deliberate choices:

    ANY active job is refused, not just a summarize one. The edit fields in put_summary only touch the
    Summary, so a segment job cannot disturb them; this write lands on a ReviewRow, and a finishing
    segment job replaces the entire row set via _store_rows - the edit would vanish with no error.

    A missing row is a 409, not a partial write. Writing only summary.row_category would leave Review
    & correct and Summaries permanently disagreeing about what this sub-document is; an error the
    reviewer can act on by re-segmenting is the better failure.

    summary.row_category is left ALONE. It is the snapshot of the category that generated the current
    text, and the gap between it and the row is exactly what tells the reviewer to re-draft. Updating
    it here would erase the signal in the act of creating it.
    """
    if document.active_job is not None:
        raise HTTPException(
            status_code=409,
            detail="a job is running for this document; wait for it before changing the category",
        )
    if category not in catalog.get_category_ids(session, active_only=True):
        raise HTTPException(status_code=400, detail="unknown category")

    review_row = session.scalar(
        select(ReviewRow).where(
            ReviewRow.document_id == document.id,
            ReviewRow.start == summary.row_start,
            ReviewRow.end == summary.row_end,
        )
    )
    if review_row is None:
        raise HTTPException(
            status_code=409,
            detail=(
                "this summary's sub-document boundaries changed; re-run the segment check before "
                "changing its category"
            ),
        )
    if review_row.category == category:
        return  # no-op: do not spend an audit row saying nothing happened

    previous = review_row.category
    review_row.category = category
    session.commit()
    audit(
        session,
        "summary.category",
        user.id,
        document.id,
        detail=f"idx {summary.idx} pages {summary.row_start}-{summary.row_end}: "
        f"{previous} -> {category}",
    )


_PATIENT_ID_TOO_LONG_DETAIL = (
    f"A patient ID is at most {patient_ids.MAX_LENGTH} letters and digits."
)


def _typed_patient_id(value: str | None) -> str | None:
    """A patient ID the uploader or reviewer typed, cleaned (patient_ids.clean); None for an empty
    box; a 400 for one too long to be an ID."""
    try:
        return patient_ids.clean(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=_PATIENT_ID_TOO_LONG_DETAIL) from None


def _patient_fields(session: Session, document: Document) -> dict:
    """The record's patient ID and how many OTHER records carry it, in any reviewer's account."""
    return {
        "patient_id": document.patient_id or "",
        "patient_records": patient_ids.other_records(session, document),
    }


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {
            "description": "No PDF was uploaded, the file is not a readable PDF, or the patient ID "
            "typed is too long."
        },
        403: {"description": "A non-admin named another reviewer's account."},
        404: {"description": "The reviewer named is not an active account."},
        409: {"description": "That reviewer already holds this file; send allow_duplicate."},
    },
)
def create_document(
    pdf: UploadFile | None = File(default=None),
    owner: int | None = Form(default=None),
    allow_duplicate: bool = Form(default=False),
    patient_id: str = Form(default=""),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Upload one PDF. `owner` (admins only) puts it in another reviewer's account instead.

    Into one's own account a duplicate is a warning in the response, as it always was. Into
    someone else's it is a 409 the admin confirms with `allow_duplicate` (see `api/ownership.py`):
    the file is checked against THAT reviewer's records, not the admin's, because the question is
    whether the person who will work on it already has it.

    `patient_id` is the ID the uploader typed; without it the ID is read from the file name
    (`services/patient_ids.py`). Neither: the record is stored without one - the web app asks
    before sending such a file, and a script's upload must not fail on it. The answer says how many
    other records carry the same ID.
    """
    if pdf is None or not pdf.filename:
        raise HTTPException(status_code=400, detail="no PDF uploaded")
    typed_id = _typed_patient_id(patient_id)
    reviewer = upload_owner(session, user, owner)
    for_someone_else = reviewer.id != user.id

    document_id = str(uuid.uuid4())
    # Storage names are uuids: no collisions, and no patient-named filename in any path that
    # later shows up in logs or process listings. Filed under the account it is uploaded INTO.
    user_dir = os.path.join(get_settings().upload_folder, str(reviewer.id))
    os.makedirs(user_dir, exist_ok=True)
    stored_path = os.path.join(user_dir, document_id + ".pdf")
    with open(stored_path, "wb") as out:
        while chunk := pdf.file.read(1 << 20):
            out.write(chunk)

    page_count = get_pdf_page_count(stored_path)
    if not page_count:
        os.remove(stored_path)
        raise HTTPException(status_code=400, detail="file is not a readable PDF")

    sha256 = _sha256(stored_path)
    # Into one's own account a duplicate upload is a WARNING, never a block: re-running a case is
    # legitimate. Into another reviewer's, the admin is asked first.
    copies = same_file(session, reviewer.id, sha256)
    if copies and for_someone_else and not allow_duplicate:
        os.remove(stored_path)
        return duplicate_conflict(reviewer, copies)

    filename = safe_name(pdf.filename)
    document = Document(
        id=document_id,
        user_id=reviewer.id,
        original_filename=filename,
        stored_path=stored_path,
        sha256=sha256,
        page_count=page_count,
        patient_id=typed_id or patient_ids.from_filename(filename),
    )
    session.add(document)
    session.commit()
    # Recorded under whoever uploaded it; the detail says whose account it went into.
    detail = f"for user {reviewer.id}" if for_someone_else else None
    audit(session, "upload", user.id, document_id, detail=detail)
    # Read the pages now, with no model, rather than at the start of Identify. Best effort: a refused
    # queue leaves them for Identify, as before.
    enqueue_upload_ocr(document_id, page_count)
    return {
        "id": document_id,
        "page_count": page_count,
        "sha256_duplicate": bool(copies),
        **_patient_fields(session, document),
    }


@router.post(
    "/aggregate",
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {
            "description": "No PDFs were uploaded, none of them is readable, or the patient ID "
            "typed is too long."
        },
        403: {"description": "A non-admin named another reviewer's account."},
        404: {"description": "The reviewer named is not an active account."},
    },
)
def aggregate_documents(
    pdfs: list[UploadFile] = File(default=[]),
    name: str = Form(default=""),
    owner: int | None = Form(default=None),
    patient_id: str = Form(default=""),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Individual-record upload: merge several pre-split PDFs into one Document, seed one ReviewRow
    per source file (by page range), and enqueue a classify job to auto-categorize them. The
    optional `name` becomes the record's display name (shown to its owner only). `owner` (admins
    only) puts the record in another reviewer's account, as on the single upload.

    `patient_id` is the ID the uploader typed; without it, the one in `name`, else the one every
    source file name that carries an ID agrees on (`services/patient_ids.py`), else none.

    No duplicate check (there never was one here): the record is a file the server builds from the
    pieces, so its hash says nothing reliable about whether the same pieces were uploaded before."""
    typed_id = _typed_patient_id(patient_id)
    reviewer = upload_owner(session, user, owner)
    sources = [(safe_name(f.filename), f.file.read()) for f in pdfs if f.filename]
    if not sources:
        raise HTTPException(status_code=400, detail="no PDFs uploaded")
    merged, records = merge_pdfs(sources)
    if not records:
        raise HTTPException(status_code=400, detail="no readable PDFs uploaded")

    document_id = str(uuid.uuid4())
    user_dir = os.path.join(get_settings().upload_folder, str(reviewer.id))
    os.makedirs(user_dir, exist_ok=True)
    stored_path = os.path.join(user_dir, document_id + ".pdf")
    with open(stored_path, "wb") as out:
        out.write(merged)
    page_count = records[-1]["end"]  # ranges tile, so the last end is the merged page count

    document = Document(
        id=document_id,
        user_id=reviewer.id,
        original_filename=name.strip()[:512] or "aggregated-records.pdf",
        stored_path=stored_path,
        sha256=_sha256(stored_path),
        page_count=page_count,
        patient_id=typed_id
        or patient_ids.from_filename(name)
        or patient_ids.agreed(source_name for source_name, _ in sources),
    )
    session.add(document)
    # One row per source record (its page range); category defaults to general until the classify
    # job runs. Source filenames may be PHI, so they are NOT persisted as the title.
    for idx, record in enumerate(records):
        session.add(
            ReviewRow(
                document_id=document_id,
                idx=idx,
                start=record["start"],
                end=record["end"],
                category="100",
                title="-",
                date="-",
                injury_date="-",
                flag="-",
                # category 100 (General) seeds to unchecked; classify_document re-derives per row.
                include=catalog.summarize_default_for(session, "100"),
            )
        )
    session.commit()
    detail = f"for user {reviewer.id}" if reviewer.id != user.id else None
    audit(session, "aggregate_upload", user.id, document_id, detail=detail)
    # Queued before the classify job, which reads its rows' pages from the same store.
    enqueue_upload_ocr(document_id, page_count)
    try:
        enqueue(
            session,
            document_id,
            "classify",
            model=get_settings().genai_model,
            prompt_version=PROMPT_VERSION,
            catalog_revision=catalog.catalog_version(session),
            # Who started it, as on every other job start: an admin uploading for a reviewer
            # starts this classify job in that reviewer's lane.
            requested_by=user.id,
        )
    except JobConflict:
        pass  # a brand-new document cannot already have an active job; never fail the upload on it
    return {
        "id": document_id,
        "page_count": page_count,
        "records": records,
        **_patient_fields(session, document),
    }


_COMBINE_NO_FILES_DETAIL = "no PDFs uploaded"
_STAGED_UNREADABLE_DETAIL = "This file is not a readable PDF or image."
_STAGED_PROTECTED_DETAIL = (
    "This PDF needs a password to open. Save it without the password and add it again."
)
_COMBINE_KINDS_DETAIL = "Choose what each file is."
_COMBINE_NAME_DETAIL = "Enter the patient's last and first name."
_COMBINE_ID_DETAIL = "Enter the patient ID."
_COMBINE_DATE_DETAIL = "Enter the date the records were received."
_COMBINE_APPOINTMENT_DETAIL = "Enter the appointment date."
_COMBINE_PARTY_DETAIL = "Choose who sent the records."
_BILLING_VISIT_DETAIL = "Choose the type of visit."
_BILLING_REVIEWED_DETAIL = "Choose who reviews the records."
_TAKEN_DETAIL = "{name} has just taken this record from the team queue. Refresh the page."
_BILLING_INTERPRETER_DETAIL = "Choose whether an interpreter is needed."
_BILLING_DOCTOR_DETAIL = "Choose the doctor from the list."
_BILLING_CLAIM_DETAIL = "The claim numbers are at most 255 characters."
_BILLING_LOCATION_DETAIL = "The location is at most 255 characters."
_BILLING_PREVIOUS_DETAIL = "Enter the previous office visit as a date."
_BILLING_DECLARED_DETAIL = "Enter the pages the declaration states as a whole number."
_BILLING_REASON_DETAIL = "The reason for the discrepancy is at most 255 characters."
_BILLING_SUB_ROSA_DETAIL = "How long the sub rosas were is at most 255 characters."
_BILLING_OFFICE_DETAIL = "Enter the office count as a whole number."
_BILLING_DEPO_DETAIL = (
    "Enter the deposition pages as whole numbers, separated by commas when there are several."
)
# The longest a typed text on the billing sheet may be (the columns are String(255)).
_BILLING_TEXT_MAX = 255
# A typed page count above this is a typing slip, not a record.
_BILLING_COUNT_MAX = 1_000_000


def _received_kinds(tokens: list[str], kinds: list[str]) -> list[str]:
    """Each file's kind, one per file and each one of ``received_files.KINDS``; a 400 otherwise."""
    if not tokens:
        raise HTTPException(status_code=400, detail=_COMBINE_NO_FILES_DETAIL)
    if len(kinds) != len(tokens) or any(kind not in received_files.KINDS for kind in kinds):
        raise HTTPException(status_code=400, detail=_COMBINE_KINDS_DETAIL)
    return kinds


def _form_date(value: str, detail: str) -> date:
    """A date sent as ``YYYY-MM-DD`` (the browser's date box); a 400 with ``detail`` otherwise."""
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail=detail) from None


def _records_from(value: str) -> str:
    """Who sent the records: one of ``received_files.PARTIES``; a 400 otherwise."""
    party = value.strip()
    if party not in received_files.PARTIES:
        raise HTTPException(status_code=400, detail=_COMBINE_PARTY_DETAIL)
    return party


def _choice(value: str, choices: tuple[str, ...], detail: str, *, required: bool) -> str | None:
    """One of ``choices``, or None for a blank one that is not ``required``; a 400 otherwise."""
    value = value.strip()
    if not value and not required:
        return None
    if value not in choices:
        raise HTTPException(status_code=400, detail=detail)
    return value


def _yes_no(value: str, *, required: bool) -> bool | None:
    """``yes`` or ``no`` as True or False, or None for a blank one that is not ``required``."""
    answer = _choice(value, ("yes", "no"), _BILLING_INTERPRETER_DETAIL, required=required)
    return None if answer is None else answer == "yes"


def _optional_date(value: str, detail: str) -> date | None:
    """A ``YYYY-MM-DD`` date, or None when blank; a 400 with ``detail`` otherwise."""
    return _form_date(value, detail) if value.strip() else None


def _whole_number(value: str, detail: str) -> int | None:
    """A typed count: a whole number from 0, or None when blank; a 400 with ``detail`` otherwise."""
    value = value.strip()
    if not value:
        return None
    if not value.isdigit() or int(value) > _BILLING_COUNT_MAX:
        raise HTTPException(status_code=400, detail=detail)
    return int(value)


def _page_counts(value: str, detail: str) -> str | None:
    """Typed page counts - one, or several separated by commas (one per deposition, the
    office's answer of 2026-11-25) - as the billing sheet prints them, "120, 85"; None when
    blank. Each count is a whole number from 0 (no sign, no decimal point); empty pieces between
    commas are dropped. A 400 with ``detail`` for anything else or for more than the sheet's
    255 characters."""
    pieces = [piece.strip() for piece in value.split(",") if piece.strip()]
    if not pieces:
        return None
    if any(not piece.isdigit() or int(piece) > _BILLING_COUNT_MAX for piece in pieces):
        raise HTTPException(status_code=400, detail=detail)
    shown = ", ".join(str(int(piece)) for piece in pieces)
    if len(shown) > _BILLING_TEXT_MAX:
        raise HTTPException(status_code=400, detail=detail)
    return shown


def _short_text(value: str, detail: str) -> str | None:
    """Typed text of at most ``_BILLING_TEXT_MAX`` characters, or None when blank."""
    value = value.strip()
    if len(value) > _BILLING_TEXT_MAX:
        raise HTTPException(status_code=400, detail=detail)
    return value or None


def _vendor_sub_rosa(value: str, source: str) -> str | None:
    """How long the sub rosas were, as typed, for a record an outside vendor reviews; None for a
    record reviewed in house, which is never asked it."""
    typed = _short_text(value, _BILLING_SUB_ROSA_DETAIL)
    return typed if source == billing_sheet.OUTSIDE_VENDOR else None


def _billing_at_upload(typed: Mapping[str, str], known_doctors: tuple[str, ...] = DOCTORS) -> dict:
    """The billing sheet's fields as the uploader typed them on ``POST .../combine`` (``typed``,
    by field name; a field not there is blank), checked:
    the type of visit and whether an interpreter is needed are required, and so is the
    appointment date unless the visit has none (a supplemental report, late meds). The doctor, the
    claim numbers, the location, the previous office visit and the declared page count may be
    blank. Who reviews the records (``review_source``) is in house unless the uploader says an
    outside vendor does (2026-12-10); blank is in house. The doctor is one of ``known_doctors``:
    today's list, and on an edit the record's own doctor too, if no longer on it.

    The office count, the deposition pages and the reason the counts differ may be typed here
    too, so the sheet needs nothing more after the upload (the uploader's ask, 2026-12-01: they
    typed them on the sheet after 72 of 79 uploads). Blank, a count is worked out from the
    record, as on the sheet's own edit.

    How long the sub rosas were (``sub_rosa``, free text) is asked only for a record an outside
    vendor reviews (Levon, 2026-12-11); it may be blank, and for a record reviewed in house it is
    dropped.
    """

    def field(name: str) -> str:
        return typed.get(name) or ""

    visit = _choice(
        field("visit_type"), billing_sheet.VISIT_TYPES, _BILLING_VISIT_DETAIL, required=True
    )
    appointment = None
    if visit not in billing_sheet.NO_APPOINTMENT:
        appointment = _form_date(field("appointment_date"), _COMBINE_APPOINTMENT_DETAIL)
    fields = {
        "visit_type": visit,
        "appointment_date": appointment,
        "doctor": _choice(field("doctor"), known_doctors, _BILLING_DOCTOR_DETAIL, required=False),
        "interpreter": _yes_no(field("interpreter"), required=True),
        "claim_numbers": _short_text(field("claim_numbers"), _BILLING_CLAIM_DETAIL),
        "location": _short_text(field("location"), _BILLING_LOCATION_DETAIL),
        "previous_visit": _optional_date(field("previous_visit"), _BILLING_PREVIOUS_DETAIL),
        "declared_pages": _whole_number(field("declared_pages"), _BILLING_DECLARED_DETAIL),
        "office_count": _whole_number(field("office_count"), _BILLING_OFFICE_DETAIL),
        "depo_pages": _page_counts(field("depo_pages"), _BILLING_DEPO_DETAIL),
        "discrepancy_reason": _short_text(field("discrepancy_reason"), _BILLING_REASON_DETAIL),
        "review_source": _choice(
            field("review_source") or billing_sheet.IN_HOUSE,
            billing_sheet.REVIEW_SOURCES,
            _BILLING_REVIEWED_DETAIL,
            required=True,
        )
        or billing_sheet.IN_HOUSE,
    }
    fields["sub_rosa"] = _vendor_sub_rosa(field("sub_rosa"), fields["review_source"])
    return fields


def _billing_form(
    visit_type: str = Form(default=""),
    appointment_date: str = Form(default=""),
    doctor: str = Form(default=""),
    interpreter: str = Form(default=""),
    claim_numbers: str = Form(default=""),
    location: str = Form(default=""),
    previous_visit: str = Form(default=""),
    declared_pages: str = Form(default=""),
    office_count: str = Form(default=""),
    depo_pages: str = Form(default=""),
    discrepancy_reason: str = Form(default=""),
    review_source: str = Form(default=""),
    sub_rosa: str = Form(default=""),
) -> dict[str, str]:
    """The billing sheet's form fields on ``POST .../combine``, as sent. Read here so the route
    keeps a short signature; ``_billing_at_upload`` checks them inside the route, after the
    record's own fields, so the order of the 400s is the route's."""
    return {
        "visit_type": visit_type,
        "appointment_date": appointment_date,
        "doctor": doctor,
        "interpreter": interpreter,
        "claim_numbers": claim_numbers,
        "location": location,
        "previous_visit": previous_visit,
        "declared_pages": declared_pages,
        "office_count": office_count,
        "depo_pages": depo_pages,
        "discrepancy_reason": discrepancy_reason,
        "review_source": review_source,
        "sub_rosa": sub_rosa,
    }


def _queued_at_upload(owner: int | None, review_source: str) -> datetime | None:
    """When a new upload joins the team queue: now - unless an admin named its reviewer, or an
    outside vendor reviews it (it stays with the uploader)."""
    if owner is not None or review_source == billing_sheet.OUTSIDE_VENDOR:
        return None
    return datetime.now(UTC)


def _staged_files(user: User, tokens: list[str]) -> list[Path]:
    """The caller's staged file for each token, in order; a 400 naming the first one missing (never
    staged, staged by someone else, removed, or swept after ``received_files.STAGED_HOURS``)."""
    paths: list[Path] = []
    for position, token in enumerate(tokens, start=1):
        path = received_files.staged_path(get_settings().upload_folder, user.id, token)
        if path is None or not path.is_file():
            raise HTTPException(
                status_code=400,
                detail=f"File {position} is no longer on the server. Add it again.",
            )
        paths.append(path)
    return paths


def _fingerprints(staged: list[Path]) -> list[str]:
    """Each staged file's fingerprint, in order, kept with its part of the record.

    400 when two of them are the same file: joined twice, its pages would be reviewed twice. The
    dialog already names such a file; this holds whatever a client sends."""
    seen: dict[str, int] = {}
    for position, path in enumerate(staged, start=1):
        digest = received_files.sha256_of(path)
        if digest in seen:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"File {position} is the same file as file {seen[digest]}. Remove one of them."
                ),
            )
        seen[digest] = position
    return list(seen)


# The records an added file's answer describes when the office already has the file, newest first.
_EARLIER_UPLOADS_SHOWN = 5


def _uploaded_before(session: Session, user: User, fingerprint: str) -> list[dict]:
    """The records that already hold the file whose fingerprint this is, newest first, for the
    upload dialog's warning (``ownership.uploaded_anywhere``; any account, or the team queue).

    Each says when it was uploaded, its pages, where it is - the team queue, the caller's own
    records, or the reviewer who has it - and whether the file is only one of those it was put
    together from. Never its file name: the warning is about the file, and the names carry the
    patient's."""
    earlier = uploaded_anywhere(session, fingerprint)[:_EARLIER_UPLOADS_SHOWN]
    names = dict(
        session.execute(
            select(User.id, User.name).where(User.id.in_({doc.user_id for doc in earlier}))
        )
        .tuples()
        .all()
    )
    return [
        {
            "uploaded_at": doc.created_at.replace(tzinfo=UTC).isoformat(),
            "pages": doc.page_count,
            "in_team_queue": doc.team_queue_since is not None,
            "yours": doc.team_queue_since is None and doc.user_id == user.id,
            "reviewer": names.get(doc.user_id) or "",
            # Matched by one of its parts, not by its own file. A record that came as one file IS
            # that file (stored as it is), so it never reads as a part.
            "part_of_record": doc.sha256 != fingerprint,
        }
        for doc in earlier
    ]


def _combine_into(
    stored_path: str, staged: list[Path], kinds: list[str]
) -> list[received_files.Part]:
    """Join the staged files into ``stored_path``, in the order sent. A file that is not a readable
    PDF refuses the whole upload with its place in the list, and nothing is stored."""
    try:
        return received_files.combine(list(zip(staged, kinds, strict=True)), stored_path)
    except received_files.UnreadableFile as exc:
        received_files.remove_staged(Path(stored_path))
        raise HTTPException(
            status_code=400,
            detail=f"File {exc.position} is not a readable PDF. Nothing was uploaded.",
        ) from None
    except Exception:
        received_files.remove_staged(Path(stored_path))
        raise


@router.post(
    "/combine/files",
    status_code=status.HTTP_201_CREATED,
    responses={400: {"description": "No file was sent, or it is not a readable PDF."}},
)
def stage_received_file(
    pdf: UploadFile | None = File(default=None),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Keep one of the files a record arrived in until it is put together, and say what it is.

    The upload dialog sends each file on its own as it is added, so a file reaches the server - and
    is held to the proxy's upload size - one at a time. It is streamed a megabyte at a time into the
    caller's staging folder under a random token (``services/received_files.py``); a scanned
    image becomes a PDF of its pages. Its pages are counted, and its first page is read (the PDF's
    own text, else one OCR pass) and the model says what kind of file it is
    (``received_files.read_kind``). Answers ``{token, pages, kind, check, sha256,
    uploaded_before}``: ``check`` asks the uploader to look (the model unsure, or off and the
    keyword rules guessing), the file's fingerprint as received lets the dialog name a file added
    twice, and ``uploaded_before`` lists the records that already hold the file, in any account or
    the team queue (``_uploaded_before``), for the dialog to warn - nothing is refused. Staged files
    older than ``received_files.STAGED_HOURS`` are swept first. Nothing is logged about the file
    but counts."""
    if pdf is None or not pdf.filename:
        raise HTTPException(status_code=400, detail=_COMBINE_NO_FILES_DETAIL)
    upload_folder = get_settings().upload_folder
    received_files.sweep(upload_folder)
    token, path = received_files.new_staged_path(upload_folder, user.id)
    part = path.with_name(path.name + ".part")
    digest = hashlib.sha256()
    try:
        with open(part, "wb") as out:
            while chunk := pdf.file.read(1 << 20):
                digest.update(chunk)
                out.write(chunk)
        converted = received_files.is_image(part)
        pages = received_files.make_pdf(part, path)
    except received_files.UnreadableFile as exc:
        received_files.remove_staged(path)
        protected = isinstance(exc, received_files.ProtectedFile)
        detail = _STAGED_PROTECTED_DETAIL if protected else _STAGED_UNREADABLE_DETAIL
        raise HTTPException(status_code=400, detail=detail) from None
    finally:
        received_files.remove_staged(part)
    reading = received_files.read_kind(received_files.first_page_text(path), pages)
    # What a record keeps of this file is the staged PDF's fingerprint (``_fingerprints``): the file
    # as received for a PDF, which is kept as it is; the PDF made of its pages for a scanned image.
    fingerprint = received_files.sha256_of(path) if converted else digest.hexdigest()
    return {
        "token": token,
        "pages": pages,
        "kind": reading.kind,
        "check": reading.check,
        "sha256": digest.hexdigest(),
        "uploaded_before": _uploaded_before(session, user, fingerprint),
    }


@router.get(
    "/combine/files/{token}/preview",
    responses={404: {"description": "No such staged file of the caller's."}},
)
def preview_received_file(token: str, user: User = Depends(current_active_user)):
    """A small PNG of the first page of one of the caller's staged files, so the uploader can see
    what each file is before the record is put together. Not cached by the browser."""
    path = received_files.staged_path(get_settings().upload_folder, user.id, token)
    if path is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)
    try:
        png = received_files.first_page_png(path)
    except received_files.UnreadableFile:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL) from None
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.delete("/combine/files/{token}")
def unstage_received_file(token: str, user: User = Depends(current_active_user)):
    """Delete one of the caller's staged files (the uploader removed it, or closed the dialog). A
    token that is unknown, already used or swept answers the same: there is nothing to delete."""
    path = received_files.staged_path(get_settings().upload_folder, user.id, token)
    if path is not None:
        received_files.remove_staged(path)
    return {"ok": True}


@router.get("/combine/doctors")
def combine_doctors():
    """The doctors the upload dialog offers - the header's own list (``reporting.DOCTORS``), so the
    two can never differ. The dialog has no record yet to read it from."""
    return {"doctors": list(DOCTORS)}


@router.post(
    "/combine",
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {
            "description": "No files, a file without its kind or no longer staged, a file that "
            "is not a readable PDF, the patient's name, ID, the date received or who sent the "
            "records missing, or a billing sheet field missing or not one the sheet can hold."
        },
        403: {"description": "A non-admin named another reviewer's account."},
        404: {"description": "The reviewer named is not an active account."},
    },
)
def combine_received_files(
    tokens: list[str] = Form(default=[]),
    kinds: list[str] = Form(default=[]),
    last_name: str = Form(default=""),
    first_name: str = Form(default=""),
    patient_id: str = Form(default=""),
    date_received: str = Form(default=""),
    records_from: str = Form(default=""),
    billing_form: dict[str, str] = Depends(_billing_form),
    owner: int | None = Form(default=None),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Put a record together from the files it arrived in (``services/received_files.py``).

    ``tokens`` name files the caller staged with ``POST .../combine/files``; they are joined in
    the order sent - the order the uploader confirmed - and ``kinds`` says what each one is, one per
    file. The staged files are deleted once the record is stored. The patient's last and first
    name, the patient ID, the date the records were received and who sent the records are
    required: the first four name the record the way the office names its files
    (``Last_First-ID-MMDDYYYY``) and fill its header. The rest is the office's billing sheet
    (``services/billing_sheet.py``, read by ``_billing_form``; ``_billing_at_upload`` says which
    fields are required): the
    type of visit, the appointment date (none for a supplemental report), the doctor - which is
    also the header's -, the interpreter, the claim numbers, the location, the previous office
    visit, the page count the sender's declaration states and - optional, worked out from the
    record when blank - the office count, the deposition pages and the reason they differ.

    The record goes into the TEAM QUEUE (the office's answer, 2026-11-25): it belongs to nobody
    until a reviewer starts Identify on it (``segment_start``), and every reviewer sees it,
    listed by when it is due (``GET /api/documents/queue``). ``owner`` (admins only) puts it in a
    named reviewer's account instead, as on the single upload. A record for an OUTSIDE VENDOR
    (``review_source``, 2026-12-10) is put together and its billing sheet made here, but nobody in
    house reviews it: it stays in the uploader's own records (or ``owner``'s) and never enters the
    queue.

    ONE file is not joined to anything (``received_files.combine``): the web app's only upload
    since 2026-11-26 is this one, and a record that came as one file is stored as it is.

    The joined file is the record as received: it is read like any other upload, identified when
    the reviewer starts Identify, and ``GET .../raw`` downloads it as it is. Nothing is refused for
    a file the office already has: the dialog warned when the file was added
    (``stage_received_file``), and the uploader chose to go on. Each part keeps its file's
    fingerprint, so a later upload of the same file is recognised; the audit row counts the files
    some record already held."""
    kinds = _received_kinds(tokens, kinds)
    last, first = last_name.strip(), first_name.strip()
    if not last or not first:
        raise HTTPException(status_code=400, detail=_COMBINE_NAME_DETAIL)
    typed_id = _typed_patient_id(patient_id)
    if not typed_id:
        raise HTTPException(status_code=400, detail=_COMBINE_ID_DETAIL)
    received = _form_date(date_received, _COMBINE_DATE_DETAIL)
    billing = _billing_at_upload(billing_form, known_doctors=DOCTORS)
    party = _records_from(records_from)
    reviewer = upload_owner(session, user, owner)
    staged = _staged_files(user, tokens)
    fingerprints = _fingerprints(staged)
    seen_before = sum(1 for fingerprint in fingerprints if uploaded_anywhere(session, fingerprint))

    document_id = str(uuid.uuid4())
    user_dir = os.path.join(get_settings().upload_folder, str(reviewer.id))
    os.makedirs(user_dir, exist_ok=True)
    stored_path = os.path.join(user_dir, document_id + ".pdf")
    parts = [
        replace(part, sha256=fingerprint)
        for part, fingerprint in zip(
            _combine_into(stored_path, staged, kinds), fingerprints, strict=True
        )
    ]
    page_count = parts[-1].end

    document = Document(
        id=document_id,
        user_id=reviewer.id,
        original_filename=safe_name(
            received_files.record_filename(last, first, typed_id, received),
            _RECORD_FALLBACK_NAME,
        ),
        stored_path=stored_path,
        sha256=_sha256(stored_path),
        page_count=page_count,
        patient_id=typed_id,
        patient_first_name=first,
        patient_last_name=last,
        received_on=received,
        received_parts=[part.as_dict() for part in parts],
        records_from=party,
        team_queue_since=_queued_at_upload(owner, billing["review_source"]),
        **billing,
    )
    session.add(document)
    session.commit()
    # Counts and ids only: the files' names carry the patient's name.
    detail = "1 file" if len(parts) == 1 else f"{len(parts)} files"
    if seen_before:
        detail += f", {seen_before} uploaded before"
    if reviewer.id != user.id:
        detail += f", for user {reviewer.id}"
    if document.team_queue_since is not None:
        detail += ", to the team queue"
    if document.review_source == billing_sheet.OUTSIDE_VENDOR:
        detail += ", outside vendor"
    audit(session, "combine_upload", user.id, document_id, detail=detail)
    for path in staged:
        received_files.remove_staged(path)
    # Read the pages now, with no model, as on the single upload.
    enqueue_upload_ocr(document_id, page_count)
    return {
        "id": document_id,
        "page_count": page_count,
        "parts": [part.as_dict() for part in parts],
        "in_team_queue": document.team_queue_since is not None,
        "outside_vendor": document.review_source == billing_sheet.OUTSIDE_VENDOR,
        **_patient_fields(session, document),
    }


@router.get("")
def list_documents(
    owner: int | None = None,
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """The records one user owns: the caller's own, or - for an admin only - the reviewer `owner`.

    An admin picks a reviewer to see just that reviewer's records, rather than everyone's at once
    (the lead reviewer's request: "select a user and see docs related to that user only"). For
    anyone else `owner` is IGNORED rather than refused, so a non-admin sending it gets their own
    list and learns nothing about another account."""
    owner_id = owner if owner is not None and user.is_superuser else user.id
    # A record waiting in the team queue is nobody's yet: it is listed by GET .../queue, not in
    # its uploader's records.
    documents = session.scalars(
        select(Document)
        .where(Document.user_id == owner_id, Document.team_queue_since.is_(None))
        .order_by(Document.created_at.desc())
        # `listing()` reads `active_job`, which iterates `self.jobs` - a lazy relationship, so
        # without this the comprehension below fires ONE query per document. Measured by counting
        # SELECTs: 1 document -> 3, 5 -> 7, 20 -> 22, 45 -> 47. Exactly linear, and 45 documents is
        # a real account on the box today. With the option it is 3 at any size.
        #
        # The sibling problem two lines down was already solved in this spirit - the grouped
        # `counts` query exists so the loop does not touch `review_rows` per document - and the
        # jobs relationship was simply missed.
        #
        # Loads ALL of a document's jobs rather than only the active one, DELIBERATELY. SQLAlchemy
        # can filter a loader option (`Document.jobs.and_(...)`) and that would load less, but then
        # `document.jobs` silently holds a partial collection on these instances and the next
        # reader to iterate it gets a wrong answer with nothing to say so. `active_job` is the only
        # consumer (models.py) and it re-filters, so the honest collection costs one query and no
        # ambiguity.
        .options(selectinload(Document.jobs))
    ).all()
    # One grouped count for the landing table (touching each document's rows would load every
    # full row set per request).
    counts = dict(
        session.execute(
            select(ReviewRow.document_id, func.count(ReviewRow.id))
            .join(Document, Document.id == ReviewRow.document_id)
            .where(Document.user_id == owner_id)
            .group_by(ReviewRow.document_id)
        )
        .tuples()
        .all()
    )
    return [doc.listing() | {"rows_count": counts.get(doc.id, 0)} for doc in documents]


@router.get("/queue")
def list_team_queue(
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """The TEAM QUEUE: every record that belongs to nobody yet, whoever uploaded it, for every
    reviewer (the office's answer, 2026-11-25: whoever decides what to run next sees them all).
    Listed like D1, oldest first; the page orders them by when they are due. The uploader's
    file name is shown to everyone here: the records are the office's, not one reviewer's.

    Declared before ``GET /{document_id}``, which would otherwise take "queue" for an id.
    """
    documents = session.scalars(
        select(Document)
        .where(Document.team_queue_since.is_not(None))
        .order_by(Document.team_queue_since)
        .options(selectinload(Document.jobs))
    ).all()
    uploaders = dict(
        session.execute(
            select(User.id, User.name).where(User.id.in_({doc.user_id for doc in documents}))
        )
        .tuples()
        .all()
    )
    # A record in the queue has no rows (taking it starts Identify, which makes them); counted
    # anyway, so the list answers in D1's shape.
    counts = dict(
        session.execute(
            select(ReviewRow.document_id, func.count(ReviewRow.id))
            .join(Document, Document.id == ReviewRow.document_id)
            .where(Document.team_queue_since.is_not(None))
            .group_by(ReviewRow.document_id)
        )
        .tuples()
        .all()
    )
    return [
        doc.listing()
        | {
            "rows_count": counts.get(doc.id, 0),
            "uploaded_by": uploaders.get(doc.user_id) or "",
            # Only the uploader may delete it (`delete_document`): the page offers Delete to them.
            "uploaded_by_me": doc.user_id == user.id,
        }
        for doc in documents
    ]


def _editor_row(row: ReviewRow) -> dict:
    """``as_row()`` plus ``ruled_paperwork``: did a high-precision rule name this TITLE as
    administrative paperwork?

    Category 100 answers two unrelated questions - "this is paperwork" and "nothing identified
    this" - and a reviewer cannot tell them apart on screen, so the second cannot be checked by
    hand (issue #144). Replaying ``match_rules`` here separates them for free: it is pure, reads
    no DB and no catalog, and it is the same function the pipeline itself consulted.

    Deliberately title-derived ONLY, rather than answering "could this be identified?" outright.
    The reviewer edits ``category`` live in the editor, so the client combines the two and the
    filter follows a re-classification without waiting for a save. A row whose rule verdict is
    some OTHER category reports False, not True: it sits at 100 only because it was segmented
    before that rule shipped, which is a row to look at rather than settled paperwork.
    """
    return row.as_row() | {
        "ruled_paperwork": match_rules(row.title or "") == DEFAULT_ID,
        # Which cascade path decided the category, frozen at segment time (#188). This and
        # `ruled_paperwork` answer DIFFERENT questions and the filter needs both: `ruled_paperwork`
        # is a live replay, so it catches a row a rule shipped SINCE now disputes, while `method`
        # is the only record of how confident the cascade was when it actually ran. NULL means the
        # row predates the column, and the filter shows those unchanged.
        "method": row.method,
    }


def _auto_merged_pieces(session: Session, document: Document) -> dict[tuple[int, int], list[dict]]:
    """The pieces of every row AUTO_MERGE_VISIT_PIECES or AUTO_MERGE_EVALUATION_PIECES makes,
    keyed by the row's pages (an evaluation's spans start on a 12 or 13 row, a visit's never do).

    Recomputed from the newest segment job's `segment_rows` (the machine's pieces, never merged) by
    the same deterministic rule that merged them, so nothing has to be stored. A reviewer row whose
    pages still match one of these spans is offered "Split back"; once the reviewer changes those
    pages, there is nothing to split back. Each piece carries its category's include default, as
    `segment_document` gives a row it writes. Empty when both settings are off.
    """
    settings = get_settings()
    if not (settings.auto_merge_visit_pieces or settings.auto_merge_evaluation_pieces):
        return {}
    rows = newest_draft_pieces(session, document.id)
    if not rows:
        return {}
    spans: dict[tuple[int, int], list[dict]] = {}
    if settings.auto_merge_evaluation_pieces:
        spans.update(merged_evaluation_pieces(rows))
    if settings.auto_merge_visit_pieces:
        spans.update(auto_merge_pieces(rows))
    return {
        span: [
            piece | {"include": catalog.summarize_default_for(session, piece["category"])}
            for piece in run
        ]
        for span, run in spans.items()
    }


def _left_out(session: Session, document: Document) -> set[tuple[int, int]]:
    """The pages of every document in this record whose summaries are all left out of the export
    on the Summaries tab (`bundles.left_out_spans`)."""
    return bundles.left_out_spans(
        session.execute(
            select(Summary.row_start, Summary.row_end, Summary.excluded).where(
                Summary.document_id == document.id
            )
        )
        .tuples()
        .all()
    )


def _editor_rows(session: Session, document: Document) -> list[dict]:
    """Every review row for the editor (`_editor_row`), with ``merged_pieces`` on a row the
    automatic visit merge made and the reviewer has not re-spanned (`_auto_merged_pieces`),
    ``left_out_of_export`` on a row whose summaries are all left out of the export (`_left_out`),
    which the bundle page needs to list what a bundle download holds, and ``category_check`` on a
    row whose category needs a look (`row_checks.category_checks`: the reason and the category it
    was worked out for), which the workbench's "Needs a look" filter reads. All three are
    read-only: the client never sends them back."""
    pieces = _auto_merged_pieces(session, document)
    left_out = _left_out(session, document)
    rows = [_editor_row(row) for row in document.review_rows]
    checks = category_checks(session, document.id, rows)
    return [
        row
        | (
            {"merged_pieces": pieces[(row["start"], row["end"])]}
            if (row["start"], row["end"]) in pieces
            else {}
        )
        | ({"left_out_of_export": True} if (row["start"], row["end"]) in left_out else {})
        | (
            {"category_check": checks[(row["start"], row["end"])]}
            if (row["start"], row["end"]) in checks
            else {}
        )
        for row in rows
    ]


@router.get("/{document_id}")
def get_document(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    # An admin opening another reviewer's record leaves a row under the admin, so who looked at
    # which record is on file. An owner reading their own record is not audited, as before.
    if document.user_id != user.id:
        audit(session, "view_record", user.id, document.id)
    payload = document.listing() | _patient_fields(session, document)
    payload["rows"] = _editor_rows(session, document)
    payload["categories"] = catalog.get_category_options(session)
    # Served with the record for the same reason `categories` is: the dropdown needs the
    # names and the Word renderer needs the fonts, and one list in the backend is what stops
    # the two drifting. The frontend never holds its own copy.
    payload["doctors"] = list(DOCTORS)
    payload["letter_types"] = list(LETTER_TYPES)
    # Whose record this is, so the workbench can say so when an admin has opened another
    # reviewer's record. Name and id only; the email stays out of the page.
    owner = session.get(User, document.user_id)
    payload["owner"] = {"id": document.user_id, "name": (owner.name if owner else None) or ""}
    return payload


def _header_shape(data: dict) -> dict:
    """Map the extraction service's neutral keys onto the persisted header shape the FE uses."""
    return {
        "patient_first_name": data.get("first_name", ""),
        "patient_last_name": data.get("last_name", ""),
        "patient_dob": data.get("dob", ""),
        "law_firm": data.get("lawfirm", ""),
    }


@router.post("/{document_id}/extract-header")
def extract_header_route(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Re-extract {patient_first_name, patient_last_name, patient_dob, law_firm} from the record's
    first pages (Vertex) AND persist them onto the document, so a single detect is available
    everywhere (Review, Summaries, Export, bundles) without a separate Save. On a PipelineError
    nothing is persisted, and a field the extraction did not FIND does not overwrite a stored one.
    The letter fields `HEADER_PREFILL_FIELDS` turns on are added to the reply and stored only where
    still empty. Sync-AI: FastAPI runs this sync handler in its threadpool."""
    pages = list(range(1, min(15, document.page_count) + 1))
    try:
        data = extract_header(document.stored_path, pages)
    except PipelineError as exc:
        return _pipeline_error_response(document.id, exc)
    data["dob"] = date_of_birth(session, document, data["dob"])
    # "" means NOT FOUND, not "the record says this field is empty": `_HEADER_SCHEMA` asks the model
    # for '' when a field is absent, `extract_header` coerces a missing key the same way, and
    # `_BLANK` is that shape for the whole response when the OCR came back empty. So an empty field
    # is the ABSENCE of a detection, and persisting it over a stored value replaces something a
    # reviewer may have typed with nothing - while both callers report success ("Header detected and
    # saved." in review/header-bar, "Header details filled from the record." in the bundle aside).
    #
    # This is not the re-detect that header-bar's own comment describes ("once any header value is
    # stored, the button re-detects (overwrites) rather than first-fills"): a value found again
    # still wins, including a corrected one. Only nothing loses to something. Clearing a field
    # deliberately is PUT /header, where a reviewer's edit is the input and may blank it for real.
    #
    # Keyed off `_header_shape`, whose keys ARE the persisted attribute names, so a fifth field
    # added there is covered without anyone remembering this loop.
    shape = _header_shape(data)
    for field, found in shape.items():
        if found:
            setattr(document, field, found)
        elif field == "patient_dob" and not usable_date_of_birth(
            document.patient_dob or "", today_year=date.today().year
        ):
            # The one field a stored value does not win: a date of birth that is not a
            # date is what this detect is being asked to clear. "Not Found" is stored on
            # the live box, in the box a reviewer reads as the patient's date of birth,
            # and with nothing found a stored value would otherwise simply be kept.
            setattr(document, field, "")
            shape[field] = ""
        else:
            shape[field] = getattr(document, field) or ""
    # The covering letter's fields `HEADER_PREFILL_FIELDS` turned on are FIRST-FILLED instead: only
    # an empty one is written, so a reviewer's typed value survives a re-detect.
    letter_filled = prefill_letter_fields(document, data)
    for field in HEADER_LETTER_FIELDS:
        if field in data:
            stored = getattr(document, field)
            shape[field] = "" if stored is None else str(stored)
    session.commit()
    # Field names only, never the values: they are the patient's name and date of birth.
    filled = sorted(
        [field for field, found in _header_shape(data).items() if found] + letter_filled
    )
    audit(session, "header.extract", user.id, document.id, detail="filled=" + ",".join(filled))
    # The MERGED view, so the two callers show what is stored rather than the raw extraction - a
    # kept field would otherwise vanish from the form while surviving in the database.
    return shape


# Every document column `put_header` writes, for the audit's "which fields changed".
_HEADER_FIELDS = (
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


def _pages_received(raw: str) -> int | None:
    """The cover sheet's page count, or None when the box is empty or unusable.

    None rather than 0, and the two are different answers: None means nobody has said, and
    the export then falls back to the PDF's own count exactly as it did before this field
    existed. A stored 0 would instead assert that zero pages were received.

    A negative is discarded for the same reason a typo is - there is no page -5, and the
    number lands in a sentence a client reads."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _header_value(document: Document, field: str):
    """A header field as the reviewer sees it: Pages received not typed is the office count."""
    if field == "pages_received":
        return document.letter_pages_received()
    return getattr(document, field)


def _typed_pages_received(document: Document, raw: str) -> int | None:
    """What `put_header` stores for Pages received: None for a value equal to the office count.

    The box shows the typed office count when nobody typed Pages received (`Document.listing`),
    and the header saves itself whole, so it sends that count back on any edit. Stored as typed
    it would stop following the count when the uploader corrects it (Edit upload, the billing
    sheet); stored as None it shows, and the letter counts, the same number - and keeps
    following."""
    typed = _pages_received(raw)
    if typed is not None and typed == document.office_pages():
        return None
    return typed


@router.put("/{document_id}/header")
def put_header(
    payload: HeaderPayload,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Persist the reviewer-edited report header on the document."""
    before = {field: _header_value(document, field) for field in _HEADER_FIELDS}
    document.patient_first_name = payload.patient_first_name
    document.patient_last_name = payload.patient_last_name
    document.patient_dob = payload.patient_dob
    document.law_firm = payload.law_firm
    document.attorney_name = payload.attorney_name
    document.doctor = payload.doctor
    # An unrecognised letter type is stored as empty rather than rejected. The value only
    # selects a phrase in the opening paragraph, and `reporting.LETTER_LABELS` already omits
    # the clause for anything it does not know - so a bad value degrades to today's sentence
    # instead of costing the reviewer the rest of the header they just typed.
    document.letter_type = payload.letter_type if payload.letter_type in LETTER_TYPES else ""
    document.letter_date = payload.letter_date
    document.pages_received = _typed_pages_received(document, payload.pages_received)
    session.commit()
    # Which fields changed, by name - never the values, which are the patient's details.
    # An unset field and a blank one are the same "nothing", so "" over None is not a change.
    changed = sorted(
        f for f in _HEADER_FIELDS if (_header_value(document, f) or "") != (before[f] or "")
    )
    audit(session, "header.edit", user.id, document.id, detail="changed=" + ",".join(changed))
    return document.listing()


@router.put(
    "/{document_id}/patient-id",
    responses={400: {"description": "The patient ID is too long to be one."}},
)
def set_patient_id(
    payload: PatientIdPayload,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Set the record's patient ID by hand, or clear it with an empty string.

    For a record whose file name did not carry one, or carried the wrong one. Stored cleaned
    (`patient_ids.clean`: letters and digits, upper-case). Allowed while a job runs - it touches
    no row. Answers with the record's list entry plus how many other records carry the ID."""
    _store_patient_id(session, document, user, _typed_patient_id(payload.patient_id))
    return document.listing() | _patient_fields(session, document)


def _store_patient_id(session: Session, document: Document, user: User, value: str | None) -> None:
    """Store ``value`` as the record's patient ID and audit it; an unchanged value writes nothing.
    `audit` commits the ID with its row."""
    if value == document.patient_id:
        return
    document.patient_id = value
    # Set or cleared, never the value: the ID is the patient's.
    audit(session, "patient_id.edit", user.id, document.id, detail="set" if value else "cleared")
    _remark_reviewed_before(session, document)


def _remark_reviewed_before(session: Session, document: Document) -> None:
    """Re-read which of the record's entries the patient's earlier-finished records already
    covered, after its patient ID changed (`previous_reviews.mark_reviewed_before`, against the
    record's own last summarize run). Best effort: the ID is already stored, so a failure is logged
    and the highlights wait for the next summarize run."""
    try:
        if previous_reviews.mark_reviewed_before(session, document):
            logger.info("document %s: entries reviewed before re-read", document.id)
        session.commit()
    except Exception as exc:  # noqa: BLE001 - the ID change must not fail on the highlight
        session.rollback()
        logger.warning(
            "could not re-read earlier reviews on document %s: %s",
            document.id,
            type(exc).__name__,
        )


def _iso(value: date | None) -> str:
    """A date as ``YYYY-MM-DD`` (the browser's date box), or empty."""
    return value.isoformat() if value else ""


def _count_text(value: int | None) -> int | str:
    """A stored count, or empty for none: the box is blank, never a real answer of zero."""
    return "" if value is None else value


def _yes_no_text(value: bool | None) -> str:
    """``yes`` / ``no`` for a stored answer, or empty for none."""
    if value is None:
        return ""
    return "yes" if value else "no"


def _billing_response(session: Session, document: Document) -> dict:
    """The record's billing sheet as the billing sheet dialog shows and edits it (D6c, D6d): the
    typed fields as strings, empty for unset; the two counts worked out from the record
    (``counted``: the office count always, the deposition pages null while ``pages_unread`` of its
    ``pages_counted`` pages wait to be read); the counts typed over them; and the doctors the
    dropdown offers."""
    read = billing_sheet.reading(session, document)
    counts = read.counts
    return {
        "visit_type": document.visit_type or "",
        "appointment_date": _iso(document.appointment_date),
        "doctor": document.doctor or "",
        "interpreter": _yes_no_text(document.interpreter),
        "claim_numbers": document.claim_numbers or "",
        "location": document.location or "",
        "previous_visit": _iso(document.previous_visit),
        "declared_pages": _count_text(document.declared_pages),
        "discrepancy_reason": document.discrepancy_reason or "",
        "records_from": document.records_from or "",
        "received_on": _iso(document.received_on),
        "office_count": _count_text(document.office_count),
        "depo_pages": document.depo_pages or "",
        "outside_vendor": document.review_source == billing_sheet.OUTSIDE_VENDOR,
        "sub_rosa": document.sub_rosa or "",
        "counted": {"office": counts.office, "depo": counts.depo},
        "pages_counted": read.counted,
        "pages_unread": read.unread,
        "doctors": list(DOCTORS),
    }


def _billing_fields(payload: BillingPayload, document: Document) -> dict:
    """The sheet's fields as typed on D6d, checked; a 400 for a value the sheet cannot hold. Every
    field may be blank. A visit with no appointment (a supplemental report, late meds) drops its
    date. A doctor already stored that is not on today's list is kept as it is."""
    doctors = DOCTORS + ((document.doctor,) if document.doctor else ())
    visit = _choice(
        payload.visit_type, billing_sheet.VISIT_TYPES, _BILLING_VISIT_DETAIL, required=False
    )
    appointment = _optional_date(payload.appointment_date, _COMBINE_APPOINTMENT_DETAIL)
    fields = {
        "visit_type": visit,
        "appointment_date": None if visit in billing_sheet.NO_APPOINTMENT else appointment,
        "doctor": _choice(payload.doctor, doctors, _BILLING_DOCTOR_DETAIL, required=False),
        "interpreter": _yes_no(payload.interpreter, required=False),
        "claim_numbers": _short_text(payload.claim_numbers, _BILLING_CLAIM_DETAIL),
        "location": _short_text(payload.location, _BILLING_LOCATION_DETAIL),
        "previous_visit": _optional_date(payload.previous_visit, _BILLING_PREVIOUS_DETAIL),
        "declared_pages": _whole_number(payload.declared_pages, _BILLING_DECLARED_DETAIL),
        "discrepancy_reason": _short_text(payload.discrepancy_reason, _BILLING_REASON_DETAIL),
        "records_from": _choice(
            payload.records_from, received_files.PARTIES, _COMBINE_PARTY_DETAIL, required=False
        ),
        "office_count": _whole_number(payload.office_count, _BILLING_OFFICE_DETAIL),
        "depo_pages": _page_counts(payload.depo_pages, _BILLING_DEPO_DETAIL),
    }
    # How long the sub rosas were: an outside vendor's record only, and kept as it is when the
    # form does not send it (a page opened before it was asked).
    if payload.sub_rosa is not None:
        fields["sub_rosa"] = _vendor_sub_rosa(
            payload.sub_rosa, billing_sheet.review_source(document.review_source)
        )
    return fields


def _store_billing(session: Session, document: Document, user: User, fields: dict) -> None:
    """Store the sheet's fields and audit which changed - by name, never the values, which are the
    patient's. An unset field and a blank one are the same nothing; "no interpreter" (False) and
    a count of 0 are answers, so saving them again changes nothing. `audit` commits both."""
    changed = sorted(
        name
        for name, value in fields.items()
        if _stored_value(getattr(document, name)) != _stored_value(value)
    )
    for name, value in fields.items():
        setattr(document, name, value)
    audit(session, "billing.edit", user.id, document.id, detail="changed=" + ",".join(changed))


@router.get("/{document_id}/billing")
def get_billing_sheet(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
):
    """The record's billing sheet (``services/billing_sheet.py``), for the billing sheet dialog:
    what the uploader typed, and the office count and deposition pages worked out from the record
    once its pages are read."""
    return _billing_response(session, document)


@router.put(
    "/{document_id}/billing",
    responses={400: {"description": "A field holds a value the billing sheet cannot."}},
)
def set_billing_sheet(
    payload: BillingPayload,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Edit the record's billing sheet: every field the uploader typed, the reason the counts
    differ, and a count typed over a worked-out one (blank goes back to the worked-out count).
    Allowed while a job runs - it touches no row. Answers as ``GET``."""
    _store_billing(session, document, user, _billing_fields(payload, document))
    return _billing_response(session, document)


_EDIT_NOT_RECEIVED_DETAIL = "Only a record made with Upload records can be edited this way."
_EDIT_NO_FILES_DETAIL = "A record needs at least one file."
_EDIT_STALE_DETAIL = (
    "This record's files were changed a moment ago. Close this and open Edit upload again."
)
_EDIT_LOCKED_DETAIL = (
    "The files can no longer be changed: identification has started on this record. Everything "
    "else can."
)


def _upload_to_edit(
    document: Document = Depends(get_owned_document),
    user: User = Depends(current_active_user),
) -> Document:
    """The record whose upload is opened for editing ("Edit upload"; the office's ask,
    2026-11-30): the caller's own - the uploader's while it waits in the team queue, the
    reviewer's who took it after - or any record, for an admin. Another reviewer, who may open a
    record in the queue, cannot change it: 404, as for a record that is not theirs. A record not
    made with the upload form (``received_on`` unset) has no upload to edit: 409."""
    if document.user_id != user.id and not user.is_superuser:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)
    if document.received_on is None:
        raise HTTPException(status_code=409, detail=_EDIT_NOT_RECEIVED_DETAIL)
    return document


def _known_doctors(document: Document) -> tuple[str, ...]:
    """Today's doctors, and the record's own if it is no longer on the list (kept as it is)."""
    if document.doctor and document.doctor not in DOCTORS:
        return (*DOCTORS, document.doctor)
    return DOCTORS


def _upload_response(session: Session, document: Document) -> dict:
    """What was given at upload, as "Edit upload" shows it: the fields as the form sends them
    (``""`` for unset; ``interpreter`` ``yes``, ``no`` or ``""``; dates ``YYYY-MM-DD``), the
    files the record was put together from in their order (``part`` is the index the edit sends
    back), ``files_version`` (the record's file, which a change of files is checked against),
    whether the files can still change (``files_locked``), and the doctors the form offers."""
    parts = upload_edit.current_parts(document)
    return {
        "last_name": document.patient_last_name or "",
        "first_name": document.patient_first_name or "",
        "patient_id": document.patient_id or "",
        "date_received": _iso(document.received_on),
        "records_from": document.records_from or "",
        "visit_type": document.visit_type or "",
        "appointment_date": _iso(document.appointment_date),
        "doctor": document.doctor or "",
        "interpreter": _yes_no_text(document.interpreter),
        "claim_numbers": document.claim_numbers or "",
        "location": document.location or "",
        "previous_visit": _iso(document.previous_visit),
        "declared_pages": "" if document.declared_pages is None else str(document.declared_pages),
        "office_count": "" if document.office_count is None else str(document.office_count),
        "depo_pages": document.depo_pages or "",
        "discrepancy_reason": document.discrepancy_reason or "",
        "review_source": billing_sheet.review_source(document.review_source),
        "sub_rosa": document.sub_rosa or "",
        "files": [
            {
                "part": index,
                "kind": part.kind,
                "start": part.start,
                "end": part.end,
                "pages": part.end - part.start + 1,
                "sha256": part.sha256,
            }
            for index, part in enumerate(parts)
        ],
        "files_version": document.sha256,
        "files_locked": upload_edit.files_locked(session, document.id),
        "doctors": list(_known_doctors(document)),
    }


def _upload_fields(payload: UploadEditPayload, document: Document) -> dict:
    """The record's fields as edited, checked as on ``POST .../combine`` - the same 400s, in the
    same order."""
    last, first = payload.last_name.strip(), payload.first_name.strip()
    if not last or not first:
        raise HTTPException(status_code=400, detail=_COMBINE_NAME_DETAIL)
    typed_id = _typed_patient_id(payload.patient_id)
    if not typed_id:
        raise HTTPException(status_code=400, detail=_COMBINE_ID_DETAIL)
    received = _form_date(payload.date_received, _COMBINE_DATE_DETAIL)
    counts = {
        "office_count": payload.office_count,
        "depo_pages": payload.depo_pages,
        "discrepancy_reason": payload.discrepancy_reason,
        "review_source": payload.review_source,
        "sub_rosa": payload.sub_rosa,
    }
    billing = _billing_at_upload(
        {
            "visit_type": payload.visit_type,
            "appointment_date": payload.appointment_date,
            "doctor": payload.doctor,
            "interpreter": payload.interpreter,
            "claim_numbers": payload.claim_numbers,
            "location": payload.location,
            "previous_visit": payload.previous_visit,
            "declared_pages": payload.declared_pages,
            **{name: sent or "" for name, sent in counts.items()},
        },
        known_doctors=_known_doctors(document),
    )
    # A form that does not send them - a page opened before the upload asked for them - leaves
    # the counts and the reason typed on the billing sheet, and who reviews the records, as they
    # are.
    for name, sent in counts.items():
        if sent is None:
            del billing[name]
    # The sub rosas typed while who reviews it was not sent: kept for the record's own reviewer.
    if payload.sub_rosa is not None and payload.review_source is None:
        billing["sub_rosa"] = _vendor_sub_rosa(
            payload.sub_rosa, billing_sheet.review_source(document.review_source)
        )
    return {
        "patient_last_name": last,
        "patient_first_name": first,
        "patient_id": typed_id,
        "received_on": received,
        "records_from": _records_from(payload.records_from),
        **billing,
    }


def _staged_source(user: User, token: str, kind: str, position: int) -> upload_edit.Source:
    """A file added on the edit, from the caller's staging folder; a 400 naming its place when it
    is no longer there."""
    path = received_files.staged_path(get_settings().upload_folder, user.id, token)
    if path is None or not path.is_file():
        raise HTTPException(
            status_code=400, detail=f"File {position} is no longer on the server. Add it again."
        )
    return upload_edit.Source(kind, path=path, sha256=received_files.sha256_of(path))


def _edit_sources(
    payload: UploadEditPayload, current: list[received_files.Part], user: User
) -> list[upload_edit.Source] | None:
    """The record's files in their new order, or None when the edit leaves them as they are. A
    400 for no file, a kind that is not one of ``received_files.KINDS``, a file no longer staged
    or the same file twice; a 409 for a file of the record that is not one (the form is older
    than the record's files)."""
    if payload.files is None:
        return None
    if not payload.files:
        raise HTTPException(status_code=400, detail=_EDIT_NO_FILES_DETAIL)
    sources: list[upload_edit.Source] = []
    for position, item in enumerate(payload.files, start=1):
        if item.kind not in received_files.KINDS:
            raise HTTPException(status_code=400, detail=_COMBINE_KINDS_DETAIL)
        if item.part is not None and 0 <= item.part < len(current) and item.token is None:
            sha256 = current[item.part].sha256
            sources.append(upload_edit.Source(item.kind, part=item.part, sha256=sha256))
        elif item.part is None and item.token:
            sources.append(_staged_source(user, item.token, item.kind, position))
        else:
            raise HTTPException(status_code=409, detail=_EDIT_STALE_DETAIL)
    _refuse_a_file_twice(sources)
    return sources


def _refuse_a_file_twice(sources: list[upload_edit.Source]) -> None:
    """400 when two of the files are the same file - one of the record's twice, or a file added
    that the record already holds or that was added twice: its pages would be reviewed twice. A
    file of the record from before the fingerprints were kept is known by its place only."""
    seen: dict[str, int] = {}
    for position, source in enumerate(sources, start=1):
        keys = [f"part:{source.part}"] if source.part is not None else []
        if source.sha256:
            keys.append(f"sha:{source.sha256}")
        earlier = next((seen[key] for key in keys if key in seen), None)
        if earlier is not None:
            raise HTTPException(
                status_code=400,
                detail=f"File {position} is the same file as file {earlier}. Remove one of them.",
            )
        for key in keys:
            seen[key] = position


def _new_stored_path(document: Document) -> str:
    """Where a record's rebuilt PDF goes: beside its file, under a new name. A reading under way
    keeps the old path and is told the file changed (``page_text._still_reads``)."""
    folder = os.path.dirname(document.stored_path)
    return os.path.join(folder, f"{document.id}-{uuid.uuid4().hex[:12]}.pdf")


def _swap_refused(session: Session, document: Document, old_path: str, old_parts) -> str | None:
    """With the record's row locked: why its new file cannot be put in place - its files changed
    while it was built, or identification started - or None."""
    session.execute(
        select(Document)
        .where(Document.id == document.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if document.stored_path != old_path or document.received_parts != old_parts:
        return _EDIT_STALE_DETAIL
    if upload_edit.files_locked(session, document.id):
        return _EDIT_LOCKED_DETAIL
    return None


def _rebuild_files(
    session: Session,
    document: Document,
    current: list[received_files.Part],
    sources: list[upload_edit.Source],
) -> str:
    """Put the record's PDF together again in the edit's order (``upload_edit.rebuild``) and make
    it the record's file: the pages already read move with their file, the record's row locked so
    no job can start and no reading can store a page meanwhile. Nothing is committed here.
    Returns the previous file, deleted once the change is committed. A 409, deleting the new file,
    when the record's files changed while it was built, or identification started."""
    new_path = _new_stored_path(document)
    try:
        parts, moves = upload_edit.rebuild(document.stored_path, current, sources, new_path)
    except received_files.UnreadableFile as exc:
        raise HTTPException(
            status_code=400,
            detail=f"File {exc.position} is not a readable PDF. Nothing was changed.",
        ) from None
    old_path = document.stored_path
    refused = _swap_refused(session, document, old_path, document.received_parts)
    if refused is not None:
        session.rollback()
        upload_edit.remove_file(new_path)
        raise HTTPException(status_code=409, detail=refused)
    upload_edit.move_page_texts(session, document.id, moves)
    document.stored_path = new_path
    document.sha256 = _sha256(new_path)
    document.page_count = parts[-1].end
    document.received_parts = [part.as_dict() for part in parts]
    return old_path


def _files_change(
    session: Session,
    document: Document,
    sources: list[upload_edit.Source] | None,
    files_version: str,
) -> tuple[str, str | None]:
    """Apply the edit's files: nothing when they stay as they are; the kinds alone when only
    those changed; otherwise the record's PDF put together again. Returns what the audit row says
    of the files (``""`` for nothing) and the previous file to delete once committed, if any."""
    current = upload_edit.current_parts(document)
    if sources is None or upload_edit.same_kinds(current, sources):
        return "", None
    if files_version != document.sha256:
        raise HTTPException(status_code=409, detail=_EDIT_STALE_DETAIL)
    if upload_edit.files_locked(session, document.id):
        raise HTTPException(status_code=409, detail=_EDIT_LOCKED_DETAIL)
    if upload_edit.same_files(current, sources):
        relabelled = upload_edit.relabelled(current, sources)
        document.received_parts = [part.as_dict() for part in relabelled]
        return "files: kinds", None
    old_path = _rebuild_files(session, document, current, sources)
    count = len(sources)
    return f"files: {count} put together again", old_path


@router.get(
    "/{document_id}/upload",
    responses={409: {"description": "The record was not made with the upload form."}},
)
def get_upload(
    document: Document = Depends(_upload_to_edit),
    session: Session = Depends(get_db),
):
    """What was given when the record was uploaded, for "Edit upload" (``_upload_response``)."""
    return _upload_response(session, document)


@router.get(
    "/{document_id}/upload/files/{part}/preview",
    responses={
        404: {"description": "No such file of the record."},
        409: {"description": "The record was not made with the upload form."},
    },
)
def preview_upload_file(part: int, document: Document = Depends(_upload_to_edit)):
    """A small PNG of the first page of one of the files the record was put together from (its
    index in GET .../upload's ``files``), as D2d shows a file just added. Not cached."""
    parts = upload_edit.current_parts(document)
    if not 0 <= part < len(parts):
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)
    try:
        png = received_files.page_png(document.stored_path, parts[part].start)
    except received_files.UnreadableFile:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL) from None
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


def _record_name(fields: dict) -> str:
    """The record's name made from its edited fields, as at upload (``Last_First-ID-MMDDYYYY``)."""
    name = received_files.record_filename(
        fields["patient_last_name"],
        fields["patient_first_name"],
        fields["patient_id"],
        fields["received_on"],
    )
    return safe_name(name, _RECORD_FALLBACK_NAME)


def _follow_review_source(session: Session, document: Document, fields: dict) -> str | None:
    """Move an edited record into or out of the team queue when the edit changes who reviews it:
    out of the queue for an outside vendor (it stays with its uploader, whose `user_id` it keeps
    there); back into it, in house, when nobody has started it and nobody chose its account
    (`team_queue.join_queue`). Nothing is committed here. Returns what the audit row says, or
    None."""
    wanted = fields.get("review_source")
    if wanted is None or wanted == billing_sheet.review_source(document.review_source):
        return None
    if wanted == billing_sheet.OUTSIDE_VENDOR:
        if document.team_queue_since is None:
            return None
        document.team_queue_since = None
        return "out of the team queue"
    return "to the team queue" if team_queue.join_queue(session, document) else None


def _store_upload(
    session: Session, document: Document, user: User, fields: dict, files_note: str | None
) -> list[str]:
    """Set the record's edited fields and its name made from them, and audit the edit; `audit`
    commits them with its row. Answers the names of the fields that changed."""
    # Compared as stored: a box left blank is None either way, while a count of 0 - or "no
    # interpreter", False - is an answer, not a blank.
    changed = sorted(
        name
        for name, value in fields.items()
        if _stored_value(getattr(document, name)) != _stored_value(value)
    )
    for name, value in fields.items():
        setattr(document, name, value)
    document.original_filename = _record_name(fields)
    notes = [f"changed={','.join(changed)}"] if changed else []
    if files_note:
        notes.append(files_note)
    # Field names and counts only: the values are the patient's.
    audit(session, "upload.edit", user.id, document.id, detail="; ".join(notes) or "unchanged")
    return changed


def _stored_value(value):
    """A field's value as it compares: an empty string is the same nothing as None."""
    return None if value == "" else value


def _after_rebuild(document: Document, sources: list[upload_edit.Source], old_path: str) -> None:
    """Once a rebuilt record is committed: delete its previous file and the files staged for it,
    and queue the reading of its pages added (the pages kept were moved already)."""
    upload_edit.remove_file(old_path)
    for source in sources:
        if source.path is not None:
            received_files.remove_staged(source.path)
    enqueue_upload_ocr(document.id, document.page_count)


@router.put(
    "/{document_id}/upload",
    responses={
        400: {
            "description": "A field missing or not one the record can hold, no file, a file no "
            "longer staged or not a readable PDF, or the same file twice."
        },
        409: {
            "description": "The record was not made with the upload form, its files changed "
            "since the form was opened, or identification has started and the files cannot change."
        },
    },
)
def set_upload(
    payload: UploadEditPayload,
    document: Document = Depends(_upload_to_edit),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Change what was given when the record was uploaded ("Edit upload"; the office's ask,
    2026-11-30; ``services/upload_edit.py``): every field of ``POST .../combine``, checked as
    there, the record named from them again - and its files: their order, their kinds, a file
    added (staged with ``POST .../combine/files``) or removed.

    The fields are changed at once, even while a job runs (they touch no row); the patient's name
    is the header's own. A change of FILES rebuilds the record's PDF from its own file - each of
    the files it was put together from is a page range of it - with the pages already read moved
    with their file, and queues the reading of the pages added. It is refused (409) once
    identification has started (``upload_edit.files_locked``): every row and summary is tied to
    page numbers. Answers as GET, plus the record's pages, whether its PDF was rebuilt
    (``rebuilt``), whether it waits in the team queue and how many other records carry the ID."""
    fields = _upload_fields(payload, document)
    sources = _edit_sources(payload, upload_edit.current_parts(document), user)
    files_note, old_path = _files_change(session, document, sources, payload.files_version)
    queue_note = _follow_review_source(session, document, fields)
    note = "; ".join(n for n in (files_note, queue_note) if n) or None
    changed = _store_upload(session, document, user, fields, note)
    if old_path is not None:
        _after_rebuild(document, sources or [], old_path)
    if "patient_id" in changed:
        _remark_reviewed_before(session, document)
    return _upload_response(session, document) | {
        "page_count": document.page_count,
        "rebuilt": old_path is not None,
        "in_team_queue": document.team_queue_since is not None,
        "patient_records": patient_ids.other_records(session, document),
    }


@router.put("/{document_id}/completed")
def set_completed(
    payload: CompletedPayload,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Mark the record Completed on the records list, or clear the mark.

    A reviewer asked for it (2026-11-05), like Outlook's "Categorize": to see which records are
    fully reviewed and downloaded without searching the log for the patient. The mark is the
    reviewer's own - no job, export or edit sets or clears it - and it changes nothing else about
    the record. Marking a record already marked keeps its first date."""
    _mark_completed(session, document, user, payload.completed)
    return document.listing()


def _mark_completed(session: Session, document: Document, user: User, completed: bool) -> None:
    """Set or clear `document.completed_at` and audit it; `audit` commits the mark with its row."""
    if not completed:
        document.completed_at = None
    elif document.completed_at is None:
        document.completed_at = datetime.now(UTC)
    audit(session, "record.completed", user.id, document.id, detail="on" if completed else "off")


@router.delete(
    "/{document_id}",
    responses={
        404: {
            "description": "No such document, or it is not the caller's own and does not wait in"
            " the team queue (admins included)."
        },
        409: {"description": "A job is running for this document."},
    },
)
def delete_document(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    # A record waiting in the TEAM QUEUE belongs to nobody yet, so anyone may delete it, not only
    # the reviewer who uploaded it (Levon, 2026-12-14: "let everyone be able to delete the
    # uploaded records"). A record someone has taken is its owner's to delete, even for an admin:
    # `get_owned_document` lets an admin open and fix another reviewer's record; deleting it is
    # not fixing it, and a delete cannot be undone. Same 404 the guard answers, so this reveals
    # nothing the guard would not.
    #
    # Asked with the record's row locked and read from the database: taking a record from the
    # queue (`_take_from_team_queue`) updates that row, so a delete and a take pressed at the
    # same moment cannot both go through - whichever comes second finds the record gone, or
    # taken and its identification started.
    session.execute(
        select(Document)
        .where(Document.id == document.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    queued = document.team_queue_since is not None
    if not queued and document.user_id != user.id:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)
    if active_job(session, document.id) is not None:
        raise HTTPException(status_code=409, detail=_JOB_RUNNING_DETAIL)
    uploader = document.user_id
    stored_path = document.stored_path
    # The persisted id (a DB-sourced value, not the raw request path) is safe to log.
    document_uuid = document.id
    session.delete(document)  # cascades to jobs/rows/summaries
    session.commit()
    try:
        os.remove(stored_path)
    except OSError:
        logger.warning("could not remove stored file for document %s", document_uuid)
    # Who uploaded a queued record, by account id, so a delete by someone else can be traced.
    audit(
        session,
        "delete",
        user.id,
        document_uuid,
        detail=f"from the team queue, uploaded by user {uploader}" if queued else None,
    )
    return {"ok": True}


@router.get("/{document_id}/pdf")
def get_pdf(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    audit(session, "view_pdf", user.id, document.id)
    # FileResponse serves conditional/range requests so the browser viewer can seek. This is the
    # patient record itself: like a prepared download, no browser or proxy cache may keep a copy -
    # reviewers work on shared remote-desktop hosts where a cache outlives the session.
    return FileResponse(
        document.stored_path,
        media_type=_PDF_MEDIA_TYPE,
        headers={"Cache-Control": "no-store"},
    )


def _raw_filename(document: Document) -> str:
    name = safe_name(document.original_filename, _RECORD_FALLBACK_NAME)
    return name if name.lower().endswith(".pdf") else name + ".pdf"


def _sheet_pdf(session: Session, document: Document) -> bytes:
    """The record's billing sheet as a one-page PDF (``billing_sheet.render``), as it stands now:
    never waiting for the record's pages to be read. A deposition count not known yet (pages still
    to be read) and not typed prints blank."""
    read = billing_sheet.reading(session, document)
    return billing_sheet.render(billing_sheet.sheet_for(document, read.counts))


def _raw_response(
    path: str | Path, document: Document, background: BackgroundTask | None = None
) -> FileResponse:
    return FileResponse(
        path,
        media_type=_PDF_MEDIA_TYPE,
        filename=_raw_filename(document),
        content_disposition_type="attachment",
        headers={"Cache-Control": "no-store"},
        background=background,
    )


@router.get("/{document_id}/raw")
def download_raw_pdf(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """The record's PDF as it was uploaded - for a record put together from several files, the
    joined file - as a download under the record's file name, for the office's backup of the
    records as received. Nothing of the review is in it, so it leaves ``downloaded_at`` (the date
    the review was last downloaded) alone. Not cached, like the viewer's copy.

    A record put together from received files has a billing sheet, and its download starts with
    it (the office's ask, 2026-11-23): page 1 is the sheet as it stands now, then the record page
    for page. The stored record never holds the sheet - it is built onto a copy for this download
    and the copy deleted once sent - so Identify and the summaries never see it. It never waits for
    the record's pages to be read: a deposition count not known yet prints blank.

    Not for a record an OUTSIDE VENDOR reviews (2026-12-11, Levon): its raw PDF is the record alone,
    as it was received, and the uploader downloads the billing sheet on its own (D8b), as the
    office sends the two separately. In-house records are unchanged."""
    if document.received_on is None or document.review_source == billing_sheet.OUTSIDE_VENDOR:
        audit(session, "download_raw", user.id, document.id)
        return _raw_response(document.stored_path, document)
    sheet = _sheet_pdf(session, document)
    path = downloads.built_path(user.id)
    try:
        billing_sheet.put_on_top(sheet, document.stored_path, path)
    except BaseException:
        downloads.discard_built(path)
        raise
    audit(session, "download_raw", user.id, document.id)
    return _raw_response(path, document, BackgroundTask(downloads.discard_built, path))


def _billing_filename(document: Document) -> str:
    """``<record name> Billing Sheet.pdf``, after the record's own file name."""
    return _raw_filename(document)[: -len(".pdf")] + " Billing Sheet.pdf"


def _attachment(filename: str) -> str:
    """A ``Content-Disposition`` for a download named ``filename``, as Starlette writes one: plain
    when the name is plain, else the RFC 5987 form a browser decodes."""
    quoted = quote(filename)
    if quoted == filename:
        return f'attachment; filename="{filename}"'
    return f"attachment; filename*=utf-8''{quoted}"


@router.get("/{document_id}/billing-sheet")
def download_billing_sheet(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """The record's billing sheet as a one-page PDF (``billing_sheet.render``), named after the
    record, as it stands now: a deposition count not known yet (pages still to be read) and not
    typed prints blank. Not cached by the browser; it leaves ``downloaded_at`` alone (nothing of the
    review is in it)."""
    pdf = _sheet_pdf(session, document)
    audit(session, "download_billing", user.id, document.id)
    return Response(
        content=pdf,
        media_type=_PDF_MEDIA_TYPE,
        headers={
            "Content-Disposition": _attachment(_billing_filename(document)),
            "Cache-Control": "no-store",
        },
    )


def _dupe_groups(document: Document) -> dict[int, list[ReviewRow]]:
    """Confirmed duplicate clusters keyed by group id (rows with a non-null dupe_group).

    Groups with a single surviving member are dropped: a "duplicate" of one is meaningless, and a
    boundary edit can orphan a member (its row starts fresh - see _store_rows). Filtering here, the
    one read path both the Duplicates tab and the unreviewed count use, keeps the guard in one place
    without mutating rows; a dedup re-run reclusters from scratch anyway.
    """
    groups: dict[int, list[ReviewRow]] = {}
    for row in document.review_rows:
        if row.dupe_group is not None:
            groups.setdefault(row.dupe_group, []).append(row)
    return {group: rows for group, rows in groups.items() if len(rows) >= 2}


def _unreviewed_dupe_count(groups: dict[int, list[ReviewRow]]) -> int:
    """Clusters where 2+ copies would still be summarized and which are not dismissed - the advisory
    count that drives the non-blocking 'you have duplicates to review' hint.

    Inclusion, not the primary mark, is the test: a keep-one resolution excludes the other copies, so
    the cluster stops being advised even after a dedup re-run recomputes its group. A cluster that
    later gains another included copy is correctly advised again.

    Two or more included copies are fine when every one of them is a copy the reviewer KEPT
    (keep_another): that cluster holds distinct documents and has been decided. The frontend's
    `clusterNeedsReview` applies the same rule so the chip and this count agree.
    """
    return sum(1 for members in groups.values() if _cluster_needs_review(members))


def _cluster_needs_review(members: list[ReviewRow]) -> bool:
    """A cluster still needs the reviewer when it is not dismissed and 2+ of its copies would be
    summarized, at least one of which nobody chose to keep."""
    if any(m.dupe_dismissed for m in members):
        return False
    included = [m for m in members if m.include]
    return len(included) >= 2 and any(not m.dupe_primary for m in included)


def _dupe_date_key(date: str | None) -> tuple[int, int, int]:
    """Sort key for MM/DD/YYYY dates (unknown/"-" sorts last), so a cluster lists copies oldest-first."""
    match = re.match(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", date or "")
    if not match:
        return (9999, 12, 31)
    month, day, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
    return (year + 2000 if year < 100 else year, month, day)


@router.get("/{document_id}/status")
def get_status(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
):
    """Live progress for the poller, plus the per-row detail of a needs_attention summarize.

    THOSE ARE TWO DIFFERENT QUESTIONS and this endpoint used to answer both with one row (#202).
    "What is happening now" is the newest job of any kind - a dedup running after a failed summarize
    must show its own progress. "Which sub-documents could not be summarized" belongs to the
    summarize run that recorded it, and reading it off the newest job meant ANY later job hid it:
    measured before the fix, 5 of the 6 jobs holding an attention payload were already buried, and
    the reviewer saw "Some documents need attention." with an empty list and no way back.

    Resolved from the newest SUMMARIZE job rather than "the newest job that carries attention",
    which is the tempting version and is subtly wrong: a successful re-summarize records no
    attention, so "newest carrying" would resurrect the payload of a run the reviewer has already
    dealt with. Keying on the kind that OWNS the concept gets both cases right - `attention` is
    written in exactly one place (`_finalize_needs_attention`, reached only from summarize), so a
    later summarize is always the authoritative answer and a later job of any other kind is
    irrelevant by construction.

    The splice cannot show an incoherent pair. The frontend reads `attention` only when
    `job.state == "needs_attention"`, and no kind but summarize can produce that state - so either
    the newest job IS the summarize (and both fields come from it), or the state is something else
    and the payload is ignored.
    """
    latest = session.scalars(
        select(Job).where(Job.document_id == document.id).order_by(Job.id.desc())
    ).first()
    job = latest.progress() if latest else None
    if latest is not None and job is not None and latest.kind != "summarize":
        newest_summarize = session.scalars(
            select(Job)
            .where(Job.document_id == document.id, Job.kind == "summarize")
            .order_by(Job.id.desc())
        ).first()
        job["attention"] = newest_summarize.attention if newest_summarize else None
    return {
        "status": document.status,
        "job": job,
        # Advisory only - the FE badges/notices this but Summarize is never blocked on it.
        "unreviewed_duplicate_groups": _unreviewed_dupe_count(_dupe_groups(document)),
    }


@router.get("/{document_id}/duplicates")
def get_duplicates(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
):
    """The confirmed duplicate clusters (each: rows sorted oldest-first) plus the latest dedup job's
    progress, so the Duplicates tab can show 'checking...' while the background job runs."""
    groups = _dupe_groups(document)
    clusters = []
    for group_id in sorted(groups):
        members = sorted(groups[group_id], key=lambda r: _dupe_date_key(r.date))
        clusters.append(
            {
                "group": group_id,
                "dismissed": any(m.dupe_dismissed for m in members),
                # Every member carries the cluster's score; None for rows grouped before the column
                # existed. ~1.0 = re-scans of one document, low = a recurring form series.
                "similarity": next(
                    (m.dupe_similarity for m in members if m.dupe_similarity is not None), None
                ),
                "rows": [
                    {
                        "idx": m.idx,
                        "title": m.title,
                        "date": m.date,
                        "pages": {"start": m.start, "end": m.end},
                        "include": m.include,
                        "primary": m.dupe_primary,
                    }
                    for m in members
                ],
            }
        )
    dedup_job = session.scalars(
        select(Job)
        .where(Job.document_id == document.id, Job.kind == "dedup")
        .order_by(Job.id.desc())
    ).first()
    # The newest job drives PROGRESS - "checking (37/84)", and the error when a run failed. It must
    # not drive what has been CHECKED, because the two answer different questions once a re-check
    # ends badly. `dedup_document` rewrites the grouping in a single transaction at the very end,
    # precisely so a run that dies leaves the previous clusters intact rather than emptying the tab -
    # so after a cancelled or errored re-check the stored clusters still come from the last COMPLETED
    # run, and the flags have to describe that run.
    #
    # Reading them off the newest job instead reported a record with four stored clusters as never
    # checked: the tab rendered "No duplicate check has run on this record yet" directly above four
    # groups it was asking the reviewer to resolve, dropped the "N sub-documents could not be read"
    # warning that the earlier run had earned, and dropped the "boundaries changed" nudge while the
    # edits that made it true were still in place.
    # Both derived by `duplicate_check_state`, which the summarize gate also calls - one definition,
    # so the tab and the gate cannot disagree about what the check covered. A DISMISSED row is not an
    # excluded one - dismissing says "not duplicates", not "do not summarize" - so it stays in scope
    # and still counts. While a dedup is in flight there is nothing to nudge.
    checked, stale = duplicate_check_state(session, document)
    in_scope = [row for row in document.review_rows if row.include]
    # Sub-documents a completed check could not read. Their text is empty, and empty text matches
    # nothing (the Jaccard signature is a null set), so they were not compared against anything - a
    # run that could not read a fifth of the record is not a clean bill of health and must not
    # present as one. Derived, so no column and no migration: "" means read-and-textless, None means
    # never attempted - which `stale` does NOT cover, despite what this comment used to claim: `stale`
    # is itself gated on a completed dedup_job, so on a document nothing has checked both it and this
    # are falsy and the tab had nothing to tell "checked, clean" from "never checked". Hence `checked`.
    # Same scope as `stale` above, so the two derived values cannot disagree about what dedup looked
    # at. An excluded row has no text at all rather than empty text, so it could not be counted here
    # anyway; filtering explicitly keeps that true if the storage rule ever changes.
    unreadable = (
        sum(1 for r in in_scope if r.source_text is not None and not r.source_text.strip())
        if checked
        else 0
    )
    return {
        "clusters": clusters,
        "job": dedup_job.progress() if dedup_job else None,
        "stale": stale,
        "unreadable": unreadable,
        # Has a duplicate check ever COMPLETED on this document? Empty clusters mean two entirely
        # different things and the tab was presenting both as the same one: a completed run that found
        # nothing, and no run at all. The second is the common case, because dedup is gated behind the
        # review phase - measured 2026-08-19 on four records taken end to end, none of which had a
        # dedup job, while the tab told the reviewer "No duplicate documents found". Two of those
        # records have a human deliverable that counts 6 and 2 pages of duplicate copies, so the tab
        # was affirmatively wrong, not merely silent.
        #
        # A job that exists but errored or was cancelled is not itself a check - but a COMPLETED run
        # before it still is, and its clusters are still stored, so this asks whether any dedup has
        # ever finished rather than how the newest one ended.
        "checked": checked,
    }


@router.post(
    "/{document_id}/dedup/start",
    responses={409: {"description": "A job is already running for this document."}},
)
def dedup_start(
    payload: DedupStartPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Manually (re)run duplicate clustering. 409 if a job is already active for this document.

    ON DEMAND ONLY - nothing enqueues this for you. An earlier version of this docstring claimed the
    check "also runs automatically after identify"; it never has, and that claim is part of what let
    14 of 44 summarized documents reach a deliverable unchecked (#125). What DOES exist now is a
    gate: summarize/start refuses with 409 unless a completed check still covers the current rows.

    ``fresh`` clears every row's stored ``source_text`` first, so the run re-OCRs instead of reusing
    the previous extraction. That is the meaningful difference between Start over and Continue here:
    the OCR is the expensive part, and reusing it is what makes a continue nearly free."""
    if payload is not None and payload.fresh:
        session.execute(
            update(ReviewRow).where(ReviewRow.document_id == document.id).values(source_text=None)
        )
        session.commit()
    try:
        enqueue(
            session,
            document.id,
            "dedup",
            model=get_settings().classify_model,
            prompt_version=PROMPT_VERSION,
            catalog_revision=catalog.catalog_version(session),
            requested_by=user.id,
        )
    except JobConflict:
        raise HTTPException(status_code=409, detail=_JOB_ALREADY_RUNNING_DETAIL)
    audit(session, "dedup.start", user.id, document.id)
    return {"ok": True}


def duplicate_check_state(session: Session, document: Document) -> tuple[bool, bool]:
    """``(checked, stale)`` for ``document``: has a dedup run ever COMPLETED, and do its stored
    clusters still cover every row dedup would look at?

    ONE definition with two callers - the Duplicates payload and the summarize gate - because a
    second copy is a second chance for them to disagree about what the check covered. That is the
    same reason `checked` and `stale` already share a scope inside the payload.

    `checked` asks whether any dedup has ever FINISHED, not how the newest one ended: a job that
    errored or was cancelled is not itself a check, but a completed run before it still is, and its
    clusters are still stored.

    `stale` means a boundary changed, a row appeared, or a row was newly included since that run - a
    completed dedup stores `source_text` on every row in scope and a metadata edit keeps it
    (`_store_rows`), so a missing one can only mean the covered set moved. Scope is `include=True`,
    matching `dedup_document`: an excluded row is never OCR'd, so counting it would report every
    document as permanently stale.
    """
    last_completed = session.scalars(
        select(Job)
        .where(Job.document_id == document.id, Job.kind == "dedup", Job.state == "done")
        .order_by(Job.id.desc())
    ).first()
    in_scope = [row for row in document.review_rows if row.include]
    stale = bool(last_completed and any(r.source_text is None for r in in_scope))
    return last_completed is not None, stale


def _leave_cluster(session: Session, row: ReviewRow) -> None:
    """Take ``row`` out of its duplicate cluster and put it back in the report on its own terms.

    Restoring `include` is the load-bearing part. `keep_one` sets `include = is_primary and wanted`,
    so every non-primary copy is left unchecked - correct while they ARE copies. "Not a duplicate"
    then cleared the group and never touched `include`, and because a row with no `dupe_group` is
    invisible to `_dupe_groups`, the copy disappeared from the Duplicates tab while staying excluded
    from the report. So a reviewer who kept one copy, read further, and then declared a third copy a
    distinct document silently dropped those pages: the cluster reads "Resolved", nothing on the
    duplicates surface mentions the row, and the only trace is an unchecked box on an unrelated-looking
    row in the editor. The test asserting the opposite passed because its fixture seeds `include=True`
    and never runs keep_one first.

    The category default rather than a flat True, for the reason `keep_one` gives two branches up:
    three copies of a routing slip are category 100, which is unchecked by default, and forcing one on
    would push paperwork nobody asked for into the report. A row leaving a cluster is a standalone
    document again, so it gets exactly what a freshly classified standalone row of its category gets -
    which is what `classify_document` assigns too.
    """
    row.dupe_group = None
    row.dupe_primary = False
    row.dupe_dismissed = False
    row.include = catalog.summarize_default_for(session, row.category)


def _apply_keep_one(members, primary_idx) -> None:
    """Mark one member of a duplicate cluster as the kept copy and exclude the rest.

    This and its sibling below are defined ABOVE the route decorator on purpose. A helper placed
    between a decorator and its function silently steals the decorator, so the real route never
    registers and FastAPI tries to build a request model from the helper's signature instead.
    """
    primary = next((m for m in members if m.idx == primary_idx), None)
    if primary is None:
        raise HTTPException(status_code=400, detail="primary_idx is not in this cluster")
    # Keeping a copy must not RAISE inclusion above what the cluster already had: three copies of
    # a routing slip are category 100, which is unchecked by default, and turning the kept one on
    # would put paperwork nobody asked for into the report. The cluster's existing intent moves
    # onto the kept copy - so an all-excluded cluster stays excluded, and a normal cluster still
    # produces exactly one summary.
    wanted = any(m.include for m in members)
    for member in members:
        is_primary = member.idx == primary_idx
        member.dupe_primary = is_primary
        member.dupe_dismissed = False
        member.include = is_primary and wanted


def _apply_keep_another(members, idx) -> None:
    """Keep one more copy of a cluster that already has a kept copy.

    A cluster can hold two genuinely different documents that the check grouped together - a left
    and a right foot MRI on the same date share a date and a category, and that is the whole test
    the gate applies. Measured on the live box 2026-10-01: 8 of 351 clusters held both a left and a
    right study, and in one five-member cluster keeping a right-side copy excluded both left-side
    copies, so that study reached no report. keep_one alone could only keep one.

    The new copy takes the kept copy's inclusion rather than a flat True, for the reason keep_one
    gives: keeping must not push a cluster the reviewer has excluded back into the report.
    """
    target = next((m for m in members if m.idx == idx), None)
    if target is None:
        raise HTTPException(status_code=400, detail="idx is not in this cluster")
    kept = [m for m in members if m.dupe_primary]
    if not kept:
        raise HTTPException(status_code=400, detail="keep one copy first, then keep another")
    target.dupe_primary = True
    target.dupe_dismissed = False
    target.include = any(m.include for m in kept)


def _apply_unkeep(members, idx) -> None:
    """Undo keep_another on one copy, which goes back to being an excluded duplicate.

    Refuses the LAST kept copy: un-keeping it would leave a cluster with every copy excluded and no
    kept mark, which reads as resolved while nothing from it reaches the report. Choosing a
    different single copy is keep_one's job.
    """
    target = next((m for m in members if m.idx == idx), None)
    if target is None or not target.dupe_primary:
        raise HTTPException(status_code=400, detail="idx is not a kept copy in this cluster")
    if sum(1 for m in members if m.dupe_primary) < 2:
        raise HTTPException(status_code=400, detail="a cluster must keep at least one copy")
    target.dupe_primary = False
    target.include = False


def _apply_remove_member(session, members, idx) -> None:
    """Take one row out of a duplicate cluster, dissolving the cluster if fewer than two remain."""
    target = next((m for m in members if m.idx == idx), None)
    if target is None:
        raise HTTPException(status_code=400, detail="idx is not in this cluster")
    # Leaving the group outright, rather than a per-row dismissed flag: `dismissed` is derived
    # cluster-wide with any(...), so a per-row flag would make it ambiguous everywhere it is read.
    _leave_cluster(session, target)
    remaining = [m for m in members if m is not target]
    if len(remaining) < 2:
        # A cluster of one is not a duplicate set. _dupe_groups already hides it on read; clear it
        # here too so the stored state matches what every surface shows.
        for member in remaining:
            _leave_cluster(session, member)


@router.post(
    "/{document_id}/duplicates/{group}/resolve",
    responses={
        400: {
            "description": "The action is not one of keep_one, keep_another, unkeep, dismiss or "
            "remove_member, an index is not in this cluster, keep_another has no kept copy to add "
            "to, or unkeep would remove the last kept copy."
        },
        404: {"description": "No duplicate group has this number."},
        409: {"description": "A job is running for this document."},
    },
)
def resolve_duplicate(
    group: int,
    payload: DuplicateResolvePayload,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Resolve one cluster: keep_one (mark the primary, exclude the rest), keep_another (keep one
    more copy), unkeep (undo keep_another), dismiss (not duplicates) or remove_member (drop one
    copy)."""
    members = [r for r in document.review_rows if r.dupe_group == group]
    if not members:
        raise HTTPException(status_code=404, detail="no such duplicate group")
    if document.active_job is not None:
        raise HTTPException(status_code=409, detail=_JOB_RUNNING_DETAIL)
    if payload.action == "keep_one":
        _apply_keep_one(members, payload.primary_idx)
    elif payload.action == "keep_another":
        _apply_keep_another(members, payload.idx)
    elif payload.action == "unkeep":
        _apply_unkeep(members, payload.idx)
    elif payload.action == "dismiss":
        for member in members:
            member.dupe_dismissed = True
            member.dupe_primary = False
    elif payload.action == "remove_member":
        _apply_remove_member(session, members, payload.idx)
    else:
        raise HTTPException(
            status_code=400,
            detail="action must be 'keep_one', 'keep_another', 'unkeep', 'dismiss' or "
            "'remove_member'",
        )
    session.commit()
    audit(
        session,
        "duplicates.resolve",
        user.id,
        document.id,
        detail=f"group={group} action={payload.action}"
        + (f" idx={payload.idx}" if payload.idx is not None else ""),
    )
    return {"ok": True}


@router.put(
    "/{document_id}/rows",
    responses={
        400: {"description": "The submitted rows failed validation."},
        409: {"description": "A job is running for this document."},
    },
)
def put_rows(
    payload: RowsPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    if document.active_job is not None:
        # A finishing segment job would overwrite these rows; a summarize job is reading them.
        raise HTTPException(status_code=409, detail=_JOB_RUNNING_DETAIL)
    rows = (payload.rows if payload else None) or []
    error, stats = _store_rows(session, document, rows)
    if error:
        raise HTTPException(status_code=400, detail=error)
    # Audited even when nothing changed: "the reviewer opened this and confirmed it" is a different
    # fact from "nobody has looked at it", and only the event can tell them apart - the rows carry
    # no timestamp of their own because _store_rows recreates them.
    audit(session, "rows.edit", user.id, document.id, detail=_rows_edit_detail(stats))
    reopened = _reopen_if_summaries_stranded(session, document)
    return {"ok": True, "count": len(rows), "reopened": reopened}


@router.post(
    "/{document_id}/rows/one-entry-per-date",
    responses={
        400: {"description": "The submitted rows failed validation."},
        409: {"description": "A job is running for this document."},
    },
)
def one_entry_per_date(
    payload: RowsPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """The reviewer's "One entry per date" for a Kaiser or hospital record
    (`services/date_entries.py`): neighbouring same-date rows merged, lab results unticked, and the
    record marked so the letter folds its other same-date entries too.

    Takes the editor's CURRENT rows, as Summarize does, so an edit still waiting for its autosave is
    neither lost nor written back over the merge afterwards. The merge is stored through
    `_store_rows`, the save a hand merge goes through, so source text, the duplicate fields and
    `method` follow the same rule there - a re-spanned row starts fresh and its cluster's dismissal
    is reopened. The rows, the flag and the audit row are one commit.
    """
    if document.active_job is not None:
        raise HTTPException(status_code=409, detail=_JOB_RUNNING_DETAIL)
    rows = (payload.rows if payload else None) or []
    error = validate_rows(session, rows, document.page_count)
    if error:
        raise HTTPException(status_code=400, detail=error)
    result = merge_by_date(rows)
    _choose_one_entry_per_date(
        session,
        document,
        user,
        True,
        detail=(
            f"rows {len(rows)}->{len(result.rows)} "
            f"(runs {result.runs}, labs unticked {result.labs_unticked})"
        ),
    )
    error, _stats = _store_rows(session, document, result.rows)
    if error:
        # Not reachable from validated rows - a merge keeps their order and their pages - but a
        # flag with no merged rows behind it would fold the letter of a record nobody merged.
        session.rollback()
        raise HTTPException(status_code=400, detail=error)
    reopened = _reopen_if_summaries_stranded(session, document)
    return {
        "ok": True,
        "rows": _editor_rows(session, document),
        "runs": result.runs,
        "rows_folded": result.rows_folded,
        "labs_unticked": result.labs_unticked,
        "reopened": reopened,
    }


@router.delete("/{document_id}/one-entry-per-date")
def stop_one_entry_per_date(
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Turn the record's one-entry-per-date choice off: the letter stops folding same-date entries
    that are not neighbours. The rows are not touched - a merge is undone row by row on the
    workbench, like any other."""
    _choose_one_entry_per_date(session, document, user, False)
    session.commit()
    return {"ok": True}


def _choose_one_entry_per_date(
    session: Session, document: Document, user: User, chosen: bool, *, detail: str | None = None
) -> None:
    """Record the reviewer's one-entry-per-date choice and its audit row. Commits nothing: the
    caller's commit carries both, together with whatever else it writes (the merged rows)."""
    document.one_entry_per_date = chosen
    session.add(
        AuditLog(
            user_id=user.id,
            action="rows.one_entry_per_date" if chosen else "one_entry_per_date.off",
            document_id=document.id,
            detail=detail,
        )
    )


def _stop_if_nobody_runs_it(session: Session, job: Job) -> None:
    """Finalize a stop request at once when RQ holds no live worker for the job.

    A reviewer's report (2026-11-13): a record frozen at "195/399" since Friday, and neither Stop
    nor Delete worked. The system had killed its work-horse (out of memory), so no process was left
    to read the cooperative flag or receive a Force stop, and the row stayed active - which is also
    what made Delete answer 409. Same terminal state as every other stop (`on_job_stopped`), so the
    record is ready to run again."""
    if not worker_is_gone(job.rq_job_id or str(job.id)):
        return
    if mark_terminal(
        session,
        job.id,
        "cancelled",
        stage="cancelled",
        document_status=STATUS_ON_CANCEL.get(job.kind),
    ):
        logger.info("job %s stopped at once: no worker was running it", job.id)
    session.refresh(job)


@router.post(
    "/{document_id}/jobs/{job_id}/cancel",
    responses={404: {"description": "No job with this id belongs to this document."}},
)
def cancel_job(
    job_id: int,
    payload: CancelPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Ask a job to stop. Cooperative by default; ``force`` also kills the RQ work-horse.

    Terminal jobs are a 200 NO-OP, not a 409. A job can finish between the reviewer's click and this
    request arriving - that race is normal, and answering it with an error would surface a scary
    message for a stop that simply arrived a moment late.

    A job NOBODY IS RUNNING any more stops at once (`_stop_if_nobody_runs_it`): its work-horse was
    killed by the system and nothing else will ever read the flag.
    """
    job = session.get(Job, job_id)
    if job is None or job.document_id != document.id:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)

    # The UI needs to know when to offer "Force stop", and that number must come from the SERVER:
    # hardcoding it in the client would let JOB_CANCEL_GRACE_SECONDS drift from the moment the button
    # actually changes, so the setting would be a lie.
    grace = {"graceSeconds": get_settings().job_cancel_grace_seconds}

    force = bool(payload.force) if payload else False
    if job.state not in ACTIVE_STATES:
        return {**job.progress(), **grace}  # already terminal: nothing to ask

    job.cancel_requested = True
    session.commit()
    request_cancel(job.id)  # the signal the retry backoff can see without a session

    if force:
        try:
            send_stop_job_command(get_redis(), job.rq_job_id or str(job.id))
        except Exception:
            # No work-horse to stop (already exited), or Redis is down. The cooperative flag and the
            # DB row are already set, and orphan recovery reaps whatever is left, so this is not a
            # failure worth returning to a reviewer who just asked for a stop.
            logger.info("force stop could not be delivered for job %s", job_id, exc_info=True)

    _stop_if_nobody_runs_it(session, job)
    audit(
        session,
        "job.cancel",
        user.id,
        document.id,
        detail=f"job {job.id} kind {job.kind} state {job.state} force {force}",
    )
    return {**job.progress(), **grace}


def _take_from_team_queue(session: Session, document: Document, user: User) -> None:
    """Starting Identify on a record in the team queue takes it (the office's answer,
    2026-11-25: "once someone started working on it then it goes under their files"): it
    becomes the caller's, leaves the queue, and its Identify runs in the caller's lane.

    The first press wins. The UPDATE takes the record only while it is still in the queue, so of
    two reviewers pressing at once the second takes nothing and is told who has it (409). A
    record outside the queue is left as it is. Opening a record in the queue, or its billing
    sheet, takes nothing."""
    if document.team_queue_since is None:
        return
    uploader = document.user_id
    changed = session.execute(
        update(Document)
        .where(Document.id == document.id, Document.team_queue_since.is_not(None))
        .values(user_id=user.id, team_queue_since=None)
        .execution_options(synchronize_session=False)
    )
    # A CursorResult carries the row count (as in services/jobs.py); typed as a plain Result.
    taken = isinstance(changed, CursorResult) and changed.rowcount == 1
    session.commit()
    session.refresh(document)
    if not taken:
        if document.user_id != user.id:
            holder = session.get(User, document.user_id)
            name = (holder.name if holder is not None else None) or "Another reviewer"
            raise HTTPException(status_code=409, detail=_TAKEN_DETAIL.format(name=name))
        return
    audit(session, "team_queue.take", user.id, document.id, detail=f"uploaded by user {uploader}")


@router.post(
    "/{document_id}/segment/start",
    responses={
        409: {
            "description": "A job is already running for this document, or another reviewer "
            "just took it from the team queue."
        }
    },
)
def segment_start(
    payload: SegmentStartPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Enqueue a segmentation job on the `segment` queue. The DB one-active-job index -> 409.

    ``fresh`` is accepted now and is currently a no-op WITHOUT pretending otherwise: segmentation keeps
    no checkpoints yet, so every run already recomputes every window. It exists so the UI can offer
    the same Continue / Start over pair for all four kinds, and the checkpoint-clearing half arrives
    with the checkpoint table itself.

    On a record waiting in the team queue it first takes the record (``_take_from_team_queue``),
    so the job is queued in the lane of the reviewer who now has it."""
    _take_from_team_queue(session, document, user)
    try:
        enqueue(
            session,
            document.id,
            "segment",
            model=get_settings().genai_model,
            prompt_version=PROMPT_VERSION,
            catalog_revision=catalog.catalog_version(session),
            requested_by=user.id,
        )
    except JobConflict:
        raise HTTPException(status_code=409, detail=_JOB_ALREADY_RUNNING_DETAIL)
    audit(session, "segment.start", user.id, document.id)
    return {"ok": True}


def _enforce_or_audit_duplicate_check(session, document, user, skip: bool) -> None:
    """Refuse to summarize a record whose duplicate check is missing or stale - or, when the
    reviewer chose to skip it, record that they did.

    Named for BOTH halves on purpose. This is not a pure guard: the skip branch WRITES, and
    ``audit`` commits its own row, so this function is a transaction boundary. A name like
    ``_enforce_duplicate_check`` would hide that from everyone who reads the call site.

    The audit half is the #125 control. Skipping is allowed and must leave a trace, or it is
    indistinguishable from the omission the gate exists to stop.

    Defined ABOVE the route decorator on purpose; a helper between a decorator and its function
    steals the decorator and the real route never registers.
    """
    checked, stale = duplicate_check_state(session, document)
    if not skip and (not checked or stale):
        raise HTTPException(
            status_code=409,
            detail=(
                "the documents changed since the last duplicate check"
                if checked
                else "this record has not been checked for duplicates"
            ),
        )
    if skip and (not checked or stale):
        audit(
            session,
            "summarize.skip_duplicate_check",
            user.id,
            document.id,
            detail="stale check" if checked else "never checked",
        )


@router.post(
    "/{document_id}/summarize/start",
    responses={
        400: {
            "description": "No rows are marked for summarization, or the submitted rows "
            "failed validation."
        },
        409: {
            "description": "A job is already running for this document, or the record has "
            "not been checked for duplicates since it last changed."
        },
    },
)
def summarize_start(
    payload: SummarizeStartPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Enqueue a summarization job on the `summarize` queue. Optionally flush the editor's final
    rows first; at least one row must be marked for inclusion.

    GATED ON THE DUPLICATE CHECK (#125). Returns 409 unless a completed dedup run still covers the
    current rows, or the caller sets `skip_duplicate_check`. The gate is soft: skipping is allowed
    and audited, because a reviewer may reasonably skip on a short record - but an omission that
    leaves no trace is how 14 of 44 summarized documents reached a deliverable unchecked.

    This is the right place for it rather than after segmentation: `dedup_document` only looks at
    rows with `include=True`, and immediately after segmentation those are still the category
    defaults nobody has curated. Here the selection is final, and the cost falls only on records
    that are actually being summarized.
    """
    payload = payload or SummarizeStartPayload()
    if payload.rows is not None:
        if document.active_job is not None:
            raise HTTPException(status_code=409, detail=_JOB_ALREADY_RUNNING_DETAIL)
        error, stats = _store_rows(session, document, payload.rows)
        if error:
            raise HTTPException(status_code=400, detail=error)
        # The same reviewer edit surface as put_rows - the editor flushes its final row set through
        # here on "Summarize". Auditing only put_rows would undercount the boundary work.
        audit(session, "rows.edit", user.id, document.id, detail=_rows_edit_detail(stats))
    if not any(row.include for row in document.review_rows):
        raise HTTPException(status_code=400, detail="no rows are marked for summarization")
    # A record can otherwise complete upload -> segment -> summarize with the duplicate check never
    # having run, and nothing says so: measured 2026-08-28, 14 of 44 summarized documents on the box
    # (984 rows / 3,356 pages) had no dedup job at all, while the pipeline reported done (#125).
    #
    # Gated HERE rather than after segmentation, deliberately. `dedup_document` scopes to
    # `include=True`, and immediately after segmentation `include` is still the category default the
    # reviewer has not curated - so a post-segment run would check the wrong set AND spend requests
    # on records nobody summarizes. This is the moment the row selection is final.
    #
    # 409 rather than 400: it is a state conflict, matching the "a job is already running" answer
    # this same route gives. Checked AFTER the row validation above, because a reviewer cannot act
    # on this while their rows are invalid.
    _enforce_or_audit_duplicate_check(session, document, user, payload.skip_duplicate_check)
    if payload.fresh:
        # "Re-summarize all": wipe prior summaries so the run regenerates every row (the resumable
        # worker otherwise reuses done rows by identity). Committed before enqueue so the worker
        # starts from a clean slate.
        session.execute(delete(Summary).where(Summary.document_id == document.id))
        session.commit()
    # `model_for("body")`, never `summary_model` - see config._apply_vllm_call_defaults. The two
    # agree on Gemini and diverge on every other backend. A caller-supplied model still wins.
    model = payload.model or get_settings().model_for("body")
    try:
        enqueue(
            session,
            document.id,
            "summarize",
            model=model,
            prompt_version=PROMPT_VERSION,
            catalog_revision=catalog.catalog_version(session),
            requested_by=user.id,
        )
    except JobConflict:
        raise HTTPException(status_code=409, detail=_JOB_ALREADY_RUNNING_DETAIL)
    return {"ok": True}


def _first_page_formats(summaries: list[Summary]) -> list | None:
    """Each summary's first page format (`title_formats`), for the record-level title pass that
    gives one-format therapy notes one document type and one facility; None without summaries or
    a session they were loaded in (an object that is no database row has none), which leaves that
    one pass out."""
    state = inspect(summaries[0], raiseerr=False) if summaries else None
    session = state.session if state is not None else None
    if session is None:
        return None
    pages = [s.row_start for s in summaries]
    return title_formats.first_page_formats(session, summaries[0].document_id, pages)


def _shown_title(summary: Summary) -> str:
    """The title a reader is shown: the reviewer's, else the audit's correction, else the model's
    own - but a stored correction `audit_title_breaks` refuses (it drops the document type, adds
    garble or brings in the patient's name) shows the model's own title, without a re-run. Used
    wherever `Summary.effective_title` was: the Summaries tab, the Word letter and linked PDF, the
    cover page."""
    if summary.edited_title is not None:
        return summary.edited_title
    corrected = summary.verified_title
    document = getattr(summary, "document", None)
    surname = getattr(document, "patient_last_name", None)
    if corrected is not None and not audit_title_breaks(summary.title, corrected, surname):
        return corrected
    return summary.title


def _tab_title(summary: Summary) -> str:
    """One summary's title as the Summaries tab shows it before the record-level passes: a title
    stored before a title rule (no date, address or license number, name order, health system,
    PR-2, category) reads tidy without a re-run - the same `tidy_title` the export applies. A
    reviewer-typed title is theirs."""
    title = _shown_title(summary)
    if summary.edited_title is not None:
        return title
    return category_title(tidy_title(title), summary.row_category)


def _tab_titles(document: Document) -> dict[Summary, str]:
    """Summary -> its title on the Summaries tab after the record-level title passes the export
    runs (`summarize_engine.consistent_titles`), so the tab shows the names the Word letter will
    print. Reviewer feedback, 2026-10-13, was read off THIS tab: one clinic named three ways and
    one doctor's PR-2 reports named three ways in one record. Until then the record-level passes
    ran only at export, so the tab showed every variant even where the deliverable had one.

    Over the summaries the export ships, as the export does: an excluded summary keeps its own
    tidied title and does not vote. The decoration a stored title carries is set aside for the
    passes and put back after, because the client strips it and the passes read the bare header
    line."""
    delivered = [s for s in document.summaries if not s.excluded]
    split = [split_decoration(_tab_title(s)) for s in delivered]
    cores = consistent_titles(
        [core for _, core, _ in split],
        [str(s.row_category) for s in delivered],
        [s.edited_title is not None for s in delivered],
        _first_page_formats(delivered),
    )
    return {
        s: head + core + tail
        for s, (head, _, tail), core in zip(delivered, split, cores, strict=True)
    }


def _summary_response(
    document: Document, summary: Summary, titles: dict[Summary, str] | None = None
) -> dict:
    """One summary's listing plus ``rowCategoryLive``: the CURRENT category of the row behind it.

    ``listing()["row"]["category"]`` is the snapshot of what generated the text; this is what the row
    says NOW. The Summaries tab compares the two to flag a summary as needing a re-draft, and the
    comparison has to be against what is SAVED - joining client-side against the editor's in-memory
    rows would warn about an unsaved edit the reviewer cannot see from that tab.

    ``None`` when no row covers the summary's stored page range (boundaries were re-segmented): there
    is no live category to compare, so the UI must not claim a mismatch.

    ``rowMethodLive`` is which cascade path decided the row's CURRENT category, so this tab can say
    the same thing Review & correct says: the category was a guess. Adam asked for exactly that on
    2026-08-31 - "an extra tag to show that it wasn't confident would be useful" - and this is the
    surface that needed it most: the defect he reported was an EMG report written up with the
    evaluation checklist, and reading a summary against its source pages is done from HERE. Sent as
    the raw method rather than a boolean so the client keeps ONE definition of "guessed"
    (`review-rows.categoryWasGuessed`) instead of a server copy that can drift from it.

    ``rowMissing`` is that same absence stated positively, and it exists because coalescing it away
    was hiding a real failure. `categoryIsStale` deliberately reads ``None`` and ``undefined`` alike
    so an older backend cannot flag every card during a rolling deploy - correct for the category
    badge, but it left the reviewer no signal at all for the case where their merge or re-span
    stranded the text (see `stranded_summaries`). A separate boolean gets both: absent from an older
    backend is falsy, so the badge stays silent there, and ``True`` says the row is genuinely gone.

    EVERY route that returns a summary must go through this, not bare ``listing()``. The client patches
    its cache with whatever a mutation returns (``useSummaryPatch`` replaces the item wholesale), so a
    single endpoint answering with the un-enriched shape silently deletes this field from the cache -
    which is exactly how the badge failed to appear after a successful save. Built here rather than in
    ``listing()`` because that is a pure model method with no session.
    """
    live = {(row.start, row.end): row for row in document.review_rows}
    row = live.get((summary.row_start, summary.row_end))
    listing = summary.listing()
    # The whole record's titles, not this one's alone: a single-summary response (an edit, a
    # re-draft) replaces the item in the client's cache, so it has to carry the same title the list
    # did or the record-level names would flip back on save.
    titles = _tab_titles(document) if titles is None else titles
    listing["summaryTitle"] = titles.get(summary) or _tab_title(summary)
    return {
        **listing,
        "rowCategoryLive": row.category if row is not None else None,
        "rowMissing": row is None,
        "rowMethodLive": row.method if row is not None else None,
    }


@router.get("/{document_id}/summaries")
def get_summaries(document: Document = Depends(get_owned_document)):
    titles = _tab_titles(document)
    return [_summary_response(document, summary, titles) for summary in document.summaries]


def _apply_summary_edits(summary, body) -> list[str]:
    """Apply the reviewer's field edits to one summary; returns the column names that changed.

    ``excluded`` belongs here with the other edits rather than on a path of its own: it is the SOLE
    server-side control of what reaches a deliverable - the export takes ``document.summaries``
    filtered only by this flag - so separating it is how the two would drift.

    Defined ABOVE the route decorator on purpose. A helper placed between a decorator and its
    function steals the decorator, so the real route never registers.
    """
    changed = []
    for field, column, cap in (
        ("summaryTitle", "edited_title", 512),
        ("summaryDate", "edited_date", 16),
        ("summaryText", "edited_text", None),
    ):
        if field in body:
            value = str(body[field])
            setattr(summary, column, value[:cap] if cap else value)
            changed.append(column)
    if "excluded" in body:
        summary.excluded = bool(body["excluded"])
        changed.append("excluded")
    return changed


@router.put(
    "/{document_id}/summaries/{idx}",
    # 400 and part of the 409 come from `_apply_row_category`, not from this handler's own body.
    responses={
        400: {"description": "The requested category is not in the catalog."},
        404: {"description": "No summary exists at this index."},
        409: {
            "description": "A job is running for this document, summarization is rewriting "
            "these summaries, or this summary's sub-document boundaries changed."
        },
    },
)
def put_summary(
    idx: int,
    payload: SummaryEditPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Reviewer edits to one summary: title/date/text land in edited_* (the raw model output stays
    immutable - training data), excluded toggles export membership.

    ``category`` is the odd one out and is handled first: it re-classifies the sub-document, so it is
    written to the owning ReviewRow rather than to the Summary, and it carries a STRICTER job guard
    than the edit fields below (see _apply_row_category)."""
    summary = session.scalar(
        select(Summary).where(Summary.document_id == document.id, Summary.idx == idx)
    )
    if summary is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)

    body = payload.model_dump(exclude_unset=True) if payload else {}
    if "category" in body:
        _apply_row_category(session, document, summary, str(body.pop("category")), user)

    if document.active_job is not None and document.active_job.kind == "summarize":
        raise HTTPException(
            status_code=409, detail="summarization is rewriting these summaries; wait"
        )

    changed = _apply_summary_edits(summary, body)
    session.commit()
    if changed:
        # A LENGTH delta, never the text: this column is read by humans and must stay free of PHI,
        # and the delta is what makes the edit an effort measurement rather than a bare event.
        delta = len(summary.edited_text or "") - len(summary.text or "")
        audit(
            session,
            "summary.edit",
            user.id,
            document.id,
            detail=f"idx {summary.idx} pages {summary.row_start}-{summary.row_end}: "
            f"{'+'.join(changed)}"
            + (f", body chars {delta:+d}" if "edited_text" in changed else ""),
        )
    # _summary_response, not listing(): a category write changed a ReviewRow, so review_rows is stale
    # on this identity-mapped document. Expire it or the response echoes the PRE-change category and
    # the client patches its cache with a value that is already wrong.
    session.expire(document, ["review_rows"])
    return _summary_response(document, summary)


def _store_draft(summary: Summary, row: dict, output: dict) -> None:
    """Write one fresh draft - one visit's `summarize_row` output - over a stored summary, clearing
    the reviewer's edits to it."""
    summary.title = output["summaryTitle"]
    summary.date = output.get("summaryDate") or "-"
    summary.text = output["summaryText"]
    summary.source_text = output.get("sourceText")
    summary.verified = bool(output.get("verified"))
    summary.verified_text = output.get("verifiedText")
    # Assigned, not left alone: effective_title() PREFERS verified_title over title, so a stale one
    # from the previous draft would show the old header above the new body. output.get() both stores a
    # fresh correction and clears an absent one.
    summary.verified_title = output.get("verifiedTitle")
    summary.verify_issues = output.get("verifyIssues")
    # `bodyFallbackFrom` belongs here for the same reason it does in `_build_summary`: the row was
    # answered by a LESSER model than the job asked for, and flagging it is how that downgrade
    # surfaces in the UI rather than only in a log. This route predates the fallback (#126) and was
    # never updated, so a single-row re-draft that silently downgraded reached the deliverable
    # unflagged - the opposite of what the same downgrade does on the worker path.
    summary.manual_check = (
        bool(output.get("manualCheck"))
        or bool(output.get("truncated"))
        or bool(output.get("bodyFallbackFrom"))
    )
    # ASSIGNED, not left alone, for the same reason verified_title above is: a re-draft that now reads
    # cleanly must CLEAR a stale notice flag, or the row would keep claiming pages were unreadable
    # after a retry recovered them. summarize_row returns a notice instead of raising when the pages
    # still cannot be read, so this route stores that notice rather than showing an error.
    summary.unreadable = bool(output.get("unreadablePages"))
    # Assigned for the same reason, and it will normally clear here: this route summarizes ONE row and
    # does not seed `embedded_review_pages`, which needs the neighbouring rows. A re-draft of a tagged
    # evaluation therefore drops its tag until the next full summarize run restores it. Recorded
    # rather than worked around - re-deriving the neighbours on a single-row path would duplicate the
    # worker's rule in a second place, which is how two copies of one decision start to drift.
    summary.embedded_review = bool(output.get("embeddedReviewPages"))
    summary.row_start = int(row["start"])
    summary.row_end = int(row["end"])
    summary.row_category = str(row["category"])
    # Provenance, rewritten rather than left alone - and `model` is load-bearing, not bookkeeping.
    #
    # `_unreadable_output` returns `model=None` on purpose: "no model saw this row, so `model=None`
    # beside `unreadablePages` is what tells a notice row apart from one that WAS summarized off its
    # readable pages". `_is_retryable_notice` keys on exactly that, requiring `summary.model is None`
    # before it will re-attempt a delivered notice.
    #
    # Leaving `model` at the PREVIOUS draft's value therefore produced the one state the retry logic
    # cannot recognise: `unreadable=True` with a non-NULL model. A row that OCR'd cleanly first time
    # and hit a transient extraction failure on re-draft became permanently un-retryable - the next
    # Summarize reuses it, the pages are never re-read, and the reviewer's only escape is
    # "Re-summarize all", which discards every hand edit in the record. It is also a FALSE RECORD by
    # the column's own definition, where that combination means "summarized off the readable pages,
    # with a notice appended".
    #
    # The other five are attribution: `summaries.model` is the column the pro-versus-flash quality
    # work groups by, `backend` says which vendor served the calls, and the fingerprints are how a
    # summary is traced to the prompt text that wrote it. A re-draft left all six describing a body
    # that no longer exists.
    summary.model = output.get("model")
    summary.title_model = output.get("titleModel")
    summary.audit_model = output.get("auditModel")
    summary.backend = output.get("backend")
    summary.prompt_fingerprint = output.get("promptFingerprint")
    summary.audit_fingerprint = output.get("auditFingerprint")
    # Fresh model output supersedes the prior hand-edits for this row.
    summary.edited_title = None
    summary.edited_date = None
    summary.edited_text = None


def _redraft_still_applies(session, document_id: str, summary_id: int, placed: tuple) -> bool:
    """True when a re-draft computed for a summary may still be written: no job is active and the
    summary is where it was - same position, pages and category - when the request started.

    Takes the document's row lock first and holds it until the caller commits or rolls back.
    `create_job` writes that row when it moves a summarize or identify job's status, so no such job
    can start between this check and the commit: the job waits for the re-draft, then lays the
    summaries out with it in place. Both reads below go to the database, not to objects this request
    loaded before the model call, which may no longer match it."""
    session.execute(select(Document.id).where(Document.id == document_id).with_for_update())
    if active_job(session, document_id) is not None:
        return False
    now = session.execute(
        select(Summary.idx, Summary.row_start, Summary.row_end, Summary.row_category).where(
            Summary.id == summary_id
        )
    ).first()
    return now is not None and tuple(now) == placed


def _redraft_row(session, document: Document, summary: Summary, row: dict, outputs) -> Summary:
    """Write a re-draft's visits over the summaries of ``summary``'s row; returns the first visit's.

    A row whose pages record several visits has one summary per visit (`Summary.part`), and a
    re-draft can find more or fewer visits than the draft it replaces. So the row's summaries are
    matched to the new visits in order: the first ones are overwritten in place, a visit with no
    summary to take gets a new one, and a summary left over is deleted. Every summary after the row
    moves by the difference, keeping `Summary.idx` the delivered order - see `tasks._Placement`.
    A row of one visit before and after is the one summary written in place, as it always was.

    The caller commits."""
    siblings = list(
        session.scalars(
            select(Summary)
            .where(
                Summary.document_id == document.id,
                Summary.row_start == summary.row_start,
                Summary.row_end == summary.row_end,
                Summary.row_category == summary.row_category,
            )
            .order_by(Summary.part, Summary.id)
        ).all()
    )
    first_idx = min(sibling.idx for sibling in siblings)
    shift = len(outputs) - len(siblings)
    if shift:
        session.execute(
            update(Summary)
            .where(
                Summary.document_id == document.id,
                Summary.idx > max(sibling.idx for sibling in siblings),
            )
            .values(idx=Summary.idx + shift)
        )
    for leftover in siblings[len(outputs) :]:
        session.delete(leftover)
    targets = siblings[: len(outputs)]
    while len(targets) < len(outputs):
        # Same row, same pages: reviewed before exactly when its siblings were, and the same
        # pages say the same about it (`page_checks`).
        added = Summary(
            document_id=document.id,
            job_id=summary.job_id,
            reviewed_before=summary.reviewed_before,
            page_checks=summary.page_checks,
        )
        session.add(added)
        targets.append(added)
    for part, (target, output) in enumerate(zip(targets, outputs, strict=True)):
        target.idx = first_idx + part
        target.part = part
        _store_draft(target, row, output)
    return targets[0]


@router.post(
    "/{document_id}/summaries/{idx}/resummarize",
    responses={
        404: {"description": "No summary exists at this index."},
        409: {
            "description": "A job is running for this document, or one changed its summaries "
            "while the re-draft was being computed."
        },
    },
)
def resummarize(
    idx: int,
    payload: ResummarizePayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Re-run one summary: re-summarize its pages with its CURRENT category's prompt, replace the
    stored model output, and CLEAR the reviewer's edits. Synchronous.

    It does NOT necessarily re-OCR. ``as_row()`` carries the row's stored ``source_text`` (the duplicate
    check's extraction of exactly these pages) and ``summarize_row`` reuses it when non-blank, which is
    the point - re-OCRing a long row is minutes of work for the same bytes. Fresh OCR happens only when
    that text is blank or absent. This docstring claimed "re-OCR its pages" until 2026-07-31, which is
    how a hand-seeded row whose source_text did not match its pages produced a summary of the WRONG
    text with no error: legitimate reuse, misleading documentation."""
    summary = session.scalar(
        select(Summary).where(Summary.document_id == document.id, Summary.idx == idx)
    )
    if summary is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND_DETAIL)
    if document.active_job is not None:
        raise HTTPException(status_code=409, detail=_JOB_RUNNING_DETAIL)
    # Where the summary sits NOW; re-checked against the database after the model call.
    placed = (summary.idx, summary.row_start, summary.row_end, summary.row_category)

    # Prefer the current review row (full, live metadata); fall back to the summary's snapshot.
    review_row = session.scalar(
        select(ReviewRow).where(
            ReviewRow.document_id == document.id,
            ReviewRow.start == summary.row_start,
            ReviewRow.end == summary.row_end,
        )
    )
    flag = "x" if summary.manual_check else "-"
    row = (
        review_row.as_row()
        if review_row is not None
        else {
            "start": summary.row_start,
            "end": summary.row_end,
            "category": summary.row_category,
            "date": summary.date,
            "injury_date": "-",
            "flag": flag,
        }
    )
    # A visit row that opens on an RFA or a work status is titled from the visit's page, as in a
    # summarize run (`visit_merge.seed_title_pages`).
    seed_title_pages(session, document.id, [row])

    # Same resolver as the summarize route, and this path needs it MORE: it calls summarize_row
    # directly, so there is no Job carrying a model resolved at creation time.
    model = (payload.model if payload else None) or get_settings().model_for("body")
    prompt = catalog.get_prompt(session, "summary", str(row["category"]))
    # E-08 document-set context: the record's OTHER standalone diagnostic studies, so a document
    # carrying a records review does not restate a study summarized in its own right elsewhere. Only
    # the included rows count - an unchecked study is summarized nowhere, so suppressing it here would
    # drop it from the record entirely.
    studies = standalone_studies_from_rows(
        [
            other.as_row()
            for other in session.scalars(
                select(ReviewRow).where(
                    ReviewRow.document_id == document.id,
                    ReviewRow.include.is_(True),
                    ReviewRow.category == "3",
                )
            ).all()
        ],
        exclude=row,
    )
    try:
        output = summarize_row(
            document.stored_path, row, model, prompt=prompt, standalone_studies=studies
        )
    except PipelineError as exc:
        return _pipeline_error_response(document.id, exc)

    # The job check above ran BEFORE the model call, which takes seconds and holds nothing. A
    # summarize run can start in that gap - a reviewer pressing Summarize while the re-draft computes
    # is enough - and lay the record's summaries out again, so the one this draft is for can move or
    # be removed. On the live box (2026-10-19) that removal made this route fail with a 500; a move
    # would have written the draft at a position the run had just renumbered.
    if not _redraft_still_applies(session, document.id, summary.id, placed):
        raise HTTPException(status_code=409, detail=_REDRAFT_STALE_DETAIL)
    first = _redraft_row(session, document, summary, row, visit_outputs(output))
    session.commit()
    audit(session, "resummarize", user.id, document.id)
    # The re-draft can add or remove summaries - a page can now read as more or fewer visits than it
    # did - so the record's summary list is re-read before the title passes run over it.
    session.expire(document, ["summaries", "review_rows"])
    # Enriched, like every other summary response. A re-draft re-snapshots row_category from the row,
    # so this is also what CLEARS the "category changed" badge on the client.
    return _summary_response(document, first)


_BUNDLE_NAME_CHARS = re.compile(r"[^a-z0-9]+")


def _export_title_and_text(summary: Summary, *, with_pages: bool = False) -> tuple[str, str]:
    """Shared export title + body used by BOTH the Word and linked-PDF entries (so the two stay
    identical). Strips the internal [ManualCheck] and [Diagnostic Study] tags and the stale page
    suffix, then prepends the DOI.

    Both tags are internal review markers. They stay visible in the app, but a finished report or
    PDF cannot be edited to remove them, and the human-written deliverables this output is measured
    against carry neither. [Diagnostic Study] used to be RE-APPLIED here; it is now removed.

    ``with_pages`` re-applies the ``(Pages X-Y)`` suffix from the SUMMARY's stored range - which is
    not the same claim as "the row's current range", as this said until now. `row_start`/`row_end`
    are a snapshot, written once at generation and re-written only by a re-draft; nothing updates
    them when the reviewer re-spans a row. Re-applying from them is still the right thing, because
    the two can only agree or have no row at all: a summary is bound to its row by an EXACT
    ``(start, end)`` match, so a re-spanned row leaves the summary orphaned rather than moved, and
    there is then no current range to read (see `stranded_summaries`, which is what now reports
    that state instead of leaving it silent). The suffix carried in the stored title is a different
    thing - it came from the model and may never have matched - which is why it is stripped either
    way. Off by default: the presentable report carries no internal page ranges.

    The stripping itself now lives in `summarize_engine.presentable_title`, beside the `_row_tags`
    that apply the markers, because the bundle export path needed the same logic and could not import
    it from here.
    """
    title = presentable_title(
        _shown_title(summary),
        reviewer_edited=summary.edited_title is not None,
        category=summary.row_category,
    )
    if with_pages:
        title = f"{title} (Pages {summary.row_start}-{summary.row_end})"
    text = summary.effective_text()
    # A summary written before generation enforced one paragraph is flattened on the way out, and
    # one written before its point labels were put in title case (2026-11-11) gets them, so stored
    # records need no re-run. The MACHINE text only: a reviewer's own edit is theirs, and a
    # deposition is grouped by page on purpose.
    if summary.edited_text is None:
        text = title_case_labels(text)
        if str(summary.row_category) != "9":
            text = one_paragraph(text)
    # The Summaries UI strips the DOI prefix into its edit box, so a reviewer-saved body carries
    # none; restore it from the raw model output. doi_prefix owns the grammar, so a document that
    # states two injury dates keeps both.
    prefix = doi_prefix(summary.text)
    if prefix and "**DOI**" not in text:
        text = f"{prefix} {text}"
    return title, text


def _reviewed_before_key(summary: Summary) -> dict:
    """``{"reviewedBefore": True}`` for an entry the patient's earlier record already covered
    (`Summary.reviewed_before`), which both renderers highlight; nothing otherwise, so an entry
    without it is exactly the dict it always was."""
    return {"reviewedBefore": True} if summary.reviewed_before is not None else {}


def _export_entry(summary: Summary, *, with_pages: bool = False) -> dict:
    """One docx entry; the [ManualCheck] review flag is dropped from exports (see
    _export_title_and_text)."""
    title, text = _export_title_and_text(summary, with_pages=with_pages)
    return {
        "summaryDate": summary.effective_date(),
        "summaryTitle": title,
        "summaryText": text,
        "boldThroughout": bold_throughout(summary.row_category),
        **_reviewed_before_key(summary),
    }


def _record_pass(
    entries: list[dict], summaries: list[Summary], key: str, *, by_date: bool = False
) -> list[dict]:
    """The record-level passes over a delivered entry list, in order: the title passes
    (`summarize_engine.consistent_titles` - one spelling per provider and per facility, a listed
    system's abbreviation read as the system, one name for a PR-2), then the folds
    (`summarize_engine.fold_record_entries`): one entry per visit - a provider's category 1
    documents, or their category 5 notes, of one date, with that visit's RFA and work status -
    which needs the spellings to agree first, and one entry per date of laboratory results. Both
    renderers call this, so the Word and PDF deliverables list the same entries, and the Summaries
    tab runs the same title passes (`_tab_titles`). ``locked`` marks the entries whose title a
    reviewer edited: never rewritten, and they win. ``by_date`` is the record's one-entry-per-date
    choice (`Document.one_entry_per_date`): every same-date entry but a diagnostic study's and a
    lab's folds into one, in place of the visit fold."""
    locked = [s.edited_title is not None for s in summaries]
    categories = [str(s.row_category) for s in summaries]
    formats = _first_page_formats(summaries)
    titles = consistent_titles([e[key] for e in entries], categories, locked, formats)
    entries = [{**e, key: t} for e, t in zip(entries, titles, strict=True)]
    return fold_record_entries(entries, categories, key, by_date=by_date)


def _pdf_entry(summary: Summary, *, with_pages: bool = False) -> dict:
    """Linked-PDF entry: like _export_entry, plus ``startPage`` (the 1-based source page the title
    links to - unaffected by whether the page range is printed in the text)."""
    title, text = _export_title_and_text(summary, with_pages=with_pages)
    return {
        "summaryDate": summary.effective_date(),
        "linkTitle": title,
        "summaryText": text,
        "startPage": summary.row_start,
        "boldThroughout": bold_throughout(summary.row_category),
        **_reviewed_before_key(summary),
    }


def _download_name(document: Document, spec, ext: str) -> str:
    """A bundle download's filename, carrying the patient name like the other three do.

    `Lastname_Firstname_Medical_Records_List_of_Diagnostic_and_Operative_Reports.pdf`, through
    the SAME `_deliverable_filename` the MRR, the linked PDF and the memo use. It used to be a
    slug on its own - `diagnostic-operative.pdf` - so in a folder of four downloads for one
    record it was the only file that did not say whose record it was, and two patients' bundles
    collided in a downloads directory. The reviewers asked for it "similar to how the other
    files are named", which is this function rather than a fourth naming rule.

    `downloadName` is the reader-facing name the frontend declares per bundle. A client that
    predates it falls back to the OLD slug-only name rather than to a nameless file: an older
    page sending no `downloadName` keeps working exactly as it did."""
    name = (getattr(spec, "downloadName", None) or "").strip()
    if not name:
        label = getattr(spec, "label", None)
        slug = _BUNDLE_NAME_CHARS.sub("-", (label or "records").lower()).strip("-") or "records"
        return f"{slug}.{ext}"
    return _deliverable_filename(document, name.replace(" ", "_"), ext, fallback="records")


# A separately-downloaded document keeps SPACES in its name - the reviewers wrote the name they want,
# "Deposition of <name> 12-04-25" - but nothing that breaks a Content-Disposition header or a Windows
# path, and ASCII only for the same reason.
_SEPARATE_NAME_DROP = re.compile(r"[^A-Za-z0-9 .,'&()-]+")
# A title names the deponent only after a "<kind> of" pair ("Deposition of John Doe", "Continued
# Deposition of John Doe", "Transcript of the Deposition of John Doe"), where <kind> is deposition,
# depo or transcript. Everything else in a title describes the DOCUMENT - "Summary", "Volume 2" -
# and must never be read as a name: taking whatever was left once a few words were stripped
# produced "Deposition of Summary", and taking the words after the FIRST "of" produced "the of John
# Doe" from "Transcript of the Deposition of John Doe". So the name is the words after the LAST such
# pair, less the kind words; a title with no such pair falls back to the patient. The pair, not a
# bare "of", because a name can hold one ("Deposition of Custodian of Records"). Plain word
# matching rather than a regex: nothing to backtrack over, whatever a title holds.
_TITLE_KIND_WORDS = frozenset({"deposition", "depo", "transcript"})


def _words_after_of(title: str) -> list[str]:
    """The words after the last "<kind> of" pair (any case), less the document-kind words."""
    words = title.split()
    bare = [w.lower().strip(".,;:") for w in words]
    pairs = [
        i for i in range(len(bare) - 1) if bare[i] in _TITLE_KIND_WORDS and bare[i + 1] == "of"
    ]
    if not pairs:
        return []
    after = range(pairs[-1] + 2, len(words))
    return [words[i] for i in after if bare[i] not in _TITLE_KIND_WORDS]


# A name read off a title in capitals is title-cased, so the file reads like the reviewers' example
# - but word by word, not with `str.title()` over the whole name, which wrote a summary title's
# ", VOLUME II" as "Volume Ii" and a credential "MD" as "Md". A roman numeral and a word with no
# vowel (MD, DPM, CSR) keep their capitals; a dotted word ("M.D.", "PH.D.", "DR.") and an honorific
# or a suffix ("DR", "JR") read "M.D.", "Ph.D.", "Dr.", "Jr".
_NAME_ROMANS = frozenset({"II", "III", "IV", "VI", "VII", "VIII", "IX"})
_NAME_SHORT_WORDS = frozenset({"DR", "MR", "MRS", "MS", "JR", "SR", "ST"})
_NAME_VOWELS = frozenset("AEIOUY")


def _name_word(word: str) -> str:
    """One word of a name read off a title in capitals, cased as the note above says."""
    bare = word.strip(".,;:")
    if "." in bare or bare in _NAME_SHORT_WORDS:
        return word.title()
    letters = {c for c in bare if c.isalpha()}
    if bare in _NAME_ROMANS or (letters and not letters & _NAME_VOWELS):
        return word
    return word.title()


def _separate_who(row: dict, document: Document, summary_title: str = "") -> str:
    """Whose document this is: the name after "of" in its SUMMARY's title, else in its own row's
    title, else the patient's.

    The summary's title first (reviewer feedback, 2026-12-03: a doctor's deposition downloaded as
    "Deposition of <the patient>"). The row's title is what segmentation read off the first page,
    and on a deposition that is often the bare word "Deposition", or the case caption - so the file
    fell back to, or was named for, the patient. The summary title names the deponent ("DEPOSITION
    OF <NAME>, VOLUME II", `summarize_engine.deposition_title`), and it is the title the reviewer
    reads and corrects on the Summaries tab. A record not summarized yet still has its row's title.

    A title in capitals ("DEPOSITION OF JOHN DOE") is cased word by word (`_name_word`) so the
    filename reads like the reviewers' example; a title already in mixed case is kept as written."""
    for title in (summary_title, row.get("title") or ""):
        text = title.strip()
        rest = " ".join(_words_after_of("" if text == "-" else text))
        if rest:
            return " ".join(_name_word(w) for w in rest.split()) if rest.isupper() else rest
    names = (document.patient_first_name, document.patient_last_name)
    return " ".join(n.strip() for n in names if n and n.strip())


def _separate_filename(row: dict, document: Document, kind: str, summary_title: str = "") -> str:
    """`<kind> of <who> <MM-DD-YY>.pdf`, dropping whichever part the record does not state.

    ``summary_title`` is the title of the row's summary, when it has one (`_summary_titles`). The
    date is the row's own, in the two-digit-year shape every other date in the deliverable now
    uses. An undated row is named without one rather than with "Undated" or "-"."""
    who = _separate_who(row, document, summary_title)
    name = f"{kind} of {who}" if who else kind
    when = parsed_date({"summaryDate": row.get("date") or ""})
    if when:
        name = f"{name} {when:%m-%d-%y}"
    safe = " ".join(_SEPARATE_NAME_DROP.sub("", name).split()) or "document"
    return f"{safe}.pdf"


def _summary_titles(document: Document) -> dict[tuple[int, int], str]:
    """(start, end) -> the title of the record's summary of that sub-document, as the Summaries
    tab and the Word letter show it (`_tab_titles`), without its decoration.

    By the exact page range, the way a summary binds to its row. A summary left out of the export
    keeps its own tidied title: it still says whose deposition it is. Of several summaries of one
    range, a delivered one before one left out, and the first visit's."""
    shown = _tab_titles(document)
    titles: dict[tuple[int, int], str] = {}
    for summary in sorted(document.summaries, key=lambda s: (s.excluded, s.part)):
        title = shown.get(summary) or _tab_title(summary)
        titles.setdefault((summary.row_start, summary.row_end), split_decoration(title)[1])
    return titles


def _separate_members(
    document: Document, matched: list[dict], kind: str
) -> list[tuple[str, bytes]]:
    """One PDF per matched row, in record order, each named for itself.

    Two rows can legitimately produce the same name - one person deposed twice on an undated
    transcript - so a repeat gets " (2)", " (3)" rather than overwriting the first inside a zip."""
    titles = _summary_titles(document)
    members: list[tuple[str, bytes]] = []
    seen: dict[str, int] = {}
    for row in matched:
        name = _separate_filename(row, document, kind, titles.get((row["start"], row["end"]), ""))
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:
            name = f"{name[: -len('.pdf')]} ({seen[name]}).pdf"
        members.append((name, bundles.build_bundle_pdf(document.stored_path, [row]).getvalue()))
    return members


def _zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    """`members` as one archive.

    ZIP_STORED, not DEFLATED: every member is already a compressed container - a .docx IS a zip,
    and PDF content streams are deflated - so compressing again costs CPU proportional to a whole
    source record and saves close to nothing."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, blob in members:
            archive.writestr(name, blob)
    return buffer.getvalue()


def _letter_pages(document: Document) -> int:
    """How many pages the letter says arrived: the cover sheet's count where one was entered.

    `page_count` is the PDF's own length and is reliably the LONGER of the two, because pages
    are attached to the file downstream - measured against four human deliverables, 311/309,
    293/290, 244/241 and 229/226. The reviewers were explicit that the cover sheet carries the
    real figure, which is what `pages_received` exists to hold.

    NULL until somebody types it, and then this is the count the letter always used, so a record
    nobody has filled in reads exactly as it did before that field existed - unless the uploader
    typed an office count, which is that figure (`letter_pages_received`).
    """
    return document.letter_pages_received() or document.page_count


def _deliverable_filename(document: Document, suffix: str, ext: str, *, fallback: str) -> str:
    """`Lastname_Firstname_Medical_Records_<suffix>.<ext>` from the persisted header, falling
    back to `<original-filename>_<suffix>.<ext>` when no patient name was extracted.

    One rule for all three deliverables. It was two copies of the same nine lines differing
    only in the suffix and the extension, and the zip would have made a third.

    A patient's second and later record carries its number after the name - `..._MRR 2.docx`,
    `..._linked 3.pdf` - the way the reviewers renamed them by hand (2026-11-13): two records of
    one patient otherwise download under the same names. The first is not numbered. The number is
    the record's place among the patient's records (`previous_reviews.record_number`)."""
    number = _record_number(document)
    parts = [
        p.strip()
        for p in (document.patient_last_name, document.patient_first_name)
        if p and p.strip()
    ]
    tail = [suffix] if suffix else []
    if parts:
        base = "_".join([*parts, "Medical_Records", *tail])
    else:
        stem = os.path.splitext(os.path.basename(document.original_filename or fallback))[0]
        base = "_".join([stem, *tail])
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", base).strip("_") or fallback
    return f"{safe} {number}.{ext}" if number > 1 else f"{safe}.{ext}"


def _record_number(document: Document) -> int:
    """The record's number among its patient's records, read through the session it was loaded
    in; 1 when it is not in one (nothing to compare it with)."""
    session = object_session(document)
    return previous_reviews.record_number(session, document) if session is not None else 1


def _summary_filename(document: Document) -> str:
    # "MRR", not "summary": the reviewers asked for the name the deliverables they receive from
    # outside use, so the Word document says what it is.
    return _deliverable_filename(document, "MRR", "docx", fallback="summaries")


def _linked_filename(document: Document) -> str:
    return _deliverable_filename(document, "linked", "pdf", fallback="record")


def _zip_filename(document: Document) -> str:
    return _deliverable_filename(document, "", "zip", fallback="record")


# The 503 `_offer_download` raises, as every export route documents it. One constant, not a copy per route.
_DOWNLOAD_STORE_UNAVAILABLE = {
    "description": "The download store is unavailable, so the file could not be prepared."
}


def _offer_download(
    content: bytes, media_type: str, filename: str, document: Document, user: User
) -> dict:
    """Park a finished export and answer with where to download it (#389). Every export ends here.

    The POST used to answer with the file itself, which the page held in a Blob - and Chrome cannot
    page a large Blob to disk on a machine short of space, so on the shared reviewer host it cut
    exports short (15.8 of 19.5 MB, 16.8 of 22.2, 16.2 of 37.0 on 2026-09-24). Now the file waits
    behind a short-lived token and the browser fetches it with an ordinary link
    (`app/api/downloads.py`), which streams to disk. Everything before this call - validation, the
    audit entry, every error response - is unchanged."""
    try:
        return downloads.prepare(
            user_id=user.id,
            document_id=document.id,
            content=content,
            media_type=media_type,
            filename=filename,
        )
    except downloads.DownloadsUnavailable as exc:
        raise HTTPException(status_code=503, detail=DOWNLOADS_UNAVAILABLE) from exc


def _processor_name(user: User) -> str:
    """The name the record review's Labor Code paragraph credits with the record work.

    ``REPORT_PROCESSOR_NAME`` when the deployment sets one: the senior reviewer asked on
    2026-12-08 for his name on every record for now, whoever downloads it. Otherwise the reviewer
    running the export, who is the one who did the record work, so the name is taken from the
    session rather than asked for again. An account with no display name and no setting leaves it
    empty, which drops the Labor Code sentences - see `intro_sentence`. Only the letter and the
    linked PDF use this; the memo is signed by whoever writes it.
    """
    return get_settings().report_processor_name.strip() or (user.name or "").strip()


def _processor_credential() -> str:
    """What follows the processor's name in that paragraph: ``REPORT_PROCESSOR_CREDENTIAL``, the
    named processor's own qualification (the senior reviewer, 2026-12-09: "<name>, Bachelor of
    Science in Biology"). Only together with ``REPORT_PROCESSOR_NAME``: when the name falls back
    to the downloading account, one person's qualification must not follow another's name.
    Empty means the shared wording, `reporting.REVIEWER_CREDENTIAL`."""
    settings = get_settings()
    if not settings.report_processor_name.strip():
        return ""
    return settings.report_processor_credential.strip()


def _nothing_to_review(document: Document) -> bool:
    """Whether the record was identified and none of its documents is ticked for summary - the
    reviewer's way of saying nothing received is pertinent. Its review still exports: the letter
    says so in place of the entries (`reporting.NO_PERTINENT_RECORDS`) and lists the documents."""
    rows = document.review_rows
    return bool(rows) and not any(row.include for row in rows)


def _included_summaries(document: Document) -> list[Summary]:
    """The summaries an export ships: none when there is nothing to review
    (`_nothing_to_review`), else 409 while the record has none yet - a ticked document not yet
    summarized must never go out as "no pertinent medical records"."""
    included = [s for s in document.summaries if not s.excluded]
    if not included and not _nothing_to_review(document):
        raise HTTPException(status_code=409, detail="no summaries to export yet")
    return included


def _mrr_docx_bytes(
    session: Session, document: Document, payload: ExportPayload, user: User
) -> bytes:
    """The MRR Word document. ONE definition, shared by /export and /export/zip.

    Two call sites each building their own `build_mrr_document(...)` is how a delivered
    document drifts from itself: the bundle export shipped internal review markers to a
    client for exactly that reason, and the Word and PDF renderers disagreed about a
    heading and a separator for the same one. The zip has to hand over the same file the
    button does, so there is one definition and both callers take it."""
    summaries = _included_summaries(document)
    entries = _record_pass(
        [_export_entry(s, with_pages=payload.includePageNumbers) for s in summaries],
        summaries,
        "summaryTitle",
        by_date=document.one_entry_per_date,
    )
    docx = build_mrr_document(
        entries,
        _letter_pages(document),
        payload.patientName,
        payload.patientdob,
        payload.QMEorAME,
        details=ReportDetails(
            doctor=document.doctor or "",
            attorney_name=document.attorney_name or "",
            lawfirm=payload.lawfirm,
            letter_type=document.letter_type or "",
            letter_date=document.letter_date or "",
            # Who did the record work: the deployment's named processor, else the reviewer
            # running the export - see `_processor_name` and `_processor_credential`.
            reviewer_name=_processor_name(user),
            reviewer_credential=_processor_credential(),
            accounting=_record_accounting(session, document),
        ),
    )
    buffer = io.BytesIO()
    docx.save(buffer)
    return buffer.getvalue()


def _linked_pdf_bytes(
    session: Session, document: Document, payload: ExportPayload, user: User
) -> bytes:
    """The combined linked PDF. ONE definition, shared by /export/pdf and /export/zip.

    It takes the SAME opening paragraph the Word document does. Only the FONT is Word-only,
    which is the reviewers' own answer ("does not need the font on that one"); the covering
    letter, the sender and the Labor Code sentences are facts about the record, and the PDF
    having none of them is what the review caught."""
    summaries = _included_summaries(document)
    entries = _record_pass(
        [_pdf_entry(s, with_pages=payload.includePageNumbers) for s in summaries],
        summaries,
        "linkTitle",
        by_date=document.one_entry_per_date,
    )
    return build_linked_pdf(
        document.stored_path,
        entries,
        _letter_pages(document),
        payload.patientName,
        payload.patientdob,
        payload.QMEorAME,
        details=ReportDetails(
            attorney_name=document.attorney_name or "",
            lawfirm=payload.lawfirm,
            letter_type=document.letter_type or "",
            letter_date=document.letter_date or "",
            # Who did the record work: the deployment's named processor, else the reviewer
            # running the export - see `_processor_name` and `_processor_credential`.
            reviewer_name=_processor_name(user),
            reviewer_credential=_processor_credential(),
            accounting=_record_accounting(session, document),
        ),
    )


def _delivered_entries(session: Session, document: Document) -> dict[int, list[tuple[str, str]]]:
    """Start page -> the (date, title) pairs a DELIVERED document states, for the bundle cover page.

    Not `row['title']`: that is what segmentation read off the page, and the cover list wants the
    formatted header line the summarizer writes - the one that carries the author, the facility
    and the study, which is what splits into their PROVIDER and REPORT TITLE columns. Measured on
    one server, the two strings differ on every row and the row's version is about a third as
    long.

    Through `presentable_title` for the reason #162 exists: the stored title carries the internal
    review markers, and this is a page a client reads.

    One line per DOCUMENT, keyed by its start page, and a page of several visits is one document in
    the bundle. It is listed with its FIRST visit's date: the summaries are read in visit order,
    and a later visit under the same title adds no line. Unordered, whichever visit the database
    returned first would have set the date. A page of several STUDIES is one line per study, each
    under its own title (`summarize_engine.split_studies`) - one line would name the first study
    and hide the others.
    """
    entries: dict[int, list[tuple[str, str]]] = {}
    for summary in session.scalars(
        select(Summary)
        .where(
            Summary.document_id == document.id,
            Summary.excluded.is_(False),
        )
        .order_by(Summary.part, Summary.id)
    ).all():
        if summary.row_start is None:
            continue
        title = presentable_title(
            _shown_title(summary),
            reviewer_edited=summary.edited_title is not None,
            category=summary.row_category,
        )
        listed = entries.setdefault(summary.row_start, [])
        if all(title != seen for _, seen in listed):
            listed.append((summary.effective_date(), title))
    return entries


def _bundle_cover(session: Session, document: Document, spec, rows) -> bytes | None:
    """The list page for one bundle, or None when it was not asked for or has nothing to say."""
    heading = (getattr(spec, "coverHeading", None) or "").strip()
    if not heading:
        return None
    entries = bundles.cover_entries(rows, _delivered_entries(session, document))
    if not any(any(entry) for entry in entries):
        # Every cell empty - an unsummarized record with untitled, undated rows. A bordered
        # table of blanks in front of the documents is worse than no cover page.
        return None
    return bundles.build_cover_pdf(heading, entries)


def _memo_docx_bytes(
    session: Session, document: Document, payload: ExportPayload, user: User
) -> bytes:
    """The covering memo. ONE definition, shared by /export/memo and /export/zip.

    Same reason as the two builders above: the archive has to hand over the file the button hands
    over, not a second rendering of it.

    Unlike them it does NOT go through `_included_summaries`, because the memo reports what
    ARRIVED rather than what was written - a record still being worked has a memo and does not yet
    have a report. Inside the archive that distinction is invisible: the zip has already refused
    with 409 before this runs, because the Word document it also carries needs summaries.
    """
    docx = build_memo_document(
        _record_accounting(session, document),
        MemoDetails(
            doctor=document.doctor or "",
            patient_name=payload.patientName,
            attorney_name=document.attorney_name or "",
            lawfirm=payload.lawfirm,
            letter_type=document.letter_type or "",
            letter_date=document.letter_date or "",
            reviewer_name=(user.name or "").strip(),
            # Today, in the format their own memo prints. The reviewer is writing it now, and
            # nothing on the record records when a memo was sent.
            memo_date=datetime.now(UTC).strftime("%B %d, %Y"),
            pages_stated=document.letter_pages_received() or 0,
            pages_on_file=document.page_count or 0,
        ),
    )
    buffer = io.BytesIO()
    docx.save(buffer)
    return buffer.getvalue()


def _bundle_members(session: Session, document: Document, specs) -> list[tuple[str, bytes]]:
    """One combined PDF per bundle that matches something in this record.

    Reads `bundles.matched_rows` directly rather than `_matched_rows`, because an empty
    match SKIPS that bundle instead of failing the whole download: a record with no
    depositions still has an MRR and a linked PDF worth handing over."""
    if not specs:
        return []
    rows = [
        row.as_row()
        for row in session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == document.id).order_by(ReviewRow.idx)
        ).all()
    ]
    left_out = _left_out(session, document)
    members: list[tuple[str, bytes]] = []
    for spec in specs:
        matched = (
            bundles.matched_rows(
                rows,
                spec.categories,
                summarized_only=getattr(spec, "summarizedOnly", False),
                left_out=left_out,
            )
            if spec.categories
            else []
        )
        if not matched:
            continue
        kind = (getattr(spec, "separateAs", None) or "").strip()
        if kind:
            members.extend(_separate_members(document, matched, kind))
            continue
        pdf = bundles.build_bundle_pdf(
            document.stored_path, matched, cover=_bundle_cover(session, document, spec, matched)
        )
        members.append((_download_name(document, spec, "pdf"), pdf.getvalue()))
    return members


def _memo_filename(document: Document) -> str:
    # Delegates like the other three. It wrote all nine lines out again, which is the very
    # duplication `_deliverable_filename`'s docstring was added to stop - @adrian-g, on review.
    # `fallback="memo"` preserves both REACHABLE behaviours exactly; the branch where they
    # differ needs `original_filename` to be absent, and that column is NOT NULL.
    return _deliverable_filename(document, "memo", "docx", fallback="memo")


def _matched_rows(session: Session, document: Document, categories, summarized_only=False):
    """The current review rows whose category is in the requested set, or raise: empty/invalid
    categories -> 400; a set that matches nothing in this record -> 409.

    With ``summarized_only`` a match whose every document is unticked for summary, or left out of
    the export on the Summaries tab, is its own 409, saying so: "no matching documents" would send
    the reviewer looking for documents that are on screen, unticked.

    The duplicate rule lives in `bundles.matched_rows`, not here - see that function. This one only
    loads the rows and maps the error codes.
    """
    if not isinstance(categories, list) or not categories:
        raise HTTPException(status_code=400, detail="categories must be a non-empty list")
    rows = [
        row.as_row()
        for row in session.scalars(
            select(ReviewRow).where(ReviewRow.document_id == document.id).order_by(ReviewRow.idx)
        ).all()
    ]
    matched = bundles.matched_rows(rows, categories)
    if not matched:
        raise HTTPException(status_code=409, detail="no matching documents in this record")
    if not summarized_only:
        return matched
    ticked = bundles.matched_rows(
        rows, categories, summarized_only=True, left_out=_left_out(session, document)
    )
    if not ticked:
        raise HTTPException(status_code=409, detail=_NONE_TICKED_DETAIL)
    return ticked


def _record_accounting(session: Session, document: Document):
    """The page accounting for the closing sentences, or None when there are no rows.

    THE PAGE COUNT FOLLOWS THE COVER SHEET where a reviewer has entered one. The reviewers
    were explicit that the file's own length is the wrong number - "we should get the actual
    page count from the cover sheet since there are sometimes additional pages attached by us
    on the pdf" - and the gap is measurable rather than theoretical: against four human
    deliverables the file ran 311/309, 293/290, 244/241 and 229/226. `pages_received` is
    NULL until somebody says, and then this falls back to the file exactly as it did before
    that field existed.

    Loaded here rather than from `document.review_rows` so the read is one explicit query on
    the export path rather than a lazy relationship walked per attribute - the shape #293 had
    to fix on the listing endpoint.
    """
    rows = session.scalars(
        select(ReviewRow).where(ReviewRow.document_id == document.id).order_by(ReviewRow.idx)
    ).all()
    if not rows:
        return None
    return record_accounting(
        rows,
        document.letter_pages_received() or document.page_count,
        # The file's own length, so a mistyped cover-sheet figure cannot blank the closing
        # sentences of three deliverables - see `record_accounting`.
        pages_on_file=document.page_count,
    )


def _note_download(document: Document) -> None:
    """Stamp the review as downloaded now (`Document.downloaded_at`), for the records list.

    Called by the three exports that carry the summaries - the Word letter, the linked PDF and the
    ZIP - after the file is built, so a failed build stamps nothing; the `audit` call after it
    commits the stamp. The memo and category bundles are not the review and do not stamp it."""
    document.downloaded_at = datetime.now(UTC)


@router.post(
    "/{document_id}/export",
    responses={
        409: {
            "description": "There are no summaries to export yet, and a document is "
            "ticked for summary."
        },
        503: _DOWNLOAD_STORE_UNAVAILABLE,
    },
)
def export_document(
    payload: ExportPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    payload = payload or ExportPayload()
    content = _mrr_docx_bytes(session, document, payload, user)
    _note_download(document)
    audit(session, "export", user.id, document.id)
    return _offer_download(content, DOCX_MIMETYPE, _summary_filename(document), document, user)


@router.post(
    "/{document_id}/export/pdf",
    responses={
        409: {
            "description": "There are no summaries to export yet, and a document is "
            "ticked for summary."
        },
        503: _DOWNLOAD_STORE_UNAVAILABLE,
    },
)
def export_document_pdf(
    payload: ExportPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Combined linked PDF: the summary letter (two-column, blue linked titles) followed by the
    full source record, each title linking to that sub-document's first source page."""
    payload = payload or ExportPayload()
    pdf_bytes = _linked_pdf_bytes(session, document, payload, user)
    _note_download(document)
    audit(session, "export_pdf", user.id, document.id)
    return _offer_download(pdf_bytes, _PDF_MEDIA_TYPE, _linked_filename(document), document, user)


@router.post("/{document_id}/export/memo", responses={503: _DOWNLOAD_STORE_UNAVAILABLE})
def export_document_memo(
    payload: ExportPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """The covering memo that goes to the doctor's office with the review.

    IT ASKS FOR NOTHING THE RECORD ALREADY HOLDS. The doctor comes from the review page's
    dropdown, the sender from the report header, and the reviewer signing it from the session -
    the same source the letter's own Labor Code sentence uses. `payload` is here only because
    the export dialog posts one body to all three endpoints; the patient name and firm are
    taken from it for the same reason the two exports do, so a reviewer correcting a name in
    the dialog sees it on every document that download produces.

    NO 409 when the record has no summaries, unlike the two exports. The memo reports what
    ARRIVED - how many pages, how many were remarked upon, what the rest were - and that is
    answerable from the reviewer's rows alone. A record still being worked has a memo; it does
    not yet have a report."""
    payload = payload or ExportPayload()
    content = _memo_docx_bytes(session, document, payload, user)
    audit(session, "export_memo", user.id, document.id)
    return _offer_download(content, DOCX_MIMETYPE, _memo_filename(document), document, user)


@router.post(
    "/{document_id}/export/zip",
    responses={
        409: {
            "description": "There are no summaries to export yet, and a document is "
            "ticked for summary."
        },
        503: _DOWNLOAD_STORE_UNAVAILABLE,
    },
)
def export_document_zip(
    payload: ExportZipPayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Every deliverable for this record in one archive: the MRR Word document, the linked
    PDF, the covering memo, and one combined PDF per requested category bundle.

    The reviewers asked for a single download instead of four. Each member is produced by
    the same function its own route uses, so the archive cannot drift from what those
    buttons hand over.

    NOT included: the bundle SUMMARIZE report. That route generates fresh summaries - three
    model calls per matched row - so folding it in would turn one click into minutes of
    billed work inside a request that would outlive its own timeout. It stays a deliberate
    second click on the bundle page.

    COST: the linked PDF embeds the whole source record, and this holds it once as bytes and
    again inside the archive, so peak memory is roughly twice what /export/pdf already uses
    on the same record. That is acceptable at the sizes here and it is the pattern both
    single-file routes already set; if a 2,600-page record ever makes it bite, the fix is to
    build the archive into a SpooledTemporaryFile so it spills to disk instead of RAM."""
    payload = payload or ExportZipPayload()
    members: list[tuple[str, bytes]] = [
        (_summary_filename(document), _mrr_docx_bytes(session, document, payload, user)),
        (_linked_filename(document), _linked_pdf_bytes(session, document, payload, user)),
        (_memo_filename(document), _memo_docx_bytes(session, document, payload, user)),
    ]
    members.extend(_bundle_members(session, document, payload.bundles))
    _note_download(document)
    audit(session, "export_zip", user.id, document.id)
    return _offer_download(
        _zip_bytes(members), "application/zip", _zip_filename(document), document, user
    )


@router.post(
    "/{document_id}/bundle/pdf",
    # 400 and 409 come from `_matched_rows`, which this handler calls; 503 from `_offer_download`.
    responses={
        400: {"description": "The category list is empty."},
        409: {
            "description": "No sub-document in this record matches those categories, or none "
            "that matches is ticked for summary and in the export (summarizedOnly)."
        },
        503: _DOWNLOAD_STORE_UNAVAILABLE,
    },
)
def bundle_pdf(
    payload: BundlePayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Combine the category-matched documents' pages into one downloadable PDF (no LLM).

    Carries the same cover page the archive's copy does, from the same builder, so the file this
    button hands over and the one inside the folder are not two different documents."""
    payload = payload or BundlePayload()
    matched = _matched_rows(session, document, payload.categories, payload.summarizedOnly)
    kind = (payload.separateAs or "").strip()
    if kind:
        # One file per document. A single match is handed over as that PDF; several as a zip
        # named like the combined download would have been.
        members = _separate_members(document, matched, kind)
        audit(session, "bundle_pdf", user.id, document.id)
        if len(members) == 1:
            name, blob = members[0]
            return _offer_download(blob, _PDF_MEDIA_TYPE, name, document, user)
        filename = _download_name(document, payload, "zip")
        return _offer_download(_zip_bytes(members), "application/zip", filename, document, user)
    buffer = bundles.build_bundle_pdf(
        document.stored_path, matched, cover=_bundle_cover(session, document, payload, matched)
    )
    audit(session, "bundle_pdf", user.id, document.id)
    filename = _download_name(document, payload, "pdf")
    return _offer_download(buffer.getvalue(), _PDF_MEDIA_TYPE, filename, document, user)


@router.post(
    "/{document_id}/bundle/summarize",
    # 400 and the first 409 come from `_matched_rows`; the cap check below adds the second 409.
    # 422 and 503 come from `_pipeline_error_response`: this route reads pages, so unlike
    # /bundle/pdf it can fail on the document itself or on a missing OCR binary. Both were
    # reachable before and undeclared; the all-blank case (every matched document unreadable) is
    # the 422 that `bundle_summary_entries` re-raises rather than streaming an empty report.
    responses={
        400: {"description": "The category list is empty."},
        409: {
            "description": "No sub-document in this record matches those categories, none that "
            "matches is ticked for summary and in the export (summarizedOnly), or the match is "
            "larger than the on-demand summarize limit."
        },
        # 422 is FastAPI's own validation-error code, and declaring it here REPLACES that
        # description - so it has to name both meanings or the generated spec loses one.
        422: {
            "description": "The request body is invalid, OR no readable text was found in the "
            "matching documents / the PDF could not be opened."
        },
        503: {"description": "Text recognition (OCR), or the download store, is unavailable."},
    },
)
def bundle_summarize(
    payload: BundlePayload | None = None,
    document: Document = Depends(get_owned_document),
    session: Session = Depends(get_db),
    user: User = Depends(current_active_user),
):
    """Summarize just the category-matched documents into a filtered Word report (synchronous,
    bounded by BUNDLE_SUMMARIZE_CAP; larger records route to the main Summaries flow)."""
    payload = payload or BundlePayload()
    matched = _matched_rows(session, document, payload.categories, payload.summarizedOnly)
    cap = get_settings().bundle_summarize_cap
    if len(matched) > cap:
        raise HTTPException(
            status_code=409,
            detail=(
                f"{len(matched)} matching documents exceeds the on-demand limit of {cap}; "
                "use the main Summaries flow for a record this large"
            ),
        )
    # Same resolver again. `bundle_summary_entries` defaults `model=None`, which summarize_row
    # would have resolved correctly on its own - passing `summary_model` is what defeated that.
    model = payload.model or get_settings().model_for("body")
    # Titled from the visit's page where a row opens on an RFA or a work status, as in a run.
    seed_title_pages(session, document.id, matched)
    try:
        entries = bundles.bundle_summary_entries(
            document.stored_path,
            matched,
            model,
            prompt_for=lambda row: catalog.get_prompt(session, "summary", str(row["category"])),
        )
    except PipelineError as exc:
        return _pipeline_error_response(document.id, exc)
    docx = build_mrr_document(
        entries,
        _letter_pages(document),
        payload.patientName,
        payload.patientdob,
        payload.QMEorAME,
        details=ReportDetails(lawfirm=payload.lawfirm),
    )
    buffer = io.BytesIO()
    docx.save(buffer)
    audit(session, "bundle_summarize", user.id, document.id)
    filename = _download_name(document, payload, "docx")
    return _offer_download(buffer.getvalue(), DOCX_MIMETYPE, filename, document, user)
