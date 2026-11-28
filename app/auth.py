"""Token authentication and role gates.

No accounts: every caller presents one of the pre-provisioned bearer tokens.
The database stores only SHA-256 hashes of the tokens, so a copy of the SQLite
file does not yield usable credentials.
"""

from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from typing import Iterator

from fastapi import Depends, Request

from .db import connect, hash_token
from .errors import ApiError


@dataclass(frozen=True)
class Principal:
    token_id: int
    role: str
    label: str


def get_db(request: Request) -> Iterator[sqlite3.Connection]:
    # One connection per request: FastAPI runs sync endpoints on worker
    # threads, and SQLite connections must not hop threads.  WAL plus
    # BEGIN IMMEDIATE makes concurrent writers safe across connections.
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def _bearer(request: Request) -> str | None:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def current_principal(
    request: Request, conn: sqlite3.Connection = Depends(get_db)
) -> Principal:
    token = _bearer(request)
    if not token:
        raise ApiError(401, "unauthorized", "Missing bearer token.")
    row = conn.execute(
        "SELECT id, role, label FROM tokens WHERE token_hash = ?",
        (hash_token(token),),
    ).fetchone()
    if row is None:
        # Constant-ish time: avoid branching on token existence in the message.
        secrets.compare_digest(token, token)
        raise ApiError(401, "unauthorized", "Invalid bearer token.")
    return Principal(token_id=row["id"], role=row["role"], label=row["label"])


def require_roles(*roles: str):
    def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.role not in roles:
            raise ApiError(403, "forbidden", "This endpoint is not available to your role.")
        return principal

    return dependency


require_custodian = require_roles("custodian")
require_host = require_roles("host")
