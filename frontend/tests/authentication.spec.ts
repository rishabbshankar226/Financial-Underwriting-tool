import { test, expect, type Browser, type Page, type Request } from "@playwright/test";
import { randomUUID } from "node:crypto";
import { browserWorkspaceValues, readWorkspaceMemory } from "./workspaceMemory";
import { guardPendingWrite, RECOVERY_KEY } from "../src/caseRecovery";
import { localSupabase } from "./localSupabase";
import {
  OTHER_ACCOUNT,
  TEST_ACCOUNT,
  TEST_API_ORIGIN,
  connectWorkspace,
  disconnect,
  enterWorkspace,
  moreAction,
  openCaseBrowser,
  signIn,
} from "./testCredentials";

const signInButton = (page: Page) => page.getByRole("button", { name: "Sign in", exact: true });
const financialViews = (page: Page) => page.locator(".decision, .savedContext, .memo");

function apiRequest(request: Request): boolean {
  return new URL(request.url()).origin === TEST_API_ORIGIN;
}

/** The newest email Mailpit captured for `address`, as plain text. */
async function latestEmail(address: string): Promise<string> {
  const mailpit = localSupabase().mailpitUrl;
  let text = "";
  await expect
    .poll(async () => {
      const search = await fetch(`${mailpit}/api/v1/search?query=${encodeURIComponent(`to:"${address}"`)}`);
      const found = (await search.json()) as { messages?: { ID: string }[] };
      if (!found.messages?.length) return "";
      const message = await fetch(`${mailpit}/api/v1/message/${found.messages[0].ID}`);
      text = ((await message.json()) as { Text?: string; HTML?: string }).Text ?? "";
      return text;
    }, { timeout: 20_000 })
    .not.toBe("");
  return text;
}

function linkIn(email: string): string {
  const link = email.match(/https?:\/\/\S+\/auth\/v1\/verify\?\S+/)?.[0];
  if (!link) throw new Error("Expected an auth link in the email");
  return link.replace(/[)\]>]+$/, "").replaceAll("&amp;", "&");
}

/** Opens an email link the way a person would: in a brand-new browser context (empty tab storage). */
async function openLinkInNewContext(browser: Browser, link: string): Promise<Page> {
  const context = await browser.newContext({ baseURL: "http://127.0.0.1:5173" });
  const page = await context.newPage();
  await page.goto(link);
  return page;
}

