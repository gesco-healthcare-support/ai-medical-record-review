/** Which summaries need a second look on the Summaries tab, and why.
 *
 *  The senior reviewer, 2026-12-09: the manual check belongs on the Summaries tab "so we know those
 *  are the ones to take a second look at", and a scan that is hard to read or pages that seem missing
 *  "would get a flag on the summarization page. Could be a generic 'Needs a Look' flag". So one flag,
 *  "Needs a look", whose hover names the reasons: the manual check (`SummaryItem.manualCheck`) and
 *  what the pages behind the entry say (`SummaryItem.pageChecks`, worked out on the server by
 *  `backend/app/services/summary_checks.py`, where the measurement is). */

import type { SummaryItem } from "@/lib/types";

export type SummaryLookReason =
  | "evaluator_report"
  | "work_status"
  | "identification"
  | "cut_short"
  | "manual_check"
  | "hard_to_read"
  | "pages_missing"
  | "like_flagged";

/** The hover text of the "Needs a look" chip, one line per reason. The first four say exactly why
 *  the manual check is set (a reviewer, 2026-12-11: "sometimes it is flagged but reviewers are not
 *  aware of the reason"); `manual_check` is the line an older server's summary still gets. */
export const SUMMARY_LOOK_TEXT: Record<SummaryLookReason, string> = {
  evaluator_report: "A QME or AME report: these are always marked for a second look.",
  work_status: "A work-status report: these are always marked for a second look.",
  identification:
    "Marked when the record was identified: the AI saw handwriting or a check-box form on these pages.",
  cut_short:
    "The AI could not finish this summary normally: it ran past its length limit, or a backup AI model wrote it.",
  manual_check: "Marked for a manual check: handwriting, a form, or a body the AI could not finish.",
  hard_to_read: "Much of the scan did not read as text, so check the summary against the pages.",
  pages_missing:
    "The page numbers printed on it skip or stop short, and the missing pages are not in the record.",
  like_flagged:
    "Most of this author's other documents of this kind in the record are marked for a manual " +
    "check (often handwriting), so check this one too.",
};

const PAGE_REASONS = new Set<string>(["hard_to_read", "pages_missing", "like_flagged"]);
const MANUAL_REASONS = new Set<string>([
  "evaluator_report",
  "work_status",
  "identification",
  "cut_short",
]);

/** Why the manual check is set: the server's reason when it sent one this client knows, else the
 *  general line. */
function manualReason(reason: string | null | undefined): SummaryLookReason {
  return reason && MANUAL_REASONS.has(reason) ? (reason as SummaryLookReason) : "manual_check";
}

/** Why this summary needs a look, in a fixed order; empty when it does not. A page reason the
 *  client does not know (a newer server) is left out rather than shown without words. */
export function summaryLookReasons(
  item: Pick<SummaryItem, "manualCheck" | "manualCheckReason" | "pageChecks">,
): SummaryLookReason[] {
  const reasons: SummaryLookReason[] = item.manualCheck
    ? [manualReason(item.manualCheckReason)]
    : [];
  for (const reason of item.pageChecks ?? []) {
    if (PAGE_REASONS.has(reason)) reasons.push(reason as SummaryLookReason);
  }
  return reasons;
}

/** The summaries that need a look, in the order given. */
export function needingALook(items: SummaryItem[]): SummaryItem[] {
  return items.filter((item) => summaryLookReasons(item).length > 0);
}
