"""Contract tests for backend/db.py — schema key safety, identifier handling,
connection lifecycle.

Unit tests run everywhere (no MySQL needed). The live tests are skipped unless
AUDIT_MYSQL_HOST is set, so `pytest` stays green on a machine without a server.
"""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

# Imported after the sys.path insert above, so it cannot be a plain import
# statement at the top of the file.
db = importlib.import_module("db")


# --------------------------------------------------------------------------
# DB_NAME identifier validation
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "name",
    ["aws_costs", "Cost_2026", "a", "x" * 64, "db$1", "DB9"],
)
def test_valid_identifiers_accepted(monkeypatch, name):
    monkeypatch.setenv("DB_NAME", name)
    assert db._database_name() == name


@pytest.mark.parametrize(
    "name",
    [
        "a`b",                                  # backtick breaks the quoting
        "x`; DROP DATABASE aws_costs; -- ",     # full injection payload
        "",                                     # empty
        "x" * 65,                               # over MySQL's 64-char limit
        "my-db",                                # hyphen is not identifier-safe
        "db name",
        "db;DROP",
        "`",
    ],
)
def test_unsafe_identifiers_rejected(monkeypatch, name):
    monkeypatch.setenv("DB_NAME", name)
    with pytest.raises(ValueError, match="DB_NAME"):
        db._database_name()


def test_db_name_default(monkeypatch):
    monkeypatch.delenv("DB_NAME", raising=False)
    assert db._database_name() == "aws_costs"


def test_ensure_database_ddl_uses_validated_name(monkeypatch):
    """A rejected DB_NAME must never reach the DDL string."""
    monkeypatch.setenv("DB_NAME", "x`; DROP DATABASE aws_costs; -- ")

    class Cursor:
        executed = None

        def execute(self, sql, *a):
            Cursor.executed = sql

    with pytest.raises(ValueError):
        db._ensure_database(Cursor())
    assert Cursor.executed is None


# --------------------------------------------------------------------------
# DB_PORT parsing
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [("3306", 3306), (" 3306 ", 3306), ("1", 1)])
def test_port_valid(monkeypatch, raw, expected):
    monkeypatch.setenv("DB_PORT", raw)
    assert db._port() == expected


@pytest.mark.parametrize("raw", ["", "   ", "abc", "3306.5", "0", "65536", "-1"])
def test_port_invalid(monkeypatch, raw):
    monkeypatch.setenv("DB_PORT", raw)
    with pytest.raises(ValueError, match="DB_PORT"):
        db._port()


def test_port_default(monkeypatch):
    monkeypatch.delenv("DB_PORT", raising=False)
    assert db._port() == 3306


def test_config_shape(monkeypatch):
    monkeypatch.setenv("DB_HOST", "db.internal")
    monkeypatch.setenv("DB_PORT", "3307")
    monkeypatch.setenv("DB_USER", "app")
    monkeypatch.setenv("DB_PASS", "s3cret")
    monkeypatch.setenv("DB_NAME", "costs")
    cfg = db._config()
    assert cfg == {
        "host": "db.internal",
        "port": 3307,
        "user": "app",
        "password": "s3cret",
        "database": "costs",
        "autocommit": False,
    }


# --------------------------------------------------------------------------
# Schema: the unique key must be NULL-safe
# --------------------------------------------------------------------------

def test_schema_no_longer_keys_on_nullable_columns():
    """The bug: UNIQUE KEY over four NULLable columns never deduplicates."""
    joined = "\n".join(db._SCHEMA)
    assert "UNIQUE KEY uq_summary (date, service, region, usage_type)" not in joined
    assert "uq_summary_key" in joined
    assert "summary_key" in joined


def test_summary_key_expr_distinguishes_null_from_empty():
    expr = db._SUMMARY_KEY_EXPR
    # Each nullable part needs an explicit NULL sentinel; '' must not collapse
    # onto NULL, so the sentinel cannot be the empty string.
    assert expr.count("IS NULL") == 4
    assert "'N'" in expr
    # Length prefixing keeps values containing the separator unambiguous.
    assert "CHAR_LENGTH" in expr


