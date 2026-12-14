import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

// Mutable holder so the mock factory (hoisted) can read a value the test sets before render.
const summariesState: { data: unknown; error: unknown; isLoading: boolean } = {
  data: undefined,
  error: null,
  isLoading: false,
};
const saveMock = vi.fn().mockResolvedValue({});
// Hoisted for the same reason as saveMock: a fresh vi.fn() per call cannot be asserted on, so the
// re-draft path could be exercised but never checked - including the confirm guard that stands
// between a re-draft and the reviewer's own edits.
const redraftMock = vi.fn().mockResolvedValue({});
vi.mock("@/hooks/use-summaries", () => ({
  useSummaries: () => summariesState,
  useSaveSummary: () => ({ mutateAsync: saveMock }),
  useResummarize: () => ({ mutateAsync: redraftMock }),
  usePendingRedrafts: () => new Set<number>(),
  MAX_PARALLEL_REDRAFTS: 3,
}));
const jumpTo = vi.fn();
// jsdom cannot run the pdf.js iframe; stub the viewer and record the page it is asked to show.
vi.mock("@/components/review/pdf-viewer", async () => {
  const { forwardRef, useImperativeHandle } = await import("react");
  return {
    PdfViewer: forwardRef(function PdfViewerStub(_props: unknown, ref: unknown) {
      useImperativeHandle(ref as never, () => ({ jumpTo }), []);
      return <div data-testid="pdf-viewer" />;
    }),
  };
});

import { fireEvent, waitFor, within } from "@testing-library/react";
import { ApiError } from "@/lib/api";
import { SummariesView } from "@/components/review/summaries-view";
import { SUMMARY_LOOK_TEXT } from "@/lib/summary-look";
import type { SummaryItem } from "@/lib/types";

describe("SummariesView error handling", () => {
  it("shows a humanized message when the summaries fail to load", () => {
    summariesState.error = new ApiError("network", 0);
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/couldn't reach the server/i)).toBeInTheDocument();
  });
});

describe("SummariesView verify flag", () => {
  it("shows the AI-fixed flag when the verify pass corrected a summary", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [
      {
        idx: 0,
        summaryTitle: "Progress Note (Pages 1-1)",
        summaryDate: "01/02/2026",
        summaryText: "Body.",
        manualCheck: false,
        excluded: false,
        edited: false,
        verified: true,
        verifyChanged: true,
        verifyIssues: [{ type: "unsupported", detail: "x" }],
        row: { start: 1, end: 1, category: "1" },
      },
    ];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/AI-fixed/i)).toBeInTheDocument();
  });

  // The reviewers (2026-10-28): "Maybe make it a different color from the other flags so it is more
  // noticeable". Every other flag chip is amber (ev-chip-review); the manual check's is not. Since
  // 2026-12-09 it is the generic "Needs a look" chip, whose hover says why.
  it("draws the Needs a look chip in its own colour, apart from the other flags", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [
      {
        idx: 0,
        summaryTitle: "[ManualCheck] Progress Note (Pages 1-1)",
        summaryDate: "01/02/2026",
        summaryText: "Body.",
        manualCheck: true,
        excluded: false,
        edited: false,
        verified: true,
        verifyChanged: true,
        verifyIssues: [],
        row: { start: 1, end: 1, category: "1" },
      },
    ];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    const look = screen.getByText("Needs a look");
    expect(look).toHaveClass("ev-chip", "ev-chip-manual");
    expect(look).not.toHaveClass("ev-chip-review");
    expect(look).toHaveAttribute("title", SUMMARY_LOOK_TEXT.manual_check);
    expect(screen.queryByText("Manual check")).toBeNull();
    expect(screen.getByText("AI-fixed")).toHaveClass("ev-chip-review");
  });

  const lookCard = (
    idx: number,
    over: Partial<Pick<SummaryItem, "manualCheck" | "manualCheckReason" | "pageChecks">>,
  ): SummaryItem => ({
    idx,
    summaryTitle: `Report ${idx} (Pages ${idx + 1}-${idx + 1})`,
    summaryDate: "01/02/2026",
    summaryText: `Body ${idx}.`,
    manualCheck: false,
    excluded: false,
    edited: false,
    verified: true,
    verifyChanged: false,
    verifyIssues: [],
    row: { start: idx + 1, end: idx + 1, category: "1" },
    rowCategoryLive: "1",
    ...over,
  });

  it("names every reason a summary needs a look, one per line", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [
      lookCard(0, { manualCheck: true, pageChecks: ["hard_to_read", "pages_missing"] }),
    ];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText("Needs a look")).toHaveAttribute(
      "title",
      [
        SUMMARY_LOOK_TEXT.manual_check,
        SUMMARY_LOOK_TEXT.hard_to_read,
        SUMMARY_LOOK_TEXT.pages_missing,
      ].join("\n"),
    );
  });

  it("says exactly why the manual check is set when the server names it", () => {
    // A reviewer, 2026-12-11: "sometimes it is flagged but reviewers are not aware of the reason".
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [
      lookCard(0, { manualCheck: true, manualCheckReason: "work_status" }),
      lookCard(1, { manualCheck: true, manualCheckReason: "identification" }),
    ];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    const chips = screen.getAllByText("Needs a look");
    expect(chips[0].getAttribute("title")).toBe(
      "A work-status report: these are always marked for a second look.",
    );
    expect(chips[1].getAttribute("title")).toBe(
      "Marked when the record was identified: the AI saw handwriting or a check-box form on these pages.",
    );
  });

  it("flags a summary whose pages alone need a look, and not one with nothing to say", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [lookCard(0, { pageChecks: ["pages_missing"] }), lookCard(1, {})];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getAllByText("Needs a look")).toHaveLength(1);
  });

  it("shows only the summaries that need a look once the filter is pressed", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [
      lookCard(0, {}),
      lookCard(1, { manualCheck: true }),
      lookCard(2, { pageChecks: ["hard_to_read"] }),
    ];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    const filter = screen.getByRole("button", { name: "Needs a look (2)" });
    expect(screen.getByText("Body 0.")).toBeInTheDocument();
    fireEvent.click(filter);
    expect(filter).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByText("Body 0.")).toBeNull();
    expect(screen.getByText("Body 1.")).toBeInTheDocument();
    expect(screen.getByText("Body 2.")).toBeInTheDocument();
    expect(screen.getByText(/2 matching/)).toBeInTheDocument();
    fireEvent.click(filter);
    expect(screen.getByText("Body 0.")).toBeInTheDocument();
  });

  it("offers no filter when nothing needs a look", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [lookCard(0, {}), lookCard(1, { pageChecks: [] })];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.queryByRole("button", { name: /Needs a look/ })).toBeNull();
  });

  // 2026-11-12: an entry the patient's earlier record already covered is highlighted in yellow in
  // the Word and PDF downloads; the card says so, in the same yellow, naming the earlier upload.
  const seenCard = (reviewedBefore?: string | null) => ({
    idx: 0,
    summaryTitle: "Progress Note (Pages 1-1)",
    summaryDate: "01/02/2026",
    summaryText: "Body.",
    manualCheck: false,
    excluded: false,
    edited: false,
    verified: true,
    verifyChanged: false,
    verifyIssues: [],
    row: { start: 1, end: 1, category: "1" },
    ...(reviewedBefore === undefined ? {} : { reviewedBefore }),
  });

  it("marks an entry an earlier review of the patient already covered", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [seenCard("2026-10-01T16:00:00+00:00")];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    const chip = screen.getByText("Reviewed before");
    expect(chip).toHaveClass("ev-chip", "ev-chip-seen");
    expect(chip).toHaveAttribute("title", expect.stringMatching(/uploaded 10\/01\/2026/));
  });

  it.each([null, undefined])("says nothing when the entry is new (%s)", (value) => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [seenCard(value)];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.queryByText("Reviewed before")).toBeNull();
  });
});

