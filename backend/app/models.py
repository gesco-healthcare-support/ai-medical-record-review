"""SQLAlchemy models for the FastAPI backend.

Ported from the Flask mrr_ai/models.py. The nine domain tables are copied verbatim (they were
already framework-agnostic). User/Role/roles_users MIRROR the exact Flask-Security fsqla_v3
schema introspected from the live DB (PRAGMA table_info) so the SQLite -> Postgres migration is
1:1 and existing argon2id logins survive; most fsqla columns (MFA/WebAuthn/unified-signin) are
unused today but kept for byte-compatibility per decision 2026-07-14.

Column-name notes: the fsqla default table name is "user" and columns "end"/"date" are SQL
reserved-ish words; SQLAlchemy quotes them automatically, and the names are kept identical to
match the source schema.
"""

import re
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi_users_db_sqlalchemy.access_token import SQLAlchemyBaseAccessTokenTable
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym

from app.db import Base

# Foreign-key targets and the cascade rule, spelled once: each must match a table name
# declared below, and a repeated literal is where a rename silently goes wrong.
_FK_USER_ID = "user.id"
_FK_DOCUMENTS_ID = "documents.id"
_CASCADE_DELETE_ORPHAN = "all, delete-orphan"

# The types of visit with no appointment (services/billing_sheet.py `VISIT_TYPES`): a
# supplemental report (SUPP), and records that came in too late for the evaluation (LATE, shown
# as "Late Meds"). Their report is due REPORT_DAYS_AFTER_RECEIVED days after the records were
# received; any other visit's is due on its appointment date (the office's answer, 2026-11-25).
VISITS_WITHOUT_APPOINTMENT: tuple[str, ...] = ("SUPP", "LATE")
REPORT_DAYS_AFTER_RECEIVED = 40
# `documents.review_source` for a record an outside vendor reviews (services/billing_sheet.py).
OUTSIDE_VENDOR = "outside_vendor"


def _iso_day(value: date | None) -> str:
    """A stored day as ``YYYY-MM-DD``, or ``""`` when there is none - the list's date fields."""
    return value.isoformat() if value else ""


def _uuid() -> str:
    import uuid

    return str(uuid.uuid4())


def _uniquifier() -> str:
    """A fresh fs_uniquifier for FastAPI-Users-created accounts. The column is retained from the
    Flask-Security schema (kept NOT NULL + unique for the 1:1 migration) but is no longer the
    session identity; FastAPI-Users keys sessions by user id via the access_token table."""
    import uuid

    return uuid.uuid4().hex


def _utcnow() -> datetime:
    return datetime.now(UTC)


# WHY A SUMMARY CARRIES THE MANUAL CHECK, for the Summaries tab's "Needs a look" hover (a
# reviewer, 2026-12-11: "sometimes it is flagged but reviewers are not aware of the reason"). The
# check is set from three things (`worker/tasks.py`): the row's own flag - the identification step's
# AI marks a document "x" for substantial handwriting, a check-box form, a work-status report or a
# QME/PQME/AME report (`services/gemini.py`) - and, at summary time, a body cut off at the token
# cap or written by the fallback model. The row's flag is the one that puts `[ManualCheck] ` before
# the stored title, so the title tells the two apart; the row's category and the title say which
# of the always-marked kinds it is. Measured on the live box (2026-12-11), 14,015 of 24,557
# summaries carry the check: 506 an evaluator's report (12/13), 740 a work-status report, 12,753
# another document the AI marked, 16 a summary it could not finish normally.
_MANUAL_CHECK_TAG = "[ManualCheck]"
_EVALUATOR_REPORT_CATEGORIES = frozenset({"12", "13"})
_WORK_STATUS_TITLE = re.compile(
    r"\bwork\s+(?:activity\s+)?status\b|\bactivity\s+status\b", re.IGNORECASE
)


def manual_check_reason(
    manual_check: bool, title: str | None, row_category: str | None, shown_title: str | None
) -> str | None:
    """Why a summary carries the manual check: ``evaluator_report``, ``work_status``,
    ``identification`` (another document the identification step's AI marked: handwriting or a
    check-box form), ``cut_short`` (a body cut off or written by the fallback model), or None when
    it carries none. ``title`` is the title as stored, ``shown_title`` the one shown."""
    if not manual_check:
        return None
    if not (title or "").lstrip().startswith(_MANUAL_CHECK_TAG):
        return "cut_short"
    if str(row_category or "") in _EVALUATOR_REPORT_CATEGORIES:
        return "evaluator_report"
    if _WORK_STATUS_TITLE.search(shown_title or title or ""):
        return "work_status"
    return "identification"


def _utc_iso(value: datetime | None) -> str | None:
    """Serialize a stored timestamp as UTC, with the offset the browser needs to read it as UTC.

    Every domain timestamp column is a bare `DateTime` (TIMESTAMP WITHOUT TIME ZONE), so a value
    read back can never carry tzinfo even though `_utcnow` wrote an aware UTC one - and a bare
    `isoformat()` therefore produced "2026-08-27T01:00:00" with no Z and no offset. The ECMAScript
    date-time grammar reads that form as LOCAL time, so `new Date(doc.created_at)` in the browser
    shifted every timestamp by the viewer's offset.

    Two visible consequences on the landing table, both measured in Pacific (UTC-7): the Uploaded
    date was a day late for anything uploaded after 17:00 local, and Last activity read "Just now"
    for a record whose last job finished up to seven hours ago - so the column could not distinguish
    a stalled record from a fresh one, which is the only thing it is for.

    Fixed at the serializer rather than by migrating the columns: the stored values ARE UTC and are
    correct, only the wire format was ambiguous, so this needs no migration and cannot reinterpret
    any existing row.
    """
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


# --- auth (Flask-Security fsqla_v3 schema, mirrored exactly) --------------------------------

