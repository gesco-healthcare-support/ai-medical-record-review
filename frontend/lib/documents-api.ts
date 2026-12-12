import { apiFetch } from "@/lib/api";
import {
  type BillingDraft,
  type BillingSheet,
  type BillingSheetEdit,
  takesAppointment,
} from "@/lib/billing-sheet";
import type {
  ReceivedKind,
  RecordsFrom,
  ReviewSource,
  UploadedBefore,
} from "@/lib/received-files";
import type { DocumentListItem } from "@/lib/types";

/** GET /api/documents - the landing list (owner-scoped, newest first, with active_job + rows_count).
 *  `owner` asks for another reviewer's records; the server honours it for an admin only and
 *  returns the caller's own list to anyone else. */
export function listDocuments(owner?: number | null) {
  const query = owner == null ? "" : `?owner=${encodeURIComponent(String(owner))}`;
  return apiFetch<DocumentListItem[]>(`/documents${query}`);
}

/** GET /api/documents/queue - the team queue: every record put together from received files that
 *  nobody has taken yet, whoever uploaded it, for every reviewer. Starting identification on one
 *  takes it into the caller's own records. */
export function listTeamQueue() {
  return apiFetch<DocumentListItem[]>("/documents/queue");
}

/** What an upload answers with about the patient: the stored ID ("" for none) and how many OTHER
 *  records, in any reviewer's account, carry it. */
export type PatientFields = { patient_id: string; patient_records: number };

/** One of the files a record arrived in, kept on the server until the record is put together:
 *  its token, its page count, the kind its first page says it is, whether the uploader should look
 *  (`check`: the model was unsure, or off), its fingerprint as received, and the records that
 *  already hold the same file, in any account (`uploaded_before`, newest first; none for a new
 *  file). */
export type StagedFile = {
  token: string;
  pages: number;
  kind: ReceivedKind;
  check: boolean;
  sha256: string;
  uploaded_before: UploadedBefore[];
};

/** POST /api/documents/combine/files - send one received file as soon as it is added. The server
 *  keeps it, counts its pages, reads its first page to say what it is, and names the records that
 *  already hold it. One file per request, so each file is held to the proxy's upload limit on its
 *  own. This is the web app's only upload (the single-PDF POST /api/documents stays for
 *  scripts). */
export function stageReceivedFile(file: File) {
  const form = new FormData();
  form.append("pdf", file);
  return apiFetch<StagedFile>("/documents/combine/files", { method: "POST", body: form });
}

/** GET /api/documents/combine/files/{token}/preview - a small PNG of a staged file's first page,
 *  shown by a plain image tag (same origin, so the session cookie goes with it). */
export function receivedFilePreviewUrl(token: string) {
  return `/api/documents/combine/files/${encodeURIComponent(token)}/preview`;
}

/** DELETE /api/documents/combine/files/{token} - drop a staged file (removed from the list, or the
 *  dialog closed). Harmless when it is already gone. */
export function unstageReceivedFile(token: string) {
  return apiFetch<{ ok: boolean }>(`/documents/combine/files/${encodeURIComponent(token)}`, {
    method: "DELETE",
  });
}

/** What a record is put together from: the patient's name and ID, the day the records were
 *  received, who sent the records, the billing sheet's fields (`lib/billing-sheet.ts`), and the
 *  staged files in the order to join them, each with its kind. `owner` (admins only) puts the
 *  record in another reviewer's account. */
export type ReceivedFilesUpload = {
  lastName: string;
  firstName: string;
  patientId: string;
  /** `YYYY-MM-DD`, as the browser's date box gives it. */
  dateReceived: string;
  recordsFrom: RecordsFrom;
  /** In house (the team queue), or an outside vendor (stays with the uploader). Not sent, the
   *  server reads in house on an upload and leaves the record's own on an edit. */
  reviewSource?: ReviewSource;
  billing: BillingDraft;
  files: { token: string; kind: ReceivedKind }[];
  owner?: number | null;
};

/** The billing fields as the server takes them. A visit with no appointment (a supplemental
 *  report, late meds) sends no appointment date; an optional field left empty is not sent. */
