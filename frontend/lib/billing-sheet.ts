/** The office's billing sheet ("super bill") for a record put together from received files. The
 *  choices mirror `backend/app/services/billing_sheet.py` (`VISIT_TYPES`), which the server checks
 *  every value against. Who reviews the records is not asked: the office reviews every record in
 *  house, and the sheet always says IN-HOUSE (2026-11-20). */

/** The type of visit. A supplemental report (SUPP) has no appointment: the sheet's DOS says SUPP.
 *  Records that came in too late for the evaluation (late meds) have none either: stored as LATE
 *  (the server's column holds 8 characters), shown as "Late Meds", and the sheet's DOS and type of
 *  visit say LATE MEDS. */
export const VISIT_TYPES = ["AME", "QME", "PQME", "IME", "SUPP", "LATE"] as const;
export type VisitType = (typeof VISIT_TYPES)[number];
export const SUPPLEMENTAL: VisitType = "SUPP";
export const LATE_MEDS: VisitType = "LATE";

/** How a type of visit is shown in the dropdown. */
export function visitLabel(visit: string): string {
  return visit === LATE_MEDS ? "Late Meds" : visit;
}

/** Whether the type of visit has an appointment date: every one but a supplemental report and
 *  late meds, whose report is due 40 days after the records were received. */
export function takesAppointment(visit: string): boolean {
  return visit !== SUPPLEMENTAL && visit !== LATE_MEDS;
}

/** The longest typed text the sheet keeps (the claim numbers, the location, the reason the counts
 *  differ). */
export const BILLING_TEXT_MAX = 255;

/** A typed page count: blank, or a whole number. */
export function isPageCount(value: string): boolean {
  return value.trim() === "" || /^\d+$/.test(value.trim());
}

/** The longest the deposition pages can be on the sheet, as the server stores them. */
const COUNTS_MAX = BILLING_TEXT_MAX;

/** Typed deposition pages: blank, or whole numbers separated by commas - one per deposition
 *  (the office's answer, 2026-11-25). The sheet prints them as typed, "120, 85". */
export function isPageCountList(value: string): boolean {
  const pieces = value
    .split(",")
    .map((piece) => piece.trim())
    .filter(Boolean);
  return (
    pieces.every((piece) => /^\d+$/.test(piece)) &&
    pieces.map((piece) => String(Number(piece))).join(", ").length <= COUNTS_MAX
  );
}

/** The record's billing sheet, as GET/PUT /api/documents/{id}/billing answer it: what was typed
 *  (empty for unset), the counts worked out from the record (`counted`: the office count, and the
 *  deposition pages - null while `pages_unread` of its `pages_counted` pages wait to be read; an
 *  older server sent `counted: null` until every page was read), the counts typed over them, and
 *  the doctors. */
export type BillingSheet = {
  visit_type: string;
  appointment_date: string;
  doctor: string;
  interpreter: "" | "yes" | "no";
  claim_numbers: string;
  location: string;
  previous_visit: string;
  declared_pages: number | "";
  discrepancy_reason: string;
  records_from: string;
  received_on: string;
  office_count: number | "";
  /** As typed and printed: one count, or several separated by commas ("120, 85"). */
  depo_pages: string;
  /** Whether an outside vendor reviews the record, and how long its sub rosas were, as typed:
   *  asked only then (2026-12-11). An older server sends neither. */
  outside_vendor?: boolean;
  sub_rosa?: string;
  counted: { office: number; depo: number | null } | null;
  pages_counted: number;
  pages_unread: number;
  doctors: string[];
};

/** What PUT /api/documents/{id}/billing takes: every field as typed; an empty one is cleared, and
 *  an empty count goes back to the worked-out one. */
export type BillingSheetEdit = {
  visit_type: string;
  appointment_date: string;
  doctor: string;
  interpreter: string;
  claim_numbers: string;
  location: string;
  previous_visit: string;
  declared_pages: string;
  discrepancy_reason: string;
  records_from: string;
  office_count: string;
  depo_pages: string;
  /** How long an outside vendor's sub rosas were, as typed ("1:30", "2, 45"); the sheet's
   *  Sub-rosa box prints it, "None" when blank. Kept by the server only for an outside vendor. */
  sub_rosa: string;
};

/** The billing fields typed at upload (and shown again on the sheet's dialog), as the form holds
 *  them: dates `YYYY-MM-DD` (the browser's date box), the counts as typed, `""` for not given.
 *  The office count, the deposition pages and the reason the counts differ are asked at upload
 *  too (the uploader's ask, 2026-12-01: they typed them on the sheet after nearly every upload);
 *  a count left blank is worked out from the record. */
