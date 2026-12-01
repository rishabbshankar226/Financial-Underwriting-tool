"""Row-level security keeps each account's history private even if a query forgot its owner predicate."""
import json
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from accounts import USER_A, USER_B
from app.case_contracts import CaseCreate
from app.cases import CaseStore

TABLES = ("cases", "revisions", "runs", "events", "successful_operations",
          "scenario_comparisons", "scenario_comparison_operations")


@pytest.fixture
def seeded(database_url):
    payload = json.loads((Path(__file__).resolve().parents[1] / "fixtures/alpine_dated.json").read_text())
    command = CaseCreate.model_validate_json(json.dumps({"input": payload, "rationale": "Isolation seed"}))
    created = CaseStore(database_url, owner_id=USER_A).create(command, str(uuid4()))
    return database_url, created


def scoped(connection, owner):
    connection.execute("BEGIN")
    if owner is not None:
        connection.execute("SELECT set_config('spreadline.owner_id', %s, true)", (owner,))
    connection.execute("SET LOCAL ROLE spreadline_app")


@pytest.mark.parametrize("owner", [USER_B, None, ""], ids=["other-account", "unset", "blank"])
def test_unscoped_queries_see_no_rows_of_another_account(seeded, owner):
    url, _ = seeded
    with psycopg.connect(url, autocommit=True) as connection:
        scoped(connection, owner)
        for table in TABLES:
            assert connection.execute(f"SELECT count(*) FROM spreadline.{table}").fetchone()[0] == 0, table
        connection.execute("ROLLBACK")
        scoped(connection, USER_A)
        assert connection.execute("SELECT count(*) FROM spreadline.revisions").fetchone()[0] == 1


def test_rows_cannot_be_written_or_moved_into_another_account(seeded):
    url, created = seeded
    with psycopg.connect(url, autocommit=True) as connection:
        scoped(connection, USER_B)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "INSERT INTO spreadline.cases (owner_id,case_id,created_at,head_revision,head_run_id,borrower_name,"
                "recorded_at) VALUES (%s,%s,'x',1,'x','x','x')", (USER_A, str(uuid4())))
        connection.execute("ROLLBACK")
        scoped(connection, USER_B)
        changed = connection.execute(
            "UPDATE spreadline.cases SET recorded_at='x' WHERE case_id=%s", (created.snapshot.case_id,))
        assert changed.rowcount == 0
        connection.execute("ROLLBACK")


@pytest.mark.parametrize("role", ["anon", "authenticated", "service_role", "public"])
def test_supabase_api_roles_have_no_access(seeded, owner_database_url, role):
    with psycopg.connect(owner_database_url, autocommit=True) as connection:
        assert not connection.execute("SELECT has_schema_privilege(%s, 'spreadline', 'USAGE')", (role,)).fetchone()[0]
        for table in TABLES:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert not connection.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (role, f"spreadline.{table}", privilege)
                ).fetchone()[0], (role, table, privilege)


def test_api_role_cannot_bypass_row_security(owner_database_url):
    with psycopg.connect(owner_database_url, autocommit=True) as connection:
        bypass, superuser = connection.execute(
            "SELECT rolbypassrls, rolsuper FROM pg_roles WHERE rolname='spreadline_app'").fetchone()
        assert not bypass and not superuser
        for table in TABLES:
            assert connection.execute(
                "SELECT relrowsecurity FROM pg_class WHERE oid=%s::regclass", (f"spreadline.{table}",)
            ).fetchone()[0], table
