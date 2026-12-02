"""Durable case guarantees on real Postgres with independently owned connections."""
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from accounts import USER_A, USER_B
from app.assessment import assess_commercial
from app.case_contracts import CaseCreate, CaseEdit
from app.cases import CaseStore, CaseStoreError
from app.config import DEFAULT_POLICY
from app.database import close_all
from financial_assertions import wire_decimal

TABLES = ("cases", "revisions", "runs", "events", "successful_operations")


@pytest.fixture
def command():
    payload = json.loads((Path(__file__).resolve().parents[1] / "fixtures/alpine_dated.json").read_text())
    return CaseCreate.model_validate_json(json.dumps({"input": payload, "rationale": "Initial synthetic example"}))


@pytest.fixture
def store(database_url):
    return CaseStore(database_url, owner_id=USER_A)


@pytest.fixture
def owner(owner_database_url):
    """Superuser connection to the same database: raw reads, locks and offline-corruption simulation."""
    with psycopg.connect(owner_database_url, autocommit=True) as connection:
        connection.execute("SET search_path = spreadline")
        yield connection


def edit(value=4_300_000, path="/years/1/gross_receipts", rationale="Correct supplied amount"):
    return CaseEdit(field_path=path, new_value=value, rationale=rationale)


def counts(owner):
    return {table: owner.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in TABLES}


def restart(store, **kwargs):
    """A new process: fresh pools and a fresh schema check."""
    close_all()
    return CaseStore(store.database.url, owner_id=store.owner_id, **kwargs)


def corrupt(owner, statement, values=()):
    # Simulate an offline edit by a database superuser; triggers are bypassed only for this statement.
    owner.execute("SET session_replication_role = replica")
    try:
        owner.execute(statement, values)
    finally:
        owner.execute("SET session_replication_role = origin")


def test_restart_preserves_original_and_edited_snapshots(store, command, owner):
    first = store.create(command, str(uuid4()))
    second = store.edit(first.snapshot.case_id, edit(), first.etag, str(uuid4()))
    restarted = restart(store)
    assert restarted.get(first.snapshot.case_id).model_dump(mode="json") == second.snapshot.model_dump(mode="json")
    assert restarted.get(first.snapshot.case_id, 1).model_dump(mode="json") == first.snapshot.model_dump(mode="json")
    assert first.snapshot.assessment == assess_commercial(command.input).model_dump(mode="json")
    assert second.snapshot.revision == 2 and second.snapshot.parent_revision == 1
    assert second.snapshot.run_id != first.snapshot.run_id
    event = second.snapshot.event
    assert wire_decimal(event.before) == Decimal("4200000")
    assert wire_decimal(event.after) == Decimal("4300000")
    assert event.context.period_start == "2025-01-01"
    assert event.context.period_end == "2025-12-31"
    assert event.context.assessment_as_of == "2026-10-06"
    assert event.actor == USER_A
    assert event.rationale == "Correct supplied amount"
    assert counts(owner) == {"cases": 1, "revisions": 2, "runs": 2, "events": 2, "successful_operations": 2}
    assert {row[0] for row in owner.execute("SELECT DISTINCT owner_id::text FROM revisions")} == {USER_A}


def test_lost_response_returns_original_receipt_after_head_and_policy_change(store, command, owner):
    operation = str(uuid4())
    first = store.create(command, operation)
    changed = store.edit(first.snapshot.case_id, edit(), first.etag, str(uuid4()))
    restarted = restart(store, policy_provider=lambda: replace(DEFAULT_POLICY, version="later", commercial_min_dscr=4))
    retried = restarted.create(command, operation)
    assert retried.replayed and retried.status == first.status == 201
    assert retried.etag == first.etag
    assert retried.snapshot.model_dump(mode="json") == first.snapshot.model_dump(mode="json")
    assert restarted.get(first.snapshot.case_id).revision == changed.snapshot.revision
    edit_operation = str(uuid4())
    original_edit = restarted.edit(first.snapshot.case_id, edit(4_400_000), changed.etag, edit_operation)
    restarted.edit(first.snapshot.case_id, edit(4_500_000), original_edit.etag, str(uuid4()))
    retried_edit = restarted.edit(first.snapshot.case_id, edit(4_400_000), changed.etag, edit_operation)
    assert retried_edit.replayed and retried_edit.etag == original_edit.etag
    assert retried_edit.snapshot.model_dump(mode="json") == original_edit.snapshot.model_dump(mode="json")
    assert counts(owner)["revisions"] == 4


