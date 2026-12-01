"""Archived SQLite stores (schema v1 and v2) import into one account byte for byte, or not at all."""
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from accounts import USER_A, USER_B, bearer
from api_client import TestClient
from app.case_contracts import CaseCreate
from app.cases import CaseStore, CaseStoreError
from app.main import app
from app.sqlite_import import import_sqlite_store

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
TABLES = ("cases", "revisions", "runs", "events", "successful_operations",
          "scenario_comparisons", "scenario_comparison_operations")


def sqlite_store(tmp_path, version):
    path = tmp_path / f"archive-v{version}.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript((FIXTURES / f"schema_v{version}" / "store.sql").read_text())
    return path


def source_rows(path, table):
    with sqlite3.connect(path) as connection:
        if table.startswith("scenario_") and connection.execute("PRAGMA user_version").fetchone()[0] == 1:
            return []
        return [tuple(row) for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")]


def imported_rows(owner_url, table, columns):
    with psycopg.connect(owner_url) as connection:
        return [tuple(row) for row in connection.execute(
            f"SELECT {','.join(columns)} FROM spreadline.{table} ORDER BY {columns[0]}, {columns[1]}")]


@pytest.mark.parametrize("version", [1, 2])
def test_import_copies_every_row_verbatim_and_verifies(tmp_path, database_url, owner_database_url, version):
    source = sqlite_store(tmp_path, version)
    before = source.read_bytes()
    result = CaseStore(database_url, owner_id=USER_A)  # warms the schema check
    result = import_sqlite_store(result.database, source, USER_A)
    assert result["source_schema_version"] == version
    assert source.read_bytes() == before
    with psycopg.connect(owner_database_url) as connection:
        for table in TABLES:
            columns = [row[0] for row in connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='spreadline' "
                "AND table_name=%s AND column_name<>'owner_id' ORDER BY ordinal_position", (table,))]
            expected = sorted(source_rows(source, table))
            # SQLite column order matches the Postgres order minus owner_id.
            got = sorted(tuple(row) for row in connection.execute(f"SELECT {','.join(columns)} FROM spreadline.{table}"))
            assert got == expected, table
            assert {row[0] for row in connection.execute(f"SELECT DISTINCT owner_id::text FROM spreadline.{table}")} <= {USER_A}
    assert result["revisions"] == len(source_rows(source, "revisions"))


@pytest.mark.parametrize("version", [1, 2])
def test_imported_receipts_reads_and_retries_are_byte_identical_over_http(tmp_path, database_url, version):
    source = sqlite_store(tmp_path, version)
    import_sqlite_store(CaseStore(database_url, owner_id=USER_A).database, source, USER_A)
    operations = source_rows(source, "successful_operations")
    client = TestClient(app)
    for operation_id, command_json, _, case_id, revision, _, _, etag, receipt_json in operations:
        read = client.get(f"/cases/{case_id}/revisions/{revision}")
        assert read.status_code == 200, read.text
        assert read.content.decode() == receipt_json
        assert read.headers["etag"] == etag
        command = json.loads(command_json)
        if command["action"] == "create":
            retried = client.post("/cases", headers={"Idempotency-Key": operation_id}, json=command["command"])
            assert retried.status_code == 201 and retried.headers["idempotency-replayed"] == "true"
            assert retried.content.decode() == receipt_json and retried.headers["etag"] == etag
    case_id = operations[0][3]
    listing = client.get("/cases").json()["items"]
    assert [item["case_id"] for item in listing] == [case_id]
    assert client.post(f"/cases/{case_id}/revisions/1/replay", json={}).status_code == 200
    hidden = client.get(f"/cases/{case_id}", headers=bearer(USER_B))
    assert hidden.status_code == 404
    if version == 2:
        comparisons = source_rows(source, "scenario_comparisons")
        comparison_id, record_json = comparisons[0][0], comparisons[0][-1]
        got = client.get(f"/cases/{case_id}/scenario-comparisons/{comparison_id}")
        assert got.status_code == 200 and got.content.decode() == record_json
        assert json.loads(record_json)["actor"] == "render-beta"


