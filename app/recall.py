"""Inbound lots, prepared batches, seal provenance and recalls.

The studio's physical supply chain is recorded in three layers:

``inbound_lots``
    Raw material deliveries from a supplier.  A recall is always opened on one
    inbound lot.

``prepared_batches``
    A batch of one formula, mixed from any number of inbound lots and/or
    already-registered prepared batches.  The input list is immutable; a
    source that has been used can never be rewritten afterwards.

``cups.prepared_batch_id``
    The prepared batch actually used when a cup was sealed.  A cup sealed
    before this extension has no source evidence (NULL), and is never
    classified as confirmed-affected or confirmed-unrelated.

Opening a recall on an inbound lot computes the *transitive* closure of
derived batches, snapshots every physical cup filled from them (plus every
source-less cup, for manual review) and every actual hand-over of those cups.
The snapshot is taken inside the same write transaction that makes the recall
effective, so a concurrent delivery is ordered by the service: whichever
commits first wins.

While a recall is active, its products cannot be used to mix a new batch, to
seal a cup, to prepare (allocate) a cup or to confirm a delivery.  Lifting a
recall only stops that one recall's block; cups still in another active
recall's scope stay blocked, and a destroyed cup is never released again.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from .db import new_id, now, write_tx
from .errors import ApiError

ACTIVE = "active"
LIFTED = "lifted"
AFFECTED = "affected"
UNVERIFIED = "unverified_no_source"


# ---------------------------------------------------------------------------
# Tiny local helpers (this module deliberately does not import ``service`` so
# that ``service`` can import it without a cycle).
# ---------------------------------------------------------------------------


def _row(row: sqlite3.Row | None, what: str = "resource") -> sqlite3.Row:
    if row is None:
        raise ApiError(404, "not_found", f"{what.capitalize()} not found.")
    return row


def _formula_name(conn: sqlite3.Connection, formula_id: int) -> str:
    row = conn.execute("SELECT name FROM formulas WHERE id=?", (formula_id,)).fetchone()
    return row["name"] if row else ""


# ---------------------------------------------------------------------------
# Inbound lots
# ---------------------------------------------------------------------------


def register_inbound_lot(
    conn: sqlite3.Connection,
    lot_code: str,
    material_name: str,
    supplier: str | None,
    received_at: str | None,
    note: str | None,
    actor: str,
) -> dict:
    lot_code = lot_code.strip()
    material_name = material_name.strip()
    if not lot_code:
        raise ApiError(422, "validation_error", "Lot code must not be empty.")
    if not material_name:
        raise ApiError(422, "validation_error", "Material name must not be empty.")
    ts = now()
    with write_tx(conn):
        try:
            cur = conn.execute(
                "INSERT INTO inbound_lots(id, lot_code, material_name, supplier, received_at, "
                "note, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_id(),
                    lot_code,
                    material_name,
                    supplier.strip() if supplier else None,
                    received_at.strip() if received_at else ts,
                    note,
                    actor,
                    ts,
                ),
            )
        except sqlite3.IntegrityError:
            raise ApiError(409, "lot_exists", "An inbound lot with that code already exists.")
        row = conn.execute("SELECT * FROM inbound_lots WHERE rowid=?", (cur.lastrowid,)).fetchone()
    return _lot_public(conn, row)


def _lot_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    use = conn.execute(
        "SELECT COUNT(*) AS n FROM batch_inputs WHERE inbound_lot_id=?", (row["id"],)
    ).fetchone()["n"]
    active_recall = conn.execute(
        "SELECT recall_no FROM recalls WHERE inbound_lot_id=? AND status='active' "
        "ORDER BY created_at DESC LIMIT 1",
        (row["id"],),
    ).fetchone()
    return {
        "inbound_lot_id": row["id"],
        "lot_code": row["lot_code"],
        "material_name": row["material_name"],
        "supplier": row["supplier"],
        "received_at": row["received_at"],
        "note": row["note"],
        "created_at": row["created_at"],
        "used_by_batches": use,
        "active_recall_no": active_recall["recall_no"] if active_recall else None,
    }


def list_inbound_lots(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM inbound_lots ORDER BY received_at, lot_code"
    ).fetchall()
    return [_lot_public(conn, r) for r in rows]


def _lot(conn: sqlite3.Connection, inbound_lot_id: str) -> sqlite3.Row:
    return _row(
        conn.execute(
            "SELECT * FROM inbound_lots WHERE id=?", (inbound_lot_id,)
        ).fetchone(),
        "inbound lot",
    )


# ---------------------------------------------------------------------------
# Blocking checks (single source of truth for "is this still usable?")
# ---------------------------------------------------------------------------


def lot_blocking_recall(conn: sqlite3.Connection, inbound_lot_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM recalls WHERE inbound_lot_id=? AND status='active' "
        "ORDER BY created_at LIMIT 1",
        (inbound_lot_id,),
    ).fetchone()


def batch_blocking_recall(conn: sqlite3.Connection, batch_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT r.* FROM recalls r JOIN recall_batches rb ON rb.recall_id=r.id "
        "WHERE rb.batch_id=? AND r.status='active' ORDER BY r.created_at LIMIT 1",
        (batch_id,),
    ).fetchone()


def cup_blocking_recall(conn: sqlite3.Connection, cup_id: int) -> sqlite3.Row | None:
    """The first active recall that stops this physical cup.

    A cup is stopped when the recall snapshotted it as *affected*, or (defence
    in depth) when its prepared batch descends from the recalled lot.  A
    source-less cup is only a manual-review item and is deliberately **not**
    blocked here.
    """

    return conn.execute(
        "SELECT r.* FROM recalls r WHERE r.status='active' AND ("
        "  EXISTS (SELECT 1 FROM recall_cups rc WHERE rc.recall_id=r.id "
        "          AND rc.cup_id=? AND rc.classification='affected')"
        "  OR EXISTS (SELECT 1 FROM recall_batches rb JOIN cups c "
        "             ON c.prepared_batch_id=rb.batch_id "
        "             WHERE rb.recall_id=r.id AND c.id=?)"
        ") ORDER BY r.created_at LIMIT 1",
        (cup_id, cup_id),
    ).fetchone()


def find_safe_sealed_cup(
    conn: sqlite3.Connection,
    formula_id: int,
    *,
    exclude_cup_id: int | None = None,
    require_source_verified: bool = False,
) -> sqlite3.Row | None:
    """An unused, undestroyed sealed cup of this formula that no active recall
    stops.

    Used for preparation, replacement and recall swaps.  ``require_source_verified``
    is set for recall swaps: a cup with no source evidence is not a *confirmed*
    safe cup, so it is never handed out as a recall replacement (normal
    pre-existing business keeps its legacy behaviour).
    """

    return conn.execute(
        "SELECT c.* FROM cups c "
        "WHERE c.formula_id=? AND c.status='sealed' AND c.destroyed_at IS NULL "
        "  AND (? IS NULL OR c.id != ?) "
        "  AND (? = 0 OR c.prepared_batch_id IS NOT NULL) "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM recall_cups rc JOIN recalls r ON r.id=rc.recall_id "
        "    WHERE rc.cup_id=c.id AND rc.classification='affected' AND r.status='active') "
        "  AND NOT EXISTS ("
        "    SELECT 1 FROM recall_batches rb JOIN recalls r ON r.id=rb.recall_id "
        "    WHERE rb.batch_id=c.prepared_batch_id AND r.status='active') "
        "ORDER BY c.id LIMIT 1",
        (
            formula_id,
            exclude_cup_id,
            exclude_cup_id,
            1 if require_source_verified else 0,
        ),
    ).fetchone()


# ---------------------------------------------------------------------------
# Prepared batches
# ---------------------------------------------------------------------------


def register_prepared_batch(
    conn: sqlite3.Connection,
    batch_code: str,
    formula_id: int,
    inputs: Sequence[Any],
    note: str | None,
    actor: str,
) -> dict:
    """Register a prepared batch from inbound lots and/or prepared batches.

    The whole input list is validated and frozen.  Any source touched by an
    active recall makes the mixing operation itself illegal.
    """

    batch_code = batch_code.strip()
    if not batch_code:
        raise ApiError(422, "validation_error", "Batch code must not be empty.")
    seen: set[tuple[str, str]] = set()
    normalised: list[dict] = []
    for item in inputs:
        kind = item.kind
        ref = item.id.strip()
        if not ref:
            raise ApiError(422, "validation_error", "An input id must not be empty.")
        key = (kind, ref)
        if key in seen:
            raise ApiError(
                422, "duplicate_input", "The same source is listed twice in this batch."
            )
        seen.add(key)
        normalised.append({"kind": kind, "id": ref, "quantity": item.quantity})
    with write_tx(conn):
        if conn.execute("SELECT 1 FROM formulas WHERE id=?", (formula_id,)).fetchone() is None:
            raise ApiError(404, "formula_not_found", "Unknown formula id.")
        for item in normalised:
            if item["kind"] == "inbound":
                lot = conn.execute(
                    "SELECT * FROM inbound_lots WHERE id=?", (item["id"],)
                ).fetchone()
                if lot is None:
                    raise ApiError(
                        404, "inbound_lot_not_found", "An inbound lot in the input list is unknown."
                    )
                recall = lot_blocking_recall(conn, lot["id"])
                if recall is not None:
                    raise ApiError(
                        409,
                        "source_recalled",
                        "An inbound lot in the input list is under an active recall; "
                        "it cannot be used to mix a new batch.",
                        {"recall_no": recall["recall_no"]},
                    )
            else:
                source = conn.execute(
                    "SELECT * FROM prepared_batches WHERE id=?", (item["id"],)
                ).fetchone()
                if source is None:
                    raise ApiError(
                        404,
                        "prepared_batch_not_found",
                        "A prepared batch in the input list is unknown.",
                    )
                recall = batch_blocking_recall(conn, source["id"])
                if recall is not None:
                    raise ApiError(
                        409,
                        "source_recalled",
                        "A prepared batch in the input list is under an active recall; "
                        "it cannot be used to mix a new batch.",
                        {"recall_no": recall["recall_no"]},
                    )
        ts = now()
        batch_id = new_id()
        try:
            conn.execute(
                "INSERT INTO prepared_batches(id, batch_code, formula_id, note, created_by, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (batch_id, batch_code, formula_id, note, actor, ts),
            )
        except sqlite3.IntegrityError:
            raise ApiError(409, "batch_exists", "A prepared batch with that code already exists.")
        for item in normalised:
            conn.execute(
                "INSERT INTO batch_inputs(batch_id, kind, inbound_lot_id, source_batch_id, "
                "quantity, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    item["kind"],
                    item["id"] if item["kind"] == "inbound" else None,
                    item["id"] if item["kind"] == "prepared" else None,
                    item["quantity"],
                    ts,
                ),
            )
    return get_prepared_batch(conn, batch_id)


def _batch_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    inputs = []
    for item in conn.execute(
        "SELECT * FROM batch_inputs WHERE batch_id=? ORDER BY id", (row["id"],)
    ).fetchall():
        if item["kind"] == "inbound":
            ref = conn.execute(
                "SELECT lot_code, material_name FROM inbound_lots WHERE id=?",
                (item["inbound_lot_id"],),
            ).fetchone()
            inputs.append(
                {
                    "kind": "inbound",
                    "inbound_lot_id": item["inbound_lot_id"],
                    "lot_code": ref["lot_code"] if ref else None,
                    "material_name": ref["material_name"] if ref else None,
                    "quantity": item["quantity"],
                }
            )
        else:
            ref = conn.execute(
                "SELECT batch_code FROM prepared_batches WHERE id=?",
                (item["source_batch_id"],),
            ).fetchone()
            inputs.append(
                {
                    "kind": "prepared",
                    "source_batch_id": item["source_batch_id"],
                    "batch_code": ref["batch_code"] if ref else None,
                    "quantity": item["quantity"],
                }
            )
    blocked = batch_blocking_recall(conn, row["id"])
    return {
        "prepared_batch_id": row["id"],
        "batch_code": row["batch_code"],
        "formula_id": row["formula_id"],
        "formula_name": _formula_name(conn, row["formula_id"]),
        "note": row["note"],
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "inputs": inputs,
        "blocked_by_recall_no": blocked["recall_no"] if blocked else None,
    }


def get_prepared_batch(conn: sqlite3.Connection, batch_id: str) -> dict:
    row = _row(
        conn.execute("SELECT * FROM prepared_batches WHERE id=?", (batch_id,)).fetchone(),
        "prepared batch",
    )
    return _batch_public(conn, row)


def list_prepared_batches(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM prepared_batches ORDER BY created_at, batch_code"
    ).fetchall()
    return [_batch_public(conn, r) for r in rows]


def sealable_batch(
    conn: sqlite3.Connection, prepared_batch_id: str, formula_id: int
) -> sqlite3.Row:
    """Validate the batch a cup is being sealed from.

    The cup's formula must be the batch's formula, and the batch (or any
    ancestor) must not be stopped by an active recall.
    """

    batch = _row(
        conn.execute(
            "SELECT * FROM prepared_batches WHERE id=?", (prepared_batch_id,)
        ).fetchone(),
        "prepared batch",
    )
    if int(batch["formula_id"]) != int(formula_id):
        raise ApiError(
            422,
            "batch_formula_mismatch",
            "The cup's formula does not match the formula of the prepared batch.",
        )
    recall = batch_blocking_recall(conn, batch["id"])
    if recall is not None:
        raise ApiError(
            409,
            "batch_recalled",
            "This prepared batch is under an active recall and cannot be used to seal a cup.",
            {"recall_no": recall["recall_no"]},
        )
    return batch


# ---------------------------------------------------------------------------
# Recall creation
# ---------------------------------------------------------------------------


def _next_recall_no(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT COUNT(*) AS n FROM recalls").fetchone()
    n = int(row["n"]) + 1
    while True:
        candidate = f"R-{n:06d}"
        clash = conn.execute(
            "SELECT 1 FROM recalls WHERE recall_no=?", (candidate,)
        ).fetchone()
        if clash is None:
            return candidate
        n += 1


def _derived_batches(
    conn: sqlite3.Connection, inbound_lot_id: str
) -> dict[str, int]:
    """Transitive closure of batches derived from one inbound lot.

    BFS gives each batch its minimum derivation depth: direct mixes are depth
    1, a batch mixed from another derived batch is depth 2, and so on.
    """

    frontier = [
        r["batch_id"]
        for r in conn.execute(
            "SELECT DISTINCT batch_id FROM batch_inputs WHERE inbound_lot_id=?",
            (inbound_lot_id,),
        ).fetchall()
    ]
    depths: dict[str, int] = {}
    depth = 1
    while frontier:
        next_frontier: list[str] = []
        for batch_id in frontier:
            if batch_id in depths:
                continue
            depths[batch_id] = depth
            next_frontier.extend(
                r["batch_id"]
                for r in conn.execute(
                    "SELECT DISTINCT batch_id FROM batch_inputs WHERE source_batch_id=?",
                    (batch_id,),
                ).fetchall()
            )
        frontier = next_frontier
        depth += 1
    return depths


def create_recall(
    conn: sqlite3.Connection,
    inbound_lot_id: str,
    reason: str | None,
    actor: str,
) -> dict:
    """Open a recall on one inbound lot.

    Effective immediately and atomically: the scope and contact snapshot are
    written in the same transaction.  A second active recall for the same lot
    is refused; after a lift, a fresh recall (with its own number) is allowed.
    """

    with write_tx(conn):
        lot = _lot(conn, inbound_lot_id)
        existing = lot_blocking_recall(conn, lot["id"])
        if existing is not None:
            raise ApiError(
                409,
                "recall_already_active",
                "This inbound lot already has an active recall.",
                {"recall_no": existing["recall_no"]},
            )
        recall_id = new_id()
        recall_no = _next_recall_no(conn)
        ts = now()
        conn.execute(
            "INSERT INTO recalls(id, recall_no, inbound_lot_id, status, reason, created_by, "
            "created_at, snapshot_at) VALUES (?, ?, ?, 'active', ?, ?, ?, ?)",
            (recall_id, recall_no, lot["id"], reason, actor, ts, ts),
        )
        depths = _derived_batches(conn, lot["id"])
        for batch_id, depth in sorted(depths.items()):
            conn.execute(
                "INSERT INTO recall_batches(recall_id, batch_id, depth) VALUES (?, ?, ?)",
                (recall_id, batch_id, depth),
            )
        # Every physical cup whose material descends from the lot is in scope,
        # even one already destroyed (the material is gone, but audit must
        # still be able to find it from every recall that hit it).  The
        # unverified list is every cup sealed without source evidence -- these
        # are exactly the cups the requirement says must never be classified as
        # affected or unrelated.
        cup_rows: list[tuple[sqlite3.Row, str]] = []
        if depths:
            marks = ",".join("?" for _ in depths)
            for cup in conn.execute(
                f"SELECT * FROM cups WHERE prepared_batch_id IN ({marks}) ORDER BY id",
                list(depths),
            ).fetchall():
                cup_rows.append((cup, AFFECTED))
        for cup in conn.execute(
            "SELECT * FROM cups WHERE prepared_batch_id IS NULL ORDER BY id"
        ).fetchall():
            cup_rows.append((cup, UNVERIFIED))

        for cup, classification in cup_rows:
            conn.execute(
                "INSERT INTO recall_cups(recall_id, cup_id, classification, cup_serial, "
                "prepared_batch_id, cup_status_at_snapshot, destroyed_at_snapshot) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    recall_id,
                    cup["id"],
                    classification,
                    cup["serial"],
                    cup["prepared_batch_id"],
                    cup["status"],
                    cup["destroyed_at"],
                ),
            )
            _snapshot_contacts(conn, recall_id, cup["id"], cup["serial"], classification, ts)
    return get_recall(conn, recall_no)


def _snapshot_contacts(
    conn: sqlite3.Connection,
    recall_id: str,
    cup_id: int,
    cup_serial: str,
    classification: str,
    ts: str,
) -> None:
    """One row per actual hand-over of a cup.

    Returned cups and hand-overs from ended rounds stay in this history.  Two
    servings of the same cup (or two different cups given to the same person)
    are separate rows, so the contact list never merges distinct physical
    items.
    """

    for serving in conn.execute(
        "SELECT * FROM servings WHERE cup_id=? ORDER BY started_at", (cup_id,)
    ).fetchall():
        plan_row = conn.execute(
            "SELECT blind_code FROM plan_positions WHERE round_id=? AND participant_id=? "
            "AND position=? ORDER BY rowid DESC LIMIT 1",
            (serving["round_id"], serving["participant_id"], serving["position"]),
        ).fetchone()
        conn.execute(
            "INSERT INTO recall_contacts(id, recall_id, cup_id, serving_id, round_id, "
            "participant_id, position, blind_code, cup_serial, handed_at, "
            "returned_at_snapshot, classification, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                new_id(),
                recall_id,
                cup_id,
                serving["id"],
                serving["round_id"],
                serving["participant_id"],
                serving["position"],
                plan_row["blind_code"] if plan_row else None,
                cup_serial,
                serving["started_at"],
                serving["returned_at"],
                classification,
                ts,
            ),
        )


# ---------------------------------------------------------------------------
# Recall queries
# ---------------------------------------------------------------------------


def _recall_by_no(conn: sqlite3.Connection, recall_no: str) -> sqlite3.Row:
    return _row(
        conn.execute("SELECT * FROM recalls WHERE recall_no=?", (recall_no,)).fetchone(),
        "recall",
    )


def _cup_current(conn: sqlite3.Connection, cup: sqlite3.Row) -> dict:
    if cup["destroyed_at"]:
        return {"location": "destroyed", "holder": None}
    serving = conn.execute(
        "SELECT s.*, p.display_name FROM servings s "
        "JOIN participants p ON p.id=s.participant_id "
        "WHERE s.cup_id=? AND s.active=1",
        (cup["id"],),
    ).fetchone()
    if serving is not None:
        return {
            "location": "with_participant",
            "holder": {
                "participant_id": serving["participant_id"],
                "display_name": serving["display_name"],
                "round_id": serving["round_id"],
                "position": serving["position"],
            },
        }
    if cup["status"] in ("returned", "delivered"):
        return {"location": "returned", "holder": None}
    return {"location": "studio", "holder": None}


def _destruction_for(conn: sqlite3.Connection, cup_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT d.*, r.recall_no FROM cup_destroyals d JOIN recalls r ON r.id=d.recall_id "
        "WHERE d.cup_id=?",
        (cup_id,),
    ).fetchone()


def get_recall(conn: sqlite3.Connection, recall_no: str) -> dict:
    recall = _recall_by_no(conn, recall_no)
    lot = conn.execute(
        "SELECT * FROM inbound_lots WHERE id=?", (recall["inbound_lot_id"],)
    ).fetchone()
    batches = conn.execute(
        "SELECT rb.depth, pb.* FROM recall_batches rb "
        "JOIN prepared_batches pb ON pb.id=rb.batch_id WHERE rb.recall_id=? "
        "ORDER BY rb.depth, pb.created_at",
        (recall["id"],),
    ).fetchall()
    cup_rows = conn.execute(
        "SELECT rc.*, c.status AS current_status, c.destroyed_at AS current_destroyed_at "
        "FROM recall_cups rc JOIN cups c ON c.id=rc.cup_id "
        "WHERE rc.recall_id=? ORDER BY rc.cup_serial",
        (recall["id"],),
    ).fetchall()

    cups: list[dict] = []
    progress = {
        "affected_total": 0,
        "affected_destroyed": 0,
        "affected_outstanding": 0,
        "affected_with_participant": 0,
        "affected_in_studio": 0,
        "unverified_total": 0,
        "unverified_destroyed": 0,
        "unverified_in_studio": 0,
        "unverified_with_participant": 0,
    }
    for rc in cup_rows:
        cup = conn.execute("SELECT * FROM cups WHERE id=?", (rc["cup_id"],)).fetchone()
        current = _cup_current(conn, cup)
        destruction = _destruction_for(conn, cup["id"])
        entry = {
            "cup_id": cup["id"],
            "cup_serial": cup["serial"],
            "classification": rc["classification"],
            "formula_id": cup["formula_id"],
            "formula_name": _formula_name(conn, cup["formula_id"]),
            "prepared_batch_id": cup["prepared_batch_id"],
            "prepared_batch_code": (
                conn.execute(
                    "SELECT batch_code FROM prepared_batches WHERE id=?",
                    (cup["prepared_batch_id"],),
                ).fetchone()["batch_code"]
                if cup["prepared_batch_id"]
                else None
            ),
            "status_at_snapshot": rc["cup_status_at_snapshot"],
            "current_location": current["location"],
            "current_holder": current["holder"],
            "destroyed": destruction is not None,
            "destroyed_at": destruction["destroyed_at"] if destruction else None,
            "destroyed_by": destruction["destroyed_by"] if destruction else None,
            "destroyed_location": destruction["location"] if destruction else None,
            "destruction_recall_no": destruction["recall_no"] if destruction else None,
        }
        cups.append(entry)
        if rc["classification"] == AFFECTED:
            progress["affected_total"] += 1
            if destruction is not None:
                progress["affected_destroyed"] += 1
            else:
                progress["affected_outstanding"] += 1
                if current["location"] == "with_participant":
                    progress["affected_with_participant"] += 1
                elif current["location"] == "studio":
                    progress["affected_in_studio"] += 1
        else:
            progress["unverified_total"] += 1
            if destruction is not None:
                progress["unverified_destroyed"] += 1
            elif current["location"] == "studio":
                progress["unverified_in_studio"] += 1
            elif current["location"] == "with_participant":
                progress["unverified_with_participant"] += 1

    contacts = _contacts(conn, recall["id"])
    return {
        "recall_no": recall["recall_no"],
        "status": recall["status"],
        "reason": recall["reason"],
        "created_by": recall["created_by"],
        "created_at": recall["created_at"],
        "snapshot_at": recall["snapshot_at"],
        "lifted_by": recall["lifted_by"],
        "lifted_at": recall["lifted_at"],
        "lift_reason": recall["lift_reason"],
        "inbound_lot": {
            "inbound_lot_id": lot["id"],
            "lot_code": lot["lot_code"],
            "material_name": lot["material_name"],
            "supplier": lot["supplier"],
            "received_at": lot["received_at"],
        },
        "derived_batches": [
            {
                "prepared_batch_id": b["id"],
                "batch_code": b["batch_code"],
                "depth": b["depth"],
                "formula_id": b["formula_id"],
                "formula_name": _formula_name(conn, b["formula_id"]),
            }
            for b in batches
        ],
        "physical_disposal": cups,
        "affected_cups": [c for c in cups if c["classification"] == AFFECTED],
        "unverified_cups": [c for c in cups if c["classification"] == UNVERIFIED],
        "contacts": contacts["all"],
        "affected_contacts": contacts["affected"],
        "unverified_contacts": contacts["unverified"],
        "progress": progress,
    }


def _contacts(conn: sqlite3.Connection, recall_id: str) -> dict:
    rows = conn.execute(
        "SELECT rc.*, p.display_name, r.name AS round_name, "
        "  EXISTS (SELECT 1 FROM servings s WHERE s.id=rc.serving_id AND s.active=1) "
        "  AS currently_in_hand "
        "FROM recall_contacts rc "
        "JOIN participants p ON p.id=rc.participant_id "
        "JOIN rounds r ON r.id=rc.round_id "
        "WHERE rc.recall_id=? ORDER BY rc.handed_at, rc.cup_serial",
        (recall_id,),
    ).fetchall()
    all_rows = []
    affected = []
    unverified = []
    for row in rows:
        entry = {
            "contact_id": row["id"],
            "classification": row["classification"],
            "participant_id": row["participant_id"],
            "display_name": row["display_name"],
            "round_id": row["round_id"],
            "round_name": row["round_name"],
            "position": row["position"],
            "blind_code": row["blind_code"],
            "cup_serial": row["cup_serial"],
            "handed_at": row["handed_at"],
            "returned_at_snapshot": row["returned_at_snapshot"],
            "currently_in_hand": bool(row["currently_in_hand"]),
        }
        all_rows.append(entry)
        (affected if row["classification"] == AFFECTED else unverified).append(entry)
    return {"all": all_rows, "affected": affected, "unverified": unverified}


def list_recalls(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM recalls ORDER BY created_at DESC").fetchall()
    out = []
    for recall in rows:
        lot = conn.execute(
            "SELECT * FROM inbound_lots WHERE id=?", (recall["inbound_lot_id"],)
        ).fetchone()
        cups = conn.execute(
            "SELECT classification, COUNT(*) AS n FROM recall_cups WHERE recall_id=? "
            "GROUP BY classification",
            (recall["id"],),
        ).fetchall()
        counts = {r["classification"]: r["n"] for r in cups}
        destroyed = conn.execute(
            "SELECT COUNT(*) AS n FROM recall_cups rc JOIN cup_destroyals d "
            "ON d.cup_id=rc.cup_id WHERE rc.recall_id=? AND rc.classification='affected'",
            (recall["id"],),
        ).fetchone()["n"]
        contacts = conn.execute(
            "SELECT COUNT(*) AS n FROM recall_contacts WHERE recall_id=?",
            (recall["id"],),
        ).fetchone()["n"]
        out.append(
            {
                "recall_no": recall["recall_no"],
                "status": recall["status"],
                "reason": recall["reason"],
                "created_at": recall["created_at"],
                "lifted_at": recall["lifted_at"],
                "lot_code": lot["lot_code"] if lot else None,
                "material_name": lot["material_name"] if lot else None,
                "affected_cups": counts.get(AFFECTED, 0),
                "affected_cups_destroyed": destroyed,
                "unverified_cups": counts.get(UNVERIFIED, 0),
                "contacts": contacts,
            }
        )
    return out


# ---------------------------------------------------------------------------
# Lift and destruction
# ---------------------------------------------------------------------------


def lift_recall(
    conn: sqlite3.Connection, recall_no: str, reason: str | None, actor: str
) -> dict:
    """Lift this recall's stop order.

    Only this recall's block disappears.  A cup still in another active
    recall's scope remains stopped by that recall, and destruction records are
    untouched.  All hand-over, score and disposal history is preserved.
    """

    with write_tx(conn):
        recall = _recall_by_no(conn, recall_no)
        if recall["status"] == LIFTED:
            return {**get_recall(conn, recall_no), "already_lifted": True}
        conn.execute(
            "UPDATE recalls SET status='lifted', lifted_by=?, lifted_at=?, lift_reason=? "
            "WHERE id=?",
            (actor, now(), reason, recall["id"]),
        )
    return {**get_recall(conn, recall_no), "already_lifted": False}


def destroy_cup(
    conn: sqlite3.Connection,
    recall_no: str,
    cup_serial: str,
    location: str | None,
    note: str | None,
    actor: str,
) -> dict:
    """Register the physical destruction of one affected cup.

    Allowed only for a cup the recall snapshot classified as *affected*, and
    only while it is not currently in a participant's hands.  A cup hit by
    several recalls is destroyed exactly once: a second attempt reports the
    original destruction instead of creating another one.  Destruction never
    touches servings, scores or the recall snapshot.
    """

    cup_serial = cup_serial.strip().upper()
    with write_tx(conn):
        recall = _recall_by_no(conn, recall_no)
        cup = _row(
            conn.execute("SELECT * FROM cups WHERE serial=?", (cup_serial,)).fetchone(),
            "cup",
        )
        scope = conn.execute(
            "SELECT * FROM recall_cups WHERE recall_id=? AND cup_id=?",
            (recall["id"], cup["id"]),
        ).fetchone()
        if scope is None:
            raise ApiError(
                409,
                "cup_not_in_recall_scope",
                "This cup is not part of that recall's physical scope.",
            )
        if scope["classification"] != AFFECTED:
            raise ApiError(
                409,
                "cup_not_confirmed_affected",
                "This cup has no source evidence and is only a manual-review item; "
                "it cannot be registered as a confirmed affected cup.",
            )
        existing = _destruction_for(conn, cup["id"])
        if existing is not None:
            return {
                "recall_no": recall_no,
                "cup_serial": cup["serial"],
                "destroyed": True,
                "already_destroyed": True,
                "destroyed_at": existing["destroyed_at"],
                "destroyed_by": existing["destroyed_by"],
                "location": existing["location"],
                "destruction_recall_no": existing["recall_no"],
            }
        held = conn.execute(
            "SELECT 1 FROM servings WHERE cup_id=? AND active=1", (cup["id"],)
        ).fetchone()
        if held is not None:
            raise ApiError(
                409,
                "cup_in_participant_hands",
                "This cup is still with a participant; record its return first.",
            )
        derived_location = location or (
            "returned" if cup["status"] in ("returned", "delivered") else "studio"
        )
        ts = now()
        conn.execute(
            "UPDATE allocations SET status='void', voided_at=?, void_reason='destroyed' "
            "WHERE cup_id=? AND status='allocated'",
            (ts, cup["id"]),
        )
        conn.execute(
            "UPDATE cups SET status='void', destroyed_at=?, destroyed_by=?, "
            "destroyed_recall_id=? WHERE id=?",
            (ts, actor, recall["id"], cup["id"]),
        )
        conn.execute(
            "INSERT INTO cup_destroyals(cup_id, recall_id, destroyed_at, destroyed_by, "
            "location, note) VALUES (?, ?, ?, ?, ?, ?)",
            (cup["id"], recall["id"], ts, actor, derived_location, note),
        )
    return {
        "recall_no": recall_no,
        "cup_serial": cup["serial"],
        "destroyed": True,
        "already_destroyed": False,
        "destroyed_at": ts,
        "destroyed_by": actor,
        "location": derived_location,
        "destruction_recall_no": recall_no,
    }


# ---------------------------------------------------------------------------
# Host-facing recall work list (blind: no lot, batch or formula anywhere)
# ---------------------------------------------------------------------------


def _host_items(conn: sqlite3.Connection, round_id: str | None = None) -> list[dict]:
    """Cups the host must retrieve from a participant or swap out.

    Only cup serials, blind codes and positions are exposed: the request is
    operational, and the host is never told which lot, batch or formula is
    behind it.
    """

    recall_rows = conn.execute(
        "SELECT id, recall_no FROM recalls WHERE status='active' ORDER BY created_at"
    ).fetchall()
    items: dict[int, dict] = {}
    for recall in recall_rows:
        cup_ids = [
            r["cup_id"]
            for r in conn.execute(
                "SELECT cup_id FROM recall_cups WHERE recall_id=? "
                "AND classification='affected' ORDER BY cup_serial",
                (recall["id"],),
            ).fetchall()
        ]
        for cup_id in cup_ids:
            cup = conn.execute("SELECT * FROM cups WHERE id=?", (cup_id,)).fetchone()
            if cup is None or cup["destroyed_at"]:
                continue
            serving = conn.execute(
                "SELECT * FROM servings WHERE cup_id=? AND active=1", (cup_id,)
            ).fetchone()
            if serving is not None:
                if round_id and serving["round_id"] != round_id:
                    continue
                entry = _host_item_entry(conn, cup, serving, "retrieve")
            else:
                alloc = conn.execute(
                    "SELECT * FROM allocations WHERE cup_id=? AND status='allocated'",
                    (cup_id,),
                ).fetchone()
                if alloc is None:
                    continue
                # A ready cup in an ended round can no longer be delivered or
                # swapped; it is already in the studio and the custodian's
                # physical list covers it.
                round_row = conn.execute(
                    "SELECT status FROM rounds WHERE id=?", (alloc["round_id"],)
                ).fetchone()
                if round_row is None or round_row["status"] == "ended":
                    continue
                if round_id and alloc["round_id"] != round_id:
                    continue
                serving = {
                    "round_id": alloc["round_id"],
                    "participant_id": alloc["participant_id"],
                    "position": alloc["position"],
                }
                entry = _host_item_entry(conn, cup, serving, "swap")
            # A cup hit by several active recalls appears once: the retrieval
            # task is the same physical item.
            items.setdefault(cup_id, entry)
    return sorted(
        items.values(),
        key=lambda item: (item["round_id"], item["display_name"], item["position"]),
    )


def _host_item_entry(
    conn: sqlite3.Connection, cup: sqlite3.Row, serving: Any, action: str
) -> dict:
    participant = conn.execute(
        "SELECT display_name FROM participants WHERE id=?",
        (serving["participant_id"],),
    ).fetchone()
    plan_row = conn.execute(
        "SELECT blind_code FROM plan_positions WHERE round_id=? AND participant_id=? "
        "AND position=? ORDER BY rowid DESC LIMIT 1",
        (serving["round_id"], serving["participant_id"], serving["position"]),
    ).fetchone()
    return {
        "round_id": serving["round_id"],
        "participant_id": serving["participant_id"],
        "display_name": participant["display_name"] if participant else None,
        "position": serving["position"],
        "blind_code": plan_row["blind_code"] if plan_row else None,
        "cup_serial": cup["serial"],
        "action": action,
    }


def host_recall_items(
    conn: sqlite3.Connection, round_id: str | None = None
) -> list[dict]:
    items = _host_items(conn, round_id)
    for item in items:
        # Defence in depth: the host payload carries no formula field and no
        # formula name, and the explicit key check below would catch a mistake.
        for key in item:
            if "formula" in key.lower() or "batch" in key.lower() or "lot" in key.lower():
                raise ApiError(500, "internal_error", "Internal error while preparing response.")
    return items
