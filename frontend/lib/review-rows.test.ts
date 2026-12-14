import { describe, expect, it } from "vitest";

import {
  applyServerRowChanges,
  categoryToCheck,
  categoryWasGuessed,
  clearFlagOnEdit,
  couldNotIdentify,
  joinsAVisit,
  mergeRows,
  mergedPieces,
  mergedWhat,
  moveSharedBoundary,
  needsALook,
  newKey,
  rowErrors,
  sortRows,
  stripKeys,
  touchedFields,
  touchKey,
  withKeys,
} from "@/lib/review-rows";
import type { Row } from "@/lib/types";

// Expected values are derived from the DOCUMENTED rule (mirrored server-side in
// app/services/rows.py): integer pages, 1 <= start <= end <= total, ascending, non-overlapping;
// gaps between documents are allowed on purpose. They are NOT read back off the implementation.
const row = (start: number, end: number): Row => ({
  start,
  end,
  category: "1",
  title: "",
  date: "",
  injury_date: "",
  flag: "-",
  suggest_merge: false,
  include: true,
});

describe("rowErrors", () => {
  it("returns no errors for contiguous, in-range, ascending rows", () => {
    expect(rowErrors([row(1, 3), row(4, 6)], 6).size).toBe(0);
  });

  it("allows a gap between documents (skipped junk pages)", () => {
    // page 4 is skipped between [1-3] and [5-6] - a legal gap, not an error.
    expect(rowErrors([row(1, 3), row(5, 6)], 6).size).toBe(0);
  });

  it("flags an overlap with the previous document", () => {
    // second row start 3 <= previous end 3 -> overlap.
    expect(rowErrors([row(1, 3), row(3, 5)], 5).get(1)).toBe("overlaps the previous document");
  });

  it("treats start == previousEnd + 1 as valid (overlap boundary)", () => {
    expect(rowErrors([row(1, 3), row(4, 5)], 5).size).toBe(0);
  });

  it("flags start < 1", () => {
    expect(rowErrors([row(0, 2)], 5).get(0)).toBe("needs 1 <= start <= end <= 5");
  });

  it("flags end > totalPages", () => {
    expect(rowErrors([row(1, 6)], 5).get(0)).toBe("needs 1 <= start <= end <= 5");
  });

  it("flags start > end", () => {
    expect(rowErrors([row(4, 2)], 5).get(0)).toBe("needs 1 <= start <= end <= 5");
  });

  it("accepts end == totalPages and start == end (range boundaries)", () => {
    expect(rowErrors([row(5, 5)], 5).size).toBe(0);
  });

  it("flags a non-integer page as not a number", () => {
    expect(rowErrors([row(1.5, 2)], 5).get(0)).toBe("pages must be numbers");
  });

  it("collects errors for EVERY invalid row (client does not stop at the first)", () => {
    // Unlike the server twin (returns the first error), the client maps all of them for the editor.
    const errs = rowErrors([row(0, 2), row(6, 7)], 5); // row 0 start<1; row 1 end>5
    expect(errs.size).toBe(2);
    expect(errs.get(0)).toBe("needs 1 <= start <= end <= 5");
    expect(errs.get(1)).toBe("needs 1 <= start <= end <= 5");
  });

  it("advances previousEnd past a non-integer row so a later overlap still flags", () => {
    // row 0 has a non-integer start but an integer end (3), so previousEnd advances to 3;
    // row 1 starting at 2 then overlaps it.
    const errs = rowErrors([row(1.5, 3), row(2, 4)], 5);
    expect(errs.get(0)).toBe("pages must be numbers");
    expect(errs.get(1)).toBe("overlaps the previous document");
  });
});

describe("sortRows", () => {
  it("sorts by start then end without mutating the input", () => {
    const input = [row(5, 6), row(1, 3), row(1, 2)];
    const sorted = sortRows(input);
    expect(sorted.map((r) => [r.start, r.end])).toEqual([
      [1, 2],
      [1, 3],
      [5, 6],
    ]);
    expect(input.map((r) => r.start)).toEqual([5, 1, 1]); // original array untouched
  });
});

