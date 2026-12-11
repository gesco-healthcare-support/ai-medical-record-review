"use client";

import { useRef, useState } from "react";
import { FileText, Flag, History, Pencil, ShieldAlert, ShieldCheck } from "lucide-react";
import { cn } from "@/lib/utils";
import { humanizeError } from "@/lib/errors";
import {
  MAX_PARALLEL_REDRAFTS,
  usePendingRedrafts,
  useResummarize,
  useSaveSummary,
  useSummaries,
} from "@/hooks/use-summaries";
import { categoryOptions } from "@/components/review/rows-table";
import { categoryWasGuessed } from "@/lib/review-rows";
import { findSummaries, orderSummaries, type SummaryOrder } from "@/lib/summary-order";
import { needingALook, SUMMARY_LOOK_TEXT, summaryLookReasons } from "@/lib/summary-look";
import type { CategoryOption, SummaryItem } from "@/lib/types";
import type { HeaderFields } from "@/lib/review-api";
import { ExportDialog } from "./export-dialog";
import { HeaderBar } from "./header-bar";
import { MarkdownText } from "./markdown-text";
import { PdfViewer, type PdfViewerHandle } from "./pdf-viewer";
import { SplitPane } from "./split-pane";

const PAGE_SIZE = 20;

// Mirrors summary_doi.py. TWO grammars are read, because summaries stored before 2026-07-29 carry
// the older one and must keep showing their DOI in the chip instead of leaving a raw "**DOI**:..."
// in the body:
//   house  "**DOI**: 05/08/22 & 06/01/23."  /  "**DOI**: CT 01/02/20-03/04/21."
//   legacy "**DOI**:05/08/2022, 06/01/2023,"
// Every date must be matched in both - stopping at the first separator would hide a second injury
// date the document actually stated.
// Two additions, mirroring services/summary_doi.py, and both are about not dropping a stated date.
// `CT\s*` could not consume the colon in "CT:", and items could only be joined by "&" - but the
// multi-DOI shape both injury_date columns document is "MM/DD/YYYY, MM/DD/YYYY", and the review
// page's injury-date cell is free text stored verbatim. A comma-joined prefix therefore failed NEW,
// fell through to LEGACY, which requires a trailing comma and so backtracks to the FIRST one: the
// chip showed one date and the second was left as the opening words of the body.
const DOI_DATE = String.raw`\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}`;
const DOI_ITEM = String.raw`(?:\bC\.?T\.?\s*:?\s*)?${DOI_DATE}(?:\s*-\s*${DOI_DATE})?`;
const DOI_PREFIX_NEW = new RegExp(
  String.raw`^\s*\*\*DOI\*\*:\s*(${DOI_ITEM}(?:\s*[&,]\s*${DOI_ITEM})*)\s*\.\s*`,
  "i",
);
const DOI_PREFIX_LEGACY = /^\s*\*\*DOI\*\*:\s*([\d/.-]{4,}(?:\s*,\s*[\d/.-]{4,})*)\s*,\s*/;

const MANUAL_CHECK_PREFIX = /^\s*\[ManualCheck\]\s*/i;
const PAGES_SUFFIX = /\(Pages\s+\d+\s*[-–]\s*\d+\)\s*$/i;
const DIAGNOSTIC_SUFFIX = /\[Diagnostic Study\]\s*$/i;

/** Drop a trailing marker and the whitespace in front of it.
 *
 *  The two suffix patterns deliberately do NOT begin with `\s*`. Written as `\s*MARKER…$` the engine
 *  re-scans the whitespace run from every start position, which is quadratic: on a whitespace-only
 *  title of 20,000 characters that measured 424ms against 0.07ms for this form. Titles come out of
 *  the model, so a pathological one would stall the tab. Matching the marker first and trimming what
 *  preceded it is linear and yields the identical string. */