def test_competing_connections_accept_exactly_one_edit(store, command, owner):
    first = store.create(command, str(uuid4()))
    barrier = Barrier(2)
    def compete(value):
        independent = CaseStore(store.database.url, owner_id=USER_A)
        barrier.wait(timeout=5)
        try:
            return independent.edit(first.snapshot.case_id, edit(value), first.etag, str(uuid4()))
        except CaseStoreError as exc:
            return exc
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(compete, [4_300_000, 4_400_000]))
    accepted = [item for item in results if not isinstance(item, CaseStoreError)]
    rejected = [item for item in results if isinstance(item, CaseStoreError)]
    assert len(accepted) == len(rejected) == 1
    assert rejected[0].status == 412
    assert store.get(first.snapshot.case_id).model_dump(mode="json") == accepted[0].snapshot.model_dump(mode="json")
    assert counts(owner)["revisions"] == 2


@pytest.mark.parametrize("kind", ["create", "edit"])
def test_simultaneous_identical_operations_create_one_revision(store, command, owner, kind):
    first = store.create(command, str(uuid4())) if kind == "edit" else None
    operation, barrier = str(uuid4()), Barrier(2)
    def submit(_):
        independent = CaseStore(store.database.url, owner_id=USER_A)
        barrier.wait(timeout=5)
        if first:
            return independent.edit(first.snapshot.case_id, edit(), first.etag, operation)
        return independent.create(command, operation)
    with ThreadPoolExecutor(max_workers=2) as executor:
        a, b = list(executor.map(submit, range(2)))
    assert a.snapshot.model_dump(mode="json") == b.snapshot.model_dump(mode="json") and a.etag == b.etag
    assert sorted([a.replayed, b.replayed]) == [False, True]
    assert counts(owner)["revisions"] == (2 if first else 1)


@pytest.mark.parametrize("change", ["value", "rationale", "etag", "case", "action"])
def test_reusing_successful_operation_with_changed_command_conflicts(store, command, owner, change):
    first = store.create(command, str(uuid4()))
    operation = str(uuid4())
    accepted = store.edit(first.snapshot.case_id, edit(), first.etag, operation)
    with pytest.raises(CaseStoreError) as error:
        if change == "action":
            store.create(command, operation)
        else:
            store.edit(str(uuid4()) if change == "case" else first.snapshot.case_id,
                       edit(4_400_000 if change == "value" else 4_300_000,
                            rationale="Changed reason" if change == "rationale" else "Correct supplied amount"),
                       accepted.etag if change == "etag" else first.etag, operation)
    assert error.value.status == 409
    assert counts(owner)["revisions"] == 2


@pytest.mark.parametrize("path,value", [
    ("/years/1/gross_receipts", 4_200_000), ("/years/0/period_start", 2025),
    ("/years/99/gross_receipts", 1), ("/proposed_loan/term_months", 12.5),
    ("/proposed_loan/annual_rate", 1.1), ("/guarantors/0/ownership_percentage", -1),
])
def test_failed_edit_has_no_records_or_reserved_operation(store, command, owner, path, value):
    first = store.create(command, str(uuid4()))
    operation = str(uuid4())
    before = counts(owner)
    with pytest.raises((CaseStoreError, ValueError)):
        store.edit(first.snapshot.case_id, edit(value, path), first.etag, operation)
    assert counts(owner) == before
    assert store.get(first.snapshot.case_id).model_dump(mode="json") == first.snapshot.model_dump(mode="json")
    assert store.edit(first.snapshot.case_id, edit(), first.etag, operation).snapshot.revision == 2


def inject_failure(owner, table, event):
    owner.execute(
        "CREATE FUNCTION spreadline.injected_failure() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'injected failure'; END $$"
    )
    owner.execute(
        f"CREATE TRIGGER injected_failure BEFORE {event} ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION spreadline.injected_failure()"
    )


