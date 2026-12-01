"""Own a fresh migrated database on the local Supabase stack and a backend process for this browser run."""

import json
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

APP_PASSWORD = "spreadline-e2e-app-role"


def with_database(url, name, user=None, password=None):
    parts = urlsplit(url)
    netloc = parts.netloc if user is None else f"{user}:{password}@{parts.netloc.rsplit('@', 1)[-1]}"
    return urlunsplit((parts.scheme, netloc, "/" + name, parts.query, parts.fragment))


def main():
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "backend"))
    import psycopg
    from app.db_migrations import apply_migrations

    status = json.loads(os.environ["SPREADLINE_E2E_SUPABASE"])
    admin = status["DB_URL"]
    name = f"spreadline_e2e_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as connection:
        connection.execute(f'CREATE DATABASE "{name}"')
    try:
        apply_migrations(with_database(admin, name))
        with psycopg.connect(admin, autocommit=True) as connection:
            connection.execute(f"ALTER ROLE spreadline_app LOGIN PASSWORD '{APP_PASSWORD}'")
        environment = dict(os.environ)
        environment["SPREADLINE_DATABASE_URL"] = with_database(admin, name, "spreadline_app", APP_PASSWORD)
        environment["SPREADLINE_SUPABASE_URL"] = status["API_URL"]
        for variable in ("SPREADLINE_BUILD_REVISION", "SPREADLINE_AUTH_JWKS", "SPREADLINE_E2E_SUPABASE"):
            environment.pop(variable, None)
        process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"],
            cwd=root / "backend",
            env=environment,
        )

        def stop(signum, frame):
            if process.poll() is None:
                process.terminate()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        try:
            return process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    finally:
        with psycopg.connect(admin, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


if __name__ == "__main__":
    sys.exit(main())