describe("couldNotIdentify", () => {
  // The rule is stated in issue #144: a document nothing identified is one that landed in General
  // (100) without a rule putting it there. Expected values come from that rule, not from the code.
  const general = (over: Partial<Row>): Row => ({ ...row(1, 2), category: "100", ...over });

  it("is true for a General row no rule claimed", () => {
    expect(couldNotIdentify(general({ ruled_paperwork: false }))).toBe(true);
  });

  it("is false when a rule named the title as paperwork", () => {
    expect(couldNotIdentify(general({ ruled_paperwork: true }))).toBe(false);
  });

  it("is true when a rule now sends the title elsewhere", () => {
    // ruled_paperwork is false for a rule answering any category other than 100. Such a row sits
    // in General only because it was segmented before that rule shipped, so it needs a look.
    const stale = general({ ruled_paperwork: false, title: "History and Physical" });
    expect(couldNotIdentify(stale)).toBe(true);
  });

  it("is false outside General, whatever the rule said", () => {
    expect(couldNotIdentify({ ...row(1, 2), category: "5", ruled_paperwork: false })).toBe(false);
    expect(couldNotIdentify({ ...row(1, 2), category: "5", ruled_paperwork: true })).toBe(false);
  });

  it("is true for a General row the server sent no verdict for", () => {
    // Rows the editor creates itself (insert, split) carry no verdict, and none of them is
    // paperwork a rule named - so the absent field must read as "not ruled", never as unknown.
    expect(couldNotIdentify(general({}))).toBe(true);
  });

  it("is false when both signals independently agreed it is paperwork", () => {
    // The only method that means General was a CONFIDENT answer rather than a guess (#188).
    expect(couldNotIdentify(general({ method: "llm+embedding" }))).toBe(false);
  });

  it("is true for every other method, including the ones that mean failure", () => {
    // llm-disagree is the population the reviewers actually asked to look through; timeout is a
    // row the categorization pool never finished, so nothing classified it at all.
    for (const method of [
      "llm-disagree",
      "llm-only",
      "embedding-only",
      "no-signal",
      "empty",
      "timeout",
    ]) {
      expect(couldNotIdentify(general({ method }))).toBe(true);
    }
  });

  it("is true when a rule decided at segment time but no longer claims the title", () => {
    // method "rules" is NOT excluded. It records that a rule fired when the row was segmented; if
    // that rule has since been narrowed, ruled_paperwork is false and nobody calls it paperwork
    // today - so it belongs in the list. Excluding on method here would hide it forever.
    expect(couldNotIdentify(general({ method: "rules", ruled_paperwork: false }))).toBe(true);
  });

  it("treats an absent or null method as unknown, never as confident", () => {
    // The regression guard for every row segmented before the column existed: they read null and
    // must keep behaving exactly as they did before #188 shipped.
    expect(couldNotIdentify(general({ method: null }))).toBe(true);
    expect(couldNotIdentify(general({ method: undefined }))).toBe(true);
  });
});

describe("withKeys / newKey / stripKeys", () => {
  it("assigns a unique _key to each row", () => {
    const keyed = withKeys([row(1, 2), row(3, 4)]);
    expect(new Set(keyed.map((r) => r._key)).size).toBe(2);
  });

  it("newKey returns a fresh key each call", () => {
    expect(newKey()).not.toBe(newKey());
  });

  it("stripKeys removes the client-only _key", () => {
    const stripped = stripKeys(withKeys([row(1, 2)]));
    expect(stripped.every((r) => !("_key" in r))).toBe(true);
  });
});

