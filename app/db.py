"""SQLite connection helpers and schema for the land-class ledger."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from flask import current_app

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS townships (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS sheets (
    id          INTEGER PRIMARY KEY,
    township_id INTEGER NOT NULL REFERENCES townships(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    rows        INTEGER NOT NULL,
    cols        INTEGER NOT NULL,
    cells       INTEGER NOT NULL,
    miss_a      INTEGER NOT NULL DEFAULT 0,
    miss_b      INTEGER NOT NULL DEFAULT 0,
    miss_both   INTEGER NOT NULL DEFAULT 0,
    checksum_a  TEXT NOT NULL,
    checksum_b  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (township_id, name)
);

CREATE TABLE IF NOT EXISTS summary_pairs (
    sheet_id INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE,
    code_a   TEXT NOT NULL,
    code_b   TEXT NOT NULL,
    cells    INTEGER NOT NULL CHECK (cells > 0),
    PRIMARY KEY (sheet_id, code_a, code_b)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS mapping (
    period     TEXT NOT NULL CHECK (period IN ('A', 'B')),
    code       TEXT NOT NULL,
    land_class TEXT NOT NULL,
    PRIMARY KEY (period, code)
);

-- A committed summary may never contain a code without an effective mapping.
CREATE TRIGGER IF NOT EXISTS trg_summary_mapping_a
BEFORE INSERT ON summary_pairs
WHEN NOT EXISTS (SELECT 1 FROM mapping WHERE period = 'A' AND code = NEW.code_a)
BEGIN
    SELECT RAISE(ABORT, 'summary code_a has no mapping');
END;

CREATE TRIGGER IF NOT EXISTS trg_summary_mapping_b
BEFORE INSERT ON summary_pairs
WHEN NOT EXISTS (SELECT 1 FROM mapping WHERE period = 'B' AND code = NEW.code_b)
BEGIN
    SELECT RAISE(ABORT, 'summary code_b has no mapping');
END;
"""


def init_db(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES ('state_version', '0')"
        )
    finally:
        conn.close()


def connect() -> sqlite3.Connection:
    """Open a fresh connection owned by the calling thread/request."""
    path = current_app.config["LEDGER_DB"]
    conn = sqlite3.connect(path, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def write_tx():
    """Serialise writers. Everything inside runs in one atomic transaction.

    BEGIN IMMEDIATE makes a change validate and commit against the exact
    committed state that exists when it acquires the write lock.
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


@contextmanager
def read_tx():
    """A single WAL snapshot for every read made inside the block."""
    conn = connect()
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def get_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT value FROM meta WHERE key = 'state_version'"
    ).fetchone()
    return int(row["value"]) if row else 0


def bump_version(conn: sqlite3.Connection) -> int:
    version = get_version(conn) + 1
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'state_version'", (str(version),)
    )
    return version
