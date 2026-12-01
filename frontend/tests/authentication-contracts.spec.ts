import { test, expect } from "@playwright/test";
import { readFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { apiBase } from "../src/api";
import { actor } from "../src/caseContracts";
import {
  authenticatedFetch,
  authenticationState,
  clearAccountSession,
  setAccountSession,
} from "../src/authentication";
import { guardOperation, RECOVERY_KEY } from "../src/caseRecovery";
import { pageJournal } from "../src/memoryStorage";
import { SavedWriteController } from "../src/useSavedWrite";
import { TEST_API_ORIGIN } from "./testCredentials";

const USER_A = "0a0a0a0a-0000-4000-8000-00000000000a";
const USER_B = "0b0b0b0b-0000-4000-8000-00000000000b";
const TOKEN = "header.payload-for-account-a.signature";
const tokens = (value: string | null = TOKEN) => async () => value;

function signIn(userId = USER_A, base = TEST_API_ORIGIN, token = tokens(), renew = async () => false): void {
  setAccountSession({ userId, email: `${userId.slice(0, 8)}@example.test` }, base, token, renew);
}

test.beforeEach(() => {
  clearAccountSession();
  pageJournal.clear();
});
test.afterEach(() => clearAccountSession());

test("sessions require a canonical account id from the sign-in service", () => {
  for (const userId of ["", "not-a-uuid", USER_A.toUpperCase(), USER_A + "\n"]) {
    expect(() => signIn(userId)).toThrow();
    expect(authenticationState().connected).toBe(false);
  }
  signIn();
  expect(authenticationState()).toMatchObject({ connected: true, userId: USER_A });
});

test("recorded actors require the complete ASCII identifier", () => {
  expect(actor("configured.operator:1")).toBe(true);
  expect(actor(USER_A)).toBe(true);
  expect(actor("prototype-demo-unverified")).toBe(true);
  for (const suffix of ["\n", "\r", "\r\n", " ", " "]) {
    expect(actor("configured.operator:1" + suffix)).toBe(false);
  }
});

test("same-origin GET preserves pagination query parameters", async () => {
  signIn();
  let target = "";
  const url = `${TEST_API_ORIGIN}/cases?limit=25&after=original%2Fcursor`;
  await authenticatedFetch(url, {}, async (input) => {
    target = String(input);
    return new Response("{}");
  });
  expect(target).toBe(url);
});

test("signed-out requests and changed origins never reach the caller transport", async () => {
  let calls = 0;
  const transport: typeof fetch = async () => {
    calls++;
    return new Response("{}");
  };
  await expect(authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, transport)).rejects.toThrow("Sign in");
  expect(calls).toBe(0);
  signIn();
  for (const url of [
    "https://untrusted.example/cases",
    "http://127.0.0.1:8001/cases",
    "http://localhost:8000/cases",
    "http://127.0.0.1:8000@untrusted.example/cases",
  ]) {
    await expect(authenticatedFetch(url, {}, transport)).rejects.toThrow();
  }
  expect(calls).toBe(0);
});

test("API configuration rejects embedded credentials, query parameters and insecure remote URLs", () => {
  for (const url of [
    "https://user:password@api.example",
    "https://api.example/?token=secret",
    "https://api.example/#secret",
    "http://untrusted.example",
  ]) {
    expect(() => signIn(USER_A, url)).toThrow();
    expect(authenticationState().connected).toBe(false);
  }
});

test("authorized transport carries the current access token and disables redirect, cookie and cache credentials", async () => {
  signIn();
  const body = '{"amount":"9007199254740993.015"}  ';
  const sent: RequestInit[] = [];
  await authenticatedFetch(
    `${TEST_API_ORIGIN}/cases`,
    {
      method: "POST",
      body,
      headers: { "Idempotency-Key": "exact-key", "Content-Type": "application/json" },
      credentials: "include",
      redirect: "follow",
    },
    async (_input, init) => {
      sent.push(init!);
      return new Response("{}");
    },
  );
  expect(sent).toHaveLength(1);
  expect(sent[0].body).toBe(body);
  const headers = new Headers(sent[0].headers);
  expect(headers.get("Authorization")).toBe(`Bearer ${TOKEN}`);
  expect(headers.get("Idempotency-Key")).toBe("exact-key");
  expect(sent[0].redirect).toBe("error");
  expect(sent[0].credentials).toBe("omit");
  expect(sent[0].cache).toBe("no-store");
  expect(sent[0].referrerPolicy).toBe("no-referrer");
});

