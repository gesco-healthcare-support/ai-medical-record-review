# Data model reference

Every table the application stores in Postgres, with every column, its type, what NULL means, its
defaults, and the indexes, constraints and relationships around it.

Source of truth: `backend/app/models.py` (the ORM classes), `backend/alembic/versions/` (the
schema the database actually has; see [Migrations reference](migrations.md)) and
`backend/app/db.py` (`Base`, engines, sessions).

## Conventions used on this page

| Term | Meaning |
| --- | --- |
| Type | The SQLAlchemy type the column is declared with. `String(n)` is `VARCHAR(n)`. `DateTime` is `TIMESTAMP WITHOUT TIME ZONE` everywhere except `access_token.created_at`. `JSON` is Postgres `json`, not `jsonb`. |
| Null | `no` = `NOT NULL`. `yes` = nullable; the Meaning column says what NULL stands for. |
| ORM default | A Python-side default (`default=` / `onupdate=` in `models.py`). SQLAlchemy applies it on an ORM or Core insert that omits the column. Raw SQL does NOT get it and must supply the value. |
| Server default | A default stored in the database schema itself (set by a migration). Applies to every insert, raw SQL included. |
| `_utcnow` | `backend/app/models.py` `_utcnow()`: the current time in UTC. Values are stored as UTC wall-clock time with no offset; `_utc_iso()` adds the `+00:00` offset when a timestamp is serialized to the browser. |
| Added by | The Alembic revision that created the column. `73abdcd5ef01` is the baseline. |
| Provenance NULL | On columns that record which model, backend, prompt or build produced a row, NULL means "not recorded" (the row predates the column, or the call did not run). It never means a default value such as "Gemini". None of these columns has a server default or a backfill. |

Integer `id` primary keys are auto-incrementing (Postgres serial sequences).

## Entity-relationship diagram

Key columns only; every column is listed in the per-table sections below. Solid lines are database
foreign keys. Dotted lines are logical references: a value that names a row in another table with
no foreign key behind it.

```mermaid
erDiagram
    user |o--o{ roles_users : "user_id"
    role |o--o{ roles_users : "role_id"
    user ||--o{ access_token : "user_id (ON DELETE CASCADE)"
    user ||--o{ documents : "user_id"
    user ||--o{ audit_log : "user_id"
    documents ||--o{ jobs : "document_id"
    documents ||--o{ review_rows : "document_id"
    documents ||--o{ summaries : "document_id"
    documents ||--o{ page_texts : "document_id"
    documents ||--o{ replaced_review_rows : "document_id"
    jobs ||--o{ segment_rows : "job_id"
    jobs ||--o{ summaries : "job_id"
    documents ||..o{ audit_log : "document_id (no FK)"
    categories ||..o{ segment_rows : "category (no FK)"
    categories ||..o{ review_rows : "category (no FK)"
    categories ||..o{ summaries : "row_category (no FK)"
    categories ||..o{ prompts : "category_id (no FK)"

    user {
        int id PK
        string email UK
        bool is_admin
    }
    role {
        int id PK
        string name UK
    }
    roles_users {
        int user_id FK
        int role_id FK
    }
    access_token {
        string token PK
        int user_id FK
        datetime created_at
    }
    documents {
        string id PK
        int user_id FK
        string sha256
        string status
    }
    jobs {
        int id PK
        string document_id FK
        string kind
        string state
    }
    segment_rows {
        int id PK
        int job_id FK
        int start
        int end
        string category
    }
    review_rows {
        int id PK
        string document_id FK
        int start
        int end
        string category
    }
    summaries {
        int id PK
        string document_id FK
        int job_id FK
        string row_category
    }
    page_texts {
        int id PK
        string document_id FK
        int page
    }
    replaced_review_rows {
        int id PK
        string document_id FK
        int job_id
    }
    categories {
        string id PK
        string name
    }
    prompts {
        int id PK
        string role
        string category_id
    }
    catalog_meta {
        int id PK
        int revision
    }
    audit_log {
        int id PK
        int user_id FK
        string document_id
        string action
    }
```

## Foreign keys, cascades and logical references

Every database foreign key except `access_token.user_id` was created without an `ondelete` rule,
so Postgres applies the default, `NO ACTION`: a parent row cannot be deleted while a child row
still references it. Every cascade on deleting a document is done by the ORM, which loads and
deletes the children first.

| Child column | References | Database rule | ORM relationship and cascade | Index on the child column |
| --- | --- | --- | --- | --- |
| `documents.user_id` | `user.id` | NO ACTION | none | `ix_documents_user_id` |
| `audit_log.user_id` | `user.id` | NO ACTION | none | `ix_audit_log_user_id` |
| `access_token.user_id` | `user.id` | ON DELETE CASCADE | none | none |
| `roles_users.user_id` | `user.id` | NO ACTION | `User.roles` (many-to-many through `roles_users`) | none |
| `roles_users.role_id` | `role.id` | NO ACTION | `User.roles` | none |
| `jobs.document_id` | `documents.id` | NO ACTION | `Document.jobs`, `all, delete-orphan`, ordered by `Job.id`; backref `Job.document` | `ix_jobs_document_id`; partial unique `uq_one_active_job_per_document` |
| `review_rows.document_id` | `documents.id` | NO ACTION | `Document.review_rows`, `all, delete-orphan`, ordered by `ReviewRow.idx`; backref `ReviewRow.document` | `ix_review_rows_document_id` |
| `summaries.document_id` | `documents.id` | NO ACTION | `Document.summaries`, `all, delete-orphan`, ordered by `Summary.idx`; backref `Summary.document` | `ix_summaries_document_id` |
| `page_texts.document_id` | `documents.id` | NO ACTION | `Document.page_texts`, `all, delete-orphan`; backref `PageText.document` | `ix_page_texts_document_id`; unique `uq_page_texts_document_page` |
| `replaced_review_rows.document_id` | `documents.id` | NO ACTION | `Document.replaced_review_rows`, `all, delete-orphan`; backref `ReplacedReviewRow.document` | `ix_replaced_review_rows_document_id` |
| `segment_rows.job_id` | `jobs.id` | NO ACTION | `Job.segment_rows`, `all, delete-orphan`, ordered by `SegmentRow.idx`; backref `SegmentRow.job` | `ix_segment_rows_job_id` |
| `summaries.job_id` | `jobs.id` | NO ACTION | none | none |

Logical references (no foreign key, no ORM relationship):

