/** The browser's Supabase Auth client, created on first use so Node-side tests never touch `window`. */
import { createClient, type SupabaseClient } from "@supabase/supabase-js";

export type SupabaseConfig = { url: string; publishableKey: string };

export function supabaseConfig(): SupabaseConfig | null {
  const url = import.meta.env?.VITE_SUPABASE_URL?.replace(/\/$/, "");
  const publishableKey = import.meta.env?.VITE_SUPABASE_PUBLISHABLE_KEY;
  return url && publishableKey ? { url, publishableKey } : null;
}

let client: SupabaseClient | null = null;

export function supabase(): SupabaseClient {
  if (client) return client;
  const config = supabaseConfig();
  if (!config)
    throw new Error(
      "Sign-in is not configured for this build. Set VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY.",
    );
  client = createClient(config.url, config.publishableKey, {
    auth: {
      // One sign-in per tab: reloads keep it, closing the tab ends it.
      storage: window.sessionStorage,
      persistSession: true,
      autoRefreshToken: true,
      // Confirmation and reset links return with the session in the URL fragment, so they work in any tab.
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
