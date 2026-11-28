"""SQLite storage for the double-blind tasting service.

All physical ownership decisions (which cup is where, who holds it) are made
inside ``BEGIN IMMEDIATE`` write transactions so that concurrent deliveries,
replacements and replans cannot double-book a cup or move a score onto another
physical serving.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator

SCHEMA_VERSION = 2


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id() -> str:
    return uuid.uuid4().hex


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def blind_code() -> str:
    return "B-" + secrets.token_hex(4).upper()


def cup_serial() -> str:
    return "C-" + secrets.token_hex(5).upper()


DEFAULT_CUSTODIAN_TOKEN = "custodian-demo-token"
DEFAULT_HOST_TOKEN = "host-demo-token"
DEFAULT_PARTICIPANT_TOKENS = {
    f"P{i:02d}": f"participant-demo-{i:02d}" for i in range(1, 101)
}

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash  TEXT NOT NULL UNIQUE,
    role        TEXT NOT NULL CHECK (role IN ('custodian', 'host', 'participant')),
    label       TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS formulas (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    description TEXT,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    serial      TEXT NOT NULL UNIQUE,
    formula_id  INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    sealed      INTEGER NOT NULL DEFAULT 1 CHECK (sealed = 1),
    sealed_at   TEXT NOT NULL,
    note        TEXT,
    status      TEXT NOT NULL DEFAULT 'sealed'
                CHECK (status IN ('sealed', 'allocated', 'delivered', 'returned', 'broken', 'void')),
    created_at  TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS cups_content_immutable
BEFORE UPDATE OF formula_id, serial ON cups
WHEN OLD.sealed = 1
BEGIN
    SELECT RAISE(ABORT, 'sealed cup content is immutable');
END;

CREATE TABLE IF NOT EXISTS rounds (
    id                      TEXT PRIMARY KEY,
    name                    TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'setup'
                            CHECK (status IN ('setup', 'planned', 'running', 'ended')),
    plan_version            INTEGER NOT NULL DEFAULT 0,
    created_at              TEXT NOT NULL,
    ended_at                TEXT,
    summary_authorized_at   TEXT,
    summary_authorized_by   TEXT
);

CREATE TABLE IF NOT EXISTS participants (
    id                  TEXT PRIMARY KEY,
    round_id            TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    display_name        TEXT NOT NULL,
    token_id            INTEGER NOT NULL UNIQUE REFERENCES tokens(id),
    delivered_prefix    INTEGER NOT NULL DEFAULT 0,
    record_closed_at    TEXT,
    unblinded_at        TEXT,
    created_at          TEXT NOT NULL,
    UNIQUE (round_id, display_name)
);

CREATE TABLE IF NOT EXISTS participant_formulas (
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    formula_id      INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    PRIMARY KEY (round_id, participant_id, formula_id)
);

CREATE TABLE IF NOT EXISTS forbidden_pairs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL DEFAULT '',
    formula_a       INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    formula_b       INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    UNIQUE (round_id, participant_id, formula_a, formula_b),
    CHECK (formula_a < formula_b)
);

CREATE TABLE IF NOT EXISTS plans (
    id          TEXT PRIMARY KEY,
    round_id    TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at  TEXT NOT NULL,
    UNIQUE (round_id, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_plan
    ON plans(round_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS plan_positions (
    id              TEXT PRIMARY KEY,
    plan_id         TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    formula_id      INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    blind_code      TEXT NOT NULL,
    UNIQUE (plan_id, participant_id, position),
    UNIQUE (plan_id, blind_code)
);

CREATE TABLE IF NOT EXISTS allocations (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    cup_id          INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    plan_version    INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'allocated'
                    CHECK (status IN ('allocated', 'delivered', 'void')),
    created_at      TEXT NOT NULL,
    voided_at       TEXT,
    void_reason     TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_allocation_per_position
    ON allocations(round_id, participant_id, position)
    WHERE status IN ('allocated', 'delivered');

CREATE UNIQUE INDEX IF NOT EXISTS one_active_allocation_per_cup
    ON allocations(cup_id)
    WHERE status IN ('allocated', 'delivered');

CREATE TABLE IF NOT EXISTS servings (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    cup_id          INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    allocation_id   TEXT NOT NULL REFERENCES allocations(id) ON DELETE RESTRICT,
    formula_id      INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    started_at      TEXT NOT NULL,
    returned_at     TEXT,
    active          INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_serving_per_cup
    ON servings(cup_id) WHERE active = 1;

CREATE UNIQUE INDEX IF NOT EXISTS one_active_serving_per_position
    ON servings(round_id, participant_id, position) WHERE active = 1;

CREATE TABLE IF NOT EXISTS reveals (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    formula_id      INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    revealed_at     TEXT NOT NULL,
    recorded_by     TEXT NOT NULL,
    UNIQUE (round_id, participant_id, position)
);

CREATE TABLE IF NOT EXISTS score_revisions (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    serving_id      TEXT REFERENCES servings(id) ON DELETE RESTRICT,
    cup_id          INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    formula_id      INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    value           REAL NOT NULL,
    note            TEXT,
    is_blind        INTEGER NOT NULL CHECK (is_blind IN (0, 1)),
    submitted_at    TEXT NOT NULL,
    superseded_at   TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_score_per_position
    ON score_revisions(round_id, participant_id, position)
    WHERE superseded_at IS NULL;

CREATE TABLE IF NOT EXISTS app_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id    TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    detail      TEXT,
    actor       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS replacement_waits (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    created_at      TEXT NOT NULL,
    resolved_at     TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_replacement_wait
    ON replacement_waits(round_id, participant_id, position)
    WHERE resolved_at IS NULL;

-- ---------------------------------------------------------------------------
-- External-research collaborations (schema v2, additive only).
--
-- A collaboration binds one ended, summary-authorised round to one partner
-- organisation.  Participants consent or withdraw individually; every
-- accepted intent is persisted in consent_ops and queued in delivery_outbox
-- before any network attempt, so an offline partner never loses an
-- acceptance.  Pseudonyms are random per collaboration: stable inside it,
-- unlinkable across collaborations.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS partners (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    base_url        TEXT NOT NULL,
    -- Outbound credential the studio presents to this partner's inbox.  It is
    -- a client secret of the studio, not a hash: the studio must send it.
    delivery_token  TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collaborations (
    id          TEXT PRIMARY KEY,
    round_id    TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    partner_id  TEXT NOT NULL REFERENCES partners(id) ON DELETE RESTRICT,
    label       TEXT NOT NULL,
    created_by  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (round_id, partner_id)
);

CREATE TABLE IF NOT EXISTS collaboration_participants (
    collaboration_id  TEXT NOT NULL REFERENCES collaborations(id) ON DELETE CASCADE,
    participant_id    TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    pseudonym         TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (collaboration_id, participant_id),
    UNIQUE (collaboration_id, pseudonym)
);

CREATE TABLE IF NOT EXISTS consent_ops (
    id                TEXT PRIMARY KEY,
    collaboration_id  TEXT NOT NULL REFERENCES collaborations(id) ON DELETE CASCADE,
    participant_id    TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    seq               INTEGER NOT NULL,
    request_id        TEXT NOT NULL,
    op                TEXT NOT NULL CHECK (op IN ('consent', 'withdraw')),
    -- Snapshot of exactly what was (or will be) sent for a consent: the
    -- final blind scores as (formula number, value) pairs.  NULL for
    -- withdrawals.  The studio owns the trial data; keeping the snapshot
    -- here documents what left the building.
    scores_json       TEXT,
    accepted_at       TEXT NOT NULL,
    delivered_at      TEXT,
    delivery_outcome  TEXT,
    UNIQUE (collaboration_id, participant_id, request_id),
    UNIQUE (collaboration_id, participant_id, seq)
);

CREATE TABLE IF NOT EXISTS delivery_outbox (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    collaboration_id  TEXT NOT NULL REFERENCES collaborations(id) ON DELETE CASCADE,
    kind              TEXT NOT NULL CHECK (kind IN ('announce', 'op')),
    ref_id            TEXT,
    message_json      TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    delivered_at      TEXT,
    delivery_outcome  TEXT,
    attempts          INTEGER NOT NULL DEFAULT 0,
    last_error        TEXT,
    poisoned          INTEGER NOT NULL DEFAULT 0 CHECK (poisoned IN (0, 1))
);

CREATE INDEX IF NOT EXISTS outbox_pending
    ON delivery_outbox(collaboration_id, id)
    WHERE delivered_at IS NULL AND poisoned = 0;
"""