function stripTrailingMarker(value: string, marker: RegExp) {
  const found = marker.exec(value);
  return found ? value.slice(0, found.index).trimEnd() : value;
}

/** The title as the reading column shows it, with the decorations the engine bakes into the stored
 *  string removed. Exported for the equivalence + timing test; the view goes through parseDisplay. */
export function displayTitle(raw: string) {
  const body = (raw || "").replace(MANUAL_CHECK_PREFIX, "");
  return stripTrailingMarker(stripTrailingMarker(body, PAGES_SUFFIX), DIAGNOSTIC_SUFFIX);
}

/** Strip the decorations the engine bakes into stored strings; the web view shows chips/meta. */
function parseDisplay(item: SummaryItem) {
  const title = displayTitle(item.summaryTitle || "");
  let text = item.summaryText || "";
  let doi: string | null = null;
  const match = DOI_PREFIX_NEW.exec(text) ?? DOI_PREFIX_LEGACY.exec(text);
  if (match) {
    doi = match[1].trim();
    text = text.slice(match[0].length);
  }
  return { title, text, doi };
}

/** True when the row was re-classified after this summary was written.
 *
 *  `??` rather than a `!== null` guard, and deliberately: null means no row covers these pages any
 *  more, and UNDEFINED means the field is missing entirely because an older backend is serving this
 *  page. Neither is a mismatch, but `undefined !== null` is true, so the explicit null check reported
 *  every card as stale during a rolling deploy. Coalescing to the snapshot makes both absences
 *  compare equal and stay silent.
 *
 *  Module scope, not inside the component: it closes over nothing, so re-creating it on
 *  every render bought nothing. */
function categoryIsStale(item: SummaryItem) {
  return (item.rowCategoryLive ?? item.row.category) !== item.row.category;
}

/** The review flags on a summary card, in one place.
 *
 *  Extracted from the card body because eight independent conditions inline in the map callback
 *  put it over SonarCloud's cognitive-complexity ceiling (typescript:S3776) - and because a
 *  reader asking "what can this card tell me?" had to scan the whole card to find out.
 *
 *  Module scope and closes over nothing, the same reason `categoryIsStale` sits out here:
 *  `categoryLabel` is passed in rather than captured, so this is not re-created per render.
 *
 *  Order is deliberate and unchanged: what the REVIEWER did (Edited), then what the SYSTEM
 *  flagged, then what is stale, then Excluded last because it describes the export rather than
 *  the summary. */
/** What the audit found, collapsed.
 *
 *  The list has been on the wire and in `types.ts` since the pass was written - its own comment
 *  said "for later UIs" - and nothing rendered it. Over the stored summaries on the box, 1,805 of
 *  2,981 audited (61%) carry flagged issues nobody has seen, including 116 with a flagged wrong
 *  date or left/right flip, which are the two the enum gained precisely because "unsupported" and
 *  "contradiction" could not name them.
 *
 *  COLLAPSED, AND NO CHIP. At 61% prevalence a badge is noise - the point is that the detail is
 *  reachable when someone wants it, not that it shouts. The rare case does get a chip, because
 *  `verifyKeptRaw` fires on 2.6% and means the reviewer has to do the check themselves.
 *
 *  `detail` already carries the offending text, so this needs no lookup and invents nothing. */
function VerifyIssues({ item }: Readonly<{ item: SummaryItem }>) {
  const issues = item.verifyIssues ?? [];
  if (issues.length === 0) return null;
  return (
    <details className="verify-issues">
      <summary>
        {issues.length === 1 ? "1 thing" : `${issues.length} things`} the AI check flagged
        {item.verifyKeptRaw ? " - its correction was not applied" : ""}
      </summary>
      <ul>
        {issues.map((issue, position) => (
          // Keyed on position because the pair can legitimately repeat: the same type against the
          // same phrase twice in one summary is a real answer, not a duplicate to collapse.
          <li key={`${issue.type}-${position}`}>
            <span className="vi-type">{issue.type.replaceAll("_", " ")}</span>
            {issue.detail ? <span className="vi-detail">{issue.detail}</span> : null}
          </li>
        ))}
      </ul>
    </details>
  );
}