roles_users = Table(
    "roles_users",
    Base.metadata,
    Column("user_id", Integer, ForeignKey(_FK_USER_ID)),
    Column("role_id", Integer, ForeignKey("role.id")),
)


class Role(Base):
    __tablename__ = "role"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(255))
    permissions: Mapped[str | None] = mapped_column(Text)
    update_datetime: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )


class User(Base):
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(255), unique=True)
    # argon2id hash, carried over from Flask-Security
    password: Mapped[str | None] = mapped_column(String(255))
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    fs_uniquifier: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, default=_uniquifier
    )
    fs_webauthn_user_handle: Mapped[str | None] = mapped_column(String(64))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    current_login_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_login_ip: Mapped[str | None] = mapped_column(String(64))
    current_login_ip: Mapped[str | None] = mapped_column(String(64))
    login_count: Mapped[int | None] = mapped_column(Integer)
    tf_primary_method: Mapped[str | None] = mapped_column(String(64))
    tf_totp_secret: Mapped[str | None] = mapped_column(String(255))
    tf_phone_number: Mapped[str | None] = mapped_column(String(128))
    mf_recovery_codes: Mapped[str | None] = mapped_column(Text)
    us_totp_secrets: Mapped[str | None] = mapped_column(Text)
    us_phone_number: Mapped[str | None] = mapped_column(String(128))
    create_datetime: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    update_datetime: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
    # Project-added columns.
    name: Mapped[str | None] = mapped_column(String(255))
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # FastAPI-Users requires an is_verified attribute; registration is non-confirmable so this
    # stays False and is never gated on (we depend on current_active_user, not _verified).
    is_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    roles: Mapped[list["Role"]] = relationship("Role", secondary=roles_users)

    # FastAPI-Users reads/writes these attribute names; map them onto the existing fsqla columns
    # so the migrated data is reused verbatim (superuser == our admin flag). Synonyms are writable,
    # so the adapter's create/update set the underlying columns correctly.
    hashed_password = synonym("password")
    is_active = synonym("active")
    is_superuser = synonym("is_admin")


class AccessToken(SQLAlchemyBaseAccessTokenTable[int], Base):
    """Opaque server-side session token (FastAPI-Users DatabaseStrategy). The base provides
    `token` (PK) + `created_at`; we add the user FK. Postgres stays the source of truth for
    sessions, which allows server-side revocation on logout. Carries no PHI."""

    __tablename__ = "access_token"

    # The base declares `user_id: ID` for type checkers only (no column at runtime); a mapped column
    # cannot match that declared type, and queries use this as a column, so the override is ignored.
    user_id: Mapped[int] = mapped_column(  # pyright: ignore[reportIncompatibleVariableOverride]
        Integer, ForeignKey(_FK_USER_ID, ondelete="cascade"), nullable=False
    )


# --- domain (copied from mrr_ai/models.py) --------------------------------------------------

