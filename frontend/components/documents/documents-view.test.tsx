import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("sonner", () => ({ toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }));

// HOISTED, all of them. Each of these used to be a fresh `vi.fn()` created inside the factory, so
// the thing it stood for could be exercised but never asserted on - the router push, the delete,
// the identify. That is the same defect class as three stubs already fixed in this phase: a
// substituted dependency too inert for the component's own wiring to be observed.
const push = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const docsState: {
  data: unknown[] | undefined;
  isLoading: boolean;
  isError?: boolean;
  refetch?: () => void;
} = { data: [], isLoading: false };
const del = { mutateAsync: vi.fn(), isPending: false };
const identify = { mutateAsync: vi.fn(), isPending: false };
const combine = { mutateAsync: vi.fn(), isPending: false };
const assign = { mutateAsync: vi.fn(), isPending: false };
const complete = { mutate: vi.fn(), isPending: false };
// The team queue: empty unless a test fills it, so every test written before it sees the page
// it always did.
const queueState: { data: unknown[] | undefined } = { data: [] };
// Who the list was asked for: `useDocuments(owner)` receives the reviewer an admin picked.
const docsArgs: unknown[] = [];
const uploadEditIds: (string | null)[] = [];
const uploadEditState: { data: unknown; isError: boolean; error: unknown } = {
  data: undefined,
  isError: false,
  error: null,
};
const saveUpload = { mutateAsync: vi.fn(), isPending: false };
vi.mock("@/hooks/use-documents", () => ({
  useDocuments: (owner?: unknown) => {
    docsArgs.push(owner);
    return docsState;
  },
  useDeleteDocument: () => del,
  useStartIdentification: () => identify,
  useCombineReceivedFiles: () => combine,
  useAssignDocument: () => assign,
  useSetCompleted: () => complete,
  useTeamQueue: () => queueState,
  useDoctors: () => ({ data: [] }),
  useBillingSheet: (id: string | null) => ({ data: undefined, isError: false, error: null, id }),
  useSaveBillingSheet: () => ({ mutateAsync: vi.fn(), isPending: false }),
  // Edit upload: which record's upload was asked for, and what it holds (nothing until a test says).
  useUploadEdit: (id: string | null) => {
    uploadEditIds.push(id);
    return id === null ? { data: undefined, isError: false, error: null } : uploadEditState;
  },
  useSaveUploadEdit: () => saveUpload,
}));

// A plain reviewer unless a test says otherwise, so every test written before admins could pick a
// reviewer still sees exactly the page it always did.
const me: { data: { id: number; is_superuser: boolean } | undefined } = {
  data: { id: 1, is_superuser: false },
};
const accountsState: { data: { id: number; name: string; email: string }[] | undefined } = {
  data: undefined,
};
vi.mock("@/hooks/use-current-user", () => ({ useCurrentUser: () => me }));
vi.mock("@/hooks/use-admin", () => ({ useAccounts: () => accountsState }));

// The raw download's hand-off to the browser, and the look at the billing sheet on top that
// follows it, so a test can see the browser was given the file and say what the sheet holds. The
// upload form's own calls too: each file it is given is sent to be read (`stageReceivedFile`), and
// dropped again when it closes.
const getBillingSheet = vi.fn();
const downloadRawPdf = vi.fn();
const stageReceivedFile = vi.fn();
const unstageReceivedFile = vi.fn();
vi.mock("@/lib/documents-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/documents-api")>()),
  getBillingSheet: (...args: unknown[]) => getBillingSheet(...args),
  downloadRawPdf: (...args: unknown[]) => downloadRawPdf(...args),
  stageReceivedFile: (...args: unknown[]) => stageReceivedFile(...args),
  unstageReceivedFile: (...args: unknown[]) => unstageReceivedFile(...args),
}));

import { toast } from "sonner";
import { ApiError } from "@/lib/api";
import type { DocumentListItem } from "@/lib/types";
import { DocumentsView, deleteMessage } from "@/components/documents/documents-view";

