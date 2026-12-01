"""Retention crosses CaseStore and preserves the exact reviewed preview, on real Postgres."""
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from accounts import USER_A, USER_B
from app.case_contracts import CaseCreate, CaseEdit
from app.cases import CaseStore, CaseStoreError
from app.config import DEFAULT_POLICY
from app.database import close_all
from app.scenario_contracts import ScenarioPreviewCommand
from app.scenarios import preview_commercial_scenarios
from financial_assertions import wire_decimal
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
TABLES = ("cases", "revisions", "runs", "events", "successful_operations", "scenario_comparisons",
          "scenario_comparison_operations")
COMPARISON_TABLES = ("scenario_comparisons", "scenario_comparison_operations")


@pytest.fixture
def owner(owner_database_url):
    """Superuser connection to the same database: raw reads, locks and offline-corruption simulation."""
    with psycopg.connect(owner_database_url, autocommit=True, row_factory=dict_row) as connection:
        connection.execute("SET search_path = spreadline")
        yield connection


@pytest.fixture
def case_create():
    return CaseCreate.model_validate_json(json.dumps({
        "input": json.loads((ROOT / "fixtures/alpine_dated.json").read_text()),
        "rationale": "Synthetic retention baseline"}))


@pytest.fixture
def saved(database_url, case_create):
    store = CaseStore(database_url, owner_id=USER_A)
    return store, store.create(case_create, str(uuid4())), case_create


def command(baseline, **shocks):
    from app.comparison_contracts import ComparisonCreate
    preview_command = ScenarioPreviewCommand.model_validate_json(json.dumps({
        "schema_version": "commercial-scenario-preview-v2", "baseline_run_id": baseline.run_id,
        "scenarios": [{"scenario_key": "downside", "name": "Revenue down 10%", "rationale": "Other assumptions held fixed",
                       "assumptions": {"revenue_change": "-0.1", "cogs_change": "0", "operating_expense_change": "0",
                                       "proposed_rate_change_bps": "0", **shocks}}]}))
    preview = preview_commercial_scenarios(baseline, preview_command)
    create = ComparisonCreate.model_validate_json(json.dumps({**preview_command.model_dump(mode="json"),
        "schema_version": "commercial-scenario-comparison-create-v2", "expected_preview_fingerprint": preview.fingerprint.value}))
    return create, preview.model_dump(mode="json")


def counts(owner):
    return {table: owner.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] for table in TABLES}


def dump(owner):
    """Every comparison row, for proving that failed reads and writes repaired nothing."""
    return {table: owner.execute(f"SELECT * FROM {table} ORDER BY comparison_id").fetchall() for table in COMPARISON_TABLES}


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


def inject_failure(owner, table, event):
    owner.execute(
        "CREATE FUNCTION spreadline.injected_failure() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'injected failure'; END $$"
    )
    owner.execute(
        f"CREATE TRIGGER injected_failure BEFORE {event} ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION spreadline.injected_failure()"
    )


def retain(store, baseline, create, key=None):
    return store.retain_comparison(baseline.case_id, baseline.revision, create, key or str(uuid4()))


def test_retained_preview_is_original_one_batch_without_case_history_changes(saved, owner):
    store, first, _ = saved
    create, preview = command(first.snapshot)
    before = counts(owner)
    receipt = retain(store, first.snapshot, create)
    assert receipt.status == 201 and not receipt.replayed
    assert receipt.record.persisted is True and receipt.record.preview == preview
    assert receipt.record.actor == USER_A
    assert receipt.record.recording == store.recording
    assert receipt.record.recording.database_version.startswith("PostgreSQL ")
    projected = receipt.record.preview["scenarios"][0]["current_facts"]
    assert wire_decimal(projected["ordinary_business_income"]["raw_value"]) == 3000
    assert wire_decimal(projected["ebitda"]["raw_value"]) == 210000
    assert wire_decimal(projected["uca_cash_flow"]["raw_value"]) == -35000
    assert counts(owner) == {**before, "scenario_comparisons": 1, "scenario_comparison_operations": 1}
    assert {str(row["owner_id"]) for rows in dump(owner).values() for row in rows} == {USER_A}
    assert store.get(first.snapshot.case_id).model_dump(mode="json") == first.snapshot.model_dump(mode="json")
    assert store.get_comparison(first.snapshot.case_id, receipt.record.comparison_id) == receipt.record
    assert store.verify()["scenario_comparisons"] == 1


