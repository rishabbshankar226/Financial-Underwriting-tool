"""Postgres access for saved cases: one lazily opened pool per configured URL, owner-scoped transactions."""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg import errors as pg_errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from .case_errors import CaseStoreError
from .db_migrations import applied_state, expected_state

DATABASE_URL_ENV = "SPREADLINE_DATABASE_URL"
POOL_SIZE_ENV = "SPREADLINE_DATABASE_POOL_SIZE"
POOL_WAIT_SECONDS = 5.0
PROBE_TIMEOUT_SECONDS = 2
STATEMENT_TIMEOUT_MS = 30_000
Connection = psycopg.Connection[dict[str, Any]]

# psycopg's pool logs every failed connection attempt with the driver's message. For a malformed URL that
# message quotes part of the URL, password included, so quoted values that look like connection-string
# fragments (and any whole URL) are replaced before the record reaches a log handler.
_URL = re.compile(r"postgres(?:ql)?://\S+")
_QUOTED = re.compile(r'"([^"]*)"')
_FRAGMENT = re.compile(r"[@:/?#%&=\s]")


def redact_connection_details(text: str) -> str:
    text = _URL.sub("<redacted-url>", text)
    return _QUOTED.sub(
        lambda match: '"<redacted>"' if _FRAGMENT.search(match.group(1)) or len(match.group(1)) > 64 else match.group(0),
        text,
    )


class RedactConnectionDetails(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_connection_details(record.getMessage())
        record.args = None
        return True


logging.getLogger("psycopg.pool").addFilter(RedactConnectionDetails())

_BUSY = (
    pg_errors.LockNotAvailable,
    pg_errors.SerializationFailure,
    pg_errors.DeadlockDetected,
    pg_errors.QueryCanceled,
)


@dataclass
class Database:
    url: str
    pool: ConnectionPool[Connection]
    server_version: str | None = None
    _checked: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _ensure_schema(self, connection: Connection) -> None:
        """Refuse storage until this build's migrations are applied exactly, once per pool."""
        if self._checked:
            return
        with self._lock:
            if self._checked:
                return
            try:
                applied = applied_state(connection)
            except pg_errors.UndefinedTable as exc:
                raise CaseStoreError(
                    503, "storage_schema", "Case database is not migrated; run tools.db migrate"
                ) from exc
            if applied != expected_state():
                raise CaseStoreError(
                    503, "storage_schema", "Case database migrations do not match this build"
                )
            row = connection.execute("SHOW server_version").fetchone()
            self.server_version = str(row["server_version"]) if row else None
            self._checked = True

    def _reachable(self) -> bool:
        try:
            with psycopg.connect(self.url, connect_timeout=PROBE_TIMEOUT_SECONDS):
                return True
        except psycopg.Error:
            return False

    @contextmanager
    def transaction(
        self, owner_id: str | None, *, write: bool, lock_timeout: float
    ) -> Iterator[Connection]:
        """One atomic transaction whose row-level security scope is `owner_id`.

        `owner_id=None` is only for operator tools connected as the table owner.
        """
        try:
            with self.pool.connection(timeout=POOL_WAIT_SECONDS) as connection:
                self._ensure_schema(connection)
                with connection.transaction():
                    connection.execute(
                        "SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE"
                        if write
                        else "SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY"
                    )
                    connection.execute(
                        "SELECT set_config('spreadline.owner_id', %s, true),"
                        " set_config('lock_timeout', %s, true),"
                        " set_config('statement_timeout', %s, true),"
                        " set_config('search_path', 'spreadline, pg_catalog', true)",
                        (owner_id or "", f"{max(1, int(lock_timeout * 1000))}ms", f"{STATEMENT_TIMEOUT_MS}ms"),
                    )
                    if owner_id is not None:
                        # Row-level security binds whatever login the URL names (spreadline_app, or a
                        # pooler login that was granted spreadline_app) for this transaction only.
                        connection.execute("SET LOCAL ROLE spreadline_app")
                    yield connection
        except CaseStoreError:
            raise
        except PoolTimeout as exc:
            # Only on this failure path: tell an unreachable database apart from a pool whose
            # connections are all in use, so clients are not told to retry against an outage.
            if not self._reachable():
                raise CaseStoreError(
                    503, "storage_unavailable", "Case storage is unreachable; no write was accepted"
                ) from exc
            raise CaseStoreError(503, "storage_busy", "Storage is busy; retry the identical operation") from exc
        except _BUSY as exc:
            raise CaseStoreError(503, "storage_busy", "Storage is busy; retry the identical operation") from exc
        except psycopg.DataError as exc:
            # Postgres refused to read stored text as data (for example invalid JSON in a listing cast).
            raise CaseStoreError(503, "storage_integrity", "Stored data failed content verification") from exc
        except psycopg.OperationalError as exc:
            raise CaseStoreError(
                503, "storage_unavailable", "Case storage is unreachable; no write was accepted"
            ) from exc
        except psycopg.Error as exc:
            raise CaseStoreError(503, "storage_error", "Case storage failed; no write was accepted") from exc


_databases: dict[str, Database] = {}
_databases_lock = threading.Lock()


def database_for(url: str) -> Database:
    with _databases_lock:
        database = _databases.get(url)
        if database is None:
            size = os.environ.get(POOL_SIZE_ENV, "").strip()
            max_size = int(size) if size.isdigit() and 1 <= int(size) <= 50 else 5
            pool: ConnectionPool[Connection] = ConnectionPool(
                url,
                connection_class=psycopg.Connection,
                kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
                min_size=0,
                max_size=max_size,
                check=ConnectionPool.check_connection,
                open=False,
                name="spreadline",
            )
            pool.open(wait=False)
            database = Database(url, pool)
            _databases[url] = database
        return database


def configured_database() -> Database:
    url = os.environ.get(DATABASE_URL_ENV, "").strip()
    if not url:
        raise CaseStoreError(
            503, "storage_not_configured", f"Set {DATABASE_URL_ENV} to enable saved cases"
        )
    return database_for(url)


def close_all() -> None:
    """Close every pool; tests call this between databases, the app at shutdown."""
    with _databases_lock:
        databases = list(_databases.values())
        _databases.clear()
    for database in databases:
        database.pool.close()