ROW_FIELDS = ("start", "end", "category", "title", "date", "injury_date", "flag")


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey(_FK_USER_ID), nullable=False, index=True
    )
    # PHI-bearing: never log
    original_filename: Mapped[str] = mapped_column(String(512), nullable=False)
    stored_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="uploaded")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )
    # Report-header fields: auto-extracted on identify, reviewer-editable (all nullable).
    patient_first_name: Mapped[str | None] = mapped_column(String(255))
    patient_last_name: Mapped[str | None] = mapped_column(String(255))
    patient_dob: Mapped[str | None] = mapped_column(String(32))
    # The patient's ID (the office's account number for the patient), from the upload's file name or
    # typed by the uploader (services/patient_ids.py). It finds the patient's other records, in any
    # reviewer's account. NULL means nobody has given it yet. Patient data: never log it.
    patient_id: Mapped[str | None] = mapped_column(String(32), index=True)
    law_firm: Mapped[str | None] = mapped_column(String(512))
    # The PERSON the records came from. `law_firm` is the company, and the delivered sentence
    # wants both - "from <person>, of <firm>". One free-text box held both until now, so an
    # existing value stays in `law_firm` and this is simply empty, which renders as it always did.
    attorney_name: Mapped[str | None] = mapped_column(String(255))
    # Which evaluator the report is for. Drives the Word font; see reporting.DOCTOR_FONTS.
    doctor: Mapped[str | None] = mapped_column(String(255))
    # The covering letter that came with the records: reporting.LETTER_TYPES.
    letter_type: Mapped[str | None] = mapped_column(String(32))
    letter_date: Mapped[str | None] = mapped_column(String(32))
    # Pages RECEIVED, which is not `page_count`. The reviewers attach their own pages to the
    # PDF before it reaches us, so the file is reliably 2-3 pages longer than what arrived -
    # measured against four human deliverables: 311/309, 293/290, 244/241, 229/226. Their own
    # cover sheet carries the real figure and this is where it goes. NULL means nobody has
    # said: every consumer then takes the office count the uploader typed
    # (`letter_pages_received`), else falls back to `page_count` exactly as before.
    pages_received: Mapped[int | None] = mapped_column(Integer)
    # The reviewer chose "One entry per date" for this record (a Kaiser or hospital record,
    # services/date_entries.py): its neighbouring same-date rows were merged, and the letter folds
    # every same-date entry but a diagnostic study's, an operative report's and a lab's into one. A
    # property of the record, not of one row set, so a re-identify keeps it; the reviewer turns it
    # off on the workbench.
    one_entry_per_date: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    # When the reviewer marked the record Completed on the records list, or NULL for not marked. A
    # reviewer asked for it (2026-11-05) to see which records are fully reviewed and downloaded
    # without searching the log for the patient. The reviewer's own mark; nothing sets it for them.
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    # When the review was last downloaded - the Word letter, the linked PDF or the ZIP, the three
    # exports that carry the summaries - or NULL for never. Set by those routes, so the records list
    # can say it without reading the audit log; the migration filled it from the log's past exports.
    downloaded_at: Mapped[datetime | None] = mapped_column(DateTime)
    # When the record went into the TEAM QUEUE, or NULL. The office's answer (2026-11-25): a record
    # put together from received files belongs to nobody until someone starts working on it; every
    # reviewer sees it in the queue (GET /api/documents/queue) and may open it, and the reviewer who
    # starts Identify takes it (`user_id` becomes theirs, this goes back to NULL). While it waits,
    # `user_id` is the uploader's: only they may delete it, and it is not in their own list.
    team_queue_since: Mapped[datetime | None] = mapped_column(DateTime)
    # A record put together from the files it arrived in (POST /api/documents/combine,
    # services/received_files.py): the day the records were received, as the uploader typed it, and
    # each file's kind and pages in the joined PDF ({"kind", "start", "end"}, in order - never the
    # files' names, which carry the patient's name). Both NULL for a record uploaded as one PDF.
    received_on: Mapped[date | None] = mapped_column(Date)
    received_parts: Mapped[Any | None] = mapped_column(JSON)
    # Typed by the same uploader: the date of the evaluation appointment the records are for, and
    # who sent them (received_files.PARTIES: defense, applicant, insurance, copy_service). Neither
    # is reliably on the letter. Both NULL for a record uploaded as one PDF, and the appointment
    # date NULL for a supplemental report, which has none.
    appointment_date: Mapped[date | None] = mapped_column(Date)
    records_from: Mapped[str | None] = mapped_column(String(32))
    # The rest of the office's billing sheet (services/billing_sheet.py), typed at upload and
    # editable on the sheet: the type of visit (billing_sheet.VISIT_TYPES; SUPP and LATE have
    # no appointment - VISITS_WITHOUT_APPOINTMENT), whether an interpreter is needed, the claim
    # numbers as typed, the previous office visit, where the evaluation takes place (`location`,
    # as typed), the page count the sender's declaration states and why the office's count
    # differs. `office_count` and `depo_pages` are typed over the counts worked out from the
    # record; NULL uses the worked-out count. `depo_pages` may hold several counts - one per
    # deposition - stored as the sheet prints them, "120, 85" (the office's answer, 2026-11-25;
    # column `depo_page_counts`). All NULL for a record uploaded as one PDF. The claim numbers and
    # the reason are patient data: never log them. `review_source` (E-DATA, IN-HOUSE or LEONARDO)
    # was asked until 2026-11-20 and is no longer written or read: every record is reviewed in
    # house, and the sheet always says IN-HOUSE. Kept for the records that hold it. So is
    # `depo_pages_number` (column `depo_pages`), the single count typed before 2026-11-25; the
    # migration copied it into `depo_page_counts`.
    visit_type: Mapped[str | None] = mapped_column(String(8))
    review_source: Mapped[str | None] = mapped_column(String(16))
    interpreter: Mapped[bool | None] = mapped_column(Boolean)
    claim_numbers: Mapped[str | None] = mapped_column(String(255))
    location: Mapped[str | None] = mapped_column(String(255))
    # How long an outside vendor's sub rosa recordings were, as typed ("1:30", "2, 45"): asked only
    # for a record an outside vendor reviews (Levon, 2026-12-11) and printed in the sheet's
    # Sub-rosa box, which says "None" otherwise. NULL: none typed.
    sub_rosa: Mapped[str | None] = mapped_column(String(255))
    previous_visit: Mapped[date | None] = mapped_column(Date)
    declared_pages: Mapped[int | None] = mapped_column(Integer)
    discrepancy_reason: Mapped[str | None] = mapped_column(String(255))
    office_count: Mapped[int | None] = mapped_column(Integer)
    depo_pages: Mapped[str | None] = mapped_column("depo_page_counts", String(255))
    depo_pages_number: Mapped[int | None] = mapped_column("depo_pages", Integer)

    jobs: Mapped[list["Job"]] = relationship(
        "Job", backref="document", cascade=_CASCADE_DELETE_ORPHAN, order_by="Job.id"
    )
    review_rows: Mapped[list["ReviewRow"]] = relationship(
        "ReviewRow", backref="document", cascade=_CASCADE_DELETE_ORPHAN, order_by="ReviewRow.idx"
    )
    summaries: Mapped[list["Summary"]] = relationship(
        "Summary", backref="document", cascade=_CASCADE_DELETE_ORPHAN, order_by="Summary.idx"
    )
    # WITHOUT THIS, A DOCUMENT THAT HAS BEEN OCR'd CANNOT BE DELETED AT ALL.
    #
    # `page_texts` is the fourth table with a foreign key to `documents`, added by #77 on
    # 2026-08-07, and it was the only one with no relationship here. The database rule on all
    # four is NO ACTION, so the cascade is entirely ORM-side: `delete_document` removed the
    # jobs, rows and summaries, then Postgres refused the parent row because the page text
    # still referenced it, and the reviewer got a 500.
    #
    # It bit every real record and nothing else. A page row is written the first time a page is
    # OCR'd, so a freshly uploaded document deletes cleanly and one that has been through
    # identification never does - which is why `test_upload_list_get_status_delete` passes: it
    # uploads and deletes without OCR in between. Measured on the box: the last successful
    # delete was 2026-07-30, eight days before #77, and 90 of the ~94 documents there carry
    # page text.
    #
    # ORM cascade rather than ON DELETE CASCADE, matching the three above: it needs no migration
    # against a live PHI database, and the volume is small enough that loading the rows to
    # delete them is not worth a second mechanism - the widest document on the box holds 668
    # page rows, and the whole table is 37 MB across 90 documents.
    page_texts: Mapped[list["PageText"]] = relationship(
        "PageText", backref="document", cascade=_CASCADE_DELETE_ORPHAN
    )
    # The reviewer rows a re-segment replaced (see ReplacedReviewRow). Cascaded for the same reason
    # as page_texts: the foreign key is NO ACTION, so without this the document becomes undeletable
    # the first time it is re-segmented.
    replaced_review_rows: Mapped[list["ReplacedReviewRow"]] = relationship(
        "ReplacedReviewRow", backref="document", cascade=_CASCADE_DELETE_ORPHAN
    )

    @property
    def active_job(self):
        """The in-flight job, if any - at most one by the job-service invariant. `paused` counts
        as in-flight (a summarize run awaiting its delayed resume): it blocks a second job and
        keeps the UI on the progress view."""
        return next(
            (job for job in self.jobs if job.state in ("queued", "running", "paused")), None
        )

    def due_on(self) -> date | None:
        """When the record's report is due: the appointment date, or - for a visit with no
        appointment (a supplemental report, late meds) - REPORT_DAYS_AFTER_RECEIVED days after the
        records were received. None when the dates it needs were never typed (every record
        uploaded as one PDF). My documents lists records by it, closest first."""
        if self.visit_type in VISITS_WITHOUT_APPOINTMENT:
            if self.received_on is None:
                return None
            return self.received_on + timedelta(days=REPORT_DAYS_AFTER_RECEIVED)
        return self.appointment_date

    def office_pages(self) -> int | None:
        """The office count somebody typed - at upload, in Edit upload or on the billing sheet -
        or None (none typed, or a count of 0).

        Never the count the billing sheet works out from the files. Measured on the live records
        (2026-12-03): where the office count was typed, the Pages received the reviewer typed was
        the same number on 36 of 36 records; the worked-out count matched it on 4 of 18 and was
        1-2 pages high on most - the office's internal email is usually inside the one PDF
        uploaded as records, so nothing leaves it out."""
        return self.office_count or None

    def letter_pages_received(self) -> int | None:
        """The pages received that the header shows and the letter counts: what the reviewer
        typed in Pages received, else the typed office count (`office_pages`), else None - and the
        letter then counts the file's own pages, as before either existed.

        A reviewer asked for it (2026-12-02): the uploader already counted the pages, and the
        reviewer typed the same number again. Both leave out the pages the office adds to the
        records - the reason `pages_received` exists - so they are one count."""
        return self.pages_received or self.office_pages()

    def listing(self):
        """Landing-page shape; original_filename is shown to its owner only."""
        job = self.active_job
        first = self.patient_first_name or ""
        last = self.patient_last_name or ""
        return {
            "id": self.id,
            "original_filename": self.original_filename,
            "page_count": self.page_count,
            "status": self.status,
            "created_at": _utc_iso(self.created_at),
            "updated_at": _utc_iso(self.updated_at),
            "active_job": job.progress() if job else None,
            "patient_first_name": first,
            "patient_last_name": last,
            "patient_name": (first + " " + last).strip(),
            "patient_dob": self.patient_dob or "",
            "patient_id": self.patient_id or "",
            "law_firm": self.law_firm or "",
            "attorney_name": self.attorney_name or "",
            "doctor": self.doctor or "",
            "letter_type": self.letter_type or "",
            "letter_date": self.letter_date or "",
            # Empty string rather than 0 for an unset count: the field is a text input and 0
            # would read as a real answer of zero pages. Not typed, it is the office count the
            # uploader typed (`letter_pages_received`).
            "pages_received": self.letter_pages_received() or "",
            "one_entry_per_date": bool(self.one_entry_per_date),
            "completed_at": _utc_iso(self.completed_at),
            "downloaded_at": _utc_iso(self.downloaded_at),
            "received_on": _iso_day(self.received_on),
            "received_parts": self.received_parts or [],
            "appointment_date": _iso_day(self.appointment_date),
            "records_from": self.records_from or "",
            "visit_type": self.visit_type or "",
            "due_on": _iso_day(self.due_on()),
            "in_team_queue": self.team_queue_since is not None,
            # An outside vendor reviews it: it stays with its uploader (2026-12-10).
            "outside_vendor": self.review_source == OUTSIDE_VENDOR,
        }


