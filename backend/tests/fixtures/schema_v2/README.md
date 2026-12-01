# Schema v2 SQLite store (archived)

A SQLite case store written by the last SQLite-based build (commit `2ef54d0`) with actor
`render-beta`: one Alpine case with two revisions and one retained scenario comparison.
`tools.case_store import-sqlite` must copy it into Postgres byte for byte; see
`tests/test_sqlite_import.py`. `iterdump` omits `PRAGMA user_version`, so `PRAGMA user_version=2;` was appended to the dump, as the v1 fixture also does. Regenerating it requires that commit's code; never edit it otherwise.