afterEach(() => {
  // `clearAllMocks` resets `mock.calls`, `mock.instances` and `mock.results` and NOTHING ELSE - an
  // implementation set by `mockRejectedValue` survives it and stays armed for every later test in
  // the file. Every rejection below therefore uses `mockRejectedValueOnce`, consumed by the single
  // call it was written for. Resetting `docsState` here is the other half: a mutable module-scope
  // fixture leaks in exactly the same way, just more visibly.
  vi.clearAllMocks();
  docsState.data = [];
  docsState.isLoading = false;
  docsState.isError = false;
  docsState.refetch = undefined;
  docsArgs.length = 0;
  queueState.data = [];
  me.data = { id: 1, is_superuser: false };
  accountsState.data = undefined;
  uploadEditIds.length = 0;
  uploadEditState.data = undefined;
  sessionStorage.clear();
});

beforeEach(() => {
  stageReceivedFile.mockImplementation(async (file: File) => ({
    token: `tok-${file.name}`,
    pages: 2,
    kind: "records",
    check: false,
    sha256: `sha-${file.name}`,
    uploaded_before: [],
  }));
  unstageReceivedFile.mockResolvedValue({ ok: true });
});

describe("DocumentsView list failure", () => {
  it("says the list could not be loaded, with a retry, instead of the first-run screen", async () => {
    // A failed fetch leaves `data` undefined, which defaulted to [] and rendered "Start your first
    // review" - telling a reviewer with forty records that they had none.
    const user = userEvent.setup();
    const refetch = vi.fn();
    docsState.data = undefined;
    docsState.isError = true;
    docsState.refetch = refetch;
    render(<DocumentsView />);

    expect(screen.getByRole("alert")).toHaveTextContent(/could not load your documents/i);
    expect(screen.queryByText(/start your first review/i)).toBeNull();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});

const doc = (over: Record<string, unknown> = {}) => ({
  id: "d1",
  original_filename: "record.pdf",
  patient_name: "",
  page_count: 4,
  rows_count: 0,
  created_at: "2026-09-01T00:00:00Z",
  updated_at: "2026-09-01T00:00:00Z",
  status: "uploaded",
  active_job: null,
  ...over,
});

/** Open a record's actions menu and pick an item by name. The menu is a Radix dropdown, so the
 *  content is portalled and only exists once the trigger has been activated. */
async function menuItem(user: ReturnType<typeof userEvent.setup>, name: RegExp) {
  await user.click(screen.getAllByRole("button", { name: "Actions" })[0]);
  return screen.getByRole("menuitem", { name });
}

describe("DocumentsView re-identification guard", () => {
  it("asks before re-identifying a record that already has documents, and does not start until confirmed", async () => {
    // Re-running identification REPLACES the document list and every boundary and category the
    // reviewer corrected by hand. Asserting only that the dialog appears would pass on a build that
    // opens the dialog AND starts the run anyway, so the not-called assertion is the real one.
    const user = userEvent.setup();
    docsState.data = [doc({ rows_count: 7 })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Re-run identification/));

    expect(identify.mutateAsync).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { name: /Re-run identification\?/ })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Re-run$/ }));
    await waitFor(() => expect(identify.mutateAsync).toHaveBeenCalledWith("d1"));
  });

  it("starts identification immediately on a record with nothing found yet", async () => {
    // The decoy for the one conjunct in `if (doc.rows_count)`. Nothing has been corrected on this
    // record, so a confirmation would be a prompt with no decision behind it.
    const user = userEvent.setup();
    docsState.data = [doc({ rows_count: 0 })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Start identification/));

    await waitFor(() => expect(identify.mutateAsync).toHaveBeenCalledWith("d1"));
    expect(screen.queryByRole("heading", { name: /Re-run identification\?/ })).toBeNull();
  });

  it("says so when identification cannot be started", async () => {
    const user = userEvent.setup();
    identify.mutateAsync.mockRejectedValueOnce(new ApiError("a job is already running", 409));
    docsState.data = [doc({ rows_count: 0 })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Start identification/));

    await waitFor(() =>
      expect(vi.mocked(toast).error).toHaveBeenCalledWith(
        expect.stringContaining("a job is already running"),
      ),
    );
  });
});