@pytest.mark.parametrize("table", ["runs", "revisions", "events", "successful_operations", "cases"])
def test_insert_or_head_failure_rolls_back_every_record(store, command, owner, table):
    first = store.create(command, str(uuid4()))
    inject_failure(owner, table, "UPDATE" if table == "cases" else "INSERT")
    before = counts(owner)
    with pytest.raises(CaseStoreError) as error:
        store.edit(first.snapshot.case_id, edit(), first.etag, str(uuid4()))
    assert error.value.code == "storage_error"
    assert counts(owner) == before
    assert store.get(first.snapshot.case_id).model_dump(mode="json") == first.snapshot.model_dump(mode="json")


def test_locked_case_is_busy_rolls_back_and_allows_same_operation_retry(store, command, owner):
    first = store.create(command, str(uuid4()))
    operation = str(uuid4())
    before = counts(owner)
    with owner.transaction():
        owner.execute("SELECT 1 FROM cases WHERE case_id=%s FOR UPDATE", (first.snapshot.case_id,))
        with pytest.raises(CaseStoreError) as error:
            CaseStore(store.database, owner_id=USER_A, timeout=0.05).edit(
                first.snapshot.case_id, edit(), first.etag, operation
            )
        assert error.value.status == 503 and error.value.code == "storage_busy"
    assert counts(owner) == before
    assert store.edit(first.snapshot.case_id, edit(), first.etag, operation).snapshot.revision == 2


def test_busy_operation_is_bounded_and_creates_no_reserved_operation(store, command, owner):
    operation = str(uuid4())
    owner.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"{USER_A}:{operation}",))
    try:
        with pytest.raises(CaseStoreError) as error:
            CaseStore(store.database, owner_id=USER_A, timeout=0.05).create(command, operation)
        assert error.value.status == 503 and error.value.code == "storage_busy"
    finally:
        owner.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (f"{USER_A}:{operation}",))
    assert counts(owner)["revisions"] == 0
    assert store.create(command, operation).snapshot.revision == 1


def test_creation_failure_rolls_back_case_and_all_history(store, command, owner):
    inject_failure(owner, "successful_operations", "INSERT")
    with pytest.raises(CaseStoreError) as error:
        store.create(command, str(uuid4()))
    assert error.value.code == "storage_error"
    assert all(count == 0 for count in counts(owner).values())


def test_assessment_failure_leaves_no_records_or_reserved_key(store, command, owner, monkeypatch):
    def overflow(*args):
        raise OverflowError("calculation overflow")
    operation = str(uuid4())
    monkeypatch.setattr(store, "assessment_operation", overflow)
    with pytest.raises(CaseStoreError) as error:
        store.create(command, operation)
    assert error.value.status == 422
    assert all(count == 0 for count in counts(owner).values())
    monkeypatch.setattr(store, "assessment_operation", assess_commercial)
    assert not store.create(command, operation).replayed


def test_stored_run_metadata_and_blobs_never_change_with_later_policy(store, command, owner):
    first = store.create(command, str(uuid4()))
    query = "SELECT * FROM runs WHERE run_id=%s"
    before = owner.execute(query, (first.snapshot.run_id,)).fetchone()
    later = CaseStore(store.database, owner_id=USER_A,
                      policy_provider=lambda: replace(DEFAULT_POLICY, version="later-policy", commercial_min_dscr=4))
    second = later.edit(first.snapshot.case_id, edit(), first.etag, str(uuid4()))
    assert second.snapshot.assessment["policy_snapshot"]["version"] == "later-policy"
    assert first.snapshot.assessment["policy_snapshot"]["version"] == DEFAULT_POLICY.version
    assert owner.execute(query, (first.snapshot.run_id,)).fetchone() == before
    recording = first.snapshot.recording
    import platform
    from importlib.metadata import version
    assert recording.python_version == platform.python_version()
    assert recording.sqlite_version is None
    assert recording.database_version.startswith("PostgreSQL ")
    assert "sqlite_version" not in recording.model_dump(mode="json")
    assert recording.packages["pydantic"] == version("pydantic")
    assert recording.packages["psycopg"] == version("psycopg")
    assert len(recording.dependency_baseline_sha256) == 64
    assert recording.source_status == "development_unverified" and recording.source_revision is None


