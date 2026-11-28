"""End-to-end delivery tests: studio and partner as separate services talking
over real HTTP (loopback), including the lost-confirmation + restart
recovery scenario."""

from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.main import create_app
from partner_app.main import create_partner_app

from .support import (
    CUSTODIAN,
    INGEST,
    READER,
    completed_round,
    make_collaboration,
    participant_headers,
)

P01 = participant_headers(1)
P02 = participant_headers(2)


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class PartnerServer:
    """The partner service as a real HTTP server in a background thread."""

    def __init__(self, db_path: str, port: int, delay: float = 0.0) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        app = create_partner_app(db_path, inbox_delay_seconds=delay)
        config = uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="warning", access_log=False
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> "PartnerServer":
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return self
            time.sleep(0.02)
        raise RuntimeError("partner server did not start")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture()
def partner(tmp_path):
    """A running partner server plus an httpx client; yields (server, http, db_path)."""

    port = free_port()
    db_path = str(tmp_path / "partner.sqlite3")
    server = PartnerServer(db_path, port).start()
    http = httpx.Client(base_url=server.base_url, headers=READER, timeout=5)
    yield server, http, db_path
    http.close()
    server.stop()


@pytest.fixture()
def studio(tmp_path):
    db_path = str(tmp_path / "tasting.sqlite3")
    app = create_app(db_path, delivery_timeout=0.3)
    with TestClient(app) as client:
        yield client, db_path


def _make_partner_record(client, base_url: str) -> str:
    r = client.post(
        "/custodian/partners",
        json={"name": "Partner A", "base_url": base_url, "delivery_token": "partner-ingest-demo-token"},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()["partner_id"]


def _status(client, collaboration_id: str, headers: dict) -> dict:
    r = client.get(f"/participant/collaborations/{collaboration_id}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["my"]


def _pseudonym(client, collaboration_id: str, display_name: str) -> str:
    r = client.get(f"/custodian/collaborations/{collaboration_id}", headers=CUSTODIAN)
    assert r.status_code == 200
    for p in r.json()["participants"]:
        if p["display_name"] == display_name:
            return p["pseudonym"]
    raise AssertionError("participant not found")


def _wait_for(predicate, timeout: float = 5.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


# ---------------------------------------------------------------------------
# Happy path over real HTTP
# ---------------------------------------------------------------------------


def test_full_lifecycle_over_http(studio, partner):
    client, _ = studio
    server, http, _ = partner
    ctx = completed_round(client)
    partner_id = _make_partner_record(client, server.base_url)
    collaboration_id = make_collaboration(client, ctx["round_id"], partner_id)

    # The announcement was flushed synchronously at registration.
    listed = http.get("/collaborations").json()["collaborations"]
    assert [c["collaboration_id"] for c in listed] == [collaboration_id]
    assert listed[0]["results_available"] == 0  # registration alone shares nothing

    # Consent -> delivered immediately -> effective on both sides.
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "c1"},
        headers=P01,
    )
    assert r.status_code == 200 and r.json()["status"] == "effective"
    pseudonym = _pseudonym(client, collaboration_id, "P01")
    result = http.get(f"/collaborations/{collaboration_id}/results/{pseudonym}")
    assert result.status_code == 200
    fid1, fid2 = ctx["formula_ids"]
    assert result.json()["scores"] == [
        {"formula_id": fid1, "value": 6.5},
        {"formula_id": fid2, "value": 7.5},
    ]
    assert _status(client, collaboration_id, P01)["partner_state"] == "shared"

    # Withdraw -> the result disappears from the partner.
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/withdraw",
        json={"request_id": "w1"},
        headers=P01,
    )
    assert r.json()["status"] == "effective"
    assert http.get(f"/collaborations/{collaboration_id}/results/{pseudonym}").status_code == 404
    assert _status(client, collaboration_id, P01)["partner_state"] == "erased"

    # Re-consent after withdrawal -> the result is back.
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "c2"},
        headers=P01,
    )
    assert r.json()["status"] == "effective"
    assert http.get(f"/collaborations/{collaboration_id}/results/{pseudonym}").status_code == 200


