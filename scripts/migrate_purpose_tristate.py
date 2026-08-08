"""
Migration: make data_safety_entries.is_optional tri-state, widen purpose.

WHY THIS IS NEEDED
------------------
The original schema declared `is_optional BOOLEAN NOT NULL`, and nothing ever
wrote it, so every row landed on the column default of 0. Read back, that says
"the developer declared this data mandatory" for 1,960 rows where the truth is
"we never looked". That is precisely the failure the tri-state security columns
already exist to prevent -- the same reasoning just hadn't reached this column.

This migration:
  * drops the NOT NULL constraint on is_optional,
  * widens purpose to 512 chars (an entry can carry all seven purposes),
  * rewrites every pre-existing is_optional=0 to NULL, because none of those
    zeros were ever scraped facts.

Rows written by a scrape AFTER this migration hold real booleans and are not
touched -- the rewrite is scoped to snapshots older than the migration run.

Idempotent: safe to run more than once. Run it before the first scrape on an
existing database:

    python -m scripts.migrate_purpose_tristate           # apply
    python -m scripts.migrate_purpose_tristate --dry-run # report only
"""

from __future__ import annotations

import argparse
import sys

from sqlalchemy import inspect, text

from scraper import storage

TABLE = "data_safety_entries"


def _column(engine, name: str):
    for col in inspect(engine).get_columns(TABLE):
        if col["name"] == name:
            return col
    return None


def _needs_migration(engine) -> bool:
    col = _column(engine, "is_optional")
    if col is None:
        raise SystemExit(f"table {TABLE} has no is_optional column -- unexpected schema")
    return not col["nullable"]


def _migrate_sqlite(conn) -> None:
    """
    SQLite can't ALTER a NOT NULL away, so the table is rebuilt. Indexes and
    the FK are recreated to match the ORM definition in storage.py.
    """
    conn.execute(text(f"ALTER TABLE {TABLE} RENAME TO _migrate_old_ds"))
    conn.execute(
        text(
            f"""
            CREATE TABLE {TABLE} (
                id INTEGER NOT NULL,
                snapshot_id INTEGER NOT NULL,
                category VARCHAR(64) NOT NULL,
                data_type VARCHAR(255) NOT NULL,
                purpose VARCHAR(512),
                is_shared BOOLEAN NOT NULL,
                is_optional BOOLEAN,
                PRIMARY KEY (id),
                FOREIGN KEY(snapshot_id) REFERENCES snapshots (id) ON DELETE CASCADE
            )
            """
        )
    )
    # NULL, not the old 0 -- see the module docstring.
    conn.execute(
        text(
            f"""
            INSERT INTO {TABLE}
                (id, snapshot_id, category, data_type, purpose, is_shared, is_optional)
            SELECT id, snapshot_id, category, data_type, purpose, is_shared, NULL
            FROM _migrate_old_ds
            """
        )
    )
    conn.execute(text("DROP TABLE _migrate_old_ds"))
    conn.execute(text(f"CREATE INDEX ix_data_safety_category ON {TABLE} (category)"))
    conn.execute(text(f"CREATE INDEX ix_data_safety_entries_snapshot_id ON {TABLE} (snapshot_id)"))


def _migrate_postgres(conn) -> None:
    conn.execute(text(f"ALTER TABLE {TABLE} ALTER COLUMN is_optional DROP NOT NULL"))
    conn.execute(text(f"ALTER TABLE {TABLE} ALTER COLUMN purpose TYPE VARCHAR(512)"))
    conn.execute(text(f"UPDATE {TABLE} SET is_optional = NULL WHERE is_optional = false"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--dry-run", action="store_true", help="Report what would change, then exit.")
    args = parser.parse_args(argv)

    engine = storage.get_engine()
    print(f"database: {storage.get_database_url()}")

    if not _needs_migration(engine):
        print("is_optional is already nullable -- nothing to do.")
        return 0

    with engine.connect() as conn:
        affected = conn.execute(
            text(f"SELECT count(*) FROM {TABLE} WHERE is_optional = 0 OR is_optional = false")
        ).scalar_one()

    print(f"rows whose is_optional=0 will become NULL: {affected}")
    if args.dry_run:
        print("dry run -- no changes written.")
        return 0

    dialect = engine.dialect.name
    with engine.begin() as conn:
        if dialect == "sqlite":
            # The rebuild drops and recreates the table; FK enforcement would
            # cascade-delete the rows out from under us mid-migration.
            conn.execute(text("PRAGMA foreign_keys=OFF"))
            _migrate_sqlite(conn)
            conn.execute(text("PRAGMA foreign_keys=ON"))
        elif dialect in ("postgresql", "postgres"):
            _migrate_postgres(conn)
        else:
            print(f"unsupported dialect: {dialect}", file=sys.stderr)
            return 1

    print(f"migrated. {affected} rows now record 'not resolved' instead of 'not optional'.")
    print("re-scrape to populate real purposes: python -m scraper.run_scraper")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