def configure_connection(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")


def connect(db_path: str) -> sqlite3.Connection:
    # check_same_thread=False: FastAPI may resolve dependencies and run the
    # endpoint on different pool threads.  Each request owns its connection
    # and uses it strictly sequentially, so no two threads touch it at once.
    conn = sqlite3.connect(
        db_path, timeout=30.0, isolation_level=None, check_same_thread=False
    )
    configure_connection(conn)
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialise a read-modify-write unit across processes/threads."""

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
    custodian = os.environ.get("CUSTODIAN_TOKEN", DEFAULT_CUSTODIAN_TOKEN)
    host = os.environ.get("HOST_TOKEN", DEFAULT_HOST_TOKEN)
    pool = dict(DEFAULT_PARTICIPANT_TOKENS)
    raw_pool = os.environ.get("PARTICIPANT_TOKENS")
    if raw_pool:
        import json

        pool = {str(k): str(v) for k, v in json.loads(raw_pool).items()}
    seeds = [
        (hash_token(custodian), "custodian", "custodian"),
        (hash_token(host), "host", "host"),
    ]
    seeds.extend((hash_token(token), "participant", label) for label, token in pool.items())
    with write_tx(conn):
        for token_hash, role, label in seeds:
            conn.execute(
                "INSERT OR IGNORE INTO tokens(token_hash, role, label, created_at) "
                "VALUES (?, ?, ?, ?)",
                (token_hash, role, label, ts),
            )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
