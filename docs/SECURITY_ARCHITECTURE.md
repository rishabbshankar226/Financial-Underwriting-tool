# Security architecture and deployment requirements

Reviewed December 1, 2026. Supported scope: individual user accounts in
Supabase Auth, one Supabase Postgres database whose saved cases belong to the
account that created them, and the browser workspace.
[Verification](VERIFICATION.md) records the tests.

## Accounts

People create an account with an email address and a password (8 to 72
characters) and must confirm the address from an emailed link before the first
sign-in. Supabase Auth stores the account and issues sessions: a short-lived
access token (a JWT, 1 hour by default) and a single-use refresh token.
Anonymous sign-ins and account linking are off. Password resets go through an
emailed link. Open sign-up requires a production email sender (custom SMTP in
Supabase); Supabase's built-in sender is rate-limited and meant for testing.

## Access boundary

ASGI authentication runs before request buffering, route parsing, calculations
and storage. Every application route requires exactly one
`Authorization: Bearer <access token>` header except minimal `GET /health`
and, when `SPREADLINE_STATIC_DIR` is set, the public UI shell (`GET`/`HEAD` `/`)
and bundle files under `/assets/`. Permitted CORS preflight is public and runs
no handler. CORS is not authentication. WebSockets are refused.

The API verifies access tokens itself, without calling Supabase per request:

- Signing keys come from `<SPREADLINE_SUPABASE_URL>/auth/v1/.well-known/jwks.json`,
  fetched by a background thread every 10 minutes and soon after an unknown key
  id appears. Requests only read the in-memory key set. Until the first fetch
  succeeds, protected routes answer 503 `authentication_unavailable`.
- Only asymmetric `ES256` and `RS256` keys are accepted. The algorithm must
  match the key named by `kid`; `none`, HMAC and algorithm-confusion tokens fail.
- Required claims: `exp`, `iat`, `sub`, `aud = authenticated`,
  `iss = <project>/auth/v1`, `role = authenticated`. `is_anonymous = true` is
  refused. `sub` must be a canonical lowercase UUID. Clock leeway is 30 seconds.
- Missing, malformed, expired, repeated or otherwise invalid tokens get 401 with
  a Bearer challenge. A missing or invalid `SPREADLINE_SUPABASE_URL` fails closed
  with 503 naming the variable. Errors never echo tokens. Protected responses
  use `no-store` and `nosniff`.

Signing out or resetting a password does not revoke access tokens already
issued: one stays valid until it expires (at most about an hour). Revoking a
signing key in Supabase invalidates its tokens once the API refreshes its keys.

## Identity and data isolation

The account id (`sub`) is the owner of every saved row and the recorded actor
of every new revision and comparison. Commands cannot supply identity, owner or
database placement; extra fields are rejected. Isolation is enforced twice:

1. Every store query carries an explicit `owner_id` predicate. Another account's
   case, revision or comparison is answered exactly as one that does not exist
   (404), and Idempotency-Keys are per account, so reusing another account's key
   creates your own record instead of revealing theirs.
2. Postgres row-level security. Tables live in schema `spreadline`. The API runs
   every transaction as role `spreadline_app` (`SET LOCAL ROLE`), which has no
   `BYPASSRLS` and sees only rows whose `owner_id` equals the transaction-local
   setting `spreadline.owner_id`. A query that forgot its predicate still sees no
   other account's rows, and inserts for another owner are refused.

Foreign keys carry `owner_id`, so no row can point into another account's
history. History tables are append-only (update, delete and truncate triggers);
only a case's head pointer moves. Supabase's API roles (`anon`,
`authenticated`, `service_role`) have no privileges on the schema, and the
project's Data API is turned off, so the publishable key in the browser cannot
reach case data. The API never uses Supabase's secret key.

Records imported from the earlier single-operator SQLite store keep their
original recorded actor and exact bytes; the import assigns them an owner.

## Browser session and data handling