test("anonymous entry sends no financial or storage requests", async ({ page }) => {
  const requests: string[] = [];
  page.on("request", (request) => {
    if (apiRequest(request)) requests.push(request.url());
  });
  await page.goto("/");
  await expect(page.getByLabel("Email", { exact: true })).toBeVisible();
  await page.waitForLoadState("networkidle");
  expect(requests).toEqual([]);
  await expect(financialViews(page)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Save case", exact: true })).toHaveCount(0);
});

test("a wrong password keeps the workspace closed and permits correction", async ({ page }) => {
  const requests: string[] = [];
  page.on("request", (request) => {
    if (apiRequest(request)) requests.push(new URL(request.url()).pathname);
  });
  await page.goto("/");
  await signIn(page, { email: TEST_ACCOUNT.email, password: "not-the-right-password" });
  await expect(page.getByRole("alert")).toHaveText("Email or password is incorrect.");
  await expect(signInButton(page)).toBeEnabled();
  await expect(page.getByLabel("Password", { exact: true })).toHaveValue("");
  await expect(financialViews(page)).toHaveCount(0);
  expect(requests).toEqual([]);
  await connectWorkspace(page);
  await expect(page.locator(".decision strong")).toHaveText("APPROVE");
  expect(requests[0]).toBe("/me");
});

test("signing in authorizes only API calls; a reload keeps the session and a new tab does not", async ({ page, context }) => {
  const requests: Request[] = [];
  page.on("request", (request) => requests.push(request));
  await page.goto("/");
  await expect(page.getByLabel("Password", { exact: true })).toHaveAttribute("type", "password");
  await connectWorkspace(page);
  await expect(page.locator(".decision strong")).toHaveText("APPROVE");
  await page.waitForLoadState("networkidle");
  const authenticated = requests.filter(apiRequest);
  expect(authenticated.length).toBeGreaterThanOrEqual(2);
  for (const request of authenticated) {
    expect(request.headers().authorization).toMatch(/^Bearer [A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
    expect(request.url()).not.toContain("Bearer");
  }
  for (const request of requests.filter((request) => !apiRequest(request) && !request.url().includes(":54321/"))) {
    expect(request.headers().authorization).toBeUndefined();
  }
  expect(page.url()).not.toMatch(/token|password/i);
  expect(await browserWorkspaceValues(page)).toEqual({ local: [], session: [] });
  expect((await page.request.get(`${TEST_API_ORIGIN}/me`)).status()).toBe(401);
  await page.reload();
  await enterWorkspace(page);
  await expect(page.locator(".decision strong")).toHaveText("APPROVE");
  await expect(page.locator(".sessionStatus")).toContainText(TEST_ACCOUNT.email);
  const otherTab = await context.newPage();
  await otherTab.goto("/");
  await expect(otherTab.getByLabel("Email", { exact: true })).toBeVisible();
  await expect(financialViews(otherTab)).toHaveCount(0);
});

test("sign-out removes financial views and a delayed response cannot restore them", async ({ page }) => {
  await page.goto("/");
  await connectWorkspace(page);
  await expect(page.locator(".decision strong")).toHaveText("APPROVE");
  let release!: () => void, entered!: () => void, finished!: () => void;
  const held = new Promise<void>((resolve) => (release = resolve));
  const started = new Promise<void>((resolve) => (entered = resolve));
  const completed = new Promise<void>((resolve) => (finished = resolve));
  await page.route("**/commercial/assessment", async (route) => {
    const response = await route.fetch();
    entered();
    await held;
    await route.fulfill({ response }).catch(() => {});
    finished();
  });
  await moreAction(page, "example");
  await started;
  await disconnect(page);
  await expect(page.getByLabel("Password", { exact: true })).toHaveValue("");
  await expect(financialViews(page)).toHaveCount(0);
  release();
  await completed;
  await page.waitForLoadState("networkidle");
  await expect(signInButton(page)).toBeEnabled();
  await expect(financialViews(page)).toHaveCount(0);
  await page.reload();
  await expect(page.getByLabel("Email", { exact: true })).toBeVisible();
  await expect(financialViews(page)).toHaveCount(0);
});

test("sign-out preserves a pending command and key until an explicit retry by the same account", async ({ page }) => {
  await page.goto("/");
  await connectWorkspace(page);
  await expect(page.locator(".decision strong")).toHaveText("APPROVE");
  let body = "", key = "", caseId = "", writes = 0;
  page.on("request", (request) => {
    if (apiRequest(request) && request.method() === "POST" && new URL(request.url()).pathname === "/cases") writes++;
  });
  let release!: () => void, entered!: () => void, finished!: () => void;
  const held = new Promise<void>((resolve) => (release = resolve));
  const committed = new Promise<void>((resolve) => (entered = resolve));
  const completed = new Promise<void>((resolve) => (finished = resolve));
  await page.route("**/cases", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    body = route.request().postData()!;
    key = route.request().headers()["idempotency-key"];
    const response = await route.fetch();
    const receipt: unknown = await response.json();
    if (!receipt || typeof receipt !== "object" || !("case_id" in receipt) || typeof receipt.case_id !== "string") {
      throw new Error("Expected a committed case receipt");
    }
    caseId = receipt.case_id;
    entered();
    await held;
    await route.fulfill({ response }).catch(() => {});
    finished();
  });
  await page.getByRole("button", { name: "Save case", exact: true }).click();
  await page.getByLabel("Save rationale").fill("Synthetic sign-out after commit");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await committed;
  const journal = await readWorkspaceMemory(page, RECOVERY_KEY);
  expect(journal).not.toBeNull();
  if (!journal) throw new Error("Pending write must be journaled before transport");
  const operation = guardPendingWrite(JSON.parse(journal), TEST_API_ORIGIN);
  expect(operation.body).toBe(body);
  expect(operation.id).toBe(key);
  await disconnect(page);
  await expect(financialViews(page)).toHaveCount(0);
  release();
  await completed;
  expect(await readWorkspaceMemory(page, RECOVERY_KEY)).toBe(journal);
  await page.unroute("**/cases");
  await connectWorkspace(page);
  await expect(page.getByRole("button", { name: "Retry exact write", exact: true })).toBeEnabled();
  await page.waitForLoadState("networkidle");
  expect(writes).toBe(1);
  expect(await browserWorkspaceValues(page)).toEqual({ local: [], session: [] });
  const retry = page.waitForRequest(
    (request) => apiRequest(request) && request.method() === "POST" && new URL(request.url()).pathname === "/cases",
  );
  const replayed = page.waitForResponse(
    (response) => response.request().method() === "POST" && new URL(response.url()).pathname === "/cases",
  );
  await page.getByRole("button", { name: "Retry exact write", exact: true }).click();
  const sent = await retry;
  expect(sent.postData()).toBe(body);
  expect(sent.headers()["idempotency-key"]).toBe(key);
  expect((await replayed).headers()["idempotency-replayed"]).toBe("true");
  await expect(page.locator(".savedContext")).toContainText(caseId);
  expect(writes).toBe(2);
  expect(await readWorkspaceMemory(page, RECOVERY_KEY)).toBeNull();
});

test("another account in the same tab sees neither the pending save nor the saved case", async ({ page }) => {
  await page.goto("/");
  await connectWorkspace(page);
  await expect(page.locator(".decision strong")).toHaveText("APPROVE");
  let caseId = "";
  await page.route("**/cases", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    caseId = (await (await route.fetch()).json()).case_id;
    await route.abort("failed");
  });
  await page.getByRole("button", { name: "Save case", exact: true }).click();
  await page.getByLabel("Save rationale").fill("Account A's unconfirmed save");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByRole("button", { name: "Retry exact write", exact: true })).toBeEnabled();
  await page.unroute("**/cases");
  await disconnect(page);
  await connectWorkspace(page, { account: OTHER_ACCOUNT, example: false });
  await expect(page.locator(".startScreen")).toBeVisible();
  await expect(page.getByRole("button", { name: "Retry exact write", exact: true })).toHaveCount(0);
  expect(await readWorkspaceMemory(page, RECOVERY_KEY)).toBeNull();
  await openCaseBrowser(page);
  await page.waitForLoadState("networkidle");
  await expect(page.locator(".caseRow").filter({ hasText: caseId })).toHaveCount(0);
  const direct = await page.evaluate(async ([origin, id]) => {
    const raw = Object.entries(sessionStorage).find(([key]) => /^sb-.+-auth-token$/.test(key))?.[1];
    const token = raw ? (JSON.parse(raw) as { access_token: string }).access_token : "";
    return (await fetch(`${origin}/cases/${id}`, { headers: { Authorization: `Bearer ${token}` } })).status;
  }, [TEST_API_ORIGIN, caseId]);
  expect(direct).toBe(404);
});

