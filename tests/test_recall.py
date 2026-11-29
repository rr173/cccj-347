"""Provenance and recall tests: inbound lots -> prepared batches -> sealed
cups -> recalls, with the physical-disposal and contact-list guarantees.

Every test drives the real HTTP surface with the demo tokens.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.main import create_app

CUSTODIAN = {"Authorization": "Bearer custodian-demo-token"}
HOST = {"Authorization": "Bearer host-demo-token"}


def participant_headers(i: int) -> dict:
    return {"Authorization": f"Bearer participant-demo-{i:02d}"}


@pytest.fixture()
def studio(tmp_path):
    db_path = str(tmp_path / "recall.sqlite3")
    app = create_app(db_path)
    with TestClient(app) as client:
        yield client, db_path


# ---------------------------------------------------------------------------
# Fixtures built through the API
# ---------------------------------------------------------------------------


def make_formula(client: TestClient, name: str) -> int:
    r = client.post("/custodian/formulas", json={"name": name}, headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    return r.json()["formula_id"]


def make_lot(client: TestClient, code: str, material: str = "resin") -> str:
    r = client.post(
        "/custodian/inbound-lots",
        json={"lot_code": code, "material_name": material, "supplier": "Supplier X"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()["inbound_lot_id"]


def make_batch(client: TestClient, code: str, formula_id: int, inputs: list[dict]) -> str:
    r = client.post(
        "/custodian/prepared-batches",
        json={"batch_code": code, "formula_id": formula_id, "inputs": inputs},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()["prepared_batch_id"]


def inbound(lot_id: str) -> dict:
    return {"kind": "inbound", "id": lot_id, "quantity": 1}


def prepared(batch_id: str) -> dict:
    return {"kind": "prepared", "id": batch_id, "quantity": 1}


def seal(client: TestClient, formula_id: int, batch_id: str | None = None) -> str:
    body: dict = {"formula_id": formula_id}
    if batch_id is not None:
        body["prepared_batch_id"] = batch_id
    r = client.post("/custodian/cups", json=body, headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    return r.json()["cup_serial"]


def start_round(client: TestClient, labels: list[str], formula_ids: list[int]) -> dict:
    r = client.post(
        "/custodian/rounds",
        json={"name": "Recall round", "participant_labels": labels},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    rid = r.json()["round_id"]
    r = client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {label: formula_ids for label in labels}},
        headers=CUSTODIAN,
    )
    assert r.status_code == 200, r.text
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    plan = r.json()
    pids = {p["display_name"]: p["participant_id"] for p in plan["participants"]}
    return {"round_id": rid, "participant_ids": pids, "plan": plan}


def allocate(client: TestClient, round_id: str, pid: str) -> dict:
    r = client.post(
        f"/host/rounds/{round_id}/allocations", json={"participant_id": pid}, headers=HOST
    )
    assert r.status_code == 200, r.text
    return r.json()


def deliver(client: TestClient, round_id: str, pid: str, position: int) -> dict:
    return client.post(
        f"/host/rounds/{round_id}/deliveries",
        json={"participant_id": pid, "position": position, "confirm": True},
        headers=HOST,
    )


def score(client: TestClient, round_id: str, i: int, position: int, value: float) -> dict:
    return client.post(
        f"/participant/rounds/{round_id}/scores",
        json={"position": position, "value": value},
        headers=participant_headers(i),
    )


def return_cup(client: TestClient, round_id: str, pid: str, position: int) -> dict:
    return client.post(
        f"/host/rounds/{round_id}/returns",
        json={"participant_id": pid, "position": position},
        headers=HOST,
    )


def open_recall(client: TestClient, lot_id: str, reason: str = "supplier quality alert") -> dict:
    r = client.post(
        "/custodian/recalls",
        json={"inbound_lot_id": lot_id, "reason": reason},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Registration and immutability
# ---------------------------------------------------------------------------


def test_lot_and_batch_registration_rejects_bad_inputs(studio):
    client, _ = studio
    fid = make_formula(client, "Amber")
    lot = make_lot(client, "L-1")
    other = make_lot(client, "L-2")
    # Duplicate lot code.
    dup = client.post(
        "/custodian/inbound-lots",
        json={"lot_code": "L-1", "material_name": "x"},
        headers=CUSTODIAN,
    )
    assert dup.status_code == 409
    # Unknown source.
    bad = client.post(
        "/custodian/prepared-batches",
        json={
            "batch_code": "B-x",
            "formula_id": fid,
            "inputs": [{"kind": "inbound", "id": "nope"}],
        },
        headers=CUSTODIAN,
    )
    assert bad.status_code == 404
    # Duplicate source in one mix.
    dup_input = client.post(
        "/custodian/prepared-batches",
        json={"batch_code": "B-y", "formula_id": fid, "inputs": [inbound(lot), inbound(lot)]},
        headers=CUSTODIAN,
    )
    assert dup_input.status_code == 422
    # Sealing from a batch of another formula is refused.
    fid2 = make_formula(client, "Oud")
    batch = make_batch(client, "B-1", fid, [inbound(lot), inbound(other)])
    mismatch = client.post(
        "/custodian/cups",
        json={"formula_id": fid2, "prepared_batch_id": batch},
        headers=CUSTODIAN,
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["code"] == "batch_formula_mismatch"


def test_used_sources_are_immutable_even_for_direct_writers(studio):
    client, db_path = studio
    fid = make_formula(client, "Vetiver")
    lot = make_lot(client, "L-imm")
    batch = make_batch(client, "B-imm", fid, [inbound(lot)])
    child_lot = make_lot(client, "L-child")
    make_batch(client, "B-child", fid, [prepared(batch), inbound(child_lot)])
    seal(client, fid, batch)

    conn = connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE batch_inputs SET quantity=99 WHERE batch_id=?", (batch,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM batch_inputs WHERE batch_id=?", (batch,))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE inbound_lots SET lot_code='rewritten' WHERE id=?", (lot,)
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE cups SET prepared_batch_id=NULL WHERE prepared_batch_id=?", (batch,)
            )
    finally:
        conn.close()


def test_cup_without_batch_has_no_source_evidence(studio):
    client, _ = studio
    fid = make_formula(client, "Cedar")
    seal(client, fid)  # legacy-style: no batch
    seal(client, fid)
    cups = client.get("/custodian/cups", headers=CUSTODIAN).json()["cups"]
    assert all(c["prepared_batch_id"] is None for c in cups)
    assert all(c["source_unverified"] is True for c in cups)


# ---------------------------------------------------------------------------
# Recall scope and contact list
# ---------------------------------------------------------------------------


def test_recall_scope_is_transitive_and_contacts_are_per_handover(studio):
    client, _ = studio
    fid = make_formula(client, "Bergamot")
    fid2 = make_formula(client, "Vetiver")
    fid3 = make_formula(client, "Cedar")
    lot_bad = make_lot(client, "L-bad")
    lot_ok = make_lot(client, "L-ok")
    lot_safe = make_lot(client, "L-safe")
    # Direct mix from the bad lot, then an indirect mix that uses that batch.
    direct = make_batch(client, "B-direct", fid, [inbound(lot_bad), inbound(lot_ok)])
    indirect = make_batch(client, "B-indirect", fid2, [prepared(direct)])
    # An unrelated batch, sharing only a clean lot.
    unrelated = make_batch(client, "B-unrelated", fid3, [inbound(lot_safe)])

    bad_cups = {seal(client, fid, direct), seal(client, fid2, indirect)}
    untouched = seal(client, fid, direct)  # never handed out
    clean_cup = seal(client, fid3, unrelated)

    labels = ["P01", "P02"]
    rnd = start_round(client, labels, [fid, fid2, fid3])
    rid = rnd["round_id"]
    p1 = rnd["participant_ids"]["P01"]
    p2 = rnd["participant_ids"]["P02"]
    # P01 only smells the two affected formulas; P02 gets a set with the clean
    # one.  (Per-participant sets are the normal case.)
    assert (
        client.put(
            f"/custodian/rounds/{rid}/sets",
            json={"sets": {"P01": [fid, fid2], "P02": [fid3]}},
            headers=CUSTODIAN,
        ).status_code
        == 200
    )
    # Editing the sets drops the plan; re-plan.
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    # P01: first hand-over, return, then a second hand-over at the next
    # position.  Both cups must be affected.
    allocate(client, rid, p1)
    first = deliver(client, rid, p1, 1)
    assert first.status_code == 200, first.text
    serial_1 = first.json()["serving"]["cup_serial"]
    assert score(client, rid, 1, 1, 7.0).status_code == 200
    assert return_cup(client, rid, p1, 1).status_code == 200
    allocate(client, rid, p1)
    second = deliver(client, rid, p1, 2)
    assert second.status_code == 200, second.text
    serial_2 = second.json()["serving"]["cup_serial"]
    assert score(client, rid, 1, 2, 6.0).status_code == 200
    assert serial_1 != serial_2
    assert {serial_1, serial_2} <= bad_cups

    # P02 gets the unrelated cup.
    allocate(client, rid, p2)
    p2_delivery = deliver(client, rid, p2, 1)
    assert p2_delivery.status_code == 200, p2_delivery.text
    assert p2_delivery.json()["serving"]["cup_serial"] == clean_cup
    # End the round: the recall must still include its history.
    assert client.post(f"/custodian/rounds/{rid}/end", headers=CUSTODIAN).status_code == 200

    recall = open_recall(client, lot_bad)
    assert recall["recall_no"] == "R-000001"
    assert recall["status"] == "active"
    batch_codes = {b["batch_code"] for b in recall["derived_batches"]}
    assert batch_codes == {"B-direct", "B-indirect"}
    depths = {b["batch_code"]: b["depth"] for b in recall["derived_batches"]}
    assert depths == {"B-direct": 1, "B-indirect": 2}

    affected_serials = {c["cup_serial"] for c in recall["affected_cups"]}
    assert {serial_1, serial_2, untouched} <= affected_serials
    assert clean_cup not in affected_serials

    # Contact rows: one per actual hand-over, returned history retained, same
    # person distinguishable by position/cup.
    contacts = recall["affected_contacts"]
    assert len(contacts) == 2
    assert {c["participant_id"] for c in contacts} == {p1}
    assert {c["position"] for c in contacts} == {1, 2}
    assert len({c["cup_serial"] for c in contacts}) == 2
    returned = [c for c in contacts if c["position"] == 1][0]
    assert returned["returned_at_snapshot"] is not None
    assert returned["currently_in_hand"] is False
    in_hand = [c for c in contacts if c["position"] == 2][0]
    assert in_hand["currently_in_hand"] is True
    assert in_hand["round_id"] == rid
    # P02, who only ever received a clean cup, is not on the list.
    assert p2 not in {c["participant_id"] for c in contacts}
    # The never-delivered affected cup is in the physical list only.
    never_delivered = [c for c in recall["affected_cups"] if c["cup_serial"] == untouched][0]
    assert never_delivered["current_location"] == "studio"
    assert not any(c["cup_serial"] == untouched for c in recall["contacts"])
    # Unrelated cup absent everywhere.
    assert clean_cup not in json.dumps(
        [recall["affected_cups"], recall["contacts"], recall["unverified_cups"]]
    )
    # Scores survive, and the summary is reachable after the round ended.
    assert client.post(
        f"/custodian/rounds/{rid}/summary/authorize", headers=CUSTODIAN
    ).status_code == 200


def test_recall_blocks_mixing_sealing_preparing_and_delivery(studio):
    client, _ = studio
    fid = make_formula(client, "Saffron")
    lot = make_lot(client, "L-quarantine")
    clean_lot = make_lot(client, "L-clean")
    batch = make_batch(client, "B-q", fid, [inbound(lot)])
    clean_batch = make_batch(client, "B-clean", fid, [inbound(clean_lot)])
    affected_ready = seal(client, fid, batch)
    seal(client, fid, batch)
    seal(client, fid, clean_batch)  # spare safe cup

    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    allocate(client, rid, pid)
    view = client.get(f"/host/rounds/{rid}/participants/{pid}", headers=HOST).json()
    assert view["positions"][0]["recall_action_required"] is False

    recall = open_recall(client, lot)
    assert recall["progress"]["affected_outstanding"] >= 1

    # 1. Mixing from the recalled lot.
    r = client.post(
        "/custodian/prepared-batches",
        json={"batch_code": "B-new", "formula_id": fid, "inputs": [inbound(lot)]},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "source_recalled"
    # 2. Mixing from a derived batch.
    r = client.post(
        "/custodian/prepared-batches",
        json={"batch_code": "B-new2", "formula_id": fid, "inputs": [prepared(batch)]},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "source_recalled"
    # 3. Sealing from the derived batch.
    r = client.post(
        "/custodian/cups",
        json={"formula_id": fid, "prepared_batch_id": batch},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "batch_recalled"
    # 4. Delivery of the ready-but-undelivered recalled cup.
    r = deliver(client, rid, pid, 1)
    assert r.status_code == 409 and r.json()["error"]["code"] == "cup_recalled"
    # 5. Re-allocating never picks a recalled cup: the clean spare is chosen.
    #    (The recalled cup is already allocated here; burn it and reallocate.)
    client.post(
        f"/host/rounds/{rid}/replacements",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    allocate(client, rid, pid)
    view = client.get(f"/host/rounds/{rid}/participants/{pid}", headers=HOST).json()
    assert view["positions"][0]["cup_serial"] != affected_ready
    assert deliver(client, rid, pid, 1).status_code == 200

    # Host sees only serials/codes; no lot, batch or formula names.
    actions = client.get(f"/host/recall-actions?round_id={rid}", headers=HOST)
    assert actions.status_code == 200
    text = actions.text
    for secret in ("L-quarantine", "B-q", "Saffron"):
        assert secret not in text
    assert "formula" not in text and "batch" not in text


# ---------------------------------------------------------------------------
# Swap and wait semantics
# ---------------------------------------------------------------------------


def test_host_swaps_ready_recalled_cup_and_waits_when_no_safe_cup(studio):
    client, _ = studio
    fid = make_formula(client, "Musk")
    lot = make_lot(client, "L-swap")
    batch = make_batch(client, "B-swap", fid, [inbound(lot)])
    affected = seal(client, fid, batch)
    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    alloc = allocate(client, rid, pid)
    assert alloc["host_view"]["positions"][0]["cup_serial"] == affected

    recall = open_recall(client, lot)
    actions = client.get(f"/host/recall-actions", headers=HOST).json()["items"]
    assert len(actions) == 1
    item = actions[0]
    assert item["action"] == "swap"
    assert item["cup_serial"] == affected
    assert set(item) == {
        "round_id",
        "participant_id",
        "display_name",
        "position",
        "blind_code",
        "cup_serial",
        "action",
    }

    # No safe spare yet -> the position waits, nothing is substituted.
    r = client.post(
        f"/host/rounds/{rid}/recall-swaps",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "waiting"
    assert r.json()["replacement"] is None
    view = client.get(f"/host/rounds/{rid}/participants/{pid}", headers=HOST).json()
    assert view["positions"][0]["awaiting_replacement_cup"] is True
    d = deliver(client, rid, pid, 1)
    assert d.status_code == 409 and d.json()["error"]["code"] == "cup_not_ready"

    # A safe cup of the same formula arrives: the host can swap and deliver,
    # same blind code, new serial.
    other_lot = make_lot(client, "L-safe-swap")
    safe_batch = make_batch(client, "B-safe-swap", fid, [inbound(other_lot)])
    safe = seal(client, fid, safe_batch)
    r = client.post(
        f"/host/rounds/{rid}/recall-swaps",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "swapped"
    assert body["replacement"]["cup_serial"] == safe
    assert body["replacement"]["blind_code"] == item["blind_code"]
    assert "formula" not in r.text and "batch" not in r.text
    d = deliver(client, rid, pid, 1)
    assert d.status_code == 200, d.text
    assert d.json()["serving"]["cup_serial"] == safe
    # The affected cup is quarantined, not broken, and cannot be swapped again.
    again = client.post(
        f"/host/rounds/{rid}/recall-swaps",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    assert again.status_code == 409
    # The custodian ledger still lists it as affected material.
    assert recall["progress"]["affected_total"] == 1


# ---------------------------------------------------------------------------
# Delivery vs recall ordering
# ---------------------------------------------------------------------------


def test_delivery_before_recall_is_included_recall_before_delivery_fails(studio):
    client, _ = studio
    fid = make_formula(client, "Rose")
    lot_a = make_lot(client, "L-order-a")
    lot_b = make_lot(client, "L-order-b")
    batch_a = make_batch(client, "B-a", fid, [inbound(lot_a)])
    batch_b = make_batch(client, "B-b", fid, [inbound(lot_b)])
    seal(client, fid, batch_a)
    seal(client, fid, batch_b)

    rnd = start_round(client, ["P01", "P02"], [fid])
    rid = rnd["round_id"]
    # P01 gets a cup from lot A, then the recall on A is opened.
    p1 = rnd["participant_ids"]["P01"]
    allocate(client, rid, p1)
    first = deliver(client, rid, p1, 1)
    assert first.status_code == 200, first.text
    serial_a = first.json()["serving"]["cup_serial"]
    recall_a = open_recall(client, lot_a)
    assert [c["cup_serial"] for c in recall_a["affected_contacts"]] == [serial_a]

    # P02's ready cup is from lot B; the recall on lot B lands first, so the
    # delivery must fail.
    p2 = rnd["participant_ids"]["P02"]
    alloc = allocate(client, rid, p2)
    serial_b = alloc["host_view"]["positions"][0]["cup_serial"]
    recall_b = open_recall(client, lot_b)
    assert serial_b in {c["cup_serial"] for c in recall_b["affected_cups"]}
    d = deliver(client, rid, p2, 1)
    assert d.status_code == 409
    assert d.json()["error"]["code"] == "cup_recalled"
    # And no contact was recorded for that non-handover.
    assert recall_b["contacts"] == []


def test_concurrent_delivery_and_recall_are_ordered_by_the_service(tmp_path):
    """Race a delivery against recall creation many times; the invariant is
    that either the delivery committed first (and its hand-over appears in the
    recall), or the recall committed first (and the delivery was refused)."""

    db_path = str(tmp_path / "race.sqlite3")
    app = create_app(db_path)
    with TestClient(app) as client:
        fid = make_formula(client, "Racewood")
        for attempt in range(12):
            lot = make_lot(client, f"L-race-{attempt}")
            batch = make_batch(client, f"B-race-{attempt}", fid, [inbound(lot)])
            seal(client, fid, batch)
            seal(client, fid, batch)
            # A participant token binds to one round for its lifetime, so each
            # attempt uses its own participant.
            rnd = start_round(client, [f"P{attempt + 1:02d}"], [fid])
            rid = rnd["round_id"]
            pid = rnd["participant_ids"][f"P{attempt + 1:02d}"]
            allocate(client, rid, pid)
            serial = client.get(
                f"/host/rounds/{rid}/participants/{pid}", headers=HOST
            ).json()["positions"][0]["cup_serial"]

            barrier = threading.Barrier(2)

            def do_delivery():
                with TestClient(create_app(db_path)) as c2:
                    barrier.wait()
                    return c2.post(
                        f"/host/rounds/{rid}/deliveries",
                        json={"participant_id": pid, "position": 1, "confirm": True},
                        headers=HOST,
                    ).status_code

            def do_recall():
                with TestClient(create_app(db_path)) as c2:
                    barrier.wait()
                    return c2.post(
                        "/custodian/recalls",
                        json={"inbound_lot_id": lot},
                        headers=CUSTODIAN,
                    ).status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_delivery = pool.submit(do_delivery)
                f_recall = pool.submit(do_recall)
                delivery_status = f_delivery.result()
                recall_status = f_recall.result()

            assert recall_status == 201
            assert delivery_status in (200, 409)
            recall = client.get(
                f"/custodian/recalls/{f'R-{attempt + 1:06d}'}", headers=CUSTODIAN
            ).json()
            # The recall always covers the physical cup.  Whether P01 appears
            # as a contact depends on which transaction committed first.
            assert serial in {c["cup_serial"] for c in recall["affected_cups"]}
            contact_serials = {c["cup_serial"] for c in recall["contacts"]}
            if delivery_status == 200:
                assert serial in contact_serials
            else:
                assert serial not in contact_serials
                assert recall["status"] == "active"


# ---------------------------------------------------------------------------
# Returns, destruction and lift
# ---------------------------------------------------------------------------


def test_destruction_requires_the_cup_back_and_preserves_records(studio):
    client, db_path = studio
    fid = make_formula(client, "Vanilla")
    lot = make_lot(client, "L-destroy")
    batch = make_batch(client, "B-destroy", fid, [inbound(lot)])
    seal(client, fid, batch)  # in-studio affected cup
    seal(client, fid, batch)  # will be handed over
    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    allocate(client, rid, pid)
    d = deliver(client, rid, pid, 1)
    assert d.status_code == 200, d.text
    in_hand_serial = d.json()["serving"]["cup_serial"]
    assert score(client, rid, 1, 1, 8.0).status_code == 200
    recall = open_recall(client, lot)
    in_studio = [
        c["cup_serial"] for c in recall["affected_cups"] if c["current_location"] == "studio"
    ]
    assert len(in_studio) == 1

    # In a participant's hands: cannot be marked destroyed.
    r = client.post(
        f"/custodian/recalls/{recall['recall_no']}/destructions",
        json={"cup_serial": in_hand_serial},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "cup_in_participant_hands"
    # Still in the studio can be destroyed right away.
    r = client.post(
        f"/custodian/recalls/{recall['recall_no']}/destructions",
        json={"cup_serial": in_studio[0], "location": "studio"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    assert r.json()["already_destroyed"] is False

    # Return the handed-over cup, then destroy it as returned.
    assert return_cup(client, rid, pid, 1).status_code == 200
    r = client.post(
        f"/custodian/recalls/{recall['recall_no']}/destructions",
        json={"cup_serial": in_hand_serial},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    assert r.json()["location"] == "returned"
    # Idempotent: same physical item destroyed once.
    again = client.post(
        f"/custodian/recalls/{recall['recall_no']}/destructions",
        json={"cup_serial": in_hand_serial},
        headers=CUSTODIAN,
    )
    assert again.status_code == 201
    assert again.json()["already_destroyed"] is True

    view = client.get(f"/custodian/recalls/{recall['recall_no']}", headers=CUSTODIAN).json()
    assert view["progress"]["affected_total"] == 2
    assert view["progress"]["affected_destroyed"] == 2
    assert view["progress"]["affected_outstanding"] == 0
    # Hand-over and score history is untouched by destruction.
    assert len(view["contacts"]) == 1
    assert view["contacts"][0]["cup_serial"] == in_hand_serial
    summary = client.post(
        f"/custodian/rounds/{rid}/end", headers=CUSTODIAN
    )
    assert summary.status_code == 200, summary.text
    summary = client.post(
        f"/custodian/rounds/{rid}/summary/authorize", headers=CUSTODIAN
    ).json()
    assert [r["value"] for r in summary["scores_blind"]] == [8.0]

    # A destroyed cup is never handed out again: even after all recalls lift.
    client.post(
        f"/custodian/recalls/{recall['recall_no']}/lift", json={}, headers=CUSTODIAN
    )
    ledger = client.get("/custodian/cups", headers=CUSTODIAN).json()["cups"]
    destroyed = [c for c in ledger if c["destroyed_at"]]
    assert len(destroyed) == 2
    assert all(c["status"] == "void" for c in destroyed)
    # And an unverified / non-affected cup cannot be passed off as affected.
    legacy = seal(client, fid)
    r = client.post(
        f"/custodian/recalls/{recall['recall_no']}/destructions",
        json={"cup_serial": legacy},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] in ("cup_not_in_recall_scope", "cup_not_confirmed_affected")


def test_lift_only_releases_that_recall_and_keeps_history(studio):
    client, _ = studio
    fid = make_formula(client, "Oudwood")
    lot_1 = make_lot(client, "L-r1")
    lot_2 = make_lot(client, "L-r2")
    batch_1 = make_batch(client, "B-r1", fid, [inbound(lot_1)])
    batch_2 = make_batch(client, "B-r2", fid, [inbound(lot_2)])
    # One batch mixed from both lots: its cups are hit by both recalls.
    mixed = make_batch(client, "B-mixed", fid, [prepared(batch_1), prepared(batch_2)])
    shared_serial = seal(client, fid, mixed)
    only_1 = seal(client, fid, batch_1)

    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    allocate(client, rid, pid)
    d = deliver(client, rid, pid, 1)
    assert d.status_code == 200, d.text
    assert score(client, rid, 1, 1, 5.5).status_code == 200

    r1 = open_recall(client, lot_1)
    r2 = open_recall(client, lot_2)
    assert r1["recall_no"] != r2["recall_no"]
    # Both recalls can find the shared physical cup.
    for number in (r1["recall_no"], r2["recall_no"]):
        view = client.get(f"/custodian/recalls/{number}", headers=CUSTODIAN).json()
        assert shared_serial in {c["cup_serial"] for c in view["affected_cups"]}
        assert any(c["cup_serial"] == shared_serial for c in view["contacts"])

    # Lifting R1 leaves the shared cup stopped by R2.
    lifted = client.post(
        f"/custodian/recalls/{r1['recall_no']}/lift",
        json={"reason": "false alarm, lab retest clean"},
        headers=CUSTODIAN,
    )
    assert lifted.status_code == 200, lifted.text
    assert lifted.json()["status"] == "lifted"
    assert lifted.json()["contacts"]  # history retained
    # The still-active recall keeps blocking the shared cup.
    rnd2 = start_round(client, ["P03"], [fid])
    rid2 = rnd2["round_id"]
    # Give P03 the shared cup through a fresh allocation: it is still sealed
    #? It was delivered to P01, so it is not sealed.  Use the only_1 cup which
    # was released by lifting R1.
    ledger = client.get("/custodian/cups", headers=CUSTODIAN).json()["cups"]
    by_serial = {c["cup_serial"]: c for c in ledger}
    assert by_serial[only_1]["blocked_by_recall_no"] is None
    assert by_serial[shared_serial]["blocked_by_recall_no"] == r2["recall_no"]

    # Sealing/mixing from B-r1 works again; B-r2 stays stopped; B-mixed stays
    # stopped because it still depends on lot 2.
    ok = client.post(
        "/custodian/cups",
        json={"formula_id": fid, "prepared_batch_id": batch_1},
        headers=CUSTODIAN,
    )
    assert ok.status_code == 201, ok.text
    still = client.post(
        "/custodian/cups",
        json={"formula_id": fid, "prepared_batch_id": batch_2},
        headers=CUSTODIAN,
    )
    assert still.status_code == 409
    mixed_blocked = client.post(
        "/custodian/cups",
        json={"formula_id": fid, "prepared_batch_id": mixed},
        headers=CUSTODIAN,
    )
    assert mixed_blocked.status_code == 409

    # Lift R2 as well; nothing is released that was destroyed or already
    # blocked by a third recall (none here), and B-mixed becomes usable.
    client.post(
        f"/custodian/recalls/{r2['recall_no']}/lift",
        json={"reason": "retest clean"},
        headers=CUSTODIAN,
    )
    released = client.post(
        "/custodian/cups",
        json={"formula_id": fid, "prepared_batch_id": mixed},
        headers=CUSTODIAN,
    )
    assert released.status_code == 201, released.text
    # Both recall records remain readable, with their contacts and scores.
    for number in (r1["recall_no"], r2["recall_no"]):
        view = client.get(f"/custodian/recalls/{number}", headers=CUSTODIAN).json()
        assert view["status"] == "lifted"
        assert view["contacts"]
    summary = client.post(
        f"/custodian/rounds/{rid}/end", headers=CUSTODIAN
    )
    assert summary.status_code == 200, summary.text
    summary = client.post(
        f"/custodian/rounds/{rid}/summary/authorize", headers=CUSTODIAN
    ).json()
    assert [r["value"] for r in summary["scores_blind"]] == [5.5]
    # A second lift is idempotent.
    twice = client.post(
        f"/custodian/recalls/{r1['recall_no']}/lift", json={}, headers=CUSTODIAN
    )
    assert twice.status_code == 200 and twice.json()["already_lifted"] is True


# ---------------------------------------------------------------------------
# Pre-upgrade cups: no source evidence, manual review only
# ---------------------------------------------------------------------------


def test_cups_without_source_evidence_are_manual_review_only(studio):
    client, _ = studio
    fid = make_formula(client, "Smoke")
    lot = make_lot(client, "L-new")
    batch = make_batch(client, "B-new", fid, [inbound(lot)])
    old_style = seal(client, fid)  # sealed with no batch, like a pre-upgrade cup
    affected = seal(client, fid, batch)

    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    allocate(client, rid, pid)
    # Allocation prefers the first sealed cup in id order: the legacy one.
    d = deliver(client, rid, pid, 1)
    assert d.status_code == 200, d.text
    delivered_serial = d.json()["serving"]["cup_serial"]
    assert delivered_serial in (old_style, affected)

    recall = open_recall(client, lot)
    unverified = {c["cup_serial"] for c in recall["unverified_cups"]}
    affected_set = {c["cup_serial"] for c in recall["affected_cups"]}
    assert old_style in unverified
    assert old_style not in affected_set
    # Never called "confirmed unrelated" either: it only exists in the review
    # bucket, with its own hand-over record when one exists.
    if delivered_serial == old_style:
        assert [c["cup_serial"] for c in recall["unverified_contacts"]] == [old_style]
        assert all(c["classification"] == "unverified_no_source" for c in recall["unverified_contacts"])
        assert recall["affected_contacts"] == []
    # The review bucket is kept apart from the affected list.
    assert all(c["classification"] == "unverified_no_source" for c in recall["unverified_cups"])
    assert recall["progress"]["unverified_total"] >= 1


def test_upgrade_from_pre_v3_database_keeps_cups_and_recall_works(studio):
    client, db_path = studio
    fid = make_formula(client, "Upgrade")
    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    legacy_serial = seal(client, fid)
    allocate(client, rid, pid)
    d = deliver(client, rid, pid, 1)
    assert d.status_code == 200, d.text
    assert score(client, rid, 1, 1, 6.0).status_code == 200

    # Simulate a pre-v3 file: drop the new tables and the added cup columns.
    conn = connect(db_path)
    try:
        for table in (
            "cup_destroyals",
            "recall_contacts",
            "recall_cups",
            "recall_batches",
            "recalls",
            "batch_inputs",
            "prepared_batches",
            "inbound_lots",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("DROP TRIGGER IF EXISTS cup_source_immutable")
        for column in (
            "prepared_batch_id",
            "destroyed_at",
            "destroyed_by",
            "destroyed_recall_id",
        ):
            conn.execute(f"ALTER TABLE cups DROP COLUMN {column}")
        conn.execute("PRAGMA user_version = 2")
    finally:
        conn.close()
    # Re-open the studio: the additive migration runs on startup.
    app2 = create_app(db_path)
    with TestClient(app2) as c2:
        cups = c2.get("/custodian/cups", headers=CUSTODIAN).json()["cups"]
        assert legacy_serial in {c["cup_serial"] for c in cups}
        assert all(c["source_unverified"] is True for c in cups)
        # Existing trial records still work.
        me = c2.get(f"/participant/rounds/{rid}/me", headers=participant_headers(1))
        assert me.status_code == 200
        assert me.json()["positions"][0]["score"] == 6.0
        # Provenance registration works on the upgraded file, and a recall
        # lists the legacy cup as manual review.
        lot = make_lot(c2, "L-after-upgrade")
        batch = make_batch(c2, "B-after-upgrade", fid, [inbound(lot)])
        seal(c2, fid, batch)
        recall = open_recall(c2, lot)
        # Legacy cups have no source evidence: they are never classified as
        # affected or unrelated, only listed for manual review.
        assert legacy_serial in {c["cup_serial"] for c in recall["unverified_cups"]}
        assert legacy_serial not in {c["cup_serial"] for c in recall["affected_cups"]}
        assert legacy_serial in {c["cup_serial"] for c in recall["unverified_contacts"]}
        assert recall["progress"]["unverified_total"] >= 1


def test_a_cup_destroyed_under_one_recall_stays_visible_to_a_later_one(studio):
    """A cup hit by several recalls must be findable from each of them, and
    the physical item is only ever destroyed once."""

    client, _ = studio
    fid = make_formula(client, "Dual")
    lot = make_lot(client, "L-dual")
    batch = make_batch(client, "B-dual", fid, [inbound(lot)])
    serial = seal(client, fid, batch)

    first = open_recall(client, lot)
    r = client.post(
        f"/custodian/recalls/{first['recall_no']}/destructions",
        json={"cup_serial": serial},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    # Lift the first recall (false alarm), then open a second one on the same
    # lot: the destroyed cup is still part of the scope and reports its
    # original destruction.
    client.post(
        f"/custodian/recalls/{first['recall_no']}/lift", json={}, headers=CUSTODIAN
    )
    second = open_recall(client, lot)
    assert second["recall_no"] != first["recall_no"]
    entry = next(c for c in second["affected_cups"] if c["cup_serial"] == serial)
    assert entry["destroyed"] is True
    assert entry["destruction_recall_no"] == first["recall_no"]
    # Registering destruction through the second recall reports the same
    # physical disposal instead of adding another.
    again = client.post(
        f"/custodian/recalls/{second['recall_no']}/destructions",
        json={"cup_serial": serial},
        headers=CUSTODIAN,
    )
    assert again.status_code == 201
    assert again.json()["already_destroyed"] is True
    assert again.json()["destruction_recall_no"] == first["recall_no"]


def test_recall_scope_and_contacts_are_immutable_audit_snapshots(studio):
    client, db_path = studio
    fid = make_formula(client, "Audit")
    lot = make_lot(client, "L-audit")
    batch = make_batch(client, "B-audit", fid, [inbound(lot)])
    seal(client, fid, batch)
    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    allocate(client, rid, pid)
    assert deliver(client, rid, pid, 1).status_code == 200
    recall = open_recall(client, lot)
    assert recall["contacts"]

    conn = connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM recall_contacts")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM recall_cups")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Restart persistence
# ---------------------------------------------------------------------------


def test_restart_preserves_recall_scope_contacts_and_progress(studio):
    client, db_path = studio
    fid = make_formula(client, "Persist")
    lot = make_lot(client, "L-persist")
    batch = make_batch(client, "B-persist", fid, [inbound(lot)])
    first_cup = seal(client, fid, batch)
    second_cup = seal(client, fid, batch)
    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    allocate(client, rid, pid)
    d = deliver(client, rid, pid, 1)
    assert d.status_code == 200, d.text
    handed = d.json()["serving"]["cup_serial"]
    assert handed in (first_cup, second_cup)
    in_studio = first_cup if handed == second_cup else second_cup
    recall = open_recall(client, lot)
    number = recall["recall_no"]

    app2 = create_app(db_path)
    with TestClient(app2) as c2:
        view = c2.get(f"/custodian/recalls/{number}", headers=CUSTODIAN)
        assert view.status_code == 200
        body = view.json()
        assert body["status"] == "active"
        assert {c["cup_serial"] for c in body["affected_cups"]} == {in_studio, handed}
        assert [c["cup_serial"] for c in body["contacts"]] == [handed]
        assert body["progress"]["affected_with_participant"] == 1
        # Continue the unfinished disposal after the restart.
        r = c2.post(
            f"/custodian/recalls/{number}/destructions",
            json={"cup_serial": in_studio},
            headers=CUSTODIAN,
        )
        assert r.status_code == 201, r.text
        # A restart between return and destruction resumes too.
        assert c2.post(
            f"/host/rounds/{rid}/returns",
            json={"participant_id": pid, "position": 1},
            headers=HOST,
        ).status_code == 200
        r = c2.post(
            f"/custodian/recalls/{number}/destructions",
            json={"cup_serial": handed},
            headers=CUSTODIAN,
        )
        assert r.status_code == 201, r.text
        body = c2.get(f"/custodian/recalls/{number}", headers=CUSTODIAN).json()
        assert body["progress"]["affected_destroyed"] == 2
        assert body["progress"]["affected_outstanding"] == 0


def test_collaboration_delivery_still_works_with_recall_schema(studio):
    """Sanity: the recall extension does not disturb the existing partner
    delivery flow."""

    client, _ = studio
    fid = make_formula(client, "Collab")
    lot = make_lot(client, "L-collab")
    batch = make_batch(client, "B-collab", fid, [inbound(lot)])
    seal(client, fid, batch)
    seal(client, fid, batch)
    rnd = start_round(client, ["P01"], [fid])
    rid = rnd["round_id"]
    pid = rnd["participant_ids"]["P01"]
    allocate(client, rid, pid)
    assert deliver(client, rid, pid, 1).status_code == 200
    assert score(client, rid, 1, 1, 7.25).status_code == 200
    assert client.post(f"/custodian/rounds/{rid}/end", headers=CUSTODIAN).status_code == 200
    assert (
        client.post(f"/custodian/rounds/{rid}/summary/authorize", headers=CUSTODIAN).status_code
        == 200
    )
    p = client.post(
        "/custodian/partners",
        json={
            "name": "P-recall",
            "base_url": "http://127.0.0.1:1",
            "delivery_token": "partner-ingest-demo-token",
        },
        headers=CUSTODIAN,
    )
    assert p.status_code == 201, p.text
    c = client.post(
        "/custodian/collaborations",
        json={"round_id": rid, "partner_id": p.json()["partner_id"], "label": "Study"},
        headers=CUSTODIAN,
    )
    assert c.status_code == 201, c.text
    consent = client.post(
        f"/participant/collaborations/{c.json()['collaboration_id']}/consent",
        json={"request_id": "r1"},
        headers=participant_headers(1),
    )
    assert consent.status_code == 200, consent.text
