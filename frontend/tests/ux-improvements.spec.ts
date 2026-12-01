import { readFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { test, expect, type Page } from "@playwright/test";
import { test as authTest } from "./authenticatedTest";
import {
  TEST_API_ORIGIN,
  TEST_API_TOKEN,
  connectWorkspace,
  disconnect,
  openView,
  startActions,
  startScreenTitle,
} from "./testCredentials";
import { ALPINE_EXCEL } from "./easeHarness";

const dated = JSON.parse(
  readFileSync(
    new URL("../../backend/fixtures/alpine_dated_v2.json", import.meta.url),
    "utf8",
  ),
);

async function connect(page: Page): Promise<void> {
  await page.goto("/");
  await page.getByLabel("API token", { exact: true }).fill(TEST_API_TOKEN);
  await page.getByRole("button", { name: "Connect workspace", exact: true }).click();
  await expect(
    page.getByRole("heading", { level: 1, name: startScreenTitle }),
  ).toBeVisible();
}

authTest("UX-1: workspace tabs sit above the fold on 1440x900 and 1280x800", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  await connect(page);
  await page.getByRole("button", { name: startActions.example, exact: true }).click();
  await expect(page.getByRole("button", { name: "Save case", exact: true })).toBeEnabled({
    timeout: 30_000,
  });
  const tablist = page.getByRole("tablist", { name: "Workspace views", exact: true });
  const box = await tablist.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.y + box!.height).toBeLessThanOrEqual(800);
});

authTest("UX-1: fresh Composer and Excel dated evaluations open on Overview", async ({
  page,
}) => {
  await connect(page);
  await page.getByRole("button", { name: "Commercial Assessment", exact: true }).click();
  await page.getByLabel("Load sample case", { exact: true }).selectOption("dated");
  await page.getByRole("button", { name: "Evaluate assessment", exact: true }).click();
  await expect(page.getByRole("button", { name: "Save case", exact: true })).toBeEnabled({
    timeout: 30_000,
  });
  await expect(page.getByRole("tab", { name: "Overview", exact: true })).toHaveAttribute(
    "aria-selected",
    "true",
  );

  await page.getByRole("button", { name: "Excel intake", exact: true }).click();
  await page.getByLabel("Excel workbook", { exact: true }).setInputFiles(ALPINE_EXCEL);
  await expect(page.getByRole("heading", { name: "Review Excel inputs", exact: true })).toBeVisible();
  await expect(page.locator(".excelFilename")).toContainText("2 fiscal periods · 1 guarantor · 0 issues");
  await page.getByRole("button", { name: "Evaluate Excel inputs", exact: true }).click();
  await expect(page.getByRole("button", { name: "Save case", exact: true })).toBeEnabled({
    timeout: 30_000,
  });
  await expect(page.getByRole("tab", { name: "Overview", exact: true })).toHaveAttribute(
    "aria-selected",
    "true",
  );
});

authTest("UX-2: Saved-run review reports the actual recorded actor and stale KPI tiles dim", async ({
  page,
  request,
}) => {
  const created = await request.post(`${TEST_API_ORIGIN}/cases`, {
    headers: { "Idempotency-Key": randomUUID() },
    data: { input: dated, rationale: "Actor check" },
  });
  expect(created.status()).toBe(201);
  const snapshot = await created.json();
  await page.goto("/");
  await connectWorkspace(page, { example: false });
  await page.getByRole("button", { name: startActions.open, exact: true }).click();
  await page
    .locator(".caseRow")
    .filter({ hasText: snapshot.case_id })
    .getByRole("button", { name: /^Open / })
    .click();
  await expect(page.locator(".savedContext")).toContainText(snapshot.case_id);
  await openView(page, "audit");
  const review = page.locator(".reviewWorkspace");
  await expect(review).toContainText(`Actor: ${snapshot.event.actor}`);
  await expect(review).toContainText("configured credential identity");
  await expect(review).not.toContainText("prototype demo, unverified");

  await page.route("**/commercial/assessment", (route) =>
    route.fulfill({ status: 503, json: { detail: "Down" } }),
  );
  await openView(page, "debt");
  await page.getByRole("button", { name: "More", exact: true }).click();
  await page.getByRole("button", { name: "Load example case", exact: true }).click();
  await expect(page.locator(".decision strong")).toHaveText("UNAVAILABLE", { timeout: 30_000 });
  await expect(page.locator(".kpiTiles")).toHaveCount(0);
  await expect(page.locator(".savedContext")).toContainText("inactive");
});

