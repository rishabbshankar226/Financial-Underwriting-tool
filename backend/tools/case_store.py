"""Verify saved cases on Postgres, or import an archived SQLite store into one account.

Run with the database owner URL (SPREADLINE_MIGRATION_URL by default) so every account is reachable.
"""

import argparse
import json
import os
import sys
from pathlib import Path

from app.cases import CaseStore, CaseStoreError
from app.database import database_for
from app.sqlite_import import import_sqlite_store


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    verify = subcommands.add_parser("verify", help="Re-derive every owner's history; exit 1 on any mismatch")
    verify.add_argument("--url-env", default="SPREADLINE_MIGRATION_URL")
    verify.add_argument("--owner", help="Verify one account UUID only")
    importer = subcommands.add_parser("import-sqlite", help="Copy a SQLite case store (schema v1/v2) into one account")
    importer.add_argument("--url-env", default="SPREADLINE_MIGRATION_URL")
    importer.add_argument("--source", required=True, help="SQLite case store file; opened read-only")
    importer.add_argument("--owner", required=True, help="Account UUID (Supabase user id) that will own the cases")
    args = parser.parse_args()
    url = os.environ.get(args.url_env, "").strip()
    if not url:
        print(json.dumps({"error": "missing_url", "message": f"Set {args.url_env}"}), file=sys.stderr)
        return 1
    database = database_for(url)
    try:
        if args.command == "import-sqlite":
            result = import_sqlite_store(database, Path(args.source), args.owner)
            print(json.dumps({"operation": args.command, **result}, sort_keys=True))
            return 0
        if args.owner:
            owners = [args.owner]
        else:
            with database.transaction(None, write=False, lock_timeout=2.0) as connection:
                owners = [str(row["owner_id"]) for row in connection.execute(
                    "SELECT DISTINCT owner_id FROM cases ORDER BY owner_id"
                ).fetchall()]
        totals: dict[str, int] = {"owners": len(owners)}
        for owner in owners:
            for key, value in CaseStore(database, owner_id=owner).verify().items():
                totals[key] = value if key == "schema_version" else totals.get(key, 0) + value
    except CaseStoreError as exc:
        print(json.dumps({"error": exc.code, "message": str(exc)}), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(json.dumps({"error": "invalid_argument", "message": str(exc)}), file=sys.stderr)
        return 1
    finally:
        database.pool.close()
    print(json.dumps({"operation": args.command, **totals}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