describe("SummariesView category", () => {
  const CATS = [
    { id: "1", name: "Treating progress and follow-up reports (PR-2)" },
    { id: "3", name: "Diagnostic studies" },
  ];
  /** One summary generated under category `generated`, whose row now says `live`. */
  const card = (generated: string, live: string | null | undefined) => [
    {
      idx: 0,
      summaryTitle: "Progress Note (Pages 1-2)",
      summaryDate: "01/02/2026",
      summaryText: "Body.",
      manualCheck: false,
      excluded: false,
      edited: false,
      verified: false,
      verifyChanged: false,
      verifyIssues: [],
      row: { start: 1, end: 2, category: generated },
      ...(live === undefined ? {} : { rowCategoryLive: live }),
    },
  ];

  const renderCard = () =>
    render(
      <SummariesView documentId="d1" categories={CATS} header={null} onGotoSummarizeStep={vi.fn()} />,
    );

  it("saves a new category without touching the summary text", async () => {
    saveMock.mockClear();
    summariesState.error = null;
    summariesState.data = card("1", "1");
    renderCard();

    fireEvent.change(screen.getByRole("combobox", { name: /document category/i }), {
      target: { value: "3" },
    });

    await waitFor(() => expect(saveMock).toHaveBeenCalledWith({ idx: 0, body: { category: "3" } }));
    // The body is deliberately NOT re-written here - only a re-draft rewrites the text.
    expect(screen.getByText("Body.")).toBeInTheDocument();
  });

  it("flags a summary whose row was re-classified after it was written", () => {
    summariesState.error = null;
    summariesState.data = card("1", "3");
    renderCard();
    expect(screen.getByText(/Category changed - re-draft to apply/i)).toBeInTheDocument();
  });

  it("stays quiet while the row still carries the generating category", () => {
    summariesState.error = null;
    summariesState.data = card("1", "1");
    renderCard();
    expect(screen.queryByText(/Category changed/i)).not.toBeInTheDocument();
  });

  it("stays quiet when no row covers the summary's pages any more", () => {
    // null = the boundaries were re-segmented. There is no live category to disagree with, so
    // claiming a mismatch would send the reviewer to re-draft for no reason.
    summariesState.error = null;
    summariesState.data = card("1", null);
    renderCard();
    expect(screen.queryByText(/Category changed/i)).not.toBeInTheDocument();
  });

  it("stays quiet when the field is missing entirely", () => {
    // An older backend serves no rowCategoryLive at all. `undefined !== null` is TRUE, so a plain
    // null check reported EVERY card as stale mid-deploy; the value is coalesced instead.
    summariesState.error = null;
    summariesState.data = card("1", undefined);
    renderCard();
    expect(screen.queryByText(/Category changed/i)).not.toBeInTheDocument();
  });

  it("flags a summary whose sub-document no longer exists", () => {
    // The reviewer merged or re-spanned the row AFTER this text was written, so it describes pages
    // nothing claims - and it still exports, because the export filters on `excluded` alone.
    summariesState.error = null;
    summariesState.data = [{ ...card("1", null)[0], rowMissing: true }];
    renderCard();
    expect(screen.getByText(/Pages changed - re-summarize/i)).toBeInTheDocument();
  });

  it("stays quiet for a summary whose sub-document is still there", () => {
    summariesState.error = null;
    summariesState.data = [{ ...card("1", "1")[0], rowMissing: false }];
    renderCard();
    expect(screen.queryByText(/Pages changed/i)).not.toBeInTheDocument();
  });

  it("stays quiet when the backend sends no rowMissing at all", () => {
    // The same rolling-deploy trap the rowCategoryLive coalescing exists for: an older backend
    // omits the field, and a badge on every card would be worse than no badge.
    summariesState.error = null;
    summariesState.data = card("1", null);
    renderCard();
    expect(screen.queryByText(/Pages changed/i)).not.toBeInTheDocument();
  });

  it("flags a summary written under a category the cascade guessed", () => {
    // Adam, 2026-08-31: "an extra tag to show that it wasn't confident would be useful". This tab
    // is where it matters most - reading a summary against its source pages happens from here, and
    // that is how the EMG report written up with the evaluation checklist was caught.
    summariesState.error = null;
    summariesState.data = [{ ...card("13", "13")[0], rowMethodLive: "llm-disagree" }];
    renderCard();
    expect(screen.getByText(/Category guessed/i)).toBeInTheDocument();
  });

  it("stays quiet when a rule decided the row's category", () => {
    summariesState.error = null;
    summariesState.data = [{ ...card("1", "1")[0], rowMethodLive: "rules" }];
    renderCard();
    expect(screen.queryByText(/Category guessed/i)).not.toBeInTheDocument();
  });

  it("stays quiet when both classifiers agreed", () => {
    summariesState.error = null;
    summariesState.data = [{ ...card("1", "1")[0], rowMethodLive: "llm+embedding" }];
    renderCard();
    expect(screen.queryByText(/Category guessed/i)).not.toBeInTheDocument();
  });

  it("stays quiet when the backend sends no rowMethodLive", () => {
    // Same rolling-deploy trap as rowMissing: an older backend omits the field, and a tag on every
    // card would be worse than no tag.
    summariesState.error = null;
    summariesState.data = card("1", "1");
    renderCard();
    expect(screen.queryByText(/Category guessed/i)).not.toBeInTheDocument();
  });

  it("reads the LIVE category, so a re-classify out of General is respected", () => {
    // categoryWasGuessed leaves General to couldNotIdentify. The summary was generated at 100 and
    // the row now says 5, so the tag has to key on the live value or it stays silent on exactly the
    // row a reviewer just moved into the deliverable.
    summariesState.error = null;
    summariesState.data = [{ ...card("100", "5")[0], rowMethodLive: "llm-disagree" }];
    renderCard();
    expect(screen.getByText(/Category guessed/i)).toBeInTheDocument();
  });

  it("shows the live category in the select, not the generating snapshot", () => {
    summariesState.error = null;
    summariesState.data = card("1", "3");
    renderCard();
    expect(screen.getByRole("combobox", { name: /document category/i })).toHaveValue("3");
  });

  it("reports a refused category change instead of silently keeping it", async () => {
    // The server returns 409 while any job runs, because a segment job would overwrite the row.
    saveMock.mockClear();
    saveMock.mockRejectedValueOnce(new ApiError("a job is running for this document", 409));
    summariesState.error = null;
    summariesState.data = card("1", "1");
    renderCard();

    fireEvent.change(screen.getByRole("combobox", { name: /document category/i }), {
      target: { value: "3" },
    });

    await waitFor(() =>
      expect(screen.getByText(/Category not saved/i)).toBeInTheDocument(),
    );
    saveMock.mockResolvedValue({});
  });

  it("re-pulls the editor's rows so a later edit cannot revert the category", async () => {
    // Review & correct renders from an in-memory buffer and autosaves the WHOLE row set. Leaving it
    // stale after a category write means the reviewer's next edit there sends the old category back
    // and silently undoes this change - found live, not by a mock.
    saveMock.mockClear();
    const onRowsChanged = vi.fn();
    summariesState.error = null;
    summariesState.data = card("1", "1");
    render(
      <SummariesView
        documentId="d1"
        categories={CATS}
        header={null}
        onGotoSummarizeStep={vi.fn()}
        onRowsChanged={onRowsChanged}
      />,
    );

    fireEvent.change(screen.getByRole("combobox", { name: /document category/i }), {
      target: { value: "3" },
    });

    await waitFor(() => expect(onRowsChanged).toHaveBeenCalledTimes(1));
  });

  it("does not re-pull the rows when the category save failed", async () => {
    saveMock.mockClear();
    saveMock.mockRejectedValueOnce(new ApiError("a job is running", 409));
    const onRowsChanged = vi.fn();
    summariesState.error = null;
    summariesState.data = card("1", "1");
    render(
      <SummariesView
        documentId="d1"
        categories={CATS}
        header={null}
        onGotoSummarizeStep={vi.fn()}
        onRowsChanged={onRowsChanged}
      />,
    );

    fireEvent.change(screen.getByRole("combobox", { name: /document category/i }), {
      target: { value: "3" },
    });

    await waitFor(() => expect(screen.getByText(/Category not saved/i)).toBeInTheDocument());
    expect(onRowsChanged).not.toHaveBeenCalled(); // nothing changed server-side, nothing to re-pull
    saveMock.mockResolvedValue({});
  });

  it("clears the badge once the re-draft catches the snapshot up", async () => {
    // The transition a reviewer actually performs, which no other test covered: badge visible, then
    // re-draft, then gone. resummarize re-snapshots row_category from the live row, so its response has
    // the two fields equal - this asserts the component reads that as "no longer stale" rather than
    // needing a full refetch. Proven at the API level in
    // test_redraft_after_a_category_change_uses_the_new_categorys_prompt; this is the render half.
    summariesState.error = null;
    summariesState.data = card("1", "3"); // generated as 1, row now says 3
    const { rerender } = render(
      <SummariesView documentId="d1" categories={CATS} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/Category changed - re-draft to apply/i)).toBeInTheDocument();

    // What the server returns after the re-draft: the snapshot now equals the row.
    summariesState.data = card("3", "3");
    rerender(
      <SummariesView documentId="d1" categories={CATS} header={null} onGotoSummarizeStep={vi.fn()} />,
    );

    expect(screen.queryByText(/Category changed/i)).not.toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: /document category/i })).toHaveValue("3");
  });

  it("does not jump the viewer when the category select is used", () => {
    jumpTo.mockClear();
    saveMock.mockClear();
    summariesState.error = null;
    summariesState.data = card("1", "1");
    renderCard();

    fireEvent.click(screen.getByRole("combobox", { name: /document category/i }));
    expect(jumpTo).not.toHaveBeenCalled();
  });
});

