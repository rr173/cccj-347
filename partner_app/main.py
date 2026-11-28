"""Partner-side HTTP service.

Two faces:

* ``/inbox/*`` — authenticated with the *ingest* credential, which the studio
  presents when delivering.  Deliveries are idempotent per
  (collaboration, pseudonym, request_id): a same-content retry replays the
  stored outcome; reusing the id for different content is rejected.  A
  per-pseudonym sequence high-water mark guarantees that a late old consent
  never reopens an effective withdrawal and a late old withdrawal never
  erases an effective newer consent.
* ``/collaborations*`` — authenticated with the *reader* credential, for the
  partner's own analysts.  It serves only what this partner was given, from
  this service's own database; it stays available while the studio is down.

``PARTNER_INBOX_DELAY_SECONDS`` (default 0) sleeps *after* applying and
committing an inbox write but *before* responding.  It exists to reproduce,
in demos and tests, the "applied on the partner but the confirmation never
reached the studio" failure mode.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterator, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .db import (
    connect,
    hash_token,
    init_db,
    now,
    payload_hmac,
    write_tx,
)

log = logging.getLogger("partner")


# ---------------------------------------------------------------------------
# Errors (self-contained; same envelope shape as the studio)
# ---------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content={"error": {"code": code, "message": message}}
    )


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    token_id: int
    role: str
    label: str


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def current_principal(
    request: Request, conn: sqlite3.Connection = Depends(get_db)
) -> Principal:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise ApiError(401, "unauthorized", "Missing bearer token.")
    row = conn.execute(
        "SELECT id, role, label FROM tokens WHERE token_hash = ?",
        (hash_token(value.strip()),),
    ).fetchone()
    if row is None:
        raise ApiError(401, "unauthorized", "Invalid bearer token.")
    return Principal(token_id=row["id"], role=row["role"], label=row["label"])


def require_role(role: str):
    def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.role != role:
            raise ApiError(403, "forbidden", "This endpoint is not available to your role.")
        return principal

    return dependency


require_ingest = require_role("ingest")
require_reader = require_role("reader")


# ---------------------------------------------------------------------------
# Inbox models
# ---------------------------------------------------------------------------


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScoreItem(StrictModel):
    formula_id: int
    value: float = Field(ge=0, le=10)


class Announcement(StrictModel):
    collaboration_id: str = Field(min_length=1, max_length=128)
    label: str = Field(min_length=1, max_length=200)
    type: str | None = None
    message_id: str | None = None


class Delivery(StrictModel):
    collaboration_id: str = Field(min_length=1, max_length=128)
    pseudonym: str = Field(min_length=1, max_length=64)
    seq: int = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=128)
    op: Literal["share", "erase"]
    scores: list[ScoreItem] | None = None
    type: str | None = None
    message_id: str | None = None

    @model_validator(mode="after")
    def _scores_match_op(self) -> "Delivery":
        if self.op == "share" and self.scores is None:
            raise ValueError("a share delivery must carry scores (possibly empty)")
        if self.op == "erase" and self.scores is not None:
            raise ValueError("an erase delivery must not carry scores")
        return self


# ---------------------------------------------------------------------------
# Inbox application logic
# ---------------------------------------------------------------------------


def _canonical_scores(scores: list[ScoreItem]) -> str:
    return json.dumps(
        [{"formula_id": s.formula_id, "value": s.value} for s in scores],
        separators=(",", ":"),
    )


def _canonical_delivery(body: Delivery) -> str:
    return json.dumps(
        {
            "collaboration_id": body.collaboration_id,
            "pseudonym": body.pseudonym,
            "seq": body.seq,
            "request_id": body.request_id,
            "op": body.op,
            "scores": (
                [{"formula_id": s.formula_id, "value": s.value} for s in body.scores]
                if body.scores is not None
                else None
            ),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _effective_state(conn: sqlite3.Connection, collaboration_id: str, pseudonym: str) -> str:
    row = conn.execute(
        "SELECT state FROM participant_states WHERE collaboration_id=? AND pseudonym=?",
        (collaboration_id, pseudonym),
    ).fetchone()
    return row["state"] if row else "none"


def apply_delivery(conn: sqlite3.Connection, body: Delivery) -> dict:
    """Apply one delivery inside a single transaction.

    Returns the outcome the studio should record.  Raises ApiError(409) on
    request-id conflicts and unknown collaborations.
    """

    fingerprint = (
        payload_hmac(conn, _canonical_delivery(body)) if body.op == "share" else None
    )
    with write_tx(conn):
        collab = conn.execute(
            "SELECT * FROM collaborations WHERE collaboration_id=?",
            (body.collaboration_id,),
        ).fetchone()
        if collab is None:
            raise ApiError(
                409,
                "unknown_collaboration",
                "This collaboration has not been announced to this service.",
            )
        existing = conn.execute(
            "SELECT * FROM deliveries WHERE collaboration_id=? AND pseudonym=? AND request_id=?",
            (body.collaboration_id, body.pseudonym, body.request_id),
        ).fetchone()
        if existing is not None:
            consistent = (
                existing["op"] == body.op
                and existing["seq"] == body.seq
                and (existing["payload_hmac"] is None or existing["payload_hmac"] == fingerprint)
            )
            if not consistent:
                raise ApiError(
                    409,
                    "request_id_conflict",
                    "This request id was already received with different content.",
                )
            outcome = existing["outcome"]
            replayed = True
        else:
            state = conn.execute(
                "SELECT * FROM participant_states WHERE collaboration_id=? AND pseudonym=?",
                (body.collaboration_id, body.pseudonym),
            ).fetchone()
            last_applied = state["last_applied_seq"] if state else 0
            ts = now()
            if body.seq <= last_applied:
                # A newer intent is already effective; this late arrival must
                # not change anything.  It is still recorded (as a fact) so a
                # retry of the same request id replays consistently.
                outcome = "stale"
            else:
                if body.op == "share":
                    conn.execute(
                        "INSERT INTO results(collaboration_id, pseudonym, scores_json, "
                        "shared_seq, updated_at) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(collaboration_id, pseudonym) DO UPDATE SET "
                        "scores_json=excluded.scores_json, shared_seq=excluded.shared_seq, "
                        "updated_at=excluded.updated_at",
                        (
                            body.collaboration_id,
                            body.pseudonym,
                            _canonical_scores(body.scores or []),
                            body.seq,
                            ts,
                        ),
                    )
                    new_state = "shared"
                else:
                    # Withdrawal takes effect: delete the readable result and
                    # scrub every score-derived fingerprint for this pseudonym.
                    # The score-free delivery facts stay.
                    conn.execute(
                        "DELETE FROM results WHERE collaboration_id=? AND pseudonym=?",
                        (body.collaboration_id, body.pseudonym),
                    )
                    conn.execute(
                        "UPDATE deliveries SET payload_hmac=NULL "
                        "WHERE collaboration_id=? AND pseudonym=?",
                        (body.collaboration_id, body.pseudonym),
                    )
                    new_state = "erased"
                conn.execute(
                    "INSERT INTO participant_states(collaboration_id, pseudonym, "
                    "last_applied_seq, state, updated_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(collaboration_id, pseudonym) DO UPDATE SET "
                    "last_applied_seq=excluded.last_applied_seq, state=excluded.state, "
                    "updated_at=excluded.updated_at",
                    (body.collaboration_id, body.pseudonym, body.seq, new_state, ts),
                )
                outcome = "applied"
            conn.execute(
                "INSERT INTO deliveries(collaboration_id, pseudonym, request_id, seq, op, "
                "payload_hmac, outcome, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    body.collaboration_id,
                    body.pseudonym,
                    body.request_id,
                    body.seq,
                    body.op,
                    fingerprint,
                    outcome,
                    ts,
                ),
            )
            replayed = False
        effective = _effective_state(conn, body.collaboration_id, body.pseudonym)
    return {
        "outcome": outcome,
        "replayed": replayed,
        "collaboration_id": body.collaboration_id,
        "pseudonym": body.pseudonym,
        "seq": body.seq,
        "effective_state": effective,
    }


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_partner_app(
    db_path: str | None = None, *, inbox_delay_seconds: float | None = None
) -> FastAPI:
    db_path = db_path or os.environ.get("PARTNER_DB", "partner.sqlite3")
    delay = (
        inbox_delay_seconds
        if inbox_delay_seconds is not None
        else float(os.environ.get("PARTNER_INBOX_DELAY_SECONDS", "0"))
    )
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))

    conn = connect(db_path)
    try:
        init_db(conn)
    finally:
        conn.close()

    app = FastAPI(
        title="Research partner result service",
        version="1.0.0",
        description=(
            "Receives consented score deliveries from the tasting studio and "
            "serves the currently effective results to the partner's readers. "
            "Withdrawals delete the readable result and all stored score "
            "content; score-free delivery facts are retained."
        ),
    )
    app.state.db_path = db_path
    app.state.inbox_delay = delay

    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error_response(exc.status_code, exc.code, exc.message)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return _error_response(422, "validation_error", "Invalid request payload.")

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error: %s", type(exc).__name__)
        return _error_response(500, "internal_error", "Internal server error.")

    def _sleep_after_commit() -> None:
        # Demo/test hook: the write is already durable; only the response is
        # delayed, simulating a confirmation lost on the wire.
        if app.state.inbox_delay > 0:
            time.sleep(app.state.inbox_delay)

    # -- inbox (studio -> partner) -------------------------------------------

    @app.post("/inbox/collaborations")
    def announce(
        body: Announcement,
        conn: sqlite3.Connection = Depends(get_db),
        _: Principal = Depends(require_ingest),
    ) -> dict:
        with write_tx(conn):
            cur = conn.execute(
                "INSERT OR IGNORE INTO collaborations(collaboration_id, label, announced_at) "
                "VALUES (?, ?, ?)",
                (body.collaboration_id, body.label, now()),
            )
            outcome = "announced" if cur.rowcount else "already_announced"
        _sleep_after_commit()
        return {"outcome": outcome, "collaboration_id": body.collaboration_id}

    @app.post("/inbox/deliveries")
    def receive(
        body: Delivery,
        conn: sqlite3.Connection = Depends(get_db),
        _: Principal = Depends(require_ingest),
    ) -> dict:
        result = apply_delivery(conn, body)
        _sleep_after_commit()
        return result

    # -- reader (partner's own analysts) ---------------------------------------

    @app.get("/collaborations")
    def list_collaborations(
        conn: sqlite3.Connection = Depends(get_db),
        _: Principal = Depends(require_reader),
    ) -> dict:
        rows = conn.execute(
            "SELECT c.*, "
            "(SELECT COUNT(*) FROM results r WHERE r.collaboration_id = c.collaboration_id) "
            "AS results_available FROM collaborations c ORDER BY announced_at"
        ).fetchall()
        return {
            "collaborations": [
                {
                    "collaboration_id": r["collaboration_id"],
                    "label": r["label"],
                    "announced_at": r["announced_at"],
                    "results_available": r["results_available"],
                }
                for r in rows
            ]
        }

    @app.get("/collaborations/{collaboration_id}/results")
    def list_results(
        collaboration_id: str,
        conn: sqlite3.Connection = Depends(get_db),
        _: Principal = Depends(require_reader),
    ) -> dict:
        collab = conn.execute(
            "SELECT * FROM collaborations WHERE collaboration_id=?", (collaboration_id,)
        ).fetchone()
        if collab is None:
            raise ApiError(404, "not_found", "Collaboration not found.")
        rows = conn.execute(
            "SELECT * FROM results WHERE collaboration_id=? ORDER BY pseudonym",
            (collaboration_id,),
        ).fetchall()
        return {
            "collaboration_id": collaboration_id,
            "label": collab["label"],
            "results": [
                {
                    "pseudonym": r["pseudonym"],
                    "scores": json.loads(r["scores_json"]),
                    "shared_seq": r["shared_seq"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ],
        }

    @app.get("/collaborations/{collaboration_id}/results/{pseudonym}")
    def get_result(
        collaboration_id: str,
        pseudonym: str,
        conn: sqlite3.Connection = Depends(get_db),
        _: Principal = Depends(require_reader),
    ) -> dict:
        row = conn.execute(
            "SELECT * FROM results WHERE collaboration_id=? AND pseudonym=?",
            (collaboration_id, pseudonym),
        ).fetchone()
        if row is None:
            # No result, or a withdrawn one: indistinguishable to readers.
            raise ApiError(404, "not_found", "No result for this pseudonym.")
        return {
            "collaboration_id": collaboration_id,
            "pseudonym": row["pseudonym"],
            "scores": json.loads(row["scores_json"]),
            "shared_seq": row["shared_seq"],
            "updated_at": row["updated_at"],
        }

    @app.get("/health")
    def health(request: Request) -> dict:
        conn = connect(request.app.state.db_path)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok"}

    return app


app = create_partner_app()
