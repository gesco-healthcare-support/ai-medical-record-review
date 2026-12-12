"use client";

import { useState } from "react";
import { toast } from "sonner";
import { BillingFields } from "@/components/documents/billing-fields";
import { DIALOG_BODY, DIALOG_FRAME } from "@/components/documents/dialog-layout";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useBillingSheet, useSaveBillingSheet } from "@/hooks/use-documents";
import {
  type BillingSheet,
  type BillingSheetEdit,
  depoPending,
  editValid,
  toEdit,
} from "@/lib/billing-sheet";
import { downloadBillingSheet } from "@/lib/documents-api";
import { humanizeError } from "@/lib/errors";
import { RECORDS_FROM, RECORDS_FROM_LABELS } from "@/lib/received-files";
import type { DocumentListItem } from "@/lib/types";

const NOT_FOUND = "This record no longer exists. Refresh the list.";
const DEPO_BLANK_HINT = "The deposition pages print blank until they are known.";

function same(a: BillingSheetEdit, b: BillingSheetEdit): boolean {
  return (Object.keys(a) as (keyof BillingSheetEdit)[]).every((key) => a[key] === b[key]);
}

/** While the record's pages are still being read: the deposition pages are not known yet. Once
 *  they are, each count is shown under its own box. */
function ReadingLine({ sheet }: Readonly<{ sheet: BillingSheet }>) {
  if (sheet.counted?.depo != null) return null;
  const office = sheet.counted?.office;
  const read = sheet.pages_counted - sheet.pages_unread;
  return (
    <output className="banner-info block text-sm">
      {office === undefined ? "" : `Office count ${office}. `}
      The deposition pages are worked out once the record&apos;s pages are read ({read} of{" "}
      {sheet.pages_counted} read). Until then that box prints blank - type it, or download again
      later.
    </output>
  );
}

function BillingForm({
  id,
  sheet,
  onClose,
}: Readonly<{ id: string; sheet: BillingSheet; onClose: () => void }>) {
  const save = useSaveBillingSheet(id);
  const [edit, setEdit] = useState<BillingSheetEdit>(() => toEdit(sheet));
  const change = (patch: Partial<BillingSheetEdit>) => setEdit((prev) => ({ ...prev, ...patch }));
  const dirty = !same(edit, toEdit(sheet));
  const valid = editValid(edit);

  async function submit() {
    try {
      const saved = await save.mutateAsync(edit);
      setEdit(toEdit(saved));
      toast.success("Billing sheet saved.");
    } catch (err) {
      toast.error(humanizeError(err, { fallback: "Could not save the billing sheet.", notFound: NOT_FOUND }));
    }
  }

  let downloadHint: string | undefined;
  if (dirty) downloadHint = "Save the changes first.";
  else if (depoPending(sheet)) downloadHint = DEPO_BLANK_HINT;

  return (
    <>
      <div className={DIALOG_BODY}>
        <ReadingLine sheet={sheet} />
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="grid gap-1.5">
            <label className="ev-lbl" htmlFor="billing-from">
              Records from
            </label>
            <select
              id="billing-from"
              className="ev-inp"
              value={edit.records_from}
              onChange={(e) => change({ records_from: e.target.value })}
            >
              <option value="">Not chosen</option>
              {RECORDS_FROM.map((party) => (
                <option key={party} value={party}>
                  {RECORDS_FROM_LABELS[party]}
                </option>
              ))}
            </select>
          </div>
          <BillingFields
            value={edit}
            onChange={change}
            doctors={sheet.doctors}
            officeWorked={sheet.counted?.office ?? null}
            depoWorked={sheet.counted?.depo ?? null}
            idPrefix="billing"
            outsideVendor={sheet.outside_vendor ?? false}
          />
        </div>
      </div>
      <DialogFooter className="shrink-0">
        <button type="button" className="ev-btn ev-btn-outline" onClick={onClose}>
          Done
        </button>
        <button
          type="button"
          className="ev-btn ev-btn-outline"
          title={downloadHint}
          disabled={dirty}
          onClick={() => downloadBillingSheet(id)}
        >
          Download PDF
        </button>
        <button
          type="button"
          className="ev-btn ev-btn-primary"
          disabled={!dirty || !valid || save.isPending}
          onClick={submit}
        >
          {save.isPending ? "Saving..." : "Save"}
        </button>
      </DialogFooter>
    </>
  );
}

/** The office's billing sheet for a record put together from received files (GET/PUT
 *  /api/documents/{id}/billing): what the uploader typed - the counts and the reason included,
 *  asked at upload since 2026-12-01 - editable, with the office count and the deposition pages
 *  worked out from the record shown under their boxes (the deposition pages once its pages are
 *  read, the sheet read again every few seconds until then). A count typed here replaces the
 *  worked-out one; a blank goes back to it. Download PDF gives the one-page sheet as it stands,
 *  any time nothing is left unsaved; a count not known yet prints blank. */
export function BillingSheetDialog({
  doc,
  onClose,
}: Readonly<{ doc: DocumentListItem | null; onClose: () => void }>) {
  const sheet = useBillingSheet(doc?.id ?? null);
  let body = <p className="text-sm text-muted-foreground">Loading...</p>;
  if (doc && sheet.data) {
    body = <BillingForm key={doc.id} id={doc.id} sheet={sheet.data} onClose={onClose} />;
  } else if (sheet.isError) {
    body = (
      <p className="banner text-sm">
        {humanizeError(sheet.error, {
          fallback: "Could not read the billing sheet.",
          notFound: NOT_FOUND,
        })}
      </p>
    );
  }
  return (
    <Dialog
      open={doc !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className={DIALOG_FRAME}>
        <DialogHeader className="shrink-0">
          <DialogTitle>Billing sheet</DialogTitle>
          <DialogDescription>
            The office&apos;s billing sheet for this record: everything typed at upload, which can be
            changed here, and the counts worked out from the record.
          </DialogDescription>
        </DialogHeader>
        {body}
      </DialogContent>
    </Dialog>
  );
}