describe("SummariesView date of injury", () => {
  const withText = (summaryText: string) => [
    {
      idx: 0,
      summaryTitle: "Progress Note (Pages 1-2)",
      summaryDate: "01/02/2026",
      summaryText,
      manualCheck: false,
      excluded: false,
      edited: false,
      verified: false,
      verifyChanged: false,
      verifyIssues: [],
      row: { start: 1, end: 2, category: "1" },
    },
  ];

  it("shows every injury date a legacy stored summary stated, and none of the prefix in the body", () => {
    // 709 summaries predate the house grammar; their comma-terminated prefix must still parse.
    summariesState.error = null;
    summariesState.data = withText("**DOI**:05/08/2022, 06/01/2023, Lumbar strain noted.");
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/DOI 05\/08\/2022, 06\/01\/2023/)).toBeInTheDocument();
    expect(screen.getByText("Lumbar strain noted.")).toBeInTheDocument();
    expect(screen.queryByText(/\*\*DOI\*\*/)).not.toBeInTheDocument();
  });

  it("shows every injury date in the house grammar", () => {
    summariesState.error = null;
    summariesState.data = withText("**DOI**: 05/08/22 & 06/01/23. Lumbar strain noted.");
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/DOI 05\/08\/22 & 06\/01\/23/)).toBeInTheDocument();
    expect(screen.getByText("Lumbar strain noted.")).toBeInTheDocument();
    expect(screen.queryByText(/\*\*DOI\*\*/)).not.toBeInTheDocument();
  });

  it("keeps a cumulative-trauma period as one value", () => {
    summariesState.error = null;
    summariesState.data = withText("**DOI**: CT 01/02/20-03/04/21. Lumbar strain noted.");
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/DOI CT 01\/02\/20-03\/04\/21/)).toBeInTheDocument();
    expect(screen.getByText("Lumbar strain noted.")).toBeInTheDocument();
  });

  it("shows both dates of a comma-joined value, and leaves neither in the body", () => {
    // DEMONSTRATES the bug. The multi-DOI shape both injury_date columns document is
    // "MM/DD/YYYY, MM/DD/YYYY", and the review page's injury-date cell is free text stored
    // verbatim - but items could only be joined by "&", so this failed the house pattern and fell
    // through to the legacy one, which requires a trailing comma and backtracks to the FIRST.
    // The chip showed 05/08/2022 alone and "06/01/2023." became the opening words of the body.
    summariesState.error = null;
    summariesState.data = withText("**DOI**: 05/08/2022, 06/01/2023. Lumbar strain noted.");
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/DOI 05\/08\/2022, 06\/01\/2023/)).toBeInTheDocument();
    expect(screen.getByText("Lumbar strain noted.")).toBeInTheDocument();
    expect(screen.queryByText(/06\/01\/2023\. Lumbar/)).not.toBeInTheDocument();
  });

  it("reads a cumulative-trauma period written with a colon", () => {
    // "CT:" matched neither pattern - the house one could not consume the colon, the legacy one
    // needs a digit straight after "**DOI**:" - so the whole prefix stayed in the body.
    summariesState.error = null;
    summariesState.data = withText("**DOI**: CT: 01/02/20-03/04/21. Lumbar strain noted.");
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByText(/DOI CT: 01\/02\/20-03\/04\/21/)).toBeInTheDocument();
    expect(screen.getByText("Lumbar strain noted.")).toBeInTheDocument();
    expect(screen.queryByText(/\*\*DOI\*\*/)).not.toBeInTheDocument();
  });

  it("shows no date when the summary states none", () => {
    summariesState.error = null;
    summariesState.data = withText("Lumbar strain noted.");
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.queryByText(/DOI /)).not.toBeInTheDocument();
  });
});