def test_lost_response_after_restart_new_head_policy_and_unsupported_definitions_never_calculates(saved, monkeypatch):
    store, first, case_create = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    accepted = retain(store, first.snapshot, create, key)
    store.edit(first.snapshot.case_id, CaseEdit(field_path="/years/1/gross_receipts", new_value=4300000,
                                              rationale="Later supplied correction"), first.etag, str(uuid4()))
    case_key = str(uuid4())
    created = store.create(case_create, case_key)
    def unavailable(*args, **kwargs):
        raise AssertionError("Original response must not calculate")
    reopened = restart(store, assessment_operation=unavailable,
                       policy_provider=lambda: replace(DEFAULT_POLICY, version="later", commercial_min_dscr=4))
    import app.scenarios as scenarios
    monkeypatch.setattr(scenarios, "CALCULATION_VERSION", "unsupported-current-definition")
    retried = retain(reopened, first.snapshot, create, key)
    assert retried.replayed and retried.record == accepted.record and retried.etag == accepted.etag
    assert reopened.get_comparison(first.snapshot.case_id, accepted.record.comparison_id) == accepted.record
    # Both kinds of original receipt survive the restart.
    case_retry = reopened.create(case_create, case_key)
    assert case_retry.replayed and case_retry.etag == created.etag and case_retry.snapshot == created.snapshot
    assert reopened.verify()["scenario_comparisons"] == 1


@pytest.mark.parametrize("change", ["case", "revision", "run", "shock", "name", "rationale", "fingerprint", "action"])
def test_successful_global_key_conflicts_with_changed_command(saved, owner, change):
    from app.comparison_contracts import ComparisonCreate
    store, first, case_create = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    retain(store, first.snapshot, create, key)
    changed = create.model_dump(mode="json")
    if change in ("name", "rationale"):
        changed["scenarios"][0][change] = "Changed review text"
    elif change == "shock":
        changed["scenarios"][0]["assumptions"]["cogs_change"] = "0.1"
    elif change == "run":
        changed["baseline_run_id"] = str(uuid4())
    elif change == "fingerprint":
        changed["expected_preview_fingerprint"] = "0" * 64
    changed = ComparisonCreate.model_validate_json(json.dumps(changed))
    with pytest.raises(CaseStoreError) as error:
        if change == "action":
            store.create(case_create, key)
        else:
            store.retain_comparison(str(uuid4()) if change == "case" else first.snapshot.case_id,
                                    2 if change == "revision" else 1, changed, key)
    assert error.value.code == "operation_conflict" and error.value.status == 409
    assert counts(owner)["scenario_comparisons"] == 1


def test_case_key_conflicts_before_preview_and_failed_fingerprint_reserves_nothing(saved, owner):
    store, first, case_create = saved
    create, _ = command(first.snapshot)
    case_key = str(uuid4())
    store.create(case_create, case_key)
    with pytest.raises(CaseStoreError) as error:
        retain(store, first.snapshot, create, case_key)
    assert error.value.code == "operation_conflict"
    key = str(uuid4())
    with pytest.raises(CaseStoreError) as error:
        retain(store, first.snapshot, create.model_copy(update={"expected_preview_fingerprint": "0" * 64}), key)
    assert error.value.code == "preview_changed"
    assert counts(owner)["scenario_comparisons"] == counts(owner)["scenario_comparison_operations"] == 0
    assert not retain(store, first.snapshot, create, key).replayed


def test_historical_baseline_remains_eligible_and_new_keys_create_new_comparisons(saved):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    store.edit(first.snapshot.case_id, CaseEdit(field_path="/years/1/gross_receipts", new_value=4300000,
                                              rationale="Later supplied correction"), first.etag, str(uuid4()))
    a, b = retain(store, first.snapshot, create), retain(store, first.snapshot, create)
    assert a.record.comparison_id != b.record.comparison_id
    assert a.record.baseline_revision == b.record.baseline_revision == 1
    assert a.record.preview == b.record.preview
    assert store.get(first.snapshot.case_id).revision == 2


