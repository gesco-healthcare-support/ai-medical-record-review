/** Shape returned by GET /api/users/me (FastAPI-Users UserRead + our required display name). */
export type CurrentUser = {
  id: number;
  email: string;
  name: string | null;
  is_active: boolean;
  is_superuser: boolean;
  is_verified: boolean;
};

// "dedup" belongs here: GET /documents/{id}/duplicates returns a dedup Job.progress(), so leaving it
// out made every read of that job's kind unsound.
export type JobKind = "segment" | "classify" | "summarize" | "dedup";
// paused/needs_attention are resumable-summarize states (item 7): paused = auto-resuming after a
// transient failure; needs_attention = a permanent failure the reviewer must resolve.
// `cancelled` is deliberately distinct from `error` and `interrupted`: error is a pipeline fault,
// interrupted is the system losing the job, cancelled is the reviewer asking for it. Lumping them
// together would make the failure numbers lie about how often the pipeline actually breaks.
export type JobState =
  | "queued"
  | "running"
  | "paused"
  | "done"
  | "needs_attention"
  | "error"
  | "interrupted"
  | "cancelled";

/** One sub-document that permanently failed to summarize (non-PHI: position + page range + reason). */
export type FailedRow = {
  idx: number;
  pages: string;
  reason: string;
};

/** Detail a needs_attention summarize run carries: the friendly message + the rows that failed. */
export type JobAttention = {
  message: string;
  rows: FailedRow[];
};

/** Job.progress() from the backend, embedded per document in the listing. */
export type JobProgress = {
  // Needed to cancel THIS job: the endpoint is scoped by job id rather than by document, so pressing
  // Stop cannot kill a different job that started between the render and the click.
  id: number;
  kind: JobKind;
  state: JobState;
  stage: string;
  current: number;
  total: number;
  error: string | null;
  attention?: JobAttention | null;
};

/** Document.status lifecycle (see app/services/jobs.py + worker/tasks.py). */
export type DocumentStatus =
  | "uploaded"
  | "segmenting"
  | "summarizing"
  | "reviewing"
  | "done"
  | "needs_attention"
  | "error"
  | "interrupted";

/** One row of GET /api/documents (Document.listing() + rows_count). */
export type DocumentListItem = {
  id: string;
  original_filename: string;
  page_count: number;
  status: DocumentStatus;
  created_at: string;
  updated_at: string;
  active_job: JobProgress | null;
  rows_count: number;
  patient_first_name: string;
  patient_last_name: string;
  patient_name: string;
  patient_dob: string;
  law_firm: string;
  attorney_name?: string;
  doctor?: string;
  letter_type?: string;
  letter_date?: string;
  pages_received?: number | string;
  /** The patient's ID, "" for none yet. Optional: a server from before the field sends none. */
  patient_id?: string;
  /** When the reviewer marked the record Completed, or null - their own mark on the list. */
  completed_at?: string | null;
  /** When the review (Word letter, linked PDF or ZIP) was last downloaded, or null. */
  downloaded_at?: string | null;
  /** A record put together from the files it arrived in: the day they were received
   *  (`YYYY-MM-DD`, "" otherwise) and each file's kind and pages in the joined PDF. */
  received_on?: string;
  received_parts?: { kind: string; start: number; end: number }[];
  /** Typed with it: the appointment date (`YYYY-MM-DD`, "" otherwise) and who sent the records
   *  (`defense`, `applicant`, `insurance`, `copy_service`, "" otherwise). */
  appointment_date?: string;
  records_from?: string;
  /** The type of visit typed for the billing sheet (`lib/billing-sheet.ts` `VISIT_TYPES`), ""
   *  otherwise, and when the record's report is due (`YYYY-MM-DD`, "" when no date says it):
   *  the appointment date, or 40 days after the records were received for a supplemental
   *  report or late meds (`lib/deadlines.ts`). */
  visit_type?: string;
  due_on?: string;
  /** The record waits in the team queue: nobody has taken it yet. The queue's own list
   *  (`GET /api/documents/queue`) also says who uploaded it and whether that was the caller, who
   *  alone may delete it. */
  in_team_queue?: boolean;
  /** An outside vendor reviews the record: it stays in its uploader's own records and never
   *  enters the team queue. */
  outside_vendor?: boolean;
  uploaded_by?: string;
  uploaded_by_me?: boolean;
};