describe("SummariesView source pages", () => {
  const summary = (over: Record<string, unknown> = {}) => ({
    idx: 0,
    summaryTitle: "Progress Note (Pages 12-14)",
    summaryDate: "01/02/2026",
    summaryText: "Body.",
    manualCheck: false,
    excluded: false,
    edited: false,
    verified: false,
    verifyChanged: false,
    verifyIssues: [],
    row: { start: 12, end: 14, category: "1" },
    ...over,
  });

  it("jumps the viewer to the summary's first source page when its card is clicked", () => {
    jumpTo.mockClear();
    summariesState.error = null;
    summariesState.data = [summary()];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByTestId("pdf-viewer")).toBeInTheDocument();

    // Both the title and the meta line are buttons, so either one (mouse or keyboard) jumps.
    fireEvent.click(screen.getByRole("button", { name: /Progress Note/ }));
    expect(jumpTo).toHaveBeenLastCalledWith(12);

    jumpTo.mockClear();
    fireEvent.click(screen.getByText(/pages 12/));
    expect(jumpTo).toHaveBeenLastCalledWith(12);
  });

  it("does not jump when a card action is used", () => {
    jumpTo.mockClear();
    saveMock.mockClear();
    summariesState.error = null;
    summariesState.data = [summary()];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    expect(jumpTo).not.toHaveBeenCalled();

    // The card is in edit mode now: typing in it must not move the viewer either.
    fireEvent.click(screen.getByRole("textbox", { name: /Summary text/i }));
    expect(jumpTo).not.toHaveBeenCalled();
  });
});