@pytest.mark.parametrize("changed", [False, True])
def test_competing_connections_have_one_acceptance_and_exact_retry_or_conflict(saved, owner, changed):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    other, _ = command(first.snapshot, cogs_change="0.1")
    barrier, key = Barrier(2), str(uuid4())
    def submit(number):
        independent = CaseStore(store.database.url, owner_id=USER_A)
        barrier.wait(timeout=5)
        try:
            return retain(independent, first.snapshot, other if changed and number else create, key)
        except CaseStoreError as exc:
            return exc
    with ThreadPoolExecutor(max_workers=2) as executor:
        a, b = executor.map(submit, range(2))
    if changed:
        errors = [item for item in (a, b) if isinstance(item, CaseStoreError)]
        assert len(errors) == 1 and errors[0].code == "operation_conflict"
    else:
        assert a.record == b.record and sorted([a.replayed, b.replayed]) == [False, True]
    assert counts(owner)["scenario_comparisons"] == counts(owner)["scenario_comparison_operations"] == 1


@pytest.mark.parametrize("table", ["scenario_comparisons", "scenario_comparison_operations"])
def test_insert_failure_rolls_back_batch_and_key_then_allows_retry(saved, owner, table):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    before, key = counts(owner), str(uuid4())
    inject_failure(owner, table, "INSERT")
    with pytest.raises(CaseStoreError) as error:
        retain(store, first.snapshot, create, key)
    assert error.value.code == "storage_error" and counts(owner) == before
    owner.execute(f"DROP TRIGGER injected_failure ON {table}")
    assert not retain(store, first.snapshot, create, key).replayed


def test_locked_baseline_is_busy_and_rolls_back_comparison_and_key(saved, owner):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    before, key = counts(owner), str(uuid4())
    with owner.transaction():
        # The comparison's foreign key must share-lock its baseline revision; this lock blocks it mid-write.
        owner.execute("SELECT 1 FROM revisions WHERE case_id=%s FOR UPDATE", (first.snapshot.case_id,))
        with pytest.raises(CaseStoreError) as error:
            retain(CaseStore(store.database, owner_id=USER_A, timeout=0.05), first.snapshot, create, key)
        assert error.value.status == 503 and error.value.code == "storage_busy"
    assert counts(owner) == before
    assert not retain(store, first.snapshot, create, key).replayed


def test_busy_operation_key_is_bounded_and_reserves_nothing(saved, owner):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    before, key = counts(owner), str(uuid4())
    owner.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (f"{USER_A}:{key}",))
    try:
        with pytest.raises(CaseStoreError) as error:
            retain(CaseStore(store.database, owner_id=USER_A, timeout=0.05), first.snapshot, create, key)
        assert error.value.status == 503 and error.value.code == "storage_busy"
    finally:
        owner.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (f"{USER_A}:{key}",))
    assert counts(owner) == before
    assert not retain(store, first.snapshot, create, key).replayed


def test_uuid_forms_normalize_before_retry_hashing(saved):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    original = retain(store, first.snapshot, create, key)
    retry = store.retain_comparison(first.snapshot.case_id.upper(), 1,
                                    create.model_copy(update={"baseline_run_id": first.snapshot.run_id.upper()}), key.upper())
    assert retry.replayed and retry.record == original.record and retry.etag == original.etag


