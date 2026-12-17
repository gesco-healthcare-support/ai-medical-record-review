import type { CategoryCheck, Row, RowPiece } from "@/lib/types";

/** A row plus a stable client key, so React keeps input focus/cursor when rows re-sort. */
export type EditorRow = Row & { _key: string };

/**
 * Module-global and never reset, deliberately. **Do not make this per-document.**
 *
 * `_key` is not merely a React key: `touchKey` builds the touched set out of it, and that set is
 * what stops a reload on another tab reverting an unsaved re-classify (`applyServerRowChanges`).
 * The set is cleared whenever the buffer is replaced wholesale, but only ONE hook owns that
 * discipline. Keys that are unique for the lifetime of the page are the second, independent reason
 * a stale entry cannot do damage: `r42` is minted once, so `r42:category` can never come to mean a
 * different row.
 *
 * Reset it per document - which looks like a tidy way to get deterministic keys in tests - and a
 * leftover entry silently re-points at a real row in the next document, pinning a field to a value
 * the reviewer never typed there. It surfaces as "my edit did not stick" or "a value I did not type
 * appeared", intermittently, depending on the order documents were opened in that browser session.
 * Tests that want fixed keys should build `EditorRow`s directly, as the existing ones do.
 */
let keySeq = 0;

/** Tag API rows with stable client keys for editing. */
export function withKeys(rows: Row[]): EditorRow[] {
  return rows.map((row) => ({ ...row, _key: `r${keySeq++}` }));
}

/** A fresh key for a client-created row (insert/split). */
export function newKey(): string {
  return `r${keySeq++}`;
}

/** Drop the client-only key before sending rows to the server. */
export function stripKeys(rows: EditorRow[]): Row[] {
  return rows.map((row) => {
    const copy: Partial<EditorRow> = { ...row };
    delete copy._key;
    // Read-only and server-computed: the save never stores them, so they are not sent.
    delete copy.merged_pieces;
    delete copy.left_out_of_export;
    delete copy.category_check;
    return copy as Row;
  });
}

/** Editor rows sorted by page range (the table always renders in ascending order). */
export function sortRows<T extends Row>(rows: T[]): T[] {
  return [...rows].sort((a, b) => a.start - b.start || a.end - b.end);
}

// The export fold's patterns (backend `summarize_engine._RFA_TITLE` and `_WORK_STATUS_TITLE`), so a
// hand merge and the server's own merges (`visit_merge`, `date_entries`) read one rule.
const RFA_TITLE = /\bREQUEST FOR AUTHORI[SZ]ATION\b|\bRFA\b/i;
const WORK_STATUS_TITLE = /\bWORK (?:ACTIVITY )?STATUS\b|\bRETURN[- ]TO[- ]WORK\b/i;
// The visit documents an RFA or a work status belongs to: a PR-2 (1), a PR-4 (2), a therapy
// note (5).
const VISIT_CATEGORIES = new Set(["1", "2", "5"]);

/**
 * Whether `row` joins a visit: an RFA (category 10 titled as one) or a work status (titled as one,
 * whatever its category but a diagnostic study's). The backend's `visit_merge.joins_a_visit`.
 */
export function joinsAVisit(row: Row): boolean {
  const category = String(row.category);
  if (category === "3") return false;
  const title = String(row.title ?? "");
  return WORK_STATUS_TITLE.test(title) || (category === "10" && RFA_TITLE.test(title));
}

/**
 * Merge `lower` into `upper`, for "merge up" and "apply suggested merges".
 *
 * The merged row keeps the UPPER row's identity - title, date, category - which is deliberate:
 * merging means "this continues the document above". The reviewers were asked and said they would
 * rather the PR-2 gave the heading but will fix that by hand, so identity is not what this combines.
 *
 * ONE EXCEPTION: an RFA or a work status above the visit it belongs to (a PR-2, a PR-4 or a therapy
 * note). The merged row is then the VISIT - its category, title, date, date of injury and method -
 * because the summary is written for the row's category: an RFA's category 10 summarized the visit
 * as the form and left the report out (8 such merged rows on the live box, 2026-11-24). The row's
 * client key and its start stay the upper row's.
 *
 * `include` is NOT identity, it is the work item, and it is combined the same way `flag` is: if
 * either half was going to be summarized, the merged document is. Taking the upper row's value
 * verbatim silently dropped the lower one's content - a 52-page evaluation merged into a 2-page
 * cover sheet in category 100 (the one category that defaults to include:false) left the whole
 * evaluation inside an unchecked row, and the server writes the client's `include` through
 * unchanged. Nothing on screen names the document that stopped being summarized, and content that
 * reaches no deliverable is never surfaced again.
 */
