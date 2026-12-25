"""Database connection and schema bootstrap for AWS Cost Analyzer.

Reads MySQL connection settings from environment variables:
    DB_HOST (default: 127.0.0.1)
    DB_PORT (default: 3306)
    DB_USER (default: root)
    DB_PASS (default: empty)
    DB_NAME (default: aws_costs)

The `initialize_tables()` function is invoked on FastAPI startup and is
idempotent — safe to call on every boot.
"""

from __future__ import annotations

import os
import re
from typing import Optional  # noqa: F401  (kept for downstream imports)

import mysql.connector
from mysql.connector import errorcode

# MySQL identifiers may not contain backticks or exceed 64 characters.
# DB_NAME is interpolated into DDL below, so it is validated rather than
# escaped — a name like ``a`b`` would otherwise break out of the quoted
# identifier and let the rest of the string execute as SQL.
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_$]{1,64}$")


def _database_name() -> str:
    name = os.getenv("DB_NAME", "aws_costs")
    if not _IDENTIFIER_RE.match(name):
        raise ValueError(
            "DB_NAME must be a valid MySQL identifier (1-64 chars, "
            f"letters/digits/underscore/$ only); got {name!r}"
        )
    return name


def _port() -> int:
    raw = os.getenv("DB_PORT", "3306").strip()
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(f"DB_PORT must be an integer; got {raw!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"DB_PORT must be in 1-65535; got {raw!r}")
    return port


def _config() -> dict:
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": _port(),
        "user": os.getenv("DB_USER", "root"),
        "password": os.getenv("DB_PASS", ""),
        "database": _database_name(),
        "autocommit": False,
    }


def _ensure_database(cursor) -> None:
    """Create the target database if it does not exist."""
    db_name = _database_name()
    cursor.execute(
        f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
        "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
    )


def get_connection():
    """Return a new MySQL connection. Caller is responsible for close()."""
    cfg = _config().copy()
    database = cfg.pop("database")
    try:
        conn = mysql.connector.connect(**cfg, database=database)
    except mysql.connector.Error as err:
        # Database may not exist yet on first run — create it then retry.
        if err.errno == errorcode.ER_BAD_DB_ERROR:
            bootstrap = mysql.connector.connect(**cfg)
            try:
                cursor = bootstrap.cursor()
                try:
                    _ensure_database(cursor)
                finally:
                    cursor.close()
            finally:
                # Previously only the cursor was closed in a `finally`, so a
                # failing CREATE DATABASE leaked the bootstrap connection.
                bootstrap.close()
            conn = mysql.connector.connect(**cfg, database=database)
        else:
            raise
    return conn


# `cost_summary` is written by routes/upload.py with
#   INSERT ... SELECT ... GROUP BY date, service, region, usage_type
#   ON DUPLICATE KEY UPDATE total_cost = VALUES(total_cost)
# The original UNIQUE KEY (date, service, region, usage_type) does not
# deduplicate when any key column is NULL: MySQL treats every NULL as
# distinct inside a unique index, so ON DUPLICATE KEY never fires and each
# re-upload of the same file appends another row. AWS billing exports
# routinely carry NULL region/usage_type (global services such as KMS, IAM,
# Route 53), so re-uploading a report inflated every SUM(total_cost).
#
# summary_key is a stored generated column that folds NULL into a sentinel
# and length-prefixes each part, so NULL and '' stay distinct and no two
# different groups can collide on a separator. The unique index lives on it.
_SUMMARY_KEY_EXPR = (
    "CONCAT("
    "IF(date IS NULL,'N',DATE_FORMAT(date,'%Y-%m-%d')),'|',"
    "IF(service IS NULL,'N',CONCAT(CHAR_LENGTH(service),'#',service)),'|',"
    "IF(region IS NULL,'N',CONCAT(CHAR_LENGTH(region),'#',region)),'|',"
    "IF(usage_type IS NULL,'N',CONCAT(CHAR_LENGTH(usage_type),'#',usage_type)))"
)

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS cost_data (
        id           BIGINT       NOT NULL AUTO_INCREMENT,
        date         DATE         NULL,
        service      VARCHAR(128) NULL,
        region       VARCHAR(64)  NULL,
        usage_type   VARCHAR(128) NULL,
        cost         DECIMAL(18,4) NULL,
        PRIMARY KEY (id),
        KEY idx_cost_date (date),
        KEY idx_cost_service (service)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    f"""
    CREATE TABLE IF NOT EXISTS cost_summary (
        date         DATE          NULL,
        service      VARCHAR(128)  NULL,
        region       VARCHAR(64)   NULL,
        usage_type   VARCHAR(128)  NULL,
        total_cost   DECIMAL(18,4) NULL,
        summary_key  VARCHAR(512) AS ({_SUMMARY_KEY_EXPR}) STORED,
        UNIQUE KEY uq_summary_key (summary_key)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
)

# Re-aggregate from cost_data after the key changes. cost_summary is fully
# derived from cost_data, so rebuilding is lossless and repairs any rows the
# old key allowed to duplicate.
_REBUILD_SUMMARY = """
    INSERT INTO cost_summary (date, service, region, usage_type, total_cost)
    SELECT date, service, region, usage_type, SUM(cost)
    FROM cost_data
    GROUP BY date, service, region, usage_type
    ON DUPLICATE KEY UPDATE total_cost = VALUES(total_cost)
"""

_OLD_INDEX = "uq_summary"
_NEW_INDEX = "uq_summary_key"


def _index_exists(cursor, database: str, table: str, index: str) -> bool:
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME = %s",
        (database, table, index),
    )
    row = cursor.fetchone()
    return bool(row and row[0])


def _column_exists(cursor, database: str, table: str, column: str) -> bool:
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (database, table, column),
    )
    row = cursor.fetchone()
    return bool(row and row[0])


def _migrate_summary_key(cursor, database: str) -> None:
    """Swap the NULL-unsafe unique key for the generated-column key.

    Idempotent and crash-safe: MySQL DDL auto-commits, so each step is
    re-entrant and the function re-runs whatever is still missing. A boot that
    died halfway through leaves cost_summary without a unique key; the next
    boot finishes the job. No-op on a fresh or already-migrated database.
    """
    if not _column_exists(cursor, database, "cost_summary", "summary_key"):
        if not _index_exists(cursor, database, "cost_summary", _OLD_INDEX):
            # Neither shape present — cost_summary was created by _SCHEMA
            # above with the new key already, nothing to migrate.
            return
        cursor.execute(f"ALTER TABLE cost_summary DROP INDEX {_OLD_INDEX}")
        cursor.execute(
            "ALTER TABLE cost_summary ADD COLUMN summary_key VARCHAR(512) "
            f"AS ({_SUMMARY_KEY_EXPR}) STORED"
        )

    if not _index_exists(cursor, database, "cost_summary", _NEW_INDEX):
        # The generated column is populated for every existing row, and the
        # old key let duplicates through, so clear before adding the index.
        cursor.execute("DELETE FROM cost_summary")
        cursor.execute(
            f"ALTER TABLE cost_summary ADD UNIQUE KEY {_NEW_INDEX} (summary_key)"
        )
        cursor.execute(_REBUILD_SUMMARY)


def initialize_tables() -> None:
    """Create cost_data and cost_summary if they don't exist. Idempotent."""
    database = _database_name()
    conn = get_connection()
    try:
        cur = conn.cursor()
        try:
            for stmt in _SCHEMA:
                cur.execute(stmt)
            _migrate_summary_key(cur, database)
            conn.commit()
        finally:
            cur.close()
    finally:
        if conn.is_connected():
            conn.close()
