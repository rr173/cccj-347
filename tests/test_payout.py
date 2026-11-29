"""Honorarium settlement tests.

Covers the full offline bank-list lifecycle: payee registry with updatable
accounts, round payable registration for participants who actually received a
cup, max-flow funding allocation (including the "broad funding must not be
spent first" greedy trap), frozen bank files, partial receipt outcomes with
all-or-nothing import validation, release-and-repay after a failure, and
concurrency/restart safety.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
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


@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "payout.sqlite3")
    app = create_app(db_path)
    with TestClient(app) as c:
        yield c


_round_counter = {"n": 0}


def _ended_round(client: TestClient, labels: list[str], n_formulas: int = 1,
                 *, serve: set[str] | None = None, return_after: set[str] | None = None) -> dict:
    """Create an ended round.  Every label in ``serve`` gets at least one
    actual cup hand-over; labels outside it only exist on the roster (cup
    prepared but never handed over).  Labels in ``return_after`` hand the cup
    straight back, which must not remove their payable."""

    serve = set(labels if serve is None else serve)
    return_after = return_after or set()
    _round_counter["n"] += 1
    tag = _round_counter["n"]
    formula_names = [f"Formula-{tag}-{i}" for i in range(n_formulas)]
    formulas = make_formulas(client, formula_names)
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {label: formulas for label in labels}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
    pids = {p["display_name"]: p["participant_id"] for p in plan["participants"]}
    make_cups(client, formulas, each=len(labels) + 1)
    for label in labels:
        pid = pids[label]
        if label not in serve:
            # A cup is allocated (prepared) but never handed over: no serving.
            client.post(
                f"/host/rounds/{rid}/allocations",
                json={"participant_id": pid},
                headers=HOST,
            )
            continue
        for position in range(1, n_formulas + 1):
            client.post(
                f"/host/rounds/{rid}/allocations",
                json={"participant_id": pid},
                headers=HOST,
            )
            client.post(
                f"/host/rounds/{rid}/deliveries",
                json={"participant_id": pid, "position": position, "confirm": True},
                headers=HOST,
            )
        if label in return_after:
            client.post(
                f"/host/rounds/{rid}/returns",
                json={"participant_id": pid, "position": 1},
                headers=HOST,
            )
    r = client.post(f"/custodian/rounds/{rid}/end", headers=CUSTODIAN)
    assert r.status_code == 200, r.text
    return {"round_id": rid, "participant_ids": pids}


def _payee(client: TestClient, name: str, account: str) -> dict:
    r = client.post(
        "/custodian/payees",
        json={"display_name": name, "account": account},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _funding(client: TestClient, label: str, amount: int, rounds: list[str]) -> dict:
    r = client.post(
        "/custodian/fundings",
        json={"label": label, "amount_cents": amount, "allowed_round_ids": rounds},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _register(client: TestClient, rid: str, amount: int, mapping: dict[str, str]) -> dict:
    r = client.post(
        f"/custodian/rounds/{rid}/payables",
        json={
            "amount_cents": amount,
            "attributions": [
                {"participant_id": pid, "payee_id": payee} for pid, payee in mapping.items()
            ],
        },
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Payees and access control
# ---------------------------------------------------------------------------


def test_payee_account_updatable_but_settlement_is_custodian_only(client):
    payee = _payee(client, "Aroma tester 1", "ACCT-0001")
    assert payee["payee_no"] == "PAYEE-000001"
    r = client.put(
        f"/custodian/payees/{payee['payee_id']}/account",
        json={"account": "ACCT-9999"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 200
    assert r.json()["account"] == "ACCT-9999"
    # Other roles cannot reach any settlement surface.
    for path in ("/custodian/payees", "/custodian/fundings", "/custodian/payables",
                 "/custodian/payment-batches"):
        assert client.get(path, headers=participant_headers(1)).status_code == 403
        assert client.get(path, headers=HOST).status_code == 403
    # Anonymous is rejected.
    assert client.get("/custodian/payables").status_code == 401


def test_payee_cross_round_identity_is_explicit_not_inferred(client):
    # Each participant token binds to one round, so the two rounds use
    # different roster labels; identity across rounds is still fully
    # explicit through the payee id rather than inferred from any name.
    r1 = _ended_round(client, ["P01"])
    r2 = _ended_round(client, ["P02"])
    # Two different rounds can point their payable at the same payee or at
    # different payees: the system never infers identity from a nickname.
    pa = _payee(client, "Person A", "ACCT-A")
    pb = _payee(client, "Person B", "ACCT-B")
    _register(client, r1["round_id"], 100, {r1["participant_ids"]["P01"]: pa["payee_id"]})
    _register(client, r2["round_id"], 200, {r2["participant_ids"]["P02"]: pb["payee_id"]})
    rows = client.get("/custodian/payables", headers=CUSTODIAN).json()["payables"]
    payees = {row["round_id"]: row["payee_id"] for row in rows}
    assert payees[r1["round_id"]] == pa["payee_id"]
    assert payees[r2["round_id"]] == pb["payee_id"]


# ---------------------------------------------------------------------------
# Registration rules
# ---------------------------------------------------------------------------


def test_registration_covers_only_actual_handovers_including_returns(client):
    info = _ended_round(
        client, ["P01", "P02", "P03"], serve={"P01", "P02"}, return_after={"P02"}
    )
    pids = info["participant_ids"]
    pa, pb, pc = (_payee(client, n, acct) for n, acct in (
        ("a", "A1"), ("b", "B1"), ("c", "C1")))
    # P03 only had a cup prepared, never handed over: including them is wrong.
    r = client.post(
        f"/custodian/rounds/{info['round_id']}/payables",
        json={"amount_cents": 500, "attributions": [
            {"participant_id": pids["P01"], "payee_id": pa["payee_id"]},
            {"participant_id": pids["P02"], "payee_id": pb["payee_id"]},
            {"participant_id": pids["P03"], "payee_id": pc["payee_id"]},
        ]},
        headers=CUSTODIAN,
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "attribution_mismatch"
    assert r.json()["error"]["missing_participant_ids"] == []
    assert r.json()["error"]["extra_participant_ids"] == [pids["P03"]]
    # Missing P02 (whose cup was returned) is also wrong.
    r = client.post(
        f"/custodian/rounds/{info['round_id']}/payables",
        json={"amount_cents": 500, "attributions": [
            {"participant_id": pids["P01"], "payee_id": pa["payee_id"]},
        ]},
        headers=CUSTODIAN,
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "attribution_mismatch"
    # Exact set succeeds, even though P02 returned the cup and nobody scored.
    reg = _register(client, info["round_id"], 500, {
        pids["P01"]: pa["payee_id"], pids["P02"]: pb["payee_id"]})
    assert reg["payable_count"] == 2


def test_registration_is_once_per_round_and_requires_ended_round(client):
    info = _ended_round(client, ["P01"])
    pa = _payee(client, "a", "A1")
    _register(client, info["round_id"], 100,
              {info["participant_ids"]["P01"]: pa["payee_id"]})
    r = client.post(
        f"/custodian/rounds/{info['round_id']}/payables",
        json={"amount_cents": 100, "attributions": [
            {"participant_id": info["participant_ids"]["P01"], "payee_id": pa["payee_id"]}]},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "payables_already_registered"

    # A round still running cannot be registered.
    running = make_round(client, ["P02"])["round_id"]
    payee = _payee(client, "b", "B1")
    r = client.post(
        f"/custodian/rounds/{running}/payables",
        json={"amount_cents": 100, "attributions": [
            {"participant_id": "x", "payee_id": payee["payee_id"]}]},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "round_not_ended"


def test_payable_attribution_and_amount_are_immutable(client):
    info = _ended_round(client, ["P01"])
    pa = _payee(client, "a", "A1")
    pb = _payee(client, "b", "B1")
    _register(client, info["round_id"], 100,
              {info["participant_ids"]["P01"]: pa["payee_id"]})
    # Direct DB writer cannot rewrite the attribution or amount either.
    from app.db import connect
    conn = connect(client.app.state.db_path)
    try:
        payable = conn.execute("SELECT id FROM payables").fetchone()
        with pytest.raises(Exception):
            conn.execute("UPDATE payables SET payee_id = ? WHERE id = ?",
                         (pb["payee_id"], payable["id"]))
        with pytest.raises(Exception):
            conn.execute("UPDATE payables SET amount_cents = 999 WHERE id = ?",
                         (payable["id"],))
        with pytest.raises(Exception):
            conn.execute("DELETE FROM payables WHERE id = ?", (payable["id"],))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Batch generation and funding allocation
# ---------------------------------------------------------------------------


def _setup_two_rounds(client: TestClient):
    # Disjoint rosters: one participant token can only bind one round.
    r1 = _ended_round(client, ["P01", "P02"])
    r2 = _ended_round(client, ["P03", "P04"])
    p1 = _payee(client, "tester 1", "ACCT-1")
    p2 = _payee(client, "tester 2", "ACCT-2")
    _register(client, r1["round_id"], 1000, {
        r1["participant_ids"]["P01"]: p1["payee_id"],
        r1["participant_ids"]["P02"]: p2["payee_id"],
    })
    # The same payee can receive payables earned in different rounds; this one
    # gets two payables that must merge into a single transfer instruction.
    _register(client, r2["round_id"], 1000, {
        r2["participant_ids"]["P03"]: p1["payee_id"],
        r2["participant_ids"]["P04"]: p2["payee_id"],
    })
    return r1, r2, p1, p2


def test_batch_merges_per_payee_and_freezes_bank_file(client):
    r1, _r2, p1, p2 = _setup_two_rounds(client)
    f = _funding(client, "general grant", 5000, [r1["round_id"], _r2["round_id"]])
    r = client.post(
        "/custodian/payment-batches",
        json={"round_ids": [r1["round_id"], _r2["round_id"]]},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    batch = r.json()
    # P01 appears in both rounds but gets ONE consolidated instruction (2000).
    assert len(batch["instructions"]) == 2
    by_payee = {i["payee_id"]: i for i in batch["instructions"]}
    assert by_payee[p1["payee_id"]]["amount_cents"] == 2000
    assert by_payee[p2["payee_id"]]["amount_cents"] == 2000
    assert len(by_payee[p1["payee_id"]]["payables"]) == 2

    # The bank file carries only instruction id, account, amount.
    dl = client.get(f"/custodian/payment-batches/{batch['batch_no']}/bank-file",
                    headers=CUSTODIAN)
    assert dl.status_code == 200
    text = dl.text
    assert "ACCT-1" in text and "ACCT-2" in text
    for forbidden in ("P01", "tester", "participant", "round"):
        assert forbidden not in text
    # Re-download is byte-identical.
    dl2 = client.get(f"/custodian/payment-batches/{batch['batch_no']}/bank-file",
                     headers=CUSTODIAN)
    assert dl2.text == text
    assert dl2.headers["x-content-sha256"] == batch["file_sha256"]
    # Funding now holds 4000 (two rounds, four payables of 1000), nothing spent.
    funds = {x["funding_id"]: x for x in client.get("/custodian/fundings",
                                                    headers=CUSTODIAN).json()["fundings"]}
    assert funds[f["funding_id"]]["held_cents"] == 4000
    assert funds[f["funding_id"]]["available_cents"] == 1000
    # Payables are in transit and cannot enter another batch.
    again = client.post("/custodian/payment-batches",
                        json={"round_ids": [r1["round_id"]]}, headers=CUSTODIAN)
    assert again.status_code == 409 and again.json()["error"]["code"] == "no_pending_payables"


def test_allocation_splits_one_payable_across_fundings(client):
    r1 = _ended_round(client, ["P01"])
    p1 = _payee(client, "tester 1", "ACCT-1")
    _register(client, r1["round_id"], 1000,
              {r1["participant_ids"]["P01"]: p1["payee_id"]})
    f1 = _funding(client, "small A", 400, [r1["round_id"]])
    f2 = _funding(client, "small B", 600, [r1["round_id"]])
    r = client.post("/custodian/payment-batches",
                    json={"round_ids": [r1["round_id"]]}, headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    instruction = r.json()["instructions"][0]
    used = {o["funding_id"]: o["amount_cents"] for o in instruction["funding_occupations"]}
    assert used == {f1["funding_id"]: 400, f2["funding_id"]: 600}
    # Per-payable breakdown answers "which funding actually paid this payable".
    detail = client.get(f"/custodian/payment-batches/{r.json()['batch_no']}",
                        headers=CUSTODIAN).json()
    breakdown = detail["instructions"][0]["payables"][0]["funding_allocations"]
    assert sum(b["amount_cents"] for b in breakdown) == 1000
    assert {b["funding_no"] for b in breakdown} == {f1["funding_no"], f2["funding_no"]}


def test_allocation_does_not_waste_the_broad_funding(client):
    # Round R1 can only be paid by the broad funding; R2 can use either.
    # Greedily spending the broad funding on R2 would make R1 uncoverable;
    # the max-flow allocator must reserve it for R1.
    r1 = _ended_round(client, ["P01"])
    r2 = _ended_round(client, ["P02"])
    p1 = _payee(client, "tester 1", "ACCT-1")
    p2 = _payee(client, "tester 2", "ACCT-2")
    _register(client, r1["round_id"], 1000,
              {r1["participant_ids"]["P01"]: p1["payee_id"]})
    _register(client, r2["round_id"], 1000,
              {r2["participant_ids"]["P02"]: p2["payee_id"]})
    broad = _funding(client, "broad (both rounds)", 1000,
                     [r1["round_id"], r2["round_id"]])
    narrow = _funding(client, "narrow (R2 only)", 1000, [r2["round_id"]])
    r = client.post("/custodian/payment-batches",
                    json={"round_ids": [r1["round_id"], r2["round_id"]]},
                    headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    batch = r.json()
    occupiers = {}
    for ins in batch["instructions"]:
        for occ in ins["funding_occupations"]:
            occupiers.setdefault(occ["funding_id"], 0)
            occupiers[occ["funding_id"]] += occ["amount_cents"]
    # Both fundings are fully used; the broad one carries the R1-only payable
    # while the narrow one covers the payable that had a choice.
    assert occupiers == {broad["funding_id"]: 1000, narrow["funding_id"]: 1000}
    r1_detail = next(
        ins for ins in batch["instructions"] if ins["payee_id"] == p1["payee_id"]
    )
    assert [o["funding_id"] for o in r1_detail["funding_occupations"]] == [broad["funding_id"]]


def test_infeasible_cover_fails_whole_generation_without_occupying(client):
    r1 = _ended_round(client, ["P01", "P02"])
    p1 = _payee(client, "tester 1", "ACCT-1")
    p2 = _payee(client, "tester 2", "ACCT-2")
    _register(client, r1["round_id"], 1000, {
        r1["participant_ids"]["P01"]: p1["payee_id"],
        r1["participant_ids"]["P02"]: p2["payee_id"]})
    funding = _funding(client, "undersized", 1500, [r1["round_id"]])
    r = client.post("/custodian/payment-batches",
                    json={"round_ids": [r1["round_id"]]}, headers=CUSTODIAN)
    assert r.status_code == 422 and r.json()["error"]["code"] == "insufficient_funding"
    # Nothing was occupied and no batch exists.
    funds = {f["funding_id"]: f for f in
             client.get("/custodian/fundings", headers=CUSTODIAN).json()["fundings"]}
    assert funds[funding["funding_id"]]["available_cents"] == 1500
    assert client.get("/custodian/payment-batches", headers=CUSTODIAN).json() == {
        "payment_batches": []}
    progress = client.get("/custodian/payables", headers=CUSTODIAN).json()
    assert progress["pending"]["count"] == 2
    assert progress["in_transit"]["count"] == 0


def test_funding_round_scope_is_enforced(client):
    r1 = _ended_round(client, ["P01"])
    r2 = _ended_round(client, ["P02"])
    p1 = _payee(client, "tester 1", "ACCT-1")
    _register(client, r2["round_id"], 1000,
              {r2["participant_ids"]["P02"]: p1["payee_id"]})
    _funding(client, "R1 only", 5000, [r1["round_id"]])
    r = client.post("/custodian/payment-batches",
                    json={"round_ids": [r2["round_id"]]}, headers=CUSTODIAN)
    assert r.status_code == 422 and r.json()["error"]["code"] == "insufficient_funding"

# ---------------------------------------------------------------------------
# Receipts: success, failure, resend, contradiction, repay
# ---------------------------------------------------------------------------


def test_partial_receipt_then_repay_uses_current_account(client):
    r1 = _ended_round(client, ["P01", "P02"])
    p1 = _payee(client, "tester 1", "ACCT-OLD-1")
    p2 = _payee(client, "tester 2", "ACCT-OLD-2")
    funding = _funding(client, "grant", 5000, [r1["round_id"]])
    _register(client, r1["round_id"], 1000, {
        r1["participant_ids"]["P01"]: p1["payee_id"],
        r1["participant_ids"]["P02"]: p2["payee_id"]})
    batch = client.post("/custodian/payment-batches",
                        json={"round_ids": [r1["round_id"]]}, headers=CUSTODIAN).json()
    instructions = {i["payee_id"]: i for i in batch["instructions"]}
    i1, i2 = instructions[p1["payee_id"]], instructions[p2["payee_id"]]
    bn = batch["batch_no"]

    # First receipt file: one success, one failure.
    r = client.post("/custodian/receipt-imports", json={"receipts": [
        {"batch_no": bn, "instruction_no": i1["instruction_no"],
         "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-0001"},
        {"batch_no": bn, "instruction_no": i2["instruction_no"],
         "amount_cents": 1000, "result": "failure"},
    ]}, headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    assert r.json()["accepted"] is True and r.json()["replayed"] is False

    detail = client.get(f"/custodian/payment-batches/{bn}", headers=CUSTODIAN).json()
    statuses = {i["instruction_no"]: i["status"] for i in detail["instructions"]}
    assert statuses[i1["instruction_no"]] == "succeeded"
    assert statuses[i2["instruction_no"]] == "failed"

    progress = client.get("/custodian/payables", headers=CUSTODIAN).json()
    assert progress["settled"]["count"] == 1
    assert progress["pending"]["count"] == 1  # failed one released
    funds = {f["funding_id"]: f for f in
             client.get("/custodian/fundings", headers=CUSTODIAN).json()["fundings"]}
    f = funds[funding["funding_id"]]
    assert f["spent_cents"] == 1000
    assert f["held_cents"] == 0
    assert f["available_cents"] == 4000  # released capacity is usable again

    # The failed old instruction cannot settle anything new.
    r = client.post("/custodian/receipt-imports", json={"receipts": [
        {"batch_no": bn, "instruction_no": i2["instruction_no"],
         "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-0002"},
    ]}, headers=CUSTODIAN)
    assert r.status_code == 409 and r.json()["error"]["code"] == "receipt_contradiction"

    # Update the payee's account; the new instruction must snapshot the new one.
    client.put(f"/custodian/payees/{p2['payee_id']}/account",
               json={"account": "ACCT-NEW-2"}, headers=CUSTODIAN)
    batch2 = client.post("/custodian/payment-batches",
                         json={"round_ids": [r1["round_id"]]}, headers=CUSTODIAN).json()
    assert len(batch2["instructions"]) == 1
    new_ins = batch2["instructions"][0]
    assert new_ins["account"] == "ACCT-NEW-2"
    assert new_ins["amount_cents"] == 1000
    # The old frozen instruction still carries the old account.
    old_detail = client.get(f"/custodian/payment-batches/{bn}",
                            headers=CUSTODIAN).json()
    old_i2 = next(i for i in old_detail["instructions"]
                  if i["instruction_no"] == i2["instruction_no"])
    assert old_i2["account"] == "ACCT-OLD-2"
    assert old_i2["status"] == "failed"

    r = client.post("/custodian/receipt-imports", json={"receipts": [
        {"batch_no": batch2["batch_no"], "instruction_no": new_ins["instruction_no"],
         "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-0003"},
    ]}, headers=CUSTODIAN)
    assert r.status_code == 201
    progress = client.get("/custodian/payables", headers=CUSTODIAN).json()
    assert progress["settled"]["count"] == 2
    assert progress["pending"]["count"] == 0
    assert progress["in_transit"]["count"] == 0


def test_receipt_file_rejections_are_all_or_nothing(client):
    r1 = _ended_round(client, ["P01", "P02"])
    p1 = _payee(client, "tester 1", "ACCT-1")
    p2 = _payee(client, "tester 2", "ACCT-2")
    _funding(client, "grant", 5000, [r1["round_id"]])
    _register(client, r1["round_id"], 1000, {
        r1["participant_ids"]["P01"]: p1["payee_id"],
        r1["participant_ids"]["P02"]: p2["payee_id"]})
    batch = client.post("/custodian/payment-batches",
                        json={"round_ids": [r1["round_id"]]}, headers=CUSTODIAN).json()
    i1, i2 = batch["instructions"]
    bn = batch["batch_no"]

    def reject(payload, code):
        r = client.post("/custodian/receipt-imports",
                        json={"receipts": payload}, headers=CUSTODIAN)
        assert r.status_code in (404, 409, 422), r.text
        assert r.json()["error"]["code"] == code

    # Unknown instruction.
    reject([{"batch_no": bn, "instruction_no": "BATCH-999999-IN-001",
             "amount_cents": 1000, "result": "failure"}], "unknown_instruction")
    # Amount mismatch.
    reject([{"batch_no": bn, "instruction_no": i1["instruction_no"],
             "amount_cents": 999, "result": "failure"}], "amount_mismatch")
    # Success without a bank serial.
    reject([{"batch_no": bn, "instruction_no": i1["instruction_no"],
             "amount_cents": 1000, "result": "success"}], "validation_error")
    # A good entry plus a bad one in the same file: the good one must not apply.
    reject([
        {"batch_no": bn, "instruction_no": i1["instruction_no"],
         "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-X"},
        {"batch_no": bn, "instruction_no": i2["instruction_no"],
         "amount_cents": 1, "result": "failure"},
    ], "amount_mismatch")
    detail = client.get(f"/custodian/payment-batches/{bn}", headers=CUSTODIAN).json()
    assert all(i["status"] == "waiting" for i in detail["instructions"])

    # A valid file now succeeds; reusing its serial in another file conflicts.
    ok = client.post("/custodian/receipt-imports", json={"receipts": [
        {"batch_no": bn, "instruction_no": i1["instruction_no"],
         "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-X"},
    ]}, headers=CUSTODIAN)
    assert ok.status_code == 201
    reject([
        {"batch_no": bn, "instruction_no": i2["instruction_no"],
         "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-X"},
    ], "bank_serial_conflict")
    # Contradictory result for the confirmed instruction.
    reject([
        {"batch_no": bn, "instruction_no": i1["instruction_no"],
         "amount_cents": 1000, "result": "failure"},
    ], "receipt_contradiction")


def test_exact_resend_is_idempotent_and_timeout_cannot_repay(client):
    r1 = _ended_round(client, ["P01"])
    p1 = _payee(client, "tester 1", "ACCT-1")
    _funding(client, "grant", 5000, [r1["round_id"]])
    _register(client, r1["round_id"], 1000,
              {r1["participant_ids"]["P01"]: p1["payee_id"]})
    batch = client.post("/custodian/payment-batches",
                        json={"round_ids": [r1["round_id"]]}, headers=CUSTODIAN).json()
    ins = batch["instructions"][0]
    payload = {"receipts": [
        {"batch_no": batch["batch_no"], "instruction_no": ins["instruction_no"],
         "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-1"}]}
    first = client.post("/custodian/receipt-imports", json=payload, headers=CUSTODIAN)
    assert first.status_code == 201 and first.json()["replayed"] is False
    again = client.post("/custodian/receipt-imports", json=payload, headers=CUSTODIAN)
    assert again.status_code == 201
    assert again.json()["replayed"] is True
    assert again.json()["import_no"] == first.json()["import_no"]
    # Exactly one receipt row survived.
    from app.db import connect
    conn = connect(client.app.state.db_path)
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM receipts").fetchone()["n"] == 1
    finally:
        conn.close()

    # While waiting, a timeout must not allow re-payment: held payables stay
    # excluded from new batches until an explicit receipt arrives.
    r2 = _ended_round(client, ["P02"])
    p2 = _payee(client, "tester 2", "ACCT-2")
    _funding(client, "grant 2", 5000, [r2["round_id"]])
    _register(client, r2["round_id"], 700,
              {r2["participant_ids"]["P02"]: p2["payee_id"]})
    b2 = client.post("/custodian/payment-batches",
                     json={"round_ids": [r2["round_id"]]}, headers=CUSTODIAN).json()
    waiting = b2["instructions"][0]
    # Trying to generate again while the instruction has no receipt is a no-op
    # conflict, not a second transfer.
    r = client.post("/custodian/payment-batches",
                    json={"round_ids": [r2["round_id"]]}, headers=CUSTODIAN)
    assert r.status_code == 409 and r.json()["error"]["code"] == "no_pending_payables"
    detail = client.get(f"/custodian/payment-batches/{b2['batch_no']}",
                        headers=CUSTODIAN).json()
    assert detail["instructions"][0]["instruction_no"] == waiting["instruction_no"]


# ---------------------------------------------------------------------------
# Persistence and concurrency
# ---------------------------------------------------------------------------


def test_state_survives_restart(tmp_path):
    db_path = str(tmp_path / "restart.sqlite3")
    with TestClient(create_app(db_path)) as c:
        info = _ended_round(c, ["P01"])
        p1 = _payee(c, "tester 1", "ACCT-1")
        _funding(c, "grant", 5000, [info["round_id"]])
        _register(c, info["round_id"], 1000,
                  {info["participant_ids"]["P01"]: p1["payee_id"]})
        batch = c.post("/custodian/payment-batches",
                       json={"round_ids": [info["round_id"]]}, headers=CUSTODIAN).json()
        bn = batch["batch_no"]
    # Reopen the same database file with a brand-new app.
    with TestClient(create_app(db_path)) as c:
        detail = c.get(f"/custodian/payment-batches/{bn}", headers=CUSTODIAN).json()
        assert detail["instructions"][0]["status"] == "waiting"
        dl = c.get(f"/custodian/payment-batches/{bn}/bank-file", headers=CUSTODIAN)
        assert dl.status_code == 200 and "ACCT-1" in dl.text
        r = c.post("/custodian/receipt-imports", json={"receipts": [
            {"batch_no": bn,
             "instruction_no": detail["instructions"][0]["instruction_no"],
             "amount_cents": 1000, "result": "success", "bank_serial": "BANK-SN-R"}]},
            headers=CUSTODIAN)
        assert r.status_code == 201
        progress = c.get("/custodian/payables", headers=CUSTODIAN).json()
        assert progress["settled"]["count"] == 1


def test_concurrent_generation_never_double_spends(tmp_path):
    db_path = str(tmp_path / "conc.sqlite3")
    with TestClient(create_app(db_path)) as c:
        info = _ended_round(c, ["P01", "P02"])
        p1 = _payee(c, "tester 1", "ACCT-1")
        p2 = _payee(c, "tester 2", "ACCT-2")
        # Funding barely covers the two payables: any double spend would
        # trip the capacity trigger.
        _funding(c, "tight", 2000, [info["round_id"]])
        _register(c, info["round_id"], 1000, {
            info["participant_ids"]["P01"]: p1["payee_id"],
            info["participant_ids"]["P02"]: p2["payee_id"]})
        rid = info["round_id"]

    outcomes = []

    def generate():
        with TestClient(create_app(db_path)) as cc:
            r = cc.post("/custodian/payment-batches",
                        json={"round_ids": [rid]}, headers=CUSTODIAN)
            return r.status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda _: generate(), range(4)))
    assert sorted(outcomes).count(201) == 1
    assert outcomes.count(409) == 3

    with TestClient(create_app(db_path)) as c:
        batches = c.get("/custodian/payment-batches", headers=CUSTODIAN).json()["payment_batches"]
        assert len(batches) == 1
        funds = c.get("/custodian/fundings", headers=CUSTODIAN).json()["fundings"][0]
        assert funds["held_cents"] == 2000
        assert funds["available_cents"] == 0
        progress = c.get("/custodian/payables", headers=CUSTODIAN).json()
        assert progress["in_transit"]["count"] == 2
        assert progress["pending"]["count"] == 0


def test_concurrent_receipt_imports_serialise(tmp_path):
    db_path = str(tmp_path / "rcpt.sqlite3")
    with TestClient(create_app(db_path)) as c:
        info = _ended_round(c, ["P01"])
        p1 = _payee(c, "tester 1", "ACCT-1")
        _funding(c, "grant", 5000, [info["round_id"]])
        _register(c, info["round_id"], 1000,
                  {info["participant_ids"]["P01"]: p1["payee_id"]})
        batch = c.post("/custodian/payment-batches",
                       json={"round_ids": [info["round_id"]]}, headers=CUSTODIAN).json()
        bn, ins = batch["batch_no"], batch["instructions"][0]["instruction_no"]
        rid = info["round_id"]

    def success():
        with TestClient(create_app(db_path)) as cc:
            return cc.post(
                "/custodian/receipt-imports",
                json={"receipts": [{
                    "batch_no": bn, "instruction_no": ins, "amount_cents": 1000,
                    "result": "success", "bank_serial": "BANK-SN-CONC-1",
                }]},
                headers=CUSTODIAN,
            ).status_code

    def failure():
        with TestClient(create_app(db_path)) as cc:
            return cc.post("/custodian/receipt-imports", json={"receipts": [{
                "batch_no": bn, "instruction_no": ins, "amount_cents": 1000,
                "result": "failure"}]}, headers=CUSTODIAN).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda fn: fn(), [success, failure]))
    # Exactly one terminal outcome wins; the loser contradicts it.
    assert sorted(results) == [201, 409]
    with TestClient(create_app(db_path)) as c:
        detail = c.get(f"/custodian/payment-batches/{bn}", headers=CUSTODIAN).json()
        assert detail["instructions"][0]["status"] in ("succeeded", "failed")
        progress = c.get("/custodian/payables", headers=CUSTODIAN).json()
        assert progress["pending"]["count"] + progress["settled"]["count"] == 1