describe("SummariesView empty state", () => {
  it("points at the step that owns Summarize, not the tab that lacks it", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [];
    const onGotoSummarizeStep = vi.fn();
    render(
      <SummariesView
        documentId="d1"
        categories={[]}
        header={null}
        onGotoSummarizeStep={onGotoSummarizeStep}
      />,
    );
    expect(screen.getByText(/summarization from the Duplicates step/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Go to Duplicates/i }));
    expect(onGotoSummarizeStep).toHaveBeenCalled();
  });

  // The senior reviewer, 2026-12-11: a record with nothing pertinent still needs its MRR "so we
  // have evidence that we received the records".
  it("offers the export when nothing in the record is ticked for summary", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [];
    render(
      <SummariesView
        documentId="d1"
        categories={[]}
        header={null}
        onGotoSummarizeStep={vi.fn()}
        nothingToReview
      />,
    );
    expect(screen.getByText("Nothing is ticked for summary")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Go to Duplicates/i })).toBeNull();
    const exports = screen.getAllByRole("button", { name: /^Export$/ });
    expect(exports).toHaveLength(2); // the header's and the empty state's
    for (const button of exports) expect(button).toBeEnabled();

    fireEvent.click(exports[1]);

    expect(screen.getByRole("button", { name: "Export to Word" })).toBeInTheDocument();
    expect(
      screen.getByText(/contain no pertinent medical records and lists them/i),
    ).toBeInTheDocument();
  });

  it("keeps Export off while summaries are still to come", () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
    expect(screen.getByRole("button", { name: /^Export$/ })).toBeDisabled();
  });
});

/** The audit that did not run. `verifyChanged` is false for a clean audit AND for a failed one, so
 *  until now a summary nothing checked rendered exactly like one that passed - on 36 delivered
 *  rows, measured on the box 2026-09-10. `verifyFailed` is derived server-side from two columns,
 *  `verified` alone cannot separate "failed" from "never asked for". */
describe("SummariesView unaudited flag", () => {
  const card = (over: Record<string, unknown>) => [
    {
      idx: 0,
      summaryTitle: "Deposition of the Applicant (Pages 4-40)",
      summaryDate: "01/02/2026",
      summaryText: "Body.",
      manualCheck: false,
      excluded: false,
      edited: false,
      verified: false,
      verifyChanged: false,
      verifyIssues: [],
      row: { start: 4, end: 40, category: "9" },
      ...over,
    },
  ];

  const renderWith = (over: Record<string, unknown>) => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = card(over);
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
  };

  it("says so when the audit was requested and did not complete", () => {
    renderWith({ verifyFailed: true });
    expect(screen.getByText(/Not checked/i)).toBeInTheDocument();
  });

  it("stays silent when the audit completed", () => {
    // A GUARD. The whole point of the chip is that it means something, and it would mean nothing on
    // a card where the check actually ran - which is 96.9% of them.
    renderWith({ verified: true, verifyFailed: false });
    expect(screen.queryByText(/Not checked/i)).not.toBeInTheDocument();
  });

  it("stays silent when the backend does not send the field at all", () => {
    // A GUARD, for the rolling deploy: a new frontend against an older backend gets `undefined`,
    // and that must read as "nothing to say" rather than flagging every summary in the record.
    // This is the same trap `rowMissing` and `rowCategoryLive` are optional for.
    renderWith({});
    expect(screen.queryByText(/Not checked/i)).not.toBeInTheDocument();
  });
});

const one = (over: Record<string, unknown> = {}) => [
  {
    idx: 0,
    summaryTitle: "Progress Note (Pages 1-2)",
    summaryDate: "01/02/2026",
    summaryText: "Body.",
    manualCheck: false,
    excluded: false,
    edited: false,
    verified: false,
    verifyChanged: false,
    verifyIssues: [],
    row: { start: 1, end: 2, category: "1" },
    ...over,
  },
];

/** The edit card's own Save / Cancel, scoped to the card so a button elsewhere on the page (the
 *  report HeaderBar carried a Save button until it began saving itself) can never satisfy it. */
const editActions = () => within(document.querySelector(".edit-actions") as HTMLElement);

function renderOne(over: Record<string, unknown> = {}) {
  summariesState.error = null;
  summariesState.isLoading = false;
  summariesState.data = one(over);
  render(
    <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
  );
}

