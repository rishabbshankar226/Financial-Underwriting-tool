# Spreadline

Deterministic underwriting calculations, exact financial reports, and immutable
local assessment records. The FastAPI service calculates commercial and
consumer ratios and policy comparisons. A React workspace opens on a start
screen, explains each decision, and reviews dated spreads, debt capacity,
analyst edits and scenario comparisons. Each person signs in with their own
account (Supabase Auth); saved cases live in Supabase Postgres, belong to the
account that created them, and keep original inputs, decisions, traces,
policies, and retry receipts.

**Render semi-beta deployment:** Configured in [`render.yaml`](render.yaml)
and [`Dockerfile`](Dockerfile). The container builds the React workspace and
serves it alongside the FastAPI backend on one origin; see the
[Render deployment](docs/RENDER_DEPLOYMENT.md) guide for the Supabase project,
environment and rollout. Default credit rules remain illustrative
and require institutional approval and independent validation before actual
lending; use synthetic data unless your deployment and governance controls are
configured for production use.

Each saved case is private to the account that created it. Financial and
storage routes require a signed-in account before processing inputs.
SBA screens use a pinned official workbook and dated measurement evidence;
they explicitly report incomplete eligibility. Default credit rules remain
illustrative and require institutional approval and independent validation
before actual lending. Software regression results do not approve a credit
policy or certify regulatory compliance.

## Architecture

| Module | Responsibility |
| --- | --- |
| `backend/app/finance.py` | Decimal validation, isolated contexts, canonical values, HALF_EVEN reporting and residual allocation |
| `schemas.py`, `assessment_contracts.py`, `scenario_contracts.py` | Strict runtime request and response contracts |
| `core.py`, `decision.py`, `config.py` | Shared calculations, recorded operands, policy comparisons and grounded reasons |
| `assessment.py`, `scenarios.py` | Dated financial reports, hypothetical projections and fingerprints |
| `analysis.py`, `analysis_contracts.py`, `analysis_routes.py` | Read-only analysis: common-size and change spreads, debt capacity, breakevens, cent schedules, coverage grid and decision explanations |
| `field_errors.py`, `contract_errors.py` | Field-mapped validation errors added beside the unchanged `detail` |
| `cases.py`, `comparison_storage.py` | Atomic immutable records, original receipts, integrity verification and pagination |
| `main.py`, route adapters, `request_limits.py` | Bounded HTTP intake, exact numeric-token decoding and error translation |
| `authentication.py` | Local verification of Supabase access tokens (cached signing keys) before request processing; the account id is the owner and recorded actor |
| `database.py`, `db_migrations.py`, `migrations/` | Postgres pool, owner-scoped transactions under row-level security, ordered SQL migrations |
| `sba.py`, `backend/data/` | Verified official size rows, dated evidence checks and incomplete eligibility screens |
| `frontend/src/` | Start screen and tabbed views, typed response guards, background analysis, exact editor values, report formatting and explicit write recovery |
| `gate/reference_calculator.py` | Independent Decimal reference formulas and named mutation checks |

The application has no LLM, Monte Carlo model, bureau connection, or OCR
service. Python calculates financial results. Browser BigInt arithmetic handles
decimal-place conversion, validation, and financial presentation; its one other
use sizes Overview chart bars, as drawing geometry that is never shown as a figure.

New commercial evaluations show an assessment preparation animation for at least
five seconds before revealing the recommendation. The calculation starts
immediately; a slower response keeps the pending state visible, and errors
appear without the presentation delay. The transition applies to Excel and
JSON imports, guided forms and examples. Unsaved single-field edits recalculate
without it, and opening or saving existing results adds no delay.
Reduced-motion preferences replace the animation with a static indicator.

## Precision and reporting

Financial calculations use string-initialized `Decimal` with 96 significant
digits in fresh local contexts. DivisionByZero, InvalidOperation, Overflow,
and Underflow traps are enabled. Intermediate exponent capacity supports the
full declared loan range; returned results have an explicit finite range.
Ambient process/thread rounding cannot change the calculations.

Financial input supports up to 34 significant digits, zero, or a nonzero
magnitude from `1e-30` through `1e30`. Annual nominal rates lie in `[0, 1]`.
Dated loan terms are integer months from 12 through 12,000; the legacy payment
helper also supports shorter positive terms. Unsupported values are rejected.

Canonical JSON financial values are decimal strings. Term months, revisions,
indexes, employee counts, and credit-score inputs remain integers. Existing
HTTP numeric input is decoded from its original token before binary float
conversion. Direct Python callers should use `Decimal` or decimal strings;
new v2 model JSON validation rejects floating financial tokens rather than
silently rounding them. Existing v1 intake is explicitly normalized.

