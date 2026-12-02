import type { AuthError, Session } from "@supabase/supabase-js";
import { useEffect, useRef, useState, useSyncExternalStore } from "react";
import App from "./App";
import { apiBase } from "./api";
import {
  authenticationState,
  clearAccountSession,
  confirmApiAccess,
  setAccountSession,
  subscribeAuthentication,
} from "./authentication";
import { GateShowcase } from "./components/GateShowcase";
import { Deadline } from "./components/SessionStatus";
import { returnUrl, supabase, supabaseConfig } from "./supabase";

type Mode =
  | "signIn"
  | "signUp"
  | "checkEmail"
  | "forgot"
  | "resetSent"
  | "recovery";

const MIN_PASSWORD = 8;
const MAX_PASSWORD = 72;

const titles: Record<Mode, string> = {
  signIn: "Sign in",
  signUp: "Create your account",
  checkEmail: "Check your email",
  forgot: "Reset your password",
  resetSent: "Check your email",
  recovery: "Choose a new password",
};

function EmailIcon() {
  return (
    <svg
      className="gateInputIcon"
      viewBox="0 0 20 20"
      width="16"
      height="16"
      fill="none"
      aria-hidden="true"
    >
      <rect x="2.5" y="4.5" width="15" height="11" rx="2" stroke="currentColor" strokeWidth="1.5" />
      <path
        d="m3.5 6 6.5 4.75L16.5 6"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function LockIcon() {
  return (
    <svg
      className="gateInputIcon"
      viewBox="0 0 20 20"
      width="16"
      height="16"
      fill="none"
      aria-hidden="true"
    >
      <rect x="4" y="9" width="12" height="8" rx="2" stroke="currentColor" strokeWidth="1.5" />
      <path
        d="M7 9V6.5a3 3 0 0 1 6 0V9"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
      />
    </svg>
  );
}

function SubmitArrow() {
  return (
    <span className="gateSubmitIcon" aria-hidden="true">
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none">
        <path
          d="M3.5 8h9m0 0L9 4.5M12.5 8 9 11.5"
          stroke="currentColor"
          strokeWidth="1.6"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    </span>
  );
}

type ArrivalLink = { problem: string; recovery: boolean };
let arrival: ArrivalLink | null = null;

/** What the email link this page was opened from says, read once per page load (before supabase-js
 * consumes the fragment, and safe under StrictMode's repeated renders). A failed link (expired,
 * already used) returns its reason in the URL; a password-reset link carries `type=recovery`. */
function arrivalLink(): ArrivalLink {
  if (arrival) return arrival;
  if (typeof window === "undefined") return { problem: "", recovery: false };
  const fragment = new URLSearchParams(window.location.hash.replace(/^#/, ""));
  const query = new URLSearchParams(window.location.search);
  const reason = fragment.get("error_code") ?? query.get("error_code");
  const failed = Boolean(reason || fragment.get("error") || query.get("error"));
  if (failed) window.history.replaceState(null, "", window.location.pathname);
  arrival = {
    problem: !failed
      ? ""
      : reason === "otp_expired"
        ? "That email link has expired or was already used. Request a new one below."
        : "That email link could not be used. Request a new one below.",
    recovery: !failed && fragment.get("type") === "recovery",
  };
  return arrival;
}

function authMessage(error: AuthError): string {
  switch (error.code) {
    case "invalid_credentials":
      return "Email or password is incorrect.";
    case "email_not_confirmed":
      return "Confirm your email first. Use the link we sent, or send it again below.";
    case "weak_password":
      return "Choose a stronger password: longer, and not a common one.";
    case "over_email_send_rate_limit":
    case "over_request_rate_limit":
      return "Too many attempts. Wait a few minutes, then try again.";
    case "signup_disabled":
      return "New accounts are not being accepted right now.";
    case "same_password":
      return "Choose a password different from your current one.";
    default:
      return error.message || "Sign-in failed. Try again.";
  }
}

const tokenSource = async (): Promise<string | null> =>
  (await supabase().auth.getSession()).data.session?.access_token ?? null;
const renewSession = async (): Promise<boolean> =>
  !(await supabase().auth.refreshSession()).error;

export function signOut(): void {
  clearAccountSession();
  void supabase().auth.signOut({ scope: "local" });
}

export default function AccountGate() {
  const access = useSyncExternalStore(
    subscribeAuthentication,
    authenticationState,
  );
  const configured = supabaseConfig() !== null;
  const [mode, setMode] = useState<Mode>(() => (arrivalLink().recovery ? "recovery" : "signIn"));
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [error, setError] = useState(() => arrivalLink().problem);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState(configured);
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const opening = useRef<AbortController | null>(null);
  // A reset link signs the person in, but the workspace stays closed until the new password is saved.
  const recovering = useRef(arrivalLink().recovery);

  async function openWorkspace(session: Session): Promise<void> {
    if (recovering.current) return;
    opening.current?.abort();
    const controller = new AbortController();
    opening.current = controller;
    setBusy(true);
    setStartedAt(Date.now());
    try {
      const userId = await confirmApiAccess(
        session.access_token,
        apiBase,
        controller.signal,
      );
      if (userId !== session.user.id)
        throw new Error("The workspace server confirmed a different account. Sign in again.");
      setAccountSession(
        { userId, email: session.user.email ?? null },
        apiBase,
        tokenSource,
        renewSession,
      );
      setError("");
    } catch (reason) {
      if (!controller.signal.aborted)
        setError(reason instanceof Error ? reason.message : "Sign-in failed.");
    } finally {
      if (opening.current === controller) {
        opening.current = null;
        setBusy(false);
        setStartedAt(null);
        setChecking(false);
      }
    }
  }

  useEffect(() => {
    if (!configured) return;
    const { data } = supabase().auth.onAuthStateChange((event, session) => {
      // Keep this callback synchronous; Supabase calls must not run inside it.
      if (event === "PASSWORD_RECOVERY") {
        recovering.current = true;
        setMode("recovery");
        setChecking(false);
        return;
      }
      if (recovering.current) {
        setChecking(false);
        if (event === "SIGNED_OUT") {
          recovering.current = false;
          setMode("signIn");
        }
        return;
      }
      if (!session || event === "SIGNED_OUT") {
        if (authenticationState().connected) clearAccountSession();
        setChecking(false);
        return;
      }
      const current = authenticationState();
      if (current.connected && current.userId === session.user.id) {
        if (event === "TOKEN_REFRESHED" || event === "USER_UPDATED")
          setAccountSession(
            { userId: session.user.id, email: session.user.email ?? null },
            apiBase,
            tokenSource,
            renewSession,
          );
        return;
      }
      setTimeout(() => void openWorkspace(session), 0);
    });
    return () => {
      data.subscription.unsubscribe();
      opening.current?.abort();
    };
    // Subscribing once per mount is intended; openWorkspace only reads refs and setters.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [configured]);

  if (access.connected) return <App onDisconnect={signOut} />;

  function go(next: Mode): void {
    setMode(next);
    setError("");
    setNotice("");
    setPassword("");
    setConfirmation("");
  }

  async function submit(): Promise<void> {
    const auth = supabase().auth;
    setError("");
    setNotice("");
    if (mode === "signUp" || mode === "recovery") {
      if (password.length < MIN_PASSWORD || password.length > MAX_PASSWORD)
        return setError(`Use ${MIN_PASSWORD} to ${MAX_PASSWORD} characters for your password.`);
      if (password !== confirmation) return setError("The two passwords do not match.");
    }
    setBusy(true);
    try {
      if (mode === "signIn") {
        const { error: failure } = await auth.signInWithPassword({ email, password });
        setPassword("");
        if (failure) setError(authMessage(failure));
        // Success arrives through onAuthStateChange, which opens the workspace.
      } else if (mode === "signUp") {
        const { data, error: failure } = await auth.signUp({
          email,
          password,
          options: { emailRedirectTo: returnUrl() },
        });
        setPassword("");
        setConfirmation("");
        if (failure) setError(authMessage(failure));
        else if (!data.session) setMode("checkEmail");
      } else if (mode === "forgot") {
        const { error: failure } = await auth.resetPasswordForEmail(email, {
          redirectTo: returnUrl(),
        });
        if (failure) setError(authMessage(failure));
        else setMode("resetSent");
      } else if (mode === "recovery") {
        const { error: failure } = await auth.updateUser({ password });
        setPassword("");
        setConfirmation("");
        if (failure) return setError(authMessage(failure));
        recovering.current = false;
        const { data } = await auth.getSession();
        if (data.session) await openWorkspace(data.session);
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Sign-in failed.");
    } finally {
      setBusy(false);
    }
  }

  async function resend(): Promise<void> {
    setError("");
    const { error: failure } = await supabase().auth.resend({
      type: "signup",
      email,
      options: { emailRedirectTo: returnUrl() },
    });
    if (failure) setError(authMessage(failure));
    else setNotice("If that address has an unconfirmed account, a new link is on its way.");
  }

  const asksEmail = mode === "signIn" || mode === "signUp" || mode === "forgot";
  const asksPassword = mode === "signIn" || mode === "signUp" || mode === "recovery";
  const asksConfirmation = mode === "signUp" || mode === "recovery";
  const action: Record<Mode, string> = {
    signIn: busy ? "Signing in…" : "Sign in",
    signUp: busy ? "Creating account…" : "Create account",
    forgot: busy ? "Sending…" : "Send reset link",
    recovery: busy ? "Saving…" : "Save new password",
    checkEmail: "",
    resetSent: "",
  };

  return (
    <main className="accessGate">
      <div className="gateBackdrop" aria-hidden="true">
        <div className="gateGlow gateGlowPrimary" />
        <div className="gateGlow gateGlowSecondary" />
        <div className="gateLedgerGrid" />
        <svg className="gateGrain" width="100%" height="100%">
          <filter id="gate-noise-filter">
            <feTurbulence
              type="fractalNoise"
              baseFrequency="0.82"
              numOctaves="3"
              stitchTiles="stitch"
            />
          </filter>
          <rect width="100%" height="100%" filter="url(#gate-noise-filter)" />
        </svg>
      </div>

      <div className="gateContainer">
        <div className="gateMobileBrand" aria-hidden="true">
          <div className="gateBrandMark">
            <svg viewBox="0 0 24 24" width="20" height="20">
              <path d="M2 5h13v4H2zm7 5h13v4H9zM2 15h13v4H2z" fill="currentColor" />
            </svg>
          </div>
          <div className="gateBrandText">
            <span className="gateWordmark">Spreadline</span>
            <span className="gateBrandScope">Credit underwriting workbench</span>
          </div>
        </div>

        <GateShowcase />

        <div className="gateAuthColumn">
          <div className="gateBezel">
            <section
              className="gateVault"
              aria-labelledby="access-title"
              aria-busy={checking || busy}
            >
              <header className="gateHeader">
                <div className="eyebrow gateEyebrow">
                  <span className="gateEyebrowDot" aria-hidden="true" />
                  <span>SPREADLINE / ACCOUNT</span>
                </div>
                <h1 id="access-title">{titles[mode]}</h1>
              </header>

              {!configured ? (
                <p className="gateAlert" role="alert">
                  Sign-in is not configured for this build. The operator must set
                  VITE_SUPABASE_URL and VITE_SUPABASE_PUBLISHABLE_KEY.
                </p>
              ) : checking ? (
                <div className="gateChecking" role="status">
                  <span className="gateCheckingPulse" aria-hidden="true" />
                  <p>Checking for an existing sign-in…</p>
                </div>
              ) : mode === "checkEmail" || mode === "resetSent" ? (
                <>
                  <p className="gateLead">
                    {mode === "checkEmail"
                      ? `If ${email || "that address"} can be used, we sent a confirmation link to it. Open the link to finish creating your account; it signs you in.`
                      : `If ${email || "that address"} has an account, we sent a password reset link to it. Open the link to choose a new password.`}
                  </p>
                  {notice && (
                    <p className="gateNotice" role="status">
                      {notice}
                    </p>
                  )}
                  {error && (
                    <p className="gateAlert" role="alert">
                      {error}
                    </p>
                  )}
                  <div className="gateActions gateActionsStack">
                    {mode === "checkEmail" && (
                      <button
                        type="button"
                        className="gateSecondaryBtn"
                        onClick={() => void resend()}
                      >
                        Send the link again
                      </button>
                    )}
                    <button
                      type="button"
                      className="primary gateSubmit"
                      onClick={() => go("signIn")}
                    >
                      <span>Back to sign in</span>
                      <SubmitArrow />
                    </button>
                  </div>
                </>
              ) : (
                <div className="gateModeBody" key={mode}>
                  {mode === "signIn" && (
                    <p className="gateLead">
                      Saved cases belong to your account; nobody else can open them.
                      Closing this tab signs you out. A save still waiting for
                      confirmation stays here for you to review after you sign back in.
                    </p>
                  )}
                  {mode === "signUp" && (
                    <p className="gateLead">
                      We will email you a link to confirm the address before your first sign-in.
                    </p>
                  )}
                  {mode === "forgot" && (
                    <p className="gateLead">
                      Enter your account email and we will send you a link to choose a new password.
                    </p>
                  )}
                  {mode === "recovery" && (
                    <p className="gateLead">
                      Choose a new password for your account to reopen your workspace.
                    </p>
                  )}
                  <form
                    className="gateForm"
                    onSubmit={(event) => {
                      event.preventDefault();
                      if (!busy) void submit();
                    }}
                  >
                    {asksEmail && (
                      <div className="gateField">
                        <label htmlFor="account-email">Email</label>
                        <div className="gateInputWrap">
                          <EmailIcon />
                          <input
                            id="account-email"
                            type="email"
                            autoComplete="email"
                            spellCheck={false}
                            autoFocus
                            required
                            maxLength={254}
                            value={email}
                            onChange={(event) => setEmail(event.target.value.trim())}
                            disabled={busy}
                          />
                        </div>
                      </div>
                    )}
                    {asksPassword && (
                      <div className="gateField">
                        <label htmlFor="account-password">
                          {mode === "signIn" ? "Password" : "New password"}
                        </label>
                        <div className="gateInputWrap">
                          <LockIcon />
                          <input
                            id="account-password"
                            type="password"
                            autoComplete={mode === "signIn" ? "current-password" : "new-password"}
                            required
                            minLength={mode === "signIn" ? 1 : MIN_PASSWORD}
                            maxLength={MAX_PASSWORD}
                            value={password}
                            aria-describedby={mode === "signIn" ? undefined : "password-help"}
                            onChange={(event) => setPassword(event.target.value)}
                            disabled={busy}
                          />
                        </div>
                        {mode !== "signIn" && (
                          <small id="password-help" className="gateHelp">
                            {MIN_PASSWORD} to {MAX_PASSWORD} characters
                          </small>
                        )}
                      </div>
                    )}
                    {asksConfirmation && (
                      <div className="gateField">
                        <label htmlFor="account-password-confirmation">Confirm new password</label>
                        <div className="gateInputWrap">
                          <LockIcon />
                          <input
                            id="account-password-confirmation"
                            type="password"
                            autoComplete="new-password"
                            required
                            maxLength={MAX_PASSWORD}
                            value={confirmation}
                            onChange={(event) => setConfirmation(event.target.value)}
                            disabled={busy}
                          />
                        </div>
                      </div>
                    )}
                    {(error || access.message) && (
                      <p className="gateAlert" role="alert">
                        {error || access.message}
                      </p>
                    )}
                    {notice && (
                      <p className="gateNotice" role="status">
                        {notice}
                      </p>
                    )}
                    <Deadline startedAt={startedAt} />
                    <button className="primary gateSubmit" type="submit" aria-busy={busy}>
                      <span>{action[mode]}</span>
                      <SubmitArrow />
                    </button>
                  </form>
                  {mode !== "recovery" && (
                    <>
                      <div className="gateDivider" aria-hidden="true" />
                      <div className="gateActions">
                        {mode === "signIn" && (
                          <>
                            <button
                              type="button"
                              className="gateSecondaryBtn"
                              onClick={() => go("signUp")}
                            >
                              Create an account
                            </button>
                            <button
                              type="button"
                              className="gateSecondaryBtn"
                              onClick={() => go("forgot")}
                            >
                              Forgot password?
                            </button>
                            {error.startsWith("Confirm your email") && email && (
                              <button
                                type="button"
                                className="gateSecondaryBtn gateActionFull"
                                onClick={() => void resend()}
                              >
                                Send the confirmation link again
                              </button>
                            )}
                          </>
                        )}
                        {(mode === "signUp" || mode === "forgot") && (
                          <button
                            type="button"
                            className="gateSecondaryBtn gateActionFull"
                            onClick={() => go("signIn")}
                          >
                            I already have an account
                          </button>
                        )}
                      </div>
                    </>
                  )}
                </div>
              )}

              <footer className="gateVaultFooter">
                <span>Tab-scoped session</span>
                <span aria-hidden="true">·</span>
                <span>Synthetic data only</span>
              </footer>
            </section>
          </div>
        </div>
      </div>
    </main>
  );
}