def test_rebuild_statement_reaggregates_from_cost_data():
    sql = db._REBUILD_SUMMARY
    assert "FROM cost_data" in sql
    assert "GROUP BY date, service, region, usage_type" in sql
    assert "ON DUPLICATE KEY UPDATE" in sql


def test_migration_constants():
    assert db._OLD_INDEX == "uq_summary"
    assert db._NEW_INDEX == "uq_summary_key"


# --------------------------------------------------------------------------
# get_connection: bootstrap connection must not leak
# --------------------------------------------------------------------------

class _FakeError(db.mysql.connector.Error):
    """Must subclass mysql.connector.Error or get_connection's except misses it."""

    def __init__(self, errno):
        super().__init__(msg="fake", errno=errno)
        self.errno = errno


class _FakeCursor:
    def __init__(self, conn, fail_on=None):
        self.conn = conn
        self.fail_on = fail_on

    def execute(self, sql, *a):
        self.conn.statements.append(sql)
        if self.fail_on and self.fail_on in sql:
            raise _FakeError(1064)

    def close(self):
        self.conn.cursor_closed = True


class _FakeConn:
    def __init__(self, fail_on=None):
        self.statements = []
        self.closed = False
        self.cursor_closed = False
        self.fail_on = fail_on

    def cursor(self):
        return _FakeCursor(self, self.fail_on)

    def close(self):
        self.closed = True

    def is_connected(self):
        return not self.closed


def test_bootstrap_connection_closed_when_create_database_fails(monkeypatch):
    """Regression: only the cursor was closed in a finally — the bootstrap
    connection leaked whenever CREATE DATABASE raised."""
    from mysql.connector import errorcode

    bootstrap = _FakeConn(fail_on="CREATE DATABASE")
    main = _FakeConn()
    calls = []

    def fake_connect(**kwargs):
        calls.append(kwargs)
        if "database" in kwargs:
            if len([c for c in calls if "database" in c]) == 1:
                raise _FakeError(errorcode.ER_BAD_DB_ERROR)
            return main
        return bootstrap

    monkeypatch.setattr(db.mysql.connector, "connect", fake_connect)
    monkeypatch.setenv("DB_NAME", "aws_costs")

    with pytest.raises(_FakeError):
        db.get_connection()

    assert bootstrap.closed, "bootstrap connection leaked"
    assert bootstrap.cursor_closed, "bootstrap cursor leaked"


def test_bootstrap_connection_closed_on_success(monkeypatch):
    from mysql.connector import errorcode

    bootstrap = _FakeConn()
    main = _FakeConn()
    calls = []

    def fake_connect(**kwargs):
        calls.append(kwargs)
        if "database" in kwargs:
            if len([c for c in calls if "database" in c]) == 1:
                raise _FakeError(errorcode.ER_BAD_DB_ERROR)
            return main
        return bootstrap

    monkeypatch.setattr(db.mysql.connector, "connect", fake_connect)
    monkeypatch.setenv("DB_NAME", "aws_costs")

    conn = db.get_connection()
    assert conn is main
    assert bootstrap.closed
    assert any("CREATE DATABASE" in s for s in bootstrap.statements)


def test_non_bad_db_error_propagates_without_bootstrap(monkeypatch):
    bootstrap_calls = []

    def fake_connect(**kwargs):
        if "database" not in kwargs:
            bootstrap_calls.append(kwargs)
            return _FakeConn()
        raise _FakeError(1045)  # access denied

    monkeypatch.setattr(db.mysql.connector, "connect", fake_connect)
    monkeypatch.setenv("DB_NAME", "aws_costs")

    with pytest.raises(_FakeError):
        db.get_connection()
    assert bootstrap_calls == [], "must not open a bootstrap connection"


# --------------------------------------------------------------------------
# Migration: idempotent + crash-safe
# --------------------------------------------------------------------------