test("a refreshed token is used by the next request without interrupting one in flight", async () => {
  let current = "first.access.token";
  signIn(USER_A, TEST_API_ORIGIN, async () => current);
  let release!: (response: Response) => void;
  let signal: AbortSignal | undefined;
  const seen: string[] = [];
  const inFlight = authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async (_input, init) => {
    seen.push(new Headers(init?.headers).get("Authorization")!);
    signal = init?.signal ?? undefined;
    return await new Promise<Response>((resolve) => (release = resolve));
  });
  await expect.poll(() => seen.length).toBe(1);
  current = "second.access.token";
  signIn(USER_A, TEST_API_ORIGIN, async () => current); // TOKEN_REFRESHED for the same account
  expect(signal?.aborted).toBe(false);
  release(new Response("{}"));
  expect((await inFlight).status).toBe(200);
  await authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async (_input, init) => {
    seen.push(new Headers(init?.headers).get("Authorization")!);
    return new Response("{}");
  });
  expect(seen).toEqual(["Bearer first.access.token", "Bearer second.access.token"]);
});

test("caller authorization cannot override the account token", async () => {
  signIn();
  let calls = 0;
  await expect(
    authenticatedFetch(
      `${TEST_API_ORIGIN}/cases`,
      { headers: { authorization: "Bearer caller-controlled-value" } },
      async () => {
        calls++;
        return new Response("{}");
      },
    ),
  ).rejects.toThrow("authorization");
  expect(calls).toBe(0);
});

test("an ended session signs out before any request is sent", async () => {
  signIn(USER_A, TEST_API_ORIGIN, tokens(null));
  let calls = 0;
  await expect(
    authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async () => {
      calls++;
      return new Response("{}");
    }),
  ).rejects.toThrow("session ended");
  expect(calls).toBe(0);
  expect(authenticationState().connected).toBe(false);
});

test("a rejected session renews once and is never resent automatically", async () => {
  let renewals = 0;
  signIn(USER_A, TEST_API_ORIGIN, tokens(), async () => {
    renewals++;
    return true;
  });
  let calls = 0;
  const rejected = await authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async () => {
    calls++;
    return new Response("{}", { status: 401 });
  });
  expect(rejected.status).toBe(401);
  expect(calls).toBe(1);
  expect(renewals).toBe(1);
  expect(authenticationState().connected).toBe(true);
});

test("a rejected session that cannot renew signs out before another request can be sent", async () => {
  signIn();
  const rejected = await authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async () => new Response("{}", { status: 401 }));
  expect(rejected.status).toBe(401);
  expect(authenticationState().connected).toBe(false);
  expect(authenticationState().message).toContain("Sign in again");
  let calls = 0;
  await expect(
    authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async () => {
      calls++;
      return new Response("{}");
    }),
  ).rejects.toThrow("Sign in");
  expect(calls).toBe(0);
});

test("sign-out aborts an active transport and rejects a later stale response", async () => {
  signIn();
  let release!: (response: Response) => void;
  let signal: AbortSignal | null = null;
  const pending = authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async (_input, init) => {
    signal = init?.signal ?? null;
    return await new Promise<Response>((resolve) => (release = resolve));
  });
  await expect.poll(() => signal).not.toBeNull();
  clearAccountSession();
  expect((signal as AbortSignal | null)?.aborted).toBe(true);
  release(new Response("{}"));
  await expect(pending).rejects.toThrow("session changed");
  expect(authenticationState().connected).toBe(false);
});