@pytest.mark.parametrize("change", ["wrong_run", "changed_name", "invalid_later"])
def test_new_invalid_batch_never_reserves_key(saved, owner, change):
    from app.comparison_contracts import ComparisonCreate
    store, first, _ = saved
    create, _ = command(first.snapshot)
    data = create.model_dump(mode="json")
    if change == "wrong_run":
        data["baseline_run_id"] = str(uuid4())
    elif change == "changed_name":
        data["scenarios"][0]["name"] = "Changed reviewed name"
    else:
        data["scenarios"].append({**deepcopy(data["scenarios"][0]), "scenario_key": "overflow"})
        data["scenarios"][1]["assumptions"]["revenue_change"] = "1e30"
    bad = ComparisonCreate.model_validate_json(json.dumps(data))
    key, before = str(uuid4()), counts(owner)
    with pytest.raises(CaseStoreError) as error:
        retain(store, first.snapshot, bad, key)
    assert error.value.code == {"wrong_run": "baseline_run_mismatch", "changed_name": "preview_changed", "invalid_later": "scenario_invalid"}[change]
    assert counts(owner) == before
    assert not retain(store, first.snapshot, create, key).replayed


@pytest.mark.parametrize("multibyte", [False, True])
def test_record_byte_cap_accepts_exact_limit_rejects_one_byte_over_and_keeps_key_free(saved, owner, multibyte):
    from app.cases import _canonical
    from app.comparison_storage import MAX_COMPARISON_BYTES, serialize_comparison
    store, first, _ = saved
    create, _ = command(first.snapshot)
    reference = retain(store, first.snapshot, create)
    metadata = store.recording.model_copy(update={"packages": {**store.recording.packages, "synthetic_padding": ""}})
    overhead = len(_canonical(metadata.model_dump(mode="json")).encode()) - len(_canonical(store.recording.model_dump(mode="json")).encode())
    padding_bytes = MAX_COMPARISON_BYTES - len(serialize_comparison(reference.record).encode()) - overhead
    padding = "€" * (padding_bytes // 3) + "x" * (padding_bytes % 3) if multibyte else "x" * padding_bytes
    metadata.packages["synthetic_padding"] = padding + "x"
    padded = CaseStore(store.database, owner_id=USER_A, recording=metadata)
    before, key = counts(owner), str(uuid4())
    with pytest.raises(CaseStoreError) as error:
        retain(padded, first.snapshot, create, key)
    assert error.value.code == "comparison_payload_limit" and counts(owner) == before
    metadata.packages["synthetic_padding"] = padding
    accepted = retain(padded, first.snapshot, create, key)
    assert len(serialize_comparison(accepted.record).encode()) == MAX_COMPARISON_BYTES
    assert not accepted.replayed
    assert store.get_comparison(first.snapshot.case_id, accepted.record.comparison_id) == accepted.record


@pytest.mark.parametrize("table", ["scenario_comparisons", "scenario_comparison_operations"])
@pytest.mark.parametrize("verb", ["UPDATE", "DELETE"])
def test_direct_history_mutation_is_rejected(saved, owner, table, verb):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    retain(store, first.snapshot, create)
    statement = f"UPDATE {table} SET comparison_id=comparison_id" if verb == "UPDATE" else f"DELETE FROM {table}"
    with pytest.raises(psycopg.errors.RestrictViolation, match="immutable scenario comparison"):
        owner.execute(statement)
    with pytest.raises(psycopg.errors.RestrictViolation, match="immutable scenario comparison"):
        owner.execute(f"TRUNCATE {table} CASCADE")
    with psycopg.connect(store.database.url, autocommit=True) as api_role:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            api_role.execute(f"SET search_path=spreadline; {statement}")
    assert store.verify()["scenario_comparisons"] == 1


def insert(owner, table, row):
    columns = list(row)
    owner.execute(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join(['%s'] * len(columns))})",
                  [row[column] for column in columns])


@pytest.mark.parametrize("direction", ["case_to_comparison", "comparison_to_case"])
def test_sql_guards_enforce_global_operation_namespace(saved, owner, direction):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    retain(store, first.snapshot, create)
    source, target = (("successful_operations", "scenario_comparison_operations") if direction == "case_to_comparison"
                      else ("scenario_comparison_operations", "successful_operations"))
    key = owner.execute(f"SELECT operation_id FROM {source}").fetchone()["operation_id"]
    row = owner.execute(f"SELECT * FROM {target}").fetchone()
    with pytest.raises(psycopg.errors.UniqueViolation, match="operation ID already used"):
        insert(owner, target, {**row, "operation_id": key})


