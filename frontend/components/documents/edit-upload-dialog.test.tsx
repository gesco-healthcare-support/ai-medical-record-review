import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("sonner", () => ({ toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }));

const uploadState: { data: unknown; isError: boolean; error: unknown } = {
  data: undefined,
  isError: false,
  error: null,
};
const asked: (string | null)[] = [];
const save = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/hooks/use-documents", () => ({
  useUploadEdit: (id: string | null) => {
    asked.push(id);
    return id === null ? { data: undefined, isError: false, error: null } : uploadState;
  },
  useSaveUploadEdit: () => save,
}));

const stage = vi.fn();
const unstage = vi.fn();
vi.mock("@/lib/documents-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/documents-api")>()),
  stageReceivedFile: (file: File) => stage(file),
  unstageReceivedFile: (token: string) => unstage(token),
}));

import { toast } from "sonner";
import { ApiError } from "@/lib/api";
import { EditUploadDialog } from "@/components/documents/edit-upload-dialog";
import type { DocumentListItem } from "@/lib/types";

/** What the record was uploaded with: a letter (page 1), the records (pages 2-4), an email
 *  (pages 5-6); a regular visit, as the case that started it was entered. */
const UPLOAD = {
  last_name: "Synthetic",
  first_name: "Patient",
  patient_id: "801234",
  date_received: "2026-11-03",
  records_from: "applicant",
  visit_type: "QME",
  appointment_date: "2026-08-01",
  doctor: "",
  interpreter: "no",
  claim_numbers: "",
  location: "",
  previous_visit: "",
  declared_pages: "",
  office_count: "",
  depo_pages: "",
  discrepancy_reason: "",
  files: [
    { part: 0, kind: "advocacy_letter", start: 1, end: 1, pages: 1, sha256: "sha-letter" },
    { part: 1, kind: "records", start: 2, end: 4, pages: 3, sha256: "sha-records" },
    { part: 2, kind: "email", start: 5, end: 6, pages: 2, sha256: "sha-email" },
  ],
  files_version: "version-1",
  files_locked: false,
  doctors: ["Alpha"],
};

const DOC = { id: "d1", received_on: "2026-11-03" } as unknown as DocumentListItem;

const KEPT = [
  { part: 0, kind: "advocacy_letter" },
  { part: 1, kind: "records" },
  { part: 2, kind: "email" },
];

beforeEach(() => {
  uploadState.data = structuredClone(UPLOAD);
  save.mutateAsync.mockResolvedValue({ rebuilt: false, page_count: 6 });
  stage.mockImplementation(async (file: File) => ({
    token: `tok-${file.name}`,
    pages: 2,
    kind: "declaration",
    check: false,
    sha256: `sha-${file.name}`,
    uploaded_before: [],
  }));
  unstage.mockResolvedValue({ ok: true });
});

afterEach(() => {
  vi.clearAllMocks();
  asked.length = 0;
  uploadState.isError = false;
  uploadState.error = null;
});

function open(onClose = vi.fn()) {
  render(<EditUploadDialog doc={DOC} onClose={onClose} />);
  return onClose;
}

function listed(): string[] {
  return within(screen.getByRole("list"))
    .getAllByRole("listitem")
    .map((li) => li.querySelector("[data-file-name]")!.textContent ?? "");
}

function sent() {
  expect(save.mutateAsync).toHaveBeenCalledTimes(1);
  return save.mutateAsync.mock.calls[0][0] as {
    id: string;
    edit: { billing: Record<string, string>; files: unknown[]; filesVersion: string } & Record<
      string,
      unknown
    >;
  };
}

