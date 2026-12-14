"use client";

import { useState } from "react";
import { toast } from "sonner";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { DIALOG_BODY, DIALOG_FRAME } from "@/components/documents/dialog-layout";
import {
  addAcceptedFiles,
  DropCover,
  FilesSection,
  filesToCheck,
  type Item,
  RecordFields,
  type RecordForm,
  recordFormReady,
  sameFileAs,
  UploadedBeforeQuestion,
  UploadFooter,
  useFileDrop,
  useReceivedFiles,
  useRecordForm,
  useUploadedBeforeQuestion,
} from "@/components/documents/received-files-dialog";
import { useSaveUploadEdit, useUploadEdit } from "@/hooks/use-documents";
import { type EditedFile, type UploadEdit, uploadedFilePreviewUrl } from "@/lib/documents-api";
import { humanizeError } from "@/lib/errors";
import { cleanPatientId, PATIENT_ID_MAX_LENGTH } from "@/lib/patient-id";
import { officePages, type RecordsFrom } from "@/lib/received-files";
import type { DocumentListItem } from "@/lib/types";
import { cn } from "@/lib/utils";

/** Where one of the record's own files sits in it, which is how its card names it: the files' own
 *  names are not kept (they carry the patient's). */
function pagesName(start: number, end: number): string {
  return start === end ? `Page ${start} of the record` : `Pages ${start}-${end} of the record`;
}

/** The record's files as cards: already read, already confirmed, nothing to send. */
function recordItems(documentId: string, upload: UploadEdit): Item[] {
  return upload.files.map((file, index) => ({
    key: index,
    name: pagesName(file.start, file.end),
    part: file.part,
    preview: uploadedFilePreviewUrl(documentId, file.part),
    kind: file.kind,
    confirmed: true,
    check: false,
    state: "ready",
    pages: file.pages,
    sha256: file.sha256 || undefined,
    uploadedBefore: [],
  }));
}

function recordForm(upload: UploadEdit): RecordForm {
  return {
    lastName: upload.last_name,
    firstName: upload.first_name,
    dateReceived: upload.date_received,
    recordsFrom: upload.records_from,
    // A server from before the choice sends none: in house, as every record was then.
    reviewSource: upload.review_source ?? "in_house",
    billing: {
      visit_type: upload.visit_type,
      appointment_date: upload.appointment_date,
      doctor: upload.doctor,
      interpreter: upload.interpreter,
      claim_numbers: upload.claim_numbers,
      location: upload.location,
      previous_visit: upload.previous_visit,
      declared_pages: upload.declared_pages,
      office_count: upload.office_count,
      depo_pages: upload.depo_pages,
      discrepancy_reason: upload.discrepancy_reason,
      sub_rosa: upload.sub_rosa ?? "",
    },
  };
}

/** The files as the server takes them: each of the record's own by its index, each added by its
 *  token. A record left with one file is the record as it came: its pages are the medical
 *  records. */
function editedFiles(items: readonly Item[]): EditedFile[] {
  const single = items.length === 1;
  return items.map((item) => {
    const kind = single ? "records" : item.kind;
    return item.part === undefined
      ? { token: item.token as string, kind }
      : { part: item.part, kind };
  });
}

/** The message once saved: the record put together again with its pages, or the changes saved. */
function savedMessage(saved: { rebuilt: boolean; page_count: number }): string {
  if (!saved.rebuilt) return "Changes saved.";
  const pages = saved.page_count === 1 ? "1 page" : `${saved.page_count} pages`;
  return `Changes saved. The record was put together again: ${pages}.`;
}

/** The form itself, filled in from what the record holds now. Mounted afresh for every opening
 *  (the dialog keys it), so it never shows a stale record. */
