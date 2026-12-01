"""One-off import of an archived SQLite case store (schema v1 or v2) into one account on Postgres.

Rows are copied verbatim: every JSON text, hash, ETag and receipt keeps its exact bytes, and the
original recorded actors are kept as history. The whole import is one transaction that is verified
before it commits, so a refused or failed import writes nothing.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import psycopg

from .case_errors import CaseStoreError
from .cases import CaseStore
from .database import Database

COPY_ORDER: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cases", ("case_id", "created_at", "head_revision", "head_run_id", "borrower_name", "recorded_at")),
    ("runs", ("run_id", "case_id", "revision", "assessment_json", "recording_json", "payload_hash")),
    ("revisions", ("case_id", "revision", "parent_revision", "run_id", "recorded_at", "input_json", "input_hash")),
    ("events", ("case_id", "revision", "run_id", "event_json")),
    (
        "successful_operations",
        ("operation_id", "command_json", "command_hash", "case_id", "revision", "run_id", "status", "etag",
         "receipt_json"),
    ),
    (
        "scenario_comparisons",
        ("comparison_id", "case_id", "baseline_revision", "baseline_run_id", "recorded_at", "preview_fingerprint",
         "payload_hash", "record_json"),
    ),
    (
        "scenario_comparison_operations",
        ("operation_id", "comparison_id", "command_json", "command_hash", "status", "etag"),
    ),
)


def _read_source(source: Path) -> tuple[int, dict[str, list[tuple[object, ...]]]]:
    if not source.is_file():
        raise CaseStoreError(400, "import_source", "Source must be an existing SQLite case store file")
    try:
        connection = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise CaseStoreError(400, "import_source", "Source is not a readable SQLite database") from exc
    try:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (1, 2):
            raise CaseStoreError(400, "import_source", "Only SQLite case store schemas v1 and v2 can be imported")
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise CaseStoreError(400, "import_source", "Source failed SQLite integrity_check")
        rows: dict[str, list[tuple[object, ...]]] = {}
        for table, columns in COPY_ORDER:
            if version == 1 and table.startswith("scenario_"):
                rows[table] = []
                continue
            rows[table] = connection.execute(
                f"SELECT {','.join(columns)} FROM {table} ORDER BY rowid"
            ).fetchall()
        return version, rows
    except sqlite3.Error as exc:
        raise CaseStoreError(400, "import_source", "Source is not a Spreadline case store") from exc
    finally:
        connection.close()


def import_sqlite_store(database: Database, source: Path, owner_id: str) -> dict[str, int]:
    """Copy `source` into `owner_id`'s history. Refuses any case or operation that already exists."""
    store = CaseStore(database, owner_id=owner_id)
    version, rows = _read_source(source)
    try:
        with store._db(write=True) as connection:
            for table, columns in COPY_ORDER:
                for row in rows[table]:
                    connection.execute(
                        f"INSERT INTO {table} (owner_id,{','.join(columns)}) "
                        f"VALUES (%s,{','.join(['%s'] * len(columns))})",
                        (store.owner_id, *row),
                    )
            # Deferred foreign keys are checked now, then every revision is re-derived before commit.
            connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
            result = store._verify(connection, store.owner_id)
    except CaseStoreError as exc:
        if isinstance(exc.__cause__, psycopg.errors.UniqueViolation):
            raise CaseStoreError(
                409, "import_conflict", "A case, run or operation in the source already exists; nothing was imported"
            ) from exc
        raise
    return {"source_schema_version": version, **result}