describe("mergeRows", () => {
  const r = (over: Partial<Row>): Row => ({ ...row(1, 3), ...over });

  it("takes the span of both halves and the upper row's identity", () => {
    const merged = mergeRows(
      r({ start: 1, end: 3, category: "13", title: "Upper", date: "01/02/2026" }),
      r({ start: 4, end: 9, category: "1", title: "Lower", date: "05/06/2026" }),
    );
    expect([merged.start, merged.end]).toEqual([1, 9]);
    // Identity comes from the upper row on purpose - "this continues the document above".
    expect([merged.category, merged.title, merged.date]).toEqual(["13", "Upper", "01/02/2026"]);
  });

  it("keeps the merged document in the deliverable when EITHER half was in it", () => {
    // The reported failure: a 2-page cover sheet in category 100 (include:false by default) sitting
    // above a 52-page evaluation. Merging used to hand the merged row the cover sheet's `include`,
    // so the evaluation stopped being summarized and nothing on screen said which document went.
    const merged = mergeRows(
      r({ start: 92, end: 93, category: "100", include: false }),
      r({ start: 94, end: 145, category: "13", include: true }),
    );
    expect(merged.include).toBe(true);
    // ...and the other way round, since a bulk apply merges in page order either way.
    expect(mergeRows(r({ include: true }), r({ include: false })).include).toBe(true);
  });

  it("only excludes the merged document when NEITHER half was included", () => {
    expect(mergeRows(r({ include: false }), r({ include: false })).include).toBe(false);
  });

  it("carries the manual-check flag across, as before", () => {
    expect(mergeRows(r({ flag: "-" }), r({ flag: "x" })).flag).toBe("x");
    expect(mergeRows(r({ flag: "x" }), r({ flag: "-" })).flag).toBe("x");
    expect(mergeRows(r({ flag: "-" }), r({ flag: "-" })).flag).toBe("-");
  });

  it("does not shrink the merged row when the lower half ends earlier", () => {
    expect(mergeRows(r({ start: 1, end: 9 }), r({ start: 4, end: 6 })).end).toBe(9);
  });

  it("makes an RFA or work status merged with the visit below it the VISIT", () => {
    // 2026-11-24: an RFA merged above its History and Physical kept category 10, so the visit was
    // summarized as the form. The merged row is now the visit; the key and start stay the upper's.
    const merged = mergeRows(
      {
        ...r({ start: 1, end: 1, category: "10", title: "Dr. Roe Request for Authorization" }),
        method: "rules",
        _key: "r-upper",
      },
      {
        ...r({
          start: 2,
          end: 5,
          category: "1",
          title: "Dr. Roe History and Physical",
          date: "06/18/2026",
          injury_date: "01/02/2026",
        }),
        method: "llm+embedding",
        _key: "r-lower",
      },
    );
    expect([merged.start, merged.end, merged._key]).toEqual([1, 5, "r-upper"]);
    expect([merged.category, merged.title, merged.date, merged.injury_date, merged.method]).toEqual(
      ["1", "Dr. Roe History and Physical", "06/18/2026", "01/02/2026", "llm+embedding"],
    );
    // A work status takes its visit's identity the same way, whatever category it was filed in.
    const slip = mergeRows(
      r({ category: "100", title: "Work Status Report" }),
      r({ category: "5", title: "Physical Therapy Note" }),
    );
    expect([slip.category, slip.title]).toEqual(["5", "Physical Therapy Note"]);
    // ...and a PR-4 below its RFA.
    const pr4 = mergeRows(
      r({ category: "10", title: "RFA" }),
      r({ category: "2", title: "PR-4 Permanent and Stationary Report" }),
    );
    expect(pr4.category).toBe("2");
  });

  it("keeps the upper row's identity for every other merge", () => {
    // The visit above its own RFA, an RFA above another RFA, an RFA above a diagnostic study, and
    // orders (category 10 not titled as an RFA) above a visit: "this continues the document above".
    const rfa = r({ category: "10", title: "Request for Authorization" });
    const visit = r({ category: "1", title: "PR-2 Progress Report" });
    expect(mergeRows(visit, rfa).category).toBe("1");
    expect(mergeRows(rfa, rfa).category).toBe("10");
    expect(mergeRows(rfa, r({ category: "3", title: "MRI Lumbar Spine" })).category).toBe("10");
    expect(mergeRows(r({ category: "10", title: "Orders" }), visit).category).toBe("10");
    expect(mergeRows(r({ category: "3", title: "Work Status" }), visit).category).toBe("3");
    // A work status filed as a progress note below an RFA is a form too, not the visit.
    const slip = r({ category: "1", title: "Work Status Report" });
    expect(mergeRows(rfa, slip).title).toBe("Request for Authorization");
  });
});