class _MigCursor:
    """information_schema-aware fake cursor."""

    def __init__(self, columns=(), indexes=(), table_exists=True):
        self.columns = set(columns)
        self.indexes = set(indexes)
        self.table_exists = table_exists
        self.statements = []
        self._last_query = None

    def execute(self, sql, params=None):
        self.statements.append(sql)
        if "information_schema.COLUMNS" in sql:
            self._last_query = ("col", params[2])
        elif "information_schema.STATISTICS" in sql:
            self._last_query = ("idx", params[2])
        else:
            self._last_query = None

    def fetchone(self):
        kind, name = self._last_query
        if kind == "col":
            return (1 if name in self.columns else 0,)
        return (1 if name in self.indexes else 0,)

    @property
    def ddl(self):
        """Statements issued, excluding the information_schema lookups."""
        return [s for s in self.statements if "information_schema" not in s]


def test_migration_noop_on_fresh_database():
    """_SCHEMA already created the new key — nothing to migrate."""
    cur = _MigCursor(columns={"summary_key"}, indexes={"uq_summary_key"})
    db._migrate_summary_key(cur, "aws_costs")
    assert cur.ddl == []


def test_migration_from_old_schema():
    cur = _MigCursor(columns=set(), indexes={"uq_summary"})
    db._migrate_summary_key(cur, "aws_costs")
    joined = " | ".join(cur.ddl)
    assert "DROP INDEX uq_summary" in joined
    assert "ADD COLUMN summary_key" in joined
    assert "DELETE FROM cost_summary" in joined
    assert "ADD UNIQUE KEY uq_summary_key" in joined
    assert "FROM cost_data" in joined


def test_migration_resumes_after_crash_between_alter_and_index():
    """DDL auto-commits: a boot that died after ADD COLUMN must still finish."""
    cur = _MigCursor(columns={"summary_key"}, indexes=set())
    db._migrate_summary_key(cur, "aws_costs")
    joined = " | ".join(cur.ddl)
    assert "DROP INDEX" not in joined          # already gone
    assert "ADD COLUMN" not in joined          # already there
    assert "DELETE FROM cost_summary" in joined
    assert "ADD UNIQUE KEY uq_summary_key" in joined
    assert "FROM cost_data" in joined


def test_migration_noop_when_neither_shape_present():
    cur = _MigCursor(columns=set(), indexes=set())
    db._migrate_summary_key(cur, "aws_costs")
    assert cur.ddl == []


def test_migration_does_not_rebuild_when_already_complete():
    """Re-running must not wipe a healthy cost_summary."""
    cur = _MigCursor(columns={"summary_key"}, indexes={"uq_summary_key"})
    db._migrate_summary_key(cur, "aws_costs")
    assert "DELETE FROM cost_summary" not in " | ".join(cur.ddl)


# --------------------------------------------------------------------------
# Live tests against a real MySQL (opt-in)
# --------------------------------------------------------------------------

LIVE = os.getenv("AUDIT_MYSQL_HOST")

pytestmark_live = pytest.mark.skipif(
    not LIVE, reason="set AUDIT_MYSQL_HOST to run live MySQL tests"
)


def _live_connect():
    return db.mysql.connector.connect(
        host=os.environ["AUDIT_MYSQL_HOST"],
        port=int(os.getenv("AUDIT_MYSQL_PORT", "3306")),
        user=os.getenv("AUDIT_MYSQL_USER", "root"),
        password=os.getenv("AUDIT_MYSQL_PASS", ""),
    )


