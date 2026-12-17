import { describe, expect, it } from "vitest";

import { needingALook, summaryLookReasons } from "@/lib/summary-look";
import type { SummaryItem } from "@/lib/types";

type Over = Partial<Pick<SummaryItem, "idx" | "manualCheck" | "manualCheckReason" | "pageChecks">>;

const item = (over: Over): SummaryItem => ({
  idx: 0,
  summaryTitle: "Report",
  summaryDate: "01/02/2026",
  summaryText: "Body.",
  manualCheck: false,
  excluded: false,
  edited: false,
  verified: true,
  verifyChanged: false,
  verifyIssues: [],
  row: { start: 1, end: 1, category: "1" },
  rowCategoryLive: "1",
  ...over,
});

describe("summaryLookReasons", () => {
  it("names the manual check first, then what the pages say", () => {
    expect(
      summaryLookReasons(item({ manualCheck: true, pageChecks: ["pages_missing", "hard_to_read"] })),
    ).toEqual(["manual_check", "pages_missing", "hard_to_read"]);
  });

  it("names exactly why the manual check is set, when the server says", () => {
    // A reviewer, 2026-12-11: "sometimes it is flagged but reviewers are not aware of the reason".
    for (const reason of ["evaluator_report", "work_status", "identification", "cut_short"]) {
      expect(summaryLookReasons(item({ manualCheck: true, manualCheckReason: reason }))).toEqual([
        reason,
      ]);
    }
    expect(
      summaryLookReasons(
        item({ manualCheck: true, manualCheckReason: "work_status", pageChecks: ["hard_to_read"] }),
      ),
    ).toEqual(["work_status", "hard_to_read"]);
  });

  it("falls back to the general line for a reason it does not know, or none (an older server)", () => {
    expect(summaryLookReasons(item({ manualCheck: true }))).toEqual(["manual_check"]);
    expect(summaryLookReasons(item({ manualCheck: true, manualCheckReason: null }))).toEqual([
      "manual_check",
    ]);
    expect(
      summaryLookReasons(item({ manualCheck: true, manualCheckReason: "something_new" })),
    ).toEqual(["manual_check"]);
  });

  it("is empty with nothing to say, or with pages not checked (an older server)", () => {
    expect(summaryLookReasons(item({}))).toEqual([]);
    expect(summaryLookReasons(item({ pageChecks: [] }))).toEqual([]);
  });

  it("names a note whose author's other notes are mostly marked", () => {
    // The senior reviewer's error log, 2026-12-17: unmarked hand-written chart notes beside their
    // author's marked ones.
    expect(summaryLookReasons(item({ pageChecks: ["like_flagged"] }))).toEqual(["like_flagged"]);
    expect(
      summaryLookReasons(item({ manualCheck: true, pageChecks: ["hard_to_read", "like_flagged"] })),
    ).toEqual(["manual_check", "hard_to_read", "like_flagged"]);
  });

  it("leaves out a page reason it has no words for", () => {
    expect(summaryLookReasons(item({ pageChecks: ["something_new", "hard_to_read"] }))).toEqual([
      "hard_to_read",
    ]);
  });
});

describe("needingALook", () => {
  it("keeps the summaries with a reason, in order", () => {
    const items = [
      item({ idx: 0 }),
      item({ idx: 1, pageChecks: ["hard_to_read"] }),
      item({ idx: 2, manualCheck: true }),
    ];
    expect(needingALook(items).map((i) => i.idx)).toEqual([1, 2]);
  });
});