export type BillingDraft = Pick<
  BillingSheetEdit,
  | "visit_type"
  | "appointment_date"
  | "doctor"
  | "interpreter"
  | "claim_numbers"
  | "location"
  | "previous_visit"
  | "declared_pages"
  | "office_count"
  | "depo_pages"
  | "discrepancy_reason"
  | "sub_rosa"
>;

export const EMPTY_BILLING: BillingDraft = {
  visit_type: "",
  appointment_date: "",
  doctor: "",
  interpreter: "",
  claim_numbers: "",
  location: "",
  previous_visit: "",
  declared_pages: "",
  office_count: "",
  depo_pages: "",
  discrepancy_reason: "",
  sub_rosa: "",
};

/** Whether the billing fields typed at upload are enough to make the record: the type of visit
 *  and the interpreter are required, and the appointment date unless the visit has none (a
 *  supplemental report, late meds); the counts, when given, are whole numbers (the deposition
 *  pages may be several, separated by commas), and the texts fit the sheet. */
export function billingReady(draft: BillingDraft): boolean {
  return (
    draft.visit_type !== "" &&
    (!takesAppointment(draft.visit_type) || draft.appointment_date !== "") &&
    draft.interpreter !== "" &&
    isPageCount(draft.declared_pages) &&
    isPageCount(draft.office_count) &&
    isPageCountList(draft.depo_pages) &&
    draft.claim_numbers.length <= BILLING_TEXT_MAX &&
    draft.location.length <= BILLING_TEXT_MAX &&
    draft.discrepancy_reason.length <= BILLING_TEXT_MAX &&
    draft.sub_rosa.length <= BILLING_TEXT_MAX
  );
}

/** The declaration's page count and the office count, when both are known and they differ - the
 *  office then says why (the reason for the discrepancy). The office count is the one typed, else
 *  `officeWorked`, worked out from the files or the record (null while not known). */
export function countsDiffer(
  draft: Pick<BillingDraft, "declared_pages" | "office_count">,
  officeWorked: number | null,
): { declared: number; office: number } | null {
  const declared = draft.declared_pages.trim();
  const typed = draft.office_count.trim();
  if (declared === "" || !isPageCount(declared) || !isPageCount(typed)) return null;
  const office = typed === "" ? officeWorked : Number(typed);
  if (office === null || Number(declared) === office) return null;
  return { declared: Number(declared), office };
}

/** The editable part of a sheet the server sent, as the form holds it. */
export function toEdit(sheet: BillingSheet): BillingSheetEdit {
  return {
    visit_type: sheet.visit_type,
    appointment_date: sheet.appointment_date,
    doctor: sheet.doctor,
    interpreter: sheet.interpreter,
    claim_numbers: sheet.claim_numbers,
    location: sheet.location,
    previous_visit: sheet.previous_visit,
    declared_pages: String(sheet.declared_pages),
    discrepancy_reason: sheet.discrepancy_reason,
    records_from: sheet.records_from,
    office_count: String(sheet.office_count),
    depo_pages: sheet.depo_pages,
    sub_rosa: sheet.sub_rosa ?? "",
  };
}

/** Whether an edit can be saved: counts are whole numbers (the deposition pages may be several,
 *  separated by commas), texts within the sheet's limit. */
export function editValid(edit: BillingSheetEdit): boolean {
  return (
    isPageCount(edit.declared_pages) &&
    isPageCount(edit.office_count) &&
    isPageCountList(edit.depo_pages) &&
    edit.claim_numbers.length <= BILLING_TEXT_MAX &&
    edit.location.length <= BILLING_TEXT_MAX &&
    edit.discrepancy_reason.length <= BILLING_TEXT_MAX &&
    edit.sub_rosa.length <= BILLING_TEXT_MAX
  );
}

/** The counts the sheet will print: a typed count, else the worked-out one, else none - printed
 *  blank (the deposition pages while the record's pages are still being read). */
export function shownCounts(sheet: BillingSheet): { office: number | null; depo: string | null } {
  const office = sheet.office_count === "" ? (sheet.counted?.office ?? null) : sheet.office_count;
  const counted = sheet.counted?.depo ?? null;
  let depo: string | null = sheet.depo_pages;
  if (depo === "") depo = counted === null ? null : String(counted);
  return { office, depo };
}

/** Whether the sheet as printed now would leave the deposition pages blank: neither typed nor
 *  worked out yet. The sheet still downloads; this only says so. */
export function depoPending(sheet: BillingSheet): boolean {
  return shownCounts(sheet).depo === null;
}