function appendBilling(form: FormData, billing: BillingDraft) {
  form.append("visit_type", billing.visit_type);
  if (takesAppointment(billing.visit_type)) {
    form.append("appointment_date", billing.appointment_date);
  }
  form.append("interpreter", billing.interpreter);
  const optional: [string, string][] = [
    ["doctor", billing.doctor],
    ["claim_numbers", billing.claim_numbers.trim()],
    ["location", billing.location.trim()],
    ["previous_visit", billing.previous_visit],
    ["declared_pages", billing.declared_pages.trim()],
    ["office_count", billing.office_count.trim()],
    ["depo_pages", billing.depo_pages.trim()],
    ["discrepancy_reason", billing.discrepancy_reason.trim()],
    ["sub_rosa", billing.sub_rosa.trim()],
  ];
  for (const [name, value] of optional) {
    if (value) form.append(name, value);
  }
}

/** POST /api/documents/combine - one record from the staged files, joined in the order sent
 *  (repeated fields "tokens" and "kinds", one kind per file); one file is stored as it is. Does NOT
 *  start identification. */
export function combineReceivedFiles(upload: ReceivedFilesUpload) {
  const form = new FormData();
  form.append("last_name", upload.lastName.trim());
  form.append("first_name", upload.firstName.trim());
  form.append("patient_id", upload.patientId);
  form.append("date_received", upload.dateReceived);
  form.append("records_from", upload.recordsFrom);
  if (upload.reviewSource) form.append("review_source", upload.reviewSource);
  appendBilling(form, upload.billing);
  if (upload.owner != null) form.append("owner", String(upload.owner));
  for (const { token, kind } of upload.files) {
    form.append("tokens", token);
    form.append("kinds", kind);
  }
  return apiFetch<
    {
      id: string;
      page_count: number;
      parts: { kind: ReceivedKind; start: number; end: number }[];
      /** Put in the team queue (anyone may take it), rather than in a named reviewer's account. */
      in_team_queue?: boolean;
      /** An outside vendor reviews it: kept in the uploader's own records. */
      outside_vendor?: boolean;
    } & PatientFields
  >("/documents/combine", { method: "POST", body: form });
}

/** One of the files a record was put together from, as Edit upload lists it: its index (`part`,
 *  sent back to keep it), its kind, its pages in the record and its fingerprint ("" for a record
 *  made before fingerprints were kept). */
export type UploadedFile = {
  part: number;
  kind: ReceivedKind;
  start: number;
  end: number;
  pages: number;
  sha256: string;
};

/** What was given when the record was uploaded (GET /api/documents/{id}/upload), as Edit upload
 *  fills its form: the fields as the upload form holds them, the record's files in their order,
 *  `files_version` (sent back with a change of files), whether the files can still change
 *  (`files_locked`: not once identification has started) and the doctors to offer. */
export type UploadEdit = BillingDraft & {
  last_name: string;
  first_name: string;
  patient_id: string;
  date_received: string;
  records_from: RecordsFrom | "";
  review_source: ReviewSource;
  files: UploadedFile[];
  files_version: string;
  files_locked: boolean;
  doctors: string[];
};

export function getUploadEdit(id: string) {
  return apiFetch<UploadEdit>(`/documents/${encodeURIComponent(id)}/upload`);
}

/** GET /api/documents/{id}/upload/files/{part}/preview - a small PNG of the first page of one of
 *  the files the record was put together from. */
export function uploadedFilePreviewUrl(id: string, part: number) {
  return `/api/documents/${encodeURIComponent(id)}/upload/files/${part}/preview`;
}

/** A file of the edited record in its new place: one it was put together from (`part`), or one
 *  added now (`token`, staged like an upload's). */
export type EditedFile =
  | { part: number; kind: ReceivedKind }
  | { token: string; kind: ReceivedKind };

/** The form's fields and files, saved by `saveUploadEdit`. */
export type UploadEditSave = Omit<ReceivedFilesUpload, "files" | "owner"> & {
  files: EditedFile[];
  filesVersion: string;
};

/** PUT /api/documents/{id}/upload - change what was given at upload. The fields change at once;
 *  a change of files puts the record's PDF together again (refused once identification has
 *  started). Answers as GET, plus the record's pages and whether its PDF was rebuilt. */
