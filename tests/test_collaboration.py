"""Studio-side collaboration tests (partner service unreachable).

Covers registration gating, consent/withdraw state machine, request-id
idempotency, participant scoping, payload minimality, trial-record
immutability, cross-collaboration isolation, and the v1 -> v2 upgrade path.
"""

from __future__ import annotations

import json
import os

import pytest
from fastapi.testclient import TestClient

from app.db import connect, init_db
from app.main import create_app

from .support import (
    CUSTODIAN,
    HOST,
    DEAD_URL,
    completed_round,
    make_collaboration,
    make_partner,
    participant_headers,
)

P01 = participant_headers(1)
P02 = participant_headers(2)


@pytest.fixture()
def studio(tmp_path):
    db_path = str(tmp_path / "tasting.sqlite3")
    app = create_app(db_path)
    with TestClient(app) as client:
        yield client, db_path


def _outbox_messages(db_path: str, collaboration_id: str) -> list[dict]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM delivery_outbox WHERE collaboration_id=? ORDER BY id",
            (collaboration_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _consent_ops(db_path: str, collaboration_id: str) -> list[dict]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM consent_ops WHERE collaboration_id=? ORDER BY participant_id, seq",
            (collaboration_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _register(studio_client) -> tuple[str, str, dict]:
    """A completed round plus a registered collaboration (partner offline)."""

    ctx = completed_round(studio_client)
    partner_id = make_partner(studio_client)
    collaboration_id = make_collaboration(studio_client, ctx["round_id"], partner_id)
    return collaboration_id, partner_id, ctx


# ---------------------------------------------------------------------------
# Registration gating
# ---------------------------------------------------------------------------


def test_registration_requires_ended_round(studio):
    client, _ = studio
    # Build a round that is still running (not ended).
    formula_ids = []
    for name in ("A", "B"):
        r = client.post("/custodian/formulas", json={"name": name}, headers=CUSTODIAN)
        formula_ids.append(r.json()["formula_id"])
    r = client.post(
        "/custodian/rounds",
        json={"name": "open round", "participant_labels": ["P01"]},
        headers=CUSTODIAN,
    )
    round_id = r.json()["round_id"]
    partner_id = make_partner(client)
    r = client.post(
        "/custodian/collaborations",
        json={"round_id": round_id, "partner_id": partner_id, "label": "X"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "round_not_ended"


def test_registration_requires_authorised_summary(studio):
    client, _ = studio
    # Completed round flow minus the authorisation step: end it manually.
    ctx = completed_round(client)
    # completed_round already authorised; build another round and only end it.
    r = client.post(
        "/custodian/rounds",
        json={"name": "second", "participant_labels": ["P03"]},
        headers=CUSTODIAN,
    )
    round_id = r.json()["round_id"]
    client.put(
        f"/custodian/rounds/{round_id}/sets",
        json={"sets": {"P03": ctx["formula_ids"]}},
        headers=CUSTODIAN,
    )
    client.post(f"/custodian/rounds/{round_id}/plan", headers=CUSTODIAN)
    client.post(f"/custodian/rounds/{round_id}/end", headers=CUSTODIAN)
    partner_id = make_partner(client, name="Partner B")
    r = client.post(
        "/custodian/collaborations",
        json={"round_id": round_id, "partner_id": partner_id, "label": "X"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "summary_not_authorized"


def test_duplicate_registration_rejected(studio):
    client, _ = studio
    ctx = completed_round(client)
    partner_id = make_partner(client)
    make_collaboration(client, ctx["round_id"], partner_id)
    r = client.post(
        "/custodian/collaborations",
        json={"round_id": ctx["round_id"], "partner_id": partner_id, "label": "again"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "collaboration_exists"


def test_registration_delivers_nothing_by_itself(studio):
    """Authorising the round summary is not consent: the outbox holds only the
    announcement, and no consent op exists."""

    client, db_path = studio
    collaboration_id, _, _ = _register(client)
    messages = _outbox_messages(db_path, collaboration_id)
    assert [m["kind"] for m in messages] == ["announce"]
    assert _consent_ops(db_path, collaboration_id) == []


def test_partner_crud(studio):
    client, _ = studio
    r = client.post(
        "/custodian/partners",
        json={"name": "Institute", "base_url": "https://partner.example.org/", "delivery_token": "t"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["base_url"] == "https://partner.example.org"  # trailing slash stripped
    assert "delivery_token" not in body and "token" not in body
    r = client.get("/custodian/partners", headers=CUSTODIAN)
    assert r.status_code == 200
    assert all("token" not in p for p in r.json()["partners"])
    # Duplicate name rejected.
    r = client.post(
        "/custodian/partners",
        json={"name": "Institute", "base_url": "http://x", "delivery_token": "t"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 409
    # Bad URL rejected.
    r = client.post(
        "/custodian/partners",
        json={"name": "Other", "base_url": "ftp://x", "delivery_token": "t"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# Consent / withdraw state machine and request-id idempotency
# ---------------------------------------------------------------------------


def test_consent_accepted_and_pending_while_partner_offline(studio):
    client, db_path = studio
    collaboration_id, _, _ = _register(client)
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "p01-c1"},
        headers=P01,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["op"] == "consent" and body["seq"] == 1
    assert body["replayed"] is False
    # The acceptance is persisted even though the partner is unreachable, and
    # the failure is neither success nor "never accepted": it is pending.
    assert body["status"] == "pending_confirmation"
    ops = _consent_ops(db_path, collaboration_id)
    assert len(ops) == 1 and ops[0]["delivered_at"] is None
    messages = _outbox_messages(db_path, collaboration_id)
    assert len(messages) == 2  # announcement + the share op
    # The in-order lane stops at the first failure: the announcement carries
    # the failed attempt; the share op behind it is still waiting.
    assert messages[0]["delivered_at"] is None
    assert messages[0]["attempts"] >= 1
    assert messages[0]["last_error"]
    assert messages[-1]["delivered_at"] is None


def test_request_id_idempotency(studio):
    client, _ = studio
    collaboration_id, _, _ = _register(client)
    url = f"/participant/collaborations/{collaboration_id}"
    first = client.post(f"{url}/consent", json={"request_id": "r1"}, headers=P01)
    assert first.status_code == 200
    # Same id, same operation: replayed, no new acceptance.
    again = client.post(f"{url}/consent", json={"request_id": "r1"}, headers=P01)
    assert again.status_code == 200
    assert again.json()["replayed"] is True
    assert again.json()["seq"] == first.json()["seq"]
    # Same id, different operation: rejected.
    conflict = client.post(f"{url}/withdraw", json={"request_id": "r1"}, headers=P01)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "request_id_reused"
    # A fresh id works.
    withdrawn = client.post(f"{url}/withdraw", json={"request_id": "r2"}, headers=P01)
    assert withdrawn.status_code == 200
    assert withdrawn.json()["seq"] == 2
    assert _consent_ops_count(client, collaboration_id) == 2


def _consent_ops_count(client, collaboration_id) -> int:
    # Custodian view exposes the operation history per participant.
    r = client.get(f"/custodian/collaborations/{collaboration_id}", headers=CUSTODIAN)
    assert r.status_code == 200
    return sum(len(p["operations"]) for p in r.json()["participants"])


def test_consent_state_machine(studio):
    client, _ = studio
    collaboration_id, _, _ = _register(client)
    url = f"/participant/collaborations/{collaboration_id}"
    # Withdraw before any consent.
    r = client.post(f"{url}/withdraw", json={"request_id": "w0"}, headers=P02)
    assert r.status_code == 409 and r.json()["error"]["code"] == "nothing_to_withdraw"
    # Consent, then a second consent with a new id is refused.
    assert client.post(f"{url}/consent", json={"request_id": "c1"}, headers=P02).status_code == 200
    r = client.post(f"{url}/consent", json={"request_id": "c2"}, headers=P02)
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_consented"
    # Withdraw, then a second withdraw is refused.
    assert client.post(f"{url}/withdraw", json={"request_id": "w1"}, headers=P02).status_code == 200
    r = client.post(f"{url}/withdraw", json={"request_id": "w2"}, headers=P02)
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_withdrawn"
    # Re-consent after withdrawal is allowed and advances the sequence.
    r = client.post(f"{url}/consent", json={"request_id": "c3"}, headers=P02)
    assert r.status_code == 200 and r.json()["seq"] == 3


def test_request_id_scope_is_per_participant(studio):
    client, _ = studio
    collaboration_id, _, _ = _register(client)
    url = f"/participant/collaborations/{collaboration_id}"
    assert client.post(f"{url}/consent", json={"request_id": "same"}, headers=P01).status_code == 200
    # The other participant may use the same request id: the idempotency
    # scope is (collaboration, participant).
    assert client.post(f"{url}/consent", json={"request_id": "same"}, headers=P02).status_code == 200


# ---------------------------------------------------------------------------
# Payload minimality
# ---------------------------------------------------------------------------


def test_consent_payload_contains_only_final_blind_scores(studio):
    client, db_path = studio
    # P01 reveals position 2 before scoring: that score is non-blind and must
    # never be delivered.  P01's note texts must not leave the studio either.
    ctx = completed_round(client, reveal={"P01": [2]})
    partner_id = make_partner(client)
    collaboration_id = make_collaboration(client, ctx["round_id"], partner_id)
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "c1"},
        headers=P01,
    )
    assert r.status_code == 200
    messages = _outbox_messages(db_path, collaboration_id)
    share = json.loads(messages[-1]["message_json"])
    assert set(share) == {
        "type", "message_id", "collaboration_id", "pseudonym", "seq", "request_id", "op", "scores",
    }
    assert share["op"] == "share"
    assert share["pseudonym"].startswith("S-")
    # Only the blind position-1 score; only (formula number, value) pairs.
    fid1, fid2 = ctx["formula_ids"]
    assert share["scores"] == [{"formula_id": fid1, "value": 6.5}]
    assert all(set(item) == {"formula_id", "value"} for item in share["scores"])
    # Nothing else leaks: no display name, blind code, cup serial, note.
    raw = messages[-1]["message_json"]
    for forbidden in ("P01", "B-", "C-", "note", "blind", "cup"):
        assert forbidden not in raw
    # The non-blind formula id appears nowhere in the payload.
    assert fid2 not in [item["formula_id"] for item in share["scores"]]


def test_pseudonym_stability_and_unlinkability(studio):
    client, db_path = studio
    ctx = completed_round(client)
    pa = make_partner(client, name="PA")
    pb = make_partner(client, name="PB", base_url="http://127.0.0.1:2")
    ca = make_collaboration(client, ctx["round_id"], pa, label="A")
    cb = make_collaboration(client, ctx["round_id"], pb, label="B")
    client.post(f"/participant/collaborations/{ca}/consent", json={"request_id": "c1"}, headers=P01)
    client.post(f"/participant/collaborations/{ca}/withdraw", json={"request_id": "w1"}, headers=P01)
    client.post(f"/participant/collaborations/{ca}/consent", json={"request_id": "c2"}, headers=P01)
    client.post(f"/participant/collaborations/{cb}/consent", json={"request_id": "c1"}, headers=P01)
    shares_a = [
        json.loads(m["message_json"])
        for m in _outbox_messages(db_path, ca)
        if m["kind"] == "op"
    ]
    shares_b = [
        json.loads(m["message_json"])
        for m in _outbox_messages(db_path, cb)
        if m["kind"] == "op"
    ]
    # Stable within one collaboration across consent/withdraw/re-consent...
    assert len({m["pseudonym"] for m in shares_a}) == 1
    # ...but not linkable across collaborations.
    assert shares_a[0]["pseudonym"] != shares_b[0]["pseudonym"]


# ---------------------------------------------------------------------------
# Scoping and authorisation
# ---------------------------------------------------------------------------


def test_participant_sees_only_own_status(studio):
    client, _ = studio
    collaboration_id, _, _ = _register(client)
    client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "c1"},
        headers=P01,
    )
    mine = client.get(f"/participant/collaborations/{collaboration_id}", headers=P02)
    assert mine.status_code == 200
    assert mine.json()["my"]["operations"] == []
    assert mine.json()["my"]["latest_intent"] is None
    # P01's own view carries exactly their own operation.
    p01_view = client.get(f"/participant/collaborations/{collaboration_id}", headers=P01)
    ops = p01_view.json()["my"]["operations"]
    assert [o["op"] for o in ops] == ["consent"]
    # The list endpoint is scoped the same way.
    listed = client.get("/participant/collaborations", headers=P02).json()["collaborations"]
    assert len(listed) == 1 and listed[0]["my"]["operations"] == []


def test_roles_cannot_act_for_participants(studio):
    client, _ = studio
    collaboration_id, _, _ = _register(client)
    url = f"/participant/collaborations/{collaboration_id}"
    # The custodian cannot consent on a participant's behalf.
    r = client.post(f"{url}/consent", json={"request_id": "x"}, headers=CUSTODIAN)
    assert r.status_code == 403
    r = client.post(f"{url}/withdraw", json={"request_id": "x"}, headers=CUSTODIAN)
    assert r.status_code == 403
    # Nor can the host.
    r = client.post(f"{url}/consent", json={"request_id": "x"}, headers=HOST)
    assert r.status_code == 403
    # Participants cannot see custodian collaboration views.
    r = client.get(f"/custodian/collaborations/{collaboration_id}", headers=P01)
    assert r.status_code == 403
    # But the custodian can read the status view.
    r = client.get(f"/custodian/collaborations/{collaboration_id}", headers=CUSTODIAN)
    assert r.status_code == 200
    names = {p["display_name"] for p in r.json()["participants"]}
    assert names == {"P01", "P02"}


def test_withdrawal_does_not_touch_trial_records(studio):
    client, _ = studio
    collaboration_id, _, ctx = _register(client)
    before = client.get(f"/custodian/rounds/{ctx['round_id']}/summary", headers=CUSTODIAN).json()
    url = f"/participant/collaborations/{collaboration_id}"
    client.post(f"{url}/consent", json={"request_id": "c1"}, headers=P01)
    client.post(f"{url}/withdraw", json={"request_id": "w1"}, headers=P01)
    after = client.get(f"/custodian/rounds/{ctx['round_id']}/summary", headers=CUSTODIAN).json()
    assert before == after


def test_cross_collaboration_isolation(studio):
    client, _ = studio
    ctx = completed_round(client)
    pa = make_partner(client, name="PA")
    pb = make_partner(client, name="PB", base_url="http://127.0.0.1:2")
    ca = make_collaboration(client, ctx["round_id"], pa, label="A")
    cb = make_collaboration(client, ctx["round_id"], pb, label="B")
    # P01 consents in A only; P02 consents in both.
    client.post(f"/participant/collaborations/{ca}/consent", json={"request_id": "r1"}, headers=P01)
    client.post(f"/participant/collaborations/{cb}/consent", json={"request_id": "r1"}, headers=P02)
    client.post(f"/participant/collaborations/{ca}/consent", json={"request_id": "r1"}, headers=P02)
    # Withdrawing from A affects neither P01's (absent) nor P02's state in B.
    client.post(f"/participant/collaborations/{ca}/withdraw", json={"request_id": "r2"}, headers=P01)
    view_b_p02 = client.get(f"/participant/collaborations/{cb}", headers=P02).json()["my"]
    assert view_b_p02["latest_intent"] == "consent"
    view_a_p02 = client.get(f"/participant/collaborations/{ca}", headers=P02).json()["my"]
    assert view_a_p02["latest_intent"] == "consent"
    view_a_p01 = client.get(f"/participant/collaborations/{ca}", headers=P01).json()["my"]
    assert view_a_p01["latest_intent"] == "withdraw"
    # Same request id in a different collaboration is a different scope.
    assert client.post(
        f"/participant/collaborations/{cb}/consent", json={"request_id": "r1"}, headers=P01
    ).status_code == 200


# ---------------------------------------------------------------------------
# Upgrade path: a v1 database keeps working after the schema upgrade
# ---------------------------------------------------------------------------


def _downgrade_to_v1(db_path: str) -> None:
    """Simulate a pre-collaboration (v1) database file."""

    conn = connect(db_path)
    try:
        for table in (
            "delivery_outbox",
            "consent_ops",
            "collaboration_participants",
            "collaborations",
            "partners",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("PRAGMA user_version = 1")
    finally:
        conn.close()


def test_upgrade_from_v1_keeps_trial_flows(studio):
    client, db_path = studio
    # Build trial data on a v1-shaped database, then upgrade by re-init.
    ctx = completed_round(client)
    round_id = ctx["round_id"]
    _downgrade_to_v1(db_path)
    conn = connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        init_db(conn)  # the upgrade: additive only
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    finally:
        conn.close()
    # The old trial flows still work: summary, blind summary, plan views.
    r = client.get(f"/custodian/rounds/{round_id}/summary", headers=CUSTODIAN)
    assert r.status_code == 200 and r.json()["scores_blind"]
    r = client.get(f"/host/rounds/{round_id}/summary", headers=HOST)
    assert r.status_code == 200
    r = client.get(f"/custodian/rounds/{round_id}", headers=CUSTODIAN)
    assert r.status_code == 200
    # And the pre-upgrade round can be registered for a collaboration.
    partner_id = make_partner(client)
    collaboration_id = make_collaboration(client, round_id, partner_id)
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "c1"},
        headers=P01,
    )
    assert r.status_code == 200


def test_restart_keeps_consent_state(studio):
    client, db_path = studio
    collaboration_id, _, _ = _register(client)
    client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "c1"},
        headers=P01,
    )
    # Simulate a studio restart: a fresh app object on the same database file.
    app2 = create_app(db_path)
    with TestClient(app2) as client2:
        view = client2.get(f"/participant/collaborations/{collaboration_id}", headers=P01)
        assert view.status_code == 200
        mine = view.json()["my"]
        assert mine["latest_intent"] == "consent"
        assert mine["latest_status"] == "pending_confirmation"
        # A retry with the same request id still replays after the restart.
        r = client2.post(
            f"/participant/collaborations/{collaboration_id}/consent",
            json={"request_id": "c1"},
            headers=P01,
        )
        assert r.status_code == 200 and r.json()["replayed"] is True
