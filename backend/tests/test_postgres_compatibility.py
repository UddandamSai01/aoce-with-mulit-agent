from pathlib import Path

from app.database.connection import (
    DictRow,
    PostgresConnection,
    PostgresCursor,
    _replace_qmarks,
)


def test_advisory_lock_uses_transaction_scoped_int_signature():
    class FakeConnection:
        def __init__(self):
            self.args = None

        def execute(self, sql, params=None):
            self.args = (sql, params)

    fake = FakeConnection()
    connection = PostgresConnection(fake)
    connection.begin_immediate("staff_shifts")

    sql, params = fake.args
    assert sql == (
        "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))"
    )
    assert params == ("aoce", "staff_shifts")


def test_postgres_cursor_begin_immediate_uses_consistent_namespace():
    class FakeCursor:
        def __init__(self):
            self.row_factory = None
            self.args = None

        def execute(self, sql, params=None):
            self.args = (sql, params)

    fake = FakeCursor()
    cursor = PostgresCursor(fake)
    cursor.execute("BEGIN IMMEDIATE")

    sql, params = fake.args
    assert "pg_advisory_xact_lock" in sql
    assert params == ("aoce", "general")


def test_placeholder_parser_preserves_comments_quotes_and_dollar_quotes():
    assert _replace_qmarks("SELECT '?' -- ?\nFROM x /* ? */ WHERE a=?") == (
        "SELECT '?' -- ?\nFROM x /* ? */ WHERE a=%s"
    )
    assert _replace_qmarks("SELECT $$a?b$$, $tag$a?b$tag$, a=?") == (
        "SELECT $$a?b$$, $tag$a?b$tag$, a=%s"
    )
    assert _replace_qmarks("WHERE payload ? 'key'") == (
        "WHERE payload ? 'key'"
    )
    assert _replace_qmarks("WHERE payload ?| array['key']") == (
        "WHERE payload ?| array['key']"
    )


def test_dict_row_supports_names_and_positions():
    row = DictRow(["id", "name"], [7, "HYD"])

    assert dict(row) == {"id": 7, "name": "HYD"}
    assert row["id"] == 7
    assert row[0] == 7
    assert row[-1] == "HYD"


def test_serial_conversion_and_lastrowid_guard():
    class FakeCursor:
        def __init__(self):
            self.row_factory = None
            self.executed = None

        def execute(self, sql, params=None):
            self.executed = (sql, params)

    fake = FakeCursor()
    cursor = PostgresCursor(fake)
    cursor.execute(
        "CREATE TABLE flights (id INTEGER PRIMARY KEY AUTOINCREMENT)"
    )

    sql, _ = fake.executed
    assert "SERIAL PRIMARY KEY" in sql
    assert "AUTOINCREMENT" not in sql

    try:
        _ = cursor.lastrowid
    except RuntimeError as exc:
        assert "RETURNING" in str(exc)
    else:
        raise AssertionError("PostgreSQL lastrowid must be prohibited")


def test_postgres_table_info_exposes_sqlite_compatible_name_position():
    class FakeCursor:
        def __init__(self):
            self.row_factory = None
            self.executed = None

        def execute(self, sql, params=None):
            self.executed = (sql, params)

    fake = FakeCursor()
    cursor = PostgresCursor(fake)
    cursor.execute("PRAGMA table_info(endpoint_usage)")

    sql, params = fake.executed
    assert "ordinal_position - 1 AS cid, column_name AS name" in sql
    assert "information_schema.columns" in sql
    assert params == ("endpoint_usage",)


def test_runtime_inserts_use_returning_and_staff_member_does_not():
    app_root = Path(__file__).resolve().parents[1] / "app"
    files = [
        app_root / "database" / "flight_database.py",
        app_root / "database" / "staff_management.py",
        app_root / "database" / "staff_shift_management.py",
        app_root / "tools" / "staff_allocation_tool.py",
    ]

    combined = "\n".join(path.read_text(encoding="utf-8") for path in files)
    assert ".lastrowid" not in combined
    assert combined.count("RETURNING id") >= 5

    staff_management = (
        app_root / "database" / "staff_management.py"
    ).read_text(encoding="utf-8")
    staff_insert = staff_management[
        staff_management.index("INSERT INTO staff_members"):
        staff_management.index("staff_airport_assignments")
    ]
    assert "RETURNING id" not in staff_insert
