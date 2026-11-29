"""Domain service: rounds, plans, cups, delivery, scoring, reveal, summary.

Visibility rules enforced here (not merely in the HTTP layer):

* Only the custodian may see a formula name or the cup/formula mapping.
* Host and participants only ever receive blind codes; error messages raised
  for them are built from blind codes and positions.
* A score is bound to a (participant, position, serving) triple, and the
  serving carries the physical cup and its formula at the time the cup was
  handed over.  Returning, replacing or replanning never rewrites an existing
  score row.
* Reveal is sticky: once a participant has learned a position's formula, all
  scores from that moment on -- including for a later re-delivery -- are
  non-blind.  Only scores whose serving was active before the reveal was
  recorded stay blind.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from itertools import combinations
from typing import Any, Iterable, Sequence

from .db import blind_code, cup_serial, new_id, now, write_tx
from .errors import ApiError
from . import recall as recall_service
from .planner import (
    MAX_FORMULAS_PER_ROUND,
    MAX_PARTICIPANTS,
    solve_plan,
    validate_plan,
)

log = logging.getLogger("tasting")

PLAN_TIME_LIMIT_SECONDS = 25.0


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _row(row: sqlite3.Row | None, what: str = "resource") -> sqlite3.Row:
    if row is None:
        raise ApiError(404, "not_found", f"{what.capitalize()} not found.")
    return row


def _round(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    return _row(
        conn.execute("SELECT * FROM rounds WHERE id = ?", (round_id,)).fetchone(), "round"
    )


def _round_for_participant(
    conn: sqlite3.Connection, round_id: str, participant_id: str
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM participants WHERE id = ? AND round_id = ?",
        (participant_id, round_id),
    ).fetchone()
    return _row(row, "participant")


def _require_round_status(row: sqlite3.Row, *allowed: str) -> None:
    if row["status"] not in allowed:
        raise ApiError(
            409,
            "invalid_state",
            f"Round is in state '{row['status']}'; expected one of {sorted(allowed)}.",
        )


def _participant_id_for_token(
    conn: sqlite3.Connection, token_id: int, round_id: str
) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM participants WHERE token_id = ? AND round_id = ?",
        (token_id, round_id),
    ).fetchone()
    if row is None:
        # A participant token is attached to one round only.  Do not reveal
        # whether the round exists to a token that is not in it.
        raise ApiError(404, "not_found", "Round not found for this participant.")
    return row


def _custodian_formula_ids(
    conn: sqlite3.Connection, formula_ids: Iterable[int], context: str
) -> dict[int, str]:
    ids = sorted(set(int(f) for f in formula_ids))
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id, name FROM formulas WHERE id IN ({marks})", ids
    ).fetchall()
    found = {r["id"]: r["name"] for r in rows}
    missing = [f for f in ids if f not in found]
    if missing:
        # Custodian-facing: identifiers are acceptable here.
        raise ApiError(
            404,
            "formula_not_found",
            f"Unknown formula ids: {missing}",
            {"formula_ids": missing},
        )
    return found


def _assert_no_formula_leak(payload: Any, names: Sequence[str]) -> None:
    """Defence in depth: refuse to emit a host/participant view that carries
    custodian-only content.

    Two precise checks, deliberately avoiding substring matching against random
    cup serials and blind codes:

    * no object key may mention ``formula`` (host views simply have no such
      fields);
    * no string value may equal a formula name exactly.
    """

    if not names:
        return
    forbidden_exact = set(names)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if "formula" in str(key).lower():
                    raise ApiError(
                        500,
                        "internal_error",
                        "Internal error while preparing response.",
                    )
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            if node in forbidden_exact:
                raise ApiError(
                    500,
                    "internal_error",
                    "Internal error while preparing response.",
                )

    walk(payload)


def _participant_public(participant: sqlite3.Row) -> dict:
    return {
        "participant_id": participant["id"],
        "display_name": participant["display_name"],
        "delivered_prefix": participant["delivered_prefix"],
        "record_closed": bool(participant["record_closed_at"]),
        "unblinded": bool(participant["unblinded_at"]),
    }


def _position_public(conn: sqlite3.Connection, position: sqlite3.Row) -> dict:
    delivered = conn.execute(
        "SELECT 1 FROM servings WHERE round_id=? AND participant_id=? AND position=? "
        "AND active=1",
        (position["round_id"], position["participant_id"], position["position"]),
    ).fetchone()
    score = conn.execute(
        "SELECT 1 FROM score_revisions WHERE round_id=? AND participant_id=? AND position=? "
        "AND superseded_at IS NULL",
        (position["round_id"], position["participant_id"], position["position"]),
    ).fetchone()
    waiting = conn.execute(
        "SELECT 1 FROM replacement_waits WHERE round_id=? AND participant_id=? AND position=? "
        "AND resolved_at IS NULL",
        (position["round_id"], position["participant_id"], position["position"]),
    ).fetchone()
    recall_waiting = conn.execute(
        "SELECT 1 FROM recall_swap_waits WHERE round_id=? AND participant_id=? AND position=? "
        "AND resolved_at IS NULL",
        (position["round_id"], position["participant_id"], position["position"]),
    ).fetchone()
    return {
        "position": position["position"],
        "blind_code": position["blind_code"],
        "delivered": bool(delivered),
        "score_submitted": bool(score),
        # True only when a broken cup could not be replaced and the position is
        # deliberately paused; a ready-but-undelivered cup is "cup_ready" in
        # the host view instead.
        "awaiting_replacement_cup": (bool(waiting) or bool(recall_waiting)) and not delivered,
    }


def _round_formula_names(conn: sqlite3.Connection, round_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT f.name FROM participant_formulas pf "
        "JOIN formulas f ON f.id = pf.formula_id WHERE pf.round_id = ?",
        (round_id,),
    ).fetchall()
    return [r["name"] for r in rows]


# ---------------------------------------------------------------------------
# Custodian: formulas and physical cups
# ---------------------------------------------------------------------------


def create_formula(conn: sqlite3.Connection, name: str, description: str | None) -> dict:
    name = name.strip()
    if not name:
        raise ApiError(422, "validation_error", "Formula name must not be empty.")
    with write_tx(conn):
        try:
            cur = conn.execute(
                "INSERT INTO formulas(name, description, created_at) VALUES (?, ?, ?)",
                (name, description, now()),
            )
        except sqlite3.IntegrityError:
            raise ApiError(409, "formula_exists", "A formula with that name already exists.")
        fid = cur.lastrowid
    return {"formula_id": fid, "name": name, "description": description}


def register_cup(
    conn: sqlite3.Connection,
    formula_id: int,
    note: str | None,
    prepared_batch_id: str | None = None,
) -> dict:
    """Seal one physical cup with one formula.  Content cannot be changed.

    If a prepared batch is named, the cup is permanently bound to it and the
    batch's formula must be the cup's formula.  A cup sealed without a batch
    has no source evidence and is treated as a manual-review item if a recall
    is ever opened.
    """

    with write_tx(conn):
        _custodian_formula_ids(conn, [formula_id], "cup")
        if prepared_batch_id is not None:
            recall_service.sealable_batch(conn, prepared_batch_id, formula_id)
        ts = now()
        serial = cup_serial()
        for _ in range(64):
            if not conn.execute("SELECT 1 FROM cups WHERE serial = ?", (serial,)).fetchone():
                break
            serial = cup_serial()
        else:
            raise ApiError(500, "internal_error", "Could not allocate a unique cup serial.")
        cur = conn.execute(
            "INSERT INTO cups(serial, formula_id, sealed, sealed_at, status, note, created_at, "
            "prepared_batch_id) VALUES (?, ?, 1, ?, 'sealed', ?, ?, ?)",
            (serial, formula_id, ts, note, ts, prepared_batch_id),
        )
        cup_id = cur.lastrowid
    return {
        "cup_id": cup_id,
        "cup_serial": serial,
        "formula_id": formula_id,
        "status": "sealed",
        "prepared_batch_id": prepared_batch_id,
    }


def list_cups(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT c.*, f.name AS formula_name FROM cups c "
        "JOIN formulas f ON f.id = c.formula_id ORDER BY c.id"
    ).fetchall()
    out = []
    for r in rows:
        holder = conn.execute(
            "SELECT pa.display_name, a.status, a.round_id, a.position "
            "FROM allocations a JOIN participants pa ON pa.id = a.participant_id "
            "WHERE a.cup_id = ? AND a.status IN ('allocated','delivered')",
            (r["id"],),
        ).fetchone()
        batch = None
        if r["prepared_batch_id"]:
            batch = conn.execute(
                "SELECT batch_code FROM prepared_batches WHERE id=?",
                (r["prepared_batch_id"],),
            ).fetchone()
        blocking = recall_service.cup_blocking_recall(conn, r["id"])
        destruction = conn.execute(
            "SELECT d.location, d.destroyed_at, rec.recall_no FROM cup_destroyals d "
            "JOIN recalls rec ON rec.id = d.recall_id WHERE d.cup_id = ?",
            (r["id"],),
        ).fetchone()
        out.append(
            {
                "cup_id": r["id"],
                "cup_serial": r["serial"],
                "formula_id": r["formula_id"],
                "formula_name": r["formula_name"],
                "status": r["status"],
                "sealed_at": r["sealed_at"],
                "note": r["note"],
                "prepared_batch_id": r["prepared_batch_id"],
                "prepared_batch_code": batch["batch_code"] if batch else None,
                # True when the cup was sealed without source evidence.  Such
                # a cup is never blocked automatically; a recall lists it for
                # manual review instead.
                "source_unverified": r["prepared_batch_id"] is None,
                "blocked_by_recall_no": blocking["recall_no"] if blocking else None,
                "destroyed_at": r["destroyed_at"],
                "destroyed_location": destruction["location"] if destruction else None,
                "destruction_recall_no": destruction["recall_no"] if destruction else None,
                "active_allocation": dict(holder) if holder else None,
            }
        )
    return out


# ---------------------------------------------------------------------------
# Rounds and rosters
# ---------------------------------------------------------------------------


def create_round(conn: sqlite3.Connection, name: str, participant_labels: Sequence[str]) -> dict:
    name = name.strip()
    labels = [label.strip() for label in participant_labels]
    if not name:
        raise ApiError(422, "validation_error", "Round name must not be empty.")
    if not labels:
        raise ApiError(422, "validation_error", "At least one participant is required.")
    if len(labels) != len(set(labels)):
        raise ApiError(422, "validation_error", "Participant names must be unique.")
    if len(labels) > MAX_PARTICIPANTS:
        raise ApiError(
            422, "validation_error", f"At most {MAX_PARTICIPANTS} participants per round."
        )
    with write_tx(conn):
        placeholders = ",".join("?" for _ in labels)
        token_rows = conn.execute(
            f"SELECT id, label FROM tokens WHERE role='participant' AND label IN ({placeholders})",
            labels,
        ).fetchall()
        by_label = {r["label"]: r["id"] for r in token_rows}
        missing = [l for l in labels if l not in by_label]
        if missing:
            # The custodian must provision tokens out of band; we never mint
            # participant credentials implicitly.
            raise ApiError(
                404,
                "participant_token_not_provisioned",
                "No participant token exists for these labels.",
                {"labels": missing},
            )
        used = conn.execute(
            f"SELECT token_id FROM participants WHERE token_id IN ({placeholders})",
            [by_label[l] for l in labels],
        ).fetchall()
        if used:
            raise ApiError(
                409,
                "participant_token_in_use",
                "A participant token is already attached to a participant in another round.",
            )
        ts = now()
        round_id = new_id()
        conn.execute(
            "INSERT INTO rounds(id, name, status, created_at) VALUES (?, ?, 'setup', ?)",
            (round_id, name, ts),
        )
        for label in labels:
            conn.execute(
                "INSERT INTO participants(id, round_id, display_name, token_id, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_id(), round_id, label, by_label[label], ts),
            )
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'round_created', ?, 'custodian', ?)",
            (round_id, f"{len(labels)} participants", ts),
        )
    return get_round_custodian(conn, round_id)


def get_round_custodian(conn: sqlite3.Connection, round_id: str) -> dict:
    r = _round(conn, round_id)
    participants = conn.execute(
        "SELECT * FROM participants WHERE round_id = ? ORDER BY display_name", (round_id,)
    ).fetchall()
    plan_row = conn.execute(
        "SELECT * FROM plans WHERE round_id = ? AND status='active'", (round_id,)
    ).fetchone()
    return {
        "round_id": r["id"],
        "name": r["name"],
        "status": r["status"],
        "plan_version": r["plan_version"],
        "created_at": r["created_at"],
        "ended_at": r["ended_at"],
        "summary_authorized_at": r["summary_authorized_at"],
        "active_plan": plan_row["version"] if plan_row else None,
        "participants": [
            {
                **_participant_public(p),
                "positions": _participant_positions_custodian(conn, plan_row, p["id"])
                if plan_row
                else [],
            }
            for p in participants
        ],
    }


def _participant_positions_custodian(
    conn: sqlite3.Connection, plan_row: sqlite3.Row | None, participant_id: str
) -> list[dict]:
    if plan_row is None:
        return []
    rows = conn.execute(
        "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? ORDER BY position",
        (plan_row["id"], participant_id),
    ).fetchall()
    return [
        {
            **_position_public(conn, r),
            "formula_id": r["formula_id"],
            "formula_name": _formula_name(conn, r["formula_id"]),
        }
        for r in rows
    ]


def _formula_name(conn: sqlite3.Connection, formula_id: int) -> str:
    row = conn.execute("SELECT name FROM formulas WHERE id = ?", (formula_id,)).fetchone()
    return row["name"] if row else ""


def set_participant_formulas(
    conn: sqlite3.Connection, round_id: str, mapping: dict[str, Sequence[int]]
) -> dict:
    """Custodian declares which formulas each participant smells exactly once."""

    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "setup", "planned", "running")
        if r["status"] == "running":
            raise ApiError(
                409,
                "invalid_state",
                "Participant sets are frozen once delivery has started.",
            )
        participants = conn.execute(
            "SELECT * FROM participants WHERE round_id=?", (round_id,)
        ).fetchall()
        by_name = {p["display_name"]: p for p in participants}
        unknown = [label for label in mapping if label not in by_name]
        if unknown:
            raise ApiError(404, "participant_not_found", "Unknown participant names.",
                           {"labels": unknown})
        all_ids: list[int] = []
        for label, ids in mapping.items():
            ids = [int(i) for i in ids]
            if not ids:
                raise ApiError(422, "validation_error", "Each participant needs at least one formula.")
            if len(ids) != len(set(ids)):
                raise ApiError(422, "validation_error", "Duplicate formula within a participant's set.")
            if len(ids) > MAX_FORMULAS_PER_ROUND:
                raise ApiError(
                    422,
                    "validation_error",
                    f"At most {MAX_FORMULAS_PER_ROUND} formulas per participant.",
                )
            all_ids.extend(ids)
        if len(set(all_ids)) > MAX_FORMULAS_PER_ROUND:
            raise ApiError(
                422,
                "validation_error",
                f"At most {MAX_FORMULAS_PER_ROUND} distinct formulas per round.",
            )
        _custodian_formula_ids(conn, all_ids, "participant sets")
        conn.execute("DELETE FROM participant_formulas WHERE round_id=?", (round_id,))
        for label, ids in mapping.items():
            for fid in sorted(set(int(i) for i in ids)):
                conn.execute(
                    "INSERT INTO participant_formulas(round_id, participant_id, formula_id) "
                    "VALUES (?, ?, ?)",
                    (round_id, by_name[label]["id"], fid),
                )
        # Editing the specification invalidates any existing plan: a host must
        # not deliver against a plan built for different sets.
        conn.execute(
            "UPDATE plans SET status='archived' WHERE round_id=? AND status='active'",
            (round_id,),
        )
        conn.execute(
            "UPDATE rounds SET status='setup', plan_version=0 WHERE id=?", (round_id,)
        )
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'participant_sets_set', ?, 'custodian', ?)",
            (round_id, f"{len(mapping)} participants", now()),
        )
    return _round_sets_custodian(conn, round_id)


def _round_sets_custodian(conn: sqlite3.Connection, round_id: str) -> dict:
    participants = conn.execute(
        "SELECT * FROM participants WHERE round_id=? ORDER BY display_name", (round_id,)
    ).fetchall()
    out = []
    for p in participants:
        ids = [
            r["formula_id"]
            for r in conn.execute(
                "SELECT formula_id FROM participant_formulas WHERE round_id=? AND participant_id=? "
                "ORDER BY formula_id",
                (round_id, p["id"]),
            ).fetchall()
        ]
        out.append(
            {
                "display_name": p["display_name"],
                "formula_ids": ids,
                "formula_names": [_formula_name(conn, i) for i in ids],
            }
        )
    return {"round_id": round_id, "participants": out}


def set_forbidden_pairs(
    conn: sqlite3.Connection,
    round_id: str,
    global_pairs: Sequence[Sequence[int]],
    per_participant: dict[str, Sequence[Sequence[int]]],
) -> dict:
    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "setup", "planned", "running")
        if r["status"] == "running":
            raise ApiError(
                409, "invalid_state", "Adjacency rules are frozen once delivery has started."
            )
        participants = conn.execute(
            "SELECT * FROM participants WHERE round_id=?", (round_id,)
        ).fetchall()
        by_name = {p["display_name"]: p["id"] for p in participants}
        unknown = [l for l in per_participant if l not in by_name]
        if unknown:
            raise ApiError(404, "participant_not_found", "Unknown participant names.",
                           {"labels": unknown})
        normalised: list[tuple[str, int, int]] = []
        ids: list[int] = []
        for pair in global_pairs:
            if len(pair) != 2:
                raise ApiError(422, "validation_error", "A forbidden pair needs two formula ids.")
            a, b = sorted(int(x) for x in pair)
            if a == b:
                raise ApiError(422, "validation_error", "A formula cannot be adjacent to itself.")
            normalised.append(("", a, b))
            ids.extend((a, b))
        for label, pairs in per_participant.items():
            for pair in pairs:
                if len(pair) != 2:
                    raise ApiError(422, "validation_error", "A forbidden pair needs two formula ids.")
                a, b = sorted(int(x) for x in pair)
                if a == b:
                    raise ApiError(422, "validation_error", "A formula cannot be adjacent to itself.")
                normalised.append((by_name[label], a, b))
                ids.extend((a, b))
        _custodian_formula_ids(conn, ids, "forbidden pairs")
        conn.execute("DELETE FROM forbidden_pairs WHERE round_id=?", (round_id,))
        for pid, a, b in normalised:
            conn.execute(
                "INSERT OR IGNORE INTO forbidden_pairs(round_id, participant_id, formula_a, formula_b) "
                "VALUES (?, ?, ?, ?)",
                (round_id, pid, a, b),
            )
        # Same as sets: an adjacency edit invalidates the active plan.
        conn.execute(
            "UPDATE plans SET status='archived' WHERE round_id=? AND status='active'",
            (round_id,),
        )
        conn.execute(
            "UPDATE rounds SET status='setup', plan_version=0 WHERE id=?", (round_id,)
        )
    return _round_pairs_custodian(conn, round_id)


def _round_pairs_custodian(conn: sqlite3.Connection, round_id: str) -> dict:
    participants = conn.execute(
        "SELECT id, display_name FROM participants WHERE round_id=? ORDER BY display_name",
        (round_id,),
    ).fetchall()
    names = {p["id"]: p["display_name"] for p in participants}
    global_pairs = []
    per: dict[str, list[list[int]]] = {p["display_name"]: [] for p in participants}
    for r in conn.execute(
        "SELECT * FROM forbidden_pairs WHERE round_id=? ORDER BY formula_a, formula_b",
        (round_id,),
    ).fetchall():
        pair = [r["formula_a"], r["formula_b"]]
        if not r["participant_id"]:
            global_pairs.append(pair)
        else:
            per[names[r["participant_id"]]].append(pair)
    return {
        "round_id": round_id,
        "global_pairs": global_pairs,
        "by_participant": {k: v for k, v in per.items() if v},
    }


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------


@dataclass
class _PlanInput:
    participants: list[sqlite3.Row]
    sets: list[list[int]]
    forbidden_by_participant: list[list[tuple[int, int]]]
    forbidden_global: list[tuple[int, int]]
    prefixes: list[list[int]]


def _plan_input(
    conn: sqlite3.Connection, round_id: str, use_delivered_prefix: bool
) -> _PlanInput:
    participants = conn.execute(
        "SELECT * FROM participants WHERE round_id=? ORDER BY display_name", (round_id,)
    ).fetchall()
    sets: list[list[int]] = []
    for p in participants:
        ids = [
            r["formula_id"]
            for r in conn.execute(
                "SELECT formula_id FROM participant_formulas WHERE round_id=? AND participant_id=? "
                "ORDER BY formula_id",
                (round_id, p["id"]),
            ).fetchall()
        ]
        if not ids:
            raise ApiError(
                409, "participant_set_empty", "Every participant needs a formula set first."
            )
        sets.append(ids)
    global_pairs = [
        (r["formula_a"], r["formula_b"])
        for r in conn.execute(
            "SELECT formula_a, formula_b FROM forbidden_pairs WHERE round_id=? AND participant_id=''",
            (round_id,),
        ).fetchall()
    ]
    per: list[list[tuple[int, int]]] = [[] for _ in participants]
    for r in conn.execute(
        "SELECT * FROM forbidden_pairs WHERE round_id=? AND participant_id != ''", (round_id,)
    ).fetchall():
        idx = next(i for i, p in enumerate(participants) if p["id"] == r["participant_id"])
        per[idx].append((r["formula_a"], r["formula_b"]))
    prefixes: list[list[int]] = [[] for _ in participants]
    if use_delivered_prefix:
        active = conn.execute(
            "SELECT * FROM plans WHERE round_id=? AND status='active'", (round_id,)
        ).fetchone()
        if active is None:
            raise ApiError(409, "no_plan", "No active plan to reorder.")
        for idx, p in enumerate(participants):
            if p["delivered_prefix"] == 0:
                continue
            # The delivered prefix is defined by the plan's first N positions.
            # Taking it from plan_positions (rather than live servings) keeps
            # it well-defined even when a cup has already been returned.
            rows = conn.execute(
                "SELECT position, formula_id FROM plan_positions "
                "WHERE plan_id=? AND participant_id=? AND position <= ? ORDER BY position",
                (active["id"], p["id"], p["delivered_prefix"]),
            ).fetchall()
            if len(rows) != p["delivered_prefix"]:
                raise ApiError(500, "internal_error", "Delivery bookkeeping is inconsistent.")
            prefixes[idx] = [row["formula_id"] for row in rows]
    return _PlanInput(participants, sets, per, global_pairs, prefixes)


def _next_plan_version(conn: sqlite3.Connection, round_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM plans WHERE round_id=?", (round_id,)
    ).fetchone()
    return int(row["v"]) + 1


def _persist_plan(
    conn: sqlite3.Connection,
    round_id: str,
    orders: list[list[int]],
    participants: list[sqlite3.Row],
) -> sqlite3.Row:
    version = _next_plan_version(conn, round_id)
    plan_id = new_id()
    ts = now()
    conn.execute(
        "UPDATE plans SET status='archived' WHERE round_id=? AND status='active'", (round_id,)
    )
    conn.execute(
        "INSERT INTO plans(id, round_id, version, status, created_at) VALUES (?, ?, ?, 'active', ?)",
        (plan_id, round_id, version, ts),
    )
    # Blind codes are stable per (participant, position) across plan versions
    # for the same round.  A code identifies a position on the host's sheet,
    # not a cup, so keeping it stable is safe and avoids accidental
    # "a new code means a new formula" inferences by the host.
    existing_codes = {
        (r["participant_id"], r["position"]): r["blind_code"]
        for r in conn.execute(
            "SELECT participant_id, position, blind_code FROM plan_positions WHERE round_id=?",
            (round_id,),
        ).fetchall()
    }
    used_codes = set(existing_codes.values())
    for p, order in zip(participants, orders):
        for pos, fid in enumerate(order, start=1):
            code = existing_codes.get((p["id"], pos))
            if code is None:
                code = blind_code()
                for _ in range(64):
                    if code not in used_codes:
                        break
                    code = blind_code()
                else:
                    raise ApiError(500, "internal_error", "Could not allocate a unique blind code.")
                used_codes.add(code)
            conn.execute(
                "INSERT INTO plan_positions(id, plan_id, round_id, participant_id, position, "
                "formula_id, blind_code) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (new_id(), plan_id, round_id, p["id"], pos, fid, code),
            )
    # A re-plan may change which formula belongs to an undelivered position.
    # Any still-allocated (not yet delivered) cup then belongs to the wrong
    # content: release it.  Delivered servings are untouched.
    if version > 1:
        waiting = conn.execute(
            "SELECT a.*, pp.formula_id AS planned_formula, c.formula_id AS cup_formula "
            "FROM allocations a "
            "JOIN plan_positions pp ON pp.round_id=a.round_id "
            "AND pp.participant_id=a.participant_id AND pp.position=a.position "
            "JOIN cups c ON c.id=a.cup_id "
            "WHERE a.round_id=? AND a.status='allocated' AND pp.plan_id=?",
            (round_id, plan_id),
        ).fetchall()
        for row in waiting:
            if row["planned_formula"] != row["cup_formula"]:
                conn.execute(
                    "UPDATE allocations SET status='void', voided_at=?, void_reason='replan' "
                    "WHERE id=?",
                    (ts, row["id"]),
                )
                conn.execute("UPDATE cups SET status='sealed' WHERE id=?", (row["cup_id"],))
    conn.execute(
        "UPDATE rounds SET plan_version=?, status=CASE WHEN status='setup' THEN 'planned' ELSE status END "
        "WHERE id=?",
        (version, round_id),
    )
    conn.execute(
        "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
        "VALUES (?, 'plan_created', ?, 'custodian', ?)",
        (round_id, f"version {version}", ts),
    )
    return _row(conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone(), "plan")


def create_plan(conn: sqlite3.Connection, round_id: str, reorder: bool = False) -> dict:
    """Generate a plan, or (``reorder=True``) re-plan the un-delivered suffix.

    The delivered prefix is read from the active plan and re-validated as a
    whole; all balance and adjacency constraints are re-checked over the full
    round, not just the suffix.

    The search runs *outside* the write transaction so a slow or infeasible
    planning pass does not block deliveries and replacements.  The state it
    depended on (round status, participant prefix, active plan) is re-checked
    inside the write transaction before the result is stored; if anything
    moved, the caller gets a 409 and can retry.
    """

    r = _round(conn, round_id)
    _require_round_status(r, "setup", "planned", "running")
    if reorder:
        if r["status"] != "running":
            raise ApiError(409, "invalid_state", "Reordering is only possible once delivery has started.")
    else:
        if r["status"] == "running":
            raise ApiError(
                409,
                "invalid_state",
                "Delivery has started; use the reorder endpoint to re-plan the remaining part.",
            )
    pin = _plan_input(conn, round_id, use_delivered_prefix=reorder)
    snapshot = {
        "status": r["status"],
        "plan_version": r["plan_version"],
        "prefixes": [p["delivered_prefix"] for p in pin.participants],
        "participant_ids": [p["id"] for p in pin.participants],
    }
    result = solve_plan(
        pin.sets,
        forbidden_by_participant=pin.forbidden_by_participant,
        forbidden_global=pin.forbidden_global,
        prefixes=pin.prefixes,
        time_limit=PLAN_TIME_LIMIT_SECONDS,
    )
    if result.status != "feasible" or result.orders is None:
        if result.status == "infeasible":
            raise ApiError(
                422,
                "no_feasible_plan",
                "No plan satisfies the sets, adjacency rules and order-balance rule.",
                {"reason": result.reason, "participant_index": result.participant_index},
            )
        raise ApiError(
            503,
            "plan_search_inconclusive",
            "The planner could not decide within its time budget; no plan was stored.",
        )

    with write_tx(conn):
        current = _round(conn, round_id)
        if current["status"] != snapshot["status"] or current["plan_version"] != snapshot["plan_version"]:
            raise ApiError(
                409,
                "plan_inputs_changed",
                "The round changed while the plan was being computed; retry.",
            )
        for i, p in enumerate(pin.participants):
            fresh = conn.execute(
                "SELECT delivered_prefix FROM participants WHERE id=?", (p["id"],)
            ).fetchone()
            if fresh is None or fresh["delivered_prefix"] != snapshot["prefixes"][i]:
                raise ApiError(
                    409,
                    "plan_inputs_changed",
                    "Delivery advanced while the plan was being computed; retry.",
                )
        plan_row = _persist_plan(conn, round_id, result.orders, pin.participants)
        plan_id = plan_row["id"]
        recomputed = _plan_with_positions(conn, plan_id)
    return recomputed


def _plan_with_positions(conn: sqlite3.Connection, plan_id: str) -> dict:
    plan = _row(
        conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone(), "plan"
    )
    participants = conn.execute(
        "SELECT * FROM participants WHERE round_id=? ORDER BY display_name",
        (plan["round_id"],),
    ).fetchall()
    rows = conn.execute(
        "SELECT * FROM plan_positions WHERE plan_id=? ORDER BY participant_id, position",
        (plan_id,),
    ).fetchall()
    by_participant: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        by_participant.setdefault(row["participant_id"], []).append(row)
    pin = _plan_input(conn, plan["round_id"], use_delivered_prefix=False)
    sets = [[pp["formula_id"] for pp in by_participant[p["id"]]] for p in participants]
    issues = validate_plan(
        pin.sets,
        sets,
        forbidden_by_participant=pin.forbidden_by_participant,
        forbidden_global=pin.forbidden_global,
    )
    balance = _balance_report(conn, plan["id"])
    return {
        "round_id": plan["round_id"],
        "plan_id": plan["id"],
        "plan_version": plan["version"],
        "status": plan["status"],
        "created_at": plan["created_at"],
        "valid": not issues,
        "validation_issues": issues,
        "balance": balance,
        "participants": [
            {
                "participant_id": p["id"],
                "display_name": p["display_name"],
                "positions": [
                    {
                        "position": pp["position"],
                        "blind_code": pp["blind_code"],
                        "formula_id": pp["formula_id"],
                        "formula_name": _formula_name(conn, pp["formula_id"]),
                        "delivered": bool(
                            conn.execute(
                                "SELECT 1 FROM servings WHERE round_id=? AND participant_id=? "
                                "AND position=? AND active=1",
                                (plan["round_id"], p["id"], pp["position"]),
                            ).fetchone()
                        ),
                    }
                    for pp in by_participant.get(p["id"], [])
                ],
            }
            for p in participants
        ],
    }


def _balance_report(conn: sqlite3.Connection, plan_id: str) -> dict:
    plan = _row(conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone(), "plan")
    orders = _plan_orders(conn, plan)
    formulas = sorted({f for order in orders.values() for f in order})
    pairs = []
    for a, b in combinations(formulas, 2):
        common = [pid for pid, order in orders.items() if a in order and b in order]
        if not common:
            continue
        delta = sum(1 if order.index(a) < order.index(b) else -1 for order in orders.values() if a in order and b in order)
        pairs.append(
            {
                "pair": [a, b],
                "names": [_formula_name(conn, a), _formula_name(conn, b)],
                "common_participants": len(common),
                "delta": delta,
                "balanced": abs(delta) <= (0 if len(common) % 2 == 0 else 1),
            }
        )
    return {"pairs": pairs, "all_balanced": all(p["balanced"] for p in pairs)}


def _plan_orders(conn: sqlite3.Connection, plan: sqlite3.Row) -> dict[str, list[int]]:
    orders: dict[str, list[int]] = {}
    for row in conn.execute(
        "SELECT participant_id, position, formula_id FROM plan_positions "
        "WHERE plan_id=? ORDER BY participant_id, position",
        (plan["id"],),
    ).fetchall():
        orders.setdefault(row["participant_id"], []).append(row["formula_id"])
    return orders


# ---------------------------------------------------------------------------
# Host: plan positions, cup allocation, replacement, delivery
# ---------------------------------------------------------------------------


def _active_plan(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM plans WHERE round_id=? AND status='active'", (round_id,)
    ).fetchone()
    return _row(row, "active plan")


def _host_round(conn: sqlite3.Connection, round_id: str) -> dict:
    r = _round(conn, round_id)
    plan = conn.execute(
        "SELECT * FROM plans WHERE round_id=? AND status='active'", (round_id,)
    ).fetchone()
    participants = conn.execute(
        "SELECT * FROM participants WHERE round_id=? ORDER BY display_name", (round_id,)
    ).fetchall()
    payload = {
        "round_id": r["id"],
        "name": r["name"],
        "status": r["status"],
        "plan_version": r["plan_version"],
        "participants": [],
    }
    for p in participants:
        positions = []
        if plan:
            for pp in conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? ORDER BY position",
                (plan["id"], p["id"]),
            ).fetchall():
                entry = _position_public(conn, pp)
                alloc = conn.execute(
                    "SELECT cup_id, status FROM allocations WHERE round_id=? AND participant_id=? "
                    "AND position=? AND status IN ('allocated','delivered')",
                    (round_id, p["id"], pp["position"]),
                ).fetchone()
                entry["cup_ready"] = bool(alloc and alloc["status"] == "allocated")
                entry["cup_delivered"] = bool(alloc and alloc["status"] == "delivered")
                # Blind operational flag: this position holds a cup a recall
                # stopped.  The host must swap it (not yet delivered) or
                # retrieve it (in hand).  No lot, batch or formula is named.
                entry["recall_action_required"] = bool(
                    alloc and recall_service.cup_blocking_recall(conn, alloc["cup_id"])
                )
                positions.append(entry)
        payload["participants"].append({**_participant_public(p), "positions": positions})
    return payload


def allocate_cups(conn: sqlite3.Connection, round_id: str, participant_id: str) -> dict:
    """Custodian picks physical cups for the un-delivered positions.

    Each un-delivered position with no active allocation gets its own unused
    sealed cup of the required formula.  Positions already delivered are not
    touched; positions that already hold an allocation (including one waiting
    for a replacement) are not double-allocated.
    """

    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "planned", "running")
        participant = _round_for_participant(conn, round_id, participant_id)
        if participant["record_closed_at"]:
            raise ApiError(409, "record_closed", "This participant's record is closed.")
        plan = _active_plan(conn, round_id)
        positions = conn.execute(
            "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? ORDER BY position",
            (plan["id"], participant_id),
        ).fetchall()
        if not positions:
            raise ApiError(404, "position_not_found", "Participant has no plan positions.")
        created = []
        for pp in positions:
            if pp["position"] <= participant["delivered_prefix"]:
                continue
            existing = conn.execute(
                "SELECT * FROM allocations WHERE round_id=? AND participant_id=? AND position=? "
                "AND status IN ('allocated','delivered')",
                (round_id, participant_id, pp["position"]),
            ).fetchone()
            if existing:
                continue
            cup = recall_service.find_safe_sealed_cup(conn, pp["formula_id"])
            if cup is None:
                continue
            cur = conn.execute(
                "INSERT INTO allocations(id, round_id, participant_id, position, cup_id, "
                "plan_version, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'allocated', ?)",
                (new_id(), round_id, participant_id, pp["position"], cup["id"],
                 plan["version"], now()),
            )
            conn.execute("UPDATE cups SET status='allocated' WHERE id=?", (cup["id"],))
            conn.execute(
                "UPDATE replacement_waits SET resolved_at=? "
                "WHERE round_id=? AND participant_id=? AND position=? AND resolved_at IS NULL",
                (now(), round_id, participant_id, pp["position"]),
            )
            conn.execute(
                "UPDATE recall_swap_waits SET resolved_at=? "
                "WHERE round_id=? AND participant_id=? AND position=? AND resolved_at IS NULL",
                (now(), round_id, participant_id, pp["position"]),
            )
            created.append(
                {"position": pp["position"], "blind_code": pp["blind_code"], "cup_serial": cup["serial"]}
            )
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "allocated": created,
        "host_view": get_host_participant_view(conn, round_id, participant_id),
    }
    names = _round_formula_names(conn, round_id)
    _assert_no_formula_leak(payload, names)
    return payload


def replace_broken_cup(
    conn: sqlite3.Connection, round_id: str, participant_id: str, position: int
) -> dict:
    """Replace a broken cup with another sealed cup of the *same* formula.

    The replacement is resolved entirely server-side from the plan position:
    the host cannot supply or influence a formula.  If no same-formula sealed
    cup exists the position is left without an allocation and waits; nothing
    about the tasting content changes.
    """

    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "planned", "running")
        participant = _round_for_participant(conn, round_id, participant_id)
        plan = _active_plan(conn, round_id)
        pp = _row(
            conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? AND position=?",
                (plan["id"], participant_id, position),
            ).fetchone(),
            "position",
        )
        current = conn.execute(
            "SELECT * FROM allocations WHERE round_id=? AND participant_id=? AND position=? "
            "AND status IN ('allocated','delivered')",
            (round_id, participant_id, position),
        ).fetchone()
        if current is None:
            raise ApiError(409, "no_active_allocation", "This position has no cup to replace.")
        served = conn.execute(
            "SELECT 1 FROM servings WHERE round_id=? AND participant_id=? AND position=? AND active=1",
            (round_id, participant_id, position),
        ).fetchone()
        if served:
            raise ApiError(
                409,
                "already_delivered",
                "The cup for this position is currently with the participant; return it first.",
            )
        if current["status"] != "allocated":
            raise ApiError(409, "no_active_allocation", "This position has no cup to replace.")
        cup = _row(
            conn.execute("SELECT * FROM cups WHERE id=?", (current["cup_id"],)).fetchone(), "cup"
        )
        ts = now()
        conn.execute(
            "UPDATE allocations SET status='void', voided_at=?, void_reason='broken' WHERE id=?",
            (ts, current["id"]),
        )
        # A recalled cup is quarantined, not "broken": its material is still
        # physically present and must be destroyed (or returned) under the
        # recall.  Either way it leaves circulation here.
        if recall_service.cup_blocking_recall(conn, cup["id"]) is not None:
            conn.execute("UPDATE cups SET status='void' WHERE id=?", (cup["id"],))
        else:
            conn.execute("UPDATE cups SET status='broken' WHERE id=?", (cup["id"],))
        replacement = recall_service.find_safe_sealed_cup(
            conn, pp["formula_id"], exclude_cup_id=cup["id"]
        )
        if replacement is None:
            outcome = "waiting"
            replacement_info = None
            conn.execute(
                "INSERT OR IGNORE INTO replacement_waits(id, round_id, participant_id, position, "
                "created_at) VALUES (?, ?, ?, ?, ?)",
                (new_id(), round_id, participant_id, position, ts),
            )
        else:
            conn.execute(
                "INSERT INTO allocations(id, round_id, participant_id, position, cup_id, "
                "plan_version, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'allocated', ?)",
                (new_id(), round_id, participant_id, position, replacement["id"],
                 plan["version"], ts),
            )
            conn.execute("UPDATE cups SET status='allocated' WHERE id=?", (replacement["id"],))
            conn.execute(
                "UPDATE replacement_waits SET resolved_at=? "
                "WHERE round_id=? AND participant_id=? AND position=? AND resolved_at IS NULL",
                (ts, round_id, participant_id, position),
            )
            outcome = "replaced"
            replacement_info = {
                "position": pp["position"],
                "blind_code": pp["blind_code"],
                "cup_serial": replacement["serial"],
            }
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'cup_replaced', ?, 'host', ?)",
            (round_id, f"position {position}: {outcome}", ts),
        )
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "position": position,
        "blind_code": pp["blind_code"],
        "outcome": outcome,
        "replacement": replacement_info,
        "recall_swap_required": recall_service.cup_blocking_recall(conn, cup["id"]) is not None,
        "host_view": get_host_participant_view(conn, round_id, participant_id),
    }
    names = _round_formula_names(conn, round_id)
    _assert_no_formula_leak(payload, names)
    return payload


def swap_recalled_cup(
    conn: sqlite3.Connection, round_id: str, participant_id: str, position: int
) -> dict:
    """Swap a recalled ready-but-undelivered cup for a safe cup of the same
    formula, keeping the blind code and the plan position.

    The host names only the position.  If no safe same-formula sealed cup
    exists the position waits (``outcome: "waiting"``) and the host must not
    substitute different content; the original cup stays quarantined.
    """

    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "planned", "running")
        participant = _round_for_participant(conn, round_id, participant_id)
        if participant["record_closed_at"]:
            raise ApiError(409, "record_closed", "This participant's record is closed.")
        plan = _active_plan(conn, round_id)
        pp = _row(
            conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? AND position=?",
                (plan["id"], participant_id, position),
            ).fetchone(),
            "position",
        )
        if position <= participant["delivered_prefix"]:
            raise ApiError(
                409,
                "already_delivered",
                "This position was already handed over; use the return flow.",
            )
        current = conn.execute(
            "SELECT * FROM allocations WHERE round_id=? AND participant_id=? AND position=? "
            "AND status='allocated'",
            (round_id, participant_id, position),
        ).fetchone()
        cup = None
        if current is not None:
            cup = conn.execute(
                "SELECT * FROM cups WHERE id=?", (current["cup_id"],)
            ).fetchone()
        blocked = (
            recall_service.cup_blocking_recall(conn, cup["id"]) if cup is not None else None
        )
        open_wait = conn.execute(
            "SELECT * FROM recall_swap_waits WHERE round_id=? AND participant_id=? "
            "AND position=? AND resolved_at IS NULL",
            (round_id, participant_id, position),
        ).fetchone()
        if current is not None and blocked is None:
            raise ApiError(
                409,
                "no_recalled_cup",
                "This position does not hold a recalled cup to swap.",
            )
        if current is None and open_wait is None:
            raise ApiError(
                409,
                "no_recalled_cup",
                "This position does not hold a recalled cup to swap.",
            )
        ts = now()
        if current is not None:
            conn.execute(
                "UPDATE allocations SET status='void', voided_at=?, void_reason='recall' "
                "WHERE id=?",
                (ts, current["id"]),
            )
        if cup is not None and blocked is not None:
            conn.execute("UPDATE cups SET status='void' WHERE id=?", (cup["id"],))
        replacement = recall_service.find_safe_sealed_cup(
            conn, pp["formula_id"], require_source_verified=True
        )
        if replacement is None:
            if current is not None:
                conn.execute(
                    "INSERT INTO recall_swap_waits(id, round_id, participant_id, position, "
                    "recalled_cup_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (new_id(), round_id, participant_id, position, cup["id"], ts),
                )
            else:
                # Already waiting from an earlier swap; nothing new to record.
                pass
            outcome = "waiting"
            replacement_info = None
        else:
            conn.execute(
                "INSERT INTO allocations(id, round_id, participant_id, position, cup_id, "
                "plan_version, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'allocated', ?)",
                (new_id(), round_id, participant_id, position, replacement["id"],
                 plan["version"], ts),
            )
            conn.execute("UPDATE cups SET status='allocated' WHERE id=?", (replacement["id"],))
            conn.execute(
                "UPDATE replacement_waits SET resolved_at=? "
                "WHERE round_id=? AND participant_id=? AND position=? AND resolved_at IS NULL",
                (ts, round_id, participant_id, position),
            )
            conn.execute(
                "UPDATE recall_swap_waits SET resolved_at=? "
                "WHERE round_id=? AND participant_id=? AND position=? AND resolved_at IS NULL",
                (ts, round_id, participant_id, position),
            )
            outcome = "swapped"
            replacement_info = {
                "position": pp["position"],
                "blind_code": pp["blind_code"],
                "cup_serial": replacement["serial"],
            }
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'recall_swap', ?, 'host', ?)",
            (round_id, f"position {position}: {outcome}", ts),
        )
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "position": position,
        "blind_code": pp["blind_code"],
        "outcome": outcome,
        "replacement": replacement_info,
        "host_view": get_host_participant_view(conn, round_id, participant_id),
    }
    _assert_no_formula_leak(payload, _round_formula_names(conn, round_id))
    return payload


def deliver_cup(
    conn: sqlite3.Connection,
    round_id: str,
    participant_id: str,
    position: int,
    cup_serial: str | None,
    confirm: bool,
) -> dict:
    """Host confirms the physical cup handed to the participant.

    The host may scan a cup serial (to prove it is the right physical cup) but
    never learns its formula.  A cup can be delivered to one participant at a
    time; the DB enforces this with partial unique indexes and the write lock.
    """

    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "planned", "running")
        participant = _round_for_participant(conn, round_id, participant_id)
        if participant["record_closed_at"]:
            raise ApiError(409, "record_closed", "This participant's record is closed.")
        if position != participant["delivered_prefix"] + 1:
            raise ApiError(
                409,
                "out_of_order",
                "Cups must be delivered in plan order; the next expected position is "
                f"{participant['delivered_prefix'] + 1}.",
                {"expected_position": participant["delivered_prefix"] + 1},
            )
        plan = _active_plan(conn, round_id)
        pp = _row(
            conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? AND position=?",
                (plan["id"], participant_id, position),
            ).fetchone(),
            "position",
        )
        served = conn.execute(
            "SELECT 1 FROM servings WHERE round_id=? AND participant_id=? AND position=? AND active=1",
            (round_id, participant_id, position),
        ).fetchone()
        if served:
            raise ApiError(409, "already_delivered", "This position is already in the participant's hands.")
        alloc = conn.execute(
            "SELECT * FROM allocations WHERE round_id=? AND participant_id=? AND position=? "
            "AND status='allocated'",
            (round_id, participant_id, position),
        ).fetchone()
        if alloc is None:
            raise ApiError(
                409,
                "cup_not_ready",
                "No cup is allocated for this position. Allocate one first; if replacement "
                "is pending, the position must wait.",
            )
        cup = _row(
            conn.execute("SELECT * FROM cups WHERE id=?", (alloc["cup_id"],)).fetchone(), "cup"
        )
        if cup["formula_id"] != pp["formula_id"]:
            # Should be impossible: allocation only picks the planned formula
            # and replans release mismatches.  Refuse rather than hand over
            # the wrong content.
            raise ApiError(
                409,
                "cup_content_mismatch",
                "The allocated cup does not match this plan position; re-allocate it.",
            )
        blocking = recall_service.cup_blocking_recall(conn, cup["id"])
        if blocking is not None:
            # The recall committed before this delivery's write lock: it must
            # not be handed over.  Swap it for a safe same-formula cup first.
            raise ApiError(
                409,
                "cup_recalled",
                "This cup is under a recall and cannot be delivered.",
                {"recall_no": blocking["recall_no"]},
            )
        if cup_serial is not None and cup_serial.strip().upper() != cup["serial"]:
            raise ApiError(
                409,
                "cup_mismatch",
                f"The cup on hand ({cup_serial.strip().upper()}) is not the cup allocated to this position.",
            )
        if not confirm:
            raise ApiError(
                409,
                "confirmation_required",
                "Delivery must be confirmed after physically handing over the cup.",
            )
        ts = now()
        conn.execute("UPDATE cups SET status='delivered' WHERE id=?", (cup["id"],))
        conn.execute("UPDATE allocations SET status='delivered' WHERE id=?", (alloc["id"],))
        serving_id = new_id()
        conn.execute(
            "INSERT INTO servings(id, round_id, participant_id, position, cup_id, allocation_id, "
            "formula_id, started_at, active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (serving_id, round_id, participant_id, position, cup["id"], alloc["id"],
             pp["formula_id"], ts),
        )
        conn.execute(
            "UPDATE participants SET delivered_prefix=? WHERE id=?",
            (position, participant_id),
        )
        conn.execute(
            "UPDATE rounds SET status='running' WHERE id=? AND status != 'ended'", (round_id,)
        )
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'delivered', ?, 'host', ?)",
            (round_id, f"{participant_id} position {position}", ts),
        )
        was_unblinded = participant["unblinded_at"] is not None
        serving_view = {
            "position": position,
            "blind_code": pp["blind_code"],
            "cup_serial": cup["serial"],
            "serving_id": serving_id,
            "is_blind": not was_unblinded,
        }
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "serving": serving_view,
        "host_view": get_host_participant_view(conn, round_id, participant_id),
    }
    names = _round_formula_names(conn, round_id)
    _assert_no_formula_leak(payload, names)
    return payload


def get_host_participant_view(
    conn: sqlite3.Connection, round_id: str, participant_id: str
) -> dict:
    participant = _round_for_participant(conn, round_id, participant_id)
    plan = conn.execute(
        "SELECT * FROM plans WHERE round_id=? AND status='active'", (round_id,)
    ).fetchone()
    positions = []
    if plan:
        for pp in conn.execute(
            "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? ORDER BY position",
            (plan["id"], participant_id),
        ).fetchall():
            entry = _position_public(conn, pp)
            alloc = conn.execute(
                "SELECT status, cup_id FROM allocations WHERE round_id=? AND participant_id=? "
                "AND position=? AND status IN ('allocated','delivered')",
                (round_id, participant_id, pp["position"]),
            ).fetchone()
            if alloc and alloc["status"] == "allocated":
                cup = conn.execute(
                    "SELECT serial, id FROM cups WHERE id=?", (alloc["cup_id"],)
                ).fetchone()
                entry["cup_serial"] = cup["serial"] if cup else None
            if alloc:
                entry["recall_action_required"] = bool(
                    recall_service.cup_blocking_recall(conn, alloc["cup_id"])
                )
            positions.append(entry)
    return {
        "round_id": participant["round_id"],
        "participant_id": participant_id,
        "display_name": participant["display_name"],
        "delivered_prefix": participant["delivered_prefix"],
        "record_closed": bool(participant["record_closed_at"]),
        "unblinded": bool(participant["unblinded_at"]),
        "positions": positions,
    }


def get_host_view(conn: sqlite3.Connection, round_id: str) -> dict:
    payload = _host_round(conn, round_id)
    _assert_no_formula_leak(payload, _round_formula_names(conn, round_id))
    return payload


# ---------------------------------------------------------------------------
# Host: participants' views
# ---------------------------------------------------------------------------


def get_participant_view(conn: sqlite3.Connection, round_id: str, participant_id: str) -> dict:
    participant = _round_for_participant(conn, round_id, participant_id)
    plan = conn.execute(
        "SELECT * FROM plans WHERE round_id=? AND status='active'", (round_id,)
    ).fetchone()
    positions = []
    if plan:
        for pp in conn.execute(
            "SELECT p.*, "
            "(SELECT 1 FROM servings s WHERE s.round_id=p.round_id AND s.participant_id=p.participant_id "
            " AND s.position=p.position AND s.active=1) AS delivered "
            "FROM plan_positions p WHERE p.plan_id=? AND p.participant_id=? ORDER BY p.position",
            (plan["id"], participant_id),
        ).fetchall():
            active_score = conn.execute(
                "SELECT value, submitted_at, is_blind FROM score_revisions "
                "WHERE round_id=? AND participant_id=? AND position=? AND superseded_at IS NULL",
                (round_id, participant_id, pp["position"]),
            ).fetchone()
            reveal = conn.execute(
                "SELECT 1 FROM reveals WHERE round_id=? AND participant_id=? AND position=?",
                (round_id, participant_id, pp["position"]),
            ).fetchone()
            positions.append(
                {
                    "position": pp["position"],
                    "blind_code": pp["blind_code"],
                    "delivered": bool(pp["delivered"]),
                    "score": active_score["value"] if active_score else None,
                    "score_submitted_at": active_score["submitted_at"] if active_score else None,
                    "score_is_blind": bool(active_score["is_blind"]) if active_score else None,
                    "revealed_at_this_position": bool(reveal),
                }
            )
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "display_name": participant["display_name"],
        "record_closed": bool(participant["record_closed_at"]),
        "delivered_prefix": participant["delivered_prefix"],
        "unblinded": bool(participant["unblinded_at"]),
        "positions": positions,
    }
    _assert_no_formula_leak(payload, _round_formula_names(conn, round_id))
    return payload


# ---------------------------------------------------------------------------
# Host: return a cup
# ---------------------------------------------------------------------------


def return_cup(
    conn: sqlite3.Connection, round_id: str, participant_id: str, position: int
) -> dict:
    """Host records that the cup came back.

    The serving row stays in place (with its formula snapshot) and is marked
    inactive; a new serving for the same position gets a new row.  Scores
    already written against the old serving are untouched.
    """

    with write_tx(conn):
        _round(conn, round_id)
        _round_for_participant(conn, round_id, participant_id)
        serving = _row(
            conn.execute(
                "SELECT * FROM servings WHERE round_id=? AND participant_id=? AND position=? "
                "AND active=1",
                (round_id, participant_id, position),
            ).fetchone(),
            "active serving",
        )
        ts = now()
        conn.execute(
            "UPDATE servings SET active=0, returned_at=? WHERE id=?", (ts, serving["id"])
        )
        conn.execute("UPDATE cups SET status='returned' WHERE id=?", (serving["cup_id"],))
        conn.execute(
            "UPDATE allocations SET status='void' WHERE id=?", (serving["allocation_id"],)
        )
        plan = conn.execute(
            "SELECT * FROM plans WHERE round_id=? AND status='active'", (round_id,)
        ).fetchone()
        pp = _row(
            conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? AND position=?",
                (plan["id"] if plan else "", participant_id, position),
            ).fetchone(),
            "position",
        )
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "position": position,
        "blind_code": pp["blind_code"],
        "returned_at": ts,
        "host_view": get_host_participant_view(conn, round_id, participant_id),
    }
    names = _round_formula_names(conn, round_id)
    _assert_no_formula_leak(payload, names)
    return payload


# ---------------------------------------------------------------------------
# Participant: scores
# ---------------------------------------------------------------------------


def submit_score(
    conn: sqlite3.Connection,
    round_id: str,
    participant_id: str,
    position: int,
    value: float,
    note: str | None,
) -> dict:
    """Record or amend a score for a position the participant has received.

    A score binds to a real serving row (a physical cup plus its formula
    snapshot).  Amending after the cup has been returned reuses that same
    serving binding; it never re-points an existing score at another cup.  If
    the position is currently occupied by a *different* serving than the one
    the existing score names, the request is refused rather than transferring
    the score.
    """

    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "running", "planned")
        participant = _round_for_participant(conn, round_id, participant_id)
        if participant["record_closed_at"]:
            raise ApiError(409, "record_closed", "Your record for this round is closed.")
        if position > participant["delivered_prefix"]:
            raise ApiError(
                403,
                "position_not_delivered",
                "You can only score a cup you have already received.",
            )
        if value != value or not (0.0 <= float(value) <= 10.0):  # NaN-safe
            raise ApiError(422, "validation_error", "Score must be between 0 and 10.")
        plan = _active_plan(conn, round_id)
        pp = _row(
            conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? AND position=?",
                (plan["id"], participant_id, position),
            ).fetchone(),
            "position",
        )
        existing = conn.execute(
            "SELECT * FROM score_revisions WHERE round_id=? AND participant_id=? AND position=? "
            "AND superseded_at IS NULL",
            (round_id, participant_id, position),
        ).fetchone()
        active_serving = conn.execute(
            "SELECT * FROM servings WHERE round_id=? AND participant_id=? AND position=? "
            "AND active=1",
            (round_id, participant_id, position),
        ).fetchone()
        if existing is not None:
            # Amendments stay bound to the serving the score was first written
            # against.  A currently-delivered different cup is a conflict.
            if active_serving is not None and active_serving["id"] != existing["serving_id"]:
                raise ApiError(
                    409,
                    "score_belongs_to_previous_serving",
                    "This position already has a score tied to another cup; "
                    "it cannot be moved onto the new cup.",
                )
            serving = conn.execute(
                "SELECT * FROM servings WHERE id=?", (existing["serving_id"],)
            ).fetchone()
            if serving is None:
                raise ApiError(500, "internal_error", "Score binding is inconsistent.")
        else:
            serving = active_serving
            if serving is None:
                raise ApiError(
                    403,
                    "cup_not_in_hand",
                    "This cup is not currently with you, so there is nothing to score.",
                )
        revealed = conn.execute(
            "SELECT 1 FROM reveals WHERE round_id=? AND participant_id=? AND position=?",
            (round_id, participant_id, position),
        ).fetchone()
        # Blindness is judged against the participant's unblinded epoch, not
        # this position alone: after a reveal *any* later score is non-blind.
        is_blind = participant["unblinded_at"] is None and revealed is None
        ts = now()
        if existing is not None:
            conn.execute(
                "UPDATE score_revisions SET superseded_at=? WHERE id=?", (ts, existing["id"])
            )
        conn.execute(
            "INSERT INTO score_revisions(id, round_id, participant_id, position, serving_id, "
            "cup_id, formula_id, value, note, is_blind, submitted_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id(),
                round_id,
                participant_id,
                position,
                serving["id"],
                serving["cup_id"],
                serving["formula_id"],
                float(value),
                note,
                1 if is_blind else 0,
                ts,
            ),
        )
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'score', ?, 'participant', ?)",
            (round_id, f"position {position}", ts),
        )
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "position": position,
        "blind_code": pp["blind_code"],
        "score": float(value),
        "is_blind": is_blind,
        "submitted_at": ts,
        "revision_of_existing": existing is not None,
    }
    return payload


# ---------------------------------------------------------------------------
# Host: reveal, close record
# ---------------------------------------------------------------------------


def record_reveal(
    conn: sqlite3.Connection, round_id: str, participant_id: str, position: int
) -> dict:
    """Record that the participant actively learned a position's formula.

    Sticky: the participant is marked unblinded immediately and stays so, even
    if a later cup is delivered again behind the blind code.
    """

    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "planned", "running")
        participant = _round_for_participant(conn, round_id, participant_id)
        plan = _active_plan(conn, round_id)
        pp = _row(
            conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? AND position=?",
                (plan["id"], participant_id, position),
            ).fetchone(),
            "position",
        )
        ts = now()
        conn.execute(
            "INSERT OR IGNORE INTO reveals(id, round_id, participant_id, position, formula_id, "
            "revealed_at, recorded_by) VALUES (?, ?, ?, ?, ?, ?, 'host')",
            (new_id(), round_id, participant_id, position, pp["formula_id"], ts),
        )
        first_reveal = participant["unblinded_at"] is None
        if first_reveal:
            conn.execute(
                "UPDATE participants SET unblinded_at=? WHERE id=?", (ts, participant_id)
            )
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'reveal', ?, 'host', ?)",
            (round_id, f"{participant_id} position {position}", ts),
        )
    payload = {
        "round_id": round_id,
        "participant_id": participant_id,
        "position": position,
        "blind_code": pp["blind_code"],
        "participant_unblinded_at": participant["unblinded_at"] or ts,
        "already_unblinded": not first_reveal,
        "note": "All subsequent scores from this participant are marked non-blind.",
    }
    return payload


def close_record(
    conn: sqlite3.Connection, round_id: str, participant_id: str
) -> dict:
    with write_tx(conn):
        _round(conn, round_id)
        participant = _round_for_participant(conn, round_id, participant_id)
        if participant["record_closed_at"]:
            return _participant_public(participant)
        conn.execute(
            "UPDATE participants SET record_closed_at=? WHERE id=?", (now(), participant_id)
        )
    return get_host_participant_view(conn, round_id, participant_id)


# ---------------------------------------------------------------------------
# Round end and custodian summary
# ---------------------------------------------------------------------------


def end_round(conn: sqlite3.Connection, round_id: str) -> dict:
    with write_tx(conn):
        r = _round(conn, round_id)
        _require_round_status(r, "planned", "running")
        conn.execute(
            "UPDATE rounds SET status='ended', ended_at=? WHERE id=?", (now(), round_id)
        )
    return get_host_view(conn, round_id)


def authorize_summary(conn: sqlite3.Connection, round_id: str, actor: str) -> dict:
    """Custodian authorises release of the unblinded summary after round end."""

    with write_tx(conn):
        r = _round(conn, round_id)
        if r["status"] != "ended":
            raise ApiError(
                409, "round_not_ended", "The round must end before a summary can be authorised."
            )
        if r["summary_authorized_at"]:
            return get_summary(conn, round_id)
        conn.execute(
            "UPDATE rounds SET summary_authorized_at=?, summary_authorized_by=? WHERE id=?",
            (now(), actor, round_id),
        )
    return get_summary(conn, round_id)


def _summary_ready(conn: sqlite3.Connection, round_id: str) -> sqlite3.Row:
    r = _round(conn, round_id)
    if r["status"] != "ended":
        raise ApiError(404, "not_found", "Summary not found.")
    if not r["summary_authorized_at"]:
        raise ApiError(404, "not_found", "Summary not found.")
    return r


def get_summary(conn: sqlite3.Connection, round_id: str) -> dict:
    r = _summary_ready(conn, round_id)
    plan = conn.execute(
        "SELECT * FROM plans WHERE round_id=? AND version=?", (round_id, r["plan_version"])
    ).fetchone()
    participants = conn.execute(
        "SELECT * FROM participants WHERE round_id=? ORDER BY display_name", (round_id,)
    ).fetchall()
    revealed_positions = {
        (row["participant_id"], row["position"])
        for row in conn.execute(
            "SELECT participant_id, position FROM reveals WHERE round_id=?", (round_id,)
        ).fetchall()
    }

    scores_blind: list[dict] = []
    scores_unblinded: list[dict] = []
    missing: list[dict] = []
    per_participant = []
    by_formula: dict[int, dict] = {}
    for p in participants:
        entries = []
        for pp in conn.execute(
            "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? ORDER BY position",
            (plan["id"] if plan else "", p["id"]),
        ).fetchall():
            score = conn.execute(
                "SELECT * FROM score_revisions WHERE round_id=? AND participant_id=? AND position=? "
                "AND superseded_at IS NULL",
                (round_id, p["id"], pp["position"]),
            ).fetchone()
            serving = None
            if score is not None and score["serving_id"]:
                serving = conn.execute(
                    "SELECT * FROM servings WHERE id=?", (score["serving_id"],)
                ).fetchone()
            if serving is None:
                serving = conn.execute(
                    "SELECT * FROM servings WHERE round_id=? AND participant_id=? AND position=? "
                    "ORDER BY started_at DESC LIMIT 1",
                    (round_id, p["id"], pp["position"]),
                ).fetchone()
            cup_serial = None
            if serving is not None:
                cup = conn.execute(
                    "SELECT serial FROM cups WHERE id=?", (serving["cup_id"],)
                ).fetchone()
                cup_serial = cup["serial"] if cup else None
            # Prefer the formula captured on the score's own serving; fall back
            # to the plan position for an unscored position.
            if score is not None and score["formula_id"] is not None:
                serve_formula_id = score["formula_id"]
            elif serving is not None:
                serve_formula_id = serving["formula_id"]
            else:
                serve_formula_id = pp["formula_id"]
            record = {
                "participant_name": p["display_name"],
                "position": pp["position"],
                "blind_code": pp["blind_code"],
                # A score's own revision row snapshots the formula of the cup
                # that was actually served.  Only the plan row is advisory;
                # prefer the served snapshot, and say which was used.
                "formula_id": serve_formula_id,
                "formula_name": _formula_name(conn, serve_formula_id),
                "cup_serial": cup_serial,
                "value": score["value"] if score else None,
                "is_blind": bool(score["is_blind"]) if score else None,
                "submitted_at": score["submitted_at"] if score else None,
                "note": score["note"] if score else None,
                "revealed": (p["id"], pp["position"]) in revealed_positions,
            }
            entries.append(record)
            if score is None:
                missing.append(
                    {
                        "participant_name": p["display_name"],
                        "position": pp["position"],
                        "blind_code": pp["blind_code"],
                        "formula_name": record["formula_name"],
                    }
                )
            else:
                (scores_blind if record["is_blind"] else scores_unblinded).append(record)
                bucket = by_formula.setdefault(
                    serve_formula_id,
                    {"formula_id": serve_formula_id, "formula_name": record["formula_name"],
                     "blind": [], "unblinded": []},
                )
                bucket["blind" if record["is_blind"] else "unblinded"].append(record["value"])
        per_participant.append(
            {
                "participant_name": p["display_name"],
                "unblinded": bool(p["unblinded_at"]),
                "entries": entries,
            }
        )

    formula_summary = []
    for bucket in by_formula.values():
        formula_summary.append(
            {
                "formula_id": bucket["formula_id"],
                "formula_name": bucket["formula_name"],
                "blind": {
                    "n": len(bucket["blind"]),
                    "mean": round(sum(bucket["blind"]) / len(bucket["blind"]), 4)
                    if bucket["blind"]
                    else None,
                },
                "unblinded": {
                    "n": len(bucket["unblinded"]),
                    "mean": round(sum(bucket["unblinded"]) / len(bucket["unblinded"]), 4)
                    if bucket["unblinded"]
                    else None,
                },
            }
        )
    return {
        "round_id": round_id,
        "name": r["name"],
        "ended_at": r["ended_at"],
        "summary_authorized_at": r["summary_authorized_at"],
        "scores_blind": scores_blind,
        "scores_unblinded": scores_unblinded,
        "missing": missing,
        "per_participant": per_participant,
        "by_formula": sorted(formula_summary, key=lambda x: x["formula_id"]),
    }


def get_active_plan_custodian(conn: sqlite3.Connection, round_id: str) -> dict:
    _round(conn, round_id)
    plan = _active_plan(conn, round_id)
    return _plan_with_positions(conn, plan["id"])


def get_blind_summary(conn: sqlite3.Connection, round_id: str) -> dict:
    """Host-facing progress summary: blind codes only, never formulas.

    Available throughout the round and after it ends; it never reveals cup
    content and never requires custodian authorisation.  The custodian's full
    summary is separate and gated on round end plus authorisation.
    """

    r = _round(conn, round_id)
    plan = conn.execute(
        "SELECT * FROM plans WHERE round_id=? AND status='active'", (round_id,)
    ).fetchone()
    participants = conn.execute(
        "SELECT * FROM participants WHERE round_id=? ORDER BY display_name", (round_id,)
    ).fetchall()
    rows = []
    for p in participants:
        positions = []
        if plan:
            for pp in conn.execute(
                "SELECT * FROM plan_positions WHERE plan_id=? AND participant_id=? ORDER BY position",
                (plan["id"], p["id"]),
            ).fetchall():
                score = conn.execute(
                    "SELECT value, is_blind, submitted_at FROM score_revisions "
                    "WHERE round_id=? AND participant_id=? AND position=? AND superseded_at IS NULL",
                    (round_id, p["id"], pp["position"]),
                ).fetchone()
                positions.append(
                    {
                        "position": pp["position"],
                        "blind_code": pp["blind_code"],
                        "score": score["value"] if score else None,
                        "is_blind": bool(score["is_blind"]) if score else None,
                        "submitted_at": score["submitted_at"] if score else None,
                    }
                )
        rows.append(
            {
                "participant_name": p["display_name"],
                "unblinded": bool(p["unblinded_at"]),
                "record_closed": bool(p["record_closed_at"]),
                "positions": positions,
            }
        )
    payload = {
        "round_id": round_id,
        "status": r["status"],
        "ended": r["status"] == "ended",
        "participants": rows,
    }
    _assert_no_formula_leak(payload, _round_formula_names(conn, round_id))
    return payload