describe("joinsAVisit", () => {
  it("names an RFA titled as one in category 10 and a work status in any category", () => {
    const at = (category: string, title: string) => joinsAVisit({ ...row(1, 1), category, title });
    expect(at("10", "Dr. Roe REQUEST FOR AUTHORIZATION")).toBe(true);
    expect(at("10", "RFA")).toBe(true);
    expect(at("1", "Work Activity Status Report")).toBe(true);
    expect(at("100", "Return to Work Slip")).toBe(true);
    expect(at("1", "Request for Authorization")).toBe(false); // an RFA joins only in category 10
    expect(at("10", "Orders")).toBe(false);
    expect(at("3", "Work Status")).toBe(false); // a diagnostic study never joins
    expect(at("1", "PR-2 Progress Report")).toBe(false);
  });
});

describe("applyServerRowChanges", () => {
  const local = (over: Partial<Row & { _key: string }> = {}): Row & { _key: string } => ({
    ...row(1, 3),
    _key: "k1",
    ...over,
  });

  it("takes include and category from the server for a row with the same span", () => {
    const result = applyServerRowChanges(
      [local({ start: 1, end: 3, include: true, category: "1" })],
      [{ ...row(1, 3), include: false, category: "5" }],
    );
    expect(result[0].include).toBe(false);
    expect(result[0].category).toBe("5");
  });

  it("keeps every local edit the reviewer has not saved yet", () => {
    // This is the whole point: the Duplicates tab wrote `include`, and the reviewer's retitle and
    // re-date are only in this buffer. Replacing it wholesale is what discarded them.
    const result = applyServerRowChanges(
      [local({ title: "Reviewer's title", date: "09/09/2026", injury_date: "01/01/2020" })],
      [{ ...row(1, 3), title: "", date: "", injury_date: "", include: false }],
    );
    expect(result[0].title).toBe("Reviewer's title");
    expect(result[0].date).toBe("09/09/2026");
    expect(result[0].injury_date).toBe("01/01/2020");
    expect(result[0]._key).toBe("k1"); // the client key survives, so React keeps input focus
  });

  it("leaves a row the reviewer has re-spanned entirely alone", () => {
    // No server twin: the reviewer has redefined this document, so their split is the newer fact.
    const result = applyServerRowChanges(
      [local({ start: 1, end: 2, include: true })],
      [{ ...row(1, 3), include: false }],
    );
    expect(result[0].include).toBe(true);
    expect([result[0].start, result[0].end]).toEqual([1, 2]);
  });

  it("keeps the local row set - it never adds or drops rows", () => {
    const result = applyServerRowChanges(
      [local({ _key: "a", start: 1, end: 2 }), local({ _key: "b", start: 3, end: 4 })],
      [{ ...row(1, 9) }],
    );
    expect(result.map((r) => r._key)).toEqual(["a", "b"]);
  });
});

describe("applyServerRowChanges with a touched set", () => {
  const local = (over: Partial<Row & { _key: string }> = {}): Row & { _key: string } => ({
    ...row(1, 3),
    _key: "k1",
    ...over,
  });

  it("keeps an unsaved re-classify instead of reverting it to the server's category", () => {
    // Measured on the previous fix: re-classifying a DIFFERENT summary on the Summaries tab fired
    // reloadRows and reverted this row's unsaved category, because the server value was taken
    // unconditionally for every span-matched row.
    const rows = [local({ category: "13" })]; // reviewer typed 13, not saved yet
    const server = [{ ...row(1, 3), category: "1" }];
    const touched = new Set([touchKey(rows[0], "category")]);
    expect(applyServerRowChanges(rows, server, touched)[0].category).toBe("13");
    // Without the touched entry the server still wins - that is the reload doing its job.
    expect(applyServerRowChanges(rows, server)[0].category).toBe("1");
  });

  it("keeps an unsaved untick instead of re-including the row", () => {
    const rows = [local({ include: false })]; // reviewer unticked "summarize", not saved yet
    const server = [{ ...row(1, 3), include: true }];
    const touched = new Set([touchKey(rows[0], "include")]);
    expect(applyServerRowChanges(rows, server, touched)[0].include).toBe(false);
  });

  it("protects only the touched field, so the other still tracks the server", () => {
    const rows = [local({ category: "13", include: true })];
    const server = [{ ...row(1, 3), category: "1", include: false }];
    const result = applyServerRowChanges(rows, server, new Set([touchKey(rows[0], "category")]));
    expect(result[0].category).toBe("13"); // the reviewer's
    expect(result[0].include).toBe(false); // the Duplicates tab's
  });

  it("protects one row without protecting its neighbour", () => {
    const rows = [
      local({ _key: "a", start: 1, end: 3, category: "13" }),
      local({ _key: "b", start: 4, end: 6, category: "13" }),
    ];
    const server = [
      { ...row(1, 3), category: "1" },
      { ...row(4, 6), category: "1" },
    ];
    const result = applyServerRowChanges(rows, server, new Set(["a:category"]));
    expect(result.map((r) => r.category)).toEqual(["13", "1"]);
  });
});