describe("SummariesView inline edit", () => {
  it("saves the title, date and text the reviewer typed", async () => {
    saveMock.mockClear();
    renderOne();

    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    fireEvent.change(screen.getByLabelText("Summary title"), { target: { value: "Knee MRI" } });
    fireEvent.change(screen.getByLabelText("Summary date"), { target: { value: "03/04/2026" } });
    fireEvent.change(screen.getByLabelText("Summary text"), { target: { value: "Revised body." } });
    fireEvent.click(editActions().getByRole("button", { name: /^Save$/ }));

    // All three fields in one request, each under its own key: a buffer wired to the wrong field
    // saves happily and the reviewer finds out in the delivered document.
    await waitFor(() =>
      expect(saveMock).toHaveBeenCalledWith({
        idx: 0,
        body: {
          summaryTitle: "Knee MRI",
          summaryDate: "03/04/2026",
          summaryText: "Revised body.",
        },
      }),
    );
  });

  it("names the server's reason when a save is refused, rather than reporting success", async () => {
    saveMock.mockClear();
    saveMock.mockRejectedValueOnce(new ApiError("that summary no longer exists", 404));
    renderOne();

    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    fireEvent.click(editActions().getByRole("button", { name: /^Save$/ }));

    await waitFor(() => expect(screen.getByText(/Not saved/i)).toBeInTheDocument());
    expect(screen.queryByText(/^Saved$/)).not.toBeInTheDocument();
    saveMock.mockResolvedValue({});
  });

  it("leaves the card as it was when an edit is cancelled", () => {
    saveMock.mockClear();
    renderOne();

    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));
    fireEvent.change(screen.getByLabelText("Summary title"), { target: { value: "Discarded" } });
    fireEvent.click(screen.getByRole("button", { name: /^Cancel$/ }));

    expect(screen.queryByLabelText("Summary title")).toBeNull(); // the editor closed
    expect(screen.getByText("Body.")).toBeInTheDocument(); // ...and the original text is back
    expect(saveMock).not.toHaveBeenCalled();
  });
});

describe("SummariesView export toggle", () => {
  it("excludes a summary from the deliverable when In export is unticked", async () => {
    saveMock.mockClear();
    renderOne();

    fireEvent.click(screen.getByLabelText(/In export/i));

    // The checkbox reads "in export" and the field stores "excluded", so the value is inverted on
    // the way out. Sending it straight through would exclude exactly the summaries kept.
    await waitFor(() =>
      expect(saveMock).toHaveBeenCalledWith({ idx: 0, body: { excluded: true } }),
    );
  });

  it("reports a refused exclude toggle rather than dropping it silently", async () => {
    saveMock.mockClear();
    saveMock.mockRejectedValueOnce(new ApiError("a job is running for this document", 409));
    renderOne();

    fireEvent.click(screen.getByLabelText(/In export/i));

    await waitFor(() => expect(screen.getByText(/Not saved/i)).toBeInTheDocument());
    saveMock.mockResolvedValue({});
  });
});

describe("SummariesView re-draft", () => {
  it("re-drafts the summary that was asked for", async () => {
    redraftMock.mockClear();
    renderOne();

    fireEvent.click(screen.getByRole("button", { name: /^Re-draft$/ }));

    await waitFor(() => expect(redraftMock).toHaveBeenCalledWith(0));
  });

  it("warns before discarding the reviewer's own edits, and obeys the answer", async () => {
    // Re-drafting replaces the text with fresh AI output. On a summary the reviewer has edited that
    // destroys their work, so the guard is the only thing between them and silent loss - and jsdom's
    // window.confirm returns undefined, which reads as "declined", so an unstubbed test would pass
    // while proving the opposite.
    redraftMock.mockClear();
    const confirmSpy = vi.spyOn(window, "confirm").mockReturnValue(false);
    renderOne({ edited: true });

    // `finally`, because an assertion failing between here and the restore would leak a confirm
    // stubbed to TRUE into every later test in this file - turning one red test into several that
    // pass for the wrong reason, which is far harder to read than a single failure.
    try {
      fireEvent.click(screen.getByRole("button", { name: /^Re-draft$/ }));
      expect(confirmSpy).toHaveBeenCalled();
      expect(redraftMock).not.toHaveBeenCalled(); // declined: nothing is discarded

      confirmSpy.mockReturnValue(true);
      fireEvent.click(screen.getByRole("button", { name: /^Re-draft$/ }));
      await waitFor(() => expect(redraftMock).toHaveBeenCalledWith(0));
    } finally {
      confirmSpy.mockRestore();
    }
  });
});