def test_replay_uses_retained_policy_without_writing(store, command, owner):
    first = store.create(command, str(uuid4()))
    later = CaseStore(store.database, owner_id=USER_A,
                      policy_provider=lambda: replace(DEFAULT_POLICY, version="future", commercial_min_dscr=4))
    before = counts(owner)
    assert later.replay(first.snapshot.case_id, 1).status == "matched"
    assert counts(owner) == before


def test_unsupported_calculation_remains_readable_and_replay_unavailable(database_url, command):
    def future(request, policy):
        return assess_commercial(request, policy).model_copy(update={"calculation_version": "unknown-calculation-v9"})
    store = CaseStore(database_url, owner_id=USER_A, assessment_operation=future)
    first = store.create(command, str(uuid4()))
    reopened = restart(store)
    assert reopened.get(first.snapshot.case_id).model_dump(mode="json") == first.snapshot.model_dump(mode="json")
    assert reopened.replay(first.snapshot.case_id, 1).status == "replay_unavailable"


@pytest.mark.parametrize("kind,expected", [("financial_noise", "mismatch"), ("raw_comparison", "mismatch"),
                                          ("threshold", "mismatch"), ("outcome", "mismatch"), ("trace_reference", "mismatch")])
def test_decimal_replay_never_hides_financial_decision_or_structure_changes(store, command, kind, expected):
    first = store.create(command, str(uuid4()))
    def changed(request, policy):
        result = assess_commercial(request, policy)
        if kind == "financial_noise":
            result.current_facts.dscr.raw_value += Decimal("1e-13")
        elif kind == "raw_comparison":
            result.decision.factors[0].raw_value += Decimal("1e-13")
        elif kind == "threshold":
            result.decision.factors[0].threshold += Decimal("1e-13")
        elif kind == "outcome":
            result.decision.outcome = "review"
        else:
            result.calculation_trace[0].operands[0].reference = "/years/0/wrong"
        return result
    store.assessment_operation = changed
    replay = store.replay(first.snapshot.case_id, 1)
    assert replay.status == expected
    assert bool(replay.differences) == (expected == "mismatch")


@pytest.mark.parametrize("kind", ["unmigrated", "edited_migration", "unknown_migration"])
def test_unmigrated_or_mismatched_databases_are_refused_without_changes(store, command, owner, kind):
    store.create(command, str(uuid4()))
    if kind == "unmigrated":
        owner.execute("ALTER TABLE schema_migrations RENAME TO schema_migrations_moved")
    elif kind == "edited_migration":
        owner.execute("UPDATE schema_migrations SET checksum=%s", ("0" * 64,))
    else:
        owner.execute("INSERT INTO schema_migrations (version,name,checksum) VALUES (99,'future',%s)", ("0" * 64,))
    before = counts(owner)
    with pytest.raises(CaseStoreError) as error:
        restart(store).create(command, str(uuid4()))
    assert error.value.status == 503 and error.value.code == "storage_schema"
    assert counts(owner) == before


@pytest.mark.parametrize("table", ["revisions", "runs", "events", "successful_operations"])
@pytest.mark.parametrize("verb", ["UPDATE", "DELETE"])
def test_database_rejects_direct_history_mutation(store, command, owner, table, verb):
    store.create(command, str(uuid4()))
    column = {"revisions": "input_hash", "runs": "payload_hash", "events": "event_json",
              "successful_operations": "command_hash"}[table]
    statement = f"UPDATE {table} SET {column}={column}" if verb == "UPDATE" else f"DELETE FROM {table}"
    with pytest.raises(psycopg.errors.RestrictViolation, match="immutable case history"):
        owner.execute(statement)
    with pytest.raises(psycopg.errors.RestrictViolation, match="immutable case history"):
        owner.execute(f"TRUNCATE {table} CASCADE")
    with psycopg.connect(store.database.url, autocommit=True) as api_role:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            api_role.execute(f"SET search_path=spreadline; {statement}")
    assert store.verify()["revisions"] == 1


