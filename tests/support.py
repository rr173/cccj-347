"""Shared helpers for collaboration tests: drive a full tasting round to an
authorised summary, then register collaborations."""

from __future__ import annotations

from fastapi.testclient import TestClient

CUSTODIAN = {"Authorization": "Bearer custodian-demo-token"}
HOST = {"Authorization": "Bearer host-demo-token"}
INGEST = {"Authorization": "Bearer partner-ingest-demo-token"}
READER = {"Authorization": "Bearer partner-reader-demo-token"}

DEAD_URL = "http://127.0.0.1:1"  # nothing listens here; connection refused


def participant_headers(i: int) -> dict:
    return {"Authorization": f"Bearer participant-demo-{i:02d}"}


def completed_round(
    client: TestClient,
    labels: tuple[str, ...] = ("P01", "P02"),
    formula_names: tuple[str, ...] = ("Alpha", "Beta"),
    reveal: dict[str, list[int]] | None = None,
) -> dict:
    """Run a whole round: every participant receives and scores every
    position, then the round ends and the summary is authorised.

    ``reveal`` maps a participant label to positions revealed *before* that
    participant scores, making those scores non-blind.
    """

    reveal = reveal or {}
    formula_ids = []
    for name in formula_names:
        r = client.post("/custodian/formulas", json={"name": name}, headers=CUSTODIAN)
        assert r.status_code == 201, r.text
        formula_ids.append(r.json()["formula_id"])
    for fid in formula_ids:
        for _ in range(len(labels) + 1):
            r = client.post("/custodian/cups", json={"formula_id": fid}, headers=CUSTODIAN)
            assert r.status_code == 201, r.text
    r = client.post(
        "/custodian/rounds",
        json={"name": "Collab round", "participant_labels": list(labels)},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    round_id = r.json()["round_id"]
    r = client.put(
        f"/custodian/rounds/{round_id}/sets",
        json={"sets": {label: formula_ids for label in labels}},
        headers=CUSTODIAN,
    )
    assert r.status_code == 200, r.text
    r = client.post(f"/custodian/rounds/{round_id}/plan", headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    plan = r.json()
    pids = {p["display_name"]: p["participant_id"] for p in plan["participants"]}

    n_positions = len(formula_ids)
    for label in labels:
        pid = pids[label]
        token = participant_headers(int(label[1:]))
        for position in range(1, n_positions + 1):
            r = client.post(
                f"/host/rounds/{round_id}/allocations",
                json={"participant_id": pid},
                headers=HOST,
            )
            assert r.status_code == 200, r.text
            r = client.post(
                f"/host/rounds/{round_id}/deliveries",
                json={"participant_id": pid, "position": position, "confirm": True},
                headers=HOST,
            )
            assert r.status_code == 200, r.text
            if position in reveal.get(label, []):
                r = client.post(
                    f"/host/rounds/{round_id}/reveals",
                    json={"participant_id": pid, "position": position},
                    headers=HOST,
                )
                assert r.status_code == 200, r.text
            value = 5.0 + position + (0.5 if label == labels[0] else 0.0)
            r = client.post(
                f"/participant/rounds/{round_id}/scores",
                json={"position": position, "value": value, "note": f"note {label} p{position}"},
                headers=token,
            )
            assert r.status_code == 200, r.text
    r = client.post(f"/custodian/rounds/{round_id}/end", headers=CUSTODIAN)
    assert r.status_code == 200, r.text
    r = client.post(f"/custodian/rounds/{round_id}/summary/authorize", headers=CUSTODIAN)
    assert r.status_code == 200, r.text
    return {
        "round_id": round_id,
        "formula_ids": formula_ids,
        "participant_ids": pids,
        "labels": list(labels),
    }


def make_partner(client: TestClient, name: str = "Partner A", base_url: str = DEAD_URL) -> str:
    r = client.post(
        "/custodian/partners",
        json={"name": name, "base_url": base_url, "delivery_token": "partner-ingest-demo-token"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()["partner_id"]


def make_collaboration(
    client: TestClient, round_id: str, partner_id: str, label: str = "Study 1"
) -> str:
    r = client.post(
        "/custodian/collaborations",
        json={"round_id": round_id, "partner_id": partner_id, "label": label},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()["collaboration_id"]