| Column | Names a row in | Notes |
| --- | --- | --- |
| `segment_rows.category`, `review_rows.category` | `categories.id` | `String(8)`. Validated against the active catalog when a reviewer saves rows (`backend/app/services/rows.py` `validate_rows()`), not by the database. |
| `summaries.row_category` | `categories.id` | Snapshot of the row's category when the summary was written. |
| `prompts.category_id` | `categories.id` | A prompt row can exist for an id the catalog serves from constants (no `categories` row). |
| `audit_log.document_id` | `documents.id` | Kept after the document is deleted; the trail outlives the record. |

> **Note:** `backend/tests/test_models_methods.py` `test_every_table_that_references_a_document_is_cascaded_by_it()` fails if a mapped table gains a foreign key to `documents.id` without either an ORM `delete-orphan` cascade from `Document` or `ON DELETE CASCADE`.

## Indexes and constraints

| Table | Name | Kind | Columns / predicate | Created by |
| --- | --- | --- | --- | --- |
| `user` | (Postgres-generated) | UNIQUE | `email` | `73abdcd5ef01` |
| `user` | (Postgres-generated) | UNIQUE | `username` | `73abdcd5ef01` |
| `user` | (Postgres-generated) | UNIQUE | `fs_uniquifier` | `73abdcd5ef01` |
| `role` | (Postgres-generated) | UNIQUE | `name` | `73abdcd5ef01` |
| `access_token` | `ix_access_token_created_at` | index | `created_at` | `a0725d467a48` |
| `documents` | `ix_documents_user_id` | index | `user_id` | `73abdcd5ef01` |
| `documents` | `ix_documents_sha256` | index, NOT unique | `sha256` | `73abdcd5ef01` |
| `documents` | `ix_documents_patient_id` | index, NOT unique | `patient_id` | `b7e3c19a4d52` |
| `jobs` | `ix_jobs_document_id` | index | `document_id` | `73abdcd5ef01` |
| `jobs` | `uq_one_active_job_per_document` | partial UNIQUE index | `document_id` WHERE `state IN ('queued', 'running', 'paused')` | `009991f2eda1`, rebuilt by `c2d5e8f1a3b7` |
| `segment_rows` | `ix_segment_rows_job_id` | index | `job_id` | `73abdcd5ef01` |
| `review_rows` | `ix_review_rows_document_id` | index | `document_id` | `73abdcd5ef01` |
| `review_rows` | `ix_review_rows_dupe_group` | index | `dupe_group` | `f1b8d3c60a29` |
| `summaries` | `ix_summaries_document_id` | index | `document_id` | `73abdcd5ef01` |
| `page_texts` | `ix_page_texts_document_id` | index | `document_id` | `f0f4d21dbb53` |
| `replaced_review_rows` | `ix_replaced_review_rows_document_id` | index | `document_id` | `a3d6f0b81e57` |
| `page_texts` | `uq_page_texts_document_page` | UNIQUE constraint | `(document_id, page)` | `f0f4d21dbb53` |
| `prompts` | `uq_prompt_role_category` | UNIQUE constraint | `(role, category_id)` | `73abdcd5ef01` |
| `audit_log` | `ix_audit_log_user_id` | index | `user_id` | `73abdcd5ef01` |

### The one-active-job index

| Property | Value |
| --- | --- |
| Name | `uq_one_active_job_per_document` on `jobs (document_id)` |
| Predicate | `state IN ('queued', 'running', 'paused')` |
| Enforces | At most one active job per document, across every API and worker process. |
| Violation | `IntegrityError` on insert; `backend/app/services/jobs.py` `create_job()` rolls back and raises `JobConflict`, which the API returns as HTTP 409. |
| Declared in the model | `backend/app/models.py` `Job.__table_args__` (`postgresql_where` and `sqlite_where`, so SQLite test schemas get the same index). |
| Same set of states also in | `backend/app/services/jobs.py` `ACTIVE_STATES`; `backend/app/models.py` `Document.active_job`; `backend/scripts/copy_records.py` `ACTIVE_STATES`. |
| History | `009991f2eda1` created it for `queued`, `running`; `c2d5e8f1a3b7` dropped and recreated it adding `paused`. |

The meaning of each state is in [Job and document states](job-and-document-states.md).

## Tables

### `user`