/** "Use original" on a card the AI check rewrote: opens the editor with the model's own text from
 *  before the check (`originalText`), so a reviewer whose summary the check cut back gets it back
 *  in one click and a save, instead of retyping it from the pages. Nothing is saved until they
 *  save. Absent on every other card. */
function UseOriginal({
  item,
  onUse,
}: Readonly<{ item: SummaryItem; onUse: (item: SummaryItem) => void }>) {
  if (!item.verifyChanged || !item.originalText) return null;
  return (
    <button
      type="button"
      className="ev-btn ev-btn-ghost ev-btn-sm"
      title="Open the editor with the text from before the AI check changed it"
      onClick={() => onUse(item)}
    >
      Use original
    </button>
  );
}

/** The "Reviewed before" chip's tooltip: which earlier record, by its upload date. */
function reviewedBeforeTitle(uploaded: string): string {
  const day = new Date(uploaded);
  const date = Number.isNaN(day.getTime())
    ? "earlier"
    : `${String(day.getMonth() + 1).padStart(2, "0")}/${String(day.getDate()).padStart(2, "0")}/${day.getFullYear()}`;
  return `This patient's record uploaded ${date} already had these pages in a summarized entry. It is highlighted in yellow in the Word and PDF downloads, so an editor may skip it.`;
}

function SummaryChips({
  item,
  categoryLabel,
}: Readonly<{ item: SummaryItem; categoryLabel: (id: string) => string }>) {
  return (
    <>
      {item.edited ? (
        <span className="ev-chip ev-chip-edit">
          <Pencil width={12} height={12} aria-hidden />
          Edited
        </span>
      ) : null}
      <NeedsALookChip item={item} />
      {item.reviewedBefore ? (
        <span className="ev-chip ev-chip-seen" title={reviewedBeforeTitle(item.reviewedBefore)}>
          <History width={12} height={12} aria-hidden />
          Reviewed before
        </span>
      ) : null}
      {item.verifyChanged ? (
        <span className="ev-chip ev-chip-review" title="AI verify pass corrected this summary - please confirm">
          <ShieldCheck width={12} height={12} aria-hidden />
          AI-fixed
        </span>
      ) : null}
      {item.verifyKeptRaw ? (
        <span
          className="ev-chip ev-chip-review"
          title="The AI check flagged problems here and its rewrite was rejected for dropping required structure, so the text below is the model's own. Open the list underneath and read it against the pages."
        >
          <ShieldAlert width={12} height={12} aria-hidden />
          Flagged, not applied
        </span>
      ) : null}
      {item.verifyFailed ? (
        <span
          className="ev-chip ev-chip-review"
          title="The AI check did not finish on this summary, so nothing was compared against the source pages. It exports as-is - read it against the pages first."
        >
          <ShieldAlert width={12} height={12} aria-hidden />
          Not checked
        </span>
      ) : null}
      {categoryWasGuessed({
        category: item.rowCategoryLive ?? item.row.category,
        method: item.rowMethodLive,
      }) ? (
        <span
          className="ev-chip ev-chip-review"
          title="The category was a guess: no rule matched and the two classifiers did not agree. This summary was written under it, so check it against the pages before exporting."
        >
          <Flag width={12} height={12} aria-hidden />
          Category guessed
        </span>
      ) : null}
      {item.rowMissing ? (
        <span
          className="ev-chip ev-chip-review"
          title="No sub-document covers these pages any more - they were merged or re-spanned after this summary was written. It still exports as-is. Re-run Summarize to rebuild it from the current sub-documents."
        >
          <Flag width={12} height={12} aria-hidden />
          Pages changed - re-summarize
        </span>
      ) : null}
      {categoryIsStale(item) ? (
        <span
          className="ev-chip ev-chip-review"
          title={`This summary was written as ${categoryLabel(item.row.category)}. Re-draft it to rewrite under ${categoryLabel(item.rowCategoryLive as string)}.`}
        >
          <Flag width={12} height={12} aria-hidden />
          Category changed - re-draft to apply
        </span>
      ) : null}
      {item.excluded ? <span className="ev-chip ev-chip-neutral">Excluded</span> : null}
    </>
  );
}