export function mergeRows<T extends Row>(upper: T, lower: T): T {
  const visitBelow =
    joinsAVisit(upper) && VISIT_CATEGORIES.has(String(lower.category)) && !joinsAVisit(lower);
  return {
    ...upper,
    ...(visitBelow
      ? {
          category: lower.category,
          title: lower.title,
          date: lower.date,
          injury_date: lower.injury_date,
          method: lower.method,
          ruled_paperwork: lower.ruled_paperwork,
        }
      : {}),
    end: Math.max(Number(upper.end), Number(lower.end)),
    flag: [upper.flag, lower.flag].includes("x") ? "x" : "-",
    include: upper.include !== false || lower.include !== false,
  };
}

/**
 * The pieces "Split back" restores on a row the automatic visit merge made, or null.
 *
 * The server sends them while the saved row's pages match; this re-checks against the LIVE row,
 * because a local edit (a merge, a split, a moved boundary) changes the pages before any save, and
 * the pieces no longer describe that row. Two or more pieces covering exactly the row's pages.
 */
export function mergedPieces(row: Row): RowPiece[] | null {
  const pieces = row.merged_pieces;
  if (!pieces || pieces.length < 2) return null;
  const first = pieces[0];
  const last = pieces.at(-1);
  return last &&
    Number(first.start) === Number(row.start) &&
    Number(last.end) === Number(row.end)
    ? pieces
    : null;
}

/** The categories of a QME/AME evaluation (12 supplemental, 13 the report). */
const EVALUATION_CATEGORIES = new Set(["12", "13"]);

/**
 * What the automatic merge joined, for the mark on a merged row: a QME/AME report's pieces when
 * the first piece is the evaluation (the senior reviewer, 2026-12-14: its review of records is
 * always merged with the rest of the report), else one visit's.
 */
export function mergedWhat(pieces: RowPiece[]): string {
  return EVALUATION_CATEGORIES.has(String(pieces[0]?.category))
    ? "pieces of one QME/AME report"
    : "pieces of one visit (same date)";
}

/**
 * Apply the row changes another tab made server-side onto the editor's in-memory rows.
 *
 * Only the two fields another tab can write are taken from the server - `include` (Duplicates:
 * "keep this one") and `category` (Summaries: re-classify) - and only for a row the reviewer has
 * not re-spanned. Everything else stays local, because the local copy may hold edits that are not
 * saved yet and replacing the buffer wholesale is how they were being lost.
 *
 * Matching is by page span: rows carry no stable id, and neither of those two writes moves a
 * boundary. A local row whose span has no server twin keeps its own values - the reviewer has
 * redefined that document, so their split/merge is the newer fact.
 *
 * `touched` closes the remaining hole: both of those fields are editable in the workbench too, so
 * taking the server's value unconditionally still reverted an unsaved re-classify or untick. Any
 * `_key:field` in the set is one the reviewer has changed since the last successful save, and their
 * value wins. Everything untouched still tracks the server, which is the whole point of the reload.
 */
export function applyServerRowChanges<T extends EditorRow>(
  local: T[],
  server: Row[],
  touched: ReadonlySet<string> = new Set(),
): T[] {
  const bySpan = new Map(server.map((row) => [`${row.start}-${row.end}`, row]));
  return local.map((row) => {
    const match = bySpan.get(`${row.start}-${row.end}`);
    if (!match) return row;
    return {
      ...row,
      include: touched.has(touchKey(row, "include")) ? row.include : match.include,
      category: touched.has(touchKey(row, "category")) ? row.category : match.category,
    };
  });
}

/** The two fields another tab can write, and so the only two that can collide with a local edit. */
export const SERVER_WRITABLE_FIELDS = ["include", "category"] as const;