function EditUploadForm({
  documentId,
  upload,
  onClose,
}: Readonly<{ documentId: string; upload: UploadEdit; onClose: () => void }>) {
  const save = useSaveUploadEdit();
  const locked = upload.files_locked;
  const files = useReceivedFiles(recordItems(documentId, upload));
  const { items } = files;
  const form = useRecordForm(recordForm(upload));
  const [typedId, setTypedId] = useState(upload.patient_id);
  const question = useUploadedBeforeQuestion(items);
  const drop = useFileDrop((list) => addAcceptedFiles(files, list), save.isPending || locked);

  const patientId = cleanPatientId(typedId);
  const idTooLong = patientId.length > PATIENT_ID_MAX_LENGTH;
  const allRead = items.length > 0 && items.every((item) => item.state === "ready");
  const sameAs = sameFileAs(items);
  const toCheck = filesToCheck(items, sameAs);
  const ready = allRead && toCheck === 0 && recordFormReady(form.value, patientId, idTooLong);

  /** Closing drops the files added and not saved on the server; once saved, the server used
   *  them. */
  function close(saved = false) {
    files.clear(saved);
    drop.reset();
    onClose();
  }

  function send() {
    if (question.mustAsk) question.ask();
    else void submit();
  }

  async function submit() {
    const { lastName, firstName, dateReceived, recordsFrom, reviewSource, billing } = form.value;
    try {
      const saved = await save.mutateAsync({
        id: documentId,
        edit: {
          lastName,
          firstName,
          patientId,
          dateReceived,
          // Save is enabled only when `ready`, so a party has been chosen.
          recordsFrom: recordsFrom as RecordsFrom,
          reviewSource,
          billing,
          files: editedFiles(items),
          filesVersion: upload.files_version,
        },
      });
      toast.success(savedMessage(saved));
      close(true);
    } catch (err) {
      toast.error(humanizeError(err, { fallback: "Could not save the changes." }));
    }
  }

  // Its own window, so that every way of closing it - Cancel, Escape, a click beside it - drops the
  // files added and not saved, as the upload form does.
  return (
    <Dialog open onOpenChange={(open) => !open && close()}>
      <DialogContent className={cn(DIALOG_FRAME, "sm:max-w-3xl")} {...drop.handlers}>
        <DialogHeader className="shrink-0">
          <DialogTitle>Edit upload</DialogTitle>
          <DialogDescription>
            Change what was given when the record was uploaded. Changed fields are saved at once.
            {locked
              ? null
              : " Files can be moved, added or removed, and their kind changed: the record is " +
                "then put together again from its own pages, without reading them again."}
          </DialogDescription>
        </DialogHeader>

        <div className={DIALOG_BODY}>
          <FilesSection
            files={files}
            sameAs={sameAs}
            toCheck={toCheck}
            dragging={drop.dragging}
            onAdd={(list) => addAcceptedFiles(files, list)}
            locked={locked}
          />
          <RecordFields
            form={form}
            patientId={typedId}
            onPatientId={setTypedId}
            idTooLong={idTooLong}
            doctors={upload.doctors}
            officeWorked={officePages(items)}
            idPrefix="edit"
          />
        </div>

        {question.asking ? <UploadedBeforeQuestion items={question.seenBefore} /> : null}
        <UploadFooter
          asking={question.asking}
          pending={save.isPending}
          ready={ready}
          label={saveLabel(save.isPending, question.asking)}
          onBack={question.dismiss}
          onCancel={() => close()}
          onSend={send}
        />
        {drop.dragging ? <DropCover /> : null}
      </DialogContent>
    </Dialog>
  );
}

function saveLabel(pending: boolean, asking: boolean): string {
  if (pending) return "Saving...";
  return asking ? "Save anyway" : "Save changes";
}

/** "Edit upload" (the office's ask, 2026-11-30): the upload form again, filled in with what was
 *  given when the record was uploaded, for the uploader, the reviewer who has the record or an
 *  admin to change - a type of visit picked wrongly, a misspelt name, the files in the wrong order,
 *  one forgotten - instead of deleting the record and uploading it again.
 *
 *  Every field can be changed at any time. The files - their order, their kinds, one added or
 *  removed - only until identification has started (`files_locked`): the server puts the record's
 *  PDF together again from its own pages then. `doc` null keeps it closed. */
export function EditUploadDialog({
  doc,
  onClose,
}: Readonly<{ doc: DocumentListItem | null; onClose: () => void }>) {
  const query = useUploadEdit(doc?.id ?? null);
  const upload = query.data;
  if (doc && upload) {
    return (
      <EditUploadForm
        key={`${doc.id}:${upload.files_version}:${query.dataUpdatedAt}`}
        documentId={doc.id}
        upload={upload}
        onClose={onClose}
      />
    );
  }
  return (
    <Dialog open={doc !== null} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>Edit upload</DialogTitle>
          <DialogDescription>
            {query.isError
              ? humanizeError(query.error, { fallback: "Could not open this record's upload." })
              : "Opening the record's upload..."}
          </DialogDescription>
        </DialogHeader>
      </DialogContent>
    </Dialog>
  );
}
