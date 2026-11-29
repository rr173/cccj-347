#!/usr/bin/env python3
"""End-to-end example: inbound lots -> prepared batches -> sealed cups ->
recall, contact list, swap/return, destruction and lift.

Run the API first, e.g.

    uvicorn app.main:app --port 8000

then

    python examples/demo_recall.py http://127.0.0.1:8000

The script prints what the custodian sees and asserts that the host only ever
sees cup serials, blind codes and positions -- never a lot, batch or formula.
Use a fresh database for a clean run (recall numbers are sequential).
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
CUSTODIAN = "custodian-demo-token"
HOST = "host-demo-token"
PARTICIPANTS = {"P01": "participant-demo-01", "P02": "participant-demo-02"}


def call(method: str, path: str, token: str, body=None):
    request = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def must(status: int, body: dict, expected: int = 200) -> dict:
    assert status == expected, (status, body)
    return body


def main() -> None:
    print(f"== provenance and recall demo against {BASE}")

    # 1. Custodian: formula, inbound lots, prepared batches.
    status, formula = call("POST", "/custodian/formulas", CUSTODIAN, {"name": "Recall Amber"})
    fid = formula["formula_id"]
    status, suspicious = call(
        "POST",
        "/custodian/inbound-lots",
        CUSTODIAN,
        {"lot_code": "LOT-SUSPECT", "material_name": "amber resin", "supplier": "Supplier A"},
    )
    status, clean = call(
        "POST",
        "/custodian/inbound-lots",
        CUSTODIAN,
        {"lot_code": "LOT-CLEAN", "material_name": "amber resin", "supplier": "Supplier B"},
    )
    status, direct = call(
        "POST",
        "/custodian/prepared-batches",
        CUSTODIAN,
        {
            "batch_code": "BATCH-1",
            "formula_id": fid,
            "inputs": [
                {"kind": "inbound", "id": suspicious["inbound_lot_id"]},
                {"kind": "inbound", "id": clean["inbound_lot_id"]},
            ],
        },
    )
    status, derived = call(
        "POST",
        "/custodian/prepared-batches",
        CUSTODIAN,
        {
            "batch_code": "BATCH-2",
            "formula_id": fid,
            "inputs": [{"kind": "prepared", "id": direct["prepared_batch_id"]}],
        },
    )
    status, safe_batch = call(
        "POST",
        "/custodian/prepared-batches",
        CUSTODIAN,
        {
            "batch_code": "BATCH-SAFE",
            "formula_id": fid,
            "inputs": [{"kind": "inbound", "id": clean["inbound_lot_id"]}],
        },
    )
    print("batches:", direct["batch_code"], "->", derived["batch_code"])

    # 2. Cups bound to the batch actually used.  Allocation hands out cups in
    #    id order, so record the serials as they are given out instead of
    #    relying on their creation order.
    cup_one = must(
        *call(
            "POST",
            "/custodian/cups",
            CUSTODIAN,
            {"formula_id": fid, "prepared_batch_id": direct["prepared_batch_id"]},
        ),
        expected=201,
    )["cup_serial"]
    cup_two = must(
        *call(
            "POST",
            "/custodian/cups",
            CUSTODIAN,
            {"formula_id": fid, "prepared_batch_id": derived["prepared_batch_id"]},
        ),
        expected=201,
    )["cup_serial"]
    untouched = must(
        *call(
            "POST",
            "/custodian/cups",
            CUSTODIAN,
            {"formula_id": fid, "prepared_batch_id": direct["prepared_batch_id"]},
        ),
        expected=201,
    )["cup_serial"]

    # 3. A round where P01 receives one affected cup and returns it.
    labels = list(PARTICIPANTS)
    status, rnd = call(
        "POST",
        "/custodian/rounds",
        CUSTODIAN,
        {"name": "Recall demo", "participant_labels": labels},
    )
    rid = rnd["round_id"]
    call(
        "PUT",
        f"/custodian/rounds/{rid}/sets",
        CUSTODIAN,
        {"sets": {label: [fid] for label in labels}},
    )
    plan = must(*call("POST", f"/custodian/rounds/{rid}/plan", CUSTODIAN), expected=201)
    pids = {p["display_name"]: p["participant_id"] for p in plan["participants"]}
    call("POST", f"/host/rounds/{rid}/allocations", HOST, {"participant_id": pids["P01"]})
    first = must(
        *call(
            "POST",
            f"/host/rounds/{rid}/deliveries",
            HOST,
            {"participant_id": pids["P01"], "position": 1, "confirm": True},
        )
    )
    handed_serial = first["serving"]["cup_serial"]
    print("P01 received", handed_serial, "(blind code", first["serving"]["blind_code"] + ")")
    call(
        "POST",
        "/participant/rounds/{}/scores".format(rid),
        PARTICIPANTS["P01"],
        {"position": 1, "value": 7.0},
    )
    # P01 keeps the cup in hand at recall time: the eye of the storm.
    # Keep one affected cup allocated but not handed out for P02.
    call("POST", f"/host/rounds/{rid}/allocations", HOST, {"participant_id": pids["P02"]})
    p02_view = must(*call("GET", f"/host/rounds/{rid}/participants/{pids['P02']}", HOST))
    ready_serial = p02_view["positions"][0]["cup_serial"]

    # 4. Custodian opens a recall on the suspicious inbound lot.
    recall = must(
        *call(
            "POST",
            "/custodian/recalls",
            CUSTODIAN,
            {"inbound_lot_id": suspicious["inbound_lot_id"], "reason": "supplier alert"},
        ),
        expected=201,
    )
    number = recall["recall_no"]
    print("recall", number, "batches:", [b["batch_code"] for b in recall["derived_batches"]])
    print("affected cups:", [c["cup_serial"] for c in recall["affected_cups"]])
    print(
        "contacts:",
        [(c["display_name"], c["position"], c["cup_serial"], c["returned_at_snapshot"] is not None)
         for c in recall["contacts"]],
    )
    assert untouched in {c["cup_serial"] for c in recall["affected_cups"]}
    assert handed_serial in {c["cup_serial"] for c in recall["contacts"]}
    assert all(c["participant_id"] == pids["P01"] for c in recall["contacts"])

    # 5. Service refuses to keep using the material.
    status, _ = call(
        "POST",
        "/custodian/prepared-batches",
        CUSTODIAN,
        {"batch_code": "BATCH-BLOCKED", "formula_id": fid,
         "inputs": [{"kind": "inbound", "id": suspicious["inbound_lot_id"]}]},
    )
    assert status == 409, status
    status, _ = call(
        "POST",
        f"/host/rounds/{rid}/deliveries",
        HOST,
        {"participant_id": pids["P02"], "position": 1, "confirm": True},
    )
    assert status == 409, status
    print("mixing and delivering recalled material both refused (409)")

    # 6. Host work list is blind and actionable.
    actions = must(*call("GET", f"/host/recall-actions?round_id={rid}", HOST))
    print("host work list:", actions["items"])
    text = json.dumps(actions)
    for secret in ("LOT-SUSPECT", "BATCH-1", "BATCH-2", "Recall Amber"):
        assert secret not in text

    # 7. No safe cup yet: the swap waits rather than substituting content.
    swap = must(
        *call(
            "POST",
            f"/host/rounds/{rid}/recall-swaps",
            HOST,
            {"participant_id": pids["P02"], "position": 1},
        )
    )
    assert swap["outcome"] == "waiting", swap
    print("no safe cup -> position waits")

    # 8. A safe same-formula cup arrives; swap and deliver.
    safe_serial = must(
        *call(
            "POST",
            "/custodian/cups",
            CUSTODIAN,
            {"formula_id": fid, "prepared_batch_id": safe_batch["prepared_batch_id"]},
        ),
        expected=201,
    )["cup_serial"]
    swap = must(
        *call(
            "POST",
            f"/host/rounds/{rid}/recall-swaps",
            HOST,
            {"participant_id": pids["P02"], "position": 1},
        )
    )
    assert swap["outcome"] == "swapped", swap
    assert swap["replacement"]["cup_serial"] == safe_serial
    print("swapped to safe cup", safe_serial, "on blind code", swap["replacement"]["blind_code"])
    must(
        *call(
            "POST",
            f"/host/rounds/{rid}/deliveries",
            HOST,
            {"participant_id": pids["P02"], "position": 1, "confirm": True},
        )
    )

    # 9. Destruction needs the physical cup back.  P01 still holds one:
    status, body = call(
        "POST",
        f"/custodian/recalls/{number}/destructions",
        CUSTODIAN,
        {"cup_serial": handed_serial},
    )
    assert status == 409, (status, body)
    assert body["error"]["code"] == "cup_in_participant_hands"
    print("cup in a participant's hands cannot be marked destroyed (409)")
    # The never-handed-out cup in the studio can be destroyed at once.
    must(
        *call(
            "POST",
            f"/custodian/recalls/{number}/destructions",
            CUSTODIAN,
            {"cup_serial": untouched, "location": "studio"},
        ),
        expected=201,
    )
    # Return P01's cup, then destroy it as a returned item.
    call(
        "POST",
        f"/host/rounds/{rid}/returns",
        HOST,
        {"participant_id": pids["P01"], "position": 1},
    )
    must(
        *call(
            "POST",
            f"/custodian/recalls/{number}/destructions",
            CUSTODIAN,
            {"cup_serial": handed_serial},
        ),
        expected=201,
    )
    # The cup swapped out of P02's position is quarantined in the studio.
    must(
        *call(
            "POST",
            f"/custodian/recalls/{number}/destructions",
            CUSTODIAN,
            {"cup_serial": ready_serial, "location": "studio"},
        ),
        expected=201,
    )
    progress = must(*call("GET", f"/custodian/recalls/{number}", CUSTODIAN))["progress"]
    print("destruction progress:", progress)
    assert progress["affected_destroyed"] == progress["affected_total"] == 3
    # Re-registering the same physical item is a no-op, not a second disposal.
    again = must(
        *call(
            "POST",
            f"/custodian/recalls/{number}/destructions",
            CUSTODIAN,
            {"cup_serial": handed_serial},
        ),
        expected=201,
    )
    assert again["already_destroyed"] is True
    # Scores and hand-over history survive destruction.
    assert must(*call("GET", f"/custodian/recalls/{number}", CUSTODIAN))["contacts"]

    # 10. Lift the recall (false alarm), keeping all history; destroyed cups
    #     stay destroyed and are never reissued.
    lifted = must(*call("POST", f"/custodian/recalls/{number}/lift", CUSTODIAN, {"reason": "retest clean"}))
    assert lifted["status"] == "lifted"
    assert lifted["contacts"]
    ledger = must(*call("GET", "/custodian/cups", CUSTODIAN))["cups"]
    assert all(c["destroyed_at"] for c in ledger if c["cup_serial"] in (untouched, handed_serial, ready_serial))
    print("recall lifted; contacts, scores and destruction records retained")
    print("== recall demo complete")


if __name__ == "__main__":
    main()