describe("DocumentsView delete", () => {
  it("asks before deleting, and deletes only once confirmed", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({ rows_count: 3 })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Delete/));

    expect(del.mutateAsync).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { name: /Delete this record\?/ })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /^Delete$/ }));
    await waitFor(() => expect(del.mutateAsync).toHaveBeenCalledWith("d1"));
  });

  it("says so when a delete is refused rather than reporting it gone", async () => {
    // A record that still exists but reads as deleted is worse than an error: the reviewer moves on.
    const user = userEvent.setup();
    del.mutateAsync.mockRejectedValueOnce(new ApiError("a job is running for this document", 409));
    docsState.data = [doc({})];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Delete/));
    await user.click(screen.getByRole("button", { name: /^Delete$/ }));

    await waitFor(() =>
      expect(vi.mocked(toast).error).toHaveBeenCalledWith(
        expect.stringContaining("a job is running for this document"),
      ),
    );
  });

  it("lets another reviewer delete a record waiting in the team queue, saying whose it is", async () => {
    const user = userEvent.setup();
    queueState.data = [
      doc({ id: "q1", in_team_queue: true, uploaded_by: "Reviewer B", uploaded_by_me: false }),
    ];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Delete/));

    expect(
      screen.getByText(
        "This deletes the record from the team queue, for everyone. It was uploaded by Reviewer B. This cannot be undone.",
      ),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Delete$/ }));
    await waitFor(() => expect(del.mutateAsync).toHaveBeenCalledWith("q1"));
  });
});

describe("deleteMessage", () => {
  // `doc` builds the fields this file's mocks read; the list item type asks for more.
  const item = (over: Record<string, unknown>) => doc(over) as unknown as DocumentListItem;

  it("names the team queue, and whose upload it is when not the reader's", () => {
    expect(deleteMessage(null)).toBe(
      "This deletes the record and all of its rows and summaries. This cannot be undone.",
    );
    expect(deleteMessage(item({}))).toBe(
      "This deletes the record and all of its rows and summaries. This cannot be undone.",
    );
    expect(
      deleteMessage(item({ in_team_queue: true, uploaded_by: "Me", uploaded_by_me: true })),
    ).toBe("This deletes the record from the team queue, for everyone. This cannot be undone.");
    expect(
      deleteMessage(item({ in_team_queue: true, uploaded_by: "Reviewer B", uploaded_by_me: false })),
    ).toBe(
      "This deletes the record from the team queue, for everyone. It was uploaded by Reviewer B. This cannot be undone.",
    );
  });
});

describe("DocumentsView navigation", () => {
  it("opens the record that was clicked", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({ id: "abc123" })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Open$/));

    // The id in the path is the whole point: routing to the wrong record shows another patient's
    // documents to a reviewer who thinks they opened their own.
    expect(push).toHaveBeenCalledWith("/records/abc123");
  });

  it("opens the billing sheet of a record put together from received files", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({ id: "abc123", received_on: "2026-11-19" })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Billing sheet$/));

    expect(screen.getByRole("heading", { name: "Billing sheet" })).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("heading", { name: "Billing sheet" })).toBeNull();
  });

  it("marks a record completed from its bar, and clears a marked one", async () => {
    const user = userEvent.setup();
    docsState.data = [
      doc({ id: "open1" }),
      doc({ id: "done1", completed_at: "2026-11-05T10:00:00Z" }),
    ];
    render(<DocumentsView />);

    await user.click(screen.getByRole("button", { name: "Mark as completed" }));
    await user.click(screen.getByRole("button", { name: /^Completed .* - click to clear$/ }));

    expect(complete.mutate.mock.calls.map((call) => call[0])).toEqual([
      { id: "open1", completed: true },
      { id: "done1", completed: false },
    ]);
    expect(push).not.toHaveBeenCalled();
  });

  it("says so when the mark could not be changed", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({ id: "open1" })];
    complete.mutate.mockImplementationOnce((_vars, options) =>
      options.onError(new ApiError("network", 0)),
    );
    render(<DocumentsView />);

    await user.click(screen.getByRole("button", { name: "Mark as completed" }));

    expect(vi.mocked(toast).error).toHaveBeenCalledWith(
      expect.stringMatching(/couldn't reach the server/i),
    );
  });
});

