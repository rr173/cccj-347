"""SQLite storage for the partner service.

The partner persists its own copy of what the studio delivered:

* ``collaborations`` — announced collaborations (id + label, no personal data);
* ``participant_states`` — per-pseudonym sequence high-water mark and the
  currently effective state, which is what makes late, out-of-order or
  duplicated deliveries harmless;
* ``results`` — the currently readable result per pseudonym.  One row holds
  one person's whole result as a single JSON blob, so a reader can only ever
  see a complete result or no result, never half of one;
* ``deliveries`` — the inbox log: delivery *facts* (who/what/when/outcome).
  Score content is never stored here, only an HMAC fingerprint used to detect
  conflicting request-id reuse; when a withdrawal takes effect the readable
  result is deleted and every fingerprint for that pseudonym is scrubbed, so
  no score-derived material remains.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

SCHEMA_VERSION = 1

DEFAULT_INGEST_TOKEN = "partner-ingest-demo-token"
DEFAULT_READER_TOKEN = "partner-reader-demo-token"

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash  TEXT NOT NULL UNIQUE,
    role        TEXT NOT NULL CHECK (role IN ('ingest', 'reader')),
    label       TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collaborations (
    collaboration_id  TEXT PRIMARY KEY,
    label             TEXT NOT NULL,
    announced_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS participant_states (
    collaboration_id  TEXT NOT NULL REFERENCES collaborations(collaboration_id) ON DELETE CASCADE,
    pseudonym         TEXT NOT NULL,
    last_applied_seq  INTEGER NOT NULL DEFAULT 0,
    state             TEXT NOT NULL DEFAULT 'none' CHECK (state IN ('none', 'shared', 'erased')),
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (collaboration_id, pseudonym)
);

CREATE TABLE IF NOT EXISTS results (
    collaboration_id  TEXT NOT NULL REFERENCES collaborations(collaboration_id) ON DELETE CASCADE,
    pseudonym         TEXT NOT NULL,
    scores_json       TEXT NOT NULL,
    shared_seq        INTEGER NOT NULL,
    updated_at        TEXT NOT NULL,
    PRIMARY KEY (collaboration_id, pseudonym)
);

CREATE TABLE IF NOT EXISTS deliveries (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    collaboration_id  TEXT NOT NULL,
    pseudonym         TEXT NOT NULL,
    request_id        TEXT NOT NULL,
    seq               INTEGER NOT NULL,
    op                TEXT NOT NULL CHECK (op IN ('share', 'erase')),
    payload_hmac      TEXT,
    outcome           TEXT NOT NULL CHECK (outcome IN ('applied', 'stale')),
    received_at       TEXT NOT NULL,
    UNIQUE (collaboration_id, pseudonym, request_id)
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def configure_connection(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(
        db_path, timeout=30.0, isolation_level=None, check_same_thread=False
    )
    configure_connection(conn)
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    ts = now()
    seeds = [
        (hash_token(os.environ.get("PARTNER_INGEST_TOKEN", DEFAULT_INGEST_TOKEN)), "ingest", "studio-ingest"),
        (hash_token(os.environ.get("PARTNER_READER_TOKEN", DEFAULT_READER_TOKEN)), "reader", "partner-reader"),
    ]
    with write_tx(conn):
        for token_hash, role, label in seeds:
            conn.execute(
                "INSERT OR IGNORE INTO tokens(token_hash, role, label, created_at) "
                "VALUES (?, ?, ?, ?)",
                (token_hash, role, label, ts),
            )
        row = conn.execute("SELECT value FROM meta WHERE key='hmac_key'").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('hmac_key', ?)",
                (secrets.token_hex(32),),
            )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def payload_hmac(conn: sqlite3.Connection, canonical: str) -> str:
    """Fingerprint of a delivery payload, for request-id conflict detection.

    Keyed with a partner-local random key so the stored value cannot be used
    to brute-force the (small) score space from a database copy.
    """

    row = conn.execute("SELECT value FROM meta WHERE key='hmac_key'").fetchone()
    return hmac.new(row["value"].encode(), canonical.encode(), hashlib.sha256).hexdigest()
