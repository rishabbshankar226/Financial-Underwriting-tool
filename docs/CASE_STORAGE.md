# Saved dated cases

The backend persists accepted dated commercial cases in Postgres (Supabase in
production), in schema `spreadline`. Each accepted numeric edit appends a
revision, complete assessment, and server-derived event. The browser's
**Save case**, **Open case**, and revision history controls use this contract.
See [workspace behavior](WORKSPACE.md) for original-result reads, conflict
review, and exact-write recovery.

New accepted inputs normalize to `commercial-assessment-v2`. V1 intake remains
explicitly compatible; archived numeric v1 assessments stay read-only. Legacy,
consumer, and SBA requests remain stateless. All HTTP operations require a
signed-in account (a Supabase access token). Every saved row belongs to the
account that created it, and new events record that account's id as the actor.
Another account's cases are indistinguishable from cases that do not exist.
Records imported from the earlier SQLite store keep their original actor
(including archived `prototype-demo-unverified`) and original receipt bytes.

## Enable storage

Apply the migrations once as the database owner, then point the API at the
database. For local development see the [README](../README.md#setup); for Render
see [Render deployment](RENDER_DEPLOYMENT.md). From `backend`:

```bash
python -m tools.db migrate        # owner URL in SPREADLINE_MIGRATION_URL
export SPREADLINE_DATABASE_URL=postgresql://spreadline_app:<password>@<host>:<port>/<database>
python -m uvicorn app.main:app --reload --port 8000
```

Only `tools.db migrate` creates or changes the schema; migrations are numbered
SQL files in `backend/app/migrations/` and are never edited after release. On
first use of each connection pool the API checks that the applied migrations
(numbers and SHA-256 checksums) equal this build's exactly; otherwise saved-case
routes return 503 `storage_schema` and nothing is written. An unset
`SPREADLINE_DATABASE_URL` returns `503 storage_not_configured` from case routes;
stateless assessment remains available. If the database is unreachable, case
routes return 503 `storage_unavailable` and the rest of the API keeps serving.

Runtime recording includes the actual Python, Postgres server and package
versions and the SHA-256 of `constraints-py312.txt`. Records written by the
earlier SQLite store carry `sqlite_version` instead of `database_version`;
exactly one is present and the other key is omitted, so archived bytes are
unchanged. A deployment may supply a forty-hex-character
`SPREADLINE_BUILD_REVISION` (Render's commit is used automatically); it is
recorded as `build_reported`. Otherwise the source is `development_unverified`,
with no guessed revision. This metadata does not change the existing financial
assessment fingerprint.

## HTTP contract

Canonical paths and their trailing-slash aliases have the same behavior.
Every case POST owns a streaming body read capped at **1,000,000 actual bytes**,
including whitespace; `Content-Length` does not determine acceptance. Duplicate
JSON keys, non-finite numeric tokens, unknown fields, and invalid UTF-8 are
rejected. Rationales are strict strings, trimmed, nonblank, and at most 2,000
characters before trimming.

| Route | Request / response |
|---|---|
| `POST /cases` | `{input: dated_assessment_request, rationale: string}` plus one UUID `Idempotency-Key`. Returns 201 and revision 1. |
| `GET /cases` | Listing version `case-listing-v2`. **Paging:** `limit` defaults to 25, maximum 100, with an optional `after` cursor. **Optional search parameters:** `q` (borrower name; literal text, 1–120 printable characters; matching ignores case, including non-ASCII letters), `outcome` (`approve`, `review` or `decline`) and `sort` (`created`, the default, or `updated`). The default order is newest creation first; `updated` orders by latest recorded revision. The case UUID breaks timestamp ties. **Rows:** each row adds the head run's `outcome`, reported `dscr`, `requested_amount`, `assessment_as_of` and `definition_supported`. These summaries are read from the stored run JSON at query time. Archived definitions list with null summaries and never match an outcome filter; a malformed supported summary returns 503 `storage_integrity`. Rows still exclude financial blobs. **Cursors:** the default query keeps its v1 cursor. Other queries use a v2 cursor bound to a hash of their search, filter and sort; any mismatch returns 400 `invalid_cursor`. Invalid or repeated `q`, `outcome` or `sort` returns 400 `invalid_query`. **Cost:** `updated` and outcome filters scan the account's own cases. |
| `GET /cases/{case_id}` | Latest immutable snapshot and its strong ETag, read consistently with the head. |
| `GET /cases/{case_id}/revisions` | Bounded newest-first revision summaries; `limit`/`after` as above. Cursor is scoped to this case. |
| `GET /cases/{case_id}/revisions/{number}` | The original selected input, assessment, recording metadata and event, plus its ETag. |
| `POST /cases/{case_id}/revisions` | `{field_path: string, new_value: decimal_string_or_integer_months, rationale: string}`, one UUID `Idempotency-Key`, and one strong `If-Match`. Returns 201 after atomic acceptance. |
| `POST /cases/{case_id}/revisions/{number}/replay` | Empty body or `{}`; returns `matched`, `mismatch`, or `replay_unavailable`. Does not write a revision or run. |

The accepted snapshot includes case/revision/run IDs, parent revision,
server UTC `recorded_at`, normalized input, complete original assessment,
server-derived event, recording metadata, input hash and payload hash.
The assessment retains its full policy, raw facts/comparisons/reasons, and trace.
The caller's logical `assessment_as_of` remains separate from recording time.

Creation example, from the repository root:

```bash
python - <<'PY' > /tmp/spreadline-create.json
import json
from pathlib import Path
print(json.dumps({"input": json.loads(Path("backend/fixtures/alpine_dated_v2.json").read_text()),
                  "rationale": "Initial synthetic example"}))
PY
curl --fail-with-body -i http://localhost:8000/cases \
  --header @- --data-binary @/tmp/spreadline-create.json <<HEADERS
Authorization: Bearer $ACCESS_TOKEN
Content-Type: application/json
Idempotency-Key: 2aeb5db0-1662-46a4-8b4b-5f87e5ab5b59
HEADERS
```

For a new write, generate a new UUID. To retry a lost response, retain that
write's UUID, exact normalized command, rationale, and original `If-Match`.
Keys are scoped to the account (shared by its case and comparison writes), not just a case or endpoint; another account may use the same UUID for its own writes. Only successful
operations reserve them. Failed requests leave no revision or reserved key.
Reusing a successful key with a changed action/case/value/rationale/ETag returns
409. An identical retry returns the **original 201 body and ETag**, even after
another edit or a default-policy change. `Idempotency-Replayed` is `true` for
that retry and `false` for a new acceptance.

An ETag is one quoted value:
`"case-json-v1:{case_id}:{revision}:{payload_hash}"`. Writes, reads and retry
receipts use the same sorted-key, compact UTF-8 JSON representation. The original
retry receipt identifies its old revision; fetch the latest case separately.
The allowed local development origins can read `ETag`, `Idempotency-Replayed`
and `Retry-After` through CORS. [Saved comparisons](SCENARIO_COMPARISONS.md) also
return and expose their canonical `Location`.

| Condition | Result |
|---|---|
| Missing/invalid/expired/duplicate Bearer header | 401 before storage dependencies; invalid server authentication configuration or unavailable signing keys return 503. |
| Missing edit `If-Match` | 428 `precondition_required`. |
| Weak/wildcard/multiple/malformed `If-Match` or repeated header | 400. |
| Stale ETag for a new operation | 412 `stale_revision`; no records added. |
| Changed command under a committed key | 409 `operation_conflict`. |
| Missing/malformed operation UUID, case UUID, cursor or page size | 400. |
| Unknown case/revision, or one owned by another account | 404 (identical in both cases). Nonpositive revision numbers return 400; noninteger path parameters return framework 422. |
| Oversized actual body | 413. |
| Invalid JSON, unsupported/unchanged edit, invalid value/rationale, or non-finite calculation | 422. |
| Lock contention or an exhausted connection pool after a bounded wait | 503 `storage_busy`, `Retry-After: 1`; retry the identical operation. |
| Unconfigured storage, unreachable database, mismatched migrations, invalid stored content, or database failure | 503 with `storage_not_configured`, `storage_unavailable`, `storage_schema`, `storage_integrity`, or `storage_error`. |

Storage errors use `{detail: {code, message}}`. Request-validation errors retain
the assessment API's detail format. Errors never return a newly accepted receipt
before its transaction commits.

## Edits and original history

Allowed paths use zero-based indexes resolved against the stored base revision:

| Path prefix | Editable numeric fields |
|---|---|
| `/years/{index}/` | gross_receipts, cogs, operating_expense_excl_dna_interest_comp, officer_compensation, depreciation, amortization, interest_expense, section_179, k1_distribution |
| `/existing_debt/` | cpltd_annual, operating_lease_annual |
| `/proposed_loan/` | amount, annual_rate, term_months |
| `/guarantors/{index}/` | ownership_percentage, wages, interest_dividend_income, mortgage_pi_annual, auto_loan_annual, credit_card_min_annual |
| `/working_capital/` | ar_increase, inventory_increase, ap_increase, cash_taxes_paid |

Values are USD dollars, decimal rate/ownership fractions, and integer term
months. Amounts and rate fractions use decimal strings; term months remain integers.
Booleans, malformed decimal text and non-finite values are rejected. The entire dated
input is validated after an edit; combined ownership and every existing
assessment constraint still apply. The server derives previous/accepted values,
annual or working-capital period dates, as-of date, guarantor identity/index and
unit from the stored base. Dates, names, period/guarantor structure, and repayment
conventions require a new complete dated case. Client history/actor/timestamp/
result/policy fields are forbidden in commands.

Every operation runs in one READ COMMITTED Postgres transaction (reads are
READ ONLY) as role `spreadline_app`, with the account id in the
transaction-local setting that row-level security checks. Writes first take a
transaction advisory lock on `<account>:<Idempotency-Key>`, so identical
concurrent retries run one after another; edits also lock the case row, so
concurrent edits of one case queue and the later one sees a stale ETag. The
default lock timeout is two seconds; statements time out after 30 seconds. The
successful-operation lookup precedes the current-head ETag check. Assessment,
revision, run, event, receipt and head update commit once; foreign keys between
them are deferred to commit; any failure rolls back. Calculation occurs inside
this short transaction with no external calls. Connections come from a bounded
pool and stay in the worker thread that owns the operation.

## Replay and content checks

Reads return the stored result without recalculation. Supported replay dispatches
the retained `commercial-assessment-v2` / `commercial-calculation-v2` /
`assessment-json-v2` definition with **stored policy values**. An unsupported
definition remains readable and returns `replay_unavailable`.

Decision, policy, normalized input, fingerprint and policy trace operands match
exactly, including raw comparisons, threshold/operators, flags, reasons and score.
V2 financial strings and reporting allocations compare exactly, without a
numeric tolerance. Numeric v1 calculators are unsupported and return
`replay_unavailable`; their original JSON and receipts remain unchanged.
Structure, periods, units and references match exactly. Differences return paths
without altering or replacing the original run.

Input, payload and command hashes use SHA-256 over a sorted-key compact UTF-8
JSON wrapper `{serialization_version: "case-json-v1", payload: value}` with
finite numbers. The snapshot payload omits its own `payload_hash` for hashing.
This is a versioned serialization, not universal JSON canonicalization. Stored
JSON stays exact `text` (not `jsonb`) so receipts compare byte for byte. Hashes
and database immutability triggers detect inconsistency and application
mistakes; they do not authenticate documents or defend against a database
superuser.

## Verify, back up and import

From `backend`, with the database owner URL in `SPREADLINE_MIGRATION_URL`:

```bash
python -m tools.case_store verify
python -m tools.case_store verify --owner <account-uuid>
python -m tools.case_store import-sqlite --source .spreadline-data/cases.sqlite3 --owner <account-uuid>
```

Commands emit JSON counts and exit nonzero on failure. `verify` re-derives every
account's history (or one account's): every stored payload and receipt, revision
sequence, command/event link and comparison.

Backups are Supabase's (daily for hosted projects) or `pg_dump` with the owner
URL; restore into a database whose migrations match the build. Idempotency keys
and original receipts are ordinary rows and survive a restore.

`import-sqlite` reads a schema v1 or v2 SQLite case store read-only and copies
every row verbatim into one account, in one transaction that is verified before
it commits. A conflict (a case or operation that already exists) or any
verification failure imports nothing. The original recorded actors are kept as
history; later edits record the account.