describe("SummariesView export dialog and paging", () => {
  it("opens the export dialog from the Export button", () => {
    renderOne();
    expect(screen.queryByRole("button", { name: "Export to Word" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /^Export$/ }));

    expect(screen.getByRole("button", { name: "Export to Word" })).toBeInTheDocument();
  });

  it("counts the summaries that ship even when no row is ticked any more", () => {
    // A summary left in the export ships whatever its row says now, so the dialog must not claim
    // the review will say nothing is pertinent.
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = one({});
    render(
      <SummariesView
        documentId="d1"
        categories={[]}
        header={null}
        onGotoSummarizeStep={vi.fn()}
        nothingToReview
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^Export$/ }));
    expect(screen.getByText(/1 summary will be exported/i)).toBeInTheDocument();
    expect(screen.queryByText(/no pertinent medical records/i)).toBeNull();
  });

  const manySummaries = () =>
    Array.from({ length: 25 }, (_, i) => ({
      idx: i,
      summaryTitle: `Summary ${i} (Pages ${i + 1}-${i + 1})`,
      summaryDate: "01/02/2026",
      summaryText: `Body ${i}.`,
      manualCheck: false,
      excluded: false,
      edited: false,
      verified: false,
      verifyChanged: false,
      verifyIssues: [],
      row: { start: i + 1, end: i + 1, category: "1" },
    }));

  function renderMany() {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = manySummaries();
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
  }

  it("pages forward and back through the summaries", () => {
    renderMany();
    expect(screen.getByText("Body 0.")).toBeInTheDocument();
    expect(screen.queryByText("Body 20.")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /^Next$/ }));
    expect(screen.getByText("Body 20.")).toBeInTheDocument();
    expect(screen.queryByText("Body 0.")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /^Prev$/ }));
    expect(screen.getByText("Body 0.")).toBeInTheDocument();
    expect(screen.queryByText("Body 20.")).toBeNull();
  });

  it("leaves no editor open after paging away and back", () => {
    // PAGING AWAY IS NOT THE TEST - PAGING BACK IS. `editingIdx` is read in exactly one place,
    // `editingIdx === item.idx` inside the map over the CURRENT page's items. On the destination
    // page the edited index is not among them, so no editor renders whether or not either pager
    // cleared it - an assertion that stops after Next passes with BOTH setEditingIdx(-1) calls
    // deleted, which is what an earlier version of this test did.
    //
    // Returning to page 0 brings item 0 back into range, so a stale editingIdx re-opens the editor
    // over a card the reviewer had moved on from. That is the observable consequence, and it makes
    // the PAIR of calls probeable - individually they really are inert, collectively they are not.
    renderMany();
    fireEvent.click(screen.getAllByRole("button", { name: /^Edit$/ })[0]);
    expect(screen.getByLabelText("Summary text")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Next$/ }));
    expect(screen.queryByLabelText("Summary text")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: /^Prev$/ }));

    // The assertion that earns the test: back on the original page, the editor must stay closed.
    expect(screen.getByText("Body 0.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Summary text")).toBeNull();
  });
});

/** #352: the audit records what it found wrong and the reviewer was never shown any of it.
 *
 *  `verifyIssues` has been on the wire and declared in `types.ts` since the pass was written - its
 *  own comment said "for later UIs" - and `summaries-view.tsx` never rendered it. On the box, 1,805
 *  of 2,981 audited summaries (61%) carry flagged issues nobody has seen.
 *
 *  Synthetic details only: the real `detail` field carries the offending text out of a medical
 *  summary. */
describe("SummariesView verify issues", () => {
  function renderWith(overrides: Record<string, unknown>) {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = [
      {
        idx: 0,
        summaryTitle: "Progress Note (Pages 1-1)",
        summaryDate: "01/02/2026",
        summaryText: "Body.",
        manualCheck: false,
        excluded: false,
        edited: false,
        verified: true,
        verifyChanged: false,
        verifyIssues: [],
        row: { start: 1, end: 1, category: "1" },
        ...overrides,
      },
    ];
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
  }

  it("lists what the AI check flagged, so the detail is reachable", () => {
    renderWith({
      verifyChanged: true,
      verifyIssues: [
        { type: "date", detail: "synthetic date phrase" },
        { type: "range_of_motion", detail: "synthetic ROM phrase" },
      ],
    });
    expect(screen.getByText(/2 things the AI check flagged/i)).toBeInTheDocument();
    expect(screen.getByText("synthetic date phrase")).toBeInTheDocument();
    expect(screen.getByText("synthetic ROM phrase")).toBeInTheDocument();
  });

  it("says nothing at all when the audit found nothing", () => {
    // GUARD. At 61% prevalence the list is on most cards, so the clean case is the one that has to
    // stay silent - otherwise every summary grows an empty disclosure.
    renderWith({ verifyIssues: [] });
    expect(screen.queryByText(/the AI check flagged/i)).not.toBeInTheDocument();
  });

  it("counts one issue in the singular", () => {
    renderWith({ verifyIssues: [{ type: "vitals", detail: "synthetic vitals phrase" }] });
    expect(screen.getByText(/1 thing the AI check flagged/i)).toBeInTheDocument();
  });

  it("says the correction was not applied when the rewrite was discarded", () => {
    // The distinction the reviewer acts on: the body on screen is the model's own, with known flags
    // against it. 81 summaries were in this state on the box on 2026-09-18, every one delivered.
    renderWith({
      verifyChanged: false,
      verifyKeptRaw: true,
      verifyIssues: [{ type: "laterality", detail: "synthetic laterality phrase" }],
    });
    expect(screen.getByText(/Flagged, not applied/i)).toBeInTheDocument();
    expect(screen.getByText(/its correction was not applied/i)).toBeInTheDocument();
  });

  it("does not call a discarded rewrite a correction", () => {
    // The defect itself: `verifyChanged` was `verified AND verify_issues`, so a card whose rewrite
    // had been thrown away still read "AI verify pass corrected this summary".
    renderWith({
      verifyChanged: false,
      verifyKeptRaw: true,
      verifyIssues: [{ type: "date", detail: "synthetic date phrase" }],
    });
    expect(screen.queryByText(/AI-fixed/i)).not.toBeInTheDocument();
  });

  it("shows neither flag on a summary the audit corrected cleanly", () => {
    // GUARD in the other direction, so the fix is a narrowing rather than a silencing: the ordinary
    // case (1,727 of 2,981 audited) must keep saying it was corrected.
    renderWith({
      verifyChanged: true,
      verifyKeptRaw: false,
      verifyIssues: [{ type: "unsupported", detail: "synthetic unsupported phrase" }],
    });
    expect(screen.getByText(/AI-fixed/i)).toBeInTheDocument();
    expect(screen.queryByText(/Flagged, not applied/i)).not.toBeInTheDocument();
  });
});