/** The generic "Needs a look" flag, in the manual check's own violet (the reviewers asked for it
 *  to stand out, 2026-10-28). Its hover names every reason, one per line (`summaryLookReasons`). */
function NeedsALookChip({ item }: Readonly<{ item: SummaryItem }>) {
  const reasons = summaryLookReasons(item);
  if (reasons.length === 0) return null;
  return (
    <span className="ev-chip ev-chip-manual" title={reasons.map((r) => SUMMARY_LOOK_TEXT[r]).join("\n")}>
      <Flag width={12} height={12} aria-hidden />
      Needs a look
    </span>
  );
}

/** Summaries & export (DS §4): a reading column of SummaryCards with Edited / Needs a look /
 *  Excluded badges, inline edit, Re-draft, and an "In export" toggle, beside the same PDF viewer as
 *  Review & correct - clicking a card jumps the viewer to that summary's first source page so the
 *  reviewer can check it against the record. The same editable report header as Review & correct sits
 *  on top (shared via onHeaderSaved), and the Export dialog prefills from it. */
/** Search and order for the list: the lead reviewer asked for an easier way to find a specific
 *  summary when going back to fix one - a search, or date order rather than page order. */
function SummaryFinder({
  query,
  onQuery,
  order,
  onOrder,
  lookCount,
  onlyLook,
  onOnlyLook,
}: Readonly<{
  query: string;
  onQuery: (q: string) => void;
  order: SummaryOrder;
  onOrder: (o: SummaryOrder) => void;
  /** How many summaries need a look; the filter stays offered at zero while it is on. */
  lookCount: number;
  onlyLook: boolean;
  onOnlyLook: (on: boolean) => void;
}>) {
  return (
    <div className="flex flex-wrap items-end gap-2.5">
      <label className="rc-hb-field">
        <span className="ev-lbl">Search summaries</span>
        <input
          type="search"
          className="ev-inp"
          value={query}
          onChange={(e) => onQuery(e.target.value)}
          placeholder="Doctor, facility, report, date..."
        />
      </label>
      <label className="rc-hb-field">
        <span className="ev-lbl">Order</span>
        <select
          className="ev-inp"
          value={order}
          onChange={(e) => onOrder(e.target.value as SummaryOrder)}
        >
          <option value="pages">Page order</option>
          <option value="date">Date order</option>
        </select>
      </label>
      {lookCount > 0 || onlyLook ? (
        <button
          type="button"
          className={cn("ev-btn ev-btn-sm", onlyLook ? "ev-btn-primary" : "ev-btn-outline")}
          aria-pressed={onlyLook}
          title="Show only the summaries to take a second look at: a manual check, a scan that is hard to read, or pages that seem missing"
          onClick={() => onOnlyLook(!onlyLook)}
        >
          Needs a look ({lookCount})
        </button>
      ) : null}
    </div>
  );
}

/** The count line under the heading: how many summaries, how many excluded, and - while a search
 *  is narrowing the list - how many match. */
function countLineFor(summaries: SummaryItem[], shown: number, searching: boolean) {
  if (!summaries.length) return "";
  const excluded = summaries.filter((s) => s.excluded).length;
  const noun = summaries.length === 1 ? "summary" : "summaries";
  const excludedNote = excluded ? ` · ${excluded} excluded from export` : "";
  const matchNote = searching ? ` · ${shown} matching` : "";
  return `${summaries.length} ${noun}${excludedNote}${matchNote}`;
}

