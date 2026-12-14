import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("sonner", () => ({ toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }));

const sheetQuery: { data?: unknown; isError: boolean; error: unknown } = {
  data: undefined,
  isError: false,
  error: null,
};
const save = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/hooks/use-documents", () => ({
  useBillingSheet: () => sheetQuery,
  useSaveBillingSheet: () => save,
}));

const download = vi.fn();
vi.mock("@/lib/documents-api", () => ({
  downloadBillingSheet: (id: string) => download(id),
}));

import { toast } from "sonner";
import { BillingSheetDialog } from "@/components/documents/billing-sheet-dialog";
import { ApiError } from "@/lib/api";
import type { BillingSheet } from "@/lib/billing-sheet";
import type { DocumentListItem } from "@/lib/types";

const DOC = { id: "d1", received_on: "2026-11-19" } as DocumentListItem;

const SHEET: BillingSheet = {
  visit_type: "QME",
  appointment_date: "2026-12-01",
  doctor: "Alpha",
  interpreter: "yes",
  claim_numbers: "ADJ1",
  location: "Main office",
  previous_visit: "",
  declared_pages: 42,
  discrepancy_reason: "",
  records_from: "defense",
  received_on: "2026-11-19",
  office_count: "",
  depo_pages: "",
  counted: { office: 42, depo: 7 },
  pages_counted: 42,
  pages_unread: 0,
  doctors: ["Alpha", "Beta"],
};

/** Open the dialog on the sheet `SHEET` changed by `sheet`, or on no sheet yet (`null`). */
function show(sheet: Partial<BillingSheet> | null = {}, onClose = vi.fn()) {
  sheetQuery.data = sheet === null ? undefined : { ...SHEET, ...sheet };
  const view = render(<BillingSheetDialog doc={DOC} onClose={onClose} />);
  const rerender = () => view.rerender(<BillingSheetDialog doc={DOC} onClose={onClose} />);
  return { onClose, rerender };
}

const button = (name: string) => screen.getByRole("button", { name });

afterEach(() => {
  vi.clearAllMocks();
  sheetQuery.data = undefined;
  sheetQuery.isError = false;
  sheetQuery.error = null;
  save.isPending = false;
});

