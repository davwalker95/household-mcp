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
CREATE TABLE IF NOT EXISTS baskets (
    id           TEXT PRIMARY KEY,
    created      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    status       TEXT NOT NULL DEFAULT 'staged',  -- staged | committing | committed | cancelled
    location_id  TEXT NOT NULL,
    fingerprint  TEXT NOT NULL DEFAULT '',
    est_total    REAL NOT NULL DEFAULT 0,
    basket_ack   INTEGER NOT NULL DEFAULT 0,
    result       TEXT
);
CREATE TABLE IF NOT EXISTS basket_lines (
    basket_id    TEXT NOT NULL,
    idx          INTEGER NOT NULL,
    data         TEXT NOT NULL,  -- JSON: request, product, units, estimates, flags, acks
    PRIMARY KEY (basket_id, idx)
);
CREATE TABLE IF NOT EXISTS spotify_tracks (
    song_key     TEXT PRIMARY KEY,       -- normalised "artist|title" from the song pool
    uri          TEXT,                   -- NULL: no playable match found
    match_name   TEXT,
    checked      TEXT NOT NULL           -- ISO date of the lookup; re-checked after 30 days
);
CREATE TABLE IF NOT EXISTS spotify_history (
    song_key     TEXT NOT NULL,
    uri          TEXT NOT NULL,
    picked_on    TEXT NOT NULL,          -- ISO date of the refresh that used it
    PRIMARY KEY (song_key, picked_on)
);
CREATE TABLE IF NOT EXISTS spotify_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    ok           INTEGER NOT NULL,
    summary      TEXT NOT NULL           -- JSON
);
CREATE TABLE IF NOT EXISTS skylight_orders (  -- filled carts and whether they were shown on Skylight
    basket_id    TEXT PRIMARY KEY,
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    status       TEXT NOT NULL CHECK (status IN ('listed', 'dismissed', 'received')),
    todo         TEXT NOT NULL DEFAULT '[]'  -- JSON: bought to-do items to check off once they arrive
);
CREATE TABLE IF NOT EXISTS planned_meals (  -- recipes the user picked, kept until they're on Skylight
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    title        TEXT NOT NULL,
    meal         TEXT NOT NULL,
    days         TEXT NOT NULL,  -- JSON list of YYYY-MM-DD
    description  TEXT,           -- ingredients and steps; NULL means only the name may be saved
    status       TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'listed'))
);
CREATE TABLE IF NOT EXISTS unit_weights (
    upc          TEXT PRIMARY KEY,
    lb_per_unit  REAL NOT NULL,
    samples      INTEGER NOT NULL DEFAULT 1
);
-- Recipes: id, title and image only (Spoonacular's terms allow storing nothing else).
CREATE TABLE IF NOT EXISTS recipe_lists (
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    week         TEXT NOT NULL,
    filters_key  TEXT NOT NULL,
    recipe_id    TEXT NOT NULL,
    title        TEXT NOT NULL,
    image        TEXT,
    position     INTEGER  -- NULL once a refresh replaced this list
);
CREATE TABLE IF NOT EXISTS recipe_choices (
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    recipe_id    TEXT,    -- NULL for recipes the user brought themselves
    title        TEXT NOT NULL,
    choice       TEXT NOT NULL CHECK (choice IN ('picked', 'cooked', 'skipped')),
    note         TEXT
);
CREATE TABLE IF NOT EXISTS recipe_cache (  -- TheMealDB only
    recipe_id    TEXT PRIMARY KEY,
    ts           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    data         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weekly_staples (
    item_name    TEXT PRIMARY KEY,
    item         TEXT NOT NULL,
    quantity     REAL NOT NULL DEFAULT 1,
    unit         TEXT,
    note         TEXT
);
"""

# Columns added after the first release: (table, column, ddl). Existing rows default to cleared=1 so the
# cart ledger starts empty instead of counting months of old adds.
MIGRATIONS = [
    ("add_history", "basket_id", "TEXT"),
    ("add_history", "est_line_total", "REAL"),
    ("add_history", "cleared", "INTEGER NOT NULL DEFAULT 1"),
    ("planned_meals", "recipe_id", "TEXT"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, col, ddl in MIGRATIONS:
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


@contextmanager
def connect(path: Path | None = None):
    conn = sqlite3.connect(path or config.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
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