describe("DocumentsView upload (one button, the office's answer, 2026-11-26)", () => {
  const pdf = (name: string) => new File([new Uint8Array([1])], name, { type: "application/pdf" });

  function listedFiles(): string[] {
    const names = document.querySelectorAll("[data-file-name]");
    return Array.from(names).map((el) => el.textContent ?? "");
  }

  it("has one upload button, which opens the upload form", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({})];
    render(<DocumentsView />);

    expect(screen.queryByRole("button", { name: /upload a record/i })).toBeNull();
    expect(screen.queryByRole("button", { name: /upload received files/i })).toBeNull();
    await user.click(screen.getByRole("button", { name: "Upload records" }));

    expect(screen.getByRole("heading", { name: "Upload records" })).toBeInTheDocument();
    expect(listedFiles()).toEqual([]);
    expect(stageReceivedFile).not.toHaveBeenCalled();
  });

  it("has exactly one upload button on the first-run screen too, the one at the top", async () => {
    // Two identical buttons on one screen leave a reviewer - and the end-to-end test - guessing.
    const user = userEvent.setup();
    render(<DocumentsView />);
    const firstRun = screen.getByText(/start your first review/i).closest("section") as HTMLElement;
    expect(within(firstRun).queryByRole("button")).toBeNull();

    await user.click(screen.getByRole("button", { name: "Upload records" }));

    expect(screen.getByRole("heading", { name: "Upload records" })).toBeInTheDocument();
  });

  it("opens the upload form with every file dropped on the page, not the browser", async () => {
    // Without preventDefault on BOTH dragover and drop, the browser navigates to the dropped PDF
    // and the reviewer loses whatever they had open. fireEvent returns false when the event was
    // cancelled, which is the only direct evidence preventDefault ran.
    docsState.data = [doc({})];
    const { container } = render(<DocumentsView />);
    const main = container.querySelector("main") as HTMLElement;
    const files = [pdf("letter.pdf"), pdf("records.pdf")];

    expect(fireEvent.dragOver(main)).toBe(false);
    fireEvent.dragLeave(main);
    expect(fireEvent.drop(main, { dataTransfer: { files } })).toBe(false);

    expect(screen.getByRole("heading", { name: "Upload records" })).toBeInTheDocument();
    await waitFor(() => expect(stageReceivedFile).toHaveBeenCalledTimes(2));
    expect(stageReceivedFile.mock.calls.map(([file]) => file)).toEqual(files);
    expect(listedFiles()).toEqual(["letter.pdf", "records.pdf"]);
  });

  it("opens the form empty again after a drop was closed", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({})];
    const { container } = render(<DocumentsView />);
    const main = container.querySelector("main") as HTMLElement;
    fireEvent.drop(main, { dataTransfer: { files: [pdf("records.pdf")] } });
    await waitFor(() => expect(stageReceivedFile).toHaveBeenCalledTimes(1));
    await user.keyboard("{Escape}");

    await user.click(screen.getByRole("button", { name: "Upload records" }));

    expect(listedFiles()).toEqual([]);
    expect(stageReceivedFile).toHaveBeenCalledTimes(1);
  });

  it("ignores a file dropped beside the open upload form", async () => {
    // The form takes the files dropped on it; one dropped beside it is not an upload of its own.
    const user = userEvent.setup();
    docsState.data = [doc({})];
    const { container } = render(<DocumentsView />);
    await user.click(screen.getByRole("button", { name: "Upload records" }));
    const main = container.querySelector("main") as HTMLElement;

    expect(fireEvent.drop(main, { dataTransfer: { files: [pdf("letter.pdf")] } })).toBe(false);

    expect(stageReceivedFile).not.toHaveBeenCalled();
    expect(listedFiles()).toEqual([]);
  });

  it("ignores a drop that carries no file", () => {
    docsState.data = [doc({})];
    const { container } = render(<DocumentsView />);
    const main = container.querySelector("main") as HTMLElement;

    fireEvent.drop(main, { dataTransfer: { files: [] } });

    expect(screen.queryByRole("heading", { name: "Upload records" })).toBeNull();
  });
});