class Job(Base):
    __tablename__ = "jobs"

    # One active (queued/running) job per document, enforced at the DB level so the invariant
    # holds across RQ worker processes (the old in-process lock cannot). A racing second enqueue
    # violates this -> IntegrityError -> the 409 (see app/services/jobs.py).
    __table_args__ = (
        Index(
            "uq_one_active_job_per_document",
            "document_id",
            unique=True,
            postgresql_where=text("state IN ('queued', 'running', 'paused')"),
            sqlite_where=text("state IN ('queued', 'running', 'paused')"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey(_FK_DOCUMENTS_ID), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="starting")
    current: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)
    # `model` is the BODY model for a summarize job (and the only model for every other kind).
    # `title_model` / `audit_model` are the other two summarize calls, resolved ONCE here at job
    # creation via Settings.model_for, so a job resumed after a config change cannot switch models
    # mid-document. NULL on jobs created before 2026-08-06 and on non-summarize kinds, so read them
    # as `job.title_model or job.model` - which is exactly what those older jobs actually used. No
    # backfill: an invented value would later be indistinguishable from a recorded one.
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    title_model: Mapped[str | None] = mapped_column(String(64))
    audit_model: Mapped[str | None] = mapped_column(String(64))
    # WHICH BACKEND answered, beside which model did. A model name stopped being sufficient once a
    # second backend could serve one: the served name is the same for every pod we stand up, so it
    # says nothing about where the record actually went.
    #
    # ONE column, deliberately, where the models above are three. Body, title and audit all resolve
    # from the same `summarize` stage, so a backend triple would hold one value three times - and a
    # per-call backend is recoverable from this plus the model columns, which already say whether
    # each call ran. NULL means the row predates the column, which is a different fact from "Gemini".
    backend: Mapped[str | None] = mapped_column(String(16))
    # `prompt_version` is a HAND-MAINTAINED constant and went unbumped through a dozen prompt PRs.
    # `prompt_fingerprint` hashes the prompt text AS RESOLVED (DB-first, code fallback), so it moves
    # on its own. Prefer the fingerprint; prompt_version stays readable for historical rows.
    prompt_version: Mapped[str] = mapped_column(String(16), nullable=False)
    prompt_fingerprint: Mapped[str | None] = mapped_column(String(16))
    # The commit the image was built from. Completes the provenance pair: `prompt_fingerprint` says
    # WHICH PROMPT ran, `build_sha` says WHICH CODE ran - and the code half matters because the
    # prompt a row was generated from is assembled by templates the fingerprint does not hash, plus
    # per-row blocks appended after it is computed. "unknown" when the image was built without the
    # GIT_SHA arg; NULL on every job created before 2026-08-11, which is not backfilled because an
    # inferred value would later be indistinguishable from a recorded one.
    build_sha: Mapped[str | None] = mapped_column(String(40))
    catalog_revision: Mapped[int | None] = mapped_column(Integer)
    # The user who started the job, where the route knew it. Not the owner: an admin can start a job
    # on another reviewer's record, and the worker's own audit rows (a re-segment that replaces rows)
    # must name who asked. NULL on jobs created before the column existed and on jobs the system
    # starts itself (the classify job a combined upload queues) - read NULL as "the owner", which is
    # what those jobs always were. A plain integer, not a foreign key: it is provenance, and a user
    # row that is ever removed must not take job history with it.
    requested_by: Mapped[int | None] = mapped_column(Integer)
    # Resumable summarize (item 7): the CURRENT RQ job id (differs from the db id after a delayed
    # requeue, so orphan recovery correlates by this); the pause/resume cycle count (observability
    # only - transient 429s retry forever); and, when a run ends `needs_attention`, the reason +
    # the sub-documents that could not be summarized (non-PHI: idx + page range + a friendly reason).
    rq_job_id: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0", default=0)
    attention: Mapped[Any | None] = mapped_column(JSON)
    # The reviewer pressed Stop. The worker also learns this from a Redis key, because the retry
    # backoff has no session - but this column is the durable record: it survives a Redis flush and
    # distinguishes a job that was ASKED to stop from one that died and was reaped.
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    segment_rows: Mapped[list["SegmentRow"]] = relationship(
        "SegmentRow", backref="job", cascade=_CASCADE_DELETE_ORPHAN, order_by="SegmentRow.idx"
    )

    def progress(self):
        return {
            # The id is here so the UI can address this job - the cancel endpoint is scoped by job id
            # rather than by document, so that pressing Stop cannot kill a DIFFERENT job that started
            # in the moment between the render and the click. Not PHI: a surrogate integer key.
            "id": self.id,
            "kind": self.kind,
            "state": self.state,
            "stage": self.stage,
            "current": self.current,
            "total": self.total,
            "error": self.error,
            # The per-row failure detail (idx, page range, reason) a needs_attention run recorded,
            # so the UI can list + highlight exactly which sub-documents to fix/exclude. Null when
            # the run had no permanent per-row failures.
            "attention": self.attention,
        }


class SegmentRow(Base):
    __tablename__ = "segment_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), nullable=False, index=True)
    idx: Mapped[int] = mapped_column(Integer, nullable=False)
    start: Mapped[int] = mapped_column(Integer, nullable=False)
    end: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(8), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="-")
    date: Mapped[str] = mapped_column(String(16), nullable=False, default="-")
    # multi-DOI: "MM/DD/YYYY, MM/DD/YYYY"
    injury_date: Mapped[str] = mapped_column(Text, nullable=False, default="-")
    flag: Mapped[str] = mapped_column(String(4), nullable=False, default="-")
    suggest_merge: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Which cascade path decided this row's category (classification.Classification.method):
    # rules | empty | no-signal | embedding-only | llm-only | llm+embedding | llm-disagree,
    # plus "timeout" for a row the categorization pool never finished. NULL means the row
    # predates this column or the editor created it - never "we checked and could not tell",
    # which is what `no-signal` means. The review filter treats NULL as "show", so a row that
    # was never backfilled behaves exactly as it did before.
    method: Mapped[str | None] = mapped_column(String(32))

    def as_row(self):
        row = {field: getattr(self, field) for field in ROW_FIELDS}
        row["suggest_merge"] = self.suggest_merge
        return row


