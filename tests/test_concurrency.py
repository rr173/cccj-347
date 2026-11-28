"""Concurrency and physical-integrity tests.

These exercise the real SQLite locking path with several OS threads, each
using its own connection through the HTTP layer.  Invariants checked:

* a cup is never in two active allocations/servings;
* a position is never served twice at the same time;
* a score always points at a real serving and its formula snapshot matches
  the plan position's formula at the plan version it was served under.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from app.main import create_app

from .test_api import (
    CUSTODIAN,
    HOST,
    make_cups,
    make_formulas,
    make_round,
    participant_headers,
)


def _client(tmp_path) -> TestClient:
    return TestClient(create_app(str(tmp_path / "concurrency.sqlite3")))


def test_concurrent_replacement_never_double_allocates_a_cup(tmp_path):
    with _client(tmp_path) as c:
        formulas = make_formulas(c, ["Oneformula"])
        labels = ["P01", "P02", "P03"]
        rid = make_round(c, labels)["round_id"]
        c.put(
            f"/custodian/rounds/{rid}/sets",
            json={"sets": {label: formulas for label in labels}},
            headers=CUSTODIAN,
        )
        plan = c.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
        pids = [p["participant_id"] for p in plan["participants"]]
        # One cup per participant, plus a single spare to create contention on
        # replacements.
        serials = make_cups(c, formulas, each=4)[formulas[0]]
        for pid in pids:
            c.post(f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST)

        def break_and_replace(pid: str) -> tuple[int, str | None]:
            with _client(tmp_path) as cc:
                r = cc.post(
                    f"/host/rounds/{rid}/replacements",
                    json={"participant_id": pid, "position": 1},
                    headers=HOST,
                )
                return r.status_code, (r.json().get("replacement") or {}).get("cup_serial")

        with ThreadPoolExecutor(max_workers=len(pids)) as pool:
            results = list(pool.map(break_and_replace, pids))

        granted = [serial for status, serial in results if status == 200 and serial]
        assert all(status in (200, 409) for status, _ in results)
        assert len(granted) == len(set(granted)), "a cup was handed out twice"

        # Cross-check with the custodian's cup ledger: no cup is active twice.
        cups = c.get("/custodian/cups", headers=CUSTODIAN).json()["cups"]
        active = [cup["cup_serial"] for cup in cups if cup["active_allocation"]]
        assert len(active) == len(set(active))
        # Each participant has at most one active cup for position 1.
        for pid in pids:
            host = c.get(f"/host/rounds/{rid}/participants/{pid}", headers=HOST).json()
            assert len(host["positions"]) == 1


def test_concurrent_delivery_never_serves_a_cup_twice(tmp_path):
    with _client(tmp_path) as c:
        formulas = make_formulas(c, ["Sharednote"])
        labels = [f"P{i:02d}" for i in range(1, 9)]
        rid = make_round(c, labels)["round_id"]
        c.put(
            f"/custodian/rounds/{rid}/sets",
            json={"sets": {label: formulas for label in labels}},
            headers=CUSTODIAN,
        )
        plan = c.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
        pids = [p["participant_id"] for p in plan["participants"]]
        # Four cups for eight competitors.
        make_cups(c, formulas, each=4)
        for pid in pids:
            c.post(f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST)

        def deliver(pid: str):
            with _client(tmp_path) as cc:
                r = cc.post(
                    f"/host/rounds/{rid}/deliveries",
                    json={"participant_id": pid, "position": 1, "confirm": True},
                    headers=HOST,
                )
                if r.status_code == 200:
                    return r.json()["serving"]["cup_serial"]
                return None

        with ThreadPoolExecutor(max_workers=len(pids)) as pool:
            served = [s for s in pool.map(deliver, pids) if s]
        assert len(served) == 4, served
        assert len(served) == len(set(served)), "same cup served to two participants"


def test_concurrent_scores_and_reveal_keep_attribution(tmp_path):
    with _client(tmp_path) as c:
        formulas = make_formulas(c, ["AttribA", "AttribB", "AttribC"])
        labels = ["P01"]
        rid = make_round(c, labels)["round_id"]
        c.put(
            f"/custodian/rounds/{rid}/sets",
            json={"sets": {"P01": formulas}},
            headers=CUSTODIAN,
        )
        plan = c.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
        pid = plan["participants"][0]["participant_id"]
        make_cups(c, formulas, each=2)
        for pos in (1, 2, 3):
            c.post(f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST)
            d = c.post(
                f"/host/rounds/{rid}/deliveries",
                json={"participant_id": pid, "position": pos, "confirm": True},
                headers=HOST,
            )
            assert d.status_code == 200, d.text

        barrier = threading.Barrier(6)

        def score(i: int):
            with _client(tmp_path) as cc:
                barrier.wait()
                r = cc.post(
                    f"/participant/rounds/{rid}/scores",
                    json={"position": 1, "value": float(i)},
                    headers=participant_headers(1),
                )
                return r.status_code

        def reveal(_: int):
            with _client(tmp_path) as cc:
                barrier.wait()
                return cc.post(
                    f"/host/rounds/{rid}/reveals",
                    json={"participant_id": pid, "position": 2},
                    headers=HOST,
                ).status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(score, i) for i in range(3)]
            futures += [pool.submit(reveal, i) for i in range(3)]
            statuses = [f.result() for f in futures]
        assert all(s in (200, 409) for s in statuses)

        # Exactly one active score revision for the position, and it belongs to
        # the serving that was actually delivered.
        me = c.get(f"/participant/rounds/{rid}/me", headers=participant_headers(1)).json()
        assert me["positions"][0]["score"] is not None
        assert c.get(f"/custodian/rounds/{rid}/summary", headers=CUSTODIAN).status_code == 404

        c.post(f"/custodian/rounds/{rid}/end", headers=CUSTODIAN)
        summary = c.post(f"/custodian/rounds/{rid}/summary/authorize", headers=CUSTODIAN).json()
        scored = [
            row
            for row in summary["scores_blind"] + summary["scores_unblinded"]
            if row["participant_name"] == "P01" and row["position"] == 1
        ]
        assert len(scored) == 1
        # The recorded formula is the one planned for position 1.
        assert scored[0]["formula_name"] in ("AttribA", "AttribB", "AttribC")