describe("DocumentsView for an admin", () => {
  const ACCOUNTS = [
    { id: 1, name: "Adam", email: "adam@example.com" },
    { id: 7, name: "Brian", email: "brian@example.com" },
  ];

  it("shows no reviewer picker to a reviewer who is not an admin", () => {
    // GUARD: the page a reviewer sees is unchanged.
    docsState.data = [doc()];
    render(<DocumentsView />);
    expect(screen.queryByLabelText("Show records for")).toBeNull();
    expect(docsArgs.at(-1)).toBeNull();
  });

  it("offers no Assign to a reviewer who is not an admin", async () => {
    // GUARD: moving records between accounts is an admin's action only.
    const user = userEvent.setup();
    docsState.data = [doc()];
    render(<DocumentsView />);
    await user.click(screen.getAllByRole("button", { name: "Actions" })[0]);
    expect(screen.queryByRole("menuitem", { name: /assign/i })).toBeNull();
  });

  it("starts an admin on their own records", () => {
    me.data = { id: 1, is_superuser: true };
    accountsState.data = ACCOUNTS;
    docsState.data = [doc()];
    render(<DocumentsView />);
    expect(screen.getByLabelText("Show records for")).toHaveValue("");
    expect(screen.getByRole("heading", { name: "My documents" })).toBeInTheDocument();
    expect(docsArgs.at(-1)).toBeNull();
  });

  it("lists the other reviewers, not the admin themselves", () => {
    me.data = { id: 1, is_superuser: true };
    accountsState.data = ACCOUNTS;
    render(<DocumentsView />);
    const names = screen.getAllByRole("option").map((o) => o.textContent);
    expect(names).toEqual(["My records", "Brian"]);
  });

  it("shows one reviewer's records once the admin picks them", async () => {
    // DEMONSTRATES the request: pick a user, see that user's records only.
    const user = userEvent.setup();
    me.data = { id: 1, is_superuser: true };
    accountsState.data = ACCOUNTS;
    docsState.data = [doc()];
    render(<DocumentsView />);
    await user.selectOptions(screen.getByLabelText("Show records for"), "7");
    expect(docsArgs.at(-1)).toBe(7);
    expect(screen.getByRole("heading", { name: "Brian's documents" })).toBeInTheDocument();
    expect(screen.getByText(/recorded under your name/i)).toBeInTheDocument();
  });

  async function viewBrian(user: ReturnType<typeof userEvent.setup>, records = [doc()]) {
    me.data = { id: 1, is_superuser: true };
    accountsState.data = ACCOUNTS;
    docsState.data = records;
    const view = render(<DocumentsView />);
    await user.selectOptions(screen.getByLabelText("Show records for"), "7");
    return view;
  }

  it("offers the upload while viewing another reviewer's records", async () => {
    // DEMONSTRATES the request: an admin can upload into the reviewer's page. This used to be
    // pinned the other way, when an upload could only land in the admin's own list.
    const user = userEvent.setup();
    await viewBrian(user);
    expect(screen.getByRole("button", { name: "Upload records" })).toBeInTheDocument();
  });

  it("offers it on an empty list of another reviewer's too", async () => {
    const user = userEvent.setup();
    await viewBrian(user, []);
    expect(screen.getByText("Brian has no records.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload records" })).toBeInTheDocument();
  });

  it("names the reviewer on the upload form, which sends the record to them", async () => {
    const user = userEvent.setup();
    await viewBrian(user);
    await user.click(screen.getByRole("button", { name: "Upload records" }));
    expect(screen.getByRole("heading", { name: "Upload records for Brian" })).toBeInTheDocument();
  });

  it("offers Assign to an admin, and opens it on the record picked", async () => {
    const user = userEvent.setup();
    await viewBrian(user, [doc({ original_filename: "case.pdf" })]);
    await user.click(await menuItem(user, /^Assign to/));
    expect(screen.getByRole("heading", { name: "Assign this record" })).toBeInTheDocument();
    // Brian owns it, so the assign list offers only the others.
    const assignTo = screen.getByLabelText("Assign to");
    const names = Array.from(assignTo.querySelectorAll("option")).map((o) => o.textContent);
    expect(names).toEqual(["Choose a reviewer", "Adam"]);
  });

  it("remembers the reviewer picked when the admin comes back to the list", () => {
    sessionStorage.setItem("mrr.records.owner", "7");
    me.data = { id: 1, is_superuser: true };
    accountsState.data = ACCOUNTS;
    render(<DocumentsView />);
    expect(screen.getByLabelText("Show records for")).toHaveValue("7");
  });

  it("says so when the reviewer picked has no records", async () => {
    const user = userEvent.setup();
    me.data = { id: 1, is_superuser: true };
    accountsState.data = ACCOUNTS;
    docsState.data = [];
    render(<DocumentsView />);
    await user.selectOptions(screen.getByLabelText("Show records for"), "7");
    expect(screen.getByText("Brian has no records.")).toBeInTheDocument();
    expect(screen.queryByText(/start your first review/i)).toBeNull();
  });
});