/** Identity for one field of one row in the touched set: the client key, which survives an edit to
 *  any of the row's values (only a split or an insert mints a new one). */
export function touchKey(row: { _key: string }, field: string): string {
  return `${row._key}:${field}`;
}

/**
 * The `_key:field` entries to add to the touched set for an edit that turns `previous` into `next`.
 *
 * Only the server-writable fields are tracked, because they are the only ones
 * `applyServerRowChanges` would otherwise overwrite. Tracking every field would grow a set nothing
 * reads.
 */
export function touchedFields(previous: EditorRow[], next: EditorRow[]): string[] {
  const before = new Map(previous.map((row) => [row._key, row]));
  const keys: string[] = [];
  for (const row of next) {
    const was = before.get(row._key);
    if (!was) continue; // a brand-new row carries the reviewer's values in full already
    for (const field of SERVER_WRITABLE_FIELDS) {
      if (was[field] !== row[field]) keys.push(touchKey(row, field));
    }
  }
  return keys;
}

/** The General category, which is also where the cascade parks anything it could not answer. */
const GENERAL = "100";

/** The one `method` that means General was a CONFIDENT answer: the embedding stage and the LLM
 *  independently both said paperwork. Every other value is a guess, a single-signal answer, or a
 *  failure - all of which the reviewer asked to see. */
const CONFIDENT_PAPERWORK = "llm+embedding";

/**
 * A sub-document nothing identified: it sits in General and no rule put it there.
 *
 * The reviewers asked to keep these out of the summary but still look through them in case
 * something important is in there (issue #144), and today they cannot be listed - General holds
 * both "this is paperwork" and "we could not tell", and `flag` does not separate them either
 * (74% of rows carry it, and on a rule-matched row that can only be the segmenter).
 *
 * A row whose title a rule sends somewhere OTHER than General counts as one of these. It is
 * stored at 100 only because it was segmented before that rule shipped, so it needs a look rather
 * than being settled paperwork - which is why this tests `ruled_paperwork` and not "no rule".
 *
 * `ruled_paperwork` and `method` answer DIFFERENT questions and both are needed. The first is a
 * live replay of today's rules; the second is frozen at segment time and is the only record of how
 * confident the cascade was when it ran. So a row can be `method: "rules"` yet not ruled paperwork
 * today - the rule was since narrowed, nobody currently calls it paperwork, and it belongs in the
 * list. Only `llm+embedding` is excluded on the method, because only there did two independent
 * signals agree. A missing method means UNKNOWN, never confident: every row segmented before the
 * column existed reads that way, and they stay in the list exactly as they were.
 */
export function couldNotIdentify(row: Row): boolean {
  if (String(row.category) !== GENERAL) return false;
  return !row.ruled_paperwork && row.method !== CONFIDENT_PAPERWORK;
}

/** The two `method` values that mean the category was DECIDED rather than guessed: a rule fired, or
 *  the embedding stage and the LLM independently agreed. Everything else is one signal, a
 *  disagreement, or a failure. */
const DECIDED = new Set(["rules", CONFIDENT_PAPERWORK]);

