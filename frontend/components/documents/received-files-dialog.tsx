"use client";

import { type DragEvent, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { ArrowDown, ArrowUp, Check, FileText, Upload, X } from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { BillingFields } from "@/components/documents/billing-fields";
import { DIALOG_BODY, DIALOG_FRAME } from "@/components/documents/dialog-layout";
import { useCombineReceivedFiles, useDoctors } from "@/hooks/use-documents";
import { ApiError } from "@/lib/api";
import { type BillingDraft, billingReady, EMPTY_BILLING } from "@/lib/billing-sheet";
import {
  receivedFilePreviewUrl,
  stageReceivedFile,
  unstageReceivedFile,
} from "@/lib/documents-api";
import { humanizeError } from "@/lib/errors";
import {
  agreedPatientId,
  cleanPatientId,
  otherRecordsLine,
  PATIENT_ID_MAX_LENGTH,
} from "@/lib/patient-id";
import {
  ACCEPTED_FILES,
  guessKind,
  inReceivedOrder,
  isAcceptedFile,
  officePages,
  RECEIVED_KIND_LABELS,
  RECEIVED_KINDS,
  RECORDS_FROM,
  RECORDS_FROM_LABELS,
  REVIEW_SOURCE_LABELS,
  REVIEW_SOURCES,
  type ReceivedKind,
  type RecordsFrom,
  type ReviewSource,
  shownKind,
  type UploadedBefore,
  uploadedBeforeLine,
} from "@/lib/received-files";
import { cn } from "@/lib/utils";

/** One file in the list. It is sent to the server as soon as it is added ("reading"), which keeps
 *  it, counts its pages and reads its first page to say what it is ("ready"), or refuses it
 *  ("failed"). When there are several files, every one must be CONFIRMED by the uploader - "Looks
 *  right", or a kind picked - before the record is made: the reading pre-fills the kind, a person
 *  checks it against the file's first page (measured 2026-11-19: the model alone recognised the
 *  case's own papers about 3 times in 4). Once confirmed, the server's reading never overrides the
 *  kind. ONE file is the record as it came: no kind is asked, and it is sent as the medical
 *  records. `check` marks a reading the system is not sure of (the model unsure or off, or the name
 *  saying otherwise). `sha256` is the file's fingerprint, which names a file added twice;
 *  `uploadedBefore` the records the office already has it in (any account, newest first).
 *
 *  On Edit upload the list also holds the files the record was already put together from: no
 *  `file` (nothing to send), `part` - its index, sent back to keep it - and `preview`, the URL of
 *  its first page in the record. `name` is what the card shows: the file's name, or for one of the
 *  record's files where its pages are. */
export type Item = {
  key: number;
  name: string;
  file?: File;
  part?: number;
  preview?: string;
  kind: ReceivedKind;
  confirmed: boolean;
  check: boolean;
  state: "reading" | "ready" | "failed";
  token?: string;
  pages?: number;
  sha256?: string;
  uploadedBefore: UploadedBefore[];
  error?: string;
};

function toConfirmLine(count: number): string {
  const files = count === 1 ? "1 file" : `${count} files`;
  return `${files} to confirm before the record can be made.`;
}

/** For each file that is the same file as one listed above it, that earlier file's name. Joined
 *  twice, its pages would be reviewed twice. */
export function sameFileAs(items: readonly Item[]): Map<number, string> {
  const first = new Map<string, string>();
  const repeats = new Map<number, string>();
  for (const item of items) {
    if (!item.sha256) continue;
    const earlier = first.get(item.sha256);
    if (earlier === undefined) first.set(item.sha256, item.name);
    else repeats.set(item.key, earlier);
  }
  return repeats;
}

function stagingError(err: unknown): string {
  if (err instanceof ApiError && err.status === 413) {
    return "This file is larger than the server accepts in one upload.";
  }
  return humanizeError(err, { fallback: "Could not read this file." });
}

function forget(token: string | undefined) {
  if (token) unstageReceivedFile(token).catch(() => undefined);
}

/** Files sent to the server at once. One at a time, each file also waiting for its first page to
 *  be read, ten files added up to minutes before the record could be made. */
const STAGE_AT_ONCE = 3;

/** The list of received files and their staging on the server. Files are sent `STAGE_AT_ONCE` at
 *  a time, in the order added; a file removed before its turn is never sent, and one removed (or
 *  the dialog closed) before its answer arrives is dropped on the server when the answer comes.
 *  `initial` starts the list (Edit upload: the files the record was put together from). */
export function useReceivedFiles(initial: readonly Item[] = []) {
  const [items, setItems] = useState<Item[]>(() => [...initial]);
  const nextKey = useRef(initial.length);
  const live = useRef(new Set<number>(initial.map((item) => item.key)));
  // Each file's token on the server, by key, so removing and clearing drop it there too.
  const tokens = useRef(new Map<number, string>());
  const waiting = useRef<Item[]>([]);
  const sending = useRef(0);

  /** Start the next waiting files while fewer than `STAGE_AT_ONCE` are being sent. */
  function pump() {
    while (sending.current < STAGE_AT_ONCE) {
      const item = waiting.current.shift();
      if (item === undefined) return;
      if (!live.current.has(item.key)) continue;
      sending.current += 1;
      void stage(item).finally(() => {
        sending.current -= 1;
        pump();
      });
    }
  }

  function send(item: Item) {
    waiting.current.push(item);
    pump();
  }

  function update(key: number, change: (item: Item) => Item) {
    setItems((prev) => {
      const next = prev.map((item) => (item.key === key ? change(item) : item));
      const before = prev.find((item) => item.key === key);
      const after = next.find((item) => item.key === key);
      return before && after && before.kind !== after.kind ? inReceivedOrder(next) : next;
    });
  }

  async function stage(item: Item) {
    if (!item.file) return; // one of the record's own files: already on the server
    try {
      const staged = await stageReceivedFile(item.file);
      if (!live.current.has(item.key)) {
        forget(staged.token);
        return;
      }
      tokens.current.set(item.key, staged.token);
      update(item.key, (current) => {
        const shown = current.confirmed
          ? { kind: current.kind, check: false }
          : shownKind(staged, guessKind(current.name));
        return {
          ...current,
          state: "ready",
          token: staged.token,
          pages: staged.pages,
          sha256: staged.sha256,
          uploadedBefore: staged.uploaded_before ?? [],
          kind: shown.kind,
          check: shown.check,
        };
      });
    } catch (err) {
      if (live.current.has(item.key)) {
        update(item.key, (current) => ({ ...current, state: "failed", error: stagingError(err) }));
      }
    }
  }

  function add(files: File[]) {
    const added: Item[] = files.map((file) => ({
      key: nextKey.current++,
      name: file.name,
      file,
      kind: guessKind(file.name),
      confirmed: false,
      check: false,
      state: "reading",
      uploadedBefore: [],
    }));
    for (const item of added) live.current.add(item.key);
    setItems((prev) => inReceivedOrder([...prev, ...added]));
    for (const item of added) send(item);
  }

  function setKind(key: number, kind: ReceivedKind) {
    update(key, (item) => ({ ...item, kind, confirmed: true, check: false }));
  }

  /** The uploader looked and the kind shown is right. */
  function confirm(key: number) {
    update(key, (item) => ({ ...item, confirmed: true, check: false }));
  }

  /** Send a refused file again (a dropped connection, a session that had expired). */
  function retry(key: number) {
    const item = items.find((candidate) => candidate.key === key);
    if (item?.state !== "failed") return;
    update(key, (current) => ({ ...current, state: "reading", error: undefined }));
    send(item);
  }

  function move(index: number, step: -1 | 1) {
    setItems((prev) => {
      const next = [...prev];
      [next[index], next[index + step]] = [next[index + step], next[index]];
      return next;
    });
  }

  function remove(key: number) {
    live.current.delete(key);
    forget(tokens.current.get(key));
    tokens.current.delete(key);
    setItems((prev) => prev.filter((item) => item.key !== key));
  }

  /** Empty the list. `keepOnServer` after the record was made: the server used the files and has
   *  already deleted them. */
  function clear(keepOnServer = false) {
    live.current.clear();
    waiting.current = [];
    if (!keepOnServer) tokens.current.forEach((token) => forget(token));
    tokens.current.clear();
    setItems([]);
  }

  return { items, add, setKind, confirm, retry, move, remove, clear };
}

export type Files = ReturnType<typeof useReceivedFiles>;

/** Under a file's name: reading, its pages, why it was refused (with Try again), that it is the
 *  same file as another, or - until the uploader confirms its kind with Looks right - a call to
 *  confirm it, marked when the system is not sure. A file alone (`single`) is the record as it
 *  came: its pages only, nothing to confirm. */
function FileStatus({
  item,
  sameAs,
  single,
  files,
}: Readonly<{ item: Item; sameAs: string | undefined; single: boolean; files: Files }>) {
  const name = item.name;
  if (item.state === "reading") {
    return <span className="text-muted-foreground">Reading...</span>;
  }
  if (item.state === "failed") {
    return (
      <span className="flex flex-wrap items-center gap-2">
        <span className="text-danger">{item.error}</span>
        <button
          type="button"
          className="ev-btn ev-btn-ghost ev-btn-sm"
          aria-label={`Try ${name} again`}
          onClick={() => files.retry(item.key)}
        >
          Try again
        </button>
      </span>
    );
  }
  if (sameAs !== undefined) {
    return <span className="text-danger">Same file as {sameAs}. Remove one of them.</span>;
  }
  const pages = item.pages === 1 ? "1 page" : `${item.pages} pages`;
  if (single) return <span className="text-muted-foreground">{pages}</span>;
  if (item.confirmed) {
    return (
      <span className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">{pages}</span>
        <span className="ev-chip ev-chip-ok">
          <Check className="size-3" aria-hidden />
          Confirmed
        </span>
      </span>
    );
  }
  return (
    <span className="flex flex-wrap items-center gap-2">
      <span className="text-muted-foreground">{pages}</span>
      {item.check ? (
        <span className="ev-chip ev-chip-review">Not sure - check the page</span>
      ) : null}
      <button
        type="button"
        className="ev-btn ev-btn-outline ev-btn-sm"
        aria-label={`Confirm ${name} as ${RECEIVED_KIND_LABELS[item.kind]}`}
        onClick={() => files.confirm(item.key)}
      >
        <Check className="size-3.5" aria-hidden />
        Looks right
      </button>
    </span>
  );
}

const PLAIN = "border-gray-200 bg-white";
const AMBER = "border-warning/60 bg-warning-soft/40";

/** A file's card: red while it cannot be used as it is, amber when the office already has the
 *  file, green once confirmed, amber while the system is not sure what it is, plain otherwise - and
 *  plain for a file alone, which has nothing to confirm. */
function rowTone(item: Item, sameAs: string | undefined, single: boolean): string {
  if (item.state === "failed" || sameAs !== undefined) return "border-danger/40 bg-danger-soft/40";
  if (item.state !== "ready") return PLAIN;
  if (item.uploadedBefore.length > 0) return AMBER;
  if (single) return PLAIN;
  if (item.confirmed) return "border-success/40 bg-success-soft/50";
  return item.check ? AMBER : PLAIN;
}

const ICON_BUTTON =
  "grid size-7 place-items-center rounded text-gray-500 hover:bg-gray-100 hover:text-gray-900 " +
  "disabled:opacity-30 disabled:hover:bg-transparent";

export const SECTION_HEADING = "text-xs font-semibold tracking-wide text-gray-500 uppercase";

/** A file's first page, when there is one to show: a file just added once it is on the server,
 *  one of the record's own files always. */
function previewOf(item: Item): string | undefined {
  return item.token ? receivedFilePreviewUrl(item.token) : item.preview;
}

/** A file's card. `locked` (Edit upload, once identification has started): its kind, its place and
 *  the file itself can no longer change, so it only says what it is and shows its first page. */
function FileRow({
  item,
  index,
  count,
  sameAs,
  files,
  locked = false,
}: Readonly<{
  item: Item;
  index: number;
  count: number;
  sameAs: string | undefined;
  files: Files;
  locked?: boolean;
}>) {
  const name = item.name;
  const [showPage, setShowPage] = useState(false);
  const preview = previewOf(item);
  // A file alone is the record as it came: no kind to choose, no place to move it to.
  const single = count === 1;
  const fixed = single || locked;
  const earlier = item.state === "ready" ? uploadedBeforeLine(item.uploadedBefore) : "";
  const tone = rowTone(item, sameAs, fixed);
  return (
    <li className={cn("grid gap-2 rounded-lg border px-3 py-2.5 text-sm", tone)}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2 sm:flex-nowrap">
        <span
          className={cn(
            "grid size-6 shrink-0 place-items-center rounded-full bg-navy-50",
            "text-xs font-semibold text-navy-700",
          )}
          aria-hidden
        >
          {index + 1}
        </span>
        <FileText className="size-4 shrink-0 text-gray-400" aria-hidden />
        <span className="grid min-w-0 flex-1 basis-48 gap-1">
          <span className="truncate font-medium text-ink" title={name} data-file-name>
            {name}
          </span>
          <span className="text-xs">
            <FileStatus item={item} sameAs={sameAs} single={fixed} files={files} />
          </span>
          {earlier ? <span className="text-xs font-medium text-warning">{earlier}</span> : null}
        </span>
        <span className="flex shrink-0 items-center gap-1">
          {locked && !single ? (
            <span className="text-xs text-muted-foreground">{RECEIVED_KIND_LABELS[item.kind]}</span>
          ) : null}
          {fixed ? null : (
            <select
              className="ev-inp w-44"
              aria-label={`What ${name} is`}
              value={item.kind}
              onChange={(e) => files.setKind(item.key, e.target.value as ReceivedKind)}
            >
              {RECEIVED_KINDS.map((kind) => (
                <option key={kind} value={kind}>
                  {RECEIVED_KIND_LABELS[kind]}
                </option>
              ))}
            </select>
          )}
          {preview ? (
            <button
              type="button"
              className="ev-btn ev-btn-ghost ev-btn-sm"
              aria-expanded={showPage}
              aria-label={`${showPage ? "Hide" : "Show"} the first page of ${name}`}
              onClick={() => setShowPage((shown) => !shown)}
            >
              Page 1
            </button>
          ) : null}
          {fixed ? null : (
            <>
              <button
                type="button"
                aria-label={`Move ${name} up`}
                className={ICON_BUTTON}
                disabled={index === 0}
                onClick={() => files.move(index, -1)}
              >
                <ArrowUp className="size-4" aria-hidden />
              </button>
              <button
                type="button"
                aria-label={`Move ${name} down`}
                className={ICON_BUTTON}
                disabled={index === count - 1}
                onClick={() => files.move(index, 1)}
              >
                <ArrowDown className="size-4" aria-hidden />
              </button>
            </>
          )}
          {locked ? null : (
            <button
              type="button"
              aria-label={`Remove ${name}`}
              className={cn(ICON_BUTTON, "hover:bg-danger-soft hover:text-danger")}
              onClick={() => files.remove(item.key)}
            >
              <X className="size-4" aria-hidden />
            </button>
          )}
        </span>
      </div>
      {showPage && preview ? (
        // eslint-disable-next-line @next/next/no-img-element -- a same-origin PNG, by cookie
        <img
          src={preview}
          alt={`First page of ${name}`}
          className="max-h-[32rem] w-full rounded border border-gray-200 object-contain"
        />
      ) : null}
    </li>
  );
}

/** Files dragged onto the dialog, anywhere on it, go to `onFiles` like picked ones (none while
 *  `paused`). The events stop at the dialog: React passes a dialog's events up to the page it was
 *  opened from, and the records page's own drop handler would otherwise upload the first file alone
 *  as a record of its own - which is what a drop on this dialog did until the office's first use
 *  (2026-11-20) found it. Dragging from one of the dialog's parts to another enters the new part
 *  before it leaves the old one, so the parts entered are counted and `dragging` stays on until the
 *  last is left. */
export function useFileDrop(onFiles: (list: FileList) => void, paused: boolean) {
  const [dragging, setDragging] = useState(false);
  const depth = useRef(0);

  function reset() {
    depth.current = 0;
    setDragging(false);
  }

  const handlers = {
    onDragEnter: (e: DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      depth.current += 1;
      setDragging(true);
    },
    onDragOver: (e: DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      setDragging(true);
    },
    onDragLeave: (e: DragEvent) => {
      e.stopPropagation();
      depth.current = Math.max(0, depth.current - 1);
      if (depth.current === 0) setDragging(false);
    },
    onDrop: (e: DragEvent) => {
      e.preventDefault();
      e.stopPropagation();
      reset();
      if (!paused) onFiles(e.dataTransfer.files);
    },
  };

  return { dragging, reset, handlers };
}

/** Where files are added: dragged onto the dialog (anywhere on it, `useFileDrop`), or picked with
 *  Add files. It lights up while files are dragged over the dialog, under `DropCover`. */
function DropZone({
  dragging,
  empty,
  onPick,
}: Readonly<{ dragging: boolean; empty: boolean; onPick: () => void }>) {
  const line = empty ? "Drag the file or files here, in any order, or" : "Drag more files here, or";
  return (
    <div
      data-dropzone
      className={cn(
        "flex flex-wrap items-center justify-center gap-x-3 gap-y-2 rounded-lg border-[1.5px]",
        "border-dashed px-4 text-center text-sm transition-colors",
        empty ? "py-6" : "py-3",
        dragging ? "border-blue-500 bg-blue-100/60" : "border-gray-300 bg-gray-50/60",
      )}
    >
      <Upload className="size-4 text-navy-600" aria-hidden />
      <span className="text-gray-600">{line}</span>
      <button type="button" className="ev-btn ev-btn-outline ev-btn-sm" onClick={onPick}>
        Add files
      </button>
      {empty ? (
        <span className="basis-full text-xs text-muted-foreground">
          PDFs and scanned images (JPG, PNG, TIFF)
        </span>
      ) : null}
    </div>
  );
}

/** Under the list once every file is read: the pages in all, and how many files are left to
 *  confirm - in amber while any are. */
function FilesTotal({ items, toCheck }: Readonly<{ items: readonly Item[]; toCheck: number }>) {
  const pages = items.reduce((sum, item) => sum + (item.pages ?? 0), 0);
  const left = toCheck > 0;
  return (
    <span className={cn("text-sm", left ? "font-medium text-warning" : "text-muted-foreground")}>
      {pages === 1 ? "1 page in all" : `${pages} pages in all`}
      {left ? `. ${toConfirmLine(toCheck)}` : null}
    </span>
  );
}

/** Above the buttons once the uploader asked to upload files the office already has: which files,
 *  where each one is, and whether to upload anyway. Uploading again is the uploader's choice -
 *  re-running a case is legitimate - so nothing is refused. */
export function UploadedBeforeQuestion({ items }: Readonly<{ items: readonly Item[] }>) {
  const lead =
    items.length === 1
      ? "This file was uploaded before."
      : `These ${items.length} files were uploaded before.`;
  return (
    <div role="alert" className={cn("grid shrink-0 gap-1.5 rounded-lg border px-3 py-2.5", AMBER)}>
      <p className="text-sm font-medium text-ink">{lead} Upload anyway?</p>
      <ul className="grid gap-1 text-xs text-gray-700">
        {items.map((item) => (
          <li key={item.key}>
            <span className="font-medium">{item.name}</span>:{" "}
            {uploadedBeforeLine(item.uploadedBefore)}
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Over the whole dialog while files are dragged across it: the drop lands wherever it is let go,
 *  and the list may be scrolled out of sight. It lets the drag events through to the dialog. */
export function DropCover() {
  return (
    <div
      aria-hidden
      className={cn(
        "pointer-events-none absolute inset-0 z-10 grid place-items-center rounded-xl",
        "border-2 border-dashed border-blue-500 bg-blue-100/95",
      )}
    >
      <span className="flex items-center gap-2 text-base font-medium text-blue-600">
        <Upload className="size-5" />
        Drop the files to add them
      </span>
    </div>
  );
}

type Owner = { id: number; name: string };

/** How many files the uploader must still look at before the record can be made: with several
 *  files every file's kind is confirmed by a person, and a repeated file is removed. A file alone
 *  has no kind to confirm. */
export function filesToCheck(items: readonly Item[], sameAs: Map<number, string>): number {
  if (items.length === 1) return sameAs.size;
  const unconfirmed = items.filter((item) => item.state === "ready" && !item.confirmed);
  return unconfirmed.length + sameAs.size;
}

/** The send button's words: what it will do and for whom, or that it is doing it. */
function sendLabel(count: number, owner: Owner | null, pending: boolean, asking: boolean): string {
  if (pending) return count > 1 ? "Combining..." : "Uploading...";
  if (asking) return "Upload anyway";
  const action = count > 1 ? "Combine & upload" : "Upload";
  return owner ? `${action} for ${owner.name}` : action;
}

/** The message once the record is made: one file uploaded, or several put together - its pages,
 *  where it went, and the patient's other records. */
function madeMessage(
  count: number,
  created: {
    page_count: number;
    in_team_queue?: boolean;
    outside_vendor?: boolean;
    patient_records: number;
  },
  owner: Owner | null,
): string {
  const pages = created.page_count === 1 ? "1 page" : `${created.page_count} pages`;
  const made =
    count === 1 ? `Record uploaded, ${pages}` : `One record made from ${count} files, ${pages}`;
  let where = `${made}.`;
  if (owner) where = `${made}, in ${owner.name}'s records.`;
  else if (created.in_team_queue) where = `${made}, in the team queue.`;
  else if (created.outside_vendor) where = `${made}, in your records for the outside vendor.`;
  const others = otherRecordsLine(created.patient_records);
  return others ? `${where} ${others}` : where;
}

/** The question asked before uploading files the office already has. It is asked once for the
 *  files as they stand: it goes away as soon as that set changes (one removed, another added), and
 *  sending asks again. */
export function useUploadedBeforeQuestion(items: readonly Item[]) {
  const [askedAbout, setAskedAbout] = useState<string | null>(null);
  const seenBefore = items.filter(
    (item) => item.state === "ready" && item.uploadedBefore.length > 0,
  );
  const key = seenBefore.map((item) => item.key).join(",");
  const asking = seenBefore.length > 0 && askedAbout === key;
  return {
    seenBefore,
    asking,
    /** Sending must ask first: some file was uploaded before and the uploader was not asked. */
    mustAsk: seenBefore.length > 0 && !asking,
    ask: () => setAskedAbout(key),
    dismiss: () => setAskedAbout(null),
  };
}

/** Files dropped on the records page that opened the dialog: added once, as if picked. The same
 *  list is never added twice - React's strict mode runs this effect twice - and a new drop is a new
 *  list. Nothing is added while the dialog is closed. */
function useDroppedFiles(open: boolean, dropped: File[] | null, add: (files: File[]) => void) {
  const taken = useRef<File[] | null>(null);
  const addLatest = useRef(add);
  addLatest.current = add;
  useEffect(() => {
    if (!open || !dropped || taken.current === dropped) return;
    taken.current = dropped;
    addLatest.current(dropped);
  }, [open, dropped]);
}

/** The files, first in the dialog: a drop shows them at once, and they are read while the rest is
 *  typed - the patient ID box fills from their names. Then the totals, and where to add more. */
/** Add picked or dropped files to the list, saying which could not be added: the files become
 *  ONE record, so an unnoticed drop is content missing. */
export function addAcceptedFiles(files: Files, list: FileList | readonly File[] | null) {
  if (!list) return;
  const picked = Array.from(list);
  const accepted = picked.filter(isAcceptedFile);
  const rejected = picked.length - accepted.length;
  if (rejected > 0) {
    const what =
      "Only PDFs and scanned images (JPG, PNG, TIFF) can be added; save Word or Outlook files " +
      "as PDF first.";
    toast.error(
      rejected === 1
        ? `${what} One file was not added.`
        : `${what} ${rejected} files were not added.`,
    );
  }
  files.add(accepted);
}

export function FilesSection({
  files,
  sameAs,
  toCheck,
  dragging,
  onAdd,
  locked = false,
}: Readonly<{
  files: Files;
  sameAs: Map<number, string>;
  toCheck: number;
  dragging: boolean;
  onAdd: (list: FileList | null) => void;
  /** Edit upload once identification has started: the files are shown, nothing can change. */
  locked?: boolean;
}>) {
  const { items } = files;
  const fileInput = useRef<HTMLInputElement>(null);
  const allRead = items.length > 0 && items.every((item) => item.state === "ready");
  const several = items.length > 1;
  return (
    <section className="grid gap-2" aria-labelledby="receivedFilesHeading">
      <h3 id="receivedFilesHeading" className={SECTION_HEADING}>
        {several ? "Files, in the order they are put together" : "Files"}
      </h3>
      {items.length === 0 ? null : (
        <ol className="grid gap-2">
          {items.map((item, index) => (
            <FileRow
              key={item.key}
              item={item}
              index={index}
              count={items.length}
              sameAs={sameAs.get(item.key)}
              files={files}
              locked={locked}
            />
          ))}
        </ol>
      )}
      {allRead && several ? <FilesTotal items={items} toCheck={toCheck} /> : null}
      {locked ? (
        <p className="text-sm text-muted-foreground">
          The files can no longer be changed: identification has started on this record. Everything
          else can.
        </p>
      ) : (
        <DropZone
          dragging={dragging}
          empty={items.length === 0}
          onPick={() => fileInput.current?.click()}
        />
      )}
      <input
        ref={fileInput}
        type="file"
        accept={ACCEPTED_FILES}
        multiple
        className="hidden"
        onChange={(e) => {
          onAdd(e.target.files);
          // Cleared so picking the same file again still fires `change`; the files were copied.
          e.target.value = "";
        }}
      />
    </section>
  );
}

/** What the uploader types about the patient and the records, as the form holds it. */
export type RecordForm = {
  lastName: string;
  firstName: string;
  dateReceived: string;
  recordsFrom: RecordsFrom | "";
  /** In house unless the uploader says an outside vendor reviews the records. */
  reviewSource: ReviewSource;
  billing: BillingDraft;
};

export const EMPTY_RECORD_FORM: RecordForm = {
  lastName: "",
  firstName: "",
  dateReceived: "",
  recordsFrom: "",
  reviewSource: "in_house",
  billing: EMPTY_BILLING,
};

/** The record's form and how to change it, one part at a time. */
export function useRecordForm(initial: RecordForm = EMPTY_RECORD_FORM) {
  const [value, setValue] = useState<RecordForm>(initial);
  return {
    value,
    set: (patch: Partial<RecordForm>) => setValue((prev) => ({ ...prev, ...patch })),
    setBilling: (patch: Partial<BillingDraft>) =>
      setValue((prev) => ({ ...prev, billing: { ...prev.billing, ...patch } })),
    reset: () => setValue(EMPTY_RECORD_FORM),
  };
}

export type RecordFormState = ReturnType<typeof useRecordForm>;

/** Whether the typed fields are enough to make (or save) the record: the patient's names and ID,
 *  the date received, who sent the records, and the billing sheet's required fields. */
export function recordFormReady(form: RecordForm, patientId: string, idTooLong: boolean): boolean {
  return (
    form.lastName.trim() !== "" &&
    form.firstName.trim() !== "" &&
    patientId !== "" &&
    !idTooLong &&
    form.dateReceived !== "" &&
    form.recordsFrom !== "" &&
    billingReady(form.billing)
  );
}

/** "The patient and the records", then "For the billing sheet": the fields an upload asks, and
 *  Edit upload changes. `officeWorked` is the office count of the files as they stand
 *  (`officePages`), null while not known. `idPrefix` keeps the boxes' ids apart between the two
 *  forms. */
export function RecordFields({
  form,
  patientId,
  onPatientId,
  idTooLong,
  doctors,
  officeWorked,
  idPrefix,
}: Readonly<{
  form: RecordFormState;
  patientId: string;
  onPatientId: (value: string) => void;
  idTooLong: boolean;
  doctors: string[];
  officeWorked: number | null;
  idPrefix: string;
}>) {
  const { value } = form;
  return (
    <>
      <h3 className={cn(SECTION_HEADING, "-mb-1 border-t border-gray-100 pt-4")}>
        The patient and the records
      </h3>
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={`${idPrefix}LastName`}>
            Patient last name
          </label>
          <input
            id={`${idPrefix}LastName`}
            className="ev-inp"
            autoComplete="off"
            value={value.lastName}
            onChange={(e) => form.set({ lastName: e.target.value })}
          />
        </div>
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={`${idPrefix}FirstName`}>
            Patient first name
          </label>
          <input
            id={`${idPrefix}FirstName`}
            className="ev-inp"
            autoComplete="off"
            value={value.firstName}
            onChange={(e) => form.set({ firstName: e.target.value })}
          />
        </div>
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={`${idPrefix}PatientId`}>
            Patient ID
          </label>
          <input
            id={`${idPrefix}PatientId`}
            className="ev-inp"
            autoComplete="off"
            placeholder="Read from the file names, or type it"
            value={patientId}
            onChange={(e) => onPatientId(e.target.value)}
          />
          {idTooLong ? (
            <output className="rc-hb-warn">
              A patient ID is at most {PATIENT_ID_MAX_LENGTH} letters and digits.
            </output>
          ) : null}
        </div>
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={`${idPrefix}Date`}>
            Date received
          </label>
          <input
            id={`${idPrefix}Date`}
            type="date"
            className="ev-inp"
            value={value.dateReceived}
            onChange={(e) => form.set({ dateReceived: e.target.value })}
          />
        </div>
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={`${idPrefix}From`}>
            Records from
          </label>
          <select
            id={`${idPrefix}From`}
            className="ev-inp"
            value={value.recordsFrom}
            onChange={(e) => form.set({ recordsFrom: e.target.value as RecordsFrom | "" })}
          >
            <option value="">Choose...</option>
            {RECORDS_FROM.map((party) => (
              <option key={party} value={party}>
                {RECORDS_FROM_LABELS[party]}
              </option>
            ))}
          </select>
        </div>
        <div className="grid gap-1.5">
          <label className="ev-lbl" htmlFor={`${idPrefix}ReviewedBy`}>
            Reviewed by
          </label>
          <select
            id={`${idPrefix}ReviewedBy`}
            className="ev-inp"
            value={value.reviewSource}
            onChange={(e) => form.set({ reviewSource: e.target.value as ReviewSource })}
          >
            {REVIEW_SOURCES.map((source) => (
              <option key={source} value={source}>
                {REVIEW_SOURCE_LABELS[source]}
              </option>
            ))}
          </select>
          {value.reviewSource === "outside_vendor" ? (
            <output className="hd-muted text-xs">
              Stays in your records. It does not go to the team queue.
            </output>
          ) : null}
        </div>
      </div>

      <div className="border-t border-gray-100 pt-4">
        <fieldset className="grid gap-3 sm:grid-cols-2">
          <legend className={cn(SECTION_HEADING, "mb-3")}>For the billing sheet</legend>
          <BillingFields
            value={value.billing}
            onChange={form.setBilling}
            doctors={doctors}
            officeWorked={officeWorked}
            depoWorked={null}
            idPrefix={idPrefix}
            outsideVendor={value.reviewSource === "outside_vendor"}
          />
        </fieldset>
      </div>
    </>
  );
}

/** The dialog's title and what it does, naming the reviewer an admin uploads for. */
function UploadHeader({ owner }: Readonly<{ owner: Owner | null }>) {
  return (
    <DialogHeader className="shrink-0">
      <DialogTitle>{owner ? `Upload records for ${owner.name}` : "Upload records"}</DialogTitle>
      <DialogDescription>
        Add the record&apos;s file, or every file it came in, in any order. One file is uploaded as
        it is. Several files are put together in their place: advocacy letter, declaration,
        medical index, medical records, proof of service, internal email - look at each
        file&apos;s first page and confirm its kind, or change it.
        {owner ? ` The record goes into ${owner.name}'s records, not yours.` : null}
      </DialogDescription>
    </DialogHeader>
  );
}

/** Cancel and send - or, while asking about files uploaded before, Go back and Upload anyway. */
export function UploadFooter({
  asking,
  pending,
  ready,
  label,
  onBack,
  onCancel,
  onSend,
}: Readonly<{
  asking: boolean;
  pending: boolean;
  ready: boolean;
  label: string;
  onBack: () => void;
  onCancel: () => void;
  onSend: () => void;
}>) {
  return (
    <DialogFooter className="shrink-0">
      <button
        type="button"
        className="ev-btn ev-btn-outline"
        onClick={asking ? onBack : onCancel}
        disabled={pending}
      >
        {asking ? "Go back" : "Cancel"}
      </button>
      <button
        type="button"
        className="ev-btn ev-btn-primary"
        onClick={onSend}
        disabled={pending || !ready}
      >
        {label}
      </button>
    </DialogFooter>
  );
}

/** "Upload records", the web app's one upload (the office's answer, 2026-11-26): a record that
 *  came as one file, or one put together from the files it arrived in - the step the office used
 *  to do in Adobe Acrobat. Either way the uploader gives the patient's name, ID, the day the
 *  records were received, who sent them and the billing sheet's fields, so every record can be
 *  listed by its deadline and has its billing sheet.
 *
 *  Each file is sent as soon as it is added (POST /api/documents/combine/files): the server counts
 *  its pages, reads its first page to tell what it is, and names any record that already holds the
 *  same file, which the file's card and - before anything is sent - a question repeat. ONE file is
 *  uploaded as it is, as the medical records. SEVERAL are kept in the office's order
 *  (`lib/received-files.ts`) whatever order they were added in; a kind can still be changed and a
 *  file moved, every kind is confirmed, and Combine & upload joins the files exactly as listed
 *  (POST /api/documents/combine). Nothing starts Identify.
 *
 *  `owner` is set when an admin opens it on another reviewer's records: the record goes into THAT
 *  account, and the dialog says so in its title, its description and its button. `dropped` are
 *  files dropped on the records page that opened it: added once, as if picked. */
export function ReceivedFilesDialog({
  open,
  onOpenChange,
  owner = null,
  dropped = null,
}: Readonly<{
  open: boolean;
  onOpenChange: (open: boolean) => void;
  owner?: Owner | null;
  dropped?: File[] | null;
}>) {
  const combine = useCombineReceivedFiles();
  const doctors = useDoctors(open).data ?? [];
  const files = useReceivedFiles();
  const { items } = files;
  const form = useRecordForm();
  // What the uploader typed in the Patient ID box, or null while they have not touched it - the box
  // then shows the ID the files' names agree on.
  const [typedId, setTypedId] = useState<string | null>(null);
  const question = useUploadedBeforeQuestion(items);
  const drop = useFileDrop((list) => addFiles(list), combine.isPending);
  useDroppedFiles(open, dropped, (list) => addFiles(list));

  const foundId = agreedPatientId(items.map((item) => item.name)) ?? "";
  const patientId = cleanPatientId(typedId ?? foundId);
  const idTooLong = patientId.length > PATIENT_ID_MAX_LENGTH;
  const allRead = items.length > 0 && items.every((item) => item.state === "ready");
  const sameAs = sameFileAs(items);
  const toCheck = filesToCheck(items, sameAs);
  const ready = allRead && toCheck === 0 && recordFormReady(form.value, patientId, idTooLong);

  /** Dismissing clears everything, whichever control did it (one function, so Cancel and Escape
   *  cannot drift apart again - #264's shape). The files already sent are dropped on the server,
   *  unless the record was made from them. */
  function close(recordMade = false) {
    form.reset();
    files.clear(recordMade);
    setTypedId(null);
    question.dismiss();
    drop.reset();
    onOpenChange(false);
  }

  function addFiles(list: FileList | readonly File[] | null) {
    addAcceptedFiles(files, list);
  }

  /** Upload - but first ask, once, about any file the office already has. */
  function send() {
    if (question.mustAsk) question.ask();
    else void submit();
  }

  async function submit() {
    const single = items.length === 1;
    try {
      const { lastName, firstName, dateReceived, recordsFrom, reviewSource, billing } = form.value;
      const created = await combine.mutateAsync({
        lastName,
        firstName,
        patientId,
        dateReceived,
        // Send is enabled only when `ready`, so a party has been chosen and the billing sheet's
        // required fields are filled.
        recordsFrom: recordsFrom as RecordsFrom,
        reviewSource,
        billing,
        // ...and every file has been read, so every file has its token. A file alone is the
        // record as it came: its pages are the medical records, whatever its first page reads as.
        files: items.map(({ token, kind }) => ({
          token: token as string,
          kind: single ? "records" : kind,
        })),
        owner: owner?.id ?? null,
      });
      toast.success(madeMessage(items.length, created, owner));
      close(true);
    } catch (err) {
      const fallback = single ? "Could not upload the file." : "Could not combine the files.";
      toast.error(humanizeError(err, { fallback }));
    }
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next) onOpenChange(true);
        else close();
      }}
    >
      <DialogContent className={cn(DIALOG_FRAME, "sm:max-w-3xl")} {...drop.handlers}>
        <UploadHeader owner={owner} />

        <div className={DIALOG_BODY}>
          <FilesSection
            files={files}
            sameAs={sameAs}
            toCheck={toCheck}
            dragging={drop.dragging}
            onAdd={addFiles}
          />

          <RecordFields
            form={form}
            patientId={typedId ?? foundId}
            onPatientId={setTypedId}
            idTooLong={idTooLong}
            doctors={doctors}
            officeWorked={officePages(items)}
            idPrefix="received"
          />
        </div>

        {question.asking ? <UploadedBeforeQuestion items={question.seenBefore} /> : null}
        <UploadFooter
          asking={question.asking}
          pending={combine.isPending}
          ready={ready}
          label={sendLabel(items.length, owner, combine.isPending, question.asking)}
          onBack={question.dismiss}
          onCancel={() => close()}
          onSend={send}
        />
        {drop.dragging ? <DropCover /> : null}
      </DialogContent>
    </Dialog>
  );
}
