"""Retained comparison transport, original response bytes, account ownership and worker ownership."""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Event
from uuid import uuid4

import psycopg
import pytest
from accounts import USER_A, USER_B, bearer
from api_client import TestClient
from app.assessment import assess_commercial
from app.cases import CaseStore
from app.main import app
from app.scenario_routes import configured_read_store

ORIGIN = "http://localhost:5173"
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures/alpine_dated.json"


@pytest.fixture
def client(database_url):
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def owner(owner_database_url):
    """Superuser connection to the same database: raw counts and locks."""
    with psycopg.connect(owner_database_url, autocommit=True) as connection:
        connection.execute("SET search_path = spreadline")
        yield connection


def create_case(client, headers=None):
    response = client.post("/cases", json={"input": json.loads(FIXTURE.read_text()), "rationale": "Synthetic baseline"},
                           headers={"Idempotency-Key": str(uuid4()), **(headers or {})})
    assert response.status_code == 201
    return response.json()


@pytest.fixture
def saved(client):
    return create_case(client)


def path(saved):
    return f"/cases/{saved['case_id']}/revisions/{saved['revision']}/scenario-comparisons"


def create_command(client, saved, headers=None):
    preview = {"schema_version": "commercial-scenario-preview-v2", "baseline_run_id": saved["run_id"], "scenarios": [{
        "scenario_key": "downside", "name": "Revenue down 10%", "rationale": "Other assumptions held fixed",
        "assumptions": {"revenue_change": -.1, "cogs_change": 0, "operating_expense_change": 0, "proposed_rate_change_bps": 0}}]}
    response = client.post(f"/cases/{saved['case_id']}/revisions/1/scenarios/preview", json=preview, headers=headers)
    assert response.status_code == 200
    return {**preview, "schema_version": "commercial-scenario-comparison-create-v2",
            "expected_preview_fingerprint": response.json()["fingerprint"]["value"]}, response.json()


def counts(owner):
    return [owner.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
            ("cases", "revisions", "runs", "events", "successful_operations", "scenario_comparisons", "scenario_comparison_operations")]


@pytest.mark.parametrize("suffix", ["", "/"])
def test_create_original_read_and_retry_have_identical_bytes_etag_location_and_cors(client, saved, owner, suffix):
    command, preview = create_command(client, saved)
    key = str(uuid4())
    response = client.post(path(saved) + suffix, json=command, headers={"Idempotency-Key": key, "Origin": ORIGIN})
    assert response.status_code == 201, response.text
    record = response.json()
    assert record["preview"] == preview and record["persisted"] is True and record["actor"] == USER_A
    assert response.headers["idempotency-replayed"] == "false"
    location = f"/cases/{saved['case_id']}/scenario-comparisons/{record['comparison_id']}"
    assert response.headers["location"] == location
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert "location" in response.headers["access-control-expose-headers"].lower()
    original = client.get(location + suffix)
    assert original.status_code == 200 and original.content == response.content
    assert original.headers["etag"] == response.headers["etag"]
    retry = client.post(path(saved) + suffix, json=command, headers={"Idempotency-Key": key})
    assert retry.status_code == 201 and retry.content == response.content
    assert retry.headers["etag"] == response.headers["etag"] and retry.headers["location"] == location
    assert retry.headers["idempotency-replayed"] == "true"
    listing = client.get(f"/cases/{saved['case_id']}/scenario-comparisons" + suffix)
    assert listing.status_code == 200 and listing.json()["items"][0]["comparison_id"] == record["comparison_id"]
    assert "preview" not in listing.json()["items"][0]
    assert counts(owner) == [1, 1, 1, 1, 1, 1, 1]
    assert client.get(f"/cases/{saved['case_id']}").json() == saved


@pytest.mark.parametrize("headers", [{}, {"Idempotency-Key": "not-a-uuid"},
                                      [("Idempotency-Key", str(uuid4())), ("Idempotency-Key", str(uuid4()))]])
