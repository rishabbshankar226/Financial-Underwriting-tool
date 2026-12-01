"""Ordered SQL migrations for schema `spreadline`, and the check the API runs before serving storage."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import tuple_row

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
# Serializes concurrent `migrate` runs; any constant shared by all runners works.
MIGRATION_LOCK = 0x5350_4C4E_4D49_47


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    text: str

    @property
    def checksum(self) -> str:
        return sha256(self.text.encode()).hexdigest()


def migrations() -> tuple[Migration, ...]:
    found = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        number, _, name = path.stem.partition("_")
        if not number.isdigit() or not name:
            raise ValueError(f"Migration file name must be NNNN_name.sql: {path.name}")
        found.append(Migration(int(number), name, path.read_text(encoding="utf-8")))
    versions = [item.version for item in found]
    if versions != list(range(1, len(found) + 1)):
        raise ValueError("Migrations must be numbered 1..N without gaps")
    return tuple(found)


def expected_state() -> list[tuple[int, str]]:
    return [(item.version, item.checksum) for item in migrations()]


def applied_state(connection: psycopg.Connection[Any]) -> list[tuple[int, str]]:
    with connection.cursor(row_factory=tuple_row) as cursor:
        rows = cursor.execute(
            "SELECT version, checksum FROM spreadline.schema_migrations ORDER BY version"
        ).fetchall()
    return [(int(row[0]), str(row[1])) for row in rows]


def apply_migrations(url: str) -> dict[str, int]:
    """Apply missing migrations as the database owner. Applied files must be unchanged."""
    expected = migrations()
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK,))
        try:
            connection.execute("CREATE SCHEMA IF NOT EXISTS spreadline")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS spreadline.schema_migrations (
                    version integer PRIMARY KEY,
                    name text NOT NULL,
                    checksum text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )"""
            )
            applied = dict(applied_state(connection))
            for item in expected:
                if item.version in applied:
                    if applied[item.version] != item.checksum:
                        raise ValueError(f"Applied migration {item.version} was edited after release")
                    continue
                with connection.transaction():
                    connection.execute(item.text.encode())
                    connection.execute(
                        "INSERT INTO spreadline.schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                        (item.version, item.name, item.checksum),
                    )
            unknown = set(applied) - {item.version for item in expected}
            if unknown:
                raise ValueError(f"Database has migrations this build does not know: {sorted(unknown)}")
            return {"schema_version": expected[-1].version, "applied": len(expected) - len(applied)}
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK,))
