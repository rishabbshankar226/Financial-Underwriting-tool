import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

/** Connection details of the local Supabase stack (`supabase start` from the repository root). */
export type LocalSupabase = {
  apiUrl: string;
  publishableKey: string;
  serviceRoleKey: string;
  dbUrl: string;
  mailpitUrl: string;
};

export const SUPABASE_CLI = "supabase@2.122.1";
export const REPOSITORY_ROOT = fileURLToPath(new URL("../..", import.meta.url));
export const SESSIONS_FILE = fileURLToPath(new URL("./.auth/sessions.json", import.meta.url));

let cached: LocalSupabase | null = null;

export function localSupabase(): LocalSupabase {
  if (cached) return cached;
  const fromEnvironment = process.env.SPREADLINE_E2E_SUPABASE;
  let status: Record<string, string>;
  try {
    status = JSON.parse(
      fromEnvironment ??
        execFileSync("npx", ["-y", SUPABASE_CLI, "status", "-o", "json"], {
          cwd: REPOSITORY_ROOT,
          encoding: "utf8",
          stdio: ["ignore", "pipe", "ignore"],
        }),
    ) as Record<string, string>;
  } catch {
    throw new Error(
      `Browser tests need the local Supabase stack. From the repository root run: npx -y ${SUPABASE_CLI} start`,
    );
  }
  cached = {
    apiUrl: status.API_URL,
    publishableKey: status.PUBLISHABLE_KEY,
    serviceRoleKey: status.SERVICE_ROLE_KEY,
    dbUrl: status.DB_URL,
    mailpitUrl: status.MAILPIT_URL ?? status.INBUCKET_URL,
  };
  // Workers and web servers reuse this instead of calling the CLI again.
  process.env.SPREADLINE_E2E_SUPABASE = JSON.stringify(status);
  return cached;
}

export type StoredSession = { userId: string; email: string; accessToken: string };

export function storedSessions(): { a: StoredSession; b: StoredSession } {
  return JSON.parse(readFileSync(SESSIONS_FILE, "utf8")) as { a: StoredSession; b: StoredSession };
}
