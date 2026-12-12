"use client";

import {
  BILLING_TEXT_MAX,
  type BillingDraft,
  countsDiffer,
  isPageCount,
  isPageCountList,
  takesAppointment,
  VISIT_TYPES,
  visitLabel,
} from "@/lib/billing-sheet";

const BLANK_IS_WORKED_OUT = "Blank: worked out";
const SEVERAL_DEPOSITIONS = "Several depositions: one count each, separated by commas (120, 85).";

/** A warning under a text box holding more than the sheet keeps. */
function TooLong({ value }: Readonly<{ value: string }>) {
  return value.length > BILLING_TEXT_MAX ? (
    <output className="rc-hb-warn">At most {BILLING_TEXT_MAX} characters.</output>
  ) : null;
}

function officeHint(worked: number | null): string {
  return worked === null
    ? "Worked out once the files are read. Type a number to give it yourself."
    : `Worked out: ${worked}. Type a number only to change it.`;
}

function depoHint(worked: number | null): string {
  const found =
    worked === null
      ? "Left blank, counted from the record once its pages are read."
      : `Worked out: ${worked}.`;
  return `${found} ${SEVERAL_DEPOSITIONS}`;
}

/** The office count and the deposition pages, each worked out from the record when left blank -
 *  the number shown under its box as text, so nobody types it again (a placeholder read as a box
 *  to fill) - and the reason the declaration's count and the office count differ, asked when they
 *  do, or once one is typed. */
function BillingCounts({
  value,
  onChange,
  officeWorked,
  depoWorked,
  id,
}: Readonly<{
  value: BillingDraft;
  onChange: (patch: Partial<BillingDraft>) => void;
  officeWorked: number | null;
  depoWorked: number | null;
  id: (name: string) => string;
}>) {
  const differ = countsDiffer(value, officeWorked);
  const askReason = differ !== null || value.discrepancy_reason !== "";
  return (
    <>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("office")}>
          Office count
        </label>
        <input
          id={id("office")}
          className="ev-inp"
          inputMode="numeric"
          autoComplete="off"
          aria-describedby={id("office-hint")}
          placeholder={BLANK_IS_WORKED_OUT}
          value={value.office_count}
          onChange={(e) => onChange({ office_count: e.target.value })}
        />
        <span id={id("office-hint")} className="text-xs text-muted-foreground">
          {officeHint(officeWorked)}
        </span>
        {isPageCount(value.office_count) ? null : (
          <output className="rc-hb-warn">Enter the office count as a whole number.</output>
        )}
      </div>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("depo")}>
          Deposition pages
        </label>
        <input
          id={id("depo")}
          className="ev-inp"
          autoComplete="off"
          aria-describedby={id("depo-hint")}
          placeholder={BLANK_IS_WORKED_OUT}
          value={value.depo_pages}
          onChange={(e) => onChange({ depo_pages: e.target.value })}
        />
        <span id={id("depo-hint")} className="text-xs text-muted-foreground">
          {depoHint(depoWorked)}
        </span>
        {isPageCountList(value.depo_pages) ? null : (
          <output className="rc-hb-warn">
            Enter the deposition pages as whole numbers, separated by commas when there are several.
          </output>
        )}
      </div>
      {differ ? (
        <p className="notice-attention text-sm sm:col-span-2">
          The declaration states {differ.declared} pages; the office count is {differ.office}. Say
          why in the reason.
        </p>
      ) : null}
      {askReason ? (
        <div className="grid gap-1.5 sm:col-span-2">
          <label className="ev-lbl" htmlFor={id("reason")}>
            Reason for discrepancy
          </label>
          <input
            id={id("reason")}
            className="ev-inp"
            autoComplete="off"
            value={value.discrepancy_reason}
            onChange={(e) => onChange({ discrepancy_reason: e.target.value })}
          />
          <TooLong value={value.discrepancy_reason} />
        </div>
      ) : null}
    </>
  );
}

/** The billing sheet's fields (`lib/billing-sheet.ts`): what the office's sheet needs that the
 *  files cannot say. Shown in the received-files upload, where the type of visit and the
 *  interpreter are required, and again on the billing sheet dialog. Who reviews the records is not
 *  asked: the office reviews every record in house, and the sheet always says IN-HOUSE. A
 *  supplemental report and late meds have no appointment, so the date box goes away - the sheet's
 *  date of service says SUPP or LATE MEDS.
 *
 *  The office count, the deposition pages and the reason they differ are asked here too (the
 *  uploader's ask, 2026-12-01), so the sheet needs nothing more after the upload.
 *  `officeWorked` and `depoWorked` are the counts worked out from the files or the record, null
 *  while not known.
 *
 *  `idPrefix` keeps the two forms' ids apart. A doctor already on the record that is not on
 *  today's list stays offered, so opening the sheet never blanks it. */