Raw intermediates remain separate from reported amounts. Reporting applies
`ROUND_HALF_EVEN`: monetary figures use cents and ratios use four places.
`reported_financials` reconciles annual source rows to gross profit, EBITDA,
and ordinary income. Guarantor reported contributions reconcile to their
reported aggregates. Additive traces include contextual reported operands
whose signed sum equals the reported total. Residual cents go to the largest
signed rounding residual, with input order breaking ties. Raw values and
accepted inputs remain unchanged; reporting allocations never determine policy.

## Methodology

- Gross profit = receipts − COGS. Ordinary income subtracts operating expenses,
  officer compensation, depreciation, amortization, existing interest, and
  Section 179. EBITDA adds back interest, depreciation, amortization, and
  Section 179.
- For principal `P`, annual nominal rate `a`, and months `n`, monthly rate
  `r = a/12` and level payment is `P*r/(1-(1+r)^(-n))`. A zero rate uses `P/n`.
  Annual proposed service uses twelve unrounded monthly payments; the displayed
  monthly amount is an indicative rounded amount, not an amortization schedule.
- Business service = existing interest + annual CPLTD + proposed annual service.
  DSCR = EBITDA / business service. Simplified FCCR adds operating leases to
  the denominator.
- Global DSCR uses ownership-weighted EBITDA plus outside income over business
  and personal service. Empty guarantors use full business EBITDA. K-1
  distributions are not added to EBITDA again.
- Simplified UCA = EBITDA − cash taxes − (AR increase + inventory increase − AP
  increase). Consumer DTI divides housing and total monthly debt by positive
  gross monthly income.

Zero coverage denominators return an explicit unavailable result and cannot
pass a policy factor. Negative denominators, negative consumer debt, and
non-finite values are rejected. Financial periods must be complete, ordered,
non-overlapping years; working capital must match the latest period. K-1
stability uses comparable adjacent periods and does not invent missing history.
Scenario projections retain observed history and the saved policy.

The weighted-rule score is not a probability of default. FCCR and UCA are
simplified definitions. LTV, debt yield, IRR and NPV are not implemented.

The read-only analysis service adds the following; see the
[analysis contract](docs/ANALYSIS_CONTRACT.md):
- a cent-rounded proposed-loan schedule;
- policy debt capacity;
- breakevens;
- a coverage grid.

Capacity is policy arithmetic, not an approval. See
[model documentation](docs/MODEL_DOCUMENTATION.md).

## Setup

For the Render deployment, see the [Render deployment](docs/RENDER_DEPLOYMENT.md)
guide and [`render.yaml`](render.yaml). For local development:

Prerequisites: Python 3.12, Node.js 22.12 or later in the supported Node 22 line,
Docker (for the local Supabase stack), and free ports 8000/5173 for browser
tests. CI uses Python 3.12, Node 22 and Postgres 17.

From the repository root:

```bash
python3.12 -m venv backend/.venv
source backend/.venv/bin/activate
python -m pip install -r backend/requirements-dev.txt -c backend/constraints-dev-py312.txt
npm --prefix frontend ci
```

Runtime-only installations use `backend/requirements.txt` with
`backend/constraints-py312.txt`. Development requirements add the existing test
packages and pinned mypy/Ruff. All direct versions and transitive resolutions
are pinned; npm uses `frontend/package-lock.json`.

Start a local Supabase stack (Auth, Postgres and the Mailpit mail catcher) from
the repository root. [`supabase/config.toml`](supabase/config.toml) requires email
confirmation, as production does:

```bash
npx -y supabase@2.122.1 start -x realtime,storage-api,imgproxy,postgres-meta,studio,edge-runtime,logflare,vector,supavisor
npx -y supabase@2.122.1 status
```

`status` prints the API URL (`http://127.0.0.1:54321`), the local publishable
key, the database URL and the Mailpit URL (`http://127.0.0.1:54324`), where
confirmation and reset emails arrive. Apply the schema once, as the database
owner, and give the API role a local password:

```bash
cd backend
export SPREADLINE_MIGRATION_URL=postgresql://postgres:postgres@127.0.0.1:54322/postgres
python -m tools.db migrate
psql "$SPREADLINE_MIGRATION_URL" -c "ALTER ROLE spreadline_app LOGIN PASSWORD 'spreadline-local'"
```

Start the backend in that shell with the Python environment active:

```bash
export SPREADLINE_SUPABASE_URL=http://127.0.0.1:54321
export SPREADLINE_DATABASE_URL=postgresql://spreadline_app:spreadline-local@127.0.0.1:54322/postgres
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

In another terminal, with the local publishable key from `supabase status`:

```bash
cd frontend
export VITE_SUPABASE_URL=http://127.0.0.1:54321
read -r -p 'Local publishable key: ' VITE_SUPABASE_PUBLISHABLE_KEY && export VITE_SUPABASE_PUBLISHABLE_KEY
VITE_API_URL=http://127.0.0.1:8000 npm run dev -- --host 127.0.0.1
```

Open `http://127.0.0.1:5173`, choose **Create an account**, open the
confirmation link from Mailpit, and the workspace opens. `VITE_API_URL` sets the
API base at frontend startup/build time; its default is `http://localhost:8000`
in development and the page's own origin in a production build. Remote API URLs
require HTTPS; HTTP is accepted only on loopback.

