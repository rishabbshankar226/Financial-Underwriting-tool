import { mkdirSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { localSupabase, SESSIONS_FILE, type StoredSession } from "./localSupabase";
import { OTHER_ACCOUNT, TEST_ACCOUNT, type TestAccount } from "./testCredentials";

/** Ensures the two confirmed local test accounts exist and stores fresh sessions for Node-side API calls. */
async function ensureAccount(account: TestAccount): Promise<StoredSession> {
  const supabase = localSupabase();
  const admin = { apikey: supabase.serviceRoleKey, Authorization: `Bearer ${supabase.serviceRoleKey}` };
  const created = await fetch(`${supabase.apiUrl}/auth/v1/admin/users`, {
    method: "POST",
    headers: { ...admin, "Content-Type": "application/json" },
    body: JSON.stringify({ email: account.email, password: account.password, email_confirm: true }),
  });
  if (!created.ok && created.status !== 422)
    throw new Error(`Could not create local test account ${account.email} (${created.status})`);
  const session = await fetch(`${supabase.apiUrl}/auth/v1/token?grant_type=password`, {
    method: "POST",
    headers: { apikey: supabase.publishableKey, "Content-Type": "application/json" },
    body: JSON.stringify({ email: account.email, password: account.password }),
  });
  if (!session.ok) throw new Error(`Could not sign in local test account ${account.email} (${session.status})`);
  const body = (await session.json()) as { access_token: string; user: { id: string } };
  return { userId: body.user.id, email: account.email, accessToken: body.access_token };
}

export default async function globalSetup(): Promise<void> {
  const sessions = { a: await ensureAccount(TEST_ACCOUNT), b: await ensureAccount(OTHER_ACCOUNT) };
  mkdirSync(dirname(SESSIONS_FILE), { recursive: true });
  writeFileSync(SESSIONS_FILE, JSON.stringify(sessions), { mode: 0o600 });
}