def test_operation_header_is_one_uuid(client, saved, owner, headers):
    command, _ = create_command(client, saved)
    response = client.post(path(saved), json=command, headers=headers)
    assert response.status_code == 400
    assert counts(owner) == [1, 1, 1, 1, 1, 0, 0]


@pytest.mark.parametrize("suffix", ["", "/"])
@pytest.mark.parametrize("extra,status", [(0, 201), (1, 413)])
def test_actual_stream_limit_precedes_json_buffering(client, saved, owner, suffix, extra, status):
    command, _ = create_command(client, saved)
    body = json.dumps(command).encode()
    body += b" " * (1_000_000 + extra - len(body))
    response = client.post(path(saved) + suffix, content=(body[i:i+100003] for i in range(0, len(body), 100003)),
                           headers={"Idempotency-Key": str(uuid4()), "Content-Type": "application/json", "Content-Length": "1", "Origin": ORIGIN})
    assert response.status_code == status, response.text
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert counts(owner)[-2:] == ([1, 1] if extra == 0 else [0, 0])


@pytest.mark.parametrize("raw", [b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}', b'{"x":"\xff"}', b'{', b''])
def test_raw_json_failures_return_safe_cors_response_without_rows(client, saved, owner, raw):
    response = client.post(path(saved), content=raw, headers={"Idempotency-Key": str(uuid4()), "Content-Type": "application/json", "Origin": ORIGIN})
    assert response.status_code == 422
    assert response.headers["access-control-allow-origin"] == ORIGIN
    assert counts(owner)[-2:] == [0, 0] and "Traceback" not in response.text


@pytest.mark.parametrize("kind", ["fingerprint_missing", "fingerprint_short", "fingerprint_upper", "fingerprint_number",
                                  "malformed_decimal", "boolean", "duplicate", "unknown", "blank", "too_many", "missing_shock"])
def test_strict_create_contract_preserves_preview_validation(client, saved, owner, kind):
    command, _ = create_command(client, saved)
    if kind == "fingerprint_missing":
        del command["expected_preview_fingerprint"]
    elif kind.startswith("fingerprint_"):
        command["expected_preview_fingerprint"] = {"fingerprint_short": "0" * 63, "fingerprint_upper": "A" * 64, "fingerprint_number": 42}[kind]
    elif kind in ("malformed_decimal", "boolean"):
        command["scenarios"][0]["assumptions"]["revenue_change"] = "-.1x" if kind == "malformed_decimal" else True
    elif kind == "duplicate":
        command["scenarios"].append(deepcopy(command["scenarios"][0]))
    elif kind == "unknown":
        command["result"] = saved["assessment"]
    elif kind == "blank":
        command["scenarios"][0]["name"] = "  "
    elif kind == "too_many":
        command["scenarios"] = [{**command["scenarios"][0], "scenario_key": str(i)} for i in range(11)]
    else:
        del command["scenarios"][0]["assumptions"]["cogs_change"]
    response = client.post(path(saved), json=command, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 422
    assert counts(owner)[-2:] == [0, 0]
    assert all("input" not in error for error in response.json()["detail"])


@pytest.mark.parametrize("kind,status", [("case", 400), ("revision", 400), ("zero", 400), ("huge", 400),
                                        ("run", 400), ("wrong_run", 409), ("missing", 404), ("missing_revision", 404), ("fingerprint", 409)])
def test_locator_baseline_and_fingerprint_guards(client, saved, owner, kind, status):
    command, _ = create_command(client, saved)
    target = path(saved)
    if kind == "case":
        target = target.replace(saved["case_id"], "invalid")
    elif kind in ("revision", "zero", "huge"):
        target = target.replace("/revisions/1/", "/revisions/" + {"revision": "one", "zero": "0", "huge": "9223372036854775808"}[kind] + "/")
    elif kind in ("run", "wrong_run"):
        command["baseline_run_id"] = "invalid" if kind == "run" else str(uuid4())
    elif kind == "missing":
        target = target.replace(saved["case_id"], str(uuid4()))
    elif kind == "missing_revision":
        target = target.replace("/revisions/1/", "/revisions/2/")
    else:
        command["expected_preview_fingerprint"] = "0" * 64
    response = client.post(target, json=command, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == status
    assert counts(owner)[-2:] == [0, 0]


@pytest.mark.parametrize("query", ["limit=0", "limit=101", "limit=true", "limit=1.5", "after=bad!"])
def test_bad_listing_parameters_return_400(client, saved, query):
    assert client.get(f"/cases/{saved['case_id']}/scenario-comparisons?{query}").status_code == 400


def test_comparison_routes_refuse_unconfigured_storage(client, monkeypatch):
    monkeypatch.delenv("SPREADLINE_DATABASE_URL")
    fake = {"case_id": str(uuid4()), "revision": 1}
    response = client.post(path(fake), json={}, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 503 and response.json()["detail"]["code"] == "storage_not_configured"
    listing = client.get(f"/cases/{fake['case_id']}/scenario-comparisons")
    assert listing.status_code == 503 and listing.json()["detail"]["code"] == "storage_not_configured"


def test_comparison_routes_refuse_unmigrated_database_without_migrating(client, owner):
    owner.execute("ALTER TABLE schema_migrations RENAME TO schema_migrations_moved")
    fake = {"case_id": str(uuid4()), "revision": 1}
    # A well-formed command, so the request reaches storage instead of stopping at validation.
    command = {"schema_version": "commercial-scenario-comparison-create-v2", "baseline_run_id": str(uuid4()),
               "expected_preview_fingerprint": "0" * 64, "scenarios": [{
                   "scenario_key": "downside", "name": "Revenue down 10%", "rationale": "Other assumptions held fixed",
                   "assumptions": {"revenue_change": "-0.1", "cogs_change": "0", "operating_expense_change": "0",
                                   "proposed_rate_change_bps": "0"}}]}
    response = client.post(path(fake), json=command, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 503 and response.json()["detail"]["code"] == "storage_schema"
    listing = client.get(f"/cases/{fake['case_id']}/scenario-comparisons")
    assert listing.status_code == 503 and listing.json()["detail"]["code"] == "storage_schema"
    assert owner.execute("SELECT to_regclass('spreadline.schema_migrations')").fetchone()[0] is None


def test_busy_write_has_retry_after_and_no_accepted_receipt(client, saved, owner, database_url):
    command, _ = create_command(client, saved)
    app.dependency_overrides[configured_read_store] = lambda: CaseStore(database_url, owner_id=USER_A, timeout=.05)
    key = str(uuid4())
    before = counts(owner)
    with owner.transaction():
        owner.execute("SELECT 1 FROM revisions WHERE case_id=%s FOR UPDATE", (saved["case_id"],))
        response = client.post(path(saved), json=command, headers={"Idempotency-Key": key, "Origin": ORIGIN})
        assert response.status_code == 503 and response.json()["detail"]["code"] == "storage_busy"
        assert response.headers["retry-after"] == "1" and "location" not in response.headers
    assert counts(owner) == before
    assert client.post(path(saved), json=command, headers={"Idempotency-Key": key}).status_code == 201


def test_retention_calculation_does_not_block_health(client, saved, database_url):
    command, _ = create_command(client, saved)
    entered, release = Event(), Event()
    def slow(request, policy):
        entered.set()
        assert release.wait(timeout=5)
        return assess_commercial(request, policy)
    store = CaseStore(database_url, owner_id=USER_A, assessment_operation=slow)
    app.dependency_overrides[configured_read_store] = lambda: store
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(client.post, path(saved), json=command, headers={"Idempotency-Key": str(uuid4())})
        try:
            assert entered.wait(timeout=5)
            assert client.get("/health").status_code == 200
        finally:
            release.set()
        assert future.result(timeout=5).status_code == 201


def test_openapi_documents_commands_responses_and_post_only_creation(client, saved):
    document = client.get("/openapi.json").json()
    operation = document["paths"]["/cases/{case_id}/revisions/{revision}/scenario-comparisons"]["post"]
    assert operation["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("/ComparisonCreate")
    assert {"201", "400", "404", "409", "413", "422", "503"} <= operation["responses"].keys()
    schema = document["components"]["schemas"]["ComparisonCreate"]
    assert "expected_preview_fingerprint" in schema["required"] and schema["additionalProperties"] is False
    assert "CaseCreate" in document["components"]["schemas"] and "ScenarioPreviewCommand" in document["components"]["schemas"]
    assert client.get(path(saved)).status_code == 405


def test_http_retry_after_new_head_uses_original_bytes_with_unavailable_engine(client, saved, database_url):
    command, _ = create_command(client, saved)
    key = str(uuid4())
    original = client.post(path(saved), json=command, headers={"Idempotency-Key": key})
    current = client.get(f"/cases/{saved['case_id']}")
    edited = client.post(f"/cases/{saved['case_id']}/revisions", json={"field_path": "/years/1/gross_receipts", "new_value": 4300000,
                        "rationale": "Later synthetic correction"}, headers={"Idempotency-Key": str(uuid4()), "If-Match": current.headers["etag"]})
    assert edited.status_code == 201
    def unavailable(*args):
        raise AssertionError("An original HTTP response cannot calculate")
    store = CaseStore(database_url, owner_id=USER_A, assessment_operation=unavailable)
    app.dependency_overrides[configured_read_store] = lambda: store
    retry = client.post(path(saved), json=command, headers={"Idempotency-Key": key})
    assert retry.status_code == 201 and retry.content == original.content
    assert retry.headers["etag"] == original.headers["etag"] and retry.headers["location"] == original.headers["location"]
    assert retry.headers["idempotency-replayed"] == "true"
    assert client.get(retry.headers["location"]).content == original.content


def test_other_account_cannot_read_list_or_retain_against_a_case(client, saved, owner):
    command, _ = create_command(client, saved)
    accepted = client.post(path(saved), json=command, headers={"Idempotency-Key": str(uuid4())})
    assert accepted.status_code == 201
    location = accepted.headers["location"]
    other = bearer(USER_B)
    read = client.get(location, headers=other)
    assert read.status_code == 404 and read.json()["detail"]["code"] == "comparison_not_found"
    listing = client.get(f"/cases/{saved['case_id']}/scenario-comparisons", headers=other)
    assert listing.status_code == 404 and listing.json()["detail"]["code"] == "case_not_found"
    foreign = client.post(path(saved), json=command, headers={"Idempotency-Key": str(uuid4()), **other})
    missing = client.post(path({**saved, "case_id": str(uuid4())}), json=command, headers={"Idempotency-Key": str(uuid4()), **other})
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
    assert counts(owner)[-2:] == [1, 1]
    assert client.get(location).content == accepted.content


def test_other_account_reusing_a_key_creates_its_own_comparison(client, saved, owner):
    command, _ = create_command(client, saved)
    key = str(uuid4())
    accepted = client.post(path(saved), json=command, headers={"Idempotency-Key": key})
    assert accepted.status_code == 201
    other = bearer(USER_B)
    theirs = create_case(client, other)
    their_command, _ = create_command(client, theirs, other)
    own = client.post(path(theirs), json=their_command, headers={"Idempotency-Key": key, **other})
    assert own.status_code == 201, own.text
    assert own.headers["idempotency-replayed"] == "false"
    record = own.json()
    assert record["actor"] == USER_B and record["case_id"] == theirs["case_id"]
    assert record["comparison_id"] != accepted.json()["comparison_id"]
    retry = client.post(path(theirs), json=their_command, headers={"Idempotency-Key": key, **other})
    assert retry.status_code == 201 and retry.content == own.content and retry.headers["idempotency-replayed"] == "true"
    original = client.post(path(saved), json=command, headers={"Idempotency-Key": key})
    assert original.content == accepted.content and original.headers["idempotency-replayed"] == "true"
    assert counts(owner) == [2, 2, 2, 2, 2, 2, 2]