@pytest.mark.parametrize("field,value", [("case_id", str(uuid4())), ("baseline_revision", 2),
                                         ("baseline_run_id", str(uuid4())), ("owner_id", USER_B)])
def test_sql_foreign_key_rejects_wrong_baseline_tuple(saved, owner, field, value):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    retain(store, first.snapshot, create)
    row = owner.execute("SELECT * FROM scenario_comparisons").fetchone()
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        insert(owner, "scenario_comparisons", {**row, "comparison_id": str(uuid4()), field: value})
    assert store.verify()["scenario_comparisons"] == 1


def test_pagination_is_bounded_with_tied_times_and_case_scoped_cursor(saved, monkeypatch):
    from datetime import datetime, timezone

    import app.comparison_storage as storage
    store, first, case_create = saved
    create, _ = command(first.snapshot)
    class FixedClock:
        @staticmethod
        def now(*unused):
            return datetime(2026, 10, 7, 10, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(storage, "datetime", FixedClock)
    accepted = [retain(store, first.snapshot, create) for _ in range(4)]
    expected = sorted((r.record.comparison_id for r in accepted), reverse=True)
    page = store.list_comparisons(first.snapshot.case_id, limit=2)
    assert [item.comparison_id for item in page.items] == expected[:2]
    assert page.items[0].scenario_count == 1
    assert page.items[0].scenarios[0].name == create.scenarios[0].name
    assert "preview" not in page.items[0].model_dump(mode="json") and "recording" not in page.items[0].model_dump(mode="json")
    page2 = store.list_comparisons(first.snapshot.case_id, limit=2, after=page.next_cursor)
    assert [item.comparison_id for item in page2.items] == expected[2:]
    assert page2.next_cursor is None
    other = store.create(case_create, str(uuid4())).snapshot
    with pytest.raises(CaseStoreError) as error:
        store.list_comparisons(other.case_id, after=page.next_cursor)
    assert error.value.code == "invalid_cursor"
    with pytest.raises(CaseStoreError) as error:
        store.get_comparison(other.case_id, accepted[0].record.comparison_id)
    assert error.value.status == 404


@pytest.mark.parametrize("value", [True, "25", 0, 101, -1, 1.5])
def test_comparison_page_limit_rejects_invalid_values(saved, value):
    store, first, _ = saved
    with pytest.raises(CaseStoreError) as error:
        store.list_comparisons(first.snapshot.case_id, limit=value)
    assert error.value.code == "invalid_limit"


@pytest.mark.parametrize("cursor", ["", "!", "A" * 513, "e30", "bm90LWpzb24"])
def test_comparison_cursor_rejects_invalid_values(saved, cursor):
    store, first, _ = saved
    with pytest.raises(CaseStoreError) as error:
        store.list_comparisons(first.snapshot.case_id, after=cursor)
    assert error.value.code == "invalid_cursor"


def content_hash(payload):
    from hashlib import sha256
    return sha256(json.dumps({"serialization_version": "scenario-comparison-json-v1", "payload": payload},
                             sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()).hexdigest()


@pytest.mark.parametrize("corruption", ["record_json", "record_hash", "canonical", "storage_version", "baseline", "fingerprint", "assumption_type", "baseline_type",
                                       "command_json", "command_hash", "command_link", "etag", "missing_operation"])
def test_read_retry_and_verify_detect_broken_content_without_repair(saved, owner, corruption):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    accepted = retain(store, first.snapshot, create, key)
    raw = accepted.record.model_dump(mode="json")
    from app.cases import _canonical
    if corruption.startswith("command"):
        op = owner.execute("SELECT command_json FROM scenario_comparison_operations").fetchone()["command_json"]
        data = json.loads(op)
        if corruption == "command_link":
            data["command"]["scenarios"][0]["rationale"] = "Changed offline explanation"
        corrupt(owner, "UPDATE scenario_comparison_operations SET command_json=%s,command_hash=%s",
                ("{bad" if corruption == "command_json" else _canonical(data),
                 "0" * 64 if corruption == "command_hash" else content_hash(data)))
    elif corruption == "etag":
        corrupt(owner, "UPDATE scenario_comparison_operations SET etag=%s", ('"wrong"',))
    elif corruption == "missing_operation":
        corrupt(owner, "DELETE FROM scenario_comparison_operations")
    else:
        if corruption == "storage_version":
            raw["storage_serialization_version"] = "unknown-json-v9"
        elif corruption == "baseline":
            raw["preview"]["baseline"]["assessment"]["policy_snapshot"]["commercial_min_dscr"] = 99
        elif corruption == "fingerprint":
            raw["preview"]["fingerprint"]["value"] = "0" * 64
        elif corruption == "assumption_type":
            raw["preview"]["scenarios"][0]["assumptions"]["cogs_change"] = False
        elif corruption == "baseline_type":
            raw["preview"]["baseline"]["assessment"]["normalized_input"]["years"][0]["section_179"] = False
        if corruption in ("storage_version", "baseline", "fingerprint", "assumption_type", "baseline_type"):
            raw["payload_hash"] = content_hash({k: v for k, v in raw.items() if k != "payload_hash"})
            etag = f'"scenario-comparison-json-v1:{raw["case_id"]}:{raw["comparison_id"]}:{raw["payload_hash"]}"'
            corrupt(owner, "UPDATE scenario_comparison_operations SET etag=%s", (etag,))
        text = "{bad" if corruption == "record_json" else _canonical(raw)
        if corruption == "canonical":
            text += " "
        corrupt(owner, "UPDATE scenario_comparisons SET record_json=%s,payload_hash=%s",
                (text, "0" * 64 if corruption == "record_hash" else raw["payload_hash"]))
    before = dump(owner)
    for operation in (lambda: store.get_comparison(first.snapshot.case_id, accepted.record.comparison_id),
                      lambda: retain(store, first.snapshot, create, key), store.verify):
        with pytest.raises(CaseStoreError) as error:
            operation()
        assert error.value.status == 503 and error.value.code == "storage_integrity"
    assert dump(owner) == before


def test_unsupported_retained_scenario_definition_remains_readable_and_retryable(saved, owner):
    """A consistent future-definition record uses the same known storage envelope."""
    from hashlib import sha256

    from app.cases import _canonical
    from app.comparison_contracts import ComparisonCreate
    store, first, _ = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    accepted = retain(store, first.snapshot, create, key)
    raw = accepted.record.model_dump(mode="json")
    preview = raw["preview"]
    preview["scenario_definition_version"] = "unsupported-scenario-definition-v9"
    preview["calculation_version"] = "unsupported-projection-v9"
    baseline = preview["baseline"]
    content = {"baseline_identity": {k: baseline[k] for k in ("case_id", "revision", "run_id")},
               "payload_hash": baseline["payload_hash"], "normalized_command": create.preview_command().model_dump(mode="json"),
               "policy_snapshot": preview["policy_snapshot"], "versions": {
                   "schema": preview["schema_version"], "calculation": preview["calculation_version"],
                   "definition": preview["scenario_definition_version"], "serialization": preview["serialization_version"]}}
    fingerprint = sha256(_canonical(content).encode()).hexdigest()
    preview["fingerprint"]["value"] = fingerprint
    raw["payload_hash"] = content_hash({k: v for k, v in raw.items() if k != "payload_hash"})
    etag = f'"scenario-comparison-json-v1:{first.snapshot.case_id}:{raw["comparison_id"]}:{raw["payload_hash"]}"'
    create = ComparisonCreate.model_validate_json(_canonical({**create.model_dump(mode="json"), "expected_preview_fingerprint": fingerprint}))
    data = dict(action="retain_comparison", case_id=first.snapshot.case_id, revision=1, command=create.model_dump(mode="json"))
    corrupt(owner, "UPDATE scenario_comparisons SET record_json=%s,payload_hash=%s,preview_fingerprint=%s",
            (_canonical(raw), raw["payload_hash"], fingerprint))
    corrupt(owner, "UPDATE scenario_comparison_operations SET command_json=%s,command_hash=%s,etag=%s",
            (_canonical(data), content_hash(data), etag))
    def unavailable(*args):
        raise AssertionError("Must not recalculate an original comparison")
    reopened = restart(store, assessment_operation=unavailable)
    assert reopened.get_comparison(first.snapshot.case_id, raw["comparison_id"]).model_dump(mode="json") == raw
    assert retain(reopened, first.snapshot, create, key).record.model_dump(mode="json") == raw
    assert reopened.verify()["scenario_comparisons"] == 1


def test_global_key_conflicts_across_case_edits_in_both_directions(saved):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    retain(store, first.snapshot, create, key)
    edit = CaseEdit(field_path="/years/1/gross_receipts", new_value=4300000, rationale="Synthetic correction")
    with pytest.raises(CaseStoreError) as error:
        store.edit(first.snapshot.case_id, edit, first.etag, key)
    assert error.value.code == "operation_conflict"
    edit_key = str(uuid4())
    store.edit(first.snapshot.case_id, edit, first.etag, edit_key)
    with pytest.raises(CaseStoreError) as error:
        retain(store, first.snapshot, create, edit_key)
    assert error.value.code == "operation_conflict"


def test_case_and_comparison_writers_compete_for_one_global_key(saved, owner):
    store, first, case_create = saved
    create, _ = command(first.snapshot)
    key, barrier = str(uuid4()), Barrier(2)
    def write(kind):
        independent = CaseStore(store.database.url, owner_id=USER_A)
        barrier.wait(timeout=5)
        try:
            return independent.create(case_create, key) if kind == "case" else retain(independent, first.snapshot, create, key)
        except CaseStoreError as exc:
            return exc
    with ThreadPoolExecutor(max_workers=2) as executor:
        result = list(executor.map(write, ["case", "comparison"]))
    errors = [item for item in result if isinstance(item, CaseStoreError)]
    assert len(errors) == 1 and errors[0].code == "operation_conflict"
    assert counts(owner)["successful_operations"] + counts(owner)["scenario_comparison_operations"] == 2
    store.verify()


def test_database_byte_limit_rejects_direct_oversized_record(saved, owner):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    retain(store, first.snapshot, create)
    row = owner.execute("SELECT * FROM scenario_comparisons").fetchone()
    with pytest.raises(psycopg.errors.CheckViolation):
        # 16,777,218 UTF-8 bytes: two over the column limit.
        insert(owner, "scenario_comparisons", {**row, "comparison_id": str(uuid4()), "record_json": "€" * 5_592_406})
    assert store.verify()["scenario_comparisons"] == 1


def test_fresh_process_recovers_original_without_financial_calculation(saved):
    from app.comparison_storage import serialize_comparison
    store, first, _ = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    accepted = retain(store, first.snapshot, create, key)
    script = """
import json, sys
from app.cases import CaseStore
from app.comparison_contracts import ComparisonCreate
from app.comparison_storage import serialize_comparison
def unavailable(*args):
    raise AssertionError('Original response cannot calculate')
store = CaseStore(sys.argv[1], owner_id=sys.argv[2], assessment_operation=unavailable)
command = ComparisonCreate.model_validate_json(sys.argv[4])
receipt = store.retain_comparison(sys.argv[3], 1, command, sys.argv[5])
assert receipt.replayed
assert store.get_comparison(sys.argv[3], receipt.record.comparison_id) == receipt.record
print(json.dumps({'body': serialize_comparison(receipt.record), 'etag': receipt.etag}))
"""
    result = subprocess.run([sys.executable, "-c", script, store.database.url, USER_A, first.snapshot.case_id,
                             create.model_dump_json(), key], capture_output=True, text=True, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"body": serialize_comparison(accepted.record), "etag": accepted.etag}


def test_new_insertions_do_not_shift_older_comparison_pages(saved):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    original = [retain(store, first.snapshot, create) for _ in range(3)]
    page = store.list_comparisons(first.snapshot.case_id, limit=2)
    retain(store, first.snapshot, create)
    older = store.list_comparisons(first.snapshot.case_id, limit=2, after=page.next_cursor)
    assert [item.comparison_id for item in older.items] == [original[0].record.comparison_id]
    assert older.next_cursor is None


def test_ten_scenarios_retain_one_batch_and_replay_baseline_once(saved, owner):
    from app.assessment import assess_commercial
    from app.comparison_contracts import ComparisonCreate
    store, first, _ = saved
    create, _ = command(first.snapshot)
    preview_command = create.preview_command().model_dump(mode="json")
    preview_command["scenarios"] = [{**preview_command["scenarios"][0], "scenario_key": f"scenario-{i}"} for i in range(10)]
    expected = preview_commercial_scenarios(first.snapshot, ScenarioPreviewCommand.model_validate_json(json.dumps(preview_command)))
    create = ComparisonCreate.model_validate_json(json.dumps({**preview_command, "schema_version": "commercial-scenario-comparison-create-v2",
                                                             "expected_preview_fingerprint": expected.fingerprint.value}))
    calls = []
    def assess(request, policy):
        calls.append(policy)
        return assess_commercial(request, policy)
    store.assessment_operation = assess
    accepted = retain(store, first.snapshot, create)
    assert accepted.record.preview == expected.model_dump(mode="json")
    assert len(calls) == 1
    assert counts(owner) == {"cases": 1, "revisions": 1, "runs": 1, "events": 1, "successful_operations": 1,
                             "scenario_comparisons": 1, "scenario_comparison_operations": 1}


def test_other_owner_cannot_read_list_or_retain_against_a_case(saved, owner):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    accepted = retain(store, first.snapshot, create)
    other = CaseStore(store.database, owner_id=USER_B)
    with pytest.raises(CaseStoreError) as error:
        other.get_comparison(first.snapshot.case_id, accepted.record.comparison_id)
    assert error.value.status == 404 and error.value.code == "comparison_not_found"
    with pytest.raises(CaseStoreError) as error:
        other.list_comparisons(first.snapshot.case_id)
    assert error.value.status == 404 and error.value.code == "case_not_found"
    # Retaining against another owner's case is indistinguishable from retaining against no case at all.
    with pytest.raises(CaseStoreError) as foreign:
        other.retain_comparison(first.snapshot.case_id, 1, create, str(uuid4()))
    with pytest.raises(CaseStoreError) as missing:
        other.retain_comparison(str(uuid4()), 1, create, str(uuid4()))
    assert foreign.value.status == missing.value.status == 404
    assert foreign.value.code == missing.value.code == "revision_not_found"
    assert counts(owner)["scenario_comparisons"] == 1
    assert other.verify()["scenario_comparisons"] == 0
    assert store.get_comparison(first.snapshot.case_id, accepted.record.comparison_id) == accepted.record


def test_other_owner_reusing_a_key_creates_its_own_comparison(saved, owner, case_create):
    store, first, _ = saved
    create, _ = command(first.snapshot)
    key = str(uuid4())
    accepted = retain(store, first.snapshot, create, key)
    other = CaseStore(store.database, owner_id=USER_B)
    theirs = other.create(case_create, str(uuid4())).snapshot
    other_create, _ = command(theirs)
    own = retain(other, theirs, other_create, key)
    assert own.status == 201 and not own.replayed
    assert own.record.actor == USER_B and own.record.case_id == theirs.case_id
    assert own.record.comparison_id != accepted.record.comparison_id
    assert retain(other, theirs, other_create, key).replayed
    assert retain(store, first.snapshot, create, key).record == accepted.record
    assert counts(owner)["scenario_comparisons"] == 2
    assert other.verify()["scenario_comparisons"] == store.verify()["scenario_comparisons"] == 1


def test_unparseable_record_in_a_listing_is_an_integrity_error(saved, owner):
    store, first, _ = saved
    retain(store, first.snapshot, command(first.snapshot)[0])
    corrupt(owner, "UPDATE scenario_comparisons SET record_json=%s", ("{bad",))
    with pytest.raises(CaseStoreError) as error:
        store.list_comparisons(first.snapshot.case_id)
    assert error.value.status == 503 and error.value.code == "storage_integrity"