const BLANK_DEPO =
  "The deposition pages on its billing sheet are blank: the record's pages are still being " +
  "read. Type them on the billing sheet, or download again later.";

function sheetWith(depo: number | null, typed = "") {
  return {
    counted: { office: 120, depo },
    depo_pages: typed,
    pages_counted: 120,
    pages_unread: 45,
  };
}

describe("DocumentsView raw PDF", () => {
  it("is handed to the browser at once for a record uploaded as one PDF", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({ id: "d1" })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Download raw PDF$/));

    await waitFor(() => expect(downloadRawPdf).toHaveBeenCalledWith("d1"));
    expect(getBillingSheet).not.toHaveBeenCalled();
    expect(vi.mocked(toast)).not.toHaveBeenCalled();
    expect(vi.mocked(toast).error).not.toHaveBeenCalled();
  });

  it("downloads at once with the billing sheet on top, even while the pages are read", async () => {
    // The uploader's report (2026-11-24): the download waited ~10 minutes for the reading.
    const user = userEvent.setup();
    docsState.data = [doc({ id: "d1", received_on: "2026-11-19" })];
    let answer: (value: unknown) => void = () => undefined;
    getBillingSheet.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Download raw PDF$/));

    // Handed over before the sheet has even answered.
    expect(downloadRawPdf).toHaveBeenCalledWith("d1");
    expect(vi.mocked(toast)).toHaveBeenCalledWith(
      "Putting the billing sheet on top of the raw PDF.",
    );
    answer(sheetWith(null));
    await waitFor(() => expect(vi.mocked(toast)).toHaveBeenCalledWith(BLANK_DEPO));
  });

  it("says nothing more once the deposition pages are known or typed", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({ id: "d1", received_on: "2026-11-19" })];
    getBillingSheet.mockResolvedValueOnce(sheetWith(0)).mockResolvedValueOnce(sheetWith(null, "3"));
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Download raw PDF$/));
    await user.click(await menuItem(user, /^Download raw PDF$/));

    await waitFor(() => expect(getBillingSheet).toHaveBeenCalledTimes(2));
    expect(downloadRawPdf).toHaveBeenCalledTimes(2);
    expect(vi.mocked(toast)).not.toHaveBeenCalledWith(BLANK_DEPO);
  });

  it("hands an outside vendor's record over as it is, with no word of a sheet on top", async () => {
    // Levon, 2026-12-11: the outside vendor's billing sheet is downloaded on its own.
    const user = userEvent.setup();
    docsState.data = [doc({ id: "d1", received_on: "2026-11-19", outside_vendor: true })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Download raw PDF$/));

    await waitFor(() => expect(downloadRawPdf).toHaveBeenCalledWith("d1"));
    expect(getBillingSheet).not.toHaveBeenCalled();
    expect(vi.mocked(toast)).not.toHaveBeenCalled();
  });

  it("still downloads when the look at the sheet fails", async () => {
    const user = userEvent.setup();
    docsState.data = [doc({ id: "d1", received_on: "2026-11-19" })];
    getBillingSheet.mockRejectedValueOnce(new Error("network"));
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Download raw PDF$/));

    await waitFor(() => expect(getBillingSheet).toHaveBeenCalled());
    expect(downloadRawPdf).toHaveBeenCalledWith("d1");
    expect(vi.mocked(toast).error).not.toHaveBeenCalled();
  });
});

