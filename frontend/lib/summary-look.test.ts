import { describe, expect, it } from "vitest";

import { needingALook, summaryLookReasons } from "@/lib/summary-look";
import type { SummaryItem } from "@/lib/types";

type Over = Partial<Pick<SummaryItem, "idx" | "manualCheck" | "pageChecks">>;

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

  it("is empty with nothing to say, or with pages not checked (an older server)", () => {
    expect(summaryLookReasons(item({}))).toEqual([]);
    expect(summaryLookReasons(item({ pageChecks: [] }))).toEqual([]);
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