Accounts. The first 21 columns mirror the Flask-Security schema of the retired Flask app so its
data migrated one to one (module docstring of `backend/app/models.py`). FastAPI-Users reads three
of them under its own names through writable ORM synonyms: `hashed_password` -> `password`,
`is_active` -> `active`, `is_superuser` -> `is_admin`.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `email` | String(255) | no | - | UNIQUE. The login identifier. | `73abdcd5ef01` |
| `username` | String(255) | yes | - | UNIQUE. Flask-Security carry-over. | `73abdcd5ef01` |
| `password` | String(255) | yes | - | Password hash (ORM synonym `hashed_password`). See [Auth and access](../explanation/auth-and-access.md). | `73abdcd5ef01` |
| `active` | Boolean | no | ORM `True` | Account enabled (ORM synonym `is_active`). | `73abdcd5ef01` |
| `fs_uniquifier` | String(64) | no | ORM `_uniquifier()` (uuid4 hex) | UNIQUE. Kept NOT NULL and unique from the Flask schema; not the session identity. | `73abdcd5ef01` |
| `fs_webauthn_user_handle` | String(64) | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `confirmed_at` | DateTime | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `last_login_at` | DateTime | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `current_login_at` | DateTime | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `last_login_ip` | String(64) | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `current_login_ip` | String(64) | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `login_count` | Integer | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `tf_primary_method` | String(64) | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `tf_totp_secret` | String(255) | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `tf_phone_number` | String(128) | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `mf_recovery_codes` | Text | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `us_totp_secrets` | Text | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `us_phone_number` | String(128) | yes | - | Flask-Security carry-over. | `73abdcd5ef01` |
| `create_datetime` | DateTime | no | ORM `_utcnow` | Row creation time. | `73abdcd5ef01` |
| `update_datetime` | DateTime | no | ORM `_utcnow`, ORM `onupdate` `_utcnow` | Last ORM update. | `73abdcd5ef01` |
| `name` | String(255) | yes | - | Display name. Required at registration (`backend/app/auth/schemas.py` `UserCreate`); used as the reviewer name in exports (the letter's Labor Code sentences only when `REPORT_PROCESSOR_NAME` is empty) and the memo's author. | `73abdcd5ef01` |
| `is_admin` | Boolean | no | ORM `False` | Admin flag (ORM synonym `is_superuser`). See [How to manage users and admins](../how-to/manage-users-and-admins.md). | `73abdcd5ef01` |
| `is_verified` | Boolean | no | ORM `False` | Required by FastAPI-Users; never gated on. The migration used a temporary server default `false` to fill existing rows, then dropped it. | `a0725d467a48` |

The "Flask-Security carry-over" columns and `username` are not read or written by any code in
`backend/app`.

### `role`

Flask-Security role table. No code in `backend/app` outside `models.py` reads it; admin rights are
the `user.is_admin` flag.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `name` | String(80) | no | - | UNIQUE. | `73abdcd5ef01` |
| `description` | String(255) | yes | - | - | `73abdcd5ef01` |
| `permissions` | Text | yes | - | - | `73abdcd5ef01` |
| `update_datetime` | DateTime | no | ORM `_utcnow`, ORM `onupdate` `_utcnow` | Last ORM update. | `73abdcd5ef01` |

### `roles_users`

Flask-Security association table between `user` and `role`. Declared as a `Table`, not a class. No
primary key and no unique constraint.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `user_id` | Integer | yes | - | FK `user.id`. | `73abdcd5ef01` |
| `role_id` | Integer | yes | - | FK `role.id`. | `73abdcd5ef01` |

### `access_token`

Server-side session tokens for the FastAPI-Users `DatabaseStrategy` (`backend/app/auth/backend.py`).
The class inherits `token` and `created_at` from
`fastapi_users_db_sqlalchemy.access_token.SQLAlchemyBaseAccessTokenTable`. Carries no PHI. How
sessions use it is in [Auth and access](../explanation/auth-and-access.md).

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `token` | String(43) | no | set by FastAPI-Users | Primary key. The opaque session token held in the cookie. | `a0725d467a48` |
| `created_at` | `TIMESTAMPAware` (TIMESTAMP WITH TIME ZONE) | no | set by FastAPI-Users | Indexed. The only timezone-aware column in the schema. | `a0725d467a48` |
| `user_id` | Integer | no | - | FK `user.id` ON DELETE CASCADE. | `a0725d467a48` |

No code in the repository deletes rows from this table by age.

### `documents`

One uploaded PDF and its report-header fields. The PDF itself is stored on disk at
`<UPLOAD_FOLDER>/<user_id>/<id>.pdf` (`backend/app/api/documents.py` `create_document()`).

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | String(36) | no | ORM `_uuid()` (uuid4 string) | Primary key. | `73abdcd5ef01` |
| `user_id` | Integer | no | - | FK `user.id`, indexed. The owner. | `73abdcd5ef01` |
| `original_filename` | String(512) | no | - | The uploaded file name. PHI: never logged. | `73abdcd5ef01` |
| `stored_path` | String(1024) | no | - | Path of the stored PDF. | `73abdcd5ef01` |
| `sha256` | String(64) | no | - | Hash of the stored PDF. Indexed, NOT unique: the same PDF can be uploaded more than once, within and across accounts. | `73abdcd5ef01` |
| `page_count` | Integer | no | - | Pages in the stored PDF. | `73abdcd5ef01` |
| `status` | String(16) | no | ORM `'uploaded'` | Pipeline stage shown in the UI. Values: [Job and document states](job-and-document-states.md). | `73abdcd5ef01` |
| `created_at` | DateTime | no | ORM `_utcnow` | Upload time. | `73abdcd5ef01` |
| `updated_at` | DateTime | no | ORM `_utcnow`, ORM `onupdate` `_utcnow` | Last ORM update of this row. | `73abdcd5ef01` |
| `patient_first_name` | String(255) | yes | - | Report header, PHI. NULL = never set. | `b1f4a7c9d2e3` |
| `patient_last_name` | String(255) | yes | - | Report header, PHI. NULL = never set. | `b1f4a7c9d2e3` |
| `patient_dob` | String(32) | yes | - | Report header, PHI. Free text, not a date type. | `b1f4a7c9d2e3` |
| `patient_id` | String(32) | yes | - | The patient's ID (the office's account number for the patient), PHI: from the upload's file name or typed by the uploader (HTTP API D1, D2, D2a, D6b; `backend/app/services/patient_ids.py`). Finds the patient's other records in any account. Letters and digits, upper-case. NULL = not given. | `b7e3c19a4d52` |
| `law_firm` | String(512) | yes | - | Report header: the firm the records came from. | `b1f4a7c9d2e3` |
| `attorney_name` | String(255) | yes | - | Report header: the person the records came from (`law_firm` is the company). | `c2f1a7d94e63` |
| `doctor` | String(255) | yes | - | Report header: the evaluator the report is for. Selects the Word font through `backend/app/services/reporting.py` `DOCTOR_FONTS`. | `c2f1a7d94e63` |
| `letter_type` | String(32) | yes | - | The covering letter: one of `reporting.LETTER_TYPES` (`advocacy`, `interrogatory`, `none`). An unrecognised value is saved as `''`. NULL = never set. | `c2f1a7d94e63` |
| `letter_date` | String(32) | yes | - | Free text. | `c2f1a7d94e63` |
| `pages_received` | Integer | yes | - | Pages actually received, which is not `page_count`, as a reviewer typed it. NULL = nobody has said: the header shows, and the letter counts, the office count the uploader typed (`office_count`, at upload, in Edit upload or on the billing sheet - never the count worked out from the files: `Document.office_pages`), else `page_count` (`Document.letter_pages_received`). A value equal to the office count is stored as NULL (D6). | `c2f1a7d94e63` |
| `one_entry_per_date` | Boolean | no | ORM `False`, server `false` | The reviewer chose "One entry per date" for this record (a Kaiser or hospital record): its neighbouring same-date rows were merged, and the export folds every same-date entry but a diagnostic study's, an operative report's and a lab's into one. Kept when the record is identified again; turned off on the workbench. | `d6a2f9c3e481` |
| `completed_at` | DateTime | yes | none | When the reviewer marked the record Completed on the records list (HTTP API D6a); NULL is not marked. Only the reviewer sets or clears it. | `f2c7a4e81b39` |
| `team_queue_since` | DateTime | yes | none | When a record put together from received files (D2a) went into the team queue: it belongs to nobody, every reviewer sees it (D3a) and may open it, and `user_id` is the uploader's meanwhile. A record nobody had started, uploaded before the queue existed, is put there once by an admin's `python -m app.cli queue unstarted` (`backend/app/services/team_queue.py`), at its upload time. NULL once a reviewer took it by starting Identify (D15) or an admin assigned it (A10), and for every record never in it. | `f6b2d8e41a93` |
| `downloaded_at` | DateTime | yes | none | When the review was last downloaded - the Word letter, the linked PDF or the ZIP (D20, D21, D23); NULL is never. Filled once from the audit log's past `export`, `export_pdf` and `export_zip` rows by the migration. | `f2c7a4e81b39` |
| `received_on` | Date | yes | none | The day the records were received, as typed by whoever put the record together from the files it arrived in (HTTP API D2a). NULL for a record uploaded as one PDF. | `a3d8f5c27b14` |
| `received_parts` | JSON | yes | none | The files a D2a record was put together from, in order: `[{kind, start, end, sha256}]` - the file's kind (`backend/app/services/received_files.py` `KINDS`), its pages in the joined PDF and, from 2026-11-26, the file's fingerprint, which lets a later upload of the same file be recognised (D2b, `uploaded_anywhere` in `backend/app/api/ownership.py`; no migration - the column is JSON). A record that came as one file has one part. Never the files' names (they carry the patient's name). NULL for a record uploaded with D1. Edit upload (D6f) can change it until identification has started - kinds, order, a file added or removed -; the PDF is then put together again from the record's own pages, and `stored_path`, `sha256` and `page_count` change with it. | `a3d8f5c27b14` |
| `appointment_date` | Date | yes | none | The date of the evaluation appointment the records are for, typed by the uploader of a D2a record (not reliably on the letter). NULL for a record uploaded as one PDF. | `b5e1d9c4a7f2` |
| `records_from` | String(32) | yes | none | Who sent a D2a record's files, picked by the uploader: `defense`, `applicant`, `insurance` or `copy_service` (`received_files.PARTIES`; one party per record, a row of the office's billing sheet). NULL for a record uploaded as one PDF. | `b5e1d9c4a7f2` |
| `visit_type` | String(8) | yes | none | The office's billing sheet (`backend/app/services/billing_sheet.py`), typed at D2a and edited at D6d: `AME`, `QME`, `PQME`, `IME`, `SUPP` (a supplemental report) or `LATE` (late meds, shown as "Late Meds"); the last two have no `appointment_date`, and the record is due 40 days after `received_on` (`Document.due_on()`; any other visit is due on its `appointment_date`). | `c7f3a9e2d5b1` |
| `review_source` | String(16) | yes | none | Billing sheet: who reviews the records - `in_house`, or `outside_vendor` for a record put together only to send it to an outside vendor, which stays with its uploader and never enters the team queue (asked again since 2026-12-10). The sheet's title prints IN-HOUSE or OUTSIDE VENDOR; any other value (`edata` and `leonardo`, asked until 2026-11-20) or none reads as in house. | `c7f3a9e2d5b1` |
| `interpreter` | Boolean | yes | none | Billing sheet: whether the evaluation needs an interpreter. | `c7f3a9e2d5b1` |
| `claim_numbers` | String(255) | yes | none | Billing sheet: the claim numbers as typed (a case can have several). Patient data. | `c7f3a9e2d5b1` |
| `location` | String(255) | yes | none | Billing sheet: where the evaluation takes place, as typed at D2a or D6d. | `e4a1c8f62b37` |
| `sub_rosa` | String(255) | yes | none | Billing sheet: how long an outside vendor's sub rosas were, as typed ("1:30", "2, 45"), at D2a, D6d or D6f - asked only for a record an outside vendor reviews (2026-12-11) and printed in the sheet's Sub-rosa box, which says "None" otherwise. NULL: none typed. | `d3e7b1f9a2c4` |
| `previous_visit` | Date | yes | none | Billing sheet: the patient's previous office visit, when there was one. | `c7f3a9e2d5b1` |
| `declared_pages` | Integer | yes | none | Billing sheet: the page count the sender's declaration states. | `c7f3a9e2d5b1` |
| `discrepancy_reason` | String(255) | yes | none | Billing sheet: why the declared count and the office count differ, typed at upload (D2a, D6f) or on the sheet (D6d). | `c7f3a9e2d5b1` |
| `office_count` | Integer | yes | none | Billing sheet: the office count typed over the one worked out from the record (`billing_sheet.reading`), at upload (D2a, D6f) or on the sheet (D6d); NULL uses the worked-out count. | `c7f3a9e2d5b1` |
| `depo_page_counts` | String(255) | yes | none | Billing sheet: the deposition pages typed over the worked-out count - one count, or several separated by commas, one per deposition - as the sheet prints them, `120, 85` (the office's answer of 2026-11-25). The model's attribute is `Document.depo_pages`. NULL uses the worked-out count. | `a9c4e7b2d815` |
| `depo_pages` | Integer | yes | none | The single deposition count typed before 2026-11-25; `a9c4e7b2d815` copied it into `depo_page_counts`. No longer written or read (`Document.depo_pages_number`); kept for the records that hold it. | `c7f3a9e2d5b1` |

ORM helpers on `Document`: `active_job` (the job in `queued`, `running` or `paused`, else `None`)
and `listing()` (the wire shape; see [HTTP API reference](http-api.md)).

### `jobs`

One pipeline run. The row is also the provenance stamp for the run. Values of `kind`, `state` and
`stage` are listed in [Job and document states](job-and-document-states.md).

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `document_id` | String(36) | no | - | FK `documents.id`, indexed, and the key of `uq_one_active_job_per_document`. | `73abdcd5ef01` |
| `kind` | String(16) | no | - | `segment`, `classify`, `summarize` or `dedup`. | `73abdcd5ef01` |
| `state` | String(16) | no | ORM `'queued'` | Lifecycle state. | `73abdcd5ef01` |
| `stage` | String(32) | no | ORM `'starting'` | Progress label written by the worker. | `73abdcd5ef01` |
| `current` | Integer | no | ORM `0` | Progress counter. | `73abdcd5ef01` |
| `total` | Integer | no | ORM `0` | Progress denominator. | `73abdcd5ef01` |
| `error` | Text | yes | - | The message shown to the reviewer when the job failed. NULL = no failure recorded (a cancelled job keeps NULL). See [Errors and messages](errors-and-messages.md). | `73abdcd5ef01` |
| `model` | String(64) | no | - | The body model for a `summarize` job; the only model for every other kind. | `73abdcd5ef01` |
| `title_model` | String(64) | yes | - | Summarize title model, resolved once at job creation. Provenance NULL: jobs before 2026-08-06 and non-summarize kinds; read as `title_model or model`. | `b6d19f4c30a7` |
| `audit_model` | String(64) | yes | - | Summarize audit (verify) model, resolved once at job creation. Provenance NULL as for `title_model`. | `b6d19f4c30a7` |
| `backend` | String(16) | yes | - | The model backend name (`gemini`, `openai`, `vllm`) the summarize stage resolved at job creation. Stamped for `summarize` jobs only. Provenance NULL: other kinds and jobs before the column existed. | `b3e9f0c47a15` |
| `prompt_version` | String(16) | no | - | A hand-maintained version constant passed by the caller. Kept for historical rows; prefer `prompt_fingerprint`. | `73abdcd5ef01` |
| `prompt_fingerprint` | String(16) | yes | - | 12-hex-character hash of the prompt set as resolved (DB-first) at job creation (`backend/app/services/provenance.py` `job_prompt_fingerprint()`). Provenance NULL: jobs before the column, or the hash could not be computed. | `b6d19f4c30a7` |
| `build_sha` | String(40) | yes | - | The commit the image was built from (`Settings.build_sha`, from the `GIT_SHA` build argument); `'unknown'` when built without it. Provenance NULL: jobs created before 2026-08-11. | `c5d81f6a3b70` |
| `catalog_revision` | Integer | yes | - | `catalog_meta.revision` when the job was created (`0` when there is no meta row). | `73abdcd5ef01` |
| `requested_by` | Integer | yes | - | The user who started the job, where the route knew it: an admin can start one on another reviewer's record. The worker's `segment.rows_replaced` audit row names this user. Provenance NULL: jobs before the column, and jobs not started through `segment_start`, `dedup_start` or `summarize_start` (the admin reprocess route, the individual-records upload's classify job); read it as the owner. A plain integer, not a foreign key. | `f5c8d2a19e47` |
| `rq_job_id` | String(64) | yes | - | The CURRENT RQ job id. Changes when a paused summarize run is resumed; orphan recovery correlates by it. | `c2d5e8f1a3b7` |
| `attempts` | Integer | no | ORM `0`, server `'0'` | Pause and resume count. Observability only. | `c2d5e8f1a3b7` |
| `attention` | JSON | yes | - | Set when a run ends `needs_attention`: `{"rows": [...], "message": str}`, the sub-documents that could not be summarized (index, page range, reason; no PHI). NULL = no such rows. | `c2d5e8f1a3b7` |
| `cancel_requested` | Boolean | no | ORM `False`, server `false` | The reviewer pressed Stop. The durable record of the request (the worker also reads a Redis key). | `e7b4c1a92d58` |
| `created_at` | DateTime | no | ORM `_utcnow` | Creation time. | `73abdcd5ef01` |
| `started_at` | DateTime | yes | - | NULL = never started. | `73abdcd5ef01` |
| `finished_at` | DateTime | yes | - | NULL = not finished. | `73abdcd5ef01` |

### `segment_rows`

The model's segmentation output for one `segment` job: one row per sub-document. Never edited
after the job writes it; it hangs off `jobs`, not `documents`.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `job_id` | Integer | no | - | FK `jobs.id`, indexed. | `73abdcd5ef01` |
| `idx` | Integer | no | - | Order within the job. | `73abdcd5ef01` |
| `start` | Integer | no | - | First page, 1-based (the numbering `page_texts.page` also uses). | `73abdcd5ef01` |
| `end` | Integer | no | - | Last page, inclusive. | `73abdcd5ef01` |
| `category` | String(8) | no | - | Category id (logical reference to `categories.id`). | `73abdcd5ef01` |
| `title` | String(512) | no | ORM `'-'` | Generated title. | `73abdcd5ef01` |
| `date` | String(16) | no | ORM `'-'` | Document date, `MM/DD/YYYY`; `'-'` = the document states none. | `73abdcd5ef01` |
| `injury_date` | Text | no | ORM `'-'` | Date(s) of injury; several are joined as `"MM/DD/YYYY, MM/DD/YYYY"`; `'-'` = none stated. | `73abdcd5ef01` |
| `flag` | String(4) | no | ORM `'-'` | `x` (compared case-insensitively) = flagged for a manual check; `'-'` = not flagged. | `73abdcd5ef01` |
| `suggest_merge` | Boolean | no | ORM `False` | The boundary verify pass suggests merging this row into the previous one. | `73abdcd5ef01` |
| `method` | String(32) | yes | - | Which classification path decided `category`: `rules`, `empty`, `no-signal`, `embedding-only`, `llm-only`, `llm+embedding`, `llm-disagree`, or `timeout`. NULL = unknown (row predates the column), which is not the same as `no-signal`. | `b9d3e5f81c47` |

ORM helper: `as_row()` returns the `ROW_FIELDS` (`start`, `end`, `category`, `title`, `date`,
`injury_date`, `flag`) plus `suggest_merge`.

### `review_rows`

The reviewer's editable row set for a document. `backend/app/api/documents.py` `_store_rows()`
deletes and recreates the whole set on every save, so these rows carry no timestamp; dedup fields,
`source_text` and `method` are carried across a save only for rows whose `(start, end)` is
unchanged.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `document_id` | String(36) | no | - | FK `documents.id`, indexed. | `73abdcd5ef01` |
| `idx` | Integer | no | - | Order within the document. | `73abdcd5ef01` |
| `start` | Integer | no | - | First page, 1-based. Rows in a saved set do not overlap and are in page order (`validate_rows()`). | `73abdcd5ef01` |
| `end` | Integer | no | - | Last page, inclusive. | `73abdcd5ef01` |
| `category` | String(8) | no | - | Category id (logical reference to `categories.id`); must be an active category when saved. | `73abdcd5ef01` |
| `title` | String(512) | no | ORM `'-'` | Title. | `73abdcd5ef01` |
| `date` | String(16) | no | ORM `'-'` | Document date; `'-'` = none. | `73abdcd5ef01` |
| `injury_date` | Text | no | ORM `'-'` | As `segment_rows.injury_date`. | `73abdcd5ef01` |
| `flag` | String(4) | no | ORM `'-'` | As `segment_rows.flag`. | `73abdcd5ef01` |
| `suggest_merge` | Boolean | no | ORM `False` | As `segment_rows.suggest_merge`. | `73abdcd5ef01` |
| `include` | Boolean | no | ORM `True` | Selected for summarization. | `73abdcd5ef01` |
| `method` | String(32) | yes | - | As `segment_rows.method`. NULL also for a row the editor created or re-spanned; the client cannot set it. | `b9d3e5f81c47` |
| `source_text` | Text | yes | - | OCR text of exactly these pages, stored by the duplicate check and reused by summarize. PHI. NULL = not stored. | `f1b8d3c60a29` |
| `dupe_group` | Integer | yes | - | Duplicate cluster number within the document. Indexed. NULL = not in a cluster. | `f1b8d3c60a29` |
| `dupe_primary` | Boolean | no | ORM `False`, server `false` | The reviewer's chosen copy within its cluster. Cleared on every row by each completed duplicate check. | `f1b8d3c60a29` |
| `dupe_dismissed` | Boolean | no | ORM `False`, server `false` | The reviewer dismissed the cluster as not duplicates. Cleared on every row by each completed duplicate check. | `f1b8d3c60a29` |
| `dupe_similarity` | Float | yes | - | The cluster's lowest pairwise character similarity (0-1), stored on every member. NULL = singleton, or grouped before the column existed. | `b7c25e40a913` |

ORM helper: `as_row()` returns `ROW_FIELDS` plus `suggest_merge`, `include`, `dupe_group`,
`dupe_primary`, `dupe_dismissed` and `source_text` (not `method` or `dupe_similarity`).

### `summaries`

One delivered summary per summarized row, or one per visit when the row's pages record several
separate dated visits, or one per study when a diagnostic study's pages report several studies,
dated or of one date (see `part`). The raw `title` and `text` are never overwritten; what the
reviewer sees is chosen by `effective_title()`, `effective_date()` and `effective_text()`.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `document_id` | String(36) | no | - | FK `documents.id`, indexed. | `73abdcd5ef01` |
| `job_id` | Integer | no | - | FK `jobs.id` (the summarize job that wrote it). Not indexed. | `73abdcd5ef01` |
| `idx` | Integer | no | - | Order of the summary within the document: by row, then by visit. Not the same number as `review_rows.idx`. | `73abdcd5ef01` |
| `title` | String(512) | no | - | Raw model title. Immutable. | `73abdcd5ef01` |
| `date` | String(16) | no | ORM `'-'` | Raw date. | `73abdcd5ef01` |
| `text` | Text | no | - | Raw model body. Immutable. | `73abdcd5ef01` |
| `source_text` | Text | yes | - | The OCR text the body was written from. PHI. | `73abdcd5ef01` |
| `edited_title` | String(512) | yes | - | Reviewer edit. NULL = not edited. | `73abdcd5ef01` |
| `edited_date` | String(16) | yes | - | Reviewer edit. NULL = not edited. | `73abdcd5ef01` |
| `edited_text` | Text | yes | - | Reviewer edit. NULL = not edited. | `73abdcd5ef01` |
| `verified` | Boolean | no | ORM `False`, server `false` | The faithfulness audit ran to completion. | `e3a9c7b21d84` |
| `verified_text` | Text | yes | - | The audit's corrected body. NULL = the audit changed nothing, did not run, or its rewrite was discarded. | `e3a9c7b21d84` |
| `verify_issues` | JSON | yes | - | List of `{type, detail}` the audit reported. | `e3a9c7b21d84` |
| `verified_title` | String(512) | yes | - | The audit's corrected title. NULL as for `verified_text`. | `a4f2c9e81b53` |
| `excluded` | Boolean | no | ORM `False` | Left out of the deliverable. | `73abdcd5ef01` |
| `manual_check` | Boolean | no | ORM `False` | A human must look before it ships: the row was flagged, the body was cut off, or the body came from the fallback model (`backend/app/worker/tasks.py` `_build_summary()`). | `73abdcd5ef01` |
| `row_start` | Integer | no | - | Snapshot of the row's first page when written. Goes stale after a boundary edit. | `73abdcd5ef01` |
| `row_end` | Integer | no | - | Snapshot of the row's last page when written. | `73abdcd5ef01` |
| `row_category` | String(8) | no | - | Snapshot of the row's category when written. | `73abdcd5ef01` |
| `model` | String(64) | yes | - | Model that wrote the body. Provenance NULL: rows before 2026-08-06, or a notice-only row where nothing could be summarized (see `unreadable`). | `b6d19f4c30a7` |
| `title_model` | String(64) | yes | - | Model that wrote the title. Provenance NULL. | `b6d19f4c30a7` |
| `audit_model` | String(64) | yes | - | Model the audit was requested on. NULL also when no audit was requested; compare with `verified`. | `b6d19f4c30a7` |
| `backend` | String(16) | yes | - | Backend name that answered this row. Provenance NULL: rows before the column; never means "Gemini". | `b3e9f0c47a15` |
| `prompt_fingerprint` | String(16) | yes | - | Hash of this row's preamble plus category prompt (`backend/app/services/provenance.py` `summary_prompt_fingerprint()`). Provenance NULL. | `b6d19f4c30a7` |
| `audit_fingerprint` | String(16) | yes | - | Hash of the audit prompt (`VERIFY_PROMPT`). Set together with `audit_model`, so NULL also when no audit was requested. | `b6d19f4c30a7` |
| `unreadable` | Boolean | no | ORM `False`, server `false` | At least one page of the row failed extraction and the body carries a notice naming it. With `model IS NULL`: the body is only the notice. | `c4a7e2b91f60` |
| `embedded_review` | Boolean | no | ORM `False`, server `false` | The body carries the embedded-records-review sentence. Only set on a row that was really summarized. | `d5b8c31a740e` |
| `part` | Integer | no | ORM `0`, server `0` | Which visit (or study) of its row this summary is, in date order. 0 for the first and for every row that records one visit. Part of the summary's identity with `row_start`, `row_end` and `row_category`. | `c8e2f5a9d14b` |
| `updated_at` | DateTime | yes | ORM `_utcnow`, ORM `onupdate` `_utcnow` | When the row was last written (by a reviewer edit or the verify pass). Provenance NULL: rows not written since 2026-08-26. | `a1e6f4d20c93` |
| `reviewed_before` | DateTime | yes | - | Every readable page of this summary's row was, in a record of the same patient first summarized earlier (`documents.patient_id`), inside an entry summarized there; the value is that record's upload time (`backend/app/services/previous_reviews.py`). Set when a summarize run ends and when the patient ID changes; the Word letter and the linked PDF highlight the entry in yellow. NULL = not reviewed before, or not checked (summarized before 2026-11-12). | `c4f8a2d61e97` |
| `page_checks` | JSON | yes | - | What the pages behind the entry say about it: a list of `"hard_to_read"` (at least half its pages did not read as text), `"pages_missing"` (every page prints a page label of one total, the numbers skip or stop short, and the missing pages are on no page of the record) and `"like_flagged"` (no manual check, but at least two thirds of its author's summaries in its category have one) (`backend/app/services/summary_checks.py`). Set when a summarize run ends; a re-draft's added visits copy it. The Summaries tab's "Needs a look" flag names them beside the manual check. Empty = none; NULL = not checked (summarized before 2026-12-09). | `c8d4f1a7e2b6` |

Display precedence (ORM helpers):

| Helper | Returns the first that is not NULL |
| --- | --- |
| `effective_title()` | `edited_title`, `verified_title`, `title` |
| `effective_date()` | `edited_date`, `date` |
| `effective_text()` | `edited_text`, `verified_text`, `text` |

### `page_texts`

OCR text for one page of one document, written once and reused by every stage. Keyed by page, not
row, so it survives reviewer merges and splits. Writer: `backend/app/services/page_text.py`
`_store()`. How it is used: [OCR and page text](../explanation/ocr-and-page-text.md).

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `f0f4d21dbb53` |
| `document_id` | String(36) | no | - | FK `documents.id`, indexed. | `f0f4d21dbb53` |
| `page` | Integer | no | - | Page number in the stored PDF. UNIQUE with `document_id`. When Edit upload (D6f) puts a record's PDF together again, each page's text moves to its new number with its file (`upload_edit.move_page_texts`). | `f0f4d21dbb53` |
| `text` | Text | no | ORM `''` | Extracted text. PHI. | `f0f4d21dbb53` |
| `ocr_engine` | String(32) | no | ORM `'tesseract'` | The engine that produced `text`: `tesseract`, or `pdf-text-layer` for a page no renderer could read, answered from the text the PDF carries. | `f0f4d21dbb53` |
| `extract_ok` | Boolean | no | ORM `True` | Extraction succeeded. `False` with empty text = the page errored; `True` with empty text = a genuinely blank page. A later successful read replaces a `False` row. | `f0f4d21dbb53` |
| `char_count` | Integer | no | ORM `0` | Length of `text`. | `f0f4d21dbb53` |
| `created_at` | DateTime | no | ORM `_utcnow` | Creation time. | `f0f4d21dbb53` |

### `replaced_review_rows`

The reviewer rows a re-segment replaced, copied by `backend/app/worker/tasks.py`
`_archive_review_rows()` just before `_store_segment_rows()` deletes them. One row per replaced
`review_rows` row; `job_id` groups each generation. Never edited, and read by no route: it keeps
reviewer corrections available as ground truth and training data. Rows replaced before
`a3d6f0b81e57` were not kept.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `a3d6f0b81e57` |
| `document_id` | String(36) | no | - | FK `documents.id`, indexed. | `a3d6f0b81e57` |
| `job_id` | Integer | no | - | The segment job that replaced the row. A plain integer, not a foreign key. | `a3d6f0b81e57` |
| `replaced_at` | DateTime | no | ORM `_utcnow` | When the row was replaced. | `a3d6f0b81e57` |
| `idx` | Integer | no | - | Order within the replaced set. | `a3d6f0b81e57` |
| `start` | Integer | no | - | First page, 1-based. | `a3d6f0b81e57` |
| `end` | Integer | no | - | Last page, inclusive. | `a3d6f0b81e57` |
| `category` | String(8) | no | - | As `review_rows.category`. | `a3d6f0b81e57` |
| `title` | String(512) | no | ORM `'-'` | As `review_rows.title`. | `a3d6f0b81e57` |
| `date` | String(16) | no | ORM `'-'` | As `review_rows.date`. | `a3d6f0b81e57` |
| `injury_date` | Text | no | ORM `'-'` | As `review_rows.injury_date`. | `a3d6f0b81e57` |
| `flag` | String(4) | no | ORM `'-'` | As `review_rows.flag`. | `a3d6f0b81e57` |
| `include` | Boolean | no | ORM `True` | As `review_rows.include`. | `a3d6f0b81e57` |
| `method` | String(32) | yes | - | As `review_rows.method`. | `a3d6f0b81e57` |

### `categories`

The editable category catalog. While this table is EMPTY the catalog is served from the constants
in `backend/app/services/taxonomy.py` (plus category 6 from `backend/app/services/seed_catalog.py`);
once it holds any row, only the rows count (`backend/app/services/catalog.py` `get_categories()`).
See [Categorization](../explanation/categorization.md).

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | String(8) | no | - | Primary key. A numeric string, e.g. `'1'`, `'100'`. | `73abdcd5ef01` |
| `name` | String(255) | no | - | Display name. | `73abdcd5ef01` |
| `description` | Text | no | ORM `''` | Read by the classifier's embedding and model stages. | `73abdcd5ef01` |
| `examples` | JSON | no | ORM `[]` | List of example titles. | `73abdcd5ef01` |
| `active` | Boolean | no | ORM `True` | Selectable in the editor and accepted by `validate_rows()`. | `73abdcd5ef01` |
| `auto_assign` | Boolean | no | ORM `True` | The classifier may assign it. | `73abdcd5ef01` |
| `summarize_default` | Boolean | no | ORM `True`, server `true` | Rows in this category are selected for summarization by default. | `a7c3f2e9b1d4` |
| `updated_at` | DateTime | no | ORM `_utcnow`, ORM `onupdate` `_utcnow` | Last ORM update. | `73abdcd5ef01` |

### `prompts`

Admin overrides of the built-in summary prompts. A row exists only where an admin saved a custom
prompt; with no row, a category resolves to its prompt in `backend/app/services/prompts.py`
(`backend/app/services/catalog.py` `get_prompt()`). See [Summarization](../explanation/summarization.md).

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `role` | String(32) | no | - | Only `'summary'` is written or read by `backend/app`. UNIQUE with `category_id`. | `73abdcd5ef01` |
| `category_id` | String(8) | yes | - | Category id (logical reference). | `73abdcd5ef01` |
| `text` | Text | no | - | The prompt text. | `73abdcd5ef01` |
| `revision` | Integer | no | ORM `1` | Incremented on each admin save of this row. | `73abdcd5ef01` |
| `updated_at` | DateTime | no | ORM `_utcnow`, ORM `onupdate` `_utcnow` | Last ORM update. No server default: raw SQL inserts must supply it. | `73abdcd5ef01` |

### `catalog_meta`

A single row (`id = 1`) holding the catalog revision. The revision is the cache key the classifier
uses to reload the catalog and is stamped on every job as `jobs.catalog_revision`. The app bumps
it on every category or prompt edit (`backend/app/services/catalog.py` `bump_revision()`, which
creates the row when it is missing); catalog migrations bump it by UPSERT.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | - | Primary key; always `1`. | `73abdcd5ef01` |
| `revision` | Integer | no | ORM `1` | Monotonic catalog revision. No row = revision `0` (`catalog.catalog_version()`). | `73abdcd5ef01` |

### `audit_log`

A write-only trail of who did what to which document. Written by `backend/app/services/audit.py`
`audit()` (which commits its own row) and by `backend/scripts/copy_records.py`. Nothing in the app
reads it.

| Column | Type | Null | Default | Meaning | Added by |
| --- | --- | --- | --- | --- | --- |
| `id` | Integer | no | serial | Primary key. | `73abdcd5ef01` |
| `user_id` | Integer | no | - | FK `user.id`, indexed. The acting user. | `73abdcd5ef01` |
| `action` | String(32) | no | - | One of the values below. | `73abdcd5ef01` |
| `document_id` | String(36) | yes | - | The document acted on (no FK). NULL for catalog and prompt actions. | `73abdcd5ef01` |
| `detail` | Text | yes | - | Free text: what changed when the action alone does not say. Ids and enum values only, never PHI. | `d8c2f5b71e43` |
| `at` | DateTime | no | ORM `_utcnow` | When. | `73abdcd5ef01` |

Every `action` value written by the repository:

| Action | Written by |
| --- | --- |
| `upload` | `backend/app/api/documents.py` (upload) |
| `aggregate_upload` | `backend/app/api/documents.py` (aggregate upload) |
| `combine_upload` | `backend/app/api/documents.py` (a record uploaded with "Upload records": one file, or several put together; `detail` is the file count, how many were uploaded before, and where the record went) |
| `delete` | `backend/app/api/documents.py` `delete_document()` |
| `team_queue.take` | `backend/app/api/documents.py` `_take_from_team_queue()` (a reviewer starting Identify on a record in the team queue) |
| `team_queue.put` | `backend/app/services/team_queue.py` `put_in_queue()` (`python -m app.cli queue unstarted --apply`: a record nobody had started put into the team queue, under the admin named by `--by`; `detail` is `never identified`) |
| `view_pdf` | `backend/app/api/documents.py` (PDF view) |
| `download_raw` | `backend/app/api/documents.py` (the record's PDF as received, downloaded; with its billing sheet on top for a record put together from received files) |
| `view_record` | `backend/app/api/documents.py` (an admin opening another account's record) |
| `header.edit`, `header.extract` | `backend/app/api/documents.py` (header save and detection; `detail` names the fields, never their values) |
| `segment.start`, `dedup.start` | `backend/app/api/documents.py` (job start) |
| `duplicates.resolve` | `backend/app/api/documents.py` (duplicate group resolution) |
| `rows.edit` | `backend/app/api/documents.py` (row save; `detail` carries the boundary counts) |
| `record.completed` | `backend/app/api/documents.py` (the Completed mark on the records list; `detail` is `on` or `off`) |
| `patient_id.edit` | `backend/app/api/documents.py` (the patient ID set by hand; `detail` is `set` or `cleared`, never the ID) |
| `upload.edit` | `backend/app/api/documents.py` (Edit upload, D6f: what was given at upload changed; `detail` names the fields changed, never their values, and says when the files' kinds changed or the PDF was put together again) |
| `rows.one_entry_per_date`, `one_entry_per_date.off` | `backend/app/api/documents.py` (the one-entry-per-date action and turning it off; `detail` carries the counts) |
| `job.cancel` | `backend/app/api/documents.py` (cancel) |
| `summarize.skip_duplicate_check` | `backend/app/api/documents.py` (summarize start without a current duplicate check) |
| `summary.edit` | `backend/app/api/documents.py` (summary edit) |
| `summary.category` | `backend/app/api/documents.py` (summary category change) |
| `resummarize` | `backend/app/api/documents.py` (re-summarize one row) |
| `export`, `export_pdf`, `export_memo`, `export_zip` | `backend/app/api/documents.py` (exports) |
| `bundle_pdf`, `bundle_summarize` | `backend/app/api/documents.py` (bundles) |
| `download` | `backend/app/api/downloads.py` |
| `reprocess` | `backend/app/api/admin.py` |
| `category.create`, `category.update` | `backend/app/api/admin.py` |
| `prompt.update`, `prompt.revert` | `backend/app/api/admin.py` |
| `segment.rows_replaced` | `backend/app/worker/tasks.py` |
| `copy` | `backend/scripts/copy_records.py` (`detail` = `source=<uuid> source_user=<id> pages=<n>`) |

### `alembic_version`

Alembic's own bookkeeping table, not declared in `models.py`. It holds one row, `version_num`, the
revision the database is stamped at. The current head is listed in the
[Migrations reference](migrations.md).

## Engines and sessions

| Symbol (`backend/app/db.py`) | Used by | Behaviour |
| --- | --- | --- |
| `Base` | every model | SQLAlchemy 2.0 `DeclarativeBase`. |
| `get_engine()` | sync code | Cached per process. `create_engine(Settings.database_url, pool_pre_ping=True)`. |
| `get_sessionmaker()` | workers, scripts, `get_db()` | Cached per process. `autoflush=False`, `expire_on_commit=False`; both are required by the segmentation thread pools and pinned by `backend/tests/test_db.py`. |
| `get_db()` | API routes (FastAPI dependency) | One session per request: commit on success, rollback and re-raise on error, always close. |
| `get_async_engine()`, `get_async_sessionmaker()`, `get_async_db()` | FastAPI-Users adapters only | Same `postgresql+psycopg://` URL; psycopg 3 serves sync and async. `expire_on_commit=False`. |

## Related pages

- [Migrations reference](migrations.md)
- [How to create a database migration](../how-to/create-a-database-migration.md)
- [Job and document states](job-and-document-states.md)
- [Configuration reference](configuration.md) (`DATABASE_URL`)