/** A sub-document row in the review editor (ReviewRow.as_row()). */
export type Row = {
  start: number;
  end: number;
  category: string;
  title: string;
  date: string;
  injury_date: string;
  flag: string;
  suggest_merge: boolean;
  include: boolean;
  /** Server-computed, read-only: a high-precision rule named this TITLE as administrative
   *  paperwork. Combined with the LIVE `category` by `couldNotIdentify`, so re-classifying a row
   *  updates the filter without waiting for a save. Optional because rows the editor creates
   *  itself (insert, split, merge) never carry it, and none of them is ruled paperwork. */
  ruled_paperwork?: boolean;
  /** Server-computed, read-only: which cascade path decided this row's category, frozen at segment
   *  time - `rules`, `llm+embedding`, `llm-disagree`, `embedding-only`, `llm-only`, `no-signal`,
   *  `empty`, or `timeout`. Absent or null means UNKNOWN (the row predates the column, or the
   *  editor created it) and must never be read as "confidently classified". */
  method?: string | null;
  /** The duplicate cluster this row belongs to, or null/absent for a standalone row. Sent by
   *  `_editor_row` (via `ReviewRow.as_row()`) and read by the bundle preview, which must not count a
   *  copy the reviewer resolved away. `dupe_dismissed` means "these are NOT duplicates", so a
   *  dismissed cluster's members are real documents again - all three fields are needed to tell a
   *  resolved-away copy from a dismissed one. */
  dupe_group?: number | null;
  dupe_primary?: boolean;
  dupe_dismissed?: boolean;
  /** Server-computed, read-only: the draft pieces the automatic visit merge (AUTO_MERGE_VISIT_PIECES)
   *  joined into this row, sent while the row's pages still match them. "Split back" puts them in
   *  the row's place; `mergedPieces` decides whether they still apply after a local edit. */
  merged_pieces?: RowPiece[];
  /** Server-computed, read-only: every summary of this row is left out of the export (the "In
   *  export" box on the Summaries tab). A bundle that lists only the documents being summarized
   *  leaves it out too. Absent means it is in the export, or not summarized yet. */
  left_out_of_export?: boolean;
  /** Server-computed, read-only: why this row's category needs a look, and the category that was
   *  worked out for (backend `row_checks.category_checks`). `categoryToCheck` shows it only while
   *  the row is still in that category, so a re-file drops it without waiting for a save. Absent
   *  means nothing to check. */
  category_check?: CategoryCheck;
};

/** Why a row's category needs a look on the identification step (`Row.category_check`). */
export type CategoryCheck = {
  /** `visit_title`: a treating report (1) titled only "progress note", "follow-up" or "progress
   *  report". `model_category`: the model, not a title rule, put it in a category reviewers often
   *  change. `no_findings`: a study (3) whose pages print no impression or findings.
   *  `blank_pages`: a row outside General whose pages carry almost no text. */
  reason: "visit_title" | "model_category" | "no_findings" | "blank_pages";
  category: string;
};

/** One draft piece of a row the automatic visit merge made (`Row.merged_pieces`). */
export type RowPiece = {
  start: number;
  end: number;
  category: string;
  title: string;
  date: string;
  injury_date: string;
  flag: string;
  include: boolean;
  method?: string | null;
};

/** A selectable category ({id, name}) from catalog.get_category_options. */
export type CategoryOption = { id: string; name: string };

/** A drafted summary (Summary.listing()). */
export type VerifyIssue = { type: string; detail: string };

export type SummaryItem = {
  idx: number;
  summaryTitle: string;
  summaryDate: string;
  summaryText: string;
  manualCheck: boolean;
  /** Why the manual check is set (backend `manual_check_reason`): `evaluator_report`,
   *  `work_status`, `identification` or `cut_short`; null without one. Absent: an older server. */
  manualCheckReason?: string | null;
  /** What the pages behind the entry say about it (backend `summary_checks`): `hard_to_read`,
   *  `pages_missing`, `like_flagged`. Absent or empty: nothing, or not checked (an older server or
   *  record). */
  pageChecks?: string[];
  excluded: boolean;
  edited: boolean;
  // Faithfulness verify pass. `verified` = the pass ran. `verifyChanged` = the body below IS the
  // audit's rewrite. `verifyKeptRaw` = the audit found something and its rewrite was DISCARDED, so
  // the body is the model's original with known flags against it - the two are mutually exclusive
  // and the second is the one to act on. `verifyIssues` is the {type, detail} list behind both.
  //
  // `verifyChanged` used to mean "verified AND issues exist", which said "corrected" over every
  // summary whose rewrite had been thrown away. That was 0.1% of flagged summaries on Gemini and
  // is 65.8% on the self-hosted model the pipeline runs on now, so the card is usually wrong
  // rather than occasionally. Optional `verifyKeptRaw` for the same rolling-deploy reason as
  // `rowMissing`: an older backend omits it, and absent must read as "nothing to say".
  verified: boolean;
  verifyChanged: boolean;
  verifyKeptRaw?: boolean;
  // The audit was ASKED FOR and did not complete, so this body shipped with no faithfulness check.
  // Derived on the server, because `verified` alone cannot say it: false there also means the audit
  // was never requested, and this tab would then flag every card if the setting were off.
  // Optional for the same rolling-deploy reason as `rowMissing` - an older backend omits it, and
  // absent must read as "nothing to say" rather than as a flag.
  verifyFailed?: boolean;
  verifyIssues: VerifyIssue[];
  // The model's own body from before the AI check rewrote it, or null: sent only with
  // `verifyChanged`, for "Use original". Optional for the same rolling-deploy reason as
  // `rowMissing`.
  originalText?: string | null;
  // The upload time (UTC ISO) of the patient's earlier record that already covered this entry's
  // pages, or null: the entry is highlighted in yellow in the Word and PDF downloads. Optional for
  // the same rolling-deploy reason as `rowMissing`.
  reviewedBefore?: string | null;
  // `row.category` is the category that GENERATED this text. `rowCategoryLive` is what the row says
  // NOW: they differ when the reviewer re-classified the sub-document but has not re-drafted yet, and
  // that difference is what the "Category changed" badge reads. Null when no row covers this summary's
  // page range any more (boundaries were re-segmented) - absence of a live value, not a mismatch.
  row: { start: number; end: number; category: string };
  rowCategoryLive: string | null;
  // True when NO sub-document covers `row.start`-`row.end` any more: the reviewer merged or
  // re-spanned it after this text was written, so the summary describes pages nothing claims - and
  // it still exports, because the export filters on `excluded` alone. Optional so an older backend
  // (field absent -> falsy) stays silent rather than flagging every card during a rolling deploy,
  // which is the same trap `rowCategoryLive`'s null/undefined coalescing exists for.
  rowMissing?: boolean;
  // Which cascade path decided the row's CURRENT category - the same `method` the review table
  // reads. Here so this tab can flag a guessed category too: reading a summary against its
  // source pages happens from the Summaries tab, and that is how the EMG report reported on
  // 2026-08-31 was caught. Optional for the same rolling-deploy reason as `rowMissing`.
  rowMethodLive?: string | null;
};