export function saveUploadEdit(id: string, edit: UploadEditSave) {
  const visit = edit.billing.visit_type;
  return apiFetch<
    UploadEdit & { page_count: number; rebuilt: boolean; in_team_queue: boolean } & PatientFields
  >(`/documents/${encodeURIComponent(id)}/upload`, {
    method: "PUT",
    body: JSON.stringify({
      last_name: edit.lastName.trim(),
      first_name: edit.firstName.trim(),
      patient_id: edit.patientId,
      date_received: edit.dateReceived,
      records_from: edit.recordsFrom,
      review_source: edit.reviewSource,
      ...edit.billing,
      // A visit with no appointment (a supplemental report, late meds) has no date.
      appointment_date: takesAppointment(visit) ? edit.billing.appointment_date : "",
      claim_numbers: edit.billing.claim_numbers.trim(),
      location: edit.billing.location.trim(),
      declared_pages: edit.billing.declared_pages.trim(),
      office_count: edit.billing.office_count.trim(),
      depo_pages: edit.billing.depo_pages.trim(),
      discrepancy_reason: edit.billing.discrepancy_reason.trim(),
      sub_rosa: edit.billing.sub_rosa.trim(),
      files: edit.files,
      files_version: edit.filesVersion,
    }),
  });
}

/** GET /api/documents/{id}/raw - the record's PDF as uploaded (for a record put together from
 *  several files, the joined file), saved under the record's own file name. Handed to the browser's
 *  download manager as an ordinary link, which streams it to disk (see lib/download.ts, #389). */
export function rawPdfUrl(id: string) {
  return `/api/documents/${encodeURIComponent(id)}/raw`;
}

/** Hand a same-origin download URL to the browser's download manager: a detached anchor, as for a
 *  prepared download, so the session cookie goes with it. */
function saveFrom(url: string) {
  const link = document.createElement("a");
  link.href = url;
  link.download = "";
  link.click();
}

export function downloadRawPdf(id: string) {
  saveFrom(rawPdfUrl(id));
}

/** GET /api/documents/combine/doctors - the doctors the upload dialog offers (the header's list). */
export function listDoctors() {
  return apiFetch<{ doctors: string[] }>("/documents/combine/doctors");
}

/** GET /api/documents/{id}/billing - the record's billing sheet, for the billing sheet dialog. */
export function getBillingSheet(id: string) {
  return apiFetch<BillingSheet>(`/documents/${encodeURIComponent(id)}/billing`);
}

/** PUT /api/documents/{id}/billing - edit the billing sheet. Answers as GET. */
export function saveBillingSheet(id: string, edit: BillingSheetEdit) {
  return apiFetch<BillingSheet>(`/documents/${encodeURIComponent(id)}/billing`, {
    method: "PUT",
    body: JSON.stringify(edit),
  });
}

/** GET /api/documents/{id}/billing-sheet - the billing sheet as a one-page PDF, named after the
 *  record, as it stands: a deposition count not known yet prints blank. */
export function billingSheetUrl(id: string) {
  return `/api/documents/${encodeURIComponent(id)}/billing-sheet`;
}

export function downloadBillingSheet(id: string) {
  saveFrom(billingSheetUrl(id));
}

/** PUT /api/documents/{id}/patient-id - set the record's patient ID by hand ("" clears it).
 *  Answers with the record's list entry plus how many other records carry the ID. */
export function setPatientId(id: string, patientId: string) {
  return apiFetch<DocumentListItem & PatientFields>(`/documents/${id}/patient-id`, {
    method: "PUT",
    body: JSON.stringify({ patient_id: patientId }),
  });
}

/** PUT /api/documents/{id}/completed - the reviewer's Completed mark on the records list: set it
 *  or clear it. Answers with the record's list entry. */
export function setCompleted(id: string, completed: boolean) {
  return apiFetch<DocumentListItem>(`/documents/${id}/completed`, {
    method: "PUT",
    body: JSON.stringify({ completed }),
  });
}

/** DELETE /api/documents/{id} - cascades rows/summaries; 409 if a job is running. */
export function deleteDocument(id: string) {
  return apiFetch<{ ok: boolean }>(`/documents/${id}`, { method: "DELETE" });
}

/** POST /api/documents/{id}/segment/start - enqueue identification; 409 if a job is already running. */
export function startIdentification(id: string) {
  return apiFetch<{ ok: boolean }>(`/documents/${id}/segment/start`, { method: "POST" });
}