describe("EditUploadDialog (the office's ask, 2026-11-30)", () => {
  it("opens filled in with what the record was uploaded with", () => {
    open();

    expect(asked).toContain("d1");
    expect(screen.getByRole("heading", { name: "Edit upload" })).toBeInTheDocument();
    expect(screen.getByLabelText("Patient last name")).toHaveValue("Synthetic");
    expect(screen.getByLabelText("Patient first name")).toHaveValue("Patient");
    expect(screen.getByLabelText("Patient ID")).toHaveValue("801234");
    expect(screen.getByLabelText("Date received")).toHaveValue("2026-11-03");
    expect(screen.getByLabelText("Records from")).toHaveValue("applicant");
    expect(screen.getByLabelText("Type of visit")).toHaveValue("QME");
    expect(screen.getByLabelText("Appointment date")).toHaveValue("2026-08-01");
    expect(listed()).toEqual([
      "Page 1 of the record",
      "Pages 2-4 of the record",
      "Pages 5-6 of the record",
    ]);
  });

  it("shows the counts typed at upload and the office count of its files, and saves a change", async () => {
    // The uploader's ask (2026-12-01): the billing sheet's counts are part of the upload.
    const user = userEvent.setup();
    uploadState.data = { ...structuredClone(UPLOAD), office_count: "3", depo_pages: "40" };
    open();

    expect(screen.getByLabelText("Office count")).toHaveValue("3");
    expect(screen.getByLabelText("Office count")).toHaveAccessibleDescription(
      "Worked out: 4. Type a number only to change it.",
    );
    expect(screen.getByLabelText("Deposition pages")).toHaveValue("40");
    fireEvent.change(screen.getByLabelText("Deposition pages"), { target: { value: "40, 12" } });
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent().edit.billing).toMatchObject({
      office_count: "3",
      depo_pages: "40, 12",
      discrepancy_reason: "",
    });
  });

  it("says it is opening, then why it could not", () => {
    uploadState.data = undefined;
    const { rerender } = render(<EditUploadDialog doc={DOC} onClose={vi.fn()} />);
    expect(screen.getByText("Opening the record's upload...")).toBeInTheDocument();

    uploadState.isError = true;
    uploadState.error = new ApiError("Only a record made with Upload records can be edited.", 409);
    rerender(<EditUploadDialog doc={DOC} onClose={vi.fn()} />);
    expect(
      screen.getByText("Only a record made with Upload records can be edited."),
    ).toBeInTheDocument();
  });

  it("turns a record entered as a regular visit into Late Meds, files as they were", async () => {
    // The case that started it: late meds entered with an old appointment date, listed yellow.
    const user = userEvent.setup();
    const onClose = open();

    await user.selectOptions(screen.getByLabelText("Type of visit"), "LATE");
    expect(screen.queryByLabelText("Appointment date")).toBeNull();
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    const { id, edit } = sent();
    expect(id).toBe("d1");
    expect(edit.billing.visit_type).toBe("LATE");
    expect(edit.files).toEqual(KEPT);
    expect(edit.filesVersion).toBe("version-1");
    expect(edit.lastName).toBe("Synthetic");
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(toast.success).toHaveBeenCalledWith("Changes saved.");
  });

  it("shows who reviews the records and saves a change to an outside vendor", async () => {
    // A server from before the choice sends none: in house, as every record was then.
    const user = userEvent.setup();
    open();
    expect(screen.getByLabelText("Reviewed by")).toHaveValue("in_house");

    await user.selectOptions(screen.getByLabelText("Reviewed by"), "outside_vendor");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() => expect(save.mutateAsync).toHaveBeenCalled());
    expect(sent().edit.reviewSource).toBe("outside_vendor");
  });

  it("opens with an outside vendor's record marked so", () => {
    uploadState.data = { ...structuredClone(UPLOAD), review_source: "outside_vendor" };
    open();
    expect(screen.getByLabelText("Reviewed by")).toHaveValue("outside_vendor");
  });

  it("fixes a mistyped name", async () => {
    const user = userEvent.setup();
    open();

    fireEvent.change(screen.getByLabelText("Patient last name"), {
      target: { value: "Synthetica" },
    });
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent().edit.lastName).toBe("Synthetica");
  });

  it("puts the files in a new order and says the record was put together again", async () => {
    const user = userEvent.setup();
    save.mutateAsync.mockResolvedValueOnce({ rebuilt: true, page_count: 6 });
    open();

    await user.click(screen.getByRole("button", { name: "Move Pages 2-4 of the record up" }));
    expect(listed()[0]).toBe("Pages 2-4 of the record");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent().edit.files).toEqual([
      { part: 1, kind: "records" },
      { part: 0, kind: "advocacy_letter" },
      { part: 2, kind: "email" },
    ]);
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        "Changes saved. The record was put together again: 6 pages.",
      ),
    );
  });

  it("adds a forgotten file, read and confirmed like an upload's, removes another", async () => {
    const user = userEvent.setup();
    open();

    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [new File([new Uint8Array([1])], "forgotten.pdf")] },
    });
    await waitFor(() => expect(stage).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByText("Reading...")).toBeNull());
    await user.click(screen.getByRole("button", { name: "Remove Pages 5-6 of the record" }));
    const send = screen.getByRole("button", { name: "Save changes" });
    expect(send).toBeDisabled(); // the file added is not confirmed yet
    await user.click(screen.getByRole("button", { name: /^Confirm forgotten.pdf as / }));
    await user.click(send);

    expect(sent().edit.files).toEqual([
      { part: 0, kind: "advocacy_letter" },
      { token: "tok-forgotten.pdf", kind: "declaration" },
      { part: 1, kind: "records" },
    ]);
    // Saved: the server used the file added, so the form does not delete it there.
    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    expect(unstage).not.toHaveBeenCalled();
  });

  it("refuses to save a file the record already holds, added again", async () => {
    stage.mockImplementationOnce(async () => ({
      token: "tok-again",
      pages: 3,
      kind: "records",
      check: false,
      sha256: "sha-records",
      uploaded_before: [],
    }));
    open();

    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [new File([new Uint8Array([1])], "again.pdf")] },
    });
    await waitFor(() => expect(stage).toHaveBeenCalledTimes(1));

    expect(
      await screen.findByText("Same file as Pages 2-4 of the record. Remove one of them."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("sends the one file left as the medical records", async () => {
    const user = userEvent.setup();
    open();

    // The letter is left: alone it is the record as it came, its pages the medical records.
    await user.click(screen.getByRole("button", { name: "Remove Pages 2-4 of the record" }));
    await user.click(screen.getByRole("button", { name: "Remove Pages 5-6 of the record" }));
    expect(screen.queryByRole("combobox", { name: /^What / })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent().edit.files).toEqual([{ part: 0, kind: "records" }]);
  });

  it("once identification has started, shows the files, lets only the fields change", async () => {
    const user = userEvent.setup();
    uploadState.data = { ...structuredClone(UPLOAD), files_locked: true };
    open();

    expect(screen.getByText(/The files can no longer be changed/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Remove / })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Move / })).toBeNull();
    expect(screen.queryByRole("combobox", { name: /^What / })).toBeNull();
    expect(screen.queryByRole("button", { name: "Add files" })).toBeNull();
    await user.selectOptions(screen.getByLabelText("Type of visit"), "SUPP");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect(sent().edit.files).toEqual(KEPT);
  });

  it("shows each file's first page from the record", async () => {
    const user = userEvent.setup();
    open();

    await user.click(
      screen.getByRole("button", { name: "Show the first page of Pages 2-4 of the record" }),
    );

    const page = screen.getByRole("img", { name: "First page of Pages 2-4 of the record" });
    expect(page).toHaveAttribute("src", "/api/documents/d1/upload/files/1/preview");
  });

  it("cannot be saved without a required field", () => {
    open();

    fireEvent.change(screen.getByLabelText("Patient last name"), { target: { value: " " } });

    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
  });

  it("Cancel saves nothing and drops the files added from the server", async () => {
    const user = userEvent.setup();
    const onClose = open();
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [new File([new Uint8Array([1])], "extra.pdf")] },
    });
    await waitFor(() => expect(screen.queryByText("Reading...")).toBeNull());

    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(save.mutateAsync).not.toHaveBeenCalled();
    expect(unstage).toHaveBeenCalledWith("tok-extra.pdf");
    expect(onClose).toHaveBeenCalled();
  });

  it("Escape, like Cancel, saves nothing and drops the files added from the server", async () => {
    const user = userEvent.setup();
    const onClose = open();
    fireEvent.change(document.querySelector('input[type="file"]')!, {
      target: { files: [new File([new Uint8Array([1])], "extra.pdf")] },
    });
    await waitFor(() => expect(screen.queryByText("Reading...")).toBeNull());

    await user.keyboard("{Escape}");

    expect(save.mutateAsync).not.toHaveBeenCalled();
    expect(unstage).toHaveBeenCalledWith("tok-extra.pdf");
    expect(onClose).toHaveBeenCalled();
  });

  it("says why the server refused, and stays open", async () => {
    const user = userEvent.setup();
    save.mutateAsync.mockRejectedValueOnce(
      new ApiError("The files can no longer be changed: identification has started.", 409),
    );
    const onClose = open();

    await user.click(screen.getByRole("button", { name: "Move Pages 2-4 of the record up" }));
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "The files can no longer be changed: identification has started.",
      ),
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it("stays closed, asking nothing, without a record", () => {
    render(<EditUploadDialog doc={null} onClose={vi.fn()} />);

    expect(screen.queryByRole("dialog")).toBeNull();
    expect(asked).toEqual([null]);
  });
});