def test_partner_offline_at_accept_then_recovers(studio, tmp_path):
    client, _ = studio
    ctx = completed_round(client)
    port = free_port()  # nothing listens here yet
    partner_id = _make_partner_record(client, f"http://127.0.0.1:{port}")
    collaboration_id = make_collaboration(client, ctx["round_id"], partner_id)
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "c1"},
        headers=P01,
    )
    # Accepted and persisted even though the partner is down; not effective.
    assert r.json()["status"] == "pending_confirmation"

    server = PartnerServer(str(tmp_path / "partner.sqlite3"), port).start()
    try:
        r = client.post("/custodian/deliveries/flush", headers=CUSTODIAN)
        assert r.status_code == 200 and r.json()["delivered"] >= 2  # announce + share
        assert _status(client, collaboration_id, P01)["latest_status"] == "effective"
        pseudonym = _pseudonym(client, collaboration_id, "P01")
        http = httpx.Client(base_url=server.base_url, headers=READER, timeout=5)
        assert http.get(f"/collaborations/{collaboration_id}/results/{pseudonym}").status_code == 200
    finally:
        server.stop()


def test_background_worker_recovers_automatically(tmp_path):
    """With the worker enabled, no manual flush is needed after recovery."""

    studio_db = str(tmp_path / "tasting.sqlite3")
    partner_db = str(tmp_path / "partner.sqlite3")
    port = free_port()
    app = create_app(
        studio_db, delivery_worker=True, delivery_timeout=0.3, worker_interval=0.1
    )
    with TestClient(app) as client:
        ctx = completed_round(client)
        partner_id = _make_partner_record(client, f"http://127.0.0.1:{port}")
        collaboration_id = make_collaboration(client, ctx["round_id"], partner_id)
        client.post(
            f"/participant/collaborations/{collaboration_id}/consent",
            json={"request_id": "c1"},
            headers=P01,
        )
        assert _status(client, collaboration_id, P01)["latest_status"] == "pending_confirmation"
        server = PartnerServer(partner_db, port).start()
        try:
            assert _wait_for(
                lambda: _status(client, collaboration_id, P01)["latest_status"] == "effective",
                timeout=10,
            )
        finally:
            server.stop()


# ---------------------------------------------------------------------------
# The required failure scenario: applied on the partner, confirmation lost,
# withdrawal accepted meanwhile, both ends restart, recovery converges.
# ---------------------------------------------------------------------------


