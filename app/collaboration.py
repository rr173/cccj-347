"""External-research collaborations: registration, consent, status.

A collaboration binds one *ended, summary-authorised* round to one partner
organisation.  The custodian registers it; participants then consent or
withdraw individually.  Summary authorisation is a precondition for
registration, never a substitute for consent: no score leaves the studio
until the participant themselves consents.

What is shared on consent: the participant's final *blind* scores of that
round, reduced to (collaboration-scoped pseudonym, formula number, value).
Names, notes, blind codes, cup serials and non-blind scores never leave the
studio.  Pseudonyms are random per collaboration — stable inside it, not
linkable across collaborations.

Every accepted intent is persisted (``consent_ops``) and queued
(``delivery_outbox``) inside the same transaction, before any network
attempt; ``app.delivery`` pushes the queue to the partner over HTTP.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from typing import Any

from .db import new_id, now, write_tx
from .errors import ApiError
from .service import _round, _row

# Domain vocabulary (participant-facing) -> wire vocabulary (partner-facing).
OP_TO_MESSAGE = {"consent": "share", "withdraw": "erase"}
OP_TO_STATE = {"consent": "shared", "withdraw": "erased"}


# ---------------------------------------------------------------------------
# Partners (custodian-managed)
# ---------------------------------------------------------------------------


def create_partner(
    conn: sqlite3.Connection, name: str, base_url: str, delivery_token: str
) -> dict:
    name = name.strip()
    base_url = base_url.strip().rstrip("/")
    if not name:
        raise ApiError(422, "validation_error", "Partner name must not be empty.")
    if not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise ApiError(422, "validation_error", "Partner base URL must be http(s).")
    if not delivery_token:
        raise ApiError(422, "validation_error", "A delivery token is required.")
    with write_tx(conn):
        try:
            cur = conn.execute(
                "INSERT INTO partners(id, name, base_url, delivery_token, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (new_id(), name, base_url, delivery_token, now()),
            )
        except sqlite3.IntegrityError:
            raise ApiError(409, "partner_exists", "A partner with that name already exists.")
        row = conn.execute(
            "SELECT * FROM partners WHERE rowid = ?", (cur.lastrowid,)
        ).fetchone()
    return _partner_public(row)


def _partner_public(row: sqlite3.Row) -> dict:
    # The delivery token is an outbound secret; never echo it back.
    return {
        "partner_id": row["id"],
        "name": row["name"],
        "base_url": row["base_url"],
        "created_at": row["created_at"],
    }


def list_partners(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM partners ORDER BY name").fetchall()
    return [_partner_public(r) for r in rows]


# ---------------------------------------------------------------------------
# Collaboration registration
# ---------------------------------------------------------------------------


def _collaboration(conn: sqlite3.Connection, collaboration_id: str) -> sqlite3.Row:
    return _row(
        conn.execute(
            "SELECT * FROM collaborations WHERE id = ?", (collaboration_id,)
        ).fetchone(),
        "collaboration",
    )


def _new_pseudonym(conn: sqlite3.Connection, collaboration_id: str) -> str:
    for _ in range(64):
        pseudonym = "S-" + secrets.token_hex(8).upper()
        clash = conn.execute(
            "SELECT 1 FROM collaboration_participants WHERE collaboration_id=? AND pseudonym=?",
            (collaboration_id, pseudonym),
        ).fetchone()
        if clash is None:
            return pseudonym
    raise ApiError(500, "internal_error", "Could not allocate a unique pseudonym.")


def create_collaboration(
    conn: sqlite3.Connection, round_id: str, partner_id: str, label: str, actor: str
) -> dict:
    """Register an ended, summary-authorised round to a partner.

    This creates the collaboration shell and per-participant pseudonyms only.
    It deliberately creates *no* consent and delivers *no* scores: the round's
    summary authorisation covers the studio-internal aggregate, not any
    individual's data.
    """

    label = label.strip()
    if not label:
        raise ApiError(422, "validation_error", "Collaboration label must not be empty.")
    with write_tx(conn):
        r = _round(conn, round_id)
        if r["status"] != "ended":
            raise ApiError(
                409,
                "round_not_ended",
                "Only an ended round can be registered for a collaboration.",
            )
        if not r["summary_authorized_at"]:
            raise ApiError(
                409,
                "summary_not_authorized",
                "The round summary must be authorised before registration.",
            )
        partner = _row(
            conn.execute("SELECT * FROM partners WHERE id = ?", (partner_id,)).fetchone(),
            "partner",
        )
        existing = conn.execute(
            "SELECT 1 FROM collaborations WHERE round_id=? AND partner_id=?",
            (round_id, partner_id),
        ).fetchone()
        if existing:
            raise ApiError(
                409,
                "collaboration_exists",
                "This round is already registered to this partner.",
            )
        ts = now()
        collaboration_id = new_id()
        conn.execute(
            "INSERT INTO collaborations(id, round_id, partner_id, label, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (collaboration_id, round_id, partner_id, label, actor, ts),
        )
        participants = conn.execute(
            "SELECT * FROM participants WHERE round_id=? ORDER BY display_name", (round_id,)
        ).fetchall()
        for p in participants:
            conn.execute(
                "INSERT INTO collaboration_participants(collaboration_id, participant_id, "
                "pseudonym, created_at) VALUES (?, ?, ?, ?)",
                (collaboration_id, p["id"], _new_pseudonym(conn, collaboration_id), ts),
            )
        message = {
            "type": "collaboration_announced",
            "message_id": f"announce-{collaboration_id}",
            "collaboration_id": collaboration_id,
            "label": label,
        }
        conn.execute(
            "INSERT INTO delivery_outbox(collaboration_id, kind, ref_id, message_json, created_at) "
            "VALUES (?, 'announce', NULL, ?, ?)",
            (collaboration_id, json.dumps(message), ts),
        )
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, 'collaboration_registered', ?, 'custodian', ?)",
            (round_id, f"partner {partner['name']}", ts),
        )
    return get_collaboration_custodian(conn, collaboration_id)


# ---------------------------------------------------------------------------
# Consent / withdrawal acceptance
# ---------------------------------------------------------------------------


def participant_for_token(conn: sqlite3.Connection, token_id: int) -> sqlite3.Row:
    """A participant token binds to exactly one participant (one round)."""

    row = conn.execute(
        "SELECT * FROM participants WHERE token_id = ?", (token_id,)
    ).fetchone()
    if row is None:
        raise ApiError(404, "not_found", "No participant is bound to this token.")
    return row


def _final_blind_scores(
    conn: sqlite3.Connection, round_id: str, participant_id: str
) -> list[dict]:
    """The participant's final blind scores of the round: current revisions
    only, blind only, reduced to (formula number, value)."""

    rows = conn.execute(
        "SELECT formula_id, value FROM score_revisions "
        "WHERE round_id=? AND participant_id=? AND superseded_at IS NULL AND is_blind=1 "
        "ORDER BY formula_id",
        (round_id, participant_id),
    ).fetchall()
    return [{"formula_id": r["formula_id"], "value": r["value"]} for r in rows]


def accept_intent(
    conn: sqlite3.Connection,
    collaboration_id: str,
    participant_id: str,
    op: str,
    request_id: str,
) -> dict:
    """Accept a participant's consent or withdrawal.

    Idempotent per (collaboration, participant, request_id): a same-operation
    retry returns the original acceptance; reusing the id for the other
    operation is rejected.  The acceptance is persisted and queued for
    delivery in one transaction, so it survives any partner outage.
    """

    if op not in OP_TO_MESSAGE:
        raise ApiError(422, "validation_error", "Unknown operation.")
    request_id = request_id.strip()
    if not request_id:
        raise ApiError(422, "validation_error", "request_id must not be empty.")
    with write_tx(conn):
        collab = _collaboration(conn, collaboration_id)
        membership = conn.execute(
            "SELECT * FROM collaboration_participants WHERE collaboration_id=? AND participant_id=?",
            (collaboration_id, participant_id),
        ).fetchone()
        if membership is None:
            # Do not leak which collaborations exist to outsiders.
            raise ApiError(404, "not_found", "Collaboration not found for this participant.")
        existing = conn.execute(
            "SELECT * FROM consent_ops WHERE collaboration_id=? AND participant_id=? AND request_id=?",
            (collaboration_id, participant_id, request_id),
        ).fetchone()
        if existing is not None:
            if existing["op"] != op:
                raise ApiError(
                    409,
                    "request_id_reused",
                    "This request id was already accepted for the other operation; "
                    "use a new request id.",
                )
            return {"replayed": True, "op_id": existing["id"]}
        latest = conn.execute(
            "SELECT * FROM consent_ops WHERE collaboration_id=? AND participant_id=? "
            "ORDER BY seq DESC LIMIT 1",
            (collaboration_id, participant_id),
        ).fetchone()
        if op == "consent":
            if latest is not None and latest["op"] == "consent":
                raise ApiError(
                    409,
                    "already_consented",
                    "You have already consented; withdraw before consenting again.",
                )
        else:
            if latest is None:
                raise ApiError(409, "nothing_to_withdraw", "There is no consent to withdraw.")
            if latest["op"] == "withdraw":
                raise ApiError(409, "already_withdrawn", "Your consent is already withdrawn.")
        seq = (latest["seq"] if latest else 0) + 1
        scores = (
            _final_blind_scores(conn, collab["round_id"], participant_id)
            if op == "consent"
            else None
        )
        ts = now()
        op_id = new_id()
        conn.execute(
            "INSERT INTO consent_ops(id, collaboration_id, participant_id, seq, request_id, "
            "op, scores_json, accepted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                op_id,
                collaboration_id,
                participant_id,
                seq,
                request_id,
                op,
                json.dumps(scores) if scores is not None else None,
                ts,
            ),
        )
        message: dict[str, Any] = {
            "type": "participant_op",
            "message_id": op_id,
            "collaboration_id": collaboration_id,
            "pseudonym": membership["pseudonym"],
            "seq": seq,
            "request_id": request_id,
            "op": OP_TO_MESSAGE[op],
        }
        if scores is not None:
            message["scores"] = scores
        conn.execute(
            "INSERT INTO delivery_outbox(collaboration_id, kind, ref_id, message_json, created_at) "
            "VALUES (?, 'op', ?, ?, ?)",
            (collaboration_id, op_id, json.dumps(message), ts),
        )
        conn.execute(
            "INSERT INTO app_events(round_id, kind, detail, actor, created_at) "
            "VALUES (?, ?, ?, 'participant', ?)",
            (collab["round_id"], f"consent_{op}", f"{participant_id} seq {seq}", ts),
        )
    return {"replayed": False, "op_id": op_id}


# ---------------------------------------------------------------------------
# Status views
# ---------------------------------------------------------------------------


def _ops_for(conn: sqlite3.Connection, collaboration_id: str, participant_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM consent_ops WHERE collaboration_id=? AND participant_id=? ORDER BY seq",
        (collaboration_id, participant_id),
    ).fetchall()


def _status_from_ops(ops: list[sqlite3.Row]) -> dict:
    """Participant-facing derivation.

    * latest intent unconfirmed by the partner -> ``pending_confirmation``
      (a timeout is neither success nor "never accepted");
    * earlier operations are superseded by the later intent — there is no
      need to establish whether they briefly took effect;
    * ``partner_state`` reflects the newest *confirmed* operation only.
    """

    latest = ops[-1] if ops else None
    last_confirmed = next((o for o in reversed(ops) if o["delivered_at"]), None)
    operations = []
    for o in ops:
        is_latest = latest is not None and o["seq"] == latest["seq"]
        if not is_latest:
            delivery = "superseded"
        else:
            delivery = "confirmed" if o["delivered_at"] else "pending"
        operations.append(
            {
                "seq": o["seq"],
                "op": o["op"],
                "request_id": o["request_id"],
                "accepted_at": o["accepted_at"],
                "delivered_at": o["delivered_at"],
                "delivery": delivery,
            }
        )
    return {
        "latest_intent": latest["op"] if latest else None,
        "latest_status": (
            None if latest is None else ("effective" if latest["delivered_at"] else "pending_confirmation")
        ),
        "partner_state": OP_TO_STATE[last_confirmed["op"]] if last_confirmed else None,
        "operations": operations,
    }


def _participant_status(
    conn: sqlite3.Connection, collaboration_id: str, participant_id: str
) -> dict:
    membership = conn.execute(
        "SELECT pseudonym FROM collaboration_participants WHERE collaboration_id=? AND participant_id=?",
        (collaboration_id, participant_id),
    ).fetchone()
    pseudonym = membership["pseudonym"] if membership else None
    return {"pseudonym": pseudonym, **_status_from_ops(_ops_for(conn, collaboration_id, participant_id))}


def acceptance_view(
    conn: sqlite3.Connection,
    collaboration_id: str,
    participant_id: str,
    request_id: str,
    replayed: bool,
) -> dict:
    op = _row(
        conn.execute(
            "SELECT * FROM consent_ops WHERE collaboration_id=? AND participant_id=? AND request_id=?",
            (collaboration_id, participant_id, request_id.strip()),
        ).fetchone(),
        "consent operation",
    )
    status = _status_from_ops(_ops_for(conn, collaboration_id, participant_id))
    return {
        "collaboration_id": collaboration_id,
        "request_id": op["request_id"],
        "op": op["op"],
        "seq": op["seq"],
        "accepted_at": op["accepted_at"],
        "replayed": replayed,
        "status": "effective" if op["delivered_at"] else "pending_confirmation",
        "delivered_at": op["delivered_at"],
        "partner_state": status["partner_state"],
    }


def _collaboration_header(conn: sqlite3.Connection, collab: sqlite3.Row) -> dict:
    partner = conn.execute(
        "SELECT * FROM partners WHERE id = ?", (collab["partner_id"],)
    ).fetchone()
    round_row = conn.execute(
        "SELECT name FROM rounds WHERE id = ?", (collab["round_id"],)
    ).fetchone()
    return {
        "collaboration_id": collab["id"],
        "label": collab["label"],
        "round_id": collab["round_id"],
        "round_name": round_row["name"] if round_row else None,
        "partner": _partner_public(partner) if partner else None,
        "created_by": collab["created_by"],
        "created_at": collab["created_at"],
    }


def _outbox_health(conn: sqlite3.Connection, collaboration_id: str) -> dict:
    row = conn.execute(
        "SELECT "
        "SUM(CASE WHEN delivered_at IS NULL AND poisoned=0 THEN 1 ELSE 0 END) AS pending, "
        "SUM(CASE WHEN delivered_at IS NOT NULL THEN 1 ELSE 0 END) AS delivered, "
        "SUM(poisoned) AS poisoned "
        "FROM delivery_outbox WHERE collaboration_id=?",
        (collaboration_id,),
    ).fetchone()
    last_error = conn.execute(
        "SELECT last_error FROM delivery_outbox WHERE collaboration_id=? AND last_error IS NOT NULL "
        "ORDER BY id DESC LIMIT 1",
        (collaboration_id,),
    ).fetchone()
    return {
        "pending": row["pending"] or 0,
        "delivered": row["delivered"] or 0,
        "poisoned": row["poisoned"] or 0,
        "last_error": last_error["last_error"] if last_error else None,
    }


def get_collaboration_custodian(conn: sqlite3.Connection, collaboration_id: str) -> dict:
    """Custodian sees the collaboration status — including who has which
    intent in which delivery state — but has no way to *set* anyone's intent."""

    collab = _collaboration(conn, collaboration_id)
    participants = conn.execute(
        "SELECT p.* FROM participants p "
        "JOIN collaboration_participants cp ON cp.participant_id = p.id "
        "WHERE cp.collaboration_id=? ORDER BY p.display_name",
        (collaboration_id,),
    ).fetchall()
    return {
        **_collaboration_header(conn, collab),
        "participants": [
            {
                "participant_id": p["id"],
                "display_name": p["display_name"],
                **_participant_status(conn, collaboration_id, p["id"]),
            }
            for p in participants
        ],
        "outbox": _outbox_health(conn, collaboration_id),
    }