/**
 * The cascade was unsure and it landed on a real category anyway.
 *
 * `couldNotIdentify` above is scoped to General, which is where uncertainty is VISIBLE: the row is
 * excluded, nothing is written, and the reviewer is told to look. The same uncertainty landing on
 * 13 or 5 is the harder case - the row is summarized under that category's point list, ships, and
 * nothing on screen says the category was a coin-flip. An EMG report written up with the evaluation
 * checklist reads perfectly plausibly and is wrong.
 *
 * Measured 2026-08-31 over every row carrying a method: 82 were low-confidence, 31 of them in
 * General and already listed, and **51 on a shipping category with 40 included for summary** -
 * invisible. `flag` does not help; 79% of all rows carry it.
 *
 * DISJOINT from `couldNotIdentify` on purpose, rather than a superset. The two chips say different
 * things ("nothing named this" vs "we guessed"), and rows-table deliberately avoids putting two
 * signals on one line because they cannot be told apart.
 *
 * NOT wired into the `Could not identify` FILTER, and that is a decision rather than an
 * oversight. That filter is a to-do list and clears the moment a reviewer re-categorizes a row,
 * because `couldNotIdentify` reads the LIVE category. `method` is frozen at segment time and
 * survives a row save, so a guessed row added to that list could never be cleared - the reviewer
 * would check it, fix it, and watch it stay. Provenance and a to-do list are different things.
 * Whether the list should grow to cover these is on issue #197.
 *
 * Takes only the two fields it reads, so the Summaries tab can pass a summary's LIVE row values
 * (`rowCategoryLive` / `rowMethodLive`) through the same function. One definition of "guessed"
 * for both surfaces - a server-side boolean would have been a second one, free to drift.
 *
 * A MISSING method reads as false here, which is the opposite of `couldNotIdentify`'s treatment,
 * and the asymmetry is deliberate. There, unknown must not be read as confident, so it stays in a
 * list the reviewer is already looking through. Here, unknown would flag every row segmented before
 * the column existed - thousands of them, none of them evidence of anything - and a filter that
 * matches everything surfaces nothing.
 */
export function categoryWasGuessed(row: Pick<Row, "category" | "method">): boolean {
  if (String(row.category) === GENERAL) return false; // couldNotIdentify owns that half
  return Boolean(row.method) && !DECIDED.has(String(row.method));
}

/** Why a row's category needs a look (`Row.category_check`). */
export type CategoryCheckReason = CategoryCheck["reason"];

/** The hover text of the "Check category" chip, by reason. */
export const CATEGORY_CHECK_HINTS: Record<CategoryCheckReason, string> = {
  visit_title:
    "The title only says progress note, follow-up or progress report. Reviewers often move these to therapy notes (5).",
  model_category:
    "No title rule decided this category; the AI chose it, and reviewers often change it for these documents.",
  no_findings:
    "These pages print no impression or findings. It may be the order or request for a study, not the study itself.",
  blank_pages:
    "These pages carry almost no text: blank pages, a stamp only or a form nobody filled in. Check the category and whether to summarize it.",
};

/**
 * Why this row's CATEGORY needs a look on the identification step, or null - the category half of
 * the "Needs a look" filter (`needsALook`).
 *
 * The server works the reason out on the saved row (backend `row_checks`, which is where the
 * measurement behind each reason is) and says which category it was for. It applies only while the
 * row is still in that category, so re-filing it drops it at once, with no save. Confirming the
 * category leaves it listed: this is where to look first, not a to-do list.
 */
export function categoryToCheck(
  row: Pick<Row, "category" | "category_check">,
): CategoryCheckReason | null {
  const check = row.category_check;
  if (!check || String(row.category) !== String(check.category)) return null;
  return check.reason;
}

/**
 * Does this row need a look on the identification step? The senior reviewer, 2026-12-09: make the
 * first check much faster by flagging only what the system "really isn't sure about, like ... where
 * the split was uncertain or it wasn't sure about the category".
 *
 * The split half is the row's merge suggestion (the verify pass's, or the visit-piece and
 * deposition hints when VISIT_MERGE_HINTS is on): it may continue the document above. The first
 * row has nothing above it. The category half is `categoryToCheck`. Measured on the live box
 * (backend `row_checks`): with the hints on, a third of a record's rows, holding about 70% of the
 * fixes that reach the letter.
 */
export function needsALook(rows: readonly Row[], index: number): boolean {
  const row = rows[index];
  if (!row) return false;
  return (index > 0 && Boolean(row.suggest_merge)) || categoryToCheck(row) !== null;
}

/**
 * Client-side row validation, mirroring the server rules (app/services/rows.py). Gaps between
 * documents are allowed on purpose (users skip junk pages); overlaps are not. Returns a map of
 * row index -> first error message.
 */
export function rowErrors(rows: Row[], totalPages: number): Map<number, string> {
  const errors = new Map<number, string>();
  let previousEnd = 0;
  rows.forEach((row, i) => {
    const s = Number(row.start);
    const e = Number(row.end);
    if (!Number.isInteger(s) || !Number.isInteger(e)) {
      errors.set(i, "pages must be numbers");
    } else if (s < 1 || e > totalPages || s > e) {
      errors.set(i, `needs 1 <= start <= end <= ${totalPages}`);
    } else if (s <= previousEnd) {
      errors.set(i, "overlaps the previous document");
    }
    previousEnd = Math.max(previousEnd, Number.isInteger(e) ? e : previousEnd);
  });
  return errors;
}

