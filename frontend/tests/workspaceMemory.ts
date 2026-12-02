import type { Page } from "@playwright/test";

/** Inspect the same module instance as the Vite workspace, without a production debug global. */
export async function readWorkspaceMemory(
  page: Page,
  key: string,
): Promise<string | null> {
  return page.evaluate(async (key) => {
    const modulePath = "/src/transport.ts";
    const { workspaceStorage } = await import(modulePath);
    return workspaceStorage()?.getItem(key) ?? null;
  }, key);
}

/** Seed recovery edge cases before connecting, when App reads its in-page selection. */
export async function writeWorkspaceMemory(
  page: Page,
  key: string,
  value: string,
): Promise<void> {
  await page.evaluate(
    async ({ key, value }) => {
      const modulePath = "/src/transport.ts";
      const { workspaceStorage } = await import(modulePath);
      const memory = workspaceStorage();
      if (!memory) throw new Error("Workspace memory is unavailable");
      memory.setItem(key, value);
    },
    { key, value },
  );
}

export async function browserWorkspaceValues(
  page: Page,
): Promise<{ local: [string, string][]; session: [string, string][] }> {
  // The permitted entries are the tab's sign-in session (`sb-spreadline-<tab>-auth-token`) and the random
  // tab id that names it (`spreadline.tab.v1`); everything else proves case data stays out of browser storage.
  return page.evaluate(() => ({
    local: Object.entries(localStorage),
    session: Object.entries(sessionStorage).filter(
      ([key]) => !/^sb-.+-auth-token$/.test(key) && key !== "spreadline.tab.v1",
    ),
  }));
}