describe("the team queue (the office's answer, 2026-11-25)", () => {
  const waiting = (over: Record<string, unknown> = {}) =>
    doc({
      id: "q1",
      original_filename: "waiting.pdf",
      in_team_queue: true,
      uploaded_by: "Reviewer B",
      uploaded_by_me: false,
      ...over,
    });

  it("is not shown while nothing waits", () => {
    docsState.data = [doc()];
    render(<DocumentsView />);
    expect(screen.queryByRole("region", { name: "Team queue" })).toBeNull();
  });

  it("is shown above one's own records while records wait", () => {
    docsState.data = [doc()];
    queueState.data = [waiting()];
    render(<DocumentsView />);

    const queue = screen.getByRole("region", { name: "Team queue" });
    expect(queue).toHaveTextContent("waiting.pdf");
    expect(queue).not.toHaveTextContent("record.pdf");
    expect(queue.compareDocumentPosition(screen.getByText("record.pdf"))).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    );
  });

  it("is shown even when one's own list is empty", () => {
    queueState.data = [waiting()];
    render(<DocumentsView />);
    expect(screen.getByRole("region", { name: "Team queue" })).toHaveTextContent("waiting.pdf");
  });

  it("takes a record by starting identification, without asking, and says where", async () => {
    const user = userEvent.setup();
    queueState.data = [waiting({ rows_count: 3 })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Take it and start identification/));

    await waitFor(() => expect(identify.mutateAsync).toHaveBeenCalledWith("q1"));
    expect(screen.queryByRole("heading", { name: /Re-run identification\?/ })).toBeNull();
    expect(vi.mocked(toast).success).toHaveBeenCalledWith(
      "Identification started. The record is now in your records.",
    );
  });

  it("says who has it when another reviewer took it first", async () => {
    const user = userEvent.setup();
    identify.mutateAsync.mockRejectedValueOnce(
      new ApiError(
        "Reviewer B has just taken this record from the team queue. Refresh the page.",
        409,
      ),
    );
    queueState.data = [waiting()];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Take it and start identification/));

    await waitFor(() =>
      expect(vi.mocked(toast).error).toHaveBeenCalledWith(
        "Reviewer B has just taken this record from the team queue. Refresh the page.",
      ),
    );
  });
});

describe("the team queue: a record already taken", () => {
  it("says another reviewer has it when the server no longer opens it to the caller", async () => {
    const user = userEvent.setup();
    identify.mutateAsync.mockRejectedValueOnce(new ApiError("not found", 404));
    queueState.data = [doc({ id: "q1", in_team_queue: true, uploaded_by_me: false })];
    render(<DocumentsView />);

    await user.click(await menuItem(user, /Take it and start identification/));

    await waitFor(() =>
      expect(vi.mocked(toast).error).toHaveBeenCalledWith(
        "Another reviewer has already taken this record. Refresh the list.",
      ),
    );
  });
});

