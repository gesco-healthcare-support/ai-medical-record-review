"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { toast } from "sonner";
import {
  useDeleteDocument,
  useDocuments,
  useSetCompleted,
  useStartIdentification,
  useTeamQueue,
} from "@/hooks/use-documents";
import { useAccounts } from "@/hooks/use-admin";
import { useCurrentUser } from "@/hooks/use-current-user";
import { depoPending } from "@/lib/billing-sheet";
import { downloadRawPdf, getBillingSheet } from "@/lib/documents-api";
import { humanizeError } from "@/lib/errors";
import type { AdminAccount, DocumentListItem } from "@/lib/types";
import { AssignDialog } from "./assign-dialog";
import { BillingSheetDialog } from "./billing-sheet-dialog";
import { DocumentsTable } from "./documents-table";
import { EditUploadDialog } from "./edit-upload-dialog";
import { EmptyState } from "./empty-state";
import { ReceivedFilesDialog } from "./received-files-dialog";
import { ConfirmDialog } from "./confirm-dialog";

function errMessage(err: unknown, fallback: string) {
  return humanizeError(err, {
    fallback,
    notFound: "That record is no longer available - it may have been deleted. Refresh the list.",
  });
}

// The reviewer an admin last chose, kept for the browser tab so opening a record and coming back
// does not reset the list to the admin's own. Per tab and lost on close, deliberately: this is a
// convenience, and every read and write is guarded because storage can be unavailable.
const OWNER_KEY = "mrr.records.owner";

function readSavedOwner(): number | null {
  try {
    const saved = Number(sessionStorage.getItem(OWNER_KEY));
    return Number.isInteger(saved) && saved > 0 ? saved : null;
  } catch {
    return null;
  }
}

function saveOwner(id: number | null) {
  try {
    if (id === null) sessionStorage.removeItem(OWNER_KEY);
    else sessionStorage.setItem(OWNER_KEY, String(id));
  } catch {
    // Storage unavailable: the choice simply is not remembered.
  }
}

/** Admins only: whose records the page shows. The client's lead reviewer asked to pick one
 *  reviewer and see that reviewer's records, not everyone's together, so he can fix a mistake
 *  after they have left. Starts on the admin's own records. */
export function OwnerPicker({
  meId,
  accounts,
  value,
  onChange,
}: Readonly<{
  meId: number | undefined;
  accounts: AdminAccount[];
  value: number | null;
  onChange: (id: number | null) => void;
}>) {
  const others = accounts.filter((a) => a.id !== meId);
  return (
    <label className="rc-hb-field">
      <span className="ev-lbl">Show records for</span>
      <select
        className="ev-inp"
        value={value ?? ""}
        onChange={(e) => onChange(e.target.value ? Number(e.target.value) : null)}
      >
        <option value="">My records</option>
        {others.map((a) => (
          <option key={a.id} value={a.id}>
            {a.name || a.email}
          </option>
        ))}
      </select>
    </label>
  );
}

function accountName(accounts: AdminAccount[] | undefined, id: number | null) {
  return accounts?.find((a) => a.id === id)?.name || "this reviewer";
}

/** Whose records the page shows. Everyone but an admin always sees their own; an admin can pick
 *  another reviewer, remembered for the tab. */
function useRecordsOwner() {
  const { data: me } = useCurrentUser();
  const isAdmin = Boolean(me?.is_superuser);
  const accounts = useAccounts(isAdmin);
  const [ownerId, setOwnerId] = useState<number | null>(null);
  useEffect(() => {
    if (isAdmin) setOwnerId(readSavedOwner());
  }, [isAdmin]);
  const choose = (id: number | null) => {
    setOwnerId(id);
    saveOwner(id);
  };
  // Another reviewer's records. Deleting is left out while viewing them - deleting is not fixing,
  // and the server refuses it too. Uploading is NOT: it goes into that reviewer's account, which
  // the upload form names in its title and its button (the lead reviewer's request).
  const viewingOther = isAdmin && ownerId !== null && ownerId !== me?.id;
  return {
    meId: me?.id,
    isAdmin,
    accounts: accounts.data ?? [],
    ownerId: viewingOther ? ownerId : null,
    choose,
    viewingOther,
    ownerName: viewingOther ? accountName(accounts.data, ownerId) : null,
  };
}