test("pending-save tracking survives signing back in as the same account but not a different one", () => {
  signIn(USER_A);
  pageJournal.setItem(`${TEST_API_ORIGIN}:spreadline.pending-write.v1`, "{\"pending\":true}");
  pageJournal.setItem(`${TEST_API_ORIGIN}:spreadline.selected-case.v1`, "hint");
  clearAccountSession();
  expect(pageJournal.getItem(`${TEST_API_ORIGIN}:spreadline.pending-write.v1`)).not.toBeNull();
  expect(pageJournal.getItem(`${TEST_API_ORIGIN}:spreadline.selected-case.v1`)).toBeNull();
  signIn(USER_A);
  expect(pageJournal.getItem(`${TEST_API_ORIGIN}:spreadline.pending-write.v1`)).not.toBeNull();
  clearAccountSession();
  signIn(USER_B);
  expect(pageJournal.length).toBe(0);
});

test("switching accounts without signing out aborts the previous account's requests", async () => {
  signIn(USER_A);
  let signal: AbortSignal | null = null;
  const pending = authenticatedFetch(`${TEST_API_ORIGIN}/cases`, {}, async (_input, init) => {
    signal = init?.signal ?? null;
    return await new Promise<Response>((_resolve, reject) =>
      init?.signal?.addEventListener("abort", () => reject(init.signal?.reason), { once: true }),
    );
  });
  await expect.poll(() => signal).not.toBeNull();
  signIn(USER_B);
  expect((signal as AbortSignal | null)?.aborted).toBe(true);
  await expect(pending).rejects.toThrow();
  expect(authenticationState().userId).toBe(USER_B);
});

function memoryStorage(): Storage {
  const values = new Map<string, string>();
  return {
    get length() {
      return values.size;
    },
    clear: () => values.clear(),
    getItem: (key) => values.get(key) ?? null,
    key: (index) => [...values.keys()][index] ?? null,
    removeItem: (key) => {
      values.delete(key);
    },
    setItem: (key, value) => {
      values.set(key, value);
    },
  };
}

for (const interruption of ["timeout", "cancel", "sign-out"] as const) {
  test(`${interruption} leaves the exact pending command and key available for explicit retry`, async () => {
    const input: unknown = JSON.parse(
      readFileSync(new URL("../../backend/fixtures/alpine_dated_v2.json", import.meta.url), "utf8"),
    );
    const operation = guardOperation({
      version: "case-write-v1",
      kind: "create",
      id: randomUUID(),
      apiBase,
      body: JSON.stringify({ input, rationale: "Synthetic interrupted authenticated write" }),
    });
    const deadline = new AbortController(),
      timeout = AbortSignal.timeout,
      deadlines: number[] = [];
    AbortSignal.timeout = (milliseconds) => {
      deadlines.push(milliseconds);
      return deadline.signal;
    };
    signIn(USER_A, apiBase);
    const storage = memoryStorage();
    let calls = 0,
      sent = "",
      key: string | null = null;
    const controller = new SavedWriteController(storage, async (_input, init) => {
      calls++;
      sent = String(init?.body);
      key = new Headers(init?.headers).get("Idempotency-Key");
      const signal = init?.signal;
      if (!signal) throw new Error("Authenticated writes require a bounded abort signal");
      return await new Promise<Response>((_resolve, reject) => {
        if (signal.aborted) reject(signal.reason);
        else signal.addEventListener("abort", () => reject(signal.reason), { once: true });
      });
    });
    try {
      const pending = controller.start(operation);
      const journal = storage.getItem(RECOVERY_KEY);
      expect(journal).not.toBeNull();
      await expect.poll(() => calls).toBe(1);
      if (interruption === "timeout") deadline.abort(new DOMException("Synthetic request deadline", "TimeoutError"));
      else if (interruption === "cancel") controller.abort();
      else clearAccountSession();
      await expect(pending).rejects.toMatchObject({ certain: false });
      expect(deadlines).toEqual([30_000]);
      expect(calls).toBe(1);
      expect(sent).toBe(operation.body);
      expect(key).toBe(operation.id);
      expect(controller.snapshot().inFlight).toBe(false);
      expect(controller.snapshot().operation).toEqual(operation);
      expect(storage.getItem(RECOVERY_KEY)).toBe(journal);
      expect(journal).not.toContain(TOKEN);
    } finally {
      AbortSignal.timeout = timeout;
      controller.abort();
    }
  });
}