/** The Summaries tab with no summaries: either summarization has not run yet, or nothing in the
 *  record is ticked for summary - and then the review exports anyway, saying the documents received
 *  hold no pertinent medical records (the senior reviewer, 2026-12-11: "so we have evidence that we
 *  received the records, just that there was nothing to review"). */
function SummariesEmpty({
  nothingToReview,
  onGotoSummarizeStep,
  onExport,
}: Readonly<{
  nothingToReview: boolean;
  onGotoSummarizeStep: () => void;
  onExport: () => void;
}>) {
  if (nothingToReview) {
    return (
      <div className="summary-empty">
        <FileText width={34} height={34} aria-hidden />
        <p className="empty-title">Nothing is ticked for summary</p>
        <p>
          Export the review to say the documents received contain no pertinent medical records. It
          lists the documents received. To summarize a document instead, tick it on the Review &amp;
          correct tab.
        </p>
        <button type="button" className="ev-btn ev-btn-primary" onClick={onExport}>
          Export
        </button>
      </div>
    );
  }
  return (
    <div className="summary-empty">
      <FileText width={34} height={34} aria-hidden />
      <p className="empty-title">No summaries yet</p>
      <p>Summaries appear here once you run summarization from the Duplicates step.</p>
      <button type="button" className="ev-btn ev-btn-primary" onClick={onGotoSummarizeStep}>
        Go to Duplicates
      </button>
    </div>
  );
}

