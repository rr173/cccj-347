#!/usr/bin/env python3
"""End-to-end example for the double-blind scent tasting service.

Starts nothing itself: run the API first, e.g.

    uvicorn app.main:app --port 8000

then

    python examples/demo.py http://127.0.0.1:8000

It walks a full round: custodian registers formulas and sealed cups, the host
allocates and delivers, a participant scores, a cup breaks and is replaced,
a participant learns a formula (reveal), the round ends and the summary is
released.  It prints what each role sees and asserts the blind boundary.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
CUSTODIAN = "custodian-demo-token"
HOST = "host-demo-token"
PARTICIPANT_TOKENS = {"P01": "participant-demo-01", "P02": "participant-demo-02"}
FORMULAS = ["Bergamot", "Oud", "Vanilla", "Vetiver"]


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


def main() -> None:
    print(f"== double-blind demo against {BASE}")

    # 1. Custodian: formulas and sealed physical cups.
    formula_ids = []
    for name in FORMULAS:
        _, body = call("POST", "/custodian/formulas", CUSTODIAN, {"name": name})
        formula_ids.append(body["formula_id"])
    for fid in formula_ids:
        for _ in range(3):
            call("POST", "/custodian/cups", CUSTODIAN, {"formula_id": fid})
    print("formulas:", dict(zip(FORMULAS, formula_ids)))

    # 2. Custodian: round roster and per-person sets (different sets allowed).
    labels = list(PARTICIPANT_TOKENS)
    _, rnd = call(
        "POST",
        "/custodian/rounds",
        CUSTODIAN,
        {"name": "Demo round", "participant_labels": labels},
    )
    rid = rnd["round_id"]
    call(
        "PUT",
        f"/custodian/rounds/{rid}/sets",
        CUSTODIAN,
        {
            "sets": {
                labels[0]: formula_ids[:3],
                labels[1]: formula_ids[1:4],
            }
        },
    )
    # Formula 2 (Oud) must not sit next to formula 3 (Vanilla) for P01.
    call(
        "PUT",
        f"/custodian/rounds/{rid}/forbidden-pairs",
        CUSTODIAN,
        {"global_pairs": [], "by_participant": {labels[0]: [[formula_ids[1], formula_ids[2]]]}},
    )

    # 3. Custodian: plan.  Response contains formulas; it is custodian-only.
    status, plan = call("POST", f"/custodian/rounds/{rid}/plan", CUSTODIAN)
    assert status == 201, plan
    print(
        "plan v%s valid=%s balanced=%s"
        % (
            plan["plan_version"],
            plan["valid"],
            plan["balance"]["all_balanced"],
        )
    )
    pids = {p["display_name"]: p["participant_id"] for p in plan["participants"]}

    # 4. Host sees only blind codes.
    _, host_view = call("GET", f"/host/rounds/{rid}", HOST)
    host_text = json.dumps(host_view)
    for name in FORMULAS:
        assert name not in host_text, "formula leaked to host"
    print("host view is blind; codes:", [
        q["blind_code"] for q in host_view["participants"][0]["positions"]
    ])

    # 5. Host allocates and delivers position 1 to P01.
    call("POST", f"/host/rounds/{rid}/allocations", HOST, {"participant_id": pids["P01"]})
    status, delivery = call(
        "POST",
        f"/host/rounds/{rid}/deliveries",
        HOST,
        {"participant_id": pids["P01"], "position": 1, "confirm": True},
    )
    assert status == 200, delivery
    print("delivered cup", delivery["serving"]["cup_serial"], "for", delivery["serving"]["blind_code"])

    # 6. Participant scores position 1; response is blind.
    status, score = call(
        "POST",
        f"/participant/rounds/{rid}/scores",
        PARTICIPANT_TOKENS["P01"],
        {"position": 1, "value": 7.5},
    )
    assert status == 200 and score["is_blind"] is True, score
    print("P01 scored 7.5, blind:", score["is_blind"])

    # 7. A cup breaks before delivery: host asks for the same formula only.
    call("POST", f"/host/rounds/{rid}/allocations", HOST, {"participant_id": pids["P01"]})
    status, replacement = call(
        "POST",
        f"/host/rounds/{rid}/replacements",
        HOST,
        {"participant_id": pids["P01"], "position": 2},
    )
    assert status == 200, replacement
    print("replacement outcome:", replacement["outcome"])
    if replacement["replacement"]:
        call(
            "POST",
            f"/host/rounds/{rid}/deliveries",
            HOST,
            {"participant_id": pids["P01"], "position": 2, "confirm": True},
        )

    # 8. P01 actively learns position 3's formula while position 3 is in hand.
    call("POST", f"/host/rounds/{rid}/allocations", HOST, {"participant_id": pids["P01"]})
    call(
        "POST",
        f"/host/rounds/{rid}/deliveries",
        HOST,
        {"participant_id": pids["P01"], "position": 3, "confirm": True},
    )
    call(
        "POST",
        f"/host/rounds/{rid}/reveals",
        HOST,
        {"participant_id": pids["P01"], "position": 3},
    )
    status, after = call(
        "POST",
        f"/participant/rounds/{rid}/scores",
        PARTICIPANT_TOKENS["P01"],
        {"position": 3, "value": 6},
    )
    assert status == 200 and after["is_blind"] is False, after
    print("after reveal, P01's new score is non-blind:", not after["is_blind"])

    # 9. Host cannot see the summary; custodian can, after ending the round.
    assert call("GET", f"/custodian/rounds/{rid}/summary", HOST)[0] in (403, 404)
    call("POST", f"/custodian/rounds/{rid}/end", CUSTODIAN)
    assert call("GET", f"/custodian/rounds/{rid}/summary", CUSTODIAN)[0] == 404
    status, summary = call(
        "POST", f"/custodian/rounds/{rid}/summary/authorize", CUSTODIAN
    )
    assert status == 200, summary
    print("blind scores:", [(r["formula_name"], r["value"]) for r in summary["scores_blind"]])
    print(
        "unblinded scores:",
        [(r["formula_name"], r["value"]) for r in summary["scores_unblinded"]],
    )
    print("missing:", [(r["participant_name"], r["position"]) for r in summary["missing"]])
    print("== demo complete")


if __name__ == "__main__":
    main()