describe("BillingSheetDialog", () => {
  it("asks how long the sub rosas were only on an outside vendor's sheet", () => {
    // Levon, 2026-12-11.
    show();
    expect(screen.queryByLabelText("Sub Rosa (how long)")).toBeNull();
    cleanup();

    show({ outside_vendor: true, sub_rosa: "1:30" });
    expect(screen.getByLabelText("Sub Rosa (how long)")).toHaveValue("1:30");
  });

  it("shows what was typed at upload and the counts worked out from the record", () => {
    show();

    expect(screen.getByLabelText("Type of visit")).toHaveValue("QME");
    expect(screen.getByLabelText("Appointment date")).toHaveValue("2026-12-01");
    expect(screen.getByLabelText("Doctor")).toHaveValue("Alpha");
    expect(screen.queryByLabelText("Reviewed by")).toBeNull();
    expect(screen.getByLabelText("Interpreter")).toHaveValue("yes");
    expect(screen.getByLabelText("Location")).toHaveValue("Main office");
    expect(screen.getByLabelText("Records from")).toHaveValue("defense");
    // The worked-out counts are text under their boxes, not a placeholder that reads as a box to
    // fill (the uploader typed them again on 70 of 72 sheets).
    expect(screen.getByLabelText("Office count")).toHaveValue("");
    expect(screen.getByLabelText("Office count")).toHaveAccessibleDescription(
      "Worked out: 42. Type a number only to change it.",
    );
    expect(screen.getByLabelText("Deposition pages")).toHaveAccessibleDescription(
      "Worked out: 7. Several depositions: one count each, separated by commas (120, 85).",
    );
    expect(screen.queryByRole("status")).toBeNull();
    expect(button("Save")).toBeDisabled();
    expect(button("Download PDF")).toBeEnabled();
  });

  it("downloads at once while the pages are read, saying the deposition pages are blank", async () => {
    const user = userEvent.setup();
    show({ counted: { office: 42, depo: null }, pages_unread: 10 });

    expect(screen.getByRole("status")).toHaveTextContent(
      "Office count 42. The deposition pages are worked out once the record's pages are read " +
        "(32 of 42 read). Until then that box prints blank",
    );
    expect(screen.getByLabelText("Office count")).toHaveAccessibleDescription(
      "Worked out: 42. Type a number only to change it.",
    );
    expect(screen.getByLabelText("Deposition pages")).toHaveAccessibleDescription(
      "Left blank, counted from the record once its pages are read. Several depositions: one " +
        "count each, separated by commas (120, 85).",
    );
    expect(button("Download PDF")).toHaveAttribute(
      "title",
      "The deposition pages print blank until they are known.",
    );
    await user.click(button("Download PDF"));

    expect(download).toHaveBeenCalledWith("d1");
  });

  it("from an older server, still downloads while the pages are read", () => {
    show({ counted: null, pages_unread: 10 });

    expect(screen.getByLabelText("Office count")).toHaveAccessibleDescription(
      "Worked out once the files are read. Type a number to give it yourself.",
    );
    expect(button("Download PDF")).toBeEnabled();
  });

  it("has no note on the download once the deposition pages are typed", () => {
    show({ counted: { office: 42, depo: null }, pages_unread: 10, depo_pages: "0" });

    expect(button("Download PDF")).toBeEnabled();
    expect(button("Download PDF")).not.toHaveAttribute("title");
  });

  it("downloads the sheet's PDF", async () => {
    const user = userEvent.setup();
    show();

    await user.click(button("Download PDF"));

    expect(download).toHaveBeenCalledWith("d1");
  });

  it("saves an edit, and holds the download until it is saved", async () => {
    const user = userEvent.setup();
    save.mutateAsync.mockResolvedValue({
      ...SHEET,
      declared_pages: 40,
      discrepancy_reason: "Two pages missing",
    });
    show({ declared_pages: 40 });

    fireEvent.change(screen.getByLabelText("Reason for discrepancy"), {
      target: { value: "Two pages missing" },
    });

    expect(button("Download PDF")).toBeDisabled();
    expect(button("Download PDF")).toHaveAttribute("title", "Save the changes first.");
    await user.click(button("Save"));

    expect(save.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ discrepancy_reason: "Two pages missing", visit_type: "QME" }),
    );
    expect(vi.mocked(toast).success).toHaveBeenCalledWith("Billing sheet saved.");
  });

  it("saves a location typed on the sheet", async () => {
    const user = userEvent.setup();
    save.mutateAsync.mockResolvedValue({ ...SHEET, location: "Second office" });
    show({ location: "" });

    fireEvent.change(screen.getByLabelText("Location"), { target: { value: "Second office" } });
    await user.click(button("Save"));

    expect(save.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ location: "Second office" }),
    );
  });

  it("keeps its buttons outside the part that scrolls, so zooming in never hides them", () => {
    show();
    const body = screen.getByLabelText("Type of visit").closest(".overflow-y-auto");

    expect(body).not.toBeNull();
    for (const name of ["Done", "Download PDF", "Save"]) {
      expect(body).not.toContainElement(button(name));
    }
    expect(screen.getByRole("dialog")).toHaveClass("max-h-[calc(100dvh-2rem)]");
  });

  it("takes the server's answer as the saved state", async () => {
    // The server drops the appointment of a supplemental report: the form follows its answer.
    const user = userEvent.setup();
    const saved = { ...SHEET, visit_type: "SUPP", appointment_date: "" };
    save.mutateAsync.mockImplementation(async () => {
      sheetQuery.data = saved; // as the hook puts the answer in the cache
      return saved;
    });
    const { rerender } = show();

    await user.selectOptions(screen.getByLabelText("Type of visit"), "SUPP");
    expect(screen.queryByLabelText("Appointment date")).toBeNull();
    await user.click(button("Save"));
    await waitFor(() => expect(vi.mocked(toast).success).toHaveBeenCalled());
    rerender();

    expect(button("Save")).toBeDisabled();
    expect(button("Download PDF")).toBeEnabled();
  });

  it("says when the save is refused", async () => {
    const user = userEvent.setup();
    save.mutateAsync.mockRejectedValue(new ApiError("Choose the doctor from the list.", 400));
    show();

    await user.selectOptions(screen.getByLabelText("Doctor"), "Beta");
    await user.click(button("Save"));

    await waitFor(() =>
      expect(vi.mocked(toast).error).toHaveBeenCalledWith("Choose the doctor from the list."),
    );
  });

  it("points at a declared count the office count does not match, and asks why", () => {
    show({ declared_pages: 40 });

    expect(
      screen.getByText(/The declaration states 40 pages; the office count is 42\./),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("Reason for discrepancy")).toHaveValue("");
  });

  it("asks no reason while the counts agree, comparing a typed office count first", () => {
    show({ declared_pages: 40, office_count: 40 });

    expect(screen.queryByText(/The declaration states/)).toBeNull();
    expect(screen.queryByLabelText("Reason for discrepancy")).toBeNull();
  });

  it("keeps a reason typed before, even once the counts agree", () => {
    show({ discrepancy_reason: "Copy service count" });

    expect(screen.getByLabelText("Reason for discrepancy")).toHaveValue("Copy service count");
  });

  it("asks for whole-number counts before it saves", () => {
    show();

    fireEvent.change(screen.getByLabelText("Office count"), { target: { value: "many" } });

    expect(button("Save")).toBeDisabled();
    expect(screen.getByText("Enter the office count as a whole number.")).toBeInTheDocument();
  });

  it("takes several deposition counts separated by commas, one per deposition", async () => {
    // The office's answer (2026-11-25): the sheet prints them as typed.
    const user = userEvent.setup();
    save.mutateAsync.mockResolvedValue({ ...SHEET, depo_pages: "120, 85" });
    show();
    const depo = screen.getByLabelText("Deposition pages");
    expect(depo).toHaveAccessibleDescription(
      "Worked out: 7. Several depositions: one count each, separated by commas (120, 85).",
    );

    fireEvent.change(depo, { target: { value: "120 85" } });
    expect(button("Save")).toBeDisabled();

    fireEvent.change(depo, { target: { value: "120, 85" } });
    await user.click(button("Save"));

    expect(save.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ depo_pages: "120, 85" }),
    );
  });

  it("keeps a doctor that is no longer on the list", () => {
    show({ doctor: "Retired" });

    expect(screen.getByLabelText("Doctor")).toHaveValue("Retired");
  });

  it("closes", async () => {
    const user = userEvent.setup();
    const { onClose } = show();

    await user.click(button("Done"));

    expect(onClose).toHaveBeenCalled();
  });

  it("waits for the sheet", () => {
    show(null);
    expect(screen.getByText("Loading...")).toBeInTheDocument();
  });

  it("says when the record is gone", () => {
    sheetQuery.isError = true;
    sheetQuery.error = new ApiError("not found", 404);
    show(null);

    expect(screen.getByText("This record no longer exists. Refresh the list.")).toBeInTheDocument();
  });

  it("is closed with no record", () => {
    render(<BillingSheetDialog doc={null} onClose={vi.fn()} />);

    expect(screen.queryByText("Billing sheet")).toBeNull();
  });
});