class ReviewRow(Base):
    __tablename__ = "review_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey(_FK_DOCUMENTS_ID), nullable=False, index=True
    )
    idx: Mapped[int] = mapped_column(Integer, nullable=False)
    start: Mapped[int] = mapped_column(Integer, nullable=False)
    end: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(8), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="-")
    date: Mapped[str] = mapped_column(String(16), nullable=False, default="-")
    # multi-DOI: "MM/DD/YYYY, MM/DD/YYYY"
    injury_date: Mapped[str] = mapped_column(Text, nullable=False, default="-")
    flag: Mapped[str] = mapped_column(String(4), nullable=False, default="-")
    suggest_merge: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    include: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Which cascade path decided this row's category (classification.Classification.method):
    # rules | empty | no-signal | embedding-only | llm-only | llm+embedding | llm-disagree,
    # plus "timeout" for a row the categorization pool never finished. NULL means the row
    # predates this column or the editor created it - never "we checked and could not tell",
    # which is what `no-signal` means. The review filter treats NULL as "show", so a row that
    # was never backfilled behaves exactly as it did before.
    method: Mapped[str | None] = mapped_column(String(32))
    # Duplicate clustering (pre-summarize): the dedup job stores each row's full OCR text once
    # (reused by the Duplicates view + the AI-confirm call), and groups confirmed re-scans of the
    # same document under a per-document `dupe_group` int (null = singleton). The reviewer marks one
    # copy `dupe_primary` and dismisses false clusters (`dupe_dismissed`).
    source_text: Mapped[str | None] = mapped_column(Text)
    dupe_group: Mapped[int | None] = mapped_column(Integer, index=True)
    dupe_primary: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    dupe_dismissed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # The cluster's lowest pairwise character similarity (0-1), stored on every member: ~1.0 means
    # re-scans of ONE document, a low value means a recurring form series that merely shares a
    # template (measured on real records: 1.000 vs 0.219). Null for a singleton row, or for a row
    # grouped before this column existed.
    dupe_similarity: Mapped[float | None] = mapped_column(Float)

    def as_row(self):
        row = {field: getattr(self, field) for field in ROW_FIELDS}
        row["suggest_merge"] = self.suggest_merge
        row["include"] = self.include
        row["dupe_group"] = self.dupe_group
        row["dupe_primary"] = self.dupe_primary
        row["dupe_dismissed"] = self.dupe_dismissed
        # The duplicate check's OCR of exactly these pages, so summarize_row can reuse it instead of
        # extracting the same text again. _store_rows only carries it across for an unchanged
        # (start, end), so it can never describe a different page range than this row's.
        row["source_text"] = self.source_text
        return row


