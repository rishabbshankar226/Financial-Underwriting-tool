# Render deployment

Spreadline runs on Render as a single Docker web service (`spreadline-beta`)
defined in [`render.yaml`](../render.yaml) and built from the root
[`Dockerfile`](../Dockerfile). The container builds the React workspace with
Node 22 and serves both the FastAPI routes and the built workspace from Python
3.12 on one origin. Accounts are Supabase Auth users; saved cases are stored in
the Supabase project's Postgres database.

## Access boundary

- `GET /health` is public and returns `{"status":"ok"}`.
- `GET /` and `GET /assets/*` serve only the public React shell (the sign-in
  screen) and its static bundle.
- Every financial, account (`/me`), OpenAPI, documentation and case route
  requires one valid Supabase access token
  (`Authorization: Bearer <access token>`), verified locally against the
  project's published signing keys.
- People create their own account on the sign-in screen and confirm their email
  before the first sign-in. Each saved case is visible only to the account that
  created it. See [security architecture](SECURITY_ARCHITECTURE.md).

## Supabase project

Project `spreadline` (organization `Spreadline`, Free plan, region West US
(Oregon) `us-west-2`, Postgres 17), URL `https://lggpedznhpogczgrognz.supabase.co`.

Already configured:

- Data API disabled (the browser never queries the database directly).
- Authentication: email sign-up on, **Confirm email** on, anonymous sign-ins
  off, asymmetric JWT signing key (ES256).
- Site URL `https://spreadline-beta.onrender.com`; redirect URLs
  `https://spreadline-beta.onrender.com/`, `http://localhost:5173/`,
  `http://127.0.0.1:5173/`.

Still to do by the project owner:

1. **Apply the schema** from a trusted machine, with the database owner URL
   (Connect → Session pooler, user `postgres.lggpedznhpogczgrognz`, your
   database password) kept out of shell history:

   ```bash
   cd backend
   read -r -s -p 'Owner database URL: ' SPREADLINE_MIGRATION_URL && export SPREADLINE_MIGRATION_URL
   python -m tools.db migrate
   ```

2. **Give the API role a password**, in the Supabase SQL editor (choose your own
   strong password):

   ```sql
   ALTER ROLE spreadline_app LOGIN PASSWORD '<strong random password>';
   ```

3. **Set `SPREADLINE_DATABASE_URL`** in the Render Dashboard (Environment tab)
   to the session pooler URL for that role:
   `postgresql://spreadline_app.lggpedznhpogczgrognz:<password>@aws-1-us-west-2.pooler.supabase.com:5432/postgres?sslmode=require`.
   If the pooler refuses the custom role, use the `postgres.<project-ref>` login
   instead: the API still runs every transaction as `spreadline_app`
   (`SET LOCAL ROLE`), so row-level security still applies.

4. **Email delivery.** Supabase's built-in sender is rate-limited and intended
   for testing; configure custom SMTP (Authentication → Emails → SMTP Settings)
   before inviting other people.

Free projects pause after 7 days of low activity; restore the project from the
Supabase dashboard if the API starts answering 503 `storage_unavailable`.

## Blueprint configuration (`render.yaml`)

- **Runtime**: `docker` (`Dockerfile` multi-stage build).
- **Auto-deploy**: `checksPass` on `main` (deploys only after GitHub Actions
  passes).
- **Health check**: `GET /health`.
- **Environment variables**:
  - `SPREADLINE_SUPABASE_URL`: the project origin; access tokens must be issued
    by `<origin>/auth/v1`.
  - `VITE_SUPABASE_URL`, `VITE_SUPABASE_PUBLISHABLE_KEY`: public values compiled
    into the browser bundle. Render passes them to the Docker build as build
    args; the build fails if either is missing.
  - `SPREADLINE_DATABASE_URL` (secret, `sync: false`): see step 3.
  - `SPREADLINE_STATIC_DIR`: `/app/frontend/dist`.
  - `SPREADLINE_CORS_ORIGINS` (optional): extra HTTPS (or loopback HTTP)
    origins when hosting a separate frontend origin. Not needed for the default
    same-origin deployment.
- The earlier `SPREADLINE_API_TOKEN`, `SPREADLINE_OPERATOR_ID` and
  `SPREADLINE_CASE_DB` variables are no longer read; delete them from the
  service's Environment tab.

## Persistence

Saved cases live in Supabase Postgres, so Render restarts, sleeps and redeploys
no longer lose them. Supabase takes daily backups of hosted projects; `pg_dump`
with the owner URL gives an off-platform copy. Verify stored history with
`python -m tools.case_store verify` (owner URL in `SPREADLINE_MIGRATION_URL`).
To bring cases from an old SQLite store into an account, use
`python -m tools.case_store import-sqlite --source <file> --owner <account id>`.

## Rollout and smoke test

1. Complete the Supabase steps above, then sync the Blueprint (or merge to
   `main`).
2. Confirm `GET /health` returns `200`, `GET /cases` without a token returns
   `401`, and `GET /me` without a token returns `401`.
3. Open the service URL, choose **Create an account**, confirm the email, and
   check that the workspace opens.
4. Run **Try the example case**, save it, sign out, sign back in and reopen it.
   Create a second account and confirm it cannot see the first account's case.
5. Restart the service from the Render Dashboard and confirm the saved case is
   still there.
6. For rollback, select an earlier deploy on the service's **Events** page or
   revert the commit on `main`. A build whose migrations differ from the
   database refuses storage (503 `storage_schema`) rather than misreading it. A
   build from before accounts ignores Supabase entirely and needs its old
   `SPREADLINE_API_TOKEN`, `SPREADLINE_OPERATOR_ID` and `SPREADLINE_CASE_DB`
   variables back.
