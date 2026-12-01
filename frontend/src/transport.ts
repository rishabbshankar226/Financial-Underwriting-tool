import { authenticatedFetch } from "./authentication";
import { pageJournal, pagePreferences } from "./memoryStorage";
import { trackRequest } from "./requestActivity";

function resolveApiBase(): string {
  const configured = import.meta.env?.VITE_API_URL;
  if (configured) return configured.replace(/\/$/, "");
  if (typeof window !== "undefined" && !import.meta.env?.DEV) {
    return window.location.origin.replace(/\/$/, "");
  }
  return "http://localhost:8000";
}

export const apiBase = resolveApiBase();

export function dispatchRequest(
  path: string,
  init: RequestInit,
  network: typeof fetch,
): Promise<Response> {
  return trackRequest(() =>
    authenticatedFetch(`${apiBase}${path}`, init, network),
  );
}

export function workspaceStorage(): Storage | null {
  return pageJournal;
}

/** Display preferences live only until this page reloads. */
export function preferenceStorage(): Storage | null {
  return pagePreferences;
}
