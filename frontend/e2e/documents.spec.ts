import path from "node:path";
import { fileURLToPath } from "node:url";

import { expect, type Page, test } from "@playwright/test";

import { registerAndLogin } from "./support";

const dirname = path.dirname(fileURLToPath(import.meta.url));
const SAMPLE_PDF = path.join(dirname, "fixtures", "sample.pdf");

/** Upload the fixture as a record of the patient `lastName` Sample, ID AB1234, received
 *  11/03/2026, a QME visit on 12/01/2026; the record's name. */
async function uploadSample(page: Page, lastName: string): Promise<string> {
  // "Upload records" is the one upload: it opens the upload form, whose own file input takes the
  // fixture (setInputFiles drives hidden inputs directly).
  await page.getByRole("button", { name: "Upload records" }).click();
  const form = page.getByRole("dialog", { name: "Upload records" });
  await expect(form).toBeVisible();
  await form.locator('input[type="file"]').setInputFiles(SAMPLE_PDF);
  // The file is read on the server first; with no model in CI its first page is guessed by rules,
  // after at most the 15 seconds the server gives the model.
  await expect(form.getByText(/^\d+ pages?$/)).toBeVisible({ timeout: 30_000 });

  await form.getByLabel("Patient last name").fill(lastName);
  await form.getByLabel("Patient first name").fill("Sample");
  await form.getByLabel("Patient ID").fill("AB1234");
  await form.getByLabel("Date received").fill("2026-11-03");
  await form.getByLabel("Records from").selectOption("applicant");
  await form.getByLabel("Type of visit").selectOption("QME");
  await form.getByLabel("Appointment date").fill("2026-12-01");
  await form.getByLabel("Interpreter").selectOption("no");
  await form.getByRole("button", { name: "Upload", exact: true }).click();
  // On a database that already holds the fixture (a local run, or another spec), the form asks
  // first.
  const anyway = form.getByRole("button", { name: "Upload anyway" });
  if (await anyway.isVisible()) await anyway.click();
  await expect(form).toHaveCount(0);
  return `${lastName}_Sample-AB1234-11032026.pdf`;
}

/** The uploader deletes the record `recordName` from the team queue via the row menu + confirm. */
async function deleteFromQueue(page: Page, recordName: string) {
  const queue = page.getByRole("region", { name: "Team queue" });
  const row = queue.locator("tr", { hasText: recordName });
  await expect(row).toBeVisible();
  await row.getByRole("button", { name: "Actions" }).click();
  await page.getByRole("menuitem", { name: "Delete..." }).click();
  await page.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(queue.getByText(recordName)).toHaveCount(0);
}

test("upload a record, open it from the team queue, then delete it", async ({ page }) => {
  await registerAndLogin(page);

  // A patient name no other run uses: specs share one database, and the team queue is everyone's.
  const recordName = await uploadSample(page, `Example${Date.now()}`);

  // Every upload goes to the team queue, named the way the office names its files.
  const queue = page.getByRole("region", { name: "Team queue" });
  await expect(queue.getByText(recordName)).toBeVisible();

  // Open the record -> the review route renders (fresh upload -> the identify start panel), with the
  // patient ID that was typed. (Not the other-records count: specs run side by side on one database.)
  await queue.getByText(recordName).click();
  await expect(page).toHaveURL(/\/records\//);
  await expect(page.getByRole("heading", { name: "Ready to identify documents" })).toBeVisible();
  await expect(page.getByLabel("Patient ID")).toHaveValue("AB1234");

  // Back on My documents, the uploader deletes it from the queue.
  await page.goto("/");
  await deleteFromQueue(page, recordName);
});

test("fix an upload - the type of visit and the name - without uploading it again", async ({
  page,
}) => {
  await registerAndLogin(page);
  const stamp = Date.now();
  const recordName = await uploadSample(page, `Mistyped${stamp}`);
  const queue = page.getByRole("region", { name: "Team queue" });
  const row = queue.locator("tr", { hasText: recordName });
  await expect(row).toHaveClass(/hd-due-appointment/);

  // Edit upload opens the upload form filled in with what was typed.
  await row.getByRole("button", { name: "Actions" }).click();
  await page.getByRole("menuitem", { name: "Edit upload" }).click();
  const edit = page.getByRole("dialog", { name: "Edit upload" });
  await expect(edit.getByLabel("Patient last name")).toHaveValue(`Mistyped${stamp}`);
  await expect(edit.getByLabel("Type of visit")).toHaveValue("QME");

  // Late meds entered as a regular visit: picked again, the appointment date goes.
  await edit.getByLabel("Type of visit").selectOption("LATE");
  await expect(edit.getByLabel("Appointment date")).toHaveCount(0);
  await edit.getByLabel("Patient last name").fill(`Fixed${stamp}`);
  await edit.getByRole("button", { name: "Save changes" }).click();
  await expect(edit).toHaveCount(0);

  // The same record, renamed, its row light blue for late meds.
  const fixedName = `Fixed${stamp}_Sample-AB1234-11032026.pdf`;
  const fixedRow = queue.locator("tr", { hasText: fixedName });
  await expect(fixedRow).toHaveClass(/hd-due-late-meds/);
  await expect(queue.getByText(recordName)).toHaveCount(0);

  await deleteFromQueue(page, fixedName);
});
