# HTTP API reference

Every HTTP route the FastAPI backend serves - 48 routes in six routers - with its auth level,
request, response, status codes and audit action.

Source of truth: `backend/app/main.py`, `backend/app/api/documents.py`,
`backend/app/api/downloads.py`, `backend/app/api/admin.py`, `backend/app/auth/routes.py` (the
FastAPI-Users 15.0.5 routers it mounts), `backend/app/schemas/documents.py`,
`backend/app/schemas/admin.py`, `backend/app/auth/schemas.py`, and the `listing()`, `progress()`
and `as_row()` methods in `backend/app/models.py`.

## Conventions

| Item | Value |
| --- | --- |
| Base path | Every route except `/health` is under `/api/`. Document and download routes are under `/api/documents`. |
| Request content type | JSON, except `POST /api/auth/login` (form body, `application/x-www-form-urlencoded`) and the two upload routes (`multipart/form-data`). |
| Response content type | JSON, except `GET .../pdf`, `GET .../raw` and `GET .../downloads/{token}` (files) and 204 responses (no body). |
| Envelope | None. A success body is a bare JSON object, array or `null`. |
| Session | The `mrr_session` cookie set by `POST /api/auth/login`. |
| Timestamps | UTC ISO 8601 strings with an offset (`_utc_iso` in `backend/app/models.py`). |
| Error bodies | See [Errors and messages reference](errors-and-messages.md). |

Auth levels used in the tables below:

| Level | Meaning | Refusal |
| --- | --- | --- |
| Public | Path is on the gate's allowlist (`_PUBLIC_EXACT`, `_PUBLIC_PREFIXES` in `backend/app/auth/deps.py`). No session needed. | - |
| Login | Any signed-in, active user (`enforce_auth` in `backend/app/auth/deps.py`, attached to the whole app in `backend/app/main.py`). | 401 `{"detail": "Not authenticated"}`; 302 to `/login` instead when the `Accept` header contains `text/html` and not `application/json`. |
| Owner | Login, and the `{document_id}` in the path belongs to the caller, the caller is an admin, or the record waits in the team queue, where it belongs to nobody yet (`get_owned_document` in `backend/app/api/deps.py`). | 404 `{"detail": "not found"}` - the same answer as an id that does not exist. |
| Admin | Login, and the user's `is_admin` column is true (FastAPI-Users calls it `is_superuser`). | 403 `{"detail": "Admin only"}` from the gate on `/api/admin/...`; 403 `{"detail": "Forbidden"}` from FastAPI-Users on `/api/users/{id}`. |

Every route that is not Public can also answer 401 (or 302). Every route with a typed path parameter,
a form body or a JSON body can also answer 422 (FastAPI request validation). The "Other statuses"
columns list only the statuses beyond those.

## Route count

| Router | Defined in | Prefix | Routes |
| --- | --- | --- | --- |
| health | `backend/app/main.py` `health()` | none | 1 |
| auth | `backend/app/auth/routes.py` `auth_router` | `/api/auth` | 5 |
| users | `backend/app/auth/routes.py` `users_router` | `/api/users` | 5 |
| documents | `backend/app/api/documents.py` `router` | `/api/documents` | 25 |
| downloads | `backend/app/api/downloads.py` `router` | `/api/documents` | 2 |
| admin | `backend/app/api/admin.py` `router` | `/api/admin` | 10 |
| Total | | | 48 |

FastAPI also generates `/docs`, `/docs/oauth2-redirect`, `/redoc` and `/openapi.json` on the API
process. They are not counted above and are public by prefix.

## Where the API is reachable

| Environment | What reaches FastAPI |
| --- | --- |
| Compose stack, through the `proxy` service (port 8080) | Only paths under `/api/` (`deploy/nginx.conf`). `/docs/` is the documentation site container; `/health`, `/redoc` and `/openapi.json` are answered by the Next.js `web` container. |
| Compose stack, inside the Docker network | `api:8000`. The `api` service publishes no host port (`docker-compose.yml`). |
| Local development | `uvicorn` on `127.0.0.1:8000`. The Next.js dev server rewrites `/api/:path*` to `API_ORIGIN`, default `http://127.0.0.1:8000` (`frontend/next.config.ts`). |

## Live OpenAPI schema

The generated schema is titled `MRR AI API`, version `0.1.0` (`backend/app/main.py`).

| Environment | How to read it |
| --- | --- |
| Local development | Browse `http://127.0.0.1:8000/docs` (Swagger UI) or `http://127.0.0.1:8000/redoc`. |
| Compose stack | Fetch it from inside the `api` container (command below). |

Local development, JSON to a file:

```bash
curl -s http://127.0.0.1:8000/openapi.json > openapi.json
```

Compose stack, run from the checkout that holds `docker-compose.yml`:

```bash
docker compose exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/openapi.json').read().decode())" > openapi.json
```

## Health

| Method | Path | Auth | Request | Success | Other statuses | Audit |
| --- | --- | --- | --- | --- | --- | --- |
| GET | `/health` | Public | none | 200 `{"status": "ok"}` | none | none |

## Auth router

| Method | Path | Auth | Request | Success | Other statuses | Audit |
| --- | --- | --- | --- | --- | --- | --- |
| POST | `/api/auth/login` | Public | Form fields `username` (the email) and `password` | 204; `Set-Cookie: mrr_session=<token>` | 400 `LOGIN_BAD_CREDENTIALS` | none |
| POST | `/api/auth/logout` | Login | none | 204; cookie cleared (`Max-Age=0`) | none | none |
| POST | `/api/auth/register` | Public | JSON `UserCreate` | 201 `UserRead` | 400 `REGISTER_USER_ALREADY_EXISTS`; 400 `REGISTER_INVALID_PASSWORD` with `reason` | none |
| POST | `/api/auth/forgot-password` | Public | JSON `{"email": "<address>"}` | 202 `null` | none | none |
| POST | `/api/auth/reset-password` | Public | JSON `{"token": "<token>", "password": "<new password>"}` | 200 `null` | 400 `RESET_PASSWORD_BAD_TOKEN`; 400 `RESET_PASSWORD_INVALID_PASSWORD` with `reason` | none |

| Route | Behaviour |
| --- | --- |
| `POST /api/auth/login` | Looks the user up by email and verifies with `MrrPasswordHelper` (`backend/app/auth/password.py`). An unknown email, a wrong password and an inactive user all give the same 400. On success writes an `access_token` row and sets the cookie: `HttpOnly`, `SameSite=lax`, `Path=/`, `Max-Age=43200`, plus `Secure` when `ENVIRONMENT=prod` (`backend/app/auth/backend.py`). |
| `POST /api/auth/logout` | Deletes the caller's `access_token` row, then clears the cookie. |
| `POST /api/auth/register` | `name` is required. The password must pass `UserManager.validate_password` (8+ characters, a digit, a non-alphanumeric symbol). `is_active`, `is_superuser` and `is_verified` in the body are ignored, so a new account is an active non-admin. No verification step. |
| `POST /api/auth/forgot-password` | Answers 202 for every address. For an active user it creates a reset token and calls `UserManager.on_after_forgot_password`, which logs `password reset requested user_id=<id>` and nothing else: no email is sent (`backend/app/auth/users.py`). |
| `POST /api/auth/reset-password` | The token is a JWT signed with `SECRET_KEY`, valid for 3600 seconds (FastAPI-Users default), carrying a fingerprint of the password hash at the time it was issued. The new password must pass the same rule as registration. |

## Users router

| Method | Path | Auth | Request | Success | Other statuses | Audit |
| --- | --- | --- | --- | --- | --- | --- |
| GET | `/api/users/me` | Login | none | 200 `UserRead` | none | none |
| PATCH | `/api/users/me` | Login | JSON `UserUpdate` | 200 `UserRead` | 400 `UPDATE_USER_EMAIL_ALREADY_EXISTS`; 400 `UPDATE_USER_INVALID_PASSWORD` with `reason` | none |
| GET | `/api/users/{id}` | Admin | none | 200 `UserRead` | 403; 404 `{"detail": "Not Found"}` | none |
| PATCH | `/api/users/{id}` | Admin | JSON `UserUpdate` | 200 `UserRead` | 400 (as `PATCH /me`); 403; 404 | none |
| DELETE | `/api/users/{id}` | Admin | none | 204 | 403; 404 | none |