def test_case_row_allows_only_head_movement(store, command, owner):
    first = store.create(command, str(uuid4()))
    for column, value in (("borrower_name", "Renamed"), ("created_at", "2000-01-01T00:00:00+00:00"),
                          ("owner_id", USER_B)):
        with pytest.raises(psycopg.errors.RestrictViolation):
            owner.execute(f"UPDATE cases SET {column}=%s WHERE case_id=%s", (value, first.snapshot.case_id))
    with pytest.raises(psycopg.errors.RestrictViolation):
        owner.execute("DELETE FROM cases")


def test_listing_pages_are_bounded_stable_and_case_scoped(store, command):
    created = [store.create(command, str(uuid4())) for _ in range(3)]
    first = store.list_cases(limit=2)
    assert [row.case_id for row in first.items] == [row.snapshot.case_id for row in reversed(created[1:])]
    extra = store.create(command, str(uuid4()))
    second = store.list_cases(limit=2, after=first.next_cursor)
    assert [row.case_id for row in second.items] == [created[0].snapshot.case_id]
    assert second.next_cursor is None
    assert "assessment" not in first.items[0].model_dump(mode="json")
    case = created[0]
    a = store.edit(case.snapshot.case_id, edit(), case.etag, str(uuid4()))
    store.edit(case.snapshot.case_id, edit(4_400_000), a.etag, str(uuid4()))
    page = store.list_revisions(case.snapshot.case_id, limit=2)
    assert [row.revision for row in page.items] == [3, 2]
    assert [row.revision for row in store.list_revisions(case.snapshot.case_id, after=page.next_cursor).items] == [1]
    with pytest.raises(CaseStoreError) as error:
        store.list_revisions(extra.snapshot.case_id, after=page.next_cursor)
    assert error.value.status == 400


@pytest.mark.parametrize("value", [True, "100", 0, 101, -1, 1.5])
def test_invalid_page_sizes_are_rejected(store, value):
    with pytest.raises(CaseStoreError) as error:
        store.list_cases(limit=value)
    assert error.value.status == 400


def test_revision_cursor_outside_integer_range_is_400(store, command):
    import base64
    first = store.create(command, str(uuid4()))
    cursor = base64.urlsafe_b64encode(json.dumps({"kind": "revisions", "version": 1,
                                                "case_id": first.snapshot.case_id, "revision": 10**40}).encode()).decode().rstrip("=")
    with pytest.raises(CaseStoreError) as error:
        store.list_revisions(first.snapshot.case_id, after=cursor)
    assert error.value.status == 400


@pytest.mark.parametrize("corruption", ["invalid_json", "nonobject"])
def test_corrupt_operation_is_integrity_error_instead_of_retry_conflict(store, command, owner, corruption):
    from app.cases import _hash
    operation = str(uuid4())
    store.create(command, operation)
    if corruption == "invalid_json":
        corrupt(owner, "UPDATE successful_operations SET command_json=%s", ("{bad",))
    else:
        corrupt(owner, "UPDATE successful_operations SET command_json=%s,command_hash=%s", ("[]", _hash([])))
    with pytest.raises(CaseStoreError) as error:
        store.create(command, operation)
    assert error.value.status == 503 and error.value.code == "storage_integrity"


def test_missing_event_is_corrupt_history(store, command, owner):
    first = store.create(command, str(uuid4()))
    corrupt(owner, "DELETE FROM events")
    with pytest.raises(CaseStoreError) as error:
        store.get(first.snapshot.case_id)
    assert error.value.status == 503 and error.value.code == "storage_integrity"
    with pytest.raises(CaseStoreError):
        store.verify()


def test_changed_payload_hash_is_detected(store, command, owner):
    first = store.create(command, str(uuid4()))
    corrupt(owner, "UPDATE runs SET payload_hash=%s", ("0" * 64,))
    with pytest.raises(CaseStoreError) as error:
        store.get(first.snapshot.case_id)
    assert error.value.code == "storage_integrity"
    with pytest.raises(CaseStoreError):
        store.verify()


