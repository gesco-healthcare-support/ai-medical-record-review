"use client";

import { useRef, useState } from "react";
import { cn } from "@/lib/utils";
import type { CategoryOption, Row } from "@/lib/types";
import type { OneEntryPerDateResult } from "@/lib/review-api";
import {
  categoryToCheck,
  clearFlagOnEdit,
  couldNotIdentify,
  mergeRows,
  mergedPieces,
  moveSharedBoundary,
  needsALook,
  newKey,
  rowErrors,
  type CategoryCheckReason,
  type EditorRow,
} from "@/lib/review-rows";
import { RowsTable } from "./rows-table";
import { PdfViewer, type PdfViewerHandle } from "./pdf-viewer";
import { SplitPane } from "./split-pane";

/** What the confirm dialog says before "One entry per date" changes anything. */
export const ONE_ENTRY_PER_DATE_CONFIRM = [
  "One entry per date - for a Kaiser or hospital record.",
  "",
  "This will:",
  "- merge neighbouring documents that share a date into one progress note (category 1)",
  "- leave diagnostic studies, operative reports, lab results and allergy or immunization " +
    "records as they are",
  "- keep an RFA or a work status that comes before the date's other documents as its own row",
  "- untick every lab result",
  "- in the letter, also combine same-date entries that are not next to each other",
  "",
  "A merge is undone by splitting the row, and the letter's combining can be turned off here.",
  "Continue?",
].join("\n");

const ONE_ENTRY_PER_DATE_TITLE =
  "For a Kaiser or hospital record: one entry per date; diagnostics, operative reports and labs " +
  "apart";

const STOP_ONE_ENTRY_PER_DATE_CONFIRM =
  "Stop combining same-date entries in the letter? The rows stay as they are.";

function oneEntryPerDateNote(result: OneEntryPerDateResult): string {
  const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;
  return `Combined ${plural(result.rows_folded, "row")} into their dates; unticked ${plural(
    result.labs_unticked,
    "lab result",
  )}.`;
}

/**
 * The "One entry per date" toolbar controls, for a Kaiser or hospital record: the button behind
 * its confirm dialog, the note saying what changed, and - while the record is marked - the chip
 * and Turn off. `onApplying` runs once the reviewer has confirmed, before the request, so the
 * editor drops a selection that is about to name a row that no longer exists.
 */
function OneEntryPerDateControls({
  on,
  onApply,
  onStop,
  onApplying,
}: Readonly<{
  on: boolean;
  onApply?: () => Promise<OneEntryPerDateResult | null>;
  onStop?: () => Promise<void>;
  onApplying: () => void;
}>) {
  const [note, setNote] = useState("");

  async function apply() {
    if (!onApply || !window.confirm(ONE_ENTRY_PER_DATE_CONFIRM)) return;
    onApplying();
    const result = await onApply();
    setNote(result ? oneEntryPerDateNote(result) : "");
  }

  async function stop() {
    if (!onStop || !window.confirm(STOP_ONE_ENTRY_PER_DATE_CONFIRM)) return;
    setNote("");
    await onStop();
  }

  return (
    <>
      {onApply ? (
        <button
          type="button"
          className="ev-btn ev-btn-outline ev-btn-sm"
          title={ONE_ENTRY_PER_DATE_TITLE}
          onClick={() => void apply()}
        >
          One entry per date
        </button>
      ) : null}
      {on ? <span className="ev-chip ev-chip-edit">Letter: one entry per date</span> : null}
      {on && onStop ? (
        <button type="button" className="ev-btn ev-btn-sm ev-btn-ghost" onClick={() => void stop()}>
          Turn off
        </button>
      ) : null}
      {note ? <output className="muted">{note}</output> : null}
    </>
  );
}

/** Which rows the table shows: all of them, the ones that need a look, or the ones nothing
 *  identified. One filter at a time. */
type RowFilter = "all" | "look" | "unidentified";