describe("touchedFields", () => {
  const r = (over: Partial<Row & { _key: string }> = {}): Row & { _key: string } => ({
    ...row(1, 3),
    _key: "k1",
    ...over,
  });

  it("reports the server-writable fields an edit changed", () => {
    expect(touchedFields([r()], [r({ category: "13" })])).toEqual(["k1:category"]);
    expect(touchedFields([r()], [r({ include: false })])).toEqual(["k1:include"]);
    expect(touchedFields([r()], [r({ category: "13", include: false })])).toEqual([
      "k1:include",
      "k1:category",
    ]);
  });

  it("reports nothing for an edit to a field the server never writes", () => {
    // Title/date collisions cannot happen, so tracking them would grow a set nothing reads.
    expect(touchedFields([r()], [r({ title: "New title", date: "01/01/2026" })])).toEqual([]);
  });

  it("reports nothing when an edit changes no value", () => {
    expect(touchedFields([r()], [r()])).toEqual([]);
  });

  it("ignores a row that did not exist before the edit", () => {
    // A split or insert mints a new _key; the row already carries the reviewer's values in full.
    expect(touchedFields([r({ _key: "a" })], [r({ _key: "a" }), r({ _key: "b" })])).toEqual([]);
  });

  it("follows the row's key, not its position", () => {
    const before = [r({ _key: "a", start: 4, end: 6 }), r({ _key: "b", start: 1, end: 3 })];
    const after = [r({ _key: "b", start: 1, end: 3 }), r({ _key: "a", start: 4, end: 6, include: false })];
    expect(touchedFields(before, after)).toEqual(["a:include"]);
  });
});

describe("categoryWasGuessed", () => {
  const shipping = (over: Partial<Row>): Row => ({ ...row(1, 2), category: "13", ...over });

  it("flags a row the cascade guessed onto a real category", () => {
    // Adam's EMG report, 2026-08-31: method=llm-disagree, category 13, included, summarized under
    // the evaluation point list. Nothing on screen said the category was a coin-flip.
    expect(categoryWasGuessed(shipping({ method: "llm-disagree" }))).toBe(true);
  });

  it("stays quiet when a rule decided the category", () => {
    expect(categoryWasGuessed(shipping({ method: "rules" }))).toBe(false);
  });

  it("stays quiet when both classifiers independently agreed", () => {
    expect(categoryWasGuessed(shipping({ method: "llm+embedding" }))).toBe(false);
  });

  it("flags every other method value", () => {
    for (const method of ["llm-disagree", "llm-only", "embedding-only", "no-signal", "empty", "timeout"]) {
      expect(categoryWasGuessed(shipping({ method }))).toBe(true);
    }
  });

  it("reads a MISSING method as not guessed - the opposite of couldNotIdentify, on purpose", () => {
    // Unknown must not be read as confident inside General, where the reviewer is already looking.
    // Here it would flag every row segmented before the column existed - thousands, none of them
    // evidence - and a filter matching everything surfaces nothing.
    expect(categoryWasGuessed(shipping({}))).toBe(false);
    expect(categoryWasGuessed(shipping({ method: null }))).toBe(false);
  });

  it("leaves General to couldNotIdentify, so a row never carries both chips", () => {
    const general = { ...row(1, 2), category: "100", method: "llm-disagree", ruled_paperwork: false };
    expect(categoryWasGuessed(general)).toBe(false);
    expect(couldNotIdentify(general)).toBe(true);
  });
});