def test_imported_cases_keep_archived_actor_and_accept_new_edits_by_the_account(tmp_path, database_url):
    source = sqlite_store(tmp_path, 2)
    store = CaseStore(database_url, owner_id=USER_A)
    import_sqlite_store(store.database, source, USER_A)
    case_id = source_rows(source, "cases")[0][0]
    head = store.get(case_id)
    assert head.event.actor == "render-beta"
    assert head.recording.sqlite_version and head.recording.database_version is None
    from app.case_contracts import CaseEdit
    from app.cases import etag_for
    edited = store.edit(case_id, CaseEdit(field_path="/proposed_loan/amount", new_value="600000",
                                          rationale="Edit after import"), etag_for(head), str(uuid4()))
    assert edited.snapshot.event.actor == USER_A and edited.snapshot.revision == head.revision + 1
    assert edited.snapshot.recording.database_version.startswith("PostgreSQL ")
    assert store.verify()["revisions"] == head.revision + 1


def test_conflicting_import_writes_nothing(tmp_path, database_url, owner_database_url):
    source = sqlite_store(tmp_path, 2)
    database = CaseStore(database_url, owner_id=USER_A).database
    import_sqlite_store(database, source, USER_A)
    with pytest.raises(CaseStoreError) as error:
        import_sqlite_store(database, source, USER_B)
    assert error.value.status == 409 and error.value.code == "import_conflict"
    with psycopg.connect(owner_database_url) as connection:
        assert connection.execute(
            "SELECT count(*) FROM spreadline.revisions WHERE owner_id=%s", (USER_B,)).fetchone()[0] == 0


def test_corrupt_archive_is_refused_before_commit(tmp_path, database_url, owner_database_url):
    source = sqlite_store(tmp_path, 2)
    with sqlite3.connect(source) as connection:
        connection.execute("DROP TRIGGER runs_immutable_update")
        connection.execute("UPDATE runs SET payload_hash=?", ("0" * 64,))
    with pytest.raises(CaseStoreError) as error:
        import_sqlite_store(CaseStore(database_url, owner_id=USER_A).database, source, USER_A)
    assert error.value.code == "storage_integrity"
    with psycopg.connect(owner_database_url) as connection:
        assert connection.execute("SELECT count(*) FROM spreadline.cases").fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["missing", "not_sqlite", "unknown_version"])
def test_unreadable_sources_are_refused(tmp_path, database_url, kind):
    source = tmp_path / "source.sqlite3"
    if kind == "not_sqlite":
        source.write_bytes(b"this is not a database")
    elif kind == "unknown_version":
        with sqlite3.connect(source) as connection:
            connection.execute("PRAGMA user_version=99")
    with pytest.raises(CaseStoreError) as error:
        import_sqlite_store(CaseStore(database_url, owner_id=USER_A).database, source, USER_A)
    assert error.value.status == 400 and error.value.code == "import_source"


def test_cli_imports_into_the_named_account(tmp_path, database_url, owner_database_url):
    source = sqlite_store(tmp_path, 1)
    env = {**os.environ, "SPREADLINE_MIGRATION_URL": owner_database_url}
    def run(*args):
        return subprocess.run([sys.executable, "-m", "tools.case_store", *args], cwd=ROOT,
                              capture_output=True, text=True, env=env)
    done = run("import-sqlite", "--source", str(source), "--owner", USER_B)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["cases"] == 1
    again = run("import-sqlite", "--source", str(source), "--owner", USER_B)
    assert again.returncode == 1 and json.loads(again.stderr)["error"] == "import_conflict"
    bad = run("import-sqlite", "--source", str(source), "--owner", "not-a-uuid")
    assert bad.returncode == 1 and json.loads(bad.stderr)["error"] == "invalid_argument"
    assert CaseCreate is not None