export function SummariesView({
  documentId,
  filename,
  categories,
  doctors,
  header,
  filePages,
  onHeaderSaved,
  onGotoSummarizeStep,
  onRowsChanged,
  nothingToReview = false,
}: Readonly<{
  documentId: string;
  filename?: string;
  categories: CategoryOption[];
  doctors?: readonly string[];
  header?: HeaderFields | null;
  /** The PDF's own page count, for the header bar's "Pages received" check (#330). */
  filePages?: number;
  onHeaderSaved?: (fields: HeaderFields) => void;
  /** Opens the step that owns the Summarize button, for the empty state to send the reviewer there. */
  onGotoSummarizeStep: () => void;
  /** Re-pull the editor's rows after a category change wrote to one server-side. NOT optional in
   *  practice: the Review & correct tab renders from an in-memory buffer and autosaves the WHOLE set,
   *  so leaving it stale means the reviewer's next edit there silently reverts the category. Same
   *  reason DuplicatesView takes onResolved. */
  onRowsChanged?: () => void;
  /** The record has documents and none is ticked for summary: its review still exports, saying the
   *  documents received hold no pertinent medical records (the server decides the same way). */
  nothingToReview?: boolean;
}>) {
  const { data: summaries = [], isLoading, error } = useSummaries(documentId);
  const save = useSaveSummary(documentId);
  const redraft = useResummarize(documentId);

  const pdfRef = useRef<PdfViewerHandle>(null);
  const [selectedIdx, setSelectedIdx] = useState<number | null>(null);
  const [page, setPage] = useState(0);
  const [query, setQuery] = useState("");
  const [order, setOrder] = useState<SummaryOrder>("pages");
  const [onlyLook, setOnlyLook] = useState(false);
  const [editingIdx, setEditingIdx] = useState(-1);
  const [saveMsg, setSaveMsg] = useState("");
  const [exportOpen, setExportOpen] = useState(false);
  // Edit buffers (one card edits at a time).
  const [editTitle, setEditTitle] = useState("");
  const [editDate, setEditDate] = useState("");
  const [editText, setEditText] = useState("");

  // Read from the mutation cache, not from `redraft` - see `redraftKey`.
  const redrafting = usePendingRedrafts(documentId);
  const redraftsFull = redrafting.size >= MAX_PARALLEL_REDRAFTS;
  const loadError = error ? humanizeError(error, { fallback: "Could not load summaries." }) : "";

  function categoryLabel(id: string) {
    const found = categories.find((c) => String(c.id) === String(id));
    return found ? `${found.id} - ${found.name}` : String(id);
  }

  /** Show this summary's source pages in the PDF pane (its first page). */
  function openSummary(item: SummaryItem) {
    setSelectedIdx(item.idx);
    pdfRef.current?.jumpTo(Number(item.row.start) || 1);
  }

  /** Open the editor on this card. ``original`` fills the text box with the model's own body from
   *  before the AI check rewrote it (`originalText`), for the reviewer to read and save. */
  function startEdit(item: SummaryItem, original = false) {
    const { title } = parseDisplay(item);
    const source = original ? { ...item, summaryText: item.originalText ?? "" } : item;
    const { text } = parseDisplay(source);
    setEditTitle(title);
    setEditDate(item.summaryDate || "");
    setEditText(text);
    setEditingIdx(item.idx);
  }

  async function saveEdit(idx: number) {
    setSaveMsg("Saving...");
    try {
      await save.mutateAsync({
        idx,
        body: { summaryTitle: editTitle, summaryDate: editDate, summaryText: editText },
      });
      setEditingIdx(-1);
      setSaveMsg("Saved");
    } catch (err) {
      setSaveMsg(`Not saved: ${humanizeError(err, { fallback: "please try again" })}`);
    }
  }

  async function toggleInExport(idx: number, inExport: boolean) {
    try {
      await save.mutateAsync({ idx, body: { excluded: !inExport } });
    } catch (err) {
      setSaveMsg(`Not saved: ${humanizeError(err, { fallback: "please try again" })}`);
    }
  }

  /** Re-classify this sub-document. The server writes it to the owning row, so the change is shared
   *  with Review & correct; the summary TEXT is untouched until the reviewer re-drafts. */
  async function changeCategory(idx: number, category: string) {
    setSaveMsg("Saving category...");
    try {
      await save.mutateAsync({ idx, body: { category } });
      // The write landed on a ReviewRow, so the editor's buffer is now stale. It autosaves the whole
      // set, so without this the reviewer's next edit on Review & correct sends the OLD category back
      // and undoes this change with no error anywhere.
      onRowsChanged?.();
      setSaveMsg("Category saved - re-draft to apply it to the summary");
    } catch (err) {
      // A 409 here means a job is running: the row would be overwritten, so the server refused.
      setSaveMsg(`Category not saved: ${humanizeError(err, { fallback: "please try again" })}`);
    }
  }

  async function reDraft(item: SummaryItem) {
    if (
      item.edited &&
      !window.confirm(
        "Re-drafting replaces this summary with fresh AI output and discards your edits to it. Continue?",
      )
    ) {
      return;
    }
    setSaveMsg("Re-drafting this summary...");
    try {
      await redraft.mutateAsync(item.idx);
      setSaveMsg("Re-drafted");
    } catch (err) {
      setSaveMsg(`Re-draft failed: ${humanizeError(err, { fallback: "please try again" })}`);
    }
  }

  const excludedCount = summaries.filter((s) => s.excluded).length;
  const includedCount = summaries.length - excludedCount;
  // What the list shows: the search narrows it, the order sorts it, and the pager pages THAT - so
  // a match on page 4 of the full list is on page 1 of the results.
  const needLook = needingALook(summaries);
  const shown = orderSummaries(findSummaries(onlyLook ? needLook : summaries, query), order);
  const countLine = countLineFor(summaries, shown.length, query.trim() !== "" || onlyLook);
  const pageCount = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
  const curPage = Math.min(page, pageCount - 1);
  const pageItems = shown.slice(curPage * PAGE_SIZE, curPage * PAGE_SIZE + PAGE_SIZE);
  function onQuery(next: string) {
    setQuery(next);
    setPage(0);
    setEditingIdx(-1);
  }
  function onOrder(next: SummaryOrder) {
    setOrder(next);
    setPage(0);
    setEditingIdx(-1);
  }
  function onOnlyLook(next: boolean) {
    setOnlyLook(next);
    setPage(0);
    setEditingIdx(-1);
  }

  const column = (
    <div className="rce-splitcol">
      <div className="sum-column">
        <HeaderBar
          documentId={documentId}
          doctors={doctors}
          header={header ?? null}
          pageCount={filePages}
          onSaved={(f) => onHeaderSaved?.(f)}
        />
        <div className="sum-header">
          <div>
            <h1>Summaries</h1>
            <div className="sum-countline">
              <span>{countLine}</span>
              <span className="muted">{saveMsg || loadError}</span>
            </div>
          </div>
          <button
            type="button"
            className="ev-btn ev-btn-primary"
            disabled={includedCount === 0 && !nothingToReview}
            onClick={() => setExportOpen(true)}
          >
            Export
          </button>
        </div>

        {!isLoading && summaries.length === 0 ? (
          <SummariesEmpty
            nothingToReview={nothingToReview}
            onGotoSummarizeStep={onGotoSummarizeStep}
            onExport={() => setExportOpen(true)}
          />
        ) : null}
        {!isLoading && summaries.length > 0 ? (
          <SummaryFinder
            query={query}
            onQuery={onQuery}
            order={order}
            onOrder={onOrder}
            lookCount={needLook.length}
            onlyLook={onlyLook}
            onOnlyLook={onOnlyLook}
          />
        ) : null}
        {!isLoading && summaries.length > 0 && shown.length === 0 ? (
          <p className="muted">
            {query.trim() ? "No summaries match that search." : "No summaries need a look."}
          </p>
        ) : null}
        {!isLoading && shown.length > 0 ? (
          <div className="summary-list">
            {pageItems.map((item) => {
              const { title, text, doi } = parseDisplay(item);
              // No category here any more: the select beside this line owns that value. Printing the
              // generating snapshot as well would put two different category values on one card with
              // nothing to explain the difference.
              const meta = [
                item.summaryDate || "no date",
                `pages ${item.row.start}–${item.row.end}`,
                doi ? `DOI ${doi}` : "",
              ]
                .filter(Boolean)
                .join(" · ");
              const busy = redrafting.has(item.idx);

              if (editingIdx === item.idx) {
                return (
                  <div key={item.idx} className="summary-card editing">
                    <div className="summary-head">
                      <input
                        className="ev-inp sum-title"
                        aria-label="Summary title"
                        value={editTitle}
                        onChange={(e) => setEditTitle(e.target.value)}
                      />
                      <input
                        className="ev-inp sum-date"
                        aria-label="Summary date"
                        value={editDate}
                        onChange={(e) => setEditDate(e.target.value)}
                      />
                    </div>
                    <div className="meta">{meta}</div>
                    <textarea
                      className="ev-inp sum-text"
                      aria-label="Summary text"
                      value={editText}
                      onChange={(e) => setEditText(e.target.value)}
                    />
                    <div className="edit-actions">
                      <button
                        type="button"
                        className="ev-btn ev-btn-primary"
                        disabled={save.isPending}
                        onClick={() => saveEdit(item.idx)}
                      >
                        {save.isPending ? "Saving..." : "Save"}
                      </button>
                      <button
                        type="button"
                        className="ev-btn ev-btn-ghost"
                        onClick={() => setEditingIdx(-1)}
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                );
              }

              return (
                // The title and the meta line are BUTTONS that show the summary's source pages: a
                // click handler on the card itself would be mouse-only (no keyboard path), and
                // making the card the control would nest Re-draft / Edit inside another control.
                <div
                  key={item.idx}
                  className={cn(
                    "summary-card",
                    item.excluded && "excluded",
                    busy && "busy",
                    selectedIdx === item.idx && "selected",
                  )}
                >
                  <div className="summary-head">
                    <h3 className="sum-heading">
                      <button type="button" className="row-jump" onClick={() => openSummary(item)}>
                        <MarkdownText text={title} />
                      </button>
                    </h3>
                    <SummaryChips item={item} categoryLabel={categoryLabel} />
                    <span className="card-actions">
                      <button
                        type="button"
                        className="ev-btn ev-btn-ghost ev-btn-sm"
                        disabled={busy || redraftsFull}
                        title={
                          !busy && redraftsFull
                            ? `${MAX_PARALLEL_REDRAFTS} summaries are re-drafting - ` +
                              "wait for one to finish"
                            : undefined
                        }
                        onClick={() => reDraft(item)}
                      >
                        {busy ? "Re-drafting..." : "Re-draft"}
                      </button>
                      <button
                        type="button"
                        className="ev-btn ev-btn-ghost ev-btn-sm"
                        onClick={() => startEdit(item)}
                      >
                        Edit
                      </button>
                      <UseOriginal item={item} onUse={(it) => startEdit(it, true)} />
                      <label className="exclude-toggle">
                        <input
                          type="checkbox"
                          className="ev-cb"
                          checked={!item.excluded}
                          onChange={(e) => toggleInExport(item.idx, e.target.checked)}
                        />{" "}
                        In export
                      </label>
                    </span>
                  </div>
                  <div className="sum-meta-row">
                    <button type="button" className="row-jump meta-jump" onClick={() => openSummary(item)}>
                      <span className="meta">{meta}</span>
                    </button>
                    {/* The select shows the row's CURRENT classification, which is what the reviewer
                        acts on; the category that generated the text is named in the badge's tooltip
                        when the two differ. Outside the meta button on purpose - a select nested in a
                        button is invalid, and a click on it must not jump the viewer. */}
                    <label className="sum-category">
                      <span className="sum-category-label">Category</span>
                      <select
                        className="rc-sel"
                        aria-label="Document category"
                        value={item.rowCategoryLive ?? item.row.category}
                        disabled={busy}
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => changeCategory(item.idx, e.target.value)}
                      >
                        {categoryOptions(categories, item.rowCategoryLive ?? item.row.category)}
                      </select>
                    </label>
                  </div>
                  <p className="body">
                    <MarkdownText text={text} />
                  </p>
                  <VerifyIssues item={item} />
                </div>
              );
            })}
          </div>
        ) : null}

        {pageCount > 1 ? (
          <div className="ev-pager">
            <button
              type="button"
              className="ev-btn ev-btn-outline ev-btn-sm"
              disabled={curPage === 0}
              onClick={() => {
                setPage((p) => Math.max(0, p - 1));
                setEditingIdx(-1);
              }}
            >
              Prev
            </button>
            <span>
              Page {curPage + 1} of {pageCount} · {curPage * PAGE_SIZE + 1}
              {"–"}
              {Math.min((curPage + 1) * PAGE_SIZE, shown.length)} of {shown.length}
            </span>
            <button
              type="button"
              className="ev-btn ev-btn-outline ev-btn-sm"
              disabled={curPage >= pageCount - 1}
              onClick={() => {
                setPage((p) => p + 1);
                setEditingIdx(-1);
              }}
            >
              Next
            </button>
          </div>
        ) : null}
      </div>
    </div>
  );

  return (
    <section id="step-summaries" className="rce-split">
      <SplitPane
        storageKey="mrr.summaries.split"
        left={column}
        right={
          <div className="rce-viewer">
            <PdfViewer ref={pdfRef} documentId={documentId} filename={filename} />
          </div>
        }
      />

      <ExportDialog
        open={exportOpen}
        onOpenChange={setExportOpen}
        documentId={documentId}
        includedCount={includedCount}
        excludedCount={excludedCount}
        nothingToReview={includedCount === 0 && nothingToReview}
        defaults={header}
      />
    </section>
  );
}