/** One copy within a duplicate cluster (Duplicates tab). */
export type DuplicateRow = {
  idx: number;
  title: string;
  date: string;
  pages: { start: number; end: number };
  include: boolean;
  primary: boolean;
};

/** A confirmed cluster of sub-documents the dedup pass believes are the same document. */
export type DuplicateCluster = {
  group: number;
  dismissed: boolean;
  /** How alike the members' text is, 0-1: ~1.0 means re-scans of one document, a low value means a
   *  recurring form series that merely shares a template. Null for clusters stored before the score
   *  was kept. */
  similarity: number | null;
  rows: DuplicateRow[];
};

/** GET /documents/{id}/duplicates - the clusters plus the latest dedup job's progress. */
export type DuplicatesResponse = {
  clusters: DuplicateCluster[];
  job: JobProgress | null;
  /** Boundaries changed since the last duplicate check, so the clusters may be incomplete. Drives
   *  the manual "re-check duplicates" hint - the app never re-runs clustering on its own. */
  stale: boolean;
  /** Sub-documents the last completed check could not read (no OCR text). Empty text matches
   *  nothing, so these were never compared and any duplicate involving them was missed - the tab has
   *  to say so rather than present the run as a clean result. */
  unreadable: number;
  /** Whether a duplicate check has ever COMPLETED on this document. Empty `clusters` alone cannot say:
   *  a completed run that found nothing and a document never checked at all both produce `[]`, and
   *  dedup is gated behind the review phase so "never checked" is the common case. Without this the
   *  tab reports "No duplicate documents found" on a record nothing has looked at. */
  checked: boolean;
};

/** GET /api/documents/{id} - the full editor payload (listing + rows + category options). */
/** Whose record it is (GET /api/documents/{id}). Shown when an admin opens another reviewer's record. */
export type RecordOwner = { id: number; name: string };

/** One account an admin can pick on the records page (GET /api/admin/users). */
export type AdminAccount = { id: number; name: string; email: string };

export type DocumentDetail = {
  // Optional: a server from before this field sends none, and the page then simply shows no
  // "whose record" note rather than failing.
  owner?: RecordOwner;
  id: string;
  original_filename: string;
  page_count: number;
  status: DocumentStatus;
  created_at: string;
  updated_at: string;
  active_job: JobProgress | null;
  patient_first_name: string;
  patient_last_name: string;
  patient_name: string;
  patient_dob: string;
  law_firm: string;
  attorney_name?: string;
  doctor?: string;
  letter_type?: string;
  letter_date?: string;
  pages_received?: number | string;
  /** The patient's ID ("" for none yet), and how many OTHER records, in any reviewer's account,
   *  carry it. Optional: a server from before the fields sends neither. */
  patient_id?: string;
  patient_records?: number;
  /** The reviewer chose "One entry per date" for this record (a Kaiser or hospital record): the
   *  letter folds every same-date entry but a study's and a lab's into one. Optional: a server from
   *  before the field sends none, which reads as off. */
  one_entry_per_date?: boolean;
  rows: Row[];
  categories: CategoryOption[];
  /** Served with the record so the dropdown and the Word renderer read ONE list - the
   *  backend owns it (reporting.DOCTOR_FONTS) and nothing here keeps a copy. */
  doctors?: string[];
  letter_types?: string[];
};
