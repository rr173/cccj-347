"""Partner-service tests: inbox idempotency, sequence guard, erasure
semantics, reader scoping and atomicity of stored results."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from partner_app.db import connect
from partner_app.main import create_partner_app

from .support import INGEST, READER


@pytest.fixture()
def partner(tmp_path):
    db_path = str(tmp_path / "partner.sqlite3")
    app = create_partner_app(db_path)
    with TestClient(app) as client:
        yield client, db_path


def _announce(client, collaboration_id: str = "collab-1", label: str = "Study"):
    return client.post(
        "/inbox/collaborations",
        json={"collaboration_id": collaboration_id, "label": label},
        headers=INGEST,
    )


def _deliver(client, *, pseudonym="S-AAA", seq=1, request_id="r1", op="share",
             scores=None, collaboration_id="collab-1"):
    body = {
        "collaboration_id": collaboration_id,
        "pseudonym": pseudonym,
        "seq": seq,
        "request_id": request_id,
        "op": op,
    }
    if scores is not None:
        body["scores"] = scores
    return client.post("/inbox/deliveries", json=body, headers=INGEST)


SCORES = [{"formula_id": 3, "value": 7.5}, {"formula_id": 5, "value": 8.0}]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def test_auth_boundaries(partner):
    client, _ = partner
    assert client.post("/inbox/collaborations", json={}).status_code == 401
    assert client.get("/collaborations").status_code == 401
    # The reader credential cannot deliver; the ingest credential cannot read.
    r = client.post(
        "/inbox/collaborations",
        json={"collaboration_id": "c", "label": "x"},
        headers=READER,
    )
    assert r.status_code == 403
    _announce(client)
    r = client.get("/collaborations", headers=INGEST)
    assert r.status_code == 403
    r = client.get("/collaborations/collab-1/results", headers=INGEST)
    assert r.status_code == 403


# ---------------------------------------------------------------------------
# Announcement and delivery idempotency
# ---------------------------------------------------------------------------


def test_announcement_is_idempotent(partner):
    client, _ = partner
    assert _announce(client).json()["outcome"] == "announced"
    assert _announce(client).json()["outcome"] == "already_announced"
    listed = client.get("/collaborations", headers=READER).json()["collaborations"]
    assert len(listed) == 1 and listed[0]["results_available"] == 0


def test_delivery_requires_announced_collaboration(partner):
    client, _ = partner
    r = _deliver(client, collaboration_id="nope", scores=SCORES)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "unknown_collaboration"


def test_share_apply_and_idempotent_replay(partner):
    client, _ = partner
    _announce(client)
    r = _deliver(client, scores=SCORES)
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "applied"
    assert r.json()["effective_state"] == "shared"
    # Same request id, same content: replayed, not re-accepted.
    r2 = _deliver(client, scores=SCORES)
    assert r2.json()["outcome"] == "applied" and r2.json()["replayed"] is True
    conn = connect(client.app.state.db_path)
    try:
        n = conn.execute("SELECT COUNT(*) AS c FROM deliveries").fetchone()["c"]
        assert n == 1
    finally:
        conn.close()
    # Same request id, different payload: rejected.
    r3 = _deliver(client, scores=[{"formula_id": 3, "value": 1.0}])
    assert r3.status_code == 409 and r3.json()["error"]["code"] == "request_id_conflict"
    # Same request id, different operation: rejected.
    r4 = _deliver(client, op="erase")
    assert r4.status_code == 409 and r4.json()["error"]["code"] == "request_id_conflict"


def test_reader_sees_complete_results_or_none(partner):
    client, _ = partner
    _announce(client)
    _deliver(client, pseudonym="S-AAA", seq=1, request_id="a1", scores=SCORES)
    _deliver(client, pseudonym="S-BBB", seq=1, request_id="b1", scores=[])
    listed = client.get("/collaborations/collab-1/results", headers=READER)
    assert listed.status_code == 200
    results = {r["pseudonym"]: r["scores"] for r in listed.json()["results"]}
    assert results == {"S-AAA": SCORES, "S-BBB": []}
    one = client.get("/collaborations/collab-1/results/S-AAA", headers=READER)
    assert one.status_code == 200 and one.json()["scores"] == SCORES
    # Unknown pseudonym / collaboration: no result.
    assert client.get("/collaborations/collab-1/results/S-ZZZ", headers=READER).status_code == 404
    assert client.get("/collaborations/nope/results", headers=READER).status_code == 404


# ---------------------------------------------------------------------------
# Erasure semantics
# ---------------------------------------------------------------------------


def test_erase_deletes_result_and_score_content(partner):
    client, db_path = partner
    _announce(client)
    _deliver(client, seq=1, request_id="c1", scores=SCORES)
    r = _deliver(client, seq=2, request_id="w1", op="erase")
    assert r.json()["outcome"] == "applied"
    assert r.json()["effective_state"] == "erased"
    # The readable result is gone.
    assert client.get("/collaborations/collab-1/results/S-AAA", headers=READER).status_code == 404
    assert client.get("/collaborations/collab-1/results", headers=READER).json()["results"] == []
    conn = connect(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM results").fetchone()["c"] == 0
        # Delivery facts remain, but no score-derived content does.
        rows = conn.execute(
            "SELECT op, outcome, payload_hmac FROM deliveries ORDER BY id"
        ).fetchall()
        assert [(r["op"], r["outcome"]) for r in rows] == [("share", "applied"), ("erase", "applied")]
        assert all(r["payload_hmac"] is None for r in rows)
        state = conn.execute("SELECT * FROM participant_states").fetchone()
        assert state["state"] == "erased" and state["last_applied_seq"] == 2
    finally:
        conn.close()


def test_erase_replay_after_scrub_is_consistent(partner):
    client, _ = partner
    _announce(client)
    _deliver(client, seq=1, request_id="c1", scores=SCORES)
    _deliver(client, seq=2, request_id="w1", op="erase")
    # Replaying the old share after its fingerprint was scrubbed still returns
    # the stored outcome and changes nothing.
    r = _deliver(client, seq=1, request_id="c1", scores=SCORES)
    assert r.json()["outcome"] == "applied" and r.json()["replayed"] is True
    assert r.json()["effective_state"] == "erased"
    assert client.get("/collaborations/collab-1/results/S-AAA", headers=READER).status_code == 404


# ---------------------------------------------------------------------------
# Sequence guard: late operations must not resurrect or erase
# ---------------------------------------------------------------------------


def test_late_share_does_not_reopen_effective_erase(partner):
    client, _ = partner
    _announce(client)
    _deliver(client, seq=1, request_id="c1", scores=SCORES)
    _deliver(client, seq=2, request_id="w1", op="erase")
    # A delayed duplicate of the consent arrives with a *new* request id (it
    # was never seen here): it is recorded but must not reopen the result.
    r = _deliver(client, seq=1, request_id="c1-late-copy", scores=SCORES)
    assert r.json()["outcome"] == "stale"
    assert r.json()["effective_state"] == "erased"
    assert client.get("/collaborations/collab-1/results/S-AAA", headers=READER).status_code == 404


def test_late_erase_does_not_remove_effective_later_share(partner):
    client, _ = partner
    _announce(client)
    _deliver(client, seq=1, request_id="c1", scores=SCORES)
    _deliver(client, seq=2, request_id="w1", op="erase")
    _deliver(client, seq=3, request_id="c2", scores=SCORES)
    r = _deliver(client, seq=2, request_id="w1-late-copy", op="erase")
    assert r.json()["outcome"] == "stale"
    assert r.json()["effective_state"] == "shared"
    assert client.get("/collaborations/collab-1/results/S-AAA", headers=READER).status_code == 200


def test_out_of_order_first_arrival_converges_to_highest_seq(partner):
    client, _ = partner
    _announce(client)
    # The erase (seq 2) arrives before the share (seq 1).
    r = _deliver(client, seq=2, request_id="w1", op="erase")
    assert r.json()["outcome"] == "applied"
    r = _deliver(client, seq=1, request_id="c1", scores=SCORES)
    assert r.json()["outcome"] == "stale"
    assert client.get("/collaborations/collab-1/results/S-AAA", headers=READER).status_code == 404


def test_sequences_are_independent_per_pseudonym(partner):
    client, _ = partner
    _announce(client)
    _deliver(client, pseudonym="S-AAA", seq=1, request_id="a1", scores=SCORES)
    _deliver(client, pseudonym="S-AAA", seq=2, request_id="a2", op="erase")
    # Another pseudonym's seq 1 is unaffected by S-AAA's high-water mark.
    r = _deliver(client, pseudonym="S-BBB", seq=1, request_id="b1", scores=SCORES)
    assert r.json()["outcome"] == "applied"
    assert client.get("/collaborations/collab-1/results/S-BBB", headers=READER).status_code == 200


def test_restart_keeps_partner_state(partner):
    client, db_path = partner
    _announce(client)
    _deliver(client, seq=1, request_id="c1", scores=SCORES)
    app2 = create_partner_app(db_path)
    with TestClient(app2) as client2:
        r = client2.get("/collaborations/collab-1/results/S-AAA", headers=READER)
        assert r.status_code == 200 and r.json()["scores"] == SCORES
        # The high-water mark survived, so a late erase stays stale.
        r = client2.post(
            "/inbox/deliveries",
            json={
                "collaboration_id": "collab-1",
                "pseudonym": "S-AAA",
                "seq": 1,
                "request_id": "late",
                "op": "erase",
            },
            headers=INGEST,
        )
        assert r.json()["outcome"] == "stale"