describe("the two predicates are disjoint and neither drives the other", () => {
  it("a guessed shipping row is invisible to couldNotIdentify - which is why the chip exists", () => {
    // The regression this exists for: 51 of 82 low-confidence rows on the box landed on a shipping
    // category, 40 of them included for summary, and couldNotIdentify listed none of them.
    const guessed = { ...row(1, 2), category: "5", method: "llm-disagree" };
    expect(couldNotIdentify(guessed)).toBe(false);
    expect(categoryWasGuessed(guessed)).toBe(true);
  });

  it("a settled row is flagged by neither", () => {
    expect(couldNotIdentify({ ...row(1, 2), category: "13", method: "rules" })).toBe(false);
    expect(categoryWasGuessed({ ...row(1, 2), category: "13", method: "rules" })).toBe(false);
  });

  it("no row can carry both, because General belongs to couldNotIdentify alone", () => {
    for (const method of ["llm-disagree", "llm-only", "no-signal", "empty", "rules"]) {
      const general = { ...row(1, 2), category: "100", method, ruled_paperwork: false };
      expect(categoryWasGuessed(general)).toBe(false);
    }
  });
});

// #204. `_key` is not only a React key: `touchKey` builds the touched set out of it, and
// `applyServerRowChanges` reads that set to decide whether a reload may overwrite a field. The hook
// clears the set whenever it replaces the buffer wholesale, but keys that are unique for the
// lifetime of the page are the SECOND, independent reason a leftover entry cannot do damage - and
// that property was undocumented, which is what made the leak worth an issue rather than a shrug.
//
// So pin it here. Making keySeq per-document or per-call looks like a tidy way to get deterministic
// keys in tests; it would silently re-point a stale entry at a real row in the next document.
describe("client keys are unique for the lifetime of the module", () => {
  it("withKeys never re-mints a key it has already handed out", () => {
    const first = withKeys([row(1, 2), row(3, 4)]).map((r) => r._key);
    const second = withKeys([row(1, 2), row(3, 4)]).map((r) => r._key);
    expect(new Set([...first, ...second]).size).toBe(4);
  });

  it("newKey does not collide with withKeys, so a split cannot inherit a stale claim", () => {
    const before = withKeys([row(1, 2)])[0]._key;
    const inserted = newKey();
    const after = withKeys([row(3, 4)])[0]._key;
    expect(new Set([before, inserted, after]).size).toBe(3);
  });

  it("a key from an earlier batch cannot name a row in a later one", () => {
    // The failure mode stated as the set sees it: touchKey over two batches yields four distinct
    // entries, so document A's claim can never match document B's row.
    const a = withKeys([row(1, 2)])[0];
    const b = withKeys([row(1, 2)])[0];
    expect(touchKey(a, "category")).not.toBe(touchKey(b, "category"));
    expect(touchKey(a, "include")).not.toBe(touchKey(b, "include"));
  });
});