/** The keys the filter keeps, or null when it keeps every row. */
function shownBy(
  filter: RowFilter,
  lookKeys: Set<string>,
  unidentifiedKeys: Set<string>,
): Set<string> | null {
  if (filter === "look") return lookKeys;
  if (filter === "unidentified") return unidentifiedKeys;
  return null;
}

/** Each row's category reason (`categoryToCheck`), by key, for the "Check category" chip. */
function categoryChecks(rows: readonly EditorRow[]): Map<string, CategoryCheckReason> {
  const reasons = new Map<string, CategoryCheckReason>();
  for (const row of rows) {
    const reason = categoryToCheck(row);
    if (reason) reasons.set(row._key, reason);
  }
  return reasons;
}

/** The two filter buttons. Each stays rendered at zero while it is ON: clearing the last row must
 *  not remove the only control that turns the filter back off. Pressing one turns the other off. */
function RowFilters({
  filter,
  lookCount,
  unidentifiedCount,
  onChange,
}: Readonly<{
  filter: RowFilter;
  lookCount: number;
  unidentifiedCount: number;
  onChange: (filter: RowFilter) => void;
}>) {
  const toggle = (which: RowFilter) => onChange(filter === which ? "all" : which);
  const pressed = (which: RowFilter) =>
    cn("ev-btn ev-btn-sm", filter === which ? "ev-btn-primary" : "ev-btn-outline");
  return (
    <>
      {lookCount > 0 || filter === "look" ? (
        <button
          type="button"
          className={pressed("look")}
          aria-pressed={filter === "look"}
          title="Show only the documents the system was unsure about: a boundary that may continue the document above, or a category reviewers often change"
          onClick={() => toggle("look")}
        >
          Needs a look ({lookCount})
        </button>
      ) : null}
      {unidentifiedCount > 0 || filter === "unidentified" ? (
        <button
          type="button"
          className={pressed("unidentified")}
          aria-pressed={filter === "unidentified"}
          title="Show only the documents nothing identified, so they can be checked before summarizing"
          onClick={() => toggle("unidentified")}
        >
          Could not identify ({unidentifiedCount})
        </button>
      ) : null}
    </>
  );
}

/**
 * The "Review & correct" workbench body (DS §3): a slim toolbar (Insert document, apply suggested
 * merges, first validation error) over a resizable SplitPane - the single-row sub-documents table
 * on the left, the PDF viewer on the right. Row selection jumps the viewer to that row's first
 * page. The record header, tabs, autosave indicator, and the Segment/Summarize/Auto-fill actions
 * live in the page header (review-page-client); this component only owns the editing surface.
 */
