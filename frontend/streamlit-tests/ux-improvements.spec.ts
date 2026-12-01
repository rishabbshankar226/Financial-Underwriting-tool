import { test, expect } from "@playwright/test";
import { TEST_STREAMLIT_ACCESS_PASSWORD } from "../tests/testCredentials";

test.use({ permissions: ["clipboard-read", "clipboard-write"] });

test("UX-1 & UX-6 & UX-7: Streamlit host shows tabs above the fold, enriched memo with commentary, and CSV export", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/");
  await page.getByLabel("Access password", { exact: true }).fill(TEST_STREAMLIT_ACCESS_PASSWORD);
  await page.getByRole("button", { name: "Open workspace", exact: true }).click();
  await page.getByRole("button", { name: "Try the example case", exact: true }).click({ timeout: 30_000 });
  await expect(page.getByRole("button", { name: "Save case", exact: true })).toBeEnabled({
    timeout: 30_000,
  });

  const tablist = page.getByRole("tablist", { name: "Workspace views", exact: true });
  const box = await tablist.boundingBox();
  expect(box).not.toBeNull();
  expect(box!.y + box!.height).toBeLessThanOrEqual(900);

  await page.getByRole("tab", { name: "Spread", exact: true }).click();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "Export spread CSV", exact: true }).click();
  expect((await download).suggestedFilename()).toBe("spreadline-spread-draft-2026-10-06.csv");

  await page.getByRole("tab", { name: "Credit Memo", exact: true }).click();
  const memo = page.getByRole("tabpanel", { name: "Credit Memo" });
  await expect(memo.locator(".memoSummary")).toContainText("Alpine Fabrication");
  await memo
    .getByLabel("Analyst commentary (tab-local only)", { exact: true })
    .fill("Streamlit commentary check");
  await memo.getByRole("button", { name: "Copy memo as text", exact: true }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toContain(
    "Streamlit commentary check",
  );
});
