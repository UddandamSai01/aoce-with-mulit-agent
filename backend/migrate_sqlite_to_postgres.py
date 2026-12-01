"""Explicit, repeatable SQLite-to-PostgreSQL application data copy."""

import argparse
import sqlite3
import sys
from pathlib import Path

from app.database.connection import (
    DATABASE_PATH,
    get_db_connection,
    is_postgres_configured,
)
from app.research_agent.tools.api_quota import DB_PATH as QUOTA_DB_PATH


TABLES = [
    "users",
    "staff_members",
    "workflows",
    "permission_requests",
    "audit_logs",
    "action_proposals",
    "action_proposal_generations",
    "short_term_memories",
    "operational_memories",
    "flights",
    "flight_risk_factors",
    "flight_dependencies",
    "gate_assignments",
    "runway_status",
    "staff_shifts",
    "staff_assignments",
    "staff_airport_assignments",
    "resource_inventory",
    "resource_reservations",
    "monitored_airports",
    "cirium_airport_snapshots",
]

SERIAL_TABLES = [
    "users",
    "workflows",
    "permission_requests",
    "audit_logs",
    "operational_memories",
    "action_proposals",
    "flights",
    "flight_risk_factors",
    "flight_dependencies",
    "gate_assignments",
    "runway_status",
    "staff_shifts",
    "staff_assignments",
    "staff_airport_assignments",
    "monitored_airports",
]

QUOTA_TABLES = ("quota", "endpoint_usage", "pending_request")


class MigrationError(RuntimeError):
    pass


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def open_sqlite_read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise MigrationError(f"SQLite source database not found: {path}")
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def source_table_exists(source: sqlite3.Connection, table: str) -> bool:
    row = source.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def copy_table(
    source: sqlite3.Connection,
    destination,
    table: str,
) -> tuple[int, int, int]:
    if not source_table_exists(source, table):
        print(f"MISSING SOURCE TABLE: {table}")
        return 0, 0, 1

    columns = source.execute(
        f"PRAGMA table_info({quote_identifier(table)})"
    ).fetchall()
    if not columns:
        print(f"MISSING SOURCE TABLE: {table}")
        return 0, 0, 1

    column_names = [row["name"] for row in columns]
    rows = source.execute(
        f"SELECT * FROM {quote_identifier(table)}"
    ).fetchall()

    inserted = 0
    skipped = 0
    try:
        for row in rows:
            values = tuple(row[name] for name in column_names)
            placeholders = ", ".join(["%s"] * len(column_names))
            selected_columns = ", ".join(
                quote_identifier(name) for name in column_names
            )
            cursor = destination.execute(
                f"INSERT INTO {quote_identifier(table)} ({selected_columns}) "
                f"VALUES ({placeholders}) ON CONFLICT DO NOTHING",
                values,
            )
            if getattr(cursor, "rowcount", 0) == 1:
                inserted += 1
            else:
                skipped += 1
        destination.commit()
    except Exception as exc:
        destination.rollback()
        raise MigrationError(f"{table}: copy failed: {exc}") from exc

    print(
        f"{table}: source={len(rows)} inserted={inserted} "
        f"duplicates_skipped={skipped}"
    )
    return len(rows), inserted, 0


def copy_quota_tables(destination) -> tuple[int, int, int]:
    missing = 0
    source_rows = 0
    inserted = 0

    if not QUOTA_DB_PATH.is_file():
        print(f"MISSING SOURCE TABLES: quota database not found: {QUOTA_DB_PATH}")
        return 0, 0, 1

    with open_sqlite_read_only(QUOTA_DB_PATH) as source:
        for table in QUOTA_TABLES:
            table_rows, table_inserted, table_missing = copy_table(
                source,
                destination,
                table,
            )
            source_rows += table_rows
            inserted += table_inserted
            missing += table_missing

    return source_rows, inserted, missing