export function ReviewEditor({
  documentId,
  filename,
  rows,
  categories,
  totalPages,
  onRowsChange,
  attentionPages,
  oneEntryPerDate = false,
  onOneEntryPerDate,
  onStopOneEntryPerDate,
}: Readonly<{
  documentId: string;
  filename: string;
  rows: EditorRow[];
  categories: CategoryOption[];
  totalPages: number;
  onRowsChange: (rows: EditorRow[]) => void;
  attentionPages?: Set<string>;
  /** The record's "One entry per date" choice (a Kaiser or hospital record). */
  oneEntryPerDate?: boolean;
  onOneEntryPerDate?: () => Promise<OneEntryPerDateResult | null>;
  onStopOneEntryPerDate?: () => Promise<void>;
}>) {
  const pdfRef = useRef<PdfViewerHandle>(null);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [splittingKey, setSplittingKey] = useState<string | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const [filter, setFilter] = useState<RowFilter>("all");
  const [addStart, setAddStart] = useState("");
  const [addEnd, setAddEnd] = useState("");

  const errors = rowErrors(rows, totalPages);
  const selected = rows.findIndex((r) => r._key === selectedKey);
  const splitting = rows.findIndex((r) => r._key === splittingKey);
  const suggested = rows.filter((r, i) => r.suggest_merge && i > 0).length;
  // Derived from the LIVE rows rather than from anything saved: re-categorizing a document has
  // to drop it out of the filter at once, or the reviewer cannot tell which ones they have
  // already dealt with. The chips stay on whether the filter is on or off, so a row is still
  // recognisable in the full list.
  const unidentifiedKeys = new Set(rows.filter(couldNotIdentify).map((r) => r._key));
  // The first check, made fast: the rows the system was unsure about - a boundary that may continue
  // the document above, or a category reviewers often change (needsALook). Live too, so a merge or
  // a re-file takes the row out at once.
  const lookKeys = new Set(rows.filter((_, i) => needsALook(rows, i)).map((r) => r._key));
  const checkReasons = categoryChecks(rows);
  const shownKeys = shownBy(filter, lookKeys, unidentifiedKeys);
  const hiddenKeys = shownKeys
    ? new Set(rows.filter((r) => !shownKeys.has(r._key)).map((r) => r._key))
    : undefined;
  const firstError = errors.size
    ? `row ${[...errors.keys()][0] + 1}: ${[...errors.values()][0]}`
    : "";

  function select(i: number) {
    setSelectedKey(rows[i]?._key ?? null);
    pdfRef.current?.jumpTo(Number(rows[i]?.start) || 1);
  }

  function field(i: number, patch: Partial<Row>) {
    // Every row edit in the table arrives here, which is why the flag rule lives at this one point
    // rather than at the eleven `onField` call sites in rows-table - and now the boundary rule too.
    //
    // `moveSharedBoundary` reads the rows as they WERE, so it answers "were these two tiled before
    // this keystroke", and the row patch is applied on top of whatever it returns.
    const base =
      patch.start === undefined
        ? rows
        : moveSharedBoundary(rows, i, patch.start);
    onRowsChange(
      base.map((r, idx) => (idx === i ? { ...r, ...clearFlagOnEdit(r, patch) } : r)),
    );
  }

  function mergeUp(i: number) {
    if (i <= 0) return;
    const next = [...rows];
    next[i - 1] = mergeRows(next[i - 1], next[i]);
    setSelectedKey(next[i - 1]._key);
    next.splice(i, 1);
    setSplittingKey(null);
    onRowsChange(next);
  }

  function splitConfirm(i: number, k: number) {
    const row = rows[i];
    if (!Number.isInteger(k) || k <= Number(row.start) || k > Number(row.end)) return;
    const secondHalf: EditorRow = {
      start: k,
      end: Number(row.end),
      category: row.category,
      title: "-",
      date: row.date,
      injury_date: row.injury_date,
      flag: "x",
      suggest_merge: false,
      include: row.include !== false,
      _key: newKey(),
    };
    const next = rows.map((r, idx) => (idx === i ? { ...r, end: k - 1 } : r));
    next.splice(i + 1, 0, secondHalf);
    setSplittingKey(null);
    setSelectedKey(secondHalf._key);
    onRowsChange(next);
    pdfRef.current?.jumpTo(k);
  }

  /** Undo an automatic visit merge: the row's draft pieces go back in its place, as the machine
   *  cut them. The first piece keeps the row's own merge hint; the restored boundaries carry
   *  none, since the reviewer has just said they are separate. */
  function splitBack(i: number) {
    const pieces = mergedPieces(rows[i]);
    if (!pieces) return;
    const restored: EditorRow[] = pieces.map((piece, k) => ({
      start: piece.start,
      end: piece.end,
      category: piece.category,
      title: piece.title,
      date: piece.date,
      injury_date: piece.injury_date,
      flag: piece.flag,
      include: piece.include,
      method: piece.method ?? null,
      suggest_merge: k === 0 ? rows[i].suggest_merge : false,
      _key: newKey(),
    }));
    const next = [...rows];
    next.splice(i, 1, ...restored);
    setSplittingKey(null);
    setSelectedKey(restored[0]._key);
    onRowsChange(next);
  }

  function remove(i: number) {
    const next = [...rows];
    next.splice(i, 1);
    setSelectedKey(null);
    setSplittingKey(null);
    onRowsChange(next);
  }

  function applySuggestions() {
    const next = [...rows];
    for (let i = 1; i < next.length; ) {
      if (next[i].suggest_merge) {
        next[i - 1] = mergeRows(next[i - 1], next[i]);
        next.splice(i, 1);
      } else {
        i += 1;
      }
    }
    setSelectedKey(null);
    setSplittingKey(null);
    onRowsChange(next);
  }

  function openAdd() {
    const last = rows.at(-1);
    const start = last ? Math.min(Number(last.end) + 1, totalPages) : 1;
    setAddStart(String(start));
    setAddEnd(String(start));
    setAddOpen(true);
  }

  function confirmAdd() {
    const start = Number(addStart);
    const end = Number(addEnd);
    const bad = (v: number) => !Number.isInteger(v) || v < 1 || v > totalPages;
    if (bad(start) || bad(end) || start > end) return;
    const inserted: EditorRow = {
      start,
      end,
      category: "100",
      title: "(added manually)",
      date: "-",
      injury_date: "-",
      flag: "x",
      suggest_merge: false,
      include: true,
      _key: newKey(),
    };
    setSelectedKey(inserted._key);
    setSplittingKey(null);
    setAddOpen(false);
    onRowsChange([...rows, inserted]);
    pdfRef.current?.jumpTo(start);
  }

  return (
    <>
      <div className="rce-toolbar">
        {addOpen ? (
          <span className="add-form">
            pages{" "}
            <input
              type="number"
              min={1}
              max={totalPages}
              value={addStart}
              aria-label="First page of the new document"
              onChange={(e) => setAddStart(e.target.value)}
            />{" "}
            to{" "}
            <input
              type="number"
              min={1}
              max={totalPages}
              value={addEnd}
              aria-label="Last page of the new document"
              onChange={(e) => setAddEnd(e.target.value)}
            />
            <button type="button" className="ev-btn ev-btn-sm ev-btn-outline" onClick={confirmAdd}>
              Insert
            </button>
            <button
              type="button"
              className="ev-btn ev-btn-sm ev-btn-ghost"
              onClick={() => setAddOpen(false)}
            >
              Cancel
            </button>
          </span>
        ) : (
          <button type="button" className="ev-btn ev-btn-outline ev-btn-sm" onClick={openAdd}>
            + Insert document
          </button>
        )}
        {suggested > 0 ? (
          <button type="button" className="ev-btn ev-btn-gold ev-btn-sm" onClick={applySuggestions}>
            Apply {suggested} suggested merge{suggested === 1 ? "" : "s"}
          </button>
        ) : null}
        <OneEntryPerDateControls
          on={oneEntryPerDate}
          onApply={onOneEntryPerDate}
          onStop={onStopOneEntryPerDate}
          onApplying={() => {
            setSelectedKey(null);
            setSplittingKey(null);
          }}
        />
        <RowFilters
          filter={filter}
          lookCount={lookKeys.size}
          unidentifiedCount={unidentifiedKeys.size}
          onChange={setFilter}
        />
        {firstError ? <span className="error-text">{firstError}</span> : null}
      </div>

      <SplitPane
        storageKey="mrr.review.split"
        left={
          <div className="rce-table">
            <RowsTable
              rows={rows}
              categories={categories}
              totalPages={totalPages}
              errors={errors}
              selected={selected}
              splitting={splitting}
              onSelect={select}
              onField={field}
              onMergeUp={mergeUp}
              onSplitStart={(i) => setSplittingKey(rows[i]._key)}
              onSplitConfirm={splitConfirm}
              onSplitCancel={() => setSplittingKey(null)}
              onSplitBack={splitBack}
              onDelete={remove}
              attentionPages={attentionPages}
              unidentifiedKeys={unidentifiedKeys}
              checkReasons={checkReasons}
              hiddenKeys={hiddenKeys}
            />
            {shownKeys?.size === 0 ? (
              <p className="rc-empty-filter">No documents match this filter.</p>
            ) : null}
          </div>
        }
        right={
          <div className="rce-viewer">
            <PdfViewer ref={pdfRef} documentId={documentId} filename={filename} />
          </div>
        }
      />
    </>
  );
}
