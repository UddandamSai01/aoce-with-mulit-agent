import sqlite3
from contextlib import closing
from pathlib import Path

import migrate_sqlite_to_postgres as migration


def test_quota_database_uses_api_quota_configured_path():
    from app.research_agent.tools.api_quota import DB_PATH

    assert migration.QUOTA_DB_PATH == DB_PATH
    assert migration.QUOTA_DB_PATH == (
        Path(__file__).resolve().parents[1]
        / "app"
        / "data"
        / "api_quota.db"
    )


def test_initialize_schema_requires_database_url_before_initialization(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(migration, "is_postgres_configured", lambda: False)
    monkeypatch.setattr(migration, "DATABASE_PATH", tmp_path / "source.db")

    def unexpected_initialization():
        raise AssertionError("Schema initialization must not run")

    monkeypatch.setattr(
        migration,
        "initialize_postgres_schema",
        unexpected_initialization,
        raising=False,
    )

    assert migration.main(["--initialize-schema"]) == 2
    assert "DATABASE_URL must be set" in capsys.readouterr().out


class DuplicateAwareCursor:
    def __init__(self, rowcount=0):
        self.rowcount = rowcount


class DuplicateAwareDestination:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql, params=None):
        if "ON CONFLICT DO NOTHING" not in sql:
            raise AssertionError("Migration insert must be conflict-safe")
        return DuplicateAwareCursor(rowcount=0)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def test_duplicate_copy_is_repeatable(tmp_path):
    source_path = tmp_path / "source.db"
    with closing(sqlite3.connect(source_path)) as source:
        source.execute("CREATE TABLE users (id INTEGER, username TEXT)")
        source.execute("INSERT INTO users VALUES (?, ?)", (1, "admin"))
        source.commit()

    with closing(sqlite3.connect(source_path)) as source:
        source.row_factory = sqlite3.Row
        destination = DuplicateAwareDestination()
        row_count, inserted, missing = migration.copy_table(
            source,
            destination,
            "users",
        )

    assert (row_count, inserted, missing) == (1, 0, 0)
    assert destination.commits == 1


def test_missing_source_table_is_reported(tmp_path):
    source_path = tmp_path / "source.db"
    with closing(sqlite3.connect(source_path)):
        pass

    with closing(sqlite3.connect(source_path)) as source:
        source.row_factory = sqlite3.Row
        destination = DuplicateAwareDestination()
        row_count, inserted, missing = migration.copy_table(
            source,
            destination,
            "not_a_table",
        )

    assert (row_count, inserted, missing) == (0, 0, 1)


class SequenceDestination:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if "pg_get_serial_sequence" in sql:
            return SequenceCursor({"sequence_name": "users_id_seq"})
        if "SELECT setval" in sql:
            return SequenceCursor({"setval": 9})
        raise AssertionError(sql)

    def commit(self):
        pass

    def rollback(self):
        pass


class SequenceCursor:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return DictSequenceRow(self.row)


class DictSequenceRow(dict):
    pass


def test_sequence_synchronization_uses_serial_sequence(monkeypatch):
    destination = SequenceDestination()
    tables = migration.SERIAL_TABLES[:]

    monkeypatch.setattr(migration, "SERIAL_TABLES", ["users"])
    migration.synchronize_sequences(destination)

    pg_get_call = destination.calls[0]
    setval_call = destination.calls[1]

    assert pg_get_call == (
        "SELECT pg_get_serial_sequence(%s, %s) AS sequence_name",
        ("users", "id"),
    )
    assert "COALESCE((SELECT MAX(id) FROM \"users\"), 1)" in setval_call[0]
    assert "EXISTS(SELECT 1 FROM \"users\")" in setval_call[0]
    assert setval_call[1] == ("users_id_seq",)
