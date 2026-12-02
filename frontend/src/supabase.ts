/** The browser's Supabase Auth client, created on first use so Node-side tests never touch `window`. */
import { createClient, type SupabaseClient } from "@supabase/supabase-js";
import { createMemoryStorage } from "./memoryStorage";

export type SupabaseConfig = { url: string; publishableKey: string };

export function supabaseConfig(): SupabaseConfig | null {
  const url = import.meta.env?.VITE_SUPABASE_URL?.replace(/\/$/, "");
  const publishableKey = import.meta.env?.VITE_SUPABASE_PUBLISHABLE_KEY;
  return url && publishableKey ? { url, publishableKey } : null;
}

const TAB_KEY = "spreadline.tab.v1";

/** This tab's session storage, or page memory when the browser refuses storage (then a reload signs out). */
function tabStorage(): Storage {
  try {
    const storage = window.sessionStorage;
    storage.setItem(`${TAB_KEY}.probe`, "1");
    storage.removeItem(`${TAB_KEY}.probe`);
    return storage;
  } catch {
    return createMemoryStorage();
  }
}

/** A random id for this tab that survives reloads. supabase-js names its storage entry and its cross-tab
 * BroadcastChannel after the storage key, so a per-tab key keeps every tab's sign-in separate: signing in
 * or out in one tab never changes another. */
function tabId(storage: Storage): string {
  const existing = storage.getItem(TAB_KEY);
  if (existing && /^[0-9a-f]{32}$/.test(existing)) return existing;
  const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
    byte.toString(16).padStart(2, "0"),
  ).join("");
  storage.setItem(TAB_KEY, id);
  return id;
}

let client: SupabaseClient | null = null;

export function supabase(): SupabaseClient {
  if (client) return client;
  const config = supabaseConfig();
  if (!config)
    throw new Error(
      "Sign-in is not configured for this build. Set VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY.",
    );
  const storage = tabStorage();
  client = createClient(config.url, config.publishableKey, {
    auth: {
      // One sign-in per tab: reloads keep it, closing the tab ends it.
      storage,
      storageKey: `sb-spreadline-${tabId(storage)}-auth-token`,
      persistSession: true,
      autoRefreshToken: true,
      // Confirmation and reset links return the session in the URL fragment, so they work in any tab.
      detectSessionInUrl: true,
      flowType: "implicit",
    },
  });
  return client;
}

/** Email links bring the person back here. */
export function returnUrl(): string {
  return `${window.location.origin}/`;
}