| Route | Behaviour |
| --- | --- |
| `PATCH /api/users/me` | Applies `email`, `password` and `name`. `is_active`, `is_superuser` and `is_verified` are ignored. A new password is validated and hashed like registration. |
| `GET`, `PATCH`, `DELETE /api/users/{id}` | `{id}` is the integer user id; a non-integer id is a 404. There is no route that lists users or looks one up by email. |
| `PATCH /api/users/{id}` | Applies every `UserUpdate` field, including `is_active` and `is_superuser` (the admin flag). |
| `DELETE /api/users/{id}` | Deletes the `user` row; the database cascades its `access_token` rows. `documents.user_id` and `audit_log.user_id` reference the user with no `ON DELETE` rule. |

The web app calls only `GET /api/users/me` from this router (`frontend/hooks/use-current-user.ts`).

## Documents router

Every path below starts with `/api/documents`. `{document_id}` is the document's UUID string.

| # | Method | Path | Auth | Request | Success | Other statuses | Audit |
| --- | --- | --- | --- | --- | --- | --- | --- |
| D1 | POST | `/api/documents` | Login | Multipart file field `pdf`, optional form fields `owner` (int, admins only), `allow_duplicate` (bool) and `patient_id` | 201 `{id, page_count, sha256_duplicate, patient_id, patient_records}` | 400, 403, 404, 409 | `upload` |
| D2 | POST | `/api/documents/aggregate` | Login | Multipart file field `pdfs` (repeated, one per file), optional form fields `name`, `owner` (int, admins only) and `patient_id` | 201 `{id, page_count, records, patient_id, patient_records}` | 400, 403, 404, 503 | `aggregate_upload` |
| D2a | POST | `/api/documents/combine` | Login | Form fields `tokens` (each from D2b) and `kinds` (both repeated, one per file, in the order to join), form fields `last_name`, `first_name`, `patient_id`, `date_received` (`YYYY-MM-DD`), `records_from`, the billing sheet's `visit_type`, `interpreter` and `appointment_date` (`YYYY-MM-DD`; none for `SUPP` or `LATE`), optional `doctor`, `claim_numbers`, `previous_visit`, `declared_pages`, `office_count`, `depo_pages`, `discrepancy_reason`, optional `owner` (int, admins only) | 201 `{id, page_count, parts, in_team_queue, patient_id, patient_records}` | 400, 403, 404 | `combine_upload` |
| D2b | POST | `/api/documents/combine/files` | Login | Multipart file field `pdf` (one PDF or scanned image) | 201 `{token, pages, kind, check, sha256, uploaded_before}` | 400 | none |
| D2c | DELETE | `/api/documents/combine/files/{token}` | Login | none | 200 `{ok: true}` | none | none |
| D2d | GET | `/api/documents/combine/files/{token}/preview` | Login | none | 200 `image/png` | 404 | none |
| D2e | GET | `/api/documents/combine/doctors` | Login | none | 200 `{doctors}` | none | none |
| D3 | GET | `/api/documents` | Login | query `owner` (int, optional; honoured for an admin only) | 200 array of Document listing plus `rows_count` | none | none |
| D3a | GET | `/api/documents/queue` | Login | none | 200 array of Document listing plus `rows_count`, `uploaded_by`, `uploaded_by_me` | none | none |
| D4 | GET | `/api/documents/{document_id}` | Owner | none | 200 Document listing plus `patient_records`, `rows`, `categories`, `doctors`, `letter_types`, `owner` | none | `view_record` when an admin opens another account's record |
| D5 | POST | `/api/documents/{document_id}/extract-header` | Owner | none | 200 `{patient_first_name, patient_last_name, patient_dob, law_firm}`, plus the letter fields `HEADER_PREFILL_FIELDS` names | 422, 503, 500 `{"error"}` | `header.extract` |
| D6 | PUT | `/api/documents/{document_id}/header` | Owner | JSON `HeaderPayload` | 200 Document listing | none | `header.edit` |
| D6a | PUT | `/api/documents/{document_id}/completed` | Owner | JSON `CompletedPayload` | 200 Document listing | 422 | `record.completed` |
| D6b | PUT | `/api/documents/{document_id}/patient-id` | Owner | JSON `PatientIdPayload` | 200 Document listing plus `patient_records` | 400 | `patient_id.edit` |
| D6c | GET | `/api/documents/{document_id}/billing` | Owner | none | 200 Billing sheet | none | none |
| D6d | PUT | `/api/documents/{document_id}/billing` | Owner | JSON `BillingPayload` | 200 Billing sheet | 400 | `billing.edit` |
| D6e | GET | `/api/documents/{document_id}/upload` | Owner, not another reviewer in the team queue | none | 200 Upload as given | 409 | none |
| D6f | PUT | `/api/documents/{document_id}/upload` | Owner, not another reviewer in the team queue | JSON `UploadEditPayload` | 200 Upload as given plus `page_count`, `rebuilt`, `in_team_queue`, `patient_records` | 400, 409 | `upload.edit` |
| D6g | GET | `/api/documents/{document_id}/upload/files/{part}/preview` | Owner, not another reviewer in the team queue | none | 200 `image/png` | 404, 409 | none |
| D7 | DELETE | `/api/documents/{document_id}` | Owner (not admin); anyone for a record in the team queue | none | 200 `{"ok": true}` | 404, 409 | `delete` |
| D8 | GET | `/api/documents/{document_id}/pdf` | Owner | none | 200 `application/pdf`; 206 for a `Range` request | none | `view_pdf` |
| D8a | GET | `/api/documents/{document_id}/raw` | Owner | none | 200 `application/pdf` as an attachment | none | `download_raw` |
| D8b | GET | `/api/documents/{document_id}/billing-sheet` | Owner | none | 200 `application/pdf` as an attachment | none | `download_billing` |
| D9 | GET | `/api/documents/{document_id}/status` | Owner | none | 200 `{status, job, unreviewed_duplicate_groups}` | none | none |
| D10 | GET | `/api/documents/{document_id}/duplicates` | Owner | none | 200 `{clusters, job, stale, unreadable, checked}` | none | none |
| D11 | POST | `/api/documents/{document_id}/dedup/start` | Owner | Optional JSON `DedupStartPayload` | 200 `{"ok": true}` | 409, 503 | `dedup.start` |
| D12 | POST | `/api/documents/{document_id}/duplicates/{group}/resolve` | Owner | JSON `DuplicateResolvePayload` | 200 `{"ok": true}` | 400, 404, 409 | `duplicates.resolve` |
| D13 | PUT | `/api/documents/{document_id}/rows` | Owner | JSON `RowsPayload` | 200 `{ok, count, reopened}` | 400, 409 | `rows.edit` |
| D13a | POST | `/api/documents/{document_id}/rows/one-entry-per-date` | Owner | JSON `RowsPayload` | 200 `{ok, rows, runs, rows_folded, labs_unticked, reopened}` | 400, 409 | `rows.one_entry_per_date` |
| D13b | DELETE | `/api/documents/{document_id}/one-entry-per-date` | Owner | none | 200 `{"ok": true}` | none | `one_entry_per_date.off` |
| D14 | POST | `/api/documents/{document_id}/jobs/{job_id}/cancel` | Owner | Optional JSON `CancelPayload` | 200 Job progress plus `graceSeconds` | 404 | `job.cancel` |
| D15 | POST | `/api/documents/{document_id}/segment/start` | Owner | Optional JSON `SegmentStartPayload` | 200 `{"ok": true}` | 409, 503 | `segment.start` |
| D16 | POST | `/api/documents/{document_id}/summarize/start` | Owner | Optional JSON `SummarizeStartPayload` | 200 `{"ok": true}` | 400, 409, 503 | `rows.edit`, `summarize.skip_duplicate_check` |
| D17 | GET | `/api/documents/{document_id}/summaries` | Owner | none | 200 array of Summary | none | none |
| D18 | PUT | `/api/documents/{document_id}/summaries/{idx}` | Owner | Optional JSON `SummaryEditPayload` | 200 Summary | 400, 404, 409 | `summary.category`, `summary.edit` |
| D19 | POST | `/api/documents/{document_id}/summaries/{idx}/resummarize` | Owner | Optional JSON `ResummarizePayload` | 200 Summary | 404, 409; 422, 503, 500 `{"error"}` | `resummarize` |
| D20 | POST | `/api/documents/{document_id}/export` | Owner | Optional JSON `ExportPayload` | 200 Prepared download (Word MRR) | 409, 503 | `export` |
| D21 | POST | `/api/documents/{document_id}/export/pdf` | Owner | Optional JSON `ExportPayload` | 200 Prepared download (linked PDF) | 409, 503 | `export_pdf` |
| D22 | POST | `/api/documents/{document_id}/export/memo` | Owner | Optional JSON `ExportPayload` | 200 Prepared download (memo) | 503 | `export_memo` |
| D23 | POST | `/api/documents/{document_id}/export/zip` | Owner | Optional JSON `ExportZipPayload` | 200 Prepared download (zip) | 409, 503 | `export_zip` |
| D24 | POST | `/api/documents/{document_id}/bundle/pdf` | Owner | Optional JSON `BundlePayload` | 200 Prepared download (bundle PDF) | 400, 409, 503 | `bundle_pdf` |
| D25 | POST | `/api/documents/{document_id}/bundle/summarize` | Owner | Optional JSON `BundlePayload` | 200 Prepared download (bundle Word report) | 400, 409, 503; 422, 503, 500 `{"error"}` | `bundle_summarize` |

