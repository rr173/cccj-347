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

# Collaboration shipped as schema v2.  The provenance/recall extension
# (schema v3) is purely additive -- new tables plus one nullable column on
# ``cups`` -- so the recorded user_version stays 2: an older reader can still
# open the file and every pre-existing flow is untouched.  The absence of a
# value in ``cups.prepared_batch_id`` is itself the "no source evidence" mark
# for cups sealed before this extension.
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
    created_at  TEXT NOT NULL,
    -- Schema v3 (additive): the prepared batch actually used to fill this cup.
    -- NULL means "no source evidence" -- either sealed before provenance was
    -- recorded or sealed without a batch.  Such a cup is never classified as
    -- confirmed-affected or confirmed-unrelated; it is listed for manual review
    -- when a recall is opened.  Existing databases gain these columns through
    -- ``_migrate_additive`` below.
    prepared_batch_id TEXT,
    destroyed_at      TEXT,
    destroyed_by      TEXT,
    destroyed_recall_id TEXT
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

-- A host asked to swap a recalled, ready cup but no safe same-formula cup was
-- available.  Kept separate from ``replacement_waits`` so the position can be
-- resolved either by another swap request or by an ordinary allocation, and
-- so the waiting state survives a restart.
CREATE TABLE IF NOT EXISTS recall_swap_waits (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE CASCADE,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE CASCADE,
    position        INTEGER NOT NULL,
    recalled_cup_id INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    created_at      TEXT NOT NULL,
    resolved_at     TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_recall_swap_wait
    ON recall_swap_waits(round_id, participant_id, position)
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

-- ---------------------------------------------------------------------------
-- Provenance and recall (schema v3, additive only).
--
-- Inbound lots are raw material deliveries.  A prepared batch mixes inbound
-- lots and/or previously registered prepared batches and yields exactly one
-- formula.  Sealing a cup records the prepared batch actually used, so every
-- physical cup has a recipe lineage (or explicitly has none).
--
-- A recall is opened on one inbound lot.  Its scope -- the transitively
-- derived batches, every cup filled from them, and the actual hand-overs of
-- those cups -- is snapshotted when the recall becomes effective, in the same
-- write transaction that blocks further use.  Snapshot rows are never deleted
-- when the recall is lifted or a cup destroyed: they are the audit trail.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS inbound_lots (
    id              TEXT PRIMARY KEY,
    lot_code        TEXT NOT NULL UNIQUE,
    material_name   TEXT NOT NULL,
    supplier        TEXT,
    received_at     TEXT NOT NULL,
    note            TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prepared_batches (
    id              TEXT PRIMARY KEY,
    batch_code      TEXT NOT NULL UNIQUE,
    formula_id      INTEGER NOT NULL REFERENCES formulas(id) ON DELETE RESTRICT,
    note            TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batch_inputs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id        TEXT NOT NULL REFERENCES prepared_batches(id) ON DELETE RESTRICT,
    kind            TEXT NOT NULL CHECK (kind IN ('inbound', 'prepared')),
    inbound_lot_id  TEXT REFERENCES inbound_lots(id) ON DELETE RESTRICT,
    source_batch_id TEXT REFERENCES prepared_batches(id) ON DELETE RESTRICT,
    quantity        REAL,
    created_at      TEXT NOT NULL,
    CHECK (
        (kind = 'inbound' AND inbound_lot_id IS NOT NULL AND source_batch_id IS NULL)
        OR
        (kind = 'prepared' AND source_batch_id IS NOT NULL AND inbound_lot_id IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS batch_inputs_lot ON batch_inputs(inbound_lot_id);
CREATE INDEX IF NOT EXISTS batch_inputs_source ON batch_inputs(source_batch_id);

CREATE TABLE IF NOT EXISTS recalls (
    id              TEXT PRIMARY KEY,
    recall_no       TEXT NOT NULL UNIQUE,
    inbound_lot_id  TEXT NOT NULL REFERENCES inbound_lots(id) ON DELETE RESTRICT,
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'lifted')),
    reason          TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    snapshot_at     TEXT NOT NULL,
    lifted_by       TEXT,
    lifted_at       TEXT,
    lift_reason     TEXT
);

CREATE INDEX IF NOT EXISTS recalls_active_lot ON recalls(inbound_lot_id, status);

-- Transitively derived prepared batches, captured at recall effectiveness.
CREATE TABLE IF NOT EXISTS recall_batches (
    recall_id       TEXT NOT NULL REFERENCES recalls(id) ON DELETE CASCADE,
    batch_id        TEXT NOT NULL REFERENCES prepared_batches(id) ON DELETE RESTRICT,
    depth           INTEGER NOT NULL,
    PRIMARY KEY (recall_id, batch_id)
);

-- Every physical cup in scope at recall effectiveness.  ``classification`` is
-- 'affected' for a cup whose prepared batch descends from the recalled lot,
-- and 'unverified_no_source' for a cup sealed without source evidence (all
-- pre-upgrade cups).  The latter is never called affected or unrelated; it is
-- a manual-review item.
CREATE TABLE IF NOT EXISTS recall_cups (
    recall_id            TEXT NOT NULL REFERENCES recalls(id) ON DELETE CASCADE,
    cup_id               INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    classification       TEXT NOT NULL
                         CHECK (classification IN ('affected', 'unverified_no_source')),
    cup_serial           TEXT NOT NULL,
    prepared_batch_id    TEXT,
    cup_status_at_snapshot TEXT NOT NULL,
    destroyed_at_snapshot  TEXT,
    PRIMARY KEY (recall_id, cup_id)
);

CREATE INDEX IF NOT EXISTS recall_cups_cup ON recall_cups(cup_id);

-- Actual hand-overs of cups in scope, captured at recall effectiveness.
-- One row per serving, so the same person receiving two different cups is
-- two rows.  Returned cups and ended rounds stay in the history.
CREATE TABLE IF NOT EXISTS recall_contacts (
    id                   TEXT PRIMARY KEY,
    recall_id            TEXT NOT NULL REFERENCES recalls(id) ON DELETE CASCADE,
    cup_id               INTEGER NOT NULL REFERENCES cups(id) ON DELETE RESTRICT,
    serving_id           TEXT NOT NULL REFERENCES servings(id) ON DELETE RESTRICT,
    round_id             TEXT NOT NULL REFERENCES rounds(id) ON DELETE RESTRICT,
    participant_id       TEXT NOT NULL REFERENCES participants(id) ON DELETE RESTRICT,
    position             INTEGER NOT NULL,
    blind_code           TEXT,
    cup_serial           TEXT NOT NULL,
    handed_at            TEXT NOT NULL,
    returned_at_snapshot TEXT,
    classification       TEXT NOT NULL
                         CHECK (classification IN ('affected', 'unverified_no_source')),
    created_at           TEXT NOT NULL,
    UNIQUE (recall_id, serving_id)
);

CREATE INDEX IF NOT EXISTS recall_contacts_recall ON recall_contacts(recall_id, participant_id);

-- Physical destruction is a property of the cup, not of one recall: a cup hit
-- by several recalls is recovered and destroyed once.  ``recall_id`` only
-- records which recall's disposal action registered it.
CREATE TABLE IF NOT EXISTS cup_destroyals (
    cup_id          INTEGER PRIMARY KEY REFERENCES cups(id) ON DELETE RESTRICT,
    recall_id       TEXT NOT NULL REFERENCES recalls(id) ON DELETE RESTRICT,
    destroyed_at    TEXT NOT NULL,
    destroyed_by    TEXT NOT NULL,
    location        TEXT NOT NULL CHECK (location IN ('studio', 'returned')),
    note            TEXT
);

-- Immutability: a source that has been used by a batch or a cup can never be
-- rewritten afterwards.  There is no API to edit these rows; the triggers make
-- the rule hold even for a direct database writer.
CREATE TRIGGER IF NOT EXISTS batch_inputs_no_update
BEFORE UPDATE ON batch_inputs
BEGIN
    SELECT RAISE(ABORT, 'batch inputs are immutable');
END;

CREATE TRIGGER IF NOT EXISTS batch_inputs_no_delete
BEFORE DELETE ON batch_inputs
BEGIN
    SELECT RAISE(ABORT, 'batch inputs are immutable');
END;

CREATE TRIGGER IF NOT EXISTS prepared_batches_identity_immutable
BEFORE UPDATE OF batch_code, formula_id ON prepared_batches
BEGIN
    SELECT RAISE(ABORT, 'prepared batch identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS inbound_lot_used_immutable
BEFORE UPDATE OF lot_code, material_name, supplier, received_at ON inbound_lots
WHEN EXISTS (SELECT 1 FROM batch_inputs WHERE inbound_lot_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'inbound lot is already in use and cannot be rewritten');
END;

CREATE TRIGGER IF NOT EXISTS prepared_batch_used_no_update
BEFORE UPDATE OF batch_code, formula_id ON prepared_batches
WHEN EXISTS (SELECT 1 FROM batch_inputs WHERE source_batch_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'prepared batch is already in use and cannot be rewritten');
END;

CREATE TRIGGER IF NOT EXISTS inbound_lot_used_no_delete
BEFORE DELETE ON inbound_lots
WHEN EXISTS (SELECT 1 FROM batch_inputs WHERE inbound_lot_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'inbound lot is already in use');
END;

CREATE TRIGGER IF NOT EXISTS prepared_batch_used_no_delete
BEFORE DELETE ON prepared_batches
WHEN EXISTS (SELECT 1 FROM batch_inputs WHERE source_batch_id = OLD.id)
   OR EXISTS (SELECT 1 FROM cups WHERE prepared_batch_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'prepared batch is already in use');
END;

-- ---------------------------------------------------------------------------
-- Honorarium settlement (additive only; the recorded user_version stays 2).
--
-- The custodian registers one agreed honorarium per ended round for every
-- participant who actually received a cup (a ``servings`` row exists, even if
-- the cup was later returned or never scored).  Each payable is attributed at
-- registration time to an explicit, independently numbered *payee* -- nicknames
-- are never used to infer identity across rounds.  Fundings have a fixed
-- amount in integer cents and a set of rounds they are allowed to cover; a
-- payment batch allocates the eligible payables across eligible fundings by
-- max-flow, so a feasible cover is always found and one payable may be split
-- over several fundings.  Receipts move held money to spent (success) or
-- release it (explicit failure); a waiting instruction keeps holding its
-- money and payables until a receipt arrives.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS payees (
    id              TEXT PRIMARY KEY,
    payee_no        TEXT NOT NULL UNIQUE,
    display_name    TEXT NOT NULL,
    account         TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payable_registrations (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL UNIQUE REFERENCES rounds(id) ON DELETE RESTRICT,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    note            TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS payables (
    id              TEXT PRIMARY KEY,
    registration_id TEXT NOT NULL REFERENCES payable_registrations(id) ON DELETE RESTRICT,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE RESTRICT,
    participant_id  TEXT NOT NULL REFERENCES participants(id) ON DELETE RESTRICT,
    payee_id        TEXT NOT NULL REFERENCES payees(id) ON DELETE RESTRICT,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    -- 'pending'   not attached to any instruction;
    -- 'held'      attached to an instruction waiting for a receipt;
    -- 'settled'  a success receipt confirmed the payable.
    status          TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'held', 'settled')),
    created_at      TEXT NOT NULL,
    UNIQUE (round_id, participant_id)
);

CREATE TRIGGER IF NOT EXISTS payables_identity_immutable
BEFORE UPDATE OF registration_id, round_id, participant_id, payee_id, amount_cents ON payables
BEGIN
    SELECT RAISE(ABORT, 'payable attribution and amount are immutable');
END;

-- Only pending -> held -> settled / back to pending is ever legal; a settled
-- payable can never reopen.
CREATE TRIGGER IF NOT EXISTS payables_status_guard
BEFORE UPDATE OF status ON payables
WHEN NOT (
    (OLD.status = 'pending' AND NEW.status = 'held')
    OR (OLD.status = 'held' AND NEW.status IN ('settled', 'pending'))
    OR (OLD.status = NEW.status)
)
BEGIN
    SELECT RAISE(ABORT, 'invalid payable status transition');
END;

CREATE TRIGGER IF NOT EXISTS payables_no_delete
BEFORE DELETE ON payables
BEGIN
    SELECT RAISE(ABORT, 'payables are an immutable audit record');
END;

CREATE TABLE IF NOT EXISTS fundings (
    id              TEXT PRIMARY KEY,
    funding_no      TEXT NOT NULL UNIQUE,
    label           TEXT NOT NULL UNIQUE,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    note            TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS fundings_identity_immutable
BEFORE UPDATE OF funding_no, label, amount_cents ON fundings
BEGIN
    SELECT RAISE(ABORT, 'funding amount and identity are immutable');
END;

CREATE TRIGGER IF NOT EXISTS fundings_no_delete
BEFORE DELETE ON fundings
WHEN EXISTS (SELECT 1 FROM funding_occupations WHERE funding_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'funding with occupations cannot be deleted');
END;

-- Rounds a funding is allowed to pay for.
CREATE TABLE IF NOT EXISTS funding_rounds (
    funding_id      TEXT NOT NULL REFERENCES fundings(id) ON DELETE RESTRICT,
    round_id        TEXT NOT NULL REFERENCES rounds(id) ON DELETE RESTRICT,
    PRIMARY KEY (funding_id, round_id)
);

CREATE TABLE IF NOT EXISTS payment_batches (
    id              TEXT PRIMARY KEY,
    batch_no        TEXT NOT NULL UNIQUE,
    note            TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    -- The exact offline bank file, frozen at generation and returned byte for
    -- byte on every re-download.  Contains only instruction id, account, cents.
    bank_file       TEXT NOT NULL,
    file_sha256     TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS payment_batches_immutable
BEFORE UPDATE ON payment_batches
BEGIN
    SELECT RAISE(ABORT, 'payment batches are immutable once generated');
END;

CREATE TRIGGER IF NOT EXISTS payment_batches_no_delete
BEFORE DELETE ON payment_batches
BEGIN
    SELECT RAISE(ABORT, 'payment batches are an immutable audit record');
END;

CREATE TABLE IF NOT EXISTS payment_instructions (
    id              TEXT PRIMARY KEY,
    instruction_no  TEXT NOT NULL UNIQUE,
    batch_id        TEXT NOT NULL REFERENCES payment_batches(id) ON DELETE RESTRICT,
    payee_id        TEXT NOT NULL REFERENCES payees(id) ON DELETE RESTRICT,
    -- Snapshot of the payee's account at generation.  Later account updates
    -- never rewrite this instruction.
    account         TEXT NOT NULL,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    -- 'waiting'  generated, no terminal receipt yet;
    -- 'succeeded' a success receipt with a unique bank serial confirmed it;
    -- 'failed'   an explicit failure receipt released all occupations.
    status          TEXT NOT NULL DEFAULT 'waiting'
                    CHECK (status IN ('waiting', 'succeeded', 'failed')),
    created_at      TEXT NOT NULL,
    UNIQUE (batch_id, payee_id)
);

CREATE TRIGGER IF NOT EXISTS payment_instructions_identity_immutable
BEFORE UPDATE OF instruction_no, batch_id, payee_id, account, amount_cents
ON payment_instructions
BEGIN
    SELECT RAISE(ABORT, 'instruction identity, account and amount are immutable');
END;

-- A waiting instruction can settle once, either way; a terminal instruction
-- can never move (that is what makes a resend side-effect free and stops a
-- failed old instruction from settling a new batch's money).
CREATE TRIGGER IF NOT EXISTS payment_instructions_status_guard
BEFORE UPDATE OF status ON payment_instructions
WHEN NOT (
    (OLD.status = 'waiting' AND NEW.status IN ('succeeded', 'failed'))
    OR (OLD.status = NEW.status)
)
BEGIN
    SELECT RAISE(ABORT, 'invalid instruction status transition');
END;

CREATE TRIGGER IF NOT EXISTS payment_instructions_no_delete
BEFORE DELETE ON payment_instructions
BEGIN
    SELECT RAISE(ABORT, 'payment instructions are an immutable audit record');
END;

-- Which payables an instruction occupies.  A payable has at most one *open*
-- linkage (partial unique index); settled and released linkages are all
-- retained as history.  ``state`` follows the instruction's lifecycle:
-- 'held' while waiting for a receipt, 'settled' on success, 'released' on an
-- explicit failure that makes the payable eligible for a new batch.
CREATE TABLE IF NOT EXISTS instruction_payables (
    instruction_id  TEXT NOT NULL REFERENCES payment_instructions(id) ON DELETE RESTRICT,
    payable_id      TEXT NOT NULL REFERENCES payables(id) ON DELETE RESTRICT,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    state           TEXT NOT NULL DEFAULT 'held'
                    CHECK (state IN ('held', 'settled', 'released')),
    created_at      TEXT NOT NULL,
    PRIMARY KEY (instruction_id, payable_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_open_linkage_per_payable
    ON instruction_payables(payable_id) WHERE state = 'held';

CREATE TRIGGER IF NOT EXISTS instruction_payables_identity_immutable
BEFORE UPDATE OF instruction_id, payable_id, amount_cents ON instruction_payables
BEGIN
    SELECT RAISE(ABORT, 'instruction/payable linkage identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS instruction_payables_link_guard
BEFORE UPDATE OF state ON instruction_payables
WHEN NOT (
    (OLD.state = 'held' AND NEW.state IN ('settled', 'released'))
    OR (OLD.state = NEW.state)
)
BEGIN
    SELECT RAISE(ABORT, 'invalid instruction/payable linkage transition');
END;

CREATE TRIGGER IF NOT EXISTS instruction_payables_no_delete
BEFORE DELETE ON instruction_payables
BEGIN
    SELECT RAISE(ABORT, 'instruction/payable linkage is an immutable audit record');
END;

-- Per-payable share of each funding inside one instruction.  These rows are
-- the audit answer to "which funding actually paid for this payable and how
-- much"; their sum over fundings equals the payable amount, and their sum
-- over a funding equals that funding's occupation of the instruction.
CREATE TABLE IF NOT EXISTS payable_funding_breakdowns (
    id              TEXT PRIMARY KEY,
    instruction_id  TEXT NOT NULL REFERENCES payment_instructions(id) ON DELETE RESTRICT,
    payable_id      TEXT NOT NULL REFERENCES payables(id) ON DELETE RESTRICT,
    funding_id      TEXT NOT NULL REFERENCES fundings(id) ON DELETE RESTRICT,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at      TEXT NOT NULL,
    UNIQUE (instruction_id, payable_id, funding_id)
);

CREATE TRIGGER IF NOT EXISTS payable_funding_breakdowns_immutable
BEFORE UPDATE ON payable_funding_breakdowns
BEGIN
    SELECT RAISE(ABORT, 'payable/funding breakdown is immutable');
END;

CREATE TRIGGER IF NOT EXISTS payable_funding_breakdowns_no_delete
BEFORE DELETE ON payable_funding_breakdowns
BEGIN
    SELECT RAISE(ABORT, 'payable/funding breakdown is an immutable audit record');
END;

-- How each instruction draws on each funding.  'held' occupations reserve the
-- money while the instruction waits for a receipt; 'spent' is the confirmed
-- outcome; 'released' hands the capacity back after an explicit failure.
CREATE TABLE IF NOT EXISTS funding_occupations (
    id              TEXT PRIMARY KEY,
    funding_id      TEXT NOT NULL REFERENCES fundings(id) ON DELETE RESTRICT,
    instruction_id  TEXT NOT NULL REFERENCES payment_instructions(id) ON DELETE RESTRICT,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    state           TEXT NOT NULL DEFAULT 'held'
                    CHECK (state IN ('held', 'spent', 'released')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE (funding_id, instruction_id)
);

CREATE TRIGGER IF NOT EXISTS funding_occupations_identity_immutable
BEFORE UPDATE OF funding_id, instruction_id ON funding_occupations
BEGIN
    SELECT RAISE(ABORT, 'occupation identity is immutable');
END;

CREATE TRIGGER IF NOT EXISTS funding_occupations_state_guard
BEFORE UPDATE OF state ON funding_occupations
WHEN NOT (
    (OLD.state = 'held' AND NEW.state IN ('spent', 'released'))
    OR (OLD.state = NEW.state)
)
BEGIN
    SELECT RAISE(ABORT, 'invalid funding occupation transition');
END;

-- Defence in depth, even for a direct database writer: held + spent money can
-- never exceed the funding's fixed amount.  Released money is free again.
CREATE TRIGGER IF NOT EXISTS funding_occupations_capacity_check
BEFORE INSERT ON funding_occupations
WHEN (
    SELECT COALESCE(SUM(amount_cents), 0) FROM funding_occupations
    WHERE funding_id = NEW.funding_id AND state IN ('held', 'spent')
) + NEW.amount_cents > (
    SELECT amount_cents FROM fundings WHERE id = NEW.funding_id
)
BEGIN
    SELECT RAISE(ABORT, 'funding capacity exceeded');
END;

CREATE TABLE IF NOT EXISTS receipt_imports (
    id              TEXT PRIMARY KEY,
    import_no       TEXT NOT NULL UNIQUE,
    accepted        INTEGER NOT NULL CHECK (accepted IN (0, 1)),
    content_sha256  TEXT NOT NULL,
    receipt_count   INTEGER NOT NULL,
    reject_reason   TEXT,
    created_by      TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS receipt_imports_immutable
BEFORE UPDATE ON receipt_imports
BEGIN
    SELECT RAISE(ABORT, 'receipt imports are an immutable audit record');
END;

CREATE TABLE IF NOT EXISTS receipts (
    id              TEXT PRIMARY KEY,
    import_id       TEXT NOT NULL REFERENCES receipt_imports(id) ON DELETE RESTRICT,
    batch_id        TEXT NOT NULL REFERENCES payment_batches(id) ON DELETE RESTRICT,
    instruction_id  TEXT NOT NULL REFERENCES payment_instructions(id) ON DELETE RESTRICT,
    amount_cents    INTEGER NOT NULL CHECK (amount_cents > 0),
    result          TEXT NOT NULL CHECK (result IN ('success', 'failure')),
    -- Required and globally unique for success receipts; NULL for failures.
    bank_serial     TEXT,
    recorded_at     TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS success_bank_serial_unique
    ON receipts(bank_serial) WHERE bank_serial IS NOT NULL;

-- One terminal receipt per instruction, ever.  A resend is matched against the
-- existing row; a contradictory result is rejected.
CREATE UNIQUE INDEX IF NOT EXISTS one_receipt_per_instruction
    ON receipts(instruction_id);

CREATE TRIGGER IF NOT EXISTS receipts_immutable
BEFORE UPDATE ON receipts
BEGIN
    SELECT RAISE(ABORT, 'receipts are an immutable audit record');
END;

CREATE TRIGGER IF NOT EXISTS receipts_no_delete
BEFORE DELETE ON receipts
BEGIN
    SELECT RAISE(ABORT, 'receipts are an immutable audit record');
END;
"""

# DDL that references the ``prepared_batch_id`` column must run *after* the
# ALTER TABLE statements on a pre-v3 database file, because ``CREATE TRIGGER``
# resolves its column list immediately.
SCHEMA_AFTER_MIGRATION = """
CREATE TRIGGER IF NOT EXISTS cup_source_immutable
BEFORE UPDATE OF prepared_batch_id ON cups
BEGIN
    SELECT RAISE(ABORT, 'cup source evidence is immutable');
END;

CREATE TRIGGER IF NOT EXISTS recall_scope_no_delete
BEFORE DELETE ON recall_cups
WHEN EXISTS (SELECT 1 FROM recalls WHERE id = OLD.recall_id)
BEGIN
    SELECT RAISE(ABORT, 'recall scope is an immutable audit snapshot');
END;

CREATE TRIGGER IF NOT EXISTS recall_contacts_no_delete
BEFORE DELETE ON recall_contacts
WHEN EXISTS (SELECT 1 FROM recalls WHERE id = OLD.recall_id)
BEGIN
    SELECT RAISE(ABORT, 'recall contacts are an immutable audit snapshot');
END;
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


def _migrate_additive(conn: sqlite3.Connection) -> None:
    """Add columns that ``CREATE TABLE IF NOT EXISTS`` cannot add to an
    existing table.  All additions are nullable, so old rows keep working and
    a cup from before the upgrade simply has no source evidence."""

    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='cups'"
    ).fetchone()
    if table is None:
        return
    existing = {
        row["name"] for row in conn.execute("PRAGMA table_info(cups)").fetchall()
    }
    additions = {
        "prepared_batch_id": "TEXT",
        "destroyed_at": "TEXT",
        "destroyed_by": "TEXT",
        "destroyed_recall_id": "TEXT",
    }
    for column, kind in additions.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE cups ADD COLUMN {column} {kind}")


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate_additive(conn)
    conn.executescript(SCHEMA_AFTER_MIGRATION)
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