class Summary(Base):
    __tablename__ = "summaries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey(_FK_DOCUMENTS_ID), nullable=False, index=True
    )
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), nullable=False)
    idx: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    date: Mapped[str] = mapped_column(String(16), nullable=False, default="-")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    source_text: Mapped[str | None] = mapped_column(Text)
    edited_title: Mapped[str | None] = mapped_column(String(512))
    edited_date: Mapped[str | None] = mapped_column(String(16))
    edited_text: Mapped[str | None] = mapped_column(Text)
    # Faithfulness verify pass: `verified` = the pass ran; `verified_text` / `verified_title` = the
    # AI-corrected body and header (each set only when the pass found something to fix);
    # `verify_issues` = the list of {type, detail} it fixed. The raw `text` and `title` stay
    # immutable (training data); display precedence is edited > verified > raw for BOTH.
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verified_text: Mapped[str | None] = mapped_column(Text)
    verified_title: Mapped[str | None] = mapped_column(String(512))
    verify_issues: Mapped[Any | None] = mapped_column(JSON)
    excluded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    manual_check: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    row_start: Mapped[int] = mapped_column(Integer, nullable=False)
    row_end: Mapped[int] = mapped_column(Integer, nullable=False)
    row_category: Mapped[str] = mapped_column(String(8), nullable=False)
    # PROVENANCE, per summary row. Job-level provenance is not enough once the three summarize calls
    # run on different models: one column cannot describe three, and a job spans many categories so
    # one prompt hash cannot describe every row either.
    #
    # `model` / `title_model` wrote this row's body and title. `audit_model` and `audit_fingerprint`
    # are ALSO NULL when the verify pass simply did not run, which is a different fact from "not
    # recorded" - check `verified` to tell them apart.
    #
    # CUTOFF: rows written before 2026-08-06 have NULL here and are unattributable. Date them against
    # deploy history and know that is what you are doing. Deliberately not backfilled - inferring
    # from timestamps would later be indistinguishable from recorded data.
    model: Mapped[str | None] = mapped_column(String(64))
    title_model: Mapped[str | None] = mapped_column(String(64))
    audit_model: Mapped[str | None] = mapped_column(String(64))
    # Which backend answered this row. Per ROW as well as per job, because a job records what it
    # STARTED with and this records what actually answered. One column rather than three: the calls
    # above can differ in MODEL but all resolve their backend from the same `summarize` stage.
    # NULL means the row predates the column, never "Gemini".
    backend: Mapped[str | None] = mapped_column(String(16))
    prompt_fingerprint: Mapped[str | None] = mapped_column(String(16))
    audit_fingerprint: Mapped[str | None] = mapped_column(String(16))
    # At least one of this row's pages could not be READ - extraction FAILED, as distinct from a page
    # that read cleanly and holds no words (see page_texts.extract_ok for why that difference is kept
    # alive). The body then carries a deterministic notice naming those pages, so an unreadable page
    # is STATED in the deliverable instead of silently vanishing from it.
    #
    # Read alongside `model`, which separates the two cases this one flag covers:
    #   unreadable + model IS NULL     -> nothing could be summarized; the body IS the notice.
    #   unreadable + model IS NOT NULL -> summarized off the readable pages, with a notice appended.
    # A flag rather than a `model` sentinel: NULL there already means "unattributable, written before
    # 2026-08-06", so it cannot also mean "no model wrote this", and `model` is what the pro-vs-flash
    # quality work groups by.
    unreadable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # An excluded "review of medical records" block sits immediately after this row, and this row is
    # the evaluation it belongs to - so the body carries a deterministic sentence naming those pages.
    # The senior reviewer asked for the exclusion to STAY and for a tag to say it happened, rather
    # than for the review to be summarized (2026-08-26).
    #
    # Only ever set on a row that was really summarized, so unlike `unreadable` this never pairs with
    # `model IS NULL`; a tagged row with no model would mean the tag reached a notice-only row, which
    # is a defect rather than a state worth reading.
    embedded_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Which visit of its row this summary is. A page can hold several separate visits, each with its
    # own date and the same heading - a sheet of daily therapy notes - and the reviewers asked for
    # each to be its own entry in the report (2026-10-15). The row stays one row; summarization
    # writes one summary per visit for it, numbered from 0 in date order. 0 for every row that
    # holds a single visit, which is nearly all of them.
    #
    # Part of the summary's identity, beside its row's `(row_start, row_end, row_category)`: the
    # summarize worker reconciles by that pair and would otherwise delete a second visit as a
    # duplicate of the first on every resume.
    part: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # When this row was last written. Reviewer edits land in edited_* in place, so unlike a ReviewRow
    # (which _store_rows deletes and recreates wholesale, making a timestamp meaningless there) a
    # Summary survives its own edits and can carry one.
    #
    # It is a SECONDARY instrument: the verify pass also writes this row, so a fresh timestamp does
    # not by itself mean a human touched it. The audit_log `summary.edit` event is what identifies
    # reviewer work; this column is what makes "when was this row last written at all" answerable
    # without scanning the trail.
    #
    # NULL on every row written before 2026-08-26, and deliberately NOT backfilled - an inferred
    # timestamp would later be indistinguishable from a recorded one, which is the same reason
    # `model`, `title_model` and `build_sha` were left alone above.
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)
    # This entry was already reviewed: every readable page of its row was, in an earlier-finished
    # record of the same patient, inside an entry summarized there (services/previous_reviews.py).
    # The value is that earlier record's upload time; NULL means not reviewed before, or not checked
    # (a record summarized before 2026-11-12). Set when a summarize run ends and when the patient ID
    # changes; the Word letter and the linked PDF highlight the entry so an editor may skip it.
    reviewed_before: Mapped[datetime | None] = mapped_column(DateTime)
    # What the pages behind this entry say about it (services/summary_checks.py): a list of
    # "hard_to_read" (at least half its pages did not read as text) and "pages_missing" (its own
    # page numbering skips or stops short, the missing pages nowhere in the record) and
    # "like_flagged" (no manual check, its author's summaries in its category mostly have one).
    # Empty: none.
    # NULL: not checked (a record summarized before 2026-12-09). Set when a summarize run ends;
    # the Summaries tab's "Needs a look" flag names them beside the manual check.
    page_checks: Mapped[Any | None] = mapped_column(JSON)

    def effective_title(self):
        # Same precedence as effective_text: reviewer edit, then the AI-verified correction, then
        # the raw model output. A verified title is applied without the reviewer having to accept
        # it, because leaving a title the pass KNOWS is wrong on screen is the worse default.
        if self.edited_title is not None:
            return self.edited_title
        if self.verified_title is not None:
            return self.verified_title
        return self.title

    def effective_date(self):
        return self.edited_date if self.edited_date is not None else self.date

    def effective_text(self):
        # Reviewer edits win, then the AI-verified correction, then the raw model output.
        if self.edited_text is not None:
            return self.edited_text
        if self.verified_text is not None:
            return self.verified_text
        return self.text

    def listing(self):
        return {
            "idx": self.idx,
            "summaryTitle": self.effective_title(),
            "summaryDate": self.effective_date(),
            "summaryText": self.effective_text(),
            "manualCheck": self.manual_check,
            # Why: `manual_check_reason` above.
            "manualCheckReason": manual_check_reason(
                self.manual_check, self.title, self.row_category, self.effective_title()
            ),
            "excluded": self.excluded,
            "edited": any(
                value is not None
                for value in (self.edited_title, self.edited_date, self.edited_text)
            ),
            "verified": self.verified,
            "verifyIssues": self.verify_issues or [],
            # The reviewer-facing flag, and it means what the card says: the body below IS the
            # audit's rewrite.
            #
            # WAS `verified and verify_issues`, which asks a different question and answered it
            # wrongly. `verified_text` is left None when a rewrite is REJECTED - both
            # `_drops_required_headings` and `_drops_deposition_structure` keep the raw body and
            # store the issues anyway - so those cards read "AI verify pass corrected this summary"
            # over text the audit had not touched, which is the opposite of what happened.
            #
            # IT IS A DIFFERENT DEFECT SINCE THE PIPELINE LEFT GEMINI, which is why it is worth
            # fixing now rather than whenever. Split by the model that AUDITED, on the box
            # 2026-09-18:
            #
            #     gemini-2.5-flash        1,394 flagged      2 rewrites discarded    0.1%
            #     Qwen/Qwen3.6-35B-A3B      120 flagged     79 rewrites discarded   65.8%
            #
            # On Gemini this was a rounding error. On the self-hosted model it is the common case,
            # two flagged summaries in three, because the rewrite comes back without the required
            # structure and the guards refuse it. So the card is wrong more often than it is right,
            # on exactly the runs a reviewer is being asked to judge.
            #
            # The TITLE is corrected independently and can be applied while the body rewrite is
            # thrown away, 23 of the 79. This flag tracks the BODY: it is what the reviewer is
            # reading when they decide whether to check it, and a corrected title is already
            # visible in the title.
            "verifyChanged": bool(self.verified and self.verified_text is not None),
            # The case that flag used to swallow, and the one a reviewer has to act on: the audit
            # found something, its rewrite was discarded, and the body below is the model's
            # original. "Check this yourself", not "this was checked".
            #
            # Rare POOLED over all history - 81 of 2,983 audited - which is why it earns a chip
            # where the 61%-prevalent issue list does not. But it is 65.8% of flagged summaries on
            # the backend the pipeline runs on today, so read the pooled figure as history rather
            # than as a rate, and expect this chip to be common rather than rare.
            "verifyKeptRaw": bool(
                self.verified and self.verify_issues and self.verified_text is None
            ),
            # The other reviewer-facing flag, and the one `verified` alone cannot express on the
            # wire: the audit was ASKED FOR and did not complete. `audit_model` records the request
            # (it is set from the `verify` setting) and `verified` records the outcome, so a client
            # holding only `verified` cannot tell an audit that failed from an audit nobody ran -
            # and renders both exactly like an audit that passed.
            #
            # Measured on the box 2026-09-10 over the 1,155 summaries that requested one: 36 failed
            # and ALL 36 were delivered (`excluded` false). The rate tracks summary LENGTH, which is
            # the shape the benchmark found independently - 0.4% at 500-1000 characters against
            # 69.2% (18 of 26) above 4,000, because the audit's reply must carry a corrected copy of
            # the whole summary while its budget stays flat. So it fails hardest on the longest
            # documents: depositions (23.1%) and 14 of the 16 category-1 rows over 4,000 characters.
            "verifyFailed": bool(self.audit_model and not self.verified),
            # The model's own body, sent only when the audit REWROTE it (`verifyChanged`), so the
            # Summaries tab can open the editor with it ("Use original"). The senior reviewer
            # retyped a Request for Authorization the audit had cut from 200 characters to 32
            # (2026-11-16): the OCR text had lost the form's table cells, so the text-only audit
            # took what the draft read from the page for an invention. The raw `text` was stored
            # all along; nothing showed it.
            "originalText": self.text if self.verified and self.verified_text is not None else None,
            # The upload time of the patient's earlier record that already covered this entry's
            # pages (UTC ISO), or null - see `reviewed_before`.
            "reviewedBefore": _utc_iso(self.reviewed_before),
            # What the pages behind it say (`page_checks`); empty when nothing, or not checked.
            "pageChecks": list(self.page_checks or []),
            "row": {"start": self.row_start, "end": self.row_end, "category": self.row_category},
        }


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[str] = mapped_column(String(8), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    examples: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    auto_assign: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Whether documents in this category are checked for summarization BY DEFAULT. Only General
    # (100) seeds to False; Depositions (9) did too until migration a9c4e13f70b2 turned it on.
    # Distinct from auto_assign, which gates whether the classifier may assign the category at all.
    summarize_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    def listing(self):
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "examples": list(self.examples or []),
            "active": self.active,
            "auto_assign": self.auto_assign,
            "summarize_default": self.summarize_default,
        }