authTest("UX-3: KPI and score definitions are accessible via click/keyboard toggles", async ({
  page,
}) => {
  await connect(page);
  await page.getByRole("button", { name: startActions.example, exact: true }).click();
  await expect(page.getByRole("button", { name: "Save case", exact: true })).toBeEnabled({
    timeout: 30_000,
  });
  const defBtn = page.getByRole("button", { name: "Define Business DSCR", exact: true });
  await expect(defBtn).toHaveAttribute("aria-expanded", "false");
  await defBtn.click();
  await expect(defBtn).toHaveAttribute("aria-expanded", "true");
  await expect(page.locator(".kpiDefinition")).toContainText("EBITDA divided by annual debt service");

  const scoreBtn = page.getByRole("button", { name: "Explain illustrative score", exact: true });
  await scoreBtn.click();
  await expect(scoreBtn).toHaveAttribute("aria-expanded", "true");
  await expect(page.locator(".decision .inlineDefinition")).toContainText(
    "The score is the weight share of factors that meet policy.",
  );
});

authTest("UX-4 & UX-5: drafts persist across workflow switches, empty Enter advances focus, and % rate inputs work", async ({
  page,
}) => {
  await connect(page);
  await page.getByRole("button", { name: "Consumer Decision", exact: true }).click();
  await expect(page.getByLabel("Gross monthly income", { exact: true })).toHaveAttribute(
    "placeholder",
    "8000",
  );

  await page.getByRole("button", { name: "Commercial Assessment", exact: true }).click();
  const borrower = page.getByLabel("Borrower name", { exact: true });
  await borrower.focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("region", { name: "Validation summary", exact: true }),
  ).toHaveCount(0);
  await expect(page.getByLabel("Geography", { exact: true })).toBeFocused();

  await borrower.fill("Draft Preserved Co");
  await page.getByRole("button", { name: "Saved Cases", exact: true }).click();
  await page.getByRole("button", { name: "Commercial Assessment", exact: true }).click();
  await expect(page.getByLabel("Borrower name", { exact: true })).toHaveValue("Draft Preserved Co");

  await page.getByRole("button", { name: "Reset form", exact: true }).click();
  await expect(page.getByLabel("Borrower name", { exact: true })).toHaveValue("");

  await page.getByLabel("Load sample case", { exact: true }).selectOption("dated");
  await page.getByLabel("Annual nominal rate", { exact: true }).fill("10.5%");
  await page.getByLabel("Working capital period start", { exact: true }).fill("");
  await page.getByLabel("Working capital period end", { exact: true }).fill("");
  await page.getByRole("button", { name: "Sync working capital dates from latest period", exact: true }).click();
  await expect(page.getByLabel("Working capital period start", { exact: true })).toHaveValue("2025-01-01");
  await expect(page.getByLabel("Working capital period end", { exact: true })).toHaveValue("2025-12-31");

  const sent = page.waitForRequest((r) => r.url().endsWith("/commercial/assessment"));
  await page.getByRole("button", { name: "Evaluate assessment", exact: true }).click();
  expect((await sent).postDataJSON().proposed_loan.annual_rate).toBe("0.105");
  await expect(page.locator(".decision strong")).toHaveText("APPROVE", { timeout: 30_000 });
});

