"""Honorarium settlement: payees, payables, fundings, offline payment batches.

The whole lifecycle is custodian-only and runs in integer cents.

* Registration attributes every payable explicitly to a numbered
  :class:`payee`.  Nicknames are never used to infer identity across rounds,
  and a payable's attribution and amount are immutable (enforced both here and
  by database triggers).
* A funding has a fixed amount and a set of rounds it may pay for.  Batch
  generation covers the selected rounds' pending payables with an integral
  max-flow over the funding/payable bipartite graph, so a feasible cover is
  always found -- a greedy "spend the broadest funding first" strategy cannot
  turn a feasible problem into a reported shortfall.  One payable may be split
  over several fundings.
* Everything a generated instruction occupies (account snapshot, payables,
  funding amounts) is frozen.  Waiting instructions hold the money and the
  payables; a success receipt turns the hold into spend and settles the
  payables; an explicit failure releases everything, so the payables can enter
  a new batch using the payee's *current* account.
* Receipt imports are all-or-nothing: any unknown instruction, amount
  mismatch, bank-serial conflict or contradiction rejects the whole file,
  while an exact resend of an already-accepted file is a side-effect-free
  replay.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from .db import new_id, now, write_tx
from .errors import ApiError
from .service import _round, _row


# ---------------------------------------------------------------------------
# Integral max flow (Dinic), used to allocate fundings over payables.
# ---------------------------------------------------------------------------


class _Edge:
    __slots__ = ("to", "rev", "cap", "flow")

    def __init__(self, to: int, rev: int, cap: int) -> None:
        self.to = to
        self.rev = rev
        self.cap = cap
        self.flow = 0


class _Dinic:
    def __init__(self, n: int) -> None:
        self.g: list[list[_Edge]] = [[] for _ in range(n)]
        self.level = [-1] * n
        self.it = [0] * n

    def add_edge(self, fr: int, to: int, cap: int) -> _Edge:
        forward = _Edge(to, len(self.g[to]), cap)
        backward = _Edge(fr, len(self.g[fr]), 0)
        self.g[fr].append(forward)
        self.g[to].append(backward)
        return forward

    def _bfs(self, s: int, t: int) -> bool:
        self.level = [-1] * len(self.g)
        self.level[s] = 0
        queue = [s]
        head = 0
        while head < len(queue):
            v = queue[head]
            head += 1
            for e in self.g[v]:
                if e.cap - e.flow > 0 and self.level[e.to] < 0:
                    self.level[e.to] = self.level[v] + 1
                    queue.append(e.to)
        return self.level[t] >= 0

    def _dfs(self, v: int, t: int, pushed: int) -> int:
        if v == t or pushed == 0:
            return pushed
        while self.it[v] < len(self.g[v]):
            e = self.g[v][self.it[v]]
            if e.cap - e.flow > 0 and self.level[e.to] == self.level[v] + 1:
                d = self._dfs(e.to, t, min(pushed, e.cap - e.flow))
                if d:
                    e.flow += d
                    self.g[e.to][e.rev].flow -= d
                    return d
            self.it[v] += 1
        return 0

    def max_flow(self, s: int, t: int) -> int:
        flow = 0
        inf = 10**30
        while self._bfs(s, t):
            self.it = [0] * len(self.g)
            while True:
                pushed = self._dfs(s, t, inf)
                if not pushed:
                    break
                flow += pushed
        return flow


@dataclass(frozen=True)
class _Payable:
    id: str
    round_id: str
    participant_id: str
    payee_id: str
    amount: int


@dataclass(frozen=True)
class _Funding:
    id: str
    funding_no: str
    label: str
    amount: int
    available: int


def _allocate(
    payables: list[_Payable], fundings: list[_Funding], rounds_by_funding: dict[str, set[str]]
) -> dict[str, list[tuple[str, int]]]:
    """Return ``payable_id -> [(funding_id, cents), ...]`` or raise.

    The construction is a bipartite integral flow: source -> funding
    (available capacity), funding -> payable (infinite when the funding's
    allowed rounds include the payable's round), payable -> sink (the payable
    amount).  Every edge capacity is an integer, so Dinic yields an integral
    flow; if the payable->sink edges are not all saturated no feasible cover
    exists and the caller reports a shortfall.
    """

    if not payables:
        return {}
    n_f = len(fundings)
    n_p = len(payables)
    source = 0
    f_base = 1
    p_base = f_base + n_f
    sink = p_base + n_p
    dinic = _Dinic(sink + 1)

    for i, f in enumerate(fundings):
        dinic.add_edge(source, f_base + i, f.available)
    demand_edges: list[_Edge] = []
    cross_edges: dict[tuple[int, int], _Edge] = {}
    for j, p in enumerate(payables):
        demand_edges.append(dinic.add_edge(p_base + j, sink, p.amount))
        for i, f in enumerate(fundings):
            if p.round_id in rounds_by_funding.get(f.id, set()):
                cross_edges[(i, j)] = dinic.add_edge(
                    f_base + i, p_base + j, p.amount
                )

    total = sum(p.amount for p in payables)
    achieved = dinic.max_flow(source, sink)
    if achieved != total or any(e.flow != e.cap for e in demand_edges):
        raise ApiError(
            422,
            "insufficient_funding",
            "The eligible fundings cannot cover every selected payable; no batch was generated.",
            {"required_cents": total, "coverable_cents": achieved},
        )

    allocation: dict[str, list[tuple[str, int]]] = {}
    for j, p in enumerate(payables):
        parts: list[tuple[str, int]] = []
        for i, f in enumerate(fundings):
            edge = cross_edges.get((i, j))
            if edge is not None and edge.flow > 0:
                parts.append((f.id, edge.flow))
        if not parts or sum(amount for _, amount in parts) != p.amount:
            # Defensive: the saturation check above makes this unreachable.
            raise ApiError(500, "internal_error", "Funding allocation failed.")
        allocation[p.id] = parts
    return allocation


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _next_no(conn: sqlite3.Connection, table: str, column: str, prefix: str) -> str:
    # Called inside a BEGIN IMMEDIATE transaction, so counting is race-free.
    row = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
    return f"{prefix}-{row['n'] + 1:06d}"


def _payee(conn: sqlite3.Connection, payee_id: str) -> sqlite3.Row:
    return _row(
        conn.execute("SELECT * FROM payees WHERE id = ?", (payee_id,)).fetchone(), "payee"
    )


def _funding_row(conn: sqlite3.Connection, *, funding_id: str | None = None,
                 funding_no: str | None = None) -> sqlite3.Row | None:
    if funding_id is not None:
        return conn.execute("SELECT * FROM fundings WHERE id = ?", (funding_id,)).fetchone()
    return conn.execute("SELECT * FROM fundings WHERE funding_no = ?", (funding_no,)).fetchone()


def _instruction(conn: sqlite3.Connection, instruction_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM payment_instructions WHERE instruction_no = ?", (instruction_no,)
    ).fetchone()


def _funding_totals(conn: sqlite3.Connection, funding_id: str) -> dict[str, int]:
    row = conn.execute(
        "SELECT "
        "COALESCE(SUM(CASE WHEN state='held' THEN amount_cents END), 0) AS held, "
        "COALESCE(SUM(CASE WHEN state='spent' THEN amount_cents END), 0) AS spent, "
        "COALESCE(SUM(CASE WHEN state='released' THEN amount_cents END), 0) AS released "
        "FROM funding_occupations WHERE funding_id = ?",
        (funding_id,),
    ).fetchone()
    return {"held": row["held"], "spent": row["spent"], "released": row["released"]}


def _funding_public(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    totals = _funding_totals(conn, row["id"])
    rounds = [
        r["round_id"]
        for r in conn.execute(
            "SELECT round_id FROM funding_rounds WHERE funding_id = ? ORDER BY round_id",
            (row["id"],),
        ).fetchall()
    ]
    return {
        "funding_id": row["id"],
        "funding_no": row["funding_no"],
        "label": row["label"],
        "amount_cents": row["amount_cents"],
        "note": row["note"],
        "allowed_round_ids": rounds,
        "held_cents": totals["held"],
        "spent_cents": totals["spent"],
        "released_cents": totals["released"],
        "available_cents": row["amount_cents"] - totals["held"] - totals["spent"],
        "created_at": row["created_at"],
    }


def _payee_public(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "payee_id": row["id"],
        "payee_no": row["payee_no"],
        "display_name": row["display_name"],
        "account": row["account"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------------------
# Payees
# ---------------------------------------------------------------------------


def create_payee(
    conn: sqlite3.Connection, display_name: str, account: str, actor: str
) -> dict[str, Any]:
    display_name = display_name.strip()
    account = account.strip()
    if not display_name:
        raise ApiError(422, "validation_error", "Payee display name must not be empty.")
    if not account:
        raise ApiError(422, "validation_error", "A receiving account is required.")
    with write_tx(conn):
        payee_no = _next_no(conn, "payees", "payee_no", "PAYEE")
        ts = now()
        conn.execute(
            "INSERT INTO payees(id, payee_no, display_name, account, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (new_id(), payee_no, display_name, account, ts, ts),
        )
        row = conn.execute("SELECT * FROM payees WHERE payee_no = ?", (payee_no,)).fetchone()
    return _payee_public(row)


def update_payee_account(
    conn: sqlite3.Connection, payee_id: str, account: str
) -> dict[str, Any]:
    account = account.strip()
    if not account:
        raise ApiError(422, "validation_error", "A receiving account is required.")
    with write_tx(conn):
        row = _payee(conn, payee_id)
        conn.execute(
            "UPDATE payees SET account = ?, updated_at = ? WHERE id = ?",
            (account, now(), row["id"]),
        )
        row = conn.execute("SELECT * FROM payees WHERE id = ?", (payee_id,)).fetchone()
    return _payee_public(row)


def list_payees(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM payees ORDER BY payee_no").fetchall()
    return [_payee_public(r) for r in rows]


# ---------------------------------------------------------------------------
# Fundings
# ---------------------------------------------------------------------------


def create_funding(
    conn: sqlite3.Connection,
    label: str,
    amount_cents: int,
    round_ids: list[str],
    note: str | None,
    actor: str,
) -> dict[str, Any]:
    label = label.strip()
    if not label:
        raise ApiError(422, "validation_error", "Funding label must not be empty.")
    if amount_cents <= 0:
        raise ApiError(422, "validation_error", "Funding amount must be a positive integer number of cents.")
    round_ids = list(dict.fromkeys(round_ids))
    if not round_ids:
        raise ApiError(422, "validation_error", "A funding must name at least one allowed round.")
    with write_tx(conn):
        for rid in round_ids:
            _round(conn, rid)
        funding_no = _next_no(conn, "fundings", "funding_no", "FUND")
        fid = new_id()
        try:
            conn.execute(
                "INSERT INTO fundings(id, funding_no, label, amount_cents, note, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (fid, funding_no, label, amount_cents, note, actor, now()),
            )
        except sqlite3.IntegrityError:
            raise ApiError(409, "funding_exists", "A funding with that label already exists.")
        conn.executemany(
            "INSERT INTO funding_rounds(funding_id, round_id) VALUES (?, ?)",
            [(fid, rid) for rid in round_ids],
        )
        row = _funding_row(conn, funding_id=fid)
    return _funding_public(conn, row)


def list_fundings(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM fundings ORDER BY funding_no").fetchall()
    return [_funding_public(conn, r) for r in rows]


# ---------------------------------------------------------------------------
# Round honorarium registration
# ---------------------------------------------------------------------------


def register_round_payables(
    conn: sqlite3.Connection,
    round_id: str,
    amount_cents: int,
    attributions: list[dict[str, str]],
    note: str | None,
    actor: str,
) -> dict[str, Any]:
    """Register the round's single honorarium schedule.

    One payable per participant who actually received a cup (a ``servings``
    row exists, including returned cups and un-scored deliveries).  Cup-only
    participants have no serving and no payable.  The attributions must name
    exactly those participants, each mapped to an explicit payee.
    """

    if amount_cents <= 0:
        raise ApiError(
            422, "validation_error", "Honorarium amount must be a positive integer number of cents."
        )
    if not attributions:
        raise ApiError(422, "validation_error", "At least one attribution is required.")
    with write_tx(conn):
        r = _round(conn, round_id)
        if r["status"] != "ended":
            raise ApiError(
                409, "round_not_ended", "Honoraria can only be registered for an ended round."
            )
        existing = conn.execute(
            "SELECT id FROM payable_registrations WHERE round_id = ?", (round_id,)
        ).fetchone()
        if existing is not None:
            raise ApiError(
                409,
                "payables_already_registered",
                "This round's honoraria have already been registered once.",
            )

        served = [
            row["participant_id"]
            for row in conn.execute(
                "SELECT DISTINCT participant_id FROM servings WHERE round_id = ? "
                "ORDER BY participant_id",
                (round_id,),
            ).fetchall()
        ]
        if not served:
            raise ApiError(
                422,
                "no_served_participants",
                "Nobody actually received a cup in this round, so there is nothing to pay.",
            )
        by_participant: dict[str, str] = {}
        for item in attributions:
            pid = item["participant_id"]
            payee_id = item["payee_id"]
            if pid in by_participant:
                raise ApiError(
                    422, "validation_error", f"Duplicate attribution for participant {pid}."
                )
            _payee(conn, payee_id)  # 404 on unknown payee
            participant = conn.execute(
                "SELECT id FROM participants WHERE id = ? AND round_id = ?",
                (pid, round_id),
            ).fetchone()
            if participant is None:
                raise ApiError(
                    404, "participant_not_found", f"Participant {pid} is not in this round."
                )
            by_participant[pid] = payee_id

        served_set = set(served)
        given_set = set(by_participant)
        if given_set != served_set:
            missing = sorted(served_set - given_set)
            extra = sorted(given_set - served_set)
            raise ApiError(
                422,
                "attribution_mismatch",
                "Attributions must cover exactly the participants who actually received a cup.",
                {"missing_participant_ids": missing, "extra_participant_ids": extra},
            )

        reg_id = new_id()
        ts = now()
        conn.execute(
            "INSERT INTO payable_registrations(id, round_id, amount_cents, note, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (reg_id, round_id, amount_cents, note, actor, ts),
        )
        payable_ids = []
        for pid in served:
            pid_ = new_id()
            conn.execute(
                "INSERT INTO payables(id, registration_id, round_id, participant_id, payee_id, "
                "amount_cents, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
                (pid_, reg_id, round_id, pid, by_participant[pid], amount_cents, ts),
            )
            payable_ids.append(pid_)
    return {
        "registration_id": reg_id,
        "round_id": round_id,
        "amount_cents": amount_cents,
        "payable_count": len(payable_ids),
        "status": "registered",
    }


def list_payables(
    conn: sqlite3.Connection, round_id: str | None = None
) -> list[dict[str, Any]]:
    sql = (
        "SELECT py.*, p.display_name AS participant_name, pe.payee_no, pe.display_name AS payee_name "
        "FROM payables py "
        "JOIN participants p ON p.id = py.participant_id "
        "JOIN payees pe ON pe.id = py.payee_id"
    )
    params: tuple[Any, ...] = ()
    if round_id is not None:
        sql += " WHERE py.round_id = ?"
        params = (round_id,)
    sql += " ORDER BY py.round_id, py.participant_id"
    out = []
    for row in conn.execute(sql, params).fetchall():
        out.append(
            {
                "payable_id": row["id"],
                "round_id": row["round_id"],
                "participant_id": row["participant_id"],
                "participant_name": row["participant_name"],
                "payee_id": row["payee_id"],
                "payee_no": row["payee_no"],
                "payee_name": row["payee_name"],
                "amount_cents": row["amount_cents"],
                "status": row["status"],
                "created_at": row["created_at"],
            }
        )
    return out


def payable_progress(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS total "
        "FROM payables GROUP BY status"
    ).fetchall()
    by_status = {r["status"]: {"count": r["n"], "amount_cents": r["total"]} for r in rows}
    counts = {s: by_status.get(s, {"count": 0, "amount_cents": 0})
              for s in ("pending", "held", "settled")}
    total_n = sum(v["count"] for v in counts.values())
    total_cents = sum(v["amount_cents"] for v in counts.values())
    return {
        "totals": {"count": total_n, "amount_cents": total_cents},
        "pending": counts["pending"],
        "in_transit": counts["held"],
        "settled": counts["settled"],
        "payables": list_payables(conn),
    }


# ---------------------------------------------------------------------------
# Payment batch generation
# ---------------------------------------------------------------------------


def _load_available_fundings(
    conn: sqlite3.Connection, round_ids: list[str]
) -> tuple[list[_Funding], dict[str, set[str]]]:
    marks = ",".join("?" for _ in round_ids)
    rows = conn.execute(
        f"SELECT DISTINCT f.* FROM fundings f "
        f"JOIN funding_rounds fr ON fr.funding_id = f.id "
        f"WHERE fr.round_id IN ({marks}) ORDER BY f.funding_no",
        round_ids,
    ).fetchall()
    fundings: list[_Funding] = []
    rounds_by_funding: dict[str, set[str]] = {}
    for row in rows:
        totals = _funding_totals(conn, row["id"])
        available = row["amount_cents"] - totals["held"] - totals["spent"]
        if available <= 0:
            continue
        fundings.append(
            _Funding(
                id=row["id"],
                funding_no=row["funding_no"],
                label=row["label"],
                amount=row["amount_cents"],
                available=available,
            )
        )
        allowed = {
            r["round_id"]
            for r in conn.execute(
                "SELECT round_id FROM funding_rounds WHERE funding_id = ?", (row["id"],)
            ).fetchall()
        }
        rounds_by_funding[row["id"]] = allowed
    return fundings, rounds_by_funding


def _bank_file(lines: list[tuple[str, str, int]]) -> str:
    """The offline bank list.  Deliberately contains nothing but what a
    transfer needs: the instruction identifier, the receiving account and the
    amount in integer cents -- one instruction per line."""

    return "".join(f"{instruction_no}|{account}|{amount}\n"
                   for instruction_no, account, amount in lines)


def generate_payment_batch(
    conn: sqlite3.Connection, round_ids: list[str], note: str | None, actor: str
) -> dict[str, Any]:
    round_ids = list(dict.fromkeys(round_ids))
    if not round_ids:
        raise ApiError(422, "validation_error", "At least one round must be selected.")
    with write_tx(conn):
        for rid in round_ids:
            _round(conn, rid)
        marks = ",".join("?" for _ in round_ids)
        payable_rows = conn.execute(
            f"SELECT * FROM payables WHERE round_id IN ({marks}) AND status = 'pending' "
            f"ORDER BY round_id, participant_id",
            round_ids,
        ).fetchall()
        if not payable_rows:
            raise ApiError(
                409,
                "no_pending_payables",
                "The selected rounds have no unpaid, not-in-transit payables.",
            )
        payables = [
            _Payable(
                id=r["id"],
                round_id=r["round_id"],
                participant_id=r["participant_id"],
                payee_id=r["payee_id"],
                amount=r["amount_cents"],
            )
            for r in payable_rows
        ]
        fundings, rounds_by_funding = _load_available_fundings(conn, round_ids)
        if not fundings:
            raise ApiError(
                422,
                "insufficient_funding",
                "No funding with available capacity applies to the selected rounds.",
            )
        allocation = _allocate(payables, fundings, rounds_by_funding)

        batch_no = _next_no(conn, "payment_batches", "batch_no", "BATCH")
        batch_id = new_id()
        ts = now()

        # One consolidated transfer instruction per payee.  Build the full
        # plan in memory first so the batch row (the parent of every
        # instruction) can be inserted before its children.
        payee_order: list[str] = []
        per_payee: dict[str, list[_Payable]] = defaultdict(list)
        for p in payables:
            if p.payee_id not in per_payee:
                payee_order.append(p.payee_id)
            per_payee[p.payee_id].append(p)

        planned: list[dict[str, Any]] = []
        file_lines: list[tuple[str, str, int]] = []
        for index, payee_id in enumerate(payee_order, start=1):
            instruction_no = f"{batch_no}-IN-{index:03d}"
            payee = _payee(conn, payee_id)
            items = per_payee[payee_id]
            amount = sum(p.amount for p in items)
            funding_used: dict[str, int] = defaultdict(int)
            for p in items:
                for funding_id, part_amount in allocation[p.id]:
                    funding_used[funding_id] += part_amount
            file_lines.append((instruction_no, payee["account"], amount))
            planned.append(
                {
                    "instruction_no": instruction_no,
                    "payee": payee,
                    "items": items,
                    "amount": amount,
                    "funding_used": dict(funding_used),
                }
            )

        bank_file = _bank_file(file_lines)
        file_sha = hashlib.sha256(bank_file.encode("utf-8")).hexdigest()
        conn.execute(
            "INSERT INTO payment_batches(id, batch_no, note, created_by, created_at, "
            "bank_file, file_sha256) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (batch_id, batch_no, note, actor, ts, bank_file, file_sha),
        )

        instructions: list[dict[str, Any]] = []
        funding_no_by_id = {f.id: f.funding_no for f in fundings}
        for plan in planned:
            instruction_id = new_id()
            payee = plan["payee"]
            conn.execute(
                "INSERT INTO payment_instructions(id, instruction_no, batch_id, payee_id, "
                "account, amount_cents, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'waiting', ?)",
                (instruction_id, plan["instruction_no"], batch_id, payee["id"],
                 payee["account"], plan["amount"], ts),
            )
            payable_views = []
            for p in plan["items"]:
                conn.execute(
                    "INSERT INTO instruction_payables(instruction_id, payable_id, amount_cents, "
                    "state, created_at) VALUES (?, ?, ?, 'held', ?)",
                    (instruction_id, p.id, p.amount, ts),
                )
                conn.execute(
                    "UPDATE payables SET status='held' WHERE id = ? AND status='pending'",
                    (p.id,),
                )
                funding_no_by_id = {f.id: f.funding_no for f in fundings}
                parts = allocation[p.id]
                breakdown = []
                for funding_id, part_amount in parts:
                    conn.execute(
                        "INSERT INTO payable_funding_breakdowns(id, instruction_id, payable_id, "
                        "funding_id, amount_cents, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (new_id(), instruction_id, p.id, funding_id, part_amount, ts),
                    )
                    breakdown.append(
                        {
                            "funding_id": funding_id,
                            "funding_no": funding_no_by_id.get(funding_id, funding_id),
                            "amount_cents": part_amount,
                        }
                    )
                payable_views.append(
                    {"payable_id": p.id, "round_id": p.round_id,
                     "participant_id": p.participant_id, "amount_cents": p.amount,
                     "funding_allocations": breakdown}
                )
            for funding_id, used in plan["funding_used"].items():
                conn.execute(
                    "INSERT INTO funding_occupations(id, funding_id, instruction_id, amount_cents, "
                    "state, created_at, updated_at) VALUES (?, ?, ?, ?, 'held', ?, ?)",
                    (new_id(), funding_id, instruction_id, used, ts, ts),
                )
            funding_no_by_id = {f.id: f.funding_no for f in fundings}
            instructions.append(
                {
                    "instruction_id": instruction_id,
                    "instruction_no": plan["instruction_no"],
                    "payee_id": payee["id"],
                    "payee_no": payee["payee_no"],
                    "account": payee["account"],
                    "amount_cents": plan["amount"],
                    "status": "waiting",
                    "payables": payable_views,
                    "funding_occupations": [
                        {
                            "funding_id": fid,
                            "funding_no": funding_no_by_id.get(fid, fid),
                            "amount_cents": amt,
                        }
                        for fid, amt in sorted(plan["funding_used"].items())
                    ],
                }
            )
    return {
        "batch_id": batch_id,
        "batch_no": batch_no,
        "note": note,
        "created_at": ts,
        "round_ids": round_ids,
        "file_sha256": file_sha,
        "instructions": instructions,
    }


def _batch_row(conn: sqlite3.Connection, *, batch_id: str | None = None,
               batch_no: str | None = None) -> sqlite3.Row:
    if batch_id is not None:
        row = conn.execute(
            "SELECT * FROM payment_batches WHERE id = ?", (batch_id,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM payment_batches WHERE batch_no = ?", (batch_no,)
        ).fetchone()
    return _row(row, "payment batch")


def _instruction_detail(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    linkages = conn.execute(
        "SELECT ip.*, py.round_id, py.participant_id FROM instruction_payables ip "
        "JOIN payables py ON py.id = ip.payable_id "
        "WHERE ip.instruction_id = ? ORDER BY py.round_id, py.participant_id",
        (row["id"],),
    ).fetchall()
    payables_view = []
    for link in linkages:
        # The actual funding split recorded for this payable at generation.
        parts = [
            {
                "funding_id": b["funding_id"],
                "funding_no": b["funding_no"],
                "amount_cents": b["amount_cents"],
            }
            for b in conn.execute(
                "SELECT b.*, f.funding_no FROM payable_funding_breakdowns b "
                "JOIN fundings f ON f.id = b.funding_id "
                "WHERE b.instruction_id = ? AND b.payable_id = ? ORDER BY f.funding_no",
                (row["id"], link["payable_id"]),
            ).fetchall()
        ]
        payables_view.append(
            {
                "payable_id": link["payable_id"],
                "round_id": link["round_id"],
                "participant_id": link["participant_id"],
                "amount_cents": link["amount_cents"],
                "linkage_state": link["state"],
                "funding_allocations": parts,
            }
        )
    occupations = [
        {
            "funding_id": occ["funding_id"],
            "funding_no": occ["funding_no"],
            "amount_cents": occ["amount_cents"],
            "state": occ["state"],
        }
        for occ in conn.execute(
            "SELECT fo.*, f.funding_no FROM funding_occupations fo "
            "JOIN fundings f ON f.id = fo.funding_id "
            "WHERE fo.instruction_id = ? ORDER BY f.funding_no",
            (row["id"],),
        ).fetchall()
    ]
    receipt = conn.execute(
        "SELECT result, bank_serial, recorded_at FROM receipts WHERE instruction_id = ?",
        (row["id"],),
    ).fetchone()
    return {
        "instruction_id": row["id"],
        "instruction_no": row["instruction_no"],
        "payee_id": row["payee_id"],
        "account": row["account"],
        "amount_cents": row["amount_cents"],
        "status": row["status"],
        "created_at": row["created_at"],
        "payables": payables_view,
        "funding_occupations": occupations,
        "receipt": None if receipt is None else {
            "result": receipt["result"],
            "bank_serial": receipt["bank_serial"],
            "recorded_at": receipt["recorded_at"],
        },
    }


def get_batch(conn: sqlite3.Connection, batch_no: str) -> dict[str, Any]:
    batch = _batch_row(conn, batch_no=batch_no)
    instructions = [
        _instruction_detail(conn, row)
        for row in conn.execute(
            "SELECT * FROM payment_instructions WHERE batch_id = ? ORDER BY instruction_no",
            (batch["id"],),
        ).fetchall()
    ]
    statuses = {i["status"] for i in instructions}
    if statuses == {"succeeded"}:
        batch_status = "succeeded"
    elif statuses == {"failed"}:
        batch_status = "failed"
    elif "waiting" in statuses:
        batch_status = "waiting"
    else:
        batch_status = "partially_settled"
    return {
        "batch_id": batch["id"],
        "batch_no": batch["batch_no"],
        "note": batch["note"],
        "created_at": batch["created_at"],
        "file_sha256": batch["file_sha256"],
        "status": batch_status,
        "instructions": instructions,
    }


def list_batches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    out = []
    for batch in conn.execute(
        "SELECT * FROM payment_batches ORDER BY batch_no"
    ).fetchall():
        detail = get_batch(conn, batch["batch_no"])
        out.append(
            {
                "batch_id": batch["id"],
                "batch_no": batch["batch_no"],
                "note": batch["note"],
                "created_at": batch["created_at"],
                "status": detail["status"],
                "instruction_count": len(detail["instructions"]),
                "amount_cents": sum(i["amount_cents"] for i in detail["instructions"]),
            }
        )
    return out


def get_bank_file(conn: sqlite3.Connection, batch_no: str) -> tuple[str, str]:
    batch = _batch_row(conn, batch_no=batch_no)
    # The frozen text is returned verbatim: re-downloads always match.
    return batch["bank_file"], batch["file_sha256"]


# ---------------------------------------------------------------------------
# Receipt import
# ---------------------------------------------------------------------------


def _receipt_fingerprint(entries: list[dict[str, Any]]) -> str:
    canonical = "\n".join(
        "|".join(
            (
                str(e["instruction_no"]),
                str(e["amount_cents"]),
                str(e["result"]),
                str(e.get("bank_serial") or ""),
            )
        )
        for e in entries
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def import_receipts(
    conn: sqlite3.Connection, entries: list[dict[str, Any]], actor: str
) -> dict[str, Any]:
    """Apply one receipt file atomically; reject the whole file on any flaw."""

    if not entries:
        raise ApiError(422, "validation_error", "A receipt import must contain at least one entry.")

    # In-file duplicates and serial clashes are themselves file-level errors.
    seen_instructions: set[str] = set()
    seen_serials: set[str] = set()
    for e in entries:
        if e["instruction_no"] in seen_instructions:
            raise ApiError(
                422, "duplicate_instruction_in_file",
                f"Instruction {e['instruction_no']} appears more than once in this file.",
            )
        seen_instructions.add(e["instruction_no"])
        serial = e.get("bank_serial")
        if e["result"] == "success":
            if not serial:
                raise ApiError(422, "validation_error",
                               f"Success receipt for {e['instruction_no']} needs a bank serial.")
            if serial in seen_serials:
                raise ApiError(
                    422, "bank_serial_conflict",
                    f"Bank serial {serial} is repeated inside this file.",
                )
            seen_serials.add(serial)

    fingerprint = _receipt_fingerprint(entries)

    with write_tx(conn):
        # Exact resend of a previously *accepted* file: replay, no side
        # effects.  A rejected file's fingerprint does not qualify: the same
        # flawed content must be re-validated and rejected again.
        previous = conn.execute(
            "SELECT * FROM receipt_imports WHERE content_sha256 = ? AND accepted = 1",
            (fingerprint,),
        ).fetchone()
        if previous is not None:
            return {
                "import_no": previous["import_no"],
                "replayed": True,
                "accepted": bool(previous["accepted"]),
                "receipt_count": previous["receipt_count"],
            }

        # Phase 1: validate every entry against current state.  Nothing is
        # written until the whole file is known to be valid.
        resolved: list[tuple[dict[str, Any], sqlite3.Row, sqlite3.Row]] = []
        for e in entries:
            instruction = _instruction(conn, e["instruction_no"])
            if instruction is None:
                raise ApiError(
                    404, "unknown_instruction",
                    f"Unknown instruction {e['instruction_no']}; the whole file was rejected.",
                )
            batch = conn.execute(
                "SELECT batch_no FROM payment_batches WHERE id = ?",
                (instruction["batch_id"],),
            ).fetchone()
            if batch["batch_no"] != e["batch_no"]:
                raise ApiError(
                    422, "batch_mismatch",
                    f"Instruction {e['instruction_no']} does not belong to batch "
                    f"{e['batch_no']}; the whole file was rejected.",
                )
            if instruction["amount_cents"] != e["amount_cents"]:
                raise ApiError(
                    422, "amount_mismatch",
                    f"Receipt amount for {e['instruction_no']} does not match the instruction; "
                    "the whole file was rejected.",
                )
            prior = conn.execute(
                "SELECT * FROM receipts WHERE instruction_id = ?", (instruction["id"],)
            ).fetchone()
            if prior is not None:
                if prior["result"] != e["result"] or prior["bank_serial"] != e.get("bank_serial"):
                    raise ApiError(
                        409, "receipt_contradiction",
                        f"Instruction {e['instruction_no']} already has a confirmed "
                        f"{prior['result']} receipt; the whole file was rejected.",
                    )
                # Same content for an already-confirmed instruction inside a
                # different file: treat as contradiction rather than silently
                # double-recording.  An exact whole-file resend was handled above.
                raise ApiError(
                    409, "receipt_contradiction",
                    f"Instruction {e['instruction_no']} is already confirmed; resend the original "
                    "file to replay it. The whole file was rejected.",
                )
            if e["result"] == "success":
                clash = conn.execute(
                    "SELECT instruction_id FROM receipts WHERE bank_serial = ?",
                    (e["bank_serial"],),
                ).fetchone()
                if clash is not None:
                    raise ApiError(
                        409, "bank_serial_conflict",
                        f"Bank serial {e['bank_serial']} was already used for another instruction; "
                        "the whole file was rejected.",
                    )
            resolved.append((e, instruction, batch))

        # Phase 2: apply.  Every instruction here is still 'waiting' (a prior
        # terminal receipt would have been rejected above).
        import_no = _next_no(conn, "receipt_imports", "import_no", "RCPT")
        import_id = new_id()
        ts = now()
        # The import row is the parent of every receipt, so insert it first.
        conn.execute(
            "INSERT INTO receipt_imports(id, import_no, accepted, content_sha256, receipt_count, "
            "reject_reason, created_by, created_at) VALUES (?, ?, 1, ?, ?, NULL, ?, ?)",
            (import_id, import_no, fingerprint, len(entries), actor, ts),
        )
        for e, instruction, _batch in resolved:
            conn.execute(
                "INSERT INTO receipts(id, import_id, batch_id, instruction_id, amount_cents, "
                "result, bank_serial, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    new_id(),
                    import_id,
                    instruction["batch_id"],
                    instruction["id"],
                    e["amount_cents"],
                    e["result"],
                    e.get("bank_serial"),
                    ts,
                ),
            )
            if e["result"] == "success":
                conn.execute(
                    "UPDATE payment_instructions SET status='succeeded' WHERE id = ?",
                    (instruction["id"],),
                )
                conn.execute(
                    "UPDATE funding_occupations SET state='spent', updated_at=? "
                    "WHERE instruction_id = ? AND state='held'",
                    (ts, instruction["id"]),
                )
                conn.execute(
                    "UPDATE instruction_payables SET state='settled' "
                    "WHERE instruction_id = ? AND state='held'",
                    (instruction["id"],),
                )
                conn.execute(
                    "UPDATE payables SET status='settled' WHERE id IN ("
                    "SELECT payable_id FROM instruction_payables WHERE instruction_id = ?)",
                    (instruction["id"],),
                )
            else:
                conn.execute(
                    "UPDATE payment_instructions SET status='failed' WHERE id = ?",
                    (instruction["id"],),
                )
                # Release the funding hold: capacity becomes available again.
                conn.execute(
                    "UPDATE funding_occupations SET state='released', updated_at=? "
                    "WHERE instruction_id = ? AND state='held'",
                    (ts, instruction["id"]),
                )
                # Release the payables: they can enter a new batch, and the new
                # instruction will snapshot the payee's current account.
                conn.execute(
                    "UPDATE instruction_payables SET state='released' "
                    "WHERE instruction_id = ? AND state='held'",
                    (instruction["id"],),
                )
                conn.execute(
                    "UPDATE payables SET status='pending' WHERE id IN ("
                    "SELECT payable_id FROM instruction_payables WHERE instruction_id = ?)",
                    (instruction["id"],),
                )
    return {
        "import_no": import_no,
        "replayed": False,
        "accepted": True,
        "receipt_count": len(entries),
        "results": [
            {"instruction_no": e["instruction_no"], "result": e["result"]}
            for e, _i, _b in resolved
        ],
    }


def record_rejected_import(
    conn: sqlite3.Connection, entries: list[dict[str, Any]], reason: str, actor: str
) -> None:
    """Persist a rejected file for the audit trail.  Best effort, separate
    transaction so it never masks the original validation error."""

    fingerprint = _receipt_fingerprint(entries)
    try:
        with write_tx(conn):
            prior = conn.execute(
                "SELECT 1 FROM receipt_imports WHERE content_sha256 = ?", (fingerprint,)
            ).fetchone()
            if prior is not None:
                return
            import_no = _next_no(conn, "receipt_imports", "import_no", "RCPT")
            conn.execute(
                "INSERT INTO receipt_imports(id, import_no, accepted, content_sha256, receipt_count, "
                "reject_reason, created_by, created_at) VALUES (?, ?, 0, ?, ?, ?, ?, ?)",
                (new_id(), import_no, fingerprint, len(entries), reason, actor, now()),
            )
    except sqlite3.Error:
        # Audit persistence must not turn a clean 4xx into a 5xx.
        pass