class Prompt(Base):
    __tablename__ = "prompts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    category_id: Mapped[str | None] = mapped_column(String(8))
    text: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (UniqueConstraint("role", "category_id", name="uq_prompt_role_category"),)


class CatalogMeta(Base):
    __tablename__ = "catalog_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey(_FK_USER_ID), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    document_id: Mapped[str | None] = mapped_column(String(36))
    # What CHANGED, when the action alone does not say it - e.g. a category edit needs the id it came
    # from as well as the one it went to. Free text rather than JSON: nothing queries this yet, and a
    # human reading a row is the only consumer a write-only trail can have.
    detail: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)


class ReplacedReviewRow(Base):
    """A reviewer's row as it stood the moment a re-segment replaced it - kept, not destroyed.

    `segment_document` deletes the document's `review_rows` and writes the new model output in their
    place. Before this table that was the end of them: #217 recorded HOW MANY corrections a
    re-segment destroyed, but the corrections themselves were gone. They are the only segmentation
    and categorization ground truth this project has, and the training data for the self-hosted
    model, so a re-run started by mistake (or on purpose, to compare models) must not cost them.

    One row per replaced `ReviewRow`, grouped by `job_id` - the segment job that did the replacing,
    so each generation of reviewer work is recoverable on its own. `job_id` is a plain integer rather
    than a foreign key, like the rest of a job's provenance: the record of what was replaced must
    outlive the job row. Copies the fields a reviewer decides (span, category, title, dates, flag,
    `include`) plus `method`; the dedup and `source_text` columns are derived and re-derivable, and
    leaving `source_text` out keeps a second copy of the OCR text off the table.
    """

    __tablename__ = "replaced_review_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey(_FK_DOCUMENTS_ID), nullable=False, index=True
    )
    job_id: Mapped[int] = mapped_column(Integer, nullable=False)
    replaced_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
    idx: Mapped[int] = mapped_column(Integer, nullable=False)
    start: Mapped[int] = mapped_column(Integer, nullable=False)
    end: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(8), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="-")
    date: Mapped[str] = mapped_column(String(16), nullable=False, default="-")
    injury_date: Mapped[str] = mapped_column(Text, nullable=False, default="-")
    flag: Mapped[str] = mapped_column(String(4), nullable=False, default="-")
    include: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    method: Mapped[str | None] = mapped_column(String(32))