The `detail` string behind each 400, 404 and 409 is listed in
[Errors and messages reference](errors-and-messages.md).

| # | Behaviour |
| --- | --- |
| D1 | Streams the upload to `<UPLOAD_FOLDER>/<user_id>/<document_id>.pdf` in 1 MiB chunks, where `user_id` is the account the record goes into. The file is valid when pypdf can count at least one page (`get_pdf_page_count` in `backend/app/services/pdf.py`); the extension and MIME type are not checked. An invalid file is deleted. `original_filename` is the upload name passed through `safe_name` (`backend/app/services/files.py`). The document starts in status `uploaded`; no job is started. Without `owner` (or with the caller's own id) the record is the caller's, and `sha256_duplicate` is true when the caller already has a document with the same SHA-256; it never blocks the upload. With another account's id in `owner`: a non-admin gets 403 `only an admin can upload into another reviewer's records`; an unknown or switched-off account is 404 `reviewer not found`; the record goes into that account (`upload_owner` in `backend/app/api/ownership.py`); and when that account already holds a document with the same SHA-256 the file is deleted and the answer is 409 `{detail, code: "duplicate", duplicates: [{id, page_count}]}` unless `allow_duplicate` is true (`same_file`, `duplicate_conflict`). The `detail` names the reviewer, the newest copy's upload date and its page count, never a file name. `documents.patient_id` is the `patient_id` sent, cleaned to letters and digits upper-case (`clean` in `backend/app/services/patient_ids.py`; 400 when longer than 32), else the one ID the file name carries (`from_filename`: six digits starting 80, seven digits, one letter and five digits, or two letters and four digits; none or two in the name gives none), else null - an upload without one is not refused. `patient_records` is how many OTHER documents, in any account, carry the same ID (`other_records`). The web app no longer sends D1: since 2026-11-26 its one upload, "Upload records", goes through D2b and D2a, also for a record that came as one file. Scripts still use D1. |
| D2 | Reads every file into memory and merges the readable PDFs in upload order (`merge_pdfs` in `backend/app/services/aggregate.py`); unreadable files are skipped. `records` is `[{filename, start, end, pages}]`, one per merged file. Stores the merged PDF like D1, names the document `name` (trimmed, first 512 characters) or `aggregated-records.pdf`, and creates one review row per source file with category `100`, placeholders `-` and `include` set from category 100's default. Source filenames are not stored. Then enqueues a `classify` job with model `GENAI_MODEL`, `requested_by` the caller. `owner` works as on D1 (403 for a non-admin naming another account, 404 for an account that is unknown or switched off); there is no duplicate check, because the merged file is built on the server. The patient ID is the `patient_id` sent (cleaned as on D1), else the one in `name`, else the one every source file name that carries an ID agrees on (`agreed`), else null; `patient_id` and `patient_records` are answered as on D1. |
| D3 | The caller's documents only, newest first, leaving out the ones waiting in the team queue (D3a). An admin may pass `owner` to list that account's documents instead; for anyone else `owner` is ignored (their own list, never an error). Three SQL queries whatever the count. |
| D3a | The team queue (`list_team_queue`, the office's answer of 2026-11-25): every record put together from received files that nobody has taken yet (`documents.team_queue_since` set), whoever uploaded it, for every reviewer, oldest in the queue first; the page orders them by when they are due. `uploaded_by` is the uploader's name, and `uploaded_by_me` whether that is the caller. Any reviewer may delete a record in the queue (D7). Starting Identify on one (D15) takes it. Declared before D4, so `queue` is never read as an id. |
| D4 | `rows` are Editor rows. The Document listing carries `one_entry_per_date` (D13a, D13b) and `patient_id`; `patient_records` is how many OTHER documents, in any account, carry that ID (0 when the record has none). `categories` is `[{id, name}]` for active categories (`catalog.get_category_options`). `doctors` and `letter_types` come from `reporting.DOCTORS` and `reporting.LETTER_TYPES` in `backend/app/services/reporting.py`. `owner` is `{id, name}` of the account that owns the record, so the workbench can say so when an admin has opened another reviewer's record. |
| D5 | Synchronous model call over pages 1 to min(15, page count) (`extract_header` in `backend/app/services/extraction.py`). A field the extraction found overwrites the stored value; a field it did not find keeps the stored value. A covering-letter field `HEADER_PREFILL_FIELDS` names (`attorney_name`, `doctor`, `letter_date`, `pages_received`) is stored only where still empty, never over a typed value (`extraction.prefill_letter_fields()`), and returned as text. The response is the merged, stored view. Nothing is stored on a `PipelineError`. |
| D2a | A record put together from the files it arrived in - the step the office did in Adobe Acrobat (`combine_received_files`; `backend/app/services/received_files.py`). `kinds` holds one of `advocacy_letter`, `declaration`, `medical_index`, `records`, `proof_of_service`, `email`, `envelope` per file (the office's own order); a missing or unknown one is 400 `Choose what each file is.` The last and first name, the patient ID (cleaned as on D1), the date received and `records_from` (one of `defense`, `applicant`, `insurance`, `copy_service`: who sent the records) are required (400 `Enter the patient's last and first name.`, `Enter the patient ID.`, `Enter the date the records were received.`, `Choose who sent the records.`). So are the office's billing sheet's (`backend/app/services/billing_sheet.py`): `visit_type` (`AME`, `QME`, `PQME`, `IME`, `SUPP` or `LATE`; 400 `Choose the type of visit.`), `interpreter` (`yes` or `no`; 400 `Choose whether an interpreter is needed.`) and the appointment date (400 `Enter the appointment date.`) - except for `SUPP`, a supplemental report, and `LATE`, late meds (records that came in too late for the evaluation, shown as "Late Meds"), which have none: a date sent with them is dropped. `review_source` says who reviews the records: `in_house` (also when not sent) or `outside_vendor` (the office's ask, 2026-12-10; anything else is 400 `Choose who reviews the records.`); the billing sheet's title prints it (IN-HOUSE or OUTSIDE VENDOR). For an outside vendor only, `sub_rosa` is how long its sub rosas were, as typed, free text, optional (Levon, 2026-12-11; at most 255 characters, 400 `How long the sub rosas were is at most 255 characters.`); it is printed in the sheet's Sub-rosa box, and dropped for a record reviewed in house. Optional: `doctor` (one of D2e's; 400 `Choose the doctor from the list.`), `claim_numbers` (at most 255 characters; 400 `The claim numbers are at most 255 characters.`), `location`, where the evaluation takes place (at most 255 characters; 400 `The location is at most 255 characters.`), `previous_visit` (`YYYY-MM-DD`; 400 `Enter the previous office visit as a date.`) `declared_pages`, the page count the sender's declaration states (a whole number; 400 `Enter the pages the declaration states as a whole number.`), and - asked at upload since 2026-12-01, the uploader having typed them on the sheet (D6d) after 72 of 79 uploads - `office_count` (a whole number typed over the count worked out from the record; 400 `Enter the office count as a whole number.`), `depo_pages` (one count, or several separated by commas; 400 `Enter the deposition pages as whole numbers, separated by commas when there are several.`) and `discrepancy_reason` (at most 255 characters; 400 `The reason for the discrepancy is at most 255 characters.`), each as on D6d: a count left blank is worked out from the record. `tokens` name the files the caller staged with D2b, in the order to join; a token that is not one of the caller's staged files (another account's, removed, or swept) is 400 `File <n> is no longer on the server. Add it again.` Two staged files with the same content, or one token sent twice, are 400 `File <n> is the same file as file <m>. Remove one of them.` - joined twice, its pages would be reviewed twice. The files are joined with PyMuPDF in the order sent - never re-sorted (the uploader's list keeps the office's order by kind) - and deleted once the record is stored. ONE file is not joined to anything: it is copied as it is, byte for byte, so the record's `sha256` is the file's (the web app sends it as `records`, whatever its first page reads as). A file that is not a PDF with at least one page refuses the whole upload: 400 `File <n> is not a readable PDF. Nothing was uploaded.`, and nothing is stored. The record is named `Last_First-ID-MMDDYYYY.pdf` (the office's own naming; the date is the date received), `patient_first_name`, `patient_last_name` and `patient_id` are the values typed, `received_on` is the date received, `records_from` and the billing sheet's fields are as sent (the doctor is the header's own `doctor`), and `received_parts` is `[{kind, start, end, sha256}]` per file in order - `parts` in the answer; `sha256` is the staged file's fingerprint, so a later upload of the same file is recognised (D2b). The document starts in status `uploaded` and its pages are queued for reading as on D1; no job starts, unlike D2. It goes into the TEAM QUEUE (`team_queue_since` set, `in_team_queue` true in the answer, the audit row says "to the team queue"): it belongs to nobody until a reviewer starts Identify on it (D15), and every reviewer sees it (D3a) and may open it; its `user_id` is the uploader's meanwhile, and it is not in the uploader's own list (D3). With `owner` (an admin naming a reviewer) it goes into that account instead and not into the queue. A record for an OUTSIDE VENDOR (`review_source` `outside_vendor`) never goes into the queue: it is put together and its billing sheet made here, but nobody in house reviews it, so it stays in the uploader's own records (D3; `owner`'s with `owner`), and no other reviewer sees it; the answer says `outside_vendor` true and the audit row "outside vendor". Its uploader may delete it (D7), as any owner. `owner` works as on D1. Nothing is refused for a file some record already holds: D2b warned when it was added, and the uploader chose to go on; the audit row counts such files. Identify keeps the typed name (it fills the name only on a record without `received_on`). |
| D2b | One of the files a record arrived in, sent by the upload dialog as soon as it is added, so each file reaches the server - and the proxy's upload limit - on its own (`stage_received_file`). It is streamed in 1 MiB chunks into the CALLER's staging folder, `<UPLOAD_FOLDER>/<user_id>/staged/<token>.pdf` (the token is 32 random URL-safe characters, never the file's name); a scanned image - JPEG, PNG, TIFF (every page of a multi-page one), GIF or BMP - becomes a PDF of its pages (`received_files.make_pdf`). Its pages are counted and its first page is read - the PDF's own text, else one OCR pass of that page - and the `extract` stage's model says what kind of file it is (`received_files.read_kind`; [Model calls by stage](model-calls-by-stage.md#extract-what-a-received-file-is)). `check` is true when the model was not certain, or gave no usable answer within `received_files.KIND_WAIT_SECONDS` (15; the model server off, slow or busy, a refusal) and the keyword rules (`guess_kind`) guessed instead; `sha256` is the file's fingerprint as received, which lets the dialog name a file added twice. `uploaded_before` lists the records that already hold the file, in ANY account or the team queue, newest first, at most five (`_uploaded_before`, `uploaded_anywhere` in `backend/app/api/ownership.py`): a record holds it when it IS the file (`documents.sha256`), or when the file is one of those it was put together from (each `received_parts` entry keeps its file's `sha256`, from 2026-11-26 on - an older combined record cannot be matched by its files). Each is `{uploaded_at, pages, in_team_queue, yours, reviewer, part_of_record}`: when it was uploaded (UTC, with its offset), its pages, whether it waits in the team queue, whether it is the caller's own, the name of the reviewer who has it, and whether the file is only one of several the record was put together from - never a file name. The fingerprint compared is the staged PDF's: the file as received for a PDF, which is kept as it is; the PDF made of its pages for a scanned image. Nothing is refused: the dialog warns, and the uploader decides. No file is 400 `no PDFs uploaded`; a PDF that needs a password is 400 `This PDF needs a password to open. Save it without the password and add it again.`; anything else that is not a readable PDF or image is 400 `This file is not a readable PDF or image.`; neither is kept. First, every account's staged files older than `received_files.STAGED_HOURS` (6) are deleted; the API sweeps them at startup too. No audit row: nothing is a record until D2a. Nothing about the file is logged; when the model gives no answer, only the exception's type is. |
| D2c | Deletes the caller's staged file `token` (the uploader removed it from the list, or closed the dialog without making a record). Only the caller's own staging folder is looked in; a token that is unknown, already used or swept answers the same. |
| D2e | The doctors the upload form offers - the header's own list (`reporting.DOCTORS`, the same list D4 sends as `doctors`), for a dialog that has no record yet. |
| D2d | A PNG of the first page of the caller's staged file `token`, 600 pixels wide and at most 1,000 high whatever size the page declares (`received_files.first_page_png`), sent with `Cache-Control: no-store`; the upload dialog shows it so the uploader can confirm each file's kind against its page. Another account's token, or one removed or swept, is 404 `not found`. |
| D6 | Writes all nine header fields; a field missing from the body is stored as empty. `letter_type` outside `advocacy`, `interrogatory`, `none` is stored as empty. `pages_received` is stored as a positive integer, or null when blank, non-numeric or not positive - and null when it equals the office count the uploader typed (`Document.office_pages`), which the header shows when nobody typed a number: the header saves itself whole, and stored as typed that count would stop following a later correction (D6d, D6f). The audit row's `changed` compares the values the header shows (`_typed_pages_received`, `_header_value`). |
| D6a | The reviewer's Completed mark on the records list (a reviewer asked for it on 2026-11-05, like Outlook's "Categorize"). `completed: true` stamps `documents.completed_at` when it is not already set, so marking again keeps the first date; `false` clears it. Nothing else about the record changes, and no job, export or edit sets or clears the mark. |
| D6c | The record's billing sheet, for the billing sheet dialog: the fields typed at D2a (the location among them) as strings (`""` for unset; `interpreter` `yes`, `no` or `""`; dates `YYYY-MM-DD`), `records_from`, `received_on`, `discrepancy_reason`, the counts typed over the worked-out ones (`office_count`, `depo_pages`; `""` for none), `counted` `{office, depo}` - the office count (every page received but the internal email and the envelope, a condensed deposition sheet counting four) and the deposition pages (testimony only, found from the stored page text; `billing_sheet.reading`); the office count is always there, the deposition pages are null while `pages_unread` of the `pages_counted` pages wait to be read, `doctors` (D2e's list), `outside_vendor` (whether an outside vendor reviews the record) and `sub_rosa` (how long its sub rosas were, `""` for none). Read-only: no audit row. |
| D6e | What was given when the record was uploaded, for Edit upload (the office's ask, 2026-11-30; `get_upload`, `_upload_response`): every D2a field as the form sends it (`last_name`, `first_name`, `patient_id`, `date_received`, `records_from`, `visit_type`, `appointment_date`, `doctor`, `interpreter`, `claim_numbers`, `location`, `previous_visit`, `declared_pages`, `office_count`, `depo_pages`, `discrepancy_reason`, `review_source` - `in_house` or `outside_vendor`, in house for any other value stored -, `sub_rosa`; `""` for unset, `interpreter` `yes`, `no` or `""`, dates `YYYY-MM-DD`), `files` - the files the record was put together from, in their order, each `{part, kind, start, end, pages, sha256}` (`part` is the index D6f sends back to keep it; a record stored without the list is one file of medical records) -, `files_version` (the record's `sha256`, which a change of files is checked against), `files_locked` (whether the files can no longer change: a job under way on the record, or identification has left machine rows, reviewer rows or summaries - `upload_edit.files_locked`) and `doctors` (D2e's list, and the record's own doctor if it is no longer on it). Only the record's owner - the uploader while it waits in the team queue, the reviewer who took it after - and admins may edit it (`_upload_to_edit`): another reviewer, who may open a record in the queue, gets 404 `not found`. A record not made with D2a (no `received_on`) is 409 `Only a record made with Upload records can be edited this way.` Read-only: no audit row. |
| D6f | Changes what was given at upload (`set_upload`; `backend/app/services/upload_edit.py`). Every field is checked as on D2a, with the same 400s in the same order (a doctor already stored that is not on today's list is kept); `office_count`, `depo_pages` and `discrepancy_reason` NOT SENT (null) stay as they are - a page opened before they were asked here leaves the counts typed on the sheet alone -, while `""` clears them (a count going back to the worked-out one); `review_source` NOT SENT stays as it is too (`""` is in house), and so does `sub_rosa` (cleared when the record ends up reviewed in house). Changing it moves the record: to `outside_vendor`, a record waiting in the team queue leaves it for its uploader's own records (`user_id` is the uploader's while it waits); to `in_house`, a record nobody has started and nobody placed goes back into the queue at its upload time (`team_queue.join_queue`, the rule of `python -m app.cli queue unstarted`) - one already started stays with its reviewer. The record is named again from them (`Last_First-ID-MMDDYYYY.pdf`), the patient's name is the header's own, and a changed patient ID re-reads which summaries earlier reviews covered (as on D6b). The fields change at once, even while a job runs. `files` is the record's files in their new order, each `{part, kind}` (one of its own, by D6e's index) or `{token, kind}` (one added now, staged with D2b); omitted, they stay. Unchanged files change nothing; only the kinds changed rewrite `received_parts` and leave the PDF as it is. Anything else - a file moved, added or removed - rebuilds the record's PDF FROM ITS OWN FILE (`upload_edit.rebuild`: each of its files is a page range of it, copied with PyMuPDF; a record left with one file added now is that file as it is) under a new name beside it, with the record's row locked: the text of every page already read moves with its file (`upload_edit.move_page_texts`), a removed file's pages lose theirs, `stored_path`, `sha256`, `page_count` and `received_parts` (each part keeping its fingerprint) change, the previous file and the staged files are deleted, and the reading of the pages added is queued as at upload. A reading already under way stores nothing more once the file changed (`page_text._still_reads`). A change of files is refused once identification has started (409 `The files can no longer be changed: identification has started on this record. Everything else can.`), when `files_version` is not the record's file or a `part` is not one of its files (409 `This record's files were changed a moment ago. Close this and open Edit upload again.`), for no file (400 `A record needs at least one file.`), a kind not one of D2a's (400 `Choose what each file is.`), a token no longer staged (400 `File <n> is no longer on the server. Add it again.`), the same file twice - one of the record's twice, or a file added that the record already holds (400 `File <n> is the same file as file <m>. Remove one of them.`) - and an added file that is not a readable PDF (400 `File <n> is not a readable PDF. Nothing was changed.`). A 400 or 409 changes nothing. Who may edit: as D6e. Answers as D6e, plus `page_count`, `rebuilt` (whether the PDF was put together again), `in_team_queue` and `patient_records`. |
| D6g | A PNG of the first page of the record's file `part` (D6e's index), 600 pixels wide and at most 1,000 high, as D2d shows a file just added (`received_files.page_png`), with `Cache-Control: no-store`. A `part` the record does not have is 404 `not found`. Who may see it: as D6e. |
| D6d | Edits the billing sheet: every `BillingPayload` field, each checked as on D2a but none required (`""` clears it), plus `records_from` (400 `Choose who sent the records.`), `discrepancy_reason` (at most 255 characters; 400 `The reason for the discrepancy is at most 255 characters.`) and the two counts typed over the worked-out ones (`""` goes back to the worked-out count): the office count a whole number (400 `Enter the office count as a whole number.`), the deposition pages one whole number or several separated by commas, one per deposition (the office's answer of 2026-11-25), stored and answered the way the sheet prints them, `120, 85` - empty pieces dropped, leading zeros gone (400 `Enter the deposition pages as whole numbers, separated by commas when there are several.` for anything else or more than 255 characters). `SUPP` and `LATE` drop the appointment date. A doctor already stored that is not on today's list is kept. `sub_rosa` (an outside vendor's record only; at most 255 characters, as on D2a) stays as it is when not sent (null). A 400 changes nothing. Allowed while a job runs (it touches no row). Answers as D6c. |
| D6b | Sets `documents.patient_id` by hand, for a record whose file name carried none or the wrong one: cleaned as on D1, an empty string clears it, and a value longer than 32 is 400 with the stored ID unchanged. Allowed while a job runs (it touches no row). Its own route, not a `HeaderPayload` field: the header saves itself and an older client clears a field it does not know, which would blank the ID. An unchanged value writes no audit row. A changed ID re-reads which of the record's summaries the patient's records first summarized earlier already covered (`previous_reviews.mark_reviewed_before`, best effort). |
| D7 | Only the owner may delete, even an admin (404, as for someone else's record): an admin can open and fix another reviewer's record, but deleting is not fixing. A record waiting in the TEAM QUEUE is the exception: it belongs to nobody yet, so any reviewer may delete it, not only its uploader (Levon, 2026-12-14); the audit row's detail then says `from the team queue, uploaded by user <id>`. Asked with the record's row locked, so a delete and a take (D15) pressed at once cannot both go through: once taken, the record is its taker's to delete. Refused while the document has an active job. Deletes the document with its jobs, review rows, summaries and page texts (ORM cascade), commits, then removes the stored PDF (a failure is logged, not returned). Prepared export files of the document are not touched; they are deleted when their token expires. |
| D8 | Serves the stored PDF with no `Content-Disposition` header, so the browser shows it inline, and with `Cache-Control: no-store`, so no browser or proxy cache keeps a copy of the patient record. |
| D8b | The billing sheet as a one-page PDF (`billing_sheet.render`, after the office's own form: the top part filled, the sender's row of the party table, the billing codes printed blank for billing), named `<record name> Billing Sheet.pdf` after `original_filename`, with `Cache-Control: no-store`. It never waits for the record's pages to be read: a deposition count not known yet and not typed (D6d) prints blank. It does not stamp `downloaded_at`. |
| D8a | The same stored file - the record as received; for a D2a record, the joined file - as an attachment named after `original_filename` (`.pdf` added when missing), with `Cache-Control: no-store`, for the office's backup of the records as received. Nothing of the review is in it, so it does not stamp `downloaded_at`. A D2a record (one with `received_on`) reviewed in house starts with its billing sheet: page 1 is D8b's sheet as it stands at the download, then the joined file, whose bytes are kept as they are (the sheet is an incremental update after them, `billing_sheet.put_on_top`). The stored file never holds the sheet; the copy is built in the user's download folder (`downloads.built_path`) and deleted once sent. Like D8b it never waits for the record's pages to be read. A record an outside vendor reviews (`review_source` `outside_vendor`, 2026-12-11) has no sheet on top: it is the stored file as it is, and its sheet is downloaded on its own (D8b). |
| D9 | `job` is the progress of the newest job of any kind, or null. When that job is not a summarize job, its `attention` is replaced by the newest summarize job's `attention`. `unreviewed_duplicate_groups` counts clusters with two or more included members and no dismissed member (advisory only). |
| D10 | `clusters` holds groups of two or more rows, members sorted oldest date first. `job` is the newest dedup job's progress, or null. `checked` is true when any dedup job for the document has state `done`. `stale` is true when checked and an included row has no stored `source_text`. `unreadable` counts included rows whose stored text is blank (0 when not checked). `checked` and `stale` come from `duplicate_check_state`, the same function the summarize gate uses. |
| D11 | `fresh: true` first clears `source_text` on every row of the document, so the run re-reads the pages. Enqueues a `dedup` job with model `CLASSIFY_MODEL`. Nothing else starts a dedup job. A job that completes replaces the groups and clears every earlier answer (`dupe_primary`, `dupe_dismissed`) on every row, so each group it finds needs review; `include` is untouched. |
| D12 | `group` is an integer. An unknown group is a 404, checked before the active-job 409. `keep_one`: row `primary_idx` becomes the kept copy and every other member is excluded; the kept copy is included only if any member was included before. `keep_another`: row `idx` is kept as well, with the existing kept copies' inclusion; 400 when no copy is kept yet. `unkeep`: row `idx` stops being kept and is excluded; 400 when it is the last kept copy or not kept. `dismiss`: every member gets `dupe_dismissed = true`, `dupe_primary = false`. `remove_member`: row `idx` leaves the cluster and its `include` is reset to its category's default; if fewer than two members remain, the cluster is dissolved the same way. |
| D13 | Refused while a job is active. Validates with `validate_rows` (`backend/app/services/rows.py`), then deletes every review row and inserts the submitted ones in order. `source_text`, the duplicate fields and `method` carry over only to a row with an unchanged `(start, end)`; the client's `method` is ignored. A removed or changed range clears `dupe_dismissed` on the rest of its cluster. `reopened` is true when the document was `done` or `needs_attention`, the edit left a summary without a matching row or an included row without a summary, and the status was set back to `reviewing`. |
| D13a | "One entry per date", for a Kaiser or hospital record. Refused while a job is active; validates `rows` (the editor's current rows) with `validate_rows`, then applies `merge_by_date` (`backend/app/services/date_entries.py`): each run of neighbouring rows sharing a known date becomes one row - category 1, titled from its first ticked piece that is not an RFA or a work status, ticked when any piece was; a run of General rows only stays General; an RFA or a work status that opens a run stays its own row - while a diagnostic study (category 3), an operative report (category 8), a lab result (category 14) and an allergy or immunization row stay as they are and break a run, and every category-14 row is unticked. Sets `documents.one_entry_per_date`, so the export folds the record's same-date entries by date. The rows are stored as D13 stores them; the rows, the flag and the audit row are one commit. `rows` in the answer are Editor rows. |
| D13b | Clears `documents.one_entry_per_date`; the rows are not touched. |
| D14 | 404 unless job `{job_id}` belongs to this document. A job that is no longer `queued`, `running` or `paused` gets 200 with its progress and nothing changes (no audit row). Otherwise sets `cancel_requested`, publishes the Redis cancel flag, and with `force: true` also sends RQ `send_stop_job_command`; a failed stop command is logged, not returned. A job RQ has lost, or holds as terminal (its work-horse was killed), is then finalized at once as `cancelled`, the document set to `STATUS_ON_CANCEL[kind]`, and the response carries that state. `graceSeconds` is `JOB_CANCEL_GRACE_SECONDS`. |
| D15 | Enqueues a `segment` job with model `GENAI_MODEL`. `fresh` is accepted and has no effect. On a record waiting in the team queue it first TAKES the record (`_take_from_team_queue`): `user_id` becomes the caller's and `team_queue_since` NULL, in one UPDATE that matches only while the record still waits, so the job runs in the caller's lane and of two reviewers pressing at once the first wins; the second gets 409 `<name> has just taken this record from the team queue. Refresh the page.` (audit `team_queue.take`, detail `uploaded by user <id>`). Once taken, the record is closed to the others like any other reviewer's (404). |
| D16 | Steps in order: (1) when `rows` is sent, 409 if a job is active, then validate and store them as D13 and audit `rows.edit`; (2) 400 if no row is included; (3) duplicate-check gate: 409 unless a completed, non-stale duplicate check covers the rows, or `skip_duplicate_check` is true, in which case a skip over a missing or stale check is audited; (4) `fresh: true` deletes every summary of the document, reviewer edits included; (5) enqueues a `summarize` job with `model`, or `Settings.model_for("body")` when absent. |
| D17 | Summaries in `idx` order. |
| D18 | 404 when no summary has this `idx`. When `category` is sent it is written to the review row whose `(start, end)` equals the summary's range, before any other field: 409 while any job is active, 409 when no row has that range, 400 when the category is not active, no change when it already matches. Then 409 while a summarize job is active. `summaryTitle` is stored in `edited_title` (first 512 characters), `summaryDate` in `edited_date` (first 16), `summaryText` in `edited_text`; the model output is kept. `excluded` sets whether the summary ships in exports. Only fields present in the body are applied. |
| D19 | Synchronous. 409 while any job is active. Re-summarizes one summary from the live review row with the same range, or from the summary's own snapshot when no row matches, using the current prompt of that category and `model` or `Settings.model_for("body")`. Reuses the row's stored `source_text` when it is not blank. Replaces the model output, verification fields, flags and provenance columns, and clears the reviewer's edits. A row of several visits is re-drafted whole: every summary of the row is rewritten, and a re-draft that finds more or fewer visits adds or deletes summaries and renumbers the `idx` of those after them. Returns the row's first visit. |
| D20 to D23 | Build the file synchronously, write the audit row, then park the file and answer with a Prepared download (`_offer_download`); the browser fetches it with D26. D20, D21 and D23 answer 409 when every summary is excluded or none exists while a document is ticked for summary; with every document unticked they export the review with no entries, saying the documents received contain no pertinent medical records (`_nothing_to_review`); D22 does not need summaries. D23 holds the Word MRR, linked PDF, memo and one bundle PDF for each `bundles` entry that matches a row; an entry matching nothing is left out. File contents and names: [Export formats reference](export-formats.md). D20, D21 and D23 - the exports that carry the summaries - also stamp `documents.downloaded_at` (`_note_download`), which the records list shows; the memo (D22) does not. |
| D24 | Combines the pages of the rows whose category is in `categories` into one PDF, with a cover list when `coverHeading` is set. No model calls. |
| D25 | Synchronous model calls for each matched row, then a Word report. 409 when more rows match than `BUNDLE_SUMMARIZE_CAP` (default 40). Model is `model` or `Settings.model_for("body")`. |

## Downloads router

| # | Method | Path | Auth | Request | Success | Other statuses | Audit |
| --- | --- | --- | --- | --- | --- | --- | --- |
| D26 | GET | `/api/documents/{document_id}/downloads/{token}` | Owner | none | 200 file as attachment; 206 for a `Range` request | 404, 503 | `download` |
| D27 | GET | `/api/documents/{document_id}/downloads/{token}/status` | Owner | none | 200 `{state, size}` | 404, 503 | none |

| # | Behaviour |
| --- | --- |
| D26 | Answers 404 `not found` unless the token is 43 characters of `[A-Za-z0-9_-]`, its Redis record exists, it was made by this user for this document, and the file is on disk (`lookup` in `backend/app/services/downloads.py`). Response headers: `Content-Disposition: attachment; filename="<name>"`, `Cache-Control: no-store`, `X-Accel-Buffering: no`, and `Content-Length`. The file can be fetched again until the token expires (`DOWNLOAD_TTL_SECONDS`, default 300). Each GET that sends the file updates the delivery record and writes one log line. 503 `Downloads are unavailable right now. Please try again.` when Redis cannot be reached. |
| D27 | Reads the delivery record (kept `DOWNLOAD_WATCH_SECONDS`, default 900). Same 404 and 503 rules as D26. |

`state` values of D27 (`delivery_status` in `backend/app/services/downloads.py`):

| State | Meaning |
| --- | --- |
| `complete` | The whole file has been sent from its first byte (the API handed over the last byte). |
| `downloading` | A GET is sending the file now. |
| `interrupted` | A GET ran and the file has not been sent whole. |
| `expired` | No GET came and the link has expired. |
| `waiting` | No GET yet and the link is still valid. |

## Admin router

Every admin route also depends on `current_superuser` (`router` in `backend/app/api/admin.py`), in
addition to the gate's 403 for `/api/admin` paths.

| # | Method | Path | Auth | Request | Success | Other statuses | Audit |
| --- | --- | --- | --- | --- | --- | --- | --- |
| A1 | GET | `/api/admin/whoami` | Admin | none | 200 `{email, is_admin}` | none | none |
| A2 | GET | `/api/admin/categories` | Admin | none | 200 array of Admin category | none | none |
| A3 | POST | `/api/admin/categories` | Admin | JSON `CategoryCreate` | 201 Admin category | 400 | `category.create` |
| A4 | PATCH | `/api/admin/categories/{category_id}` | Admin | JSON `CategoryUpdate` | 200 Admin category | 400, 404, 409 | `category.update` |
| A5 | GET | `/api/admin/prompts/{category_id}` | Admin | none | 200 `{category_id, text, effective_text, builtin_text, custom}` | none | none |
| A6 | PUT | `/api/admin/prompts/{category_id}` | Admin | JSON `PromptPut` | 200 `{category_id, text, custom: true}` | 400, 404 | `prompt.update` |
| A7 | DELETE | `/api/admin/prompts/{category_id}` | Admin | none | 200 `{category_id, text: null, effective_text, custom: false}` | 404 | `prompt.revert` |
| A8 | POST | `/api/admin/reprocess/{document_id}` | Admin | none | 200 `{"ok": true}` | 400, 404, 409, 503 | `reprocess` |
| A9 | GET | `/api/admin/users` | Admin | none | 200 array of `{id, name, email}` | none | none |
| A10 | POST | `/api/admin/documents/{document_id}/assign` | Admin | JSON `AssignPayload` | 200 `{id, owner: {id, name}}` | 404, 409 | `assign` |

| # | Behaviour |
| --- | --- |
| A2 | Every category, active or not, sorted by numeric id (`catalog.get_categories`). When the `categories` table is empty the built-in constants are listed. Never writes. |
| A3 | `id` must be all digits after trimming and `name` non-empty after trimming. When the `categories` table is empty, writes the built-in categories to it first (`seed_categories` in `backend/app/services/seed_catalog.py`); then refuses an id that already exists. Commits, bumps the catalog revision (`catalog.bump_revision`), audits. |
| A4 | Writes the built-ins first when the table is empty (as A3), then 404 for an unknown id. Applies only the fields present in the body; `id` cannot change. An empty `name` is a 400 and wins over the 409. Setting `active` to false is refused with 409 while any review row, of any owner, uses the category. Commits, bumps the revision, audits. |
| A5 | Accepts any `category_id`. `text` is the custom prompt row or null; `effective_text` is what summaries use now (`catalog.get_prompt`); `builtin_text` is what a revert would restore; `custom` says whether a custom row exists. |
| A6 | Writes the built-ins first when the table is empty (as A3), then 404 for an unknown category. The text is trimmed and must not be empty. Creates the custom row with revision 1, or replaces its text and adds 1 to its revision. Bumps the catalog revision, audits. |
| A7 | Deletes the custom prompt row, so the category resolves its prompt from code again. Bumps the catalog revision, audits. |
| A9 | The active accounts, ordered by name then email, for the records page's "Show records for" choice. Switched-off accounts are left out. Id, name and email only. |
| A10 | Moves the record into the active account `owner` (`assign_document`). 404 for an unknown record or an account that is unknown or switched off (`reviewer not found`). Assigning a record to its current owner changes nothing and writes no audit row - unless it waits in the team queue, where the uploader's id only stands in: assigning it to anyone, its uploader included, takes it out of the queue (audit detail `team queue -> <id>`). 409 while a job is queued or running on the record. When the account already holds another document with the same SHA-256 the answer is 409 with `code: "duplicate"`, as on D1, unless `allow_duplicate` is true. The PDF is not moved: `stored_path` is the whole path. Later jobs for the record run in the new owner's queue lane. |
| A8 | Acts on any owner's document (no ownership check). 400 when no review row is included. Enqueues a `summarize` job with `Settings.model_for("body")` and without clearing summaries; the summarize worker keeps every summary whose `(start, end, category)` still matches an included row and summarizes only the rows without one (`_reconcile_summaries` in `backend/app/worker/tasks.py`). The duplicate-check gate of D16 is not applied. |

## Request bodies

### Auth and users (`backend/app/auth/schemas.py`, FastAPI-Users `schemas`)

| Schema | Field | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| Login form | `username` | string | required | The account email. |
| Login form | `password` | string | required | |
| `UserCreate` | `email` | email string | required | |
| `UserCreate` | `password` | string | required | Checked by `UserManager.validate_password`. |
| `UserCreate` | `name` | string | required | Display name; the reviewer name printed in exports. |
| `UserCreate` | `is_active`, `is_superuser`, `is_verified` | boolean | true, false, false | Ignored by the register route. |
| `UserUpdate` | `email` | email string | absent | |
| `UserUpdate` | `password` | string | absent | Validated and hashed. |
| `UserUpdate` | `name` | string | absent | |
| `UserUpdate` | `is_active`, `is_superuser`, `is_verified` | boolean | absent | Applied only by `PATCH /api/users/{id}`. |

### Documents (`backend/app/schemas/documents.py`)

| Schema | Field | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `RowsPayload` | `rows` | array of row objects | `[]` | Validated by `validate_rows`, not by Pydantic. |
| `SummarizeStartPayload` | `rows` | array of row objects or null | null | When present, stored first as in D13. |
| `SummarizeStartPayload` | `model` | string or null | null | Overrides the default summarize model. |
| `SummarizeStartPayload` | `fresh` | boolean | false | Delete all summaries before the run. |
| `SummarizeStartPayload` | `skip_duplicate_check` | boolean | false | Pass the duplicate-check gate; audited. |
| `SummaryEditPayload` | `summaryTitle`, `summaryDate`, `summaryText` | string | absent | Only present fields are written. |
| `SummaryEditPayload` | `excluded` | boolean | absent | |
| `SummaryEditPayload` | `category` | string | absent | Written to the review row, not the summary. |
| `CancelPayload` | `force` | boolean | false | Also kill the RQ work-horse. |
| `DedupStartPayload` | `fresh` | boolean | false | Clear stored `source_text` first. |
| `SegmentStartPayload` | `fresh` | boolean | false | No effect in the current code. |
| `ResummarizePayload` | `model` | string or null | null | |
| `ExportPayload` | `patientName`, `patientdob`, `QMEorAME`, `lawfirm` | string | `""` | Printed in the deliverable. |
| `ExportPayload` | `includePageNumbers` | boolean | false | Append `(Pages X-Y)` to each entry title. |
| `ExportZipPayload` | all `ExportPayload` fields | | | |
| `ExportZipPayload` | `bundles` | array of `ZipBundle` | `[]` | |
| `ZipBundle` | `label` | string or null | null | |
| `ZipBundle` | `categories` | array | `[]` | Category ids; an empty or unmatched entry is left out of the zip. |
| `ZipBundle` | `coverHeading` | string or null | null | Adds a cover list page when set. |
| `ZipBundle` | `downloadName` | string or null | null | Name of the member file. |
| `BundlePayload` | `categories` | array | `[]` | Must be non-empty (400). |
| `BundlePayload` | `label`, `coverHeading`, `downloadName` | string or null | null | As `ZipBundle`. |
| `BundlePayload` | `model` | string or null | null | Used by D25 only. |
| `BundlePayload` | `patientName`, `patientdob`, `QMEorAME`, `lawfirm` | string | `""` | |
| `HeaderPayload` | `patient_first_name`, `patient_last_name`, `patient_dob`, `law_firm`, `attorney_name`, `doctor`, `letter_type`, `letter_date`, `pages_received` | string | `""` | `pages_received` is a string on the wire; see D6. |
| `CompletedPayload` | `completed` | boolean | required | Set or clear the mark; see D6a. |
| `PatientIdPayload` | `patient_id` | string | `""` | The patient's ID; `""` clears it. See D6b. |
| `BillingPayload` | `visit_type`, `appointment_date`, `doctor`, `interpreter`, `claim_numbers`, `location`, `previous_visit`, `declared_pages`, `discrepancy_reason`, `records_from`, `office_count`, `depo_pages` | string | `""` | The billing sheet as typed; `""` clears a field. See D6d. |
| `BillingPayload` | `sub_rosa` | string, or null | null | How long an outside vendor's sub rosas were, as typed; null leaves it as it is, `""` clears it. See D6d. |
| `UploadEditPayload` | `last_name`, `first_name`, `patient_id`, `date_received`, `records_from`, `visit_type`, `appointment_date`, `doctor`, `interpreter`, `claim_numbers`, `location`, `previous_visit`, `declared_pages`, `files_version` | string | `""` | What was given at upload, as typed: the fields of D2a, checked as there. See D6f. |
| `UploadEditPayload` | `office_count`, `depo_pages`, `discrepancy_reason` | string, or null | null | The billing sheet's counts and the reason they differ, as typed; null leaves them as they are, `""` clears them. See D6f. |
| `UploadEditPayload` | `review_source` | string, or null | null | Who reviews the records, `in_house` or `outside_vendor`; null leaves it as it is, `""` is in house. See D6f. |
| `UploadEditPayload` | `sub_rosa` | string, or null | null | How long an outside vendor's sub rosas were, as typed; null leaves it as it is, `""` clears it, and a record reviewed in house keeps none. See D6f. |
| `UploadEditPayload` | `files` | list of `UploadEditFile`, or null | null | The record's files in their new order; null leaves them as they are. See D6f. |
| `UploadEditFile` | `part` | integer or null | null | One of the record's own files, by D6e's index. |
| `UploadEditFile` | `token` | string or null | null | A file added now, staged with D2b. |
| `UploadEditFile` | `kind` | string | `""` | What the file is (D2a's kinds). |
| `DuplicateResolvePayload` | `action` | string | required | `keep_one`, `keep_another`, `unkeep`, `dismiss` or `remove_member`. |
| `DuplicateResolvePayload` | `primary_idx` | integer or null | null | Used by `keep_one`. |
| `DuplicateResolvePayload` | `idx` | integer or null | null | Used by `keep_another`, `unkeep` and `remove_member`. |

Row object (items of `rows` in D13 and D16):

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `start`, `end` | integer, or a string or float holding a whole number | required | `1 <= start <= end <= page_count`; rows ascending and non-overlapping; gaps allowed. |
| `category` | string | required | Id of an active category. |
| `title`, `date`, `injury_date`, `flag` | string | `-` | |
| `suggest_merge` | boolean | false | |
| `include` | boolean | true | Whether the row is summarized. |
| `method`, `source_text`, `dupe_group`, `dupe_primary`, `dupe_dismissed` | any | ignored | Server-owned; carried over for an unchanged `(start, end)`. |

### Admin (`backend/app/schemas/admin.py`)

| Schema | Field | Type | Default | Notes |
| --- | --- | --- | --- | --- |
| `CategoryCreate` | `id` | string | required | Digits only; immutable once created. |
| `CategoryCreate` | `name` | string | required | Non-empty after trimming. |
| `CategoryCreate` | `description` | string | `""` | |
| `CategoryCreate` | `examples` | array | `[]` | |
| `CategoryCreate` | `active`, `auto_assign`, `summarize_default` | boolean | true | |
| `CategoryUpdate` | `name`, `description`, `examples`, `active`, `auto_assign`, `summarize_default` | as `CategoryCreate`, or null | absent | Only present fields are applied. No `id`. |
| `PromptPut` | `text` | string | `""` | Must be non-empty after trimming. |
| `AssignPayload` | `owner` | int | required | The account the record moves to. |
| `AssignPayload` | `allow_duplicate` | bool | `false` | Assign even when that account already holds the same file. |

## Response shapes

| Shape | Fields | Built by |
| --- | --- | --- |
| `UserRead` | `id`, `email`, `is_active`, `is_superuser`, `is_verified`, `name` | `backend/app/auth/schemas.py` |
| Document listing | `id`, `original_filename`, `page_count`, `status`, `created_at`, `updated_at`, `active_job` (Job progress or null), `patient_first_name`, `patient_last_name`, `patient_name`, `patient_dob`, `patient_id` (`""` when none), `law_firm`, `attorney_name`, `doctor`, `letter_type`, `letter_date`, `pages_received` (integer, or `""` when unset: as typed, else the office count the uploader typed - `Document.letter_pages_received`), `one_entry_per_date`, `completed_at` and `downloaded_at` (UTC ISO timestamps, or null), `received_on` and `appointment_date` (`YYYY-MM-DD`, or `""`), `records_from` (`""` when none), `received_parts` (`[{kind, start, end}]`, `[]` for a record uploaded as one PDF), `visit_type` (`""` when none) and `due_on` (`YYYY-MM-DD`, or `""`: when the report is due - the appointment date, or 40 days after `received_on` for `SUPP` and `LATE`; `Document.due_on()`) | `Document.listing()` |
| Editor row | `start`, `end`, `category`, `title`, `date`, `injury_date`, `flag`, `suggest_merge`, `include`, `dupe_group`, `dupe_primary`, `dupe_dismissed`, `source_text`, `ruled_paperwork`, `method`, `merged_pieces` on a row an automatic merge made (one visit's pieces, `AUTO_MERGE_VISIT_PIECES`, or a QME/AME evaluation's, `AUTO_MERGE_EVALUATION_PIECES`) whose pages still match its pieces, `left_out_of_export: true` on a row whose summaries were all left out of the export on the Summaries tab (read-only, for the bundle pages), and `category_check: {reason, category}` on a row whose category needs a look (`visit_title`, `model_category`, `no_findings` or `blank_pages`, and the category it was worked out for; read-only, for the "Needs a look" filter) | `ReviewRow.as_row()` plus `_editor_row` and `_editor_rows` in `backend/app/api/documents.py`, `category_checks` in `backend/app/services/row_checks.py` |
| Job progress | `id`, `kind`, `state`, `stage`, `current`, `total`, `error`, `attention` | `Job.progress()` |
| Duplicate cluster | `group`, `dismissed`, `similarity`, `rows` of `{idx, title, date, pages: {start, end}, include, primary}` | `get_duplicates` |
| Summary | `idx`, `summaryTitle`, `summaryDate`, `summaryText`, `manualCheck`, `manualCheckReason` (why the manual check is set: `evaluator_report`, `work_status`, `identification` or `cut_short`; null without one - `app.models.manual_check_reason`), `pageChecks` (a list of `hard_to_read`, `pages_missing`, `like_flagged`; empty when nothing or not checked), `excluded`, `edited`, `verified`, `verifyIssues`, `verifyChanged`, `verifyKeptRaw`, `verifyFailed`, `originalText` (the model's own body when the audit rewrote it, else null), `reviewedBefore` (UTC ISO timestamp or null), `row` (`{start, end, category}`), `rowCategoryLive`, `rowMissing`, `rowMethodLive` | `Summary.listing()` plus `_summary_response` |
| Admin category | `id`, `name`, `description`, `examples`, `active`, `auto_assign`, `summarize_default`, `has_summary_prompt` | `Category.listing()` plus `_category_payload` in `backend/app/api/admin.py` |
| Prepared download | `token`, `filename`, `size` (bytes), `url` (`/api/documents/<document_id>/downloads/<token>`) | `prepare` in `backend/app/services/downloads.py` |

Job `kind`, Job `state` and Document `status` values:
[Job and document states reference](job-and-document-states.md).

## Audit actions

Each row is written to `audit_log` (`audit` in `backend/app/services/audit.py`) with the user id,
the action, the document id where there is one, and `detail`.

| Action | Written by | `detail` |
| --- | --- | --- |
| `upload` | D1 | `for user <id>` when an admin uploaded into another account, else none |
| `aggregate_upload` | D2 | `for user <id>` when an admin uploaded into another account, else none |
| `combine_upload` | D2a | `<n> files` (`1 file` for one), plus `, <k> uploaded before` when k of the files were already in a record, `, for user <id>` when an admin uploaded into another account, `, to the team queue` when it went there, and `, outside vendor` for a record an outside vendor reviews |
| `delete` | D7 | none |
| `view_record` | D4, only when an admin opens a record they do not own | none |
| `header.extract` | D5 | `filled=<field names>` (names only, never values) |
| `header.edit` | D6 | `changed=<field names>` (names only, never values) |
| `view_pdf` | D8 | none |
| `download_raw` | D8a | none |
| `download_billing` | D8b | none |
| `dedup.start` | D11 | none |
| `duplicates.resolve` | D12 | `group=<n> action=<action>` |
| `segment.start` | D15 | none |
| `rows.edit` | D13, D16 when `rows` is sent | `rows A->B (merges M, splits S, pages P->Q)` |
| `rows.one_entry_per_date` | D13a | `rows A->B (runs R, labs unticked L)` |
| `one_entry_per_date.off` | D13b | none |
| `record.completed` | D6a | `on` or `off` |
| `patient_id.edit` | D6b | `set` or `cleared` (never the ID) |
| `billing.edit` | D6d | `changed=<field names>` (names only, never values); a field saved as it was - "no interpreter" and a count of 0 included - is not named |
| `upload.edit` | D6f | `changed=<field names>` (names only, never values), then `files: kinds` when only the files' kinds changed or `files: <n> put together again` when the PDF was rebuilt, then `out of the team queue` or `to the team queue` when a change of `review_source` moved it, joined by `; `; `unchanged` when nothing changed |
| `job.cancel` | D14, active job only | `job <id> kind <kind> state <state> force <bool>` |
| `summarize.skip_duplicate_check` | D16 | `never checked` or `stale check` |
| `summary.category` | D18, category changed | `idx <n> pages <start>-<end>: <old> -> <new>` |
| `summary.edit` | D18, any edit field sent | `idx <n> pages <start>-<end>: <columns joined by +>`, plus `, body chars <delta>` when the text changed |
| `resummarize` | D19 | none |
| `export` | D20 | none |
| `export_pdf` | D21 | none |
| `export_memo` | D22 | none |
| `export_zip` | D23 | none |
| `bundle_pdf` | D24 | none |
| `bundle_summarize` | D25 | none |
| `download` | D26, every GET that finds the file | none |
| `category.create` | A3 | `category <id> active <bool> auto_assign <bool> summarize_default <bool>` |
| `category.update` | A4 | `category <id>: <flag> <old> -> <new>, <text field> changed` for each moved field, or `category <id>: no change` |
| `prompt.update` | A6 | `category <id> prompt created, <n> chars` or `category <id> prompt revision <a> -> <b>, <n> chars` |
| `prompt.revert` | A7 | `category <id> prompt dropped: revision <r>, <n> chars` |
| `reprocess` | A8 | none |
| `assign` | A10, when the record moved | `user <old owner id> -> <new owner id>` |

One more action, `segment.rows_replaced`, is written by the segment worker, not by a route
(`backend/app/worker/tasks.py`). No route reads `audit_log`.

## Related pages

- [Errors and messages reference](errors-and-messages.md)
- [Authentication and access](../explanation/auth-and-access.md)
- [How to add an API route or export](../how-to/add-an-api-route-or-export.md)
- [Exports and downloads](../explanation/exports-and-downloads.md)
- [Pipeline and jobs](../explanation/pipeline-and-jobs.md)
- [Configuration reference](configuration.md)