test("a full reload loses a pending command and opens no saved selection without an explicit choice", async ({ page }) => {
  await page.goto("/");
  await connectWorkspace(page);
  await expect(page.locator(".decision strong")).toHaveText("APPROVE");
  let caseId = "", writes = 0;
  page.on("request", (request) => {
    if (
      apiRequest(request) &&
      request.method() === "POST" &&
      /^\/cases(?:$|\/[^/]+\/revisions$|\/[^/]+\/revisions\/[^/]+\/scenario-comparisons$)/.test(new URL(request.url()).pathname)
    )
      writes++;
  });
  await page.route("**/cases", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    const receipt = await (await route.fetch()).json();
    caseId = receipt.case_id;
    await route.abort("failed");
  });
  await page.getByRole("button", { name: "Save case", exact: true }).click();
  await page.getByLabel("Save rationale").fill("Synthetic unconfirmed command before reload");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.getByRole("button", { name: "Retry exact write", exact: true })).toBeEnabled();
  expect(await readWorkspaceMemory(page, RECOVERY_KEY)).not.toBeNull();
  await page.unroute("**/cases");
  await page.reload();
  await enterWorkspace(page, { example: false });
  expect(await readWorkspaceMemory(page, RECOVERY_KEY)).toBeNull();
  await expect(page.locator(".startScreen")).toBeVisible();
  await expect(page.locator(".savedContext")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Retry exact write", exact: true })).toHaveCount(0);
  await page.waitForLoadState("networkidle");
  expect(writes).toBe(1);
  expect(await browserWorkspaceValues(page)).toEqual({ local: [], session: [] });
  await openCaseBrowser(page);
  await page.locator(".caseRow").filter({ hasText: caseId }).getByRole("button", { name: /^Open / }).click();
  await expect(page.locator(".savedContext")).toContainText("Revision 1");
  await expect(page.locator(".savedContext")).toContainText(caseId);
  expect(writes).toBe(1);
});