supabase-js keeps the session in `sessionStorage` under a per-tab key
(`sb-spreadline-<random tab id>-auth-token`, with the id in `spreadline.tab.v1`):
a reload keeps you signed in, closing the tab signs you out, and signing in or out
in one tab never changes another (supabase-js's cross-tab channel is named after
the key, so each tab has its own). If the browser refuses storage, the session
lives in page memory and a reload signs out. Tokens are therefore readable by any script
running on the page origin, like any browser-held session; the page loads no
third-party scripts. Email links return the session in the URL fragment, which
is never sent to a server, and supabase-js removes it from the address bar.

Requests attach the current access token, kept in memory and replaced in place
when supabase-js refreshes it (so a refresh never interrupts work), only to the
configured API origin. They refuse
caller authorization overrides and redirects, omit cookies and referrers,
disable response caching and have a 30-second deadline. Remote origins require
HTTPS; loopback HTTP is supported for local operation. A 401 triggers one
session renewal and is never resent automatically; if renewal fails the page
signs out.

Sign-out aborts active requests and unmounts financial views; obsolete
responses cannot restore a session or result. An interrupted write may already
have committed. Its exact command, UUID and ETag stay in page memory for
explicit review and retry by the same account. Signing in as a different
account in the same tab clears that tracking. Drafts and retry tracking do not
survive a reload. A compromised same-origin script, browser extension or host
can read page memory and the session; authentication does not defend against a
compromised client or host.

The only durable browser value besides the tab-scoped session is the display
theme (`spreadline.theme.v1` in local storage).

## Implemented controls

| Control | Implementation | Scope |
| --- | --- | --- |
| Request budget | Actual POST/PUT/PATCH bytes capped at 1,000,000 before buffering; early stop/disconnect tests | Reverse-proxy rate/concurrency limits remain deployment controls; Supabase Auth applies its own sign-in and email rate limits |
| Structured input | Duplicate-key, UTF-8, depth and finite-token checks; extra fields forbidden; boolean money rejected | Supplied financial evidence is not authenticated |
| Numeric domains | 34 input digits; isolated 96-digit contexts/traps; finite rates/terms/results | Explicit supported mathematical domains |
| Atomic writes | Operation identity per account, strong ETags, transactions, row locks, immutable records and original receipts | One Postgres database |
| Archive integrity | Content/command hashes, migration checksums and byte-preserving receipts | Consistency checks, not signatures against a hostile database administrator |
| Tenant isolation | Owner predicates, owner-carrying foreign keys, row-level security, no API-role grants | Database superusers and the migration login bypass row-level security by design |
| SQL input | Bound values and explicit editable-field/path allowlists | Migrations run only through `tools.db` as the database owner |
| SBA source | Exact pinned workbook hash and dated provenance; ambiguous rows refused | Limited screens; no complete eligibility attestation |
| Dependencies | Exact pins, pip consistency, npm audit and dated OSV evidence | Advisory results are point-in-time |

## Deployment controls

Serve through reviewed TLS termination. Keep `SPREADLINE_DATABASE_URL` (the
`spreadline_app` password) and the migration URL in the hosting provider's
secret store; never commit them. Use Supabase's session pooler over TLS. Rotate
the database password and JWT signing keys through Supabase. Configure custom
SMTP before inviting other people, keep the Site URL and redirect allowlist to
the deployed origin, and review Supabase Auth rate limits. Protect logs from
header/body capture. The API redacts connection-string fragments from the
database driver's connection errors before they are logged. Back up with Supabase's backups or `pg_dump` and restrict
who holds the database owner login.

The application provides no MFA, shared team workspaces, external OCR service,
bureau connection or LLM tool boundary. Credit-policy approval, independent
validation and applicable institutional privacy/security obligations remain the
institution's responsibility. The
[FTC Safeguards Rule](https://www.ftc.gov/legal-library/browse/rules/safeguards-rule)
is a primary reference for applicability review; this document is not a
compliance certification.