def test_operator_cli_verifies_every_owner_and_reports_failure(store, command, owner, owner_database_url):
    import os
    import subprocess
    import sys
    store.create(command, str(uuid4()))
    CaseStore(store.database, owner_id=USER_B).create(command, str(uuid4()))
    root = Path(__file__).resolve().parents[1]
    def run(*args):
        env = {**os.environ, "SPREADLINE_MIGRATION_URL": owner_database_url}
        return subprocess.run([sys.executable, "-m", "tools.case_store", *args], cwd=root,
                              capture_output=True, text=True, env=env)
    verified = run("verify")
    assert verified.returncode == 0, verified.stderr
    assert json.loads(verified.stdout) | {} == json.loads(verified.stdout)
    assert json.loads(verified.stdout)["owners"] == 2 and json.loads(verified.stdout)["revisions"] == 2
    one = run("verify", "--owner", USER_B)
    assert one.returncode == 0 and json.loads(one.stdout)["cases"] == 1
    corrupt(owner, "UPDATE runs SET payload_hash=%s", ("0" * 64,))
    failed = run("verify")
    assert failed.returncode == 1 and json.loads(failed.stderr)["error"] == "storage_integrity"


@pytest.mark.parametrize("path,value,basis,unit", [
    ("/years/0/interest_expense", 59_000, "annual_financials", "USD dollars"),
    ("/existing_debt/cpltd_annual", 60_000, "current_assumptions", "USD dollars"),
    ("/existing_debt/operating_lease_annual", 25_000, "current_assumptions", "USD dollars"),
    ("/proposed_loan/amount", 550_000, "current_assumptions", "USD dollars"),
    ("/proposed_loan/annual_rate", 0.11, "current_assumptions", "decimal fraction"),
    ("/proposed_loan/term_months", 132, "current_assumptions", "months"),
    ("/guarantors/0/ownership_percentage", 0.95, "current_assumptions", "decimal fraction"),
    ("/guarantors/0/wages", 70_000, "current_assumptions", "USD dollars"),
    ("/working_capital/ar_increase", 150_000, "working_capital", "USD dollars"),
])
def test_edit_context_and_api_units_are_derived_from_base(store, command, path, value, basis, unit):
    first = store.create(command, str(uuid4()))
    second = store.edit(first.snapshot.case_id, edit(value, path), first.etag, str(uuid4()))
    event = second.snapshot.event
    assert event.context.basis == basis and event.context.unit == unit
    if path == "/proposed_loan/term_months":
        assert type(event.after) is int and event.after == value
    else:
        assert wire_decimal(event.after) == Decimal(str(value))
    if basis == "annual_financials":
        assert event.context.period_start == "2024-01-01"
    elif basis == "working_capital":
        assert event.context.period_start == "2025-01-01"
    else:
        assert event.context.period_start is None
    if path.startswith("/guarantors/"):
        assert event.context.guarantor_index == 0 and event.context.guarantor_name == "Dana Alpine"
    assert store.verify()["revisions"] == 2


@pytest.mark.parametrize("owner_id", ["", "not-a-uuid", USER_A.upper(), "{" + USER_A + "}"])
def test_store_requires_canonical_owner_uuid(database_url, owner_id):
    with pytest.raises(ValueError):
        CaseStore(database_url, owner_id=owner_id)


@pytest.mark.parametrize("message", [
    # Shapes libpq produced on Render for malformed URLs (secret replaced by a synthetic one).
    'missing key/value separator "=" in URI query parameter: "!s3cr3tPassw0rd@aws-1-us-west-2.pooler.supabase.com:5432/postgres"',
    'unexpected spaces found in "postgres.ref:s3cr3tPassw0rd @aws-1-us-west-2.pooler.supabase.com:5432/postgres", use percent-encoded spaces (%20) instead',
    'invalid connection option in postgresql://postgres.ref:s3cr3tPassw0rd@host:5432/postgres',
])
def test_pool_connection_errors_never_log_url_or_password_fragments(caplog, message):
    import logging

    with caplog.at_level(logging.WARNING, logger="psycopg.pool"):
        logging.getLogger("psycopg.pool").warning("error connecting in %r: %s", "spreadline", message)
    assert "error connecting in 'spreadline'" in caplog.text
    assert "s3cr3tPassw0rd" not in caplog.text and "pooler.supabase.com" not in caplog.text


def test_redaction_keeps_plain_names_and_addresses():
    from app.database import redact_connection_details

    kept = 'password authentication failed for user "spreadline_app" at "10.0.0.1"'
    assert redact_connection_details(kept) == kept