test("sign-up requires the emailed confirmation, which works when opened in a new browser", async ({ page, browser }) => {
  const email = `new-${randomUUID().slice(0, 8)}@spreadline.test`;
  const password = "synthetic-new-account-2026";
  await page.goto("/");
  await page.getByRole("button", { name: "Create an account", exact: true }).click();
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel("New password", { exact: true }).fill(password);
  await page.getByLabel("Confirm new password", { exact: true }).fill("a-different-password");
  await page.getByRole("button", { name: "Create account", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("The two passwords do not match.");
  await page.getByLabel("New password", { exact: true }).fill(password);
  await page.getByLabel("Confirm new password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Create account", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Check your email" })).toBeVisible();
  await page.getByRole("button", { name: "Back to sign in", exact: true }).click();
  await signIn(page, { email, password });
  await expect(page.getByRole("alert")).toContainText("Confirm your email first");
  await expect(financialViews(page)).toHaveCount(0);

  const confirmed = await openLinkInNewContext(browser, linkIn(await latestEmail(email)));
  await enterWorkspace(confirmed, { example: false });
  await expect(confirmed.locator(".startScreen")).toBeVisible();
  await expect(confirmed.locator(".sessionStatus")).toContainText(email);
  expect(confirmed.url()).not.toContain("access_token");
  await confirmed.context().close();
});

test("a password reset link opened in a new browser sets a new password", async ({ page, browser }) => {
  const email = `reset-${randomUUID().slice(0, 8)}@spreadline.test`;
  const supabase = localSupabase();
  const admin = { apikey: supabase.serviceRoleKey, Authorization: `Bearer ${supabase.serviceRoleKey}` };
  const created = await fetch(`${supabase.apiUrl}/auth/v1/admin/users`, {
    method: "POST",
    headers: { ...admin, "Content-Type": "application/json" },
    body: JSON.stringify({ email, password: "synthetic-old-password-1", email_confirm: true }),
  });
  expect(created.ok).toBe(true);
  await page.goto("/");
  await page.getByRole("button", { name: "Forgot password?", exact: true }).click();
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByRole("button", { name: "Send reset link", exact: true }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Check your email" })).toBeVisible();

  const reset = await openLinkInNewContext(browser, linkIn(await latestEmail(email)));
  await expect(reset.getByRole("heading", { level: 1, name: "Choose a new password" })).toBeVisible();
  await expect(financialViews(reset)).toHaveCount(0);
  await reset.getByLabel("New password", { exact: true }).fill("synthetic-new-password-2");
  await reset.getByLabel("Confirm new password", { exact: true }).fill("synthetic-new-password-2");
  await reset.getByRole("button", { name: "Save new password", exact: true }).click();
  await enterWorkspace(reset, { example: false });
  await expect(reset.locator(".startScreen")).toBeVisible();
  await reset.context().close();

  await page.getByRole("button", { name: "Back to sign in", exact: true }).click();
  await signIn(page, { email, password: "synthetic-old-password-1" });
  await expect(page.getByRole("alert")).toHaveText("Email or password is incorrect.");
  await signIn(page, { email, password: "synthetic-new-password-2" });
  await enterWorkspace(page, { example: false });
  await expect(page.locator(".startScreen")).toBeVisible();
});

test("an expired or reused email link explains what to do", async ({ page }) => {
  await page.goto("/#error=access_denied&error_code=otp_expired&error_description=Email+link+is+invalid+or+has+expired");
  await expect(page.getByRole("alert")).toContainText("expired or was already used");
  expect(page.url()).not.toContain("error");
});

test("signing in or out in one tab never changes another tab", async ({ context }) => {
  const first = await context.newPage();
  await first.goto("/");
  await expect(first.getByLabel("Email", { exact: true })).toBeVisible();
  const second = await context.newPage();
  await second.goto("/");
  await connectWorkspace(second, { example: false });
  await expect(second.locator(".startScreen")).toBeVisible();
  // Another tab's sign-in must not open this tab's workspace (it would hold no stored session).
  await first.waitForTimeout(1500);
  await expect(first.getByLabel("Email", { exact: true })).toBeVisible();
  await expect(first.locator(".startScreen")).toHaveCount(0);

  await connectWorkspace(first, { example: false });
  await disconnect(second);
  await expect(second.getByLabel("Email", { exact: true })).toBeVisible();
  // Signing out in the other tab leaves this tab signed in and able to use its own session.
  await first.waitForTimeout(1500);
  await expect(first.locator(".startScreen")).toBeVisible();
  await first.getByRole("button", { name: "Try the example case", exact: true }).click();
  await expect(first.locator(".decision strong")).toHaveText("APPROVE");
  await first.reload();
  await enterWorkspace(first, { example: false });
  await expect(first.locator(".sessionStatus")).toContainText(TEST_ACCOUNT.email);
});