class PageText(Base):
    """OCR text for ONE page of a document, extracted once and reused by every stage.

    Keyed by (document_id, page) rather than by row, deliberately. `review_rows.source_text` is keyed
    to a ROW, and rows change identity whenever a reviewer merges or splits - so row-keyed text cannot
    be reused across stages, and a re-segment throws it away. A page number never changes, so this
    survives every reviewer edit and every re-run.

    Before this existed the same page was OCR'd up to four times per document: once per row during
    segmentation's classification escalation, again per row during classify, again across every row in
    dedup, and again in summarize whenever the row's stored text was missing.

    `ocr_engine` is recorded because it is a measured variable, not a constant: published work on this
    task found switching from Tesseract to a commercial engine cut blank pages from 2.27% to 0.38%.
    Storing which engine produced each page is what makes an A/B on that possible without re-running
    everything blind.
    """

    __tablename__ = "page_texts"
    __table_args__ = (UniqueConstraint("document_id", "page", name="uq_page_texts_document_page"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(36), ForeignKey(_FK_DOCUMENTS_ID), nullable=False, index=True
    )
    page: Mapped[int] = mapped_column(Integer, nullable=False)
    # PHI-bearing, exactly like review_rows.source_text: never log, never leave the box.
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ocr_engine: Mapped[str] = mapped_column(String(32), nullable=False, default="tesseract")
    # Whether extraction SUCCEEDED, as distinct from succeeding and finding nothing. Empty text has
    # two very different causes: a page that errored (often transient, worth retrying) and a page that
    # is genuinely blank - a film, a photo, a separator sheet - which will never yield words. The
    # duplicate check already reports that difference to the reviewer, and blank-page RATE is the
    # headline metric for comparing OCR engines, so collapsing both into "" would lose both.
    extract_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow)