def list_collaborations_custodian(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM collaborations ORDER BY created_at").fetchall()
    out = []
    for collab in rows:
        stats = conn.execute(
            "SELECT "
            "SUM(CASE WHEN op='consent' THEN 1 ELSE 0 END) AS consents, "
            "SUM(CASE WHEN op='withdraw' THEN 1 ELSE 0 END) AS withdrawals "
            "FROM consent_ops co JOIN ("
            "  SELECT collaboration_id, participant_id, MAX(seq) AS max_seq FROM consent_ops "
            "  WHERE collaboration_id=? GROUP BY collaboration_id, participant_id"
            ") latest ON latest.collaboration_id=co.collaboration_id "
            "AND latest.participant_id=co.participant_id AND latest.max_seq=co.seq "
            "WHERE co.collaboration_id=?",
            (collab["id"], collab["id"]),
        ).fetchone()
        out.append(
            {
                **_collaboration_header(conn, collab),
                "participants_with_consent_intent": stats["consents"] or 0,
                "participants_with_withdraw_intent": stats["withdrawals"] or 0,
                "outbox": _outbox_health(conn, collab["id"]),
            }
        )
    return out


def list_collaborations_participant(
    conn: sqlite3.Connection, participant: sqlite3.Row
) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM collaborations WHERE round_id=? ORDER BY created_at",
        (participant["round_id"],),
    ).fetchall()
    out = []
    for collab in rows:
        header = _collaboration_header(conn, collab)
        header.pop("created_by", None)
        out.append(
            {**header, "my": _participant_status(conn, collab["id"], participant["id"])}
        )
    return out


def get_collaboration_participant(
    conn: sqlite3.Connection, collaboration_id: str, participant: sqlite3.Row
) -> dict:
    collab = _collaboration(conn, collaboration_id)
    if collab["round_id"] != participant["round_id"]:
        # Not this participant's collaboration; do not confirm it exists.
        raise ApiError(404, "not_found", "Collaboration not found for this participant.")
    header = _collaboration_header(conn, collab)
    header.pop("created_by", None)
    return {**header, "my": _participant_status(conn, collaboration_id, participant["id"])}
