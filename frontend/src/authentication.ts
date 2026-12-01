/** Account sessions. Requests are bound to one API origin and carry the account's current access token,
 * read per request so a background token refresh never interrupts work in flight. */
import { clearSelectionHints, pageJournal } from "./memoryStorage";

export type Account = { userId: string; email: string | null };
/** Returns the current access token, or null when the account session has ended. */
export type TokenSource = () => Promise<string | null>;
/** Tries once to renew the session after the API rejected it; resolves whether that worked. */
export type SessionRenewal = () => Promise<boolean>;
type Session = Account & {
  origin: string;
  controller: AbortController;
  token: TokenSource;
  renew: SessionRenewal;
};
type AccessState = {
  connected: boolean;
  message: string;
  userId: string | null;
  email: string | null;
};

const listeners = new Set<() => void>();
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
let session: Session | null = null;
let journalOwner: string | null = null;
let state: AccessState = {
  connected: false,
  message: "",
  userId: null,
  email: null,
};
export const REQUEST_TIMEOUT_MS = 30_000;
export const SESSION_ENDED =
  "Your session ended. Sign in again to review or retry pending work.";

function apiUrl(base: string, request = false): URL {
  const url = new URL(base);
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if (
    url.username ||
    url.password ||
    (!request && url.search) ||
    url.hash ||
    (url.protocol !== "https:" && !(url.protocol === "http:" && loopback))
  )
    throw new Error(
      "Use an HTTPS API URL, or HTTP on loopback, without credentials or query parameters.",
    );
  return url;
}
function publish(message = ""): void {
  state = {
    connected: session !== null,
    message,
    userId: session?.userId ?? null,
    email: session?.email ?? null,
  };
  for (const listener of listeners) listener();
}
export function subscribeAuthentication(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
export const authenticationState = (): AccessState => state;

/** Opens (or keeps) the workspace for one account. Re-signing in as the same account keeps
 * in-flight requests and pending-save tracking; a different account starts from a clean page journal. */
export function setAccountSession(
  account: Account,
  base: string,
  token: TokenSource,
  renew: SessionRenewal = async () => false,
): void {
  if (!UUID.test(account.userId))
    throw new Error("The sign-in service returned an invalid account.");
  const origin = apiUrl(base).origin;
  if (session && session.userId === account.userId && session.origin === origin) {
    // Same account (for example a token refresh): update in place so requests in flight,
    // which hold this session object, are not treated as belonging to a changed session.
    session.email = account.email;
    session.token = token;
    session.renew = renew;
    publish();
    return;
  }
  session?.controller.abort();
  if (journalOwner !== null && journalOwner !== account.userId)
    pageJournal.clear();
  journalOwner = account.userId;
  session = {
    ...account,
    origin,
    controller: new AbortController(),
    token,
    renew,
  };
  publish();
}

/** Signs this page out: cancels every request in flight. A pending save stays tracked for the same
 * account to review after signing back in. */
export function clearAccountSession(message = ""): void {
  session?.controller.abort();
  session = null;
  clearSelectionHints();
  publish(message);
}

export async function authenticatedFetch(
  url: string,
  init: RequestInit,
  transport: typeof fetch = fetch,
): Promise<Response> {
  const current = session;
  if (!current) throw new Error("Sign in before sending requests.");
  const target = apiUrl(url, true);
  if (target.origin !== current.origin)
    throw new Error("The API origin changed. Sign in again before sending requests.");
  const headers = new Headers(init.headers);
  if (headers.has("Authorization"))
    throw new Error("Caller-supplied authorization is not accepted.");
  const token = await current.token();
  if (current !== session || current.controller.signal.aborted)
    throw new Error("The account session changed; review any pending write before retrying.");
  if (!token) {
    clearAccountSession(SESSION_ENDED);
    throw new Error(SESSION_ENDED);
  }
  headers.set("Authorization", `Bearer ${token}`);
  const signals = [
    current.controller.signal,
    AbortSignal.timeout(REQUEST_TIMEOUT_MS),
  ];
  if (init.signal) signals.push(init.signal);
  const response = await transport(url, {
    ...init,
    headers,
    signal: AbortSignal.any(signals),
    redirect: "error",
    credentials: "omit",
    cache: "no-store",
    referrerPolicy: "no-referrer",
  });
  if (current !== session || current.controller.signal.aborted) {
    await response.body?.cancel().catch(() => {});
    throw new Error(
      "The account session changed; review any pending write before retrying.",
    );
  }
  if (response.status === 401) {
    // Never resend automatically: renew once so the person can retry the exact write themselves.
    const renewed = await current.renew().catch(() => false);
    if (!renewed && current === session) clearAccountSession(SESSION_ENDED);
  }
  return response;
}

/** Confirms the API accepts this access token before the workspace opens. */
export async function confirmApiAccess(
  token: string,
  base: string,
  signal: AbortSignal,
): Promise<string> {
  const target = apiUrl(base);
  target.pathname = target.pathname.replace(/\/$/, "") + "/me";
  let response: Response;
  try {
    response = await fetch(target.href, {
      headers: { Authorization: `Bearer ${token}` },
      signal: AbortSignal.any([signal, AbortSignal.timeout(REQUEST_TIMEOUT_MS)]),
      redirect: "error",
      credentials: "omit",
      cache: "no-store",
      referrerPolicy: "no-referrer",
    });
  } catch {
    if (signal.aborted) throw new Error("Sign-in cancelled.");
    throw new Error(
      "Could not reach the workspace server. Check your connection, then try again.",
    );
  }
  if (signal.aborted) throw new Error("Sign-in cancelled.");
  if (response.status === 401)
    throw new Error("The workspace server did not accept this session. Sign in again.");
  if (response.status === 503)
    throw new Error(
      "The workspace server cannot check sign-ins right now. Try again in a minute.",
    );
  let body: unknown = null;
  if (response.ok && response.headers.get("Content-Type")?.includes("application/json"))
    body = await response.json().catch(() => null);
  else await response.body?.cancel().catch(() => {});
  const userId =
    body && typeof body === "object" && "user_id" in body
      ? (body as { user_id: unknown }).user_id
      : null;
  if (typeof userId !== "string" || !UUID.test(userId))
    throw new Error(`The workspace server could not confirm sign-in (${response.status}).`);
  return userId;
}