def synchronize_sequences(destination) -> None:
    for table in SERIAL_TABLES:
        if table == "operational_memories":
            column = "id"
        else:
            column = "id"

        cursor = destination.execute(
            "SELECT pg_get_serial_sequence(%s, %s) AS sequence_name",
            (table, column),
        )
        row = cursor.fetchone()
        if row is None:
            raise MigrationError(
                f"{table}.{column}: pg_get_serial_sequence returned no row"
            )

        sequence_name = (
            row["sequence_name"]
            if hasattr(row, "keys") and "sequence_name" in row.keys()
            else row[0]
        )
        if not sequence_name:
            raise MigrationError(
                f"{table}.{column}: no PostgreSQL SERIAL sequence found"
            )

        qualified_table = quote_identifier(table)
        cursor = destination.execute(
            f"SELECT setval(%s, "
            f"COALESCE((SELECT MAX(id) FROM {qualified_table}), 1), "
            f"EXISTS(SELECT 1 FROM {qualified_table}))",
            (sequence_name,),
        )
        result = cursor.fetchone()
        value = (
            result["setval"]
            if result is not None
            and hasattr(result, "keys")
            and "setval" in result.keys()
            else (result[0] if result is not None else None)
        )
        print(f"{table}.{column}: sequence synchronized to {value}")

    destination.commit()


def initialize_postgres_schema() -> None:
    from app.database.database import (
        initialize_action_proposals_table,
        initialize_audit_logs_table,
        initialize_database,
        initialize_memory_tables,
        initialize_permission_requests_table,
        initialize_workflow_table,
    )
    from app.database.flight_database import initialize_flight_database
    from app.database.gate_database import initialize_gate_assignments_table
    from app.database.runway_database import initialize_runway_database
    from app.database.staff_database import initialize_staff_tables
    from app.database.cirium_snapshots import initialize_cirium_snapshot_table
    from app.database.airport_monitoring import create_airport_monitoring_table
    from app.agents.resource_capacity import initialize_resource_capacity_tables
    from app.research_agent.tools.api_quota import ApiQuota

    initialize_database()
    initialize_workflow_table()
    initialize_permission_requests_table()
    initialize_audit_logs_table()
    initialize_action_proposals_table()
    initialize_memory_tables()
    initialize_cirium_snapshot_table()
    initialize_flight_database()
    initialize_gate_assignments_table()
    initialize_runway_database()
    initialize_staff_tables()
    initialize_resource_capacity_tables()
    create_airport_monitoring_table()
    ApiQuota()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Copy existing AOCE SQLite data into PostgreSQL."
    )
    parser.add_argument(
        "--initialize-schema",
        action="store_true",
        help="Initialize PostgreSQL schemas explicitly before copying.",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)

    if not is_postgres_configured():
        print("DATABASE_URL must be set to a PostgreSQL URL.")
        return 2
    if not DATABASE_PATH.is_file():
        print(f"SQLite source database not found: {DATABASE_PATH}")
        return 2

    if args.initialize_schema:
        print("Initializing PostgreSQL application and quota schemas...")
        try:
            initialize_postgres_schema()
        except Exception as exc:
            print(f"PostgreSQL schema initialization failed: {exc}")
            return 2

    print(f"Source SQLite: {DATABASE_PATH}")
    print(f"Source quota SQLite: {QUOTA_DB_PATH}")

    source = None
    destination = None
    missing = 0

    try:
        source = open_sqlite_read_only(DATABASE_PATH)
        destination = get_db_connection()

        for table in TABLES:
            _, _, table_missing = copy_table(source, destination, table)
            missing += table_missing

        _, _, quota_missing = copy_quota_tables(destination)
        missing += quota_missing

        if missing:
            print(
                "Migration stopped before sequence synchronization "
                f"because {missing} source table(s) were missing."
            )
            return 3

        synchronize_sequences(destination)
    except MigrationError as exc:
        print(f"MIGRATION FAILED: {exc}")
        if destination is not None:
            destination.rollback()
        return 3
    except Exception as exc:
        print(f"MIGRATION FAILED: {type(exc).__name__}: {exc}")
        if destination is not None:
            destination.rollback()
        return 3
    finally:
        if source is not None:
            source.close()
        if destination is not None:
            destination.close()

    print("SQLite-to-PostgreSQL copy completed successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