type RecordsOwner = ReturnType<typeof useRecordsOwner>;

/** The admin's picker, and the note while another reviewer's records are showing. */
function OwnerBar({ owner }: Readonly<{ owner: RecordsOwner }>) {
  if (!owner.isAdmin) return null;
  return (
    <section className="hd-column">
      <OwnerPicker
        meId={owner.meId}
        accounts={owner.accounts}
        value={owner.ownerId}
        onChange={owner.choose}
      />
      {owner.viewingOther ? (
        <output className="banner-info">
          You are viewing {owner.ownerName}&apos;s records. Anything you change is recorded under
          your name.
        </output>
      ) : null}
    </section>
  );
}

/** The one upload button (the office's answer, 2026-11-26): "Upload records" opens the upload form
 *  for a record that came as one file or as several. On one's own records and - for an admin - on
 *  another reviewer's. */
function UploadButton({ onUpload }: Readonly<{ onUpload: () => void }>) {
  return (
    <button type="button" className="ev-btn ev-btn-primary ev-btn-lg" onClick={onUpload}>
      Upload records
    </button>
  );
}

/** An empty list: the first-run screen for one's own records; for someone else's, a plain line.
 *  Either way the upload button is the one at the top (it puts a record in that reviewer's account
 *  when an admin views theirs). */
function NoRecords({ owner, dragging }: Readonly<{ owner: RecordsOwner; dragging: boolean }>) {
  if (owner.viewingOther) {
    return (
      <section className="hd-column">
        <p>{owner.ownerName} has no records.</p>
      </section>
    );
  }
  return <EmptyState dragging={dragging} />;
}

/** The top of the page (the office's answer, 2026-11-30): its title, "Upload records" and right
 *  below it the search, which looks in the team queue and in the records listed under it alike -
 *  so a record just uploaded is found wherever it waits. */
function TopBar({
  owner,
  search,
  onSearch,
  onUpload,
}: Readonly<{
  owner: RecordsOwner;
  search: string;
  onSearch: (value: string) => void;
  onUpload: () => void;
}>) {
  return (
    <section className="hd-column hd-top">
      <div className="hd-header">
        <h1>{owner.viewingOther ? `${owner.ownerName}'s documents` : "My documents"}</h1>
        <UploadButton onUpload={onUpload} />
      </div>
      <div className="hd-toolbar hd-top-search">
        <input
          className="ev-inp hd-search"
          type="search"
          placeholder="Search by file name or patient..."
          aria-label="Search the team queue and the records"
          value={search}
          onChange={(e) => onSearch(e.target.value)}
        />
      </div>
    </section>
  );
}

/** The heading over the reviewer's own records, under the team queue. */
function OwnRecordsHeader({ owner }: Readonly<{ owner: RecordsOwner }>) {
  return (
    <div className="hd-header">
      <h2>{owner.viewingOther ? `${owner.ownerName}'s records` : "My records"}</h2>
    </div>
  );
}

/** The team queue (the office's answer, 2026-11-25): records put together from received files
 *  that nobody has taken yet, whoever uploaded them, closest deadline first. Every reviewer sees
 *  it, so whoever decides what to run next sees what is waiting; starting identification on one
 *  takes it into that reviewer's own records. Shown only while something waits. */
/** What deleting ``doc`` does, for its confirmation. A record waiting in the team queue may be
 *  deleted by anyone, so the question says it leaves the queue for everyone, and whose upload it is
 *  when it is not the reader's own. */
export function deleteMessage(doc: DocumentListItem | null): string {
  if (!doc?.in_team_queue) {
    return "This deletes the record and all of its rows and summaries. This cannot be undone.";
  }
  const whose = doc.uploaded_by_me || !doc.uploaded_by ? "" : ` It was uploaded by ${doc.uploaded_by}.`;
  return `This deletes the record from the team queue, for everyone.${whose} This cannot be undone.`;
}

function TeamQueue({
  docs,
  ...actions
}: Readonly<
  { docs: DocumentListItem[] } & Omit<Parameters<typeof DocumentsTable>[0], "docs" | "queue">
>) {
  if (docs.length === 0) return null;
  return (
    <section className="hd-column hd-queue" aria-label="Team queue">
      <div className="hd-header">
        <div>
          <h2>Team queue</h2>
          <p className="hd-muted">
            Records nobody has taken yet. Starting identification on one moves it to your records.
          </p>
        </div>
      </div>
      <DocumentsTable queue docs={docs} {...actions} />
    </section>
  );
}