export function BillingFields({
  value,
  onChange,
  doctors,
  officeWorked,
  depoWorked,
  idPrefix,
  outsideVendor = false,
}: Readonly<{
  value: BillingDraft;
  onChange: (patch: Partial<BillingDraft>) => void;
  doctors: readonly string[];
  officeWorked: number | null;
  depoWorked: number | null;
  idPrefix: string;
  /** An outside vendor reviews the record: ask how long its sub rosas were (2026-12-11). */
  outsideVendor?: boolean;
}>) {
  const id = (name: string) => `${idPrefix}-${name}`;
  const withAppointment = takesAppointment(value.visit_type);
  const doctorOptions =
    value.doctor && !doctors.includes(value.doctor) ? [...doctors, value.doctor] : doctors;
  return (
    <>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("visit")}>
          Type of visit
        </label>
        <select
          id={id("visit")}
          className="ev-inp"
          value={value.visit_type}
          onChange={(e) => onChange({ visit_type: e.target.value })}
        >
          <option value="">Choose...</option>
          {VISIT_TYPES.map((visit) => (
            <option key={visit} value={visit}>
              {visitLabel(visit)}
            </option>
          ))}
        </select>
      </div>
      {withAppointment ? (
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={id("appointment")}>
            Appointment date
          </label>
          <input
            id={id("appointment")}
            type="date"
            className="ev-inp"
            value={value.appointment_date}
            onChange={(e) => onChange({ appointment_date: e.target.value })}
          />
        </div>
      ) : null}
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("doctor")}>
          Doctor
        </label>
        <select
          id={id("doctor")}
          className="ev-inp"
          value={value.doctor}
          onChange={(e) => onChange({ doctor: e.target.value })}
        >
          <option value="">Not chosen</option>
          {doctorOptions.map((doctor) => (
            <option key={doctor} value={doctor}>
              {doctor}
            </option>
          ))}
        </select>
      </div>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("interpreter")}>
          Interpreter
        </label>
        <select
          id={id("interpreter")}
          className="ev-inp"
          value={value.interpreter}
          onChange={(e) => onChange({ interpreter: e.target.value })}
        >
          <option value="">Choose...</option>
          <option value="yes">Yes</option>
          <option value="no">No</option>
        </select>
      </div>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("claims")}>
          Claim numbers
        </label>
        <input
          id={id("claims")}
          className="ev-inp"
          autoComplete="off"
          placeholder="Separate several with commas"
          value={value.claim_numbers}
          onChange={(e) => onChange({ claim_numbers: e.target.value })}
        />
        <TooLong value={value.claim_numbers} />
      </div>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("location")}>
          Location
        </label>
        <input
          id={id("location")}
          className="ev-inp"
          autoComplete="off"
          placeholder="Where the evaluation takes place"
          value={value.location}
          onChange={(e) => onChange({ location: e.target.value })}
        />
        <TooLong value={value.location} />
      </div>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("previous")}>
          Previous office visit
        </label>
        <input
          id={id("previous")}
          type="date"
          className="ev-inp"
          value={value.previous_visit}
          onChange={(e) => onChange({ previous_visit: e.target.value })}
        />
      </div>
      <div className="grid gap-1.5">
        <label className="ev-lbl" htmlFor={id("declared")}>
          Pages on the declaration
        </label>
        <input
          id={id("declared")}
          className="ev-inp"
          inputMode="numeric"
          autoComplete="off"
          placeholder="Blank when there is none"
          value={value.declared_pages}
          onChange={(e) => onChange({ declared_pages: e.target.value })}
        />
        {isPageCount(value.declared_pages) ? null : (
          <output className="rc-hb-warn">Enter the page count as a whole number.</output>
        )}
      </div>
      <BillingCounts
        value={value}
        onChange={onChange}
        officeWorked={officeWorked}
        depoWorked={depoWorked}
        id={id}
      />
      {outsideVendor ? (
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={id("subrosa")}>
            Sub Rosa (how long)
          </label>
          <input
            id={id("subrosa")}
            className="ev-inp"
            autoComplete="off"
            placeholder="Blank when there is none"
            value={value.sub_rosa}
            onChange={(e) => onChange({ sub_rosa: e.target.value })}
          />
          <TooLong value={value.sub_rosa} />
        </div>
      ) : null}
    </>
  );
}