def test_lost_confirmation_withdraw_and_restart_recovery(studio, partner, tmp_path):
    client, studio_db = studio
    server, http, partner_db = partner
    ctx = completed_round(client)
    partner_id = _make_partner_record(client, server.base_url)
    collaboration_id = make_collaboration(client, ctx["round_id"], partner_id)

    # P01 consents while everything is healthy.
    r = client.post(
        f"/participant/collaborations/{collaboration_id}/consent",
        json={"request_id": "p01-c1"},
        headers=P01,
    )
    assert r.json()["status"] == "effective"
    p01_pseudonym = _pseudonym(client, collaboration_id, "P01")
    p02_pseudonym = _pseudonym(client, collaboration_id, "P02")

    # The partner restarts with a slow inbox: it applies and commits every
    # delivery, but its response arrives after the studio's timeout.
    server.stop()
    server = PartnerServer(partner_db, server.port, delay=1.0).start()
    try:
        r = client.post(
            f"/participant/collaborations/{collaboration_id}/consent",
            json={"request_id": "p02-c1"},
            headers=P02,
        )
        # The studio timed out waiting for the confirmation: pending, neither
        # success nor "never accepted".
        assert r.json()["status"] == "pending_confirmation"
        # ...but the partner did apply it: P02's result is already readable.
        assert _wait_for(
            lambda: http.get(
                f"/collaborations/{collaboration_id}/results/{p02_pseudonym}"
            ).status_code
            == 200,
            timeout=5,
        )
        assert _status(client, collaboration_id, P02)["latest_status"] == "pending_confirmation"

        # The studio accepts P02's withdrawal while the consent is still
        # unconfirmed; the earlier op shows as superseded.
        r = client.post(
            f"/participant/collaborations/{collaboration_id}/withdraw",
            json={"request_id": "p02-w1"},
            headers=P02,
        )
        assert r.json()["status"] == "pending_confirmation"
        mine = _status(client, collaboration_id, P02)
        assert mine["latest_intent"] == "withdraw"
        deliveries = {o["seq"]: o["delivery"] for o in mine["operations"]}
        assert deliveries == {1: "superseded", 2: "pending"}
    finally:
        server.stop()

    # Both ends restart.  While the studio is "down" (no app), the partner
    # keeps serving the delivered, not-yet-withdrawn results.
    server = PartnerServer(partner_db, server.port, delay=0.0).start()
    try:
        assert http.get(f"/collaborations/{collaboration_id}/results/{p01_pseudonym}").status_code == 200
        assert http.get(f"/collaborations/{collaboration_id}/results/{p02_pseudonym}").status_code == 200

        app2 = create_app(studio_db, delivery_timeout=2.0)
        with TestClient(app2) as client2:
            # Still pending after the restart: nothing was forgotten, nothing
            # was assumed.
            assert _status(client2, collaboration_id, P02)["latest_status"] == "pending_confirmation"
            r = client2.post("/custodian/deliveries/flush", headers=CUSTODIAN)
            assert r.status_code == 200 and r.json()["delivered"] == 2
            # The partner now reflects the last accepted intent: withdrawn.
            mine = _status(client2, collaboration_id, P02)
            assert mine["latest_intent"] == "withdraw"
            assert mine["latest_status"] == "effective"
            assert mine["partner_state"] == "erased"
            assert (
                http.get(f"/collaborations/{collaboration_id}/results/{p02_pseudonym}").status_code
                == 404
            )
            # P01's share is untouched.
            assert (
                http.get(f"/collaborations/{collaboration_id}/results/{p01_pseudonym}").status_code
                == 200
            )

            # A late duplicate of the old consent cannot reopen the result.
            late = httpx.post(
                f"{server.base_url}/inbox/deliveries",
                headers=INGEST,
                json={
                    "collaboration_id": collaboration_id,
                    "pseudonym": p02_pseudonym,
                    "seq": 1,
                    "request_id": "p02-c1-late-copy",
                    "op": "share",
                    "scores": [{"formula_id": ctx["formula_ids"][0], "value": 6.5}],
                },
            )
            assert late.json()["outcome"] == "stale"
            assert (
                http.get(f"/collaborations/{collaboration_id}/results/{p02_pseudonym}").status_code
                == 404
            )

            # P02 re-consents; a late duplicate of the old withdrawal cannot
            # erase the now-effective consent.
            r = client2.post(
                f"/participant/collaborations/{collaboration_id}/consent",
                json={"request_id": "p02-c2"},
                headers=P02,
            )
            assert r.json()["status"] == "effective"
            late = httpx.post(
                f"{server.base_url}/inbox/deliveries",
                headers=INGEST,
                json={
                    "collaboration_id": collaboration_id,
                    "pseudonym": p02_pseudonym,
                    "seq": 2,
                    "request_id": "p02-w1-late-copy",
                    "op": "erase",
                },
            )
            assert late.json()["outcome"] == "stale"
            assert (
                http.get(f"/collaborations/{collaboration_id}/results/{p02_pseudonym}").status_code
                == 200
            )
    finally:
        server.stop()