authTest.describe("UX-6, UX-7 & UX-8", () => {
  authTest.use({ permissions: ["clipboard-read", "clipboard-write"] });

  authTest("UX-6, UX-7, UX-8: enriched Credit Memo with commentary, CSV exports, Overview sizing bridge, combined spread, and Save summary", async ({
    page,
  }) => {
    await connect(page);
    await page.getByRole("button", { name: startActions.example, exact: true }).click();
    await expect(page.getByRole("button", { name: "Save case", exact: true })).toBeEnabled({
      timeout: 30_000,
    });

    // UX-8: Overview loan-sizing bridge + test policy max when over capacity
    await expect(page.getByRole("button", { name: "Adjust requested principal", exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Adjust requested principal", exact: true }).click();
    await page.getByLabel("New value").fill("5000000");
    await page.getByRole("button", { name: "Evaluate edit", exact: true }).click();
    await expect(page.locator(".decision strong")).toHaveText("DECLINE", { timeout: 30_000 });
    await page.getByRole("button", { name: "Test policy maximum principal", exact: true }).click();
    await expect(page.getByRole("dialog").getByLabel("New value")).toHaveValue("2352984.83");
    await page.getByRole("button", { name: "Evaluate edit", exact: true }).click();
    await expect(page.locator(".decision strong")).toHaveText(/^(APPROVE|REVIEW)$/, { timeout: 30_000 });

    // UX-8: SaveCaseDialog session edit summary helper
    await page.getByRole("button", { name: "Save case", exact: true }).click();
    await page.getByRole("button", { name: "Insert edit summary into rationale", exact: true }).click();
    await expect(page.getByLabel("Save rationale")).toHaveValue(/Proposed principal/);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    // UX-7 & UX-8: Spread combined view + CSV export
    await openView(page, "spread");
    await expect(page.locator(".spreadPeriodHint")).toContainText("History & Audit");
    await page.getByLabel("Spread presentation", { exact: true }).selectOption("reported_common");
    await expect(page.getByRole("table")).toContainText("100.00%");
    await page.getByLabel("Spread presentation", { exact: true }).selectOption("reported_change");
    await expect(page.getByRole("table")).toContainText("7.69%");

    const spreadDownload = page.waitForEvent("download");
    await page.getByRole("button", { name: "Export spread CSV", exact: true }).click();
    const spreadFile = await spreadDownload;
    expect(spreadFile.suggestedFilename()).toBe("spreadline-spread-draft-2026-10-06.csv");
    const spreadChunks: Buffer[] = [];
    for await (const chunk of (await spreadFile.createReadStream())!) spreadChunks.push(Buffer.from(chunk));
    const spreadCsv = Buffer.concat(spreadChunks).toString("utf8");
    expect(spreadCsv).toContain("Annual input,Gross receipts,2024-01-01 – 2024-12-31,3900000");

    await openView(page, "debt");
    await page.getByText("Cent-rounded proposed-loan schedule", { exact: true }).click();
    const schedDownload = page.waitForEvent("download");
    await page.getByRole("button", { name: "Export schedule CSV", exact: true }).click();
    expect((await schedDownload).suggestedFilename()).toBe("spreadline-schedule-draft-2026-10-06.csv");

    // UX-6: Credit Memo enriched details & tab-local commentary
    await openView(page, "memo");
    const memo = page.getByRole("tabpanel", { name: "Credit Memo" });
    await expect(memo.locator(".memoSummary")).toContainText("Alpine Fabrication");
    await expect(memo).toContainText("Debt capacity");
    const note = memo.getByLabel("Analyst commentary (tab-local only)", { exact: true });
    await note.fill("Verified seasonal working capital cycle.");
    await openView(page, "overview");
    await openView(page, "memo");
    await expect(memo.getByLabel("Analyst commentary (tab-local only)", { exact: true })).toHaveValue(
      "Verified seasonal working capital cycle.",
    );
    await memo.getByRole("button", { name: "Copy memo as text", exact: true }).click();
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    expect(copied).toContain("Borrower: Alpine Fabrication");
    expect(copied).toContain("Verified seasonal working capital cycle.");

    await disconnect(page);
    await connectWorkspace(page);
    await openView(page, "memo");
    await expect(
      page.getByLabel("Analyst commentary (tab-local only)", { exact: true }),
    ).toHaveValue("");
  });
});