@pytestmark_live
def test_live_repeated_uploads_are_idempotent():
    """The end-to-end bug: re-uploading the same file inflated SUM(total_cost)."""
    conn = _live_connect()
    cur = conn.cursor()
    cur.execute("DROP DATABASE IF EXISTS db_audit_live")
    cur.execute("CREATE DATABASE db_audit_live")
    conn.close()

    monkey_env = {
        "DB_HOST": os.environ["AUDIT_MYSQL_HOST"],
        "DB_PORT": os.getenv("AUDIT_MYSQL_PORT", "3306"),
        "DB_USER": os.getenv("AUDIT_MYSQL_USER", "root"),
        "DB_PASS": os.getenv("AUDIT_MYSQL_PASS", ""),
        "DB_NAME": "db_audit_live",
    }
    saved = {k: os.environ.get(k) for k in monkey_env}
    os.environ.update(monkey_env)
    try:
        importlib.reload(db)
        db.initialize_tables()

        conn = db.get_connection()
        cur = conn.cursor()
        # A realistic global-service row: NULL region and NULL usage_type.
        cur.execute(
            "INSERT INTO cost_data (date, service, region, usage_type, cost) "
            "VALUES ('2026-01-01','AWS Key Management Service',NULL,NULL,10.0)"
        )
        conn.commit()
        for _ in range(3):
            cur.execute(db._REBUILD_SUMMARY)
            conn.commit()
        cur.execute("SELECT COUNT(*), SUM(total_cost) FROM cost_summary")
        rows, total = cur.fetchone()
        assert rows == 1, "summary row duplicated across uploads"
        assert float(total) == 10.0, "SUM(total_cost) inflated across uploads"
        conn.close()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        conn = _live_connect()
        cur = conn.cursor()
        cur.execute("DROP DATABASE IF EXISTS db_audit_live")
        conn.close()
        importlib.reload(db)


@pytestmark_live
def test_live_migration_repairs_inflated_table():
    """A database already corrupted by the old key must be repaired on boot."""
    conn = _live_connect()
    cur = conn.cursor()
    cur.execute("DROP DATABASE IF EXISTS db_audit_mig")
    cur.execute("CREATE DATABASE db_audit_mig")
    cur.execute("USE db_audit_mig")
    cur.execute(
        "CREATE TABLE cost_data (id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,"
        " date DATE NULL, service VARCHAR(128) NULL, region VARCHAR(64) NULL,"
        " usage_type VARCHAR(128) NULL, cost DECIMAL(18,4) NULL)"
    )
    cur.execute(
        "CREATE TABLE cost_summary (date DATE NULL, service VARCHAR(128) NULL,"
        " region VARCHAR(64) NULL, usage_type VARCHAR(128) NULL,"
        " total_cost DECIMAL(18,4) NULL,"
        " UNIQUE KEY uq_summary (date, service, region, usage_type))"
    )
    cur.execute(
        "INSERT INTO cost_data (date,service,region,usage_type,cost) "
        "VALUES ('2026-01-01','AWS Key Management Service',NULL,NULL,10.0)"
    )
    conn.commit()
    for _ in range(3):  # corrupt it exactly the way the old code did
        cur.execute(db._REBUILD_SUMMARY)
        conn.commit()
    cur.execute("SELECT COUNT(*) FROM cost_summary")
    assert cur.fetchone()[0] == 3, "precondition: old key duplicated rows"
    conn.close()

    env = {
        "DB_HOST": os.environ["AUDIT_MYSQL_HOST"],
        "DB_PORT": os.getenv("AUDIT_MYSQL_PORT", "3306"),
        "DB_USER": os.getenv("AUDIT_MYSQL_USER", "root"),
        "DB_PASS": os.getenv("AUDIT_MYSQL_PASS", ""),
        "DB_NAME": "db_audit_mig",
    }
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        importlib.reload(db)
        db.initialize_tables()
        conn = db.get_connection()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*), SUM(total_cost) FROM cost_summary")
        rows, total = cur.fetchone()
        assert rows == 1, "migration left duplicates"
        assert float(total) == 10.0, "migration left inflated totals"
        # And it stays idempotent afterwards.
        cur.execute(db._REBUILD_SUMMARY)
        conn.commit()
        cur.execute("SELECT COUNT(*), SUM(total_cost) FROM cost_summary")
        rows, total = cur.fetchone()
        assert rows == 1 and float(total) == 10.0
        conn.close()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        conn = _live_connect()
        cur = conn.cursor()
        cur.execute("DROP DATABASE IF EXISTS db_audit_mig")
        conn.close()
        importlib.reload(db)