describe("DocumentsView top of the page (the office's answer, 2026-11-30)", () => {
  const waiting = (over: Record<string, unknown> = {}) =>
    doc({
      id: "q1",
      original_filename: "waiting alpha.pdf",
      in_team_queue: true,
      uploaded_by: "Reviewer B",
      uploaded_by_me: false,
      ...over,
    });

  function rowNames(region: HTMLElement): string[] {
    return Array.from(region.querySelectorAll("tbody .hd-name")).map((n) => n.textContent ?? "");
  }

  it("puts Upload records and right below it the search above the team queue", () => {
    docsState.data = [doc()];
    queueState.data = [waiting()];
    render(<DocumentsView />);

    const upload = screen.getByRole("button", { name: "Upload records" });
    const search = screen.getByRole("searchbox", { name: "Search the team queue and the records" });
    const queue = screen.getByRole("region", { name: "Team queue" });
    expect(upload.compareDocumentPosition(search)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(search.compareDocumentPosition(queue)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(screen.getAllByRole("searchbox")).toHaveLength(1);
    expect(screen.getByRole("heading", { name: "My records" })).toBeInTheDocument();
  });

  it("searches the team queue and one's own records alike", () => {
    docsState.data = [
      doc({ id: "m1", original_filename: "mine alpha.pdf" }),
      doc({ id: "m2", original_filename: "mine beta.pdf" }),
    ];
    queueState.data = [
      waiting(),
      waiting({ id: "q2", original_filename: "waiting beta.pdf" }),
    ];
    const { container } = render(<DocumentsView />);

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "alpha" } });

    const queue = screen.getByRole("region", { name: "Team queue" });
    expect(rowNames(queue)).toEqual(["waiting alpha.pdf"]);
    const all = Array.from(container.querySelectorAll("tbody .hd-name")).map((n) => n.textContent);
    expect(all).toEqual(["waiting alpha.pdf", "mine alpha.pdf"]);
  });

  it("keeps the search and the upload at the top while the own list is empty", () => {
    queueState.data = [waiting()];
    render(<DocumentsView />);

    expect(screen.getByRole("searchbox")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Upload records" })).toHaveLength(1);
    expect(screen.getByRole("heading", { name: "Start your first review" })).toBeInTheDocument();
  });
});

describe("DocumentsView Edit upload (the office's ask, 2026-11-30)", () => {
  const received = (over: Record<string, unknown> = {}) =>
    doc({ received_on: "2026-11-03", ...over });
  const waiting = (over: Record<string, unknown> = {}) =>
    received({ id: "q1", in_team_queue: true, uploaded_by: "Reviewer B", ...over });
  const UPLOAD = {
    last_name: "Synthetic",
    first_name: "Patient",
    patient_id: "801234",
    date_received: "2026-11-03",
    records_from: "applicant",
    visit_type: "QME",
    appointment_date: "2026-12-01",
    doctor: "",
    interpreter: "no",
    claim_numbers: "",
    location: "",
    previous_visit: "",
    declared_pages: "",
    office_count: "",
    depo_pages: "",
    discrepancy_reason: "",
    files: [{ part: 0, kind: "records", start: 1, end: 4, pages: 4, sha256: "s" }],
    files_version: "v",
    files_locked: false,
    doctors: [],
  };

  async function offered(user: ReturnType<typeof userEvent.setup>): Promise<boolean> {
    await user.click(screen.getAllByRole("button", { name: "Actions" })[0]);
    return screen.queryByRole("menuitem", { name: "Edit upload" }) !== null;
  }

  it("offers it on one's own record made with Upload records, and opens the form filled in", async () => {
    const user = userEvent.setup();
    docsState.data = [received()];
    uploadEditState.data = UPLOAD;
    render(<DocumentsView />);

    await user.click(await menuItem(user, /^Edit upload$/));

    expect(uploadEditIds).toContain("d1");
    expect(screen.getByRole("heading", { name: "Edit upload" })).toBeInTheDocument();
    expect(screen.getByLabelText("Patient last name")).toHaveValue("Synthetic");
  });

  it("does not offer it on a record uploaded before the upload form", async () => {
    const user = userEvent.setup();
    docsState.data = [doc()];
    render(<DocumentsView />);

    expect(await offered(user)).toBe(false);
  });

  it("in the team queue offers it to the uploader", async () => {
    const user = userEvent.setup();
    queueState.data = [waiting({ uploaded_by_me: true })];
    render(<DocumentsView />);

    expect(await offered(user)).toBe(true);
  });

  it("in the team queue does not offer it to another reviewer", async () => {
    const user = userEvent.setup();
    queueState.data = [waiting({ uploaded_by_me: false })];
    render(<DocumentsView />);

    expect(await offered(user)).toBe(false);
  });

  it("in the team queue offers it to an admin", async () => {
    const user = userEvent.setup();
    me.data = { id: 1, is_superuser: true };
    queueState.data = [waiting({ uploaded_by_me: false })];
    render(<DocumentsView />);

    expect(await offered(user)).toBe(true);
  });
});