describe("SummariesView finding a summary", () => {
  // The lead reviewer: "when trying to go back and fix something I want an easier way to be able to
  // find specific summaries" - a search, or date order rather than page order.
  const entry = (idx: number, summaryTitle: string, summaryDate: string, start: number) => ({
    idx,
    summaryTitle,
    summaryDate,
    summaryText: `Body ${idx}.`,
    manualCheck: false,
    excluded: false,
    edited: false,
    verified: true,
    verifyChanged: false,
    verifyIssues: [],
    row: { start, end: start, category: "1" },
  });
  const ENTRIES = [
    entry(0, "DR. SMITH. MRI OF THE LUMBAR SPINE", "03/15/26", 1),
    entry(1, "DR. JONES. PROGRESS REPORT", "01/05/26", 2),
    entry(2, "DR. SMITH. PROGRESS REPORT", "02/10/26", 3),
  ];
  const titles = () =>
    screen.getAllByText(/^DR\. /).map((el) => el.textContent);
  const renderView = () => {
    summariesState.error = null;
    summariesState.isLoading = false;
    summariesState.data = ENTRIES;
    render(
      <SummariesView documentId="d1" categories={[]} header={null} onGotoSummarizeStep={vi.fn()} />,
    );
  };

  it("shows the entries in page order until asked otherwise", () => {
    // GUARD: the tab opens exactly as it did.
    renderView();
    expect(screen.getByLabelText("Order")).toHaveValue("pages");
    expect(titles()).toEqual([
      "DR. SMITH. MRI OF THE LUMBAR SPINE",
      "DR. JONES. PROGRESS REPORT",
      "DR. SMITH. PROGRESS REPORT",
    ]);
  });

  it("puts them in date order, oldest first", () => {
    renderView();
    fireEvent.change(screen.getByLabelText("Order"), { target: { value: "date" } });
    expect(titles()).toEqual([
      "DR. JONES. PROGRESS REPORT",
      "DR. SMITH. PROGRESS REPORT",
      "DR. SMITH. MRI OF THE LUMBAR SPINE",
    ]);
  });

  it("narrows the list to the summaries matching every word searched", () => {
    renderView();
    fireEvent.change(screen.getByLabelText("Search summaries"), {
      target: { value: "smith progress" },
    });
    expect(titles()).toEqual(["DR. SMITH. PROGRESS REPORT"]);
    expect(screen.getByText(/1 matching/)).toBeInTheDocument();
  });

  it("says so when nothing matches, rather than showing an empty list", () => {
    renderView();
    fireEvent.change(screen.getByLabelText("Search summaries"), {
      target: { value: "no such doctor" },
    });
    expect(screen.getByText("No summaries match that search.")).toBeInTheDocument();
  });
});

// 2026-11-16: the AI check cut a Request for Authorization the model had summarized whole (the OCR
// text had lost the form's table cells), and the reviewer retyped it from the pages. A card the
// check rewrote offers the model's own text back in the editor.
describe("SummariesView use original", () => {
  const rewritten = {
    verified: true,
    verifyChanged: true,
    summaryText: "**DOI**: 01/02/2025. **Diagnoses**: Wrist sprain.",
    originalText:
      "**DOI**: 01/02/2025. **Diagnoses**: Wrist sprain, elbow strain. Requested physical therapy.",
    verifyIssues: [{ type: "unsupported", detail: "x" }],
  };

  it("opens the editor with the text from before the AI check, without its DOI prefix", () => {
    saveMock.mockClear();
    renderOne(rewritten);

    fireEvent.click(screen.getByRole("button", { name: /^Use original$/ }));

    expect(screen.getByLabelText("Summary text")).toHaveValue(
      "**Diagnoses**: Wrist sprain, elbow strain. Requested physical therapy.",
    );
    expect(screen.getByLabelText("Summary title")).toHaveValue("Progress Note");
    // Nothing is written until the reviewer saves.
    expect(saveMock).not.toHaveBeenCalled();
  });

  it("saves the original text when the reviewer saves it", async () => {
    saveMock.mockClear();
    renderOne(rewritten);

    fireEvent.click(screen.getByRole("button", { name: /^Use original$/ }));
    fireEvent.click(editActions().getByRole("button", { name: /^Save$/ }));

    await waitFor(() =>
      expect(saveMock).toHaveBeenCalledWith({
        idx: 0,
        body: {
          summaryTitle: "Progress Note",
          summaryDate: "01/02/2026",
          summaryText: "**Diagnoses**: Wrist sprain, elbow strain. Requested physical therapy.",
        },
      }),
    );
  });

  it("Edit still opens the text the card shows", () => {
    renderOne(rewritten);

    fireEvent.click(screen.getByRole("button", { name: /^Edit$/ }));

    expect(screen.getByLabelText("Summary text")).toHaveValue("**Diagnoses**: Wrist sprain.");
  });

  it.each([
    ["the check did not rewrite the body", { verifyChanged: false, originalText: null }],
    ["an older backend sends no original", { ...rewritten, originalText: undefined }],
  ])("offers nothing when %s", (_why, over) => {
    renderOne(over);

    expect(screen.queryByRole("button", { name: /^Use original$/ })).not.toBeInTheDocument();
  });
});