describe("clearFlagOnEdit", () => {
  // The flag arrives from segmentation on 77% of rows and only ever went UP: both `segment_rows`
  // and `review_rows` read 77.0%, before and after reviewer editing. Not a signal that decayed -
  // a counter with no decrement anyone was motivated to use (#214).
  const flagged = (over: Partial<Row> = {}): Row => ({ ...row(1, 3), flag: "x", ...over });

  it("clears the flag when the reviewer re-categorises the row", () => {
    expect(clearFlagOnEdit(flagged(), { category: "13" })).toEqual({
      category: "13",
      flag: "-",
    });
  });

  it.each([
    ["title", { title: "MRI CERVICAL SPINE" }],
    ["boundaries", { end: 9 }],
    ["date", { date: "03/11/2026" }],
    ["injury date", { injury_date: "01/02/2025" }],
  ])("clears the flag when the reviewer fixes the %s", (_label, patch) => {
    expect(clearFlagOnEdit(flagged(), patch).flag).toBe("-");
  });

  it("leaves the flag alone when the reviewer sets it deliberately", () => {
    // The one field that must never self-clear: the tick would immediately undo itself, and the
    // checkbox is the reviewer's explicit way of saying "come back to this".
    expect(clearFlagOnEdit(flagged(), { flag: "x" })).toEqual({ flag: "x" });
    expect(clearFlagOnEdit(row(1, 3), { flag: "x" })).toEqual({ flag: "x" });
  });

  it("leaves the flag alone when only the Summarize box changes", () => {
    // `include` is the work item, not an adjudication - whether a document is summarized is a
    // different question from whether its boundaries and category are right. Sweeping the column
    // would otherwise clear every flag on the record in one gesture.
    expect(clearFlagOnEdit(flagged(), { include: false })).toEqual({ include: false });
  });

  it("does not clear on a patch that changes nothing", () => {
    // A focus/blur or a re-render re-sends the value already there. Treating that as adjudication
    // would clear flags on rows the reviewer only tabbed through.
    expect(clearFlagOnEdit(flagged({ title: "Same" }), { title: "Same" })).toEqual({
      title: "Same",
    });
    expect(clearFlagOnEdit(flagged(), { start: 1 })).toEqual({ start: 1 });
  });

  it("is a no-op on a row that carries no flag", () => {
    expect(clearFlagOnEdit(row(1, 3), { category: "13" })).toEqual({ category: "13" });
  });

  it("compares loosely enough that a numeric page typed as text still counts", () => {
    // The page inputs hand back `Number(...)`, but a Row read from the API may hold either, and a
    // 3-vs-"3" mismatch would clear a flag on an edit that changed nothing.
    //
    // Note what an untouched patch looks like: the PATCH comes back, not the row, so there is no
    // `flag` key on it at all - which is the point. Asserting `.flag === "x"` here reads naturally
    // and is wrong, because a returned flag would mean the function had written one.
    expect(clearFlagOnEdit(flagged({ end: 3 }), { end: "3" } as unknown as Partial<Row>)).toEqual({
      end: "3",
    });
    expect(clearFlagOnEdit(flagged({ end: 3 }), { end: 4 } as Partial<Row>).flag).toBe("-");
  });
});

describe("moveSharedBoundary", () => {
  // Segmentation tiles rows by construction - `merge_window_rows` re-derives every end as
  // `next.start - 1` - and the editor lost that the moment a reviewer typed. A reviewer reported
  // the model landing "off by a page or two" and having to "manually fix everything" after it.
  const tiled = () => [row(1, 10), row(11, 20), row(21, 30)];

  it("carries the previous row's end when the boundary moves later", () => {
    const next = moveSharedBoundary(tiled(), 1, 12);
    expect(next[0].end).toBe(11);
    // Only the shared edge moves: the edited row is patched by the caller, not here.
    expect(next[1]).toEqual(tiled()[1]);
    expect(next[2]).toEqual(tiled()[2]);
  });

  it("carries it earlier too", () => {
    expect(moveSharedBoundary(tiled(), 1, 9)[0].end).toBe(8);
  });

  it("leaves a deliberate gap open", () => {
    // rowErrors permits gaps, and deleting a sub-document leaves one. Closing it silently would
    // be the same surprise this rule removes.
    const gapped = [row(1, 10), row(15, 20)];
    expect(moveSharedBoundary(gapped, 1, 16)).toEqual(gapped);
  });

  it("does nothing on the first row, which shares no boundary above it", () => {
    const rows = tiled();
    expect(moveSharedBoundary(rows, 0, 3)).toEqual(rows);
  });

  it("leaves an overlap alone rather than resolving it", () => {
    // Already invalid, and rowErrors is what says so. Silently tidying it would hide the error.
    const overlapping = [row(1, 12), row(11, 20)];
    expect(moveSharedBoundary(overlapping, 1, 13)).toEqual(overlapping);
  });

  it("leaves the previous row's review flag up", () => {
    // They adjudicated the BOUNDARY, not the document above it. Clearing that flag would drop a
    // row off the to-check list without anyone having looked at it.
    const rows = [{ ...row(1, 10), flag: "x" }, row(11, 20)];
    expect(moveSharedBoundary(rows, 1, 12)[0].flag).toBe("x");
  });

  it("preserves identity of every row it does not touch", () => {
    // The editor keys rows by `_key` for the touched set (#204); a wholesale rebuild would break
    // it. Only index i-1 is a new object.
    const rows = tiled();
    const next = moveSharedBoundary(rows, 2, 22);
    expect(next[0]).toBe(rows[0]);
    expect(next[1]).not.toBe(rows[1]);
    expect(next[2]).toBe(rows[2]);
  });
});

