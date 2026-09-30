"""Shared SQLite helper."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS preferences (
    item_name    TEXT PRIMARY KEY,
    product_id   TEXT NOT NULL,
    upc          TEXT NOT NULL,
    product_name TEXT NOT NULL,
    size         TEXT,
    times_used   INTEGER NOT NULL DEFAULT 0,
    last_used    TEXT,
    source       TEXT NOT NULL CHECK (source IN ('explicit', 'learned'))
);
CREATE TABLE IF NOT EXISTS add_history (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    item_text    TEXT NOT NULL,
    item_name    TEXT NOT NULL,
    upc          TEXT NOT NULL,
    product_name TEXT,
    quantity     INTEGER NOT NULL,
    price        REAL
);
CREATE INDEX IF NOT EXISTS idx_history_name_upc ON add_history (item_name, upc);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@contextmanager
def connect(path: Path | None = None):
    conn = sqlite3.connect(path or config.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def get_setting(key: str, path: Path | None = None) -> str | None:
    with connect(path) as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key: str, value: str, path: Path | None = None) -> None:
    with connect(path) as c:
        c.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