/** My documents: the documents table, the team queue, "Upload records" (the button, or files
 *  dropped anywhere on the page, open the upload form with them) and the first-run empty state.
 *  Upload does NOT start identification (a mis-clicked file must not spend model quota). An admin
 *  viewing another reviewer's records uploads into THAT account, and can assign any record shown
 *  to another reviewer. */
export function DocumentsView() {
  const router = useRouter();
  const owner = useRecordsOwner();
  const viewingOther = owner.viewingOther;
  const { data: docs = [], isLoading, isError, refetch } = useDocuments(owner.ownerId);
  const { data: queueDocs = [] } = useTeamQueue();
  const del = useDeleteDocument();
  const identify = useStartIdentification();
  const complete = useSetCompleted();

  const [dragging, setDragging] = useState(false);
  // The page's search: it filters the team queue and the records below alike.
  const [search, setSearch] = useState("");
  const [combineOpen, setCombineOpen] = useState(false);
  // Files dropped on the page, for the upload form it opens. A new list for every drop.
  const [dropped, setDropped] = useState<File[] | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<DocumentListItem | null>(null);
  const [reidentifyTarget, setReidentifyTarget] = useState<DocumentListItem | null>(null);
  const [assignTarget, setAssignTarget] = useState<DocumentListItem | null>(null);
  const [billingTarget, setBillingTarget] = useState<DocumentListItem | null>(null);
  const [editTarget, setEditTarget] = useState<DocumentListItem | null>(null);

  function openUpload(files: File[] | null = null) {
    setDropped(files);
    setCombineOpen(true);
  }

  function onUploadOpenChange(open: boolean) {
    setCombineOpen(open);
    if (!open) setDropped(null);
  }

  async function runIdentify(id: string, fromQueue = false) {
    try {
      await identify.mutateAsync(id);
      toast.success(
        fromQueue
          ? "Identification started. The record is now in your records."
          : "Identification started.",
      );
    } catch (err) {
      // A record another reviewer took from the queue a moment ago is closed to the caller (404):
      // say that, not that it may have been deleted.
      const taken = "Another reviewer has already taken this record. Refresh the list.";
      toast.error(
        fromQueue
          ? humanizeError(err, { fallback: "Could not start identification.", notFound: taken })
          : errMessage(err, "Could not start identification."),
      );
    }
  }

  async function runDelete(id: string) {
    try {
      await del.mutateAsync(id);
      toast.success("Record deleted.");
    } catch (err) {
      toast.error(errMessage(err, "Could not delete the record."));
    }
  }

  /** "Download raw PDF", at once. A record put together from received files starts with its
   *  billing sheet as it stands; when its deposition pages are not known yet (the record's pages
   *  still being read), say that box prints blank. An outside vendor's record has no sheet on
   *  top: its billing sheet is downloaded on its own ("Billing sheet" in the same menu). */
  async function downloadRaw(doc: DocumentListItem) {
    downloadRawPdf(doc.id);
    if (!doc.received_on || doc.outside_vendor) return;
    toast("Putting the billing sheet on top of the raw PDF.");
    let pending: boolean;
    try {
      pending = depoPending(await getBillingSheet(doc.id));
    } catch {
      return; // the note only; the download goes on regardless
    }
    if (pending) {
      toast(
        "The deposition pages on its billing sheet are blank: the record's pages are still being " +
          "read. Type them on the billing sheet, or download again later.",
      );
    }
  }

  function toggleCompleted(doc: DocumentListItem) {
    complete.mutate(
      { id: doc.id, completed: !doc.completed_at },
      { onError: (err) => toast.error(errMessage(err, "Could not change the Completed mark.")) },
    );
  }

  function onIdentify(doc: DocumentListItem) {
    if (doc.in_team_queue) {
      void runIdentify(doc.id, true); // takes the record; it has no rows to lose
    } else if (doc.rows_count) {
      setReidentifyTarget(doc); // re-run replaces corrections -> confirm first
    } else {
      void runIdentify(doc.id);
    }
  }

  // While the upload form, Edit upload or a billing sheet is open, a file dropped on the page
  // around it is not an upload of its own: the upload forms take the files dropped on them, and
  // anything dropped beside a dialog is ignored.
  const dialogOpen = combineOpen || billingTarget !== null || editTarget !== null;

  const combineOwner =
    viewingOther && owner.ownerId !== null
      ? { id: owner.ownerId, name: owner.ownerName ?? "this reviewer" }
      : null;

  return (
    <main
      className="flex flex-1 flex-col"
      onDragOver={(e) => {
        e.preventDefault();
        if (!dialogOpen) setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={(e) => {
        e.preventDefault();
        setDragging(false);
        // Every file dropped, into the upload form - which says which files it cannot take.
        const files = Array.from(e.dataTransfer.files);
        if (!dialogOpen && files.length > 0) openUpload(files);
      }}
    >
      <TopBar owner={owner} search={search} onSearch={setSearch} onUpload={() => openUpload()} />

      <OwnerBar owner={owner} />

      <TeamQueue
        docs={queueDocs}
        search={search}
        onOpen={(id) => router.push(`/records/${id}`)}
        onIdentify={onIdentify}
        onAssign={owner.isAdmin ? setAssignTarget : undefined}
        onDelete={(doc) => setDeleteTarget(doc)}
        onBillingSheet={setBillingTarget}
        onEditUpload={setEditTarget}
        // In the queue a record is its uploader's to change, or an admin's (as on the server).
        mayEditUpload={(doc) => owner.isAdmin || Boolean(doc.uploaded_by_me)}
        onDownloadRaw={downloadRaw}
      />

      {/* A failed fetch leaves `docs` at its [] default, and the first-run screen below would then
          tell a reviewer with records that they have none. Say what happened instead. */}
      {!isLoading && isError ? (
        <div className="banner" role="alert">
          Could not load your documents.{" "}
          <button type="button" className="ev-btn ev-btn-outline" onClick={() => void refetch()}>
            Try again
          </button>
        </div>
      ) : null}
      {!isLoading && !isError && docs.length === 0 ? (
        <NoRecords owner={owner} dragging={dragging} />
      ) : null}
      {!isLoading && docs.length > 0 ? (
        <section className="hd-column">
          <OwnRecordsHeader owner={owner} />
          <DocumentsTable
            docs={docs}
            search={search}
            onOpen={(id) => router.push(`/records/${id}`)}
            onIdentify={onIdentify}
            onAssign={owner.isAdmin ? setAssignTarget : undefined}
            onDelete={viewingOther ? undefined : (doc) => setDeleteTarget(doc)}
            onToggleCompleted={toggleCompleted}
            onBillingSheet={setBillingTarget}
            onEditUpload={setEditTarget}
            onDownloadRaw={downloadRaw}
          />
        </section>
      ) : null}

      <ReceivedFilesDialog
        open={combineOpen}
        onOpenChange={onUploadOpenChange}
        owner={combineOwner}
        dropped={dropped}
      />

      <BillingSheetDialog doc={billingTarget} onClose={() => setBillingTarget(null)} />

      <EditUploadDialog doc={editTarget} onClose={() => setEditTarget(null)} />

      <AssignDialog
        doc={assignTarget}
        accounts={owner.accounts}
        currentOwnerId={owner.ownerId ?? owner.meId}
        onClose={() => setAssignTarget(null)}
      />

      <ConfirmDialog
        open={Boolean(deleteTarget)}
        onOpenChange={(open) => !open && setDeleteTarget(null)}
        title="Delete this record?"
        description={deleteMessage(deleteTarget)}
        confirmLabel="Delete"
        destructive
        onConfirm={() => {
          if (deleteTarget) void runDelete(deleteTarget.id);
          setDeleteTarget(null);
        }}
      />

      <ConfirmDialog
        open={Boolean(reidentifyTarget)}
        onOpenChange={(open) => !open && setReidentifyTarget(null)}
        title="Re-run identification?"
        description="Re-running identification replaces the current document list and your corrections. Continue?"
        confirmLabel="Re-run"
        onConfirm={() => {
          if (reidentifyTarget) void runIdentify(reidentifyTarget.id);
          setReidentifyTarget(null);
        }}
      />
    </main>
  );
}