The session is kept for the browser tab: reloads keep you signed in and closing
the tab signs you out. Sign-out cancels in-flight requests and clears the view.
Requests have a 30-second deadline, do not follow redirects, omit cookies, and
send the access token only to the configured API origin. Pending writes remain
available to the same account for explicit review and exact retry; signing in
never submits them automatically.

All application routes, including `/me`, `/openapi.json`, `/docs` and `/redoc`,
require one `Authorization: Bearer <access token>` header. Missing, invalid,
expired or duplicate authorization returns 401 with a Bearer challenge.
`GET /health` returns only `{"status":"ok"}` publicly; permitted CORS preflight
is public and grants no application access. Protected responses use
`Cache-Control: no-store`. See [security architecture](docs/SECURITY_ARCHITECTURE.md)
for token verification, isolation and browser storage.

## Contracts and storage

Saved cases live in schema `spreadline` of the configured Postgres database,
created only by `python -m tools.db migrate`; the API refuses storage (503
`storage_schema`) unless this build's migrations are applied exactly. Every row
carries its owner's account id. Another account's case answers exactly like a
case that does not exist. Archived numeric v1 records, hashes, and original
receipts are preserved and readable as original JSON; their unsupported
calculator returns `replay_unavailable`. Archived numeric assessments are
read-only. Current v2 replay compares exact financial strings under the
retained policy. An unset `SPREADLINE_DATABASE_URL` leaves stateless routes
available and returns 503 from saved-case routes.

Saved writes require one operation UUID (unique per account); edits also require
the selected strong ETag. Original committed retries retain their receipts. New
operations, stale ETags, conflicting keys, and unresolved browser tracking have
explicit states. Neither an ETag nor an operation UUID authenticates a caller.
New events record the signed-in account id. Records imported from the earlier
SQLite store keep their original recorded actor.

From `backend`, with the database owner URL in `SPREADLINE_MIGRATION_URL`:

```bash
python -m tools.case_store verify                       # every account's history
python -m tools.case_store verify --owner <account-uuid>
python -m tools.case_store import-sqlite --source .spreadline-data/cases.sqlite3 --owner <account-uuid>
```

`import-sqlite` copies a schema v1 or v2 SQLite store into one account byte for
byte and verifies it before committing; it refuses cases that already exist.
Backups are Supabase's (daily on hosted projects) or `pg_dump`.

See [storage](docs/CASE_STORAGE.md),
[scenario retention](docs/SCENARIO_COMPARISONS.md), and
[workspace recovery](docs/WORKSPACE.md). Environment files and local databases
are ignored by git.

The workspace's **History & Audit** view downloads a [deterministic JSON review package](docs/REVIEW_EXPORTS.md)
for a saved original, optionally with one matching retained comparison. It
preserves the parsed originals and recorded hashes with explicit unverified
provenance; it does not claim original server bytes or independently verified
hashes.

## Verification

With the Python environment active, from the repository root:

```bash
python -m pip check
python -m ruff check backend/app backend/tools backend/tests gate
python -m mypy --strict backend/app backend/tools gate/reference_calculator.py
python gate/reference_calculator.py --selftest
python docs/precision_probe.py
(cd backend && python -m pytest -q)
(cd frontend && ./node_modules/.bin/tsc --noEmit)
npm --prefix frontend run test:decimal
npm --prefix frontend audit --audit-level=high
npm --prefix frontend run build
(cd frontend && npx playwright install --with-deps chromium)
./scripts/run_all_checks.sh
```

The backend includes exact threshold/cancellation tests, independent 80-digit
annuity references, fixed-seed generated accounting identities, reporting
reconciliation, context/thread isolation, strict failures, body budgets, storage
permissions, immutable archives, retry identity and scenario invariants. Node
checks exact browser formatting and JSON-token preservation. Playwright checks
contracts and real desktop/mobile workflows against an owned temporary store.

[Verification evidence](docs/VERIFICATION.md) records executed local checks and
real browser CI. The [audit ledger](docs/AUDIT_2026-10-14.md) records root causes,
remediation and compatibility. The [contract approval record](docs/PRODUCTION_CONTRACT_APPROVAL.md)
documents the authorized authentication/SBA migration. An OSV query of the 28
pinned development-environment packages returned no matched advisories; its
[dated response](docs/DEPENDENCY_AUDIT_2026-10-14.json) is a point-in-time lookup,
not proof that software has no vulnerabilities.