/**
 * Fields whose edit means the reviewer has adjudicated the row, so the review flag can come down.
 *
 * Named individually rather than "anything but `flag`", because the two omissions are the decision:
 *
 *   - `flag` itself is the reviewer's explicit control. Clearing on it would make ticking the box
 *     impossible - the tick would immediately undo itself.
 *   - `include` is the work item, not an adjudication. Deciding whether a document is summarized is
 *     a different question from whether its boundaries and category are right, and a reviewer
 *     sweeping the Summarize column would silently clear every flag on the record.
 *
 * `suggest_merge` is absent because nothing reviewer-facing sets it.
 */
const ADJUDICATING_FIELDS = ["title", "category", "start", "end", "date", "injury_date"] as const;

/**
 * A row patch, with the review flag cleared when the edit adjudicates the row (#214).
 *
 * The flag only ever went UP. It arrives from segmentation - which sets it on 77% of rows - and the
 * work that means "I have looked at this and dealt with it" left it exactly as the segmenter wrote
 * it, so clearing it was a second, separate tick that bought the reviewer nothing. Both tables read
 * 77.0%, before and after reviewer editing: not a signal that decayed, the arithmetic of a counter
 * with no decrement anyone is motivated to use.
 *
 * Only a REAL change clears. A patch that re-sends the value already there is a focus/blur or a
 * re-render, not an adjudication, and treating it as one would clear flags nobody touched.
 *
 * Deliberately does NOT change what SETS the flag. That is the open half of #214 and needs a
 * reviewer to answer it; this only makes the existing signal capable of going down.
 */
export function clearFlagOnEdit<T extends Row>(row: T, patch: Partial<Row>): Partial<Row> {
  if (String(row.flag).toLowerCase() !== "x") return patch;
  const adjudicated = ADJUDICATING_FIELDS.some(
    (key) => key in patch && String(patch[key] ?? "") !== String(row[key] ?? ""),
  );
  return adjudicated ? { ...patch, flag: "-" } : patch;
}

/**
 * A row's `start` IS the boundary it shares with the row above, so moving it moves both sides.
 *
 * Segmentation already guarantees rows tile: `merge_window_rows` discards every `end` the model
 * reported and re-derives it as `next.start - 1`, because only the STARTS are the model's answer.
 * The editor dropped that invariant the moment a reviewer typed - `start` and `end` are two
 * independent number inputs - so correcting one misplaced boundary took two edits, with the rows
 * overlapping in between, which is a blocking error. A reviewer reported the model landing "off by
 * a page or two" and "the next several documents are off and I have to manually fix everything":
 * the model placing N boundaries badly cost 2N edits, not N.
 *
 * ONLY when the two were already tiled. A gap is legal - `rowErrors` rejects overlaps and permits
 * gaps, and deleting a sub-document leaves one - so a gap the reviewer made is theirs, and closing
 * it silently would be the same class of surprise this removes. Editing an `end` is deliberately
 * left alone, which is what keeps a gap something they can still make on purpose, and it is the
 * asymmetry the backend already has: starts are the answer, ends are derived from them.
 *
 * The previous row's flag is NOT cleared. `clearFlagOnEdit` means "the reviewer has looked at this
 * row and dealt with it", and they have not - they adjudicated the boundary, not the document above
 * it. A row that silently leaves the to-check list is worse than one that stays on it.
 *
 * Takes the rows as they WERE: whether the two are tiled is a fact about the state before this
 * keystroke, not after it.
 */
export function moveSharedBoundary<T extends Row>(
  rows: T[],
  i: number,
  start: Row["start"],
): T[] {
  const previous = rows[i - 1];
  if (!previous) return rows;
  if (Number(previous.end) + 1 !== Number(rows[i].start)) return rows;
  return rows.map((r, idx) =>
    idx === i - 1 ? { ...r, end: Number(start) - 1 } : r,
  );
}
