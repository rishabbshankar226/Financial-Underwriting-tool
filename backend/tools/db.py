"""Apply Spreadline's Postgres migrations. Run as the database owner, never as spreadline_app."""

import argparse
import json
import os
import sys

from app.db_migrations import apply_migrations


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    migrate = subcommands.add_parser("migrate", help="Apply missing migrations; refuse edited ones")
    migrate.add_argument(
        "--url-env",
        default="SPREADLINE_MIGRATION_URL",
        help="Environment variable holding the owner connection URL (keeps the password off argv)",
    )
    args = parser.parse_args()
    url = os.environ.get(args.url_env, "").strip()
    if not url:
        print(json.dumps({"error": "missing_url", "message": f"Set {args.url_env}"}), file=sys.stderr)
        return 1
    try:
        result = apply_migrations(url)
    except Exception as exc:  # noqa: BLE001 - operator tool reports any failure as one JSON line
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}), file=sys.stderr)
        return 1
    print(json.dumps({"operation": "migrate", **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