describe("mergedPieces (Split back)", () => {
  const piece = (start: number, end: number) => ({ ...row(start, end), include: true });
  const merged = (start: number, end: number, pieces: ReturnType<typeof piece>[]): Row => ({
    ...row(start, end),
    merged_pieces: pieces,
  });

  it("returns the pieces of a row whose pages still match them", () => {
    const pieces = [piece(1, 2), piece(3, 3)];
    expect(mergedPieces(merged(1, 3, pieces))).toBe(pieces);
  });

  it("returns null once a local edit changed the row's pages", () => {
    // merged with the row below, split, or a boundary moved: the pieces no longer describe it
    expect(mergedPieces(merged(1, 5, [piece(1, 2), piece(3, 3)]))).toBeNull();
    expect(mergedPieces(merged(1, 2, [piece(1, 2), piece(3, 3)]))).toBeNull();
    expect(mergedPieces(merged(2, 3, [piece(1, 2), piece(3, 3)]))).toBeNull();
  });

  it("returns null for a row with no pieces or a single one", () => {
    expect(mergedPieces(row(1, 3))).toBeNull();
    expect(mergedPieces(merged(1, 3, [piece(1, 3)]))).toBeNull();
  });

  it("names what was merged by the first piece's category", () => {
    const of = (category: string) => [{ ...piece(1, 2), category }, piece(3, 3)];
    expect(mergedWhat(of("13"))).toBe("pieces of one QME/AME report");
    expect(mergedWhat(of("12"))).toBe("pieces of one QME/AME report");
    expect(mergedWhat(of("1"))).toBe("pieces of one visit (same date)");
    expect(mergedWhat(of("5"))).toBe("pieces of one visit (same date)");
  });

  it("is never sent back on a save", () => {
    const [stripped] = stripKeys(withKeys([merged(1, 3, [piece(1, 2), piece(3, 3)])]));
    expect("merged_pieces" in stripped).toBe(false);
  });
});

describe("left_out_of_export", () => {
  it("is never sent back on a save", () => {
    // Server-computed from the Summaries tab's "In export" boxes; the row save does not store it.
    const [stripped] = stripKeys(withKeys([{ ...row(1, 3), left_out_of_export: true }]));
    expect("left_out_of_export" in stripped).toBe(false);
    expect(stripped.start).toBe(1);
  });
});

describe("categoryToCheck", () => {
  const checked = (category: string): Row => ({
    ...row(1, 2),
    category,
    category_check: { reason: "visit_title", category: "1" },
  });

  it("gives the server's reason while the row is in the category it was worked out for", () => {
    expect(categoryToCheck(checked("1"))).toBe("visit_title");
  });

  it("drops it once the row is re-filed, before any save", () => {
    expect(categoryToCheck(checked("5"))).toBeNull();
  });

  it("compares categories as strings", () => {
    expect(categoryToCheck({ ...checked("1"), category: 1 as unknown as string })).toBe("visit_title");
  });

  it("is null on a row with nothing to check", () => {
    expect(categoryToCheck(row(1, 2))).toBeNull();
  });

  it("is never sent back on a save", () => {
    const [stripped] = stripKeys(withKeys([checked("1")]));
    expect("category_check" in stripped).toBe(false);
  });
});

describe("needsALook", () => {
  const rows: Row[] = [
    { ...row(1, 2), suggest_merge: true }, // the first row: nothing above to merge with
    row(3, 4),
    { ...row(5, 6), suggest_merge: true },
    { ...row(7, 8), category: "3", category_check: { reason: "no_findings", category: "3" } },
    { ...row(9, 9), category: "5", category_check: { reason: "model_category", category: "13" } },
  ];

  it("lists a boundary that may continue the document above", () => {
    expect(needsALook(rows, 2)).toBe(true);
  });

  it("lists a category to check", () => {
    expect(needsALook(rows, 3)).toBe(true);
  });

  it("leaves out the first row's suggestion, a settled row, a re-filed row and no row", () => {
    expect(needsALook(rows, 0)).toBe(false);
    expect(needsALook(rows, 1)).toBe(false);
    expect(needsALook(rows, 4)).toBe(false);
    expect(needsALook(rows, 9)).toBe(false);
  });
});
