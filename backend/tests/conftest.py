import os
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
import pytest
from accounts import JWKS, SUPABASE_URL

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database import close_all  # noqa: E402
from app.db_migrations import apply_migrations  # noqa: E402

ADMIN_URL_ENV = "SPREADLINE_TEST_DATABASE_ADMIN_URL"
APP_PASSWORD = "spreadline-test-app-role"


@pytest.fixture(autouse=True)
def account_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test verifies tokens against the synthetic key; no network JWKS fetch happens."""
    monkeypatch.setenv("SPREADLINE_SUPABASE_URL", SUPABASE_URL)
    monkeypatch.setenv("SPREADLINE_AUTH_JWKS", JWKS)
    monkeypatch.delenv("SPREADLINE_DATABASE_URL", raising=False)


def _with_database(url: str, name: str, *, user: str | None = None, password: str | None = None) -> str:
    parts = urlsplit(url)
    netloc = parts.netloc.rsplit("@", 1)[-1]
    if user is not None:
        netloc = f"{user}:{password}@{netloc}"
    else:
        netloc = parts.netloc
    return urlunsplit((parts.scheme, netloc, "/" + name, parts.query, parts.fragment))


@pytest.fixture(scope="session")
def postgres_template() -> Iterator[tuple[str, str]]:
    """A migrated template database cloned for each test; Supabase's API roles exist as in production."""
    admin = os.environ.get(ADMIN_URL_ENV, "").strip()
    if not admin:
        pytest.fail(f"Storage tests need Postgres: set {ADMIN_URL_ENV} to a superuser URL")
    template = f"spreadline_template_{uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as connection:
        for role in ("anon", "authenticated", "service_role"):
            connection.execute(
                f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{role}') "
                f"THEN CREATE ROLE {role} NOLOGIN; END IF; END $$"
            )
        connection.execute(f'CREATE DATABASE "{template}"')
    apply_migrations(_with_database(admin, template))
    with psycopg.connect(admin, autocommit=True) as connection:
        connection.execute(f"ALTER ROLE spreadline_app LOGIN PASSWORD '{APP_PASSWORD}'")
    try:
        yield admin, template
    finally:
        with psycopg.connect(admin, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{template}" WITH (FORCE)')


@pytest.fixture
def database_url(postgres_template: tuple[str, str], monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A fresh migrated database for one test, reached as spreadline_app (row-level security applies)."""
    admin, template = postgres_template
    name = f"spreadline_test_{uuid4().hex[:16]}"
    with psycopg.connect(admin, autocommit=True) as connection:
        connection.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
    url = _with_database(admin, name, user="spreadline_app", password=APP_PASSWORD)
    monkeypatch.setenv("SPREADLINE_DATABASE_URL", url)
    try:
        yield url
    finally:
        close_all()
        with psycopg.connect(admin, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def owner_database_url(database_url: str, postgres_template: tuple[str, str]) -> str:
    """The same test database reached as the superuser that owns the tables (operator tools, raw SQL)."""
    admin, _ = postgres_template
    return _with_database(admin, urlsplit(database_url).path.lstrip("/"))
