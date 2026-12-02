import os
import re
import sqlite3
from pathlib import Path

from app.config import settings
from app.logger import logger


BASE_DIR = Path(__file__).resolve().parents[2]
DATABASE_DIR = BASE_DIR / "data"
DATABASE_PATH = DATABASE_DIR / "airport_operations.db"

_configured_database_path = os.getenv("AOCE_DB_PATH")
if _configured_database_path:
    _configured_path = Path(_configured_database_path).expanduser()
    if not _configured_path.is_absolute():
        _configured_path = BASE_DIR / _configured_path
    DATABASE_DIR = _configured_path.parent
    DATABASE_PATH = _configured_path


DATABASE_URL = (settings.database_url or "").strip() or None
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)


class DictRow(dict):
    def __init__(self, names, values):
        super().__init__(zip(names, values))
        self._names = tuple(names)

    def __getitem__(self, key):
        if isinstance(key, int):
            if key < 0:
                key = len(self._names) + key
            if 0 <= key < len(self._names):
                return super().__getitem__(self._names[key])
            raise IndexError(key)
        return super().__getitem__(key)


def _dict_row_factory(cursor):
    description = cursor.description

    # DDL and other statements may not return result columns.
    if description is None:
        return lambda values: values

    names = [column.name for column in description]
    return lambda values: DictRow(names, values)


def _replace_qmarks(sql: str) -> str:
    output = []
    i = 0
    while i < len(sql):
        if sql.startswith("--", i):
            end = sql.find("\n", i + 2)
            if end == -1:
                output.append(sql[i:])
                break
            output.append(sql[i:end])
            i = end
            continue

        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            if end == -1:
                output.append(sql[i:])
                break
            output.append(sql[i:end + 2])
            i = end + 2
            continue

        if sql[i] == "$":
            match = re.match(r"\$[A-Za-z_][A-Za-z0-9]*\$|\$\$", sql[i:])
            if match:
                tag = match.group(0)
                end = sql.find(tag, i + len(tag))
                if end == -1:
                    output.append(sql[i:])
                    break
                output.append(sql[i:end + len(tag)])
                i = end + len(tag)
                continue

        char = sql[i]
        if char in ("'", '"'):
            output.append(char)
            i += 1
            while i < len(sql):
                quote_char = sql[i]
                output.append(quote_char)
                i += 1
                if quote_char == char:
                    if i < len(sql) and sql[i] == char:
                        output.append(char)
                        i += 1
                        continue
                    break
                if quote_char == "\\" and i < len(sql):
                    output.append(sql[i])
                    i += 1
            continue

        if char == "?":
            next_char = sql[i + 1:i + 2]
            if next_char in ("|", "&"):
                output.append(char)
            elif next_char in ("'", '"') or (next_char.isspace() if next_char else False):
                previous = sql[i - 1:i] if i > 0 else ""
                before_previous = sql[i - 2:i - 1] if i > 1 else ""
                if before_previous in ("=", "<", ">", "!", "(", ","):
                    output.append("%s")
                elif previous in ("=", "<", ">", "!", "(", ","):
                    output.append("%s")
                else:
                    output.append(char)
            else:
                output.append("%s")
        else:
            output.append(char)
        i += 1
    return "".join(output)


class PostgresCursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self._lastrowid = None
        cursor.row_factory = _dict_row_factory

    @property
    def lastrowid(self):
        raise RuntimeError(
            "PostgreSQL inserts must use RETURNING to obtain generated IDs"
        )

    def execute(self, sql, params=None):
        sql = sql.strip()
        upper = sql.upper()
        insert_or_ignore = bool(re.search(r"(?is)\bINSERT\s+OR\s+IGNORE\b", sql))

        if upper == "BEGIN IMMEDIATE":
            self._cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                ("aoce", "general"),
            )
            return self

        if upper == "PRAGMA FOREIGN_KEYS = ON":
            self._cursor.execute("SELECT 1")
            return self

        pragma_match = re.match(r"(?is)^PRAGMA\s+TABLE_INFO\(([^)]+)\)$", sql)
        if pragma_match:
            table = pragma_match.group(1).strip().strip("\"'")
            self._cursor.execute(
                """
                SELECT ordinal_position - 1 AS cid, column_name AS name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = %s
                ORDER BY ordinal_position
                """,
                (table,),
            )
            return self

        sql = re.sub(
            r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b",
            "SERIAL PRIMARY KEY",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(r"(?is)\bINSERT\s+OR\s+IGNORE\b", "INSERT", sql)
        if insert_or_ignore:
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        sql = re.sub(r"\blength\s*\(", "length(", sql, flags=re.IGNORECASE)
        sql = _replace_qmarks(sql)

        if params is None:
            self._cursor.execute(sql)
        else:
            self._cursor.execute(sql, params)
        return self

    def fetchone(self):
        value = self._cursor.fetchone()
        return value

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class PostgresConnection:
    def __init__(self, connection):
        self._connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def cursor(self):
        return PostgresCursor(self._connection.cursor())

    def begin_immediate(self, lock_key: str):
        self._connection.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
            ("aoce", lock_key),
        )

    def execute(self, sql, params=None):
        cursor = self.cursor()
        cursor.execute(sql, params)
        return cursor

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def close(self):
        self._connection.close()


def is_postgres_configured() -> bool:
    return bool(DATABASE_URL)


def begin_immediate(connection, lock_key: str) -> None:
    if isinstance(connection, PostgresConnection):
        connection.begin_immediate(lock_key)
    else:
        connection.execute("BEGIN IMMEDIATE")


def get_db_connection():
    if DATABASE_URL:
        try:
            import psycopg

            connection = psycopg.connect(
                DATABASE_URL,
                connect_timeout=10,
                application_name="aoce-backend",
            )
            connection.autocommit = False
            logger.info("PostgreSQL database connection established")
            return PostgresConnection(connection)
        except Exception:
            logger.exception("Failed to connect to PostgreSQL database")
            raise

    try:
        DATABASE_DIR.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(DATABASE_PATH, timeout=10)
        connection.row_factory = sqlite3.Row
        logger.info("SQLite database connection established")
        return connection
    except sqlite3.Error:
        logger.exception("Failed to connect to SQLite database")
        raise