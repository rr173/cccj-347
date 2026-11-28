from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

from app.db import DEFAULT_CUSTODIAN_TOKEN, DEFAULT_HOST_TOKEN, init_db
from app.main import create_app

CUSTODIAN = {"Authorization": f"Bearer {DEFAULT_CUSTODIAN_TOKEN}"}
HOST = {"Authorization": f"Bearer {DEFAULT_HOST_TOKEN}"}


@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "tasting.sqlite3")
    app = create_app(db_path)
    with TestClient(app) as c:
        yield c
    try:
        os.unlink(db_path)
    except FileNotFoundError:
        pass


def participant_headers(i: int = 1) -> dict:
    return {"Authorization": f"Bearer participant-demo-{i:02d}"}


def make_formulas(client: TestClient, names: list[str]) -> list[int]:
    out = []
    for name in names:
        r = client.post("/custodian/formulas", json={"name": name}, headers=CUSTODIAN)
        assert r.status_code == 201, r.text
        out.append(r.json()["formula_id"])
    return out


def make_round(client: TestClient, labels: list[str]) -> dict:
    r = client.post(
        "/custodian/rounds",
        json={"name": "Round " + labels[0], "participant_labels": labels},
        headers=CUSTODIAN,
    )
    assert r.status_code == 201, r.text
    return r.json()


def make_cups(client: TestClient, formula_ids: list[int], each: int = 2) -> dict[int, list[int]]:
    out = {fid: [] for fid in formula_ids}
    for fid in formula_ids:
        for _ in range(each):
            r = client.post(
                "/custodian/cups", json={"formula_id": fid}, headers=CUSTODIAN
            )
            assert r.status_code == 201, r.text
            out[fid].append(r.json()["cup_serial"])
    return out


FORMULA_NAMES = ["Bergamot", "Oudwood", "Vanilla", "Saffron", "Musk", "Cedar"]


def setup_round_simple(client: TestClient, n_participants: int = 2, n_formulas: int = 3):
    formulas = make_formulas(client, FORMULA_NAMES[:n_formulas])
    labels = [f"P{i:02d}" for i in range(1, n_participants + 1)]
    rnd = make_round(client, labels)
    rid = rnd["round_id"]
    sets = {label: formulas for label in labels}
    r = client.put(f"/custodian/rounds/{rid}/sets", json={"sets": sets}, headers=CUSTODIAN)
    assert r.status_code == 200, r.text
    cups = make_cups(client, formulas, each=3)
    return rid, formulas, labels, cups


# ---------------------------------------------------------------------------
# Blind visibility
# ---------------------------------------------------------------------------


def test_host_view_never_contains_formula_names(client):
    rid, formulas, labels, cups = setup_round_simple(client)
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    for pid in [p["participant_id"] for p in r.json()["participants"]]:
        resp = client.post(
            f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST
        )
        assert resp.status_code == 200, resp.text
        for name in FORMULA_NAMES[:3]:
            assert name not in resp.text
    view = client.get(f"/host/rounds/{rid}", headers=HOST)
    assert view.status_code == 200
    for name in FORMULA_NAMES[:3]:
        assert name not in view.text
    assert "formula_name" not in view.text
    assert "formula_id" not in view.text


def test_admin_endpoints_reject_host_and_participant(client):
    rid, *_ = setup_round_simple(client)
    for headers in (HOST, participant_headers(1)):
        assert client.get(f"/custodian/rounds/{rid}", headers=headers).status_code == 403
    assert (
        client.post(
            "/custodian/formulas", json={"name": "X"}, headers=participant_headers(1)
        ).status_code
        == 403
    )


def test_participant_cannot_see_other_participants_positions(client):
    rid, formulas, labels, cups = setup_round_simple(client)
    client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    r = client.get(f"/participant/rounds/{rid}/me", headers=participant_headers(1))
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["positions"]) == len(formulas)
    assert all("formula" not in p for p in body["positions"])


# ---------------------------------------------------------------------------
# Delivery and replacement
# ---------------------------------------------------------------------------


def test_delivery_binds_cup_and_score_cannot_move_after_replacement(client):
    # One formula, so a replacement is available; check score stays with the
    # original serving and cannot be transferred.
    formulas = make_formulas(client, ["Solonote"])
    labels = ["P01"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {"P01": formulas}},
        headers=CUSTODIAN,
    )
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    pid = r.json()["participants"][0]["participant_id"]
    make_cups(client, formulas, each=2)
    alloc = client.post(
        f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST
    )
    assert alloc.status_code == 200, alloc.text

    d = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 1, "confirm": True},
        headers=HOST,
    )
    assert d.status_code == 200, d.text
    first_serial = d.json()["serving"]["cup_serial"]
    score = client.post(
        f"/participant/rounds/{rid}/scores",
        json={"position": 1, "value": 8.0},
        headers=participant_headers(1),
    )
    assert score.status_code == 200, score.text
    assert score.json()["is_blind"] is True

    # Returning the cup must not disturb the score that is already bound to it.
    ret = client.post(
        f"/host/rounds/{rid}/returns",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    assert ret.status_code == 200, ret.text

    # The participant may still amend while their record is open; the score
    # stays bound to the original physical serving.
    amend = client.post(
        f"/participant/rounds/{rid}/scores",
        json={"position": 1, "value": 7.5},
        headers=participant_headers(1),
    )
    assert amend.status_code == 200, amend.text
    assert amend.json()["is_blind"] is True

    # Summary is still sealed until the round ends and the custodian authorises.
    assert client.get(f"/custodian/rounds/{rid}/summary", headers=CUSTODIAN).status_code == 404

    # A returned position cannot be re-delivered after the prefix advanced.
    d2 = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 1, "confirm": True},
        headers=HOST,
    )
    assert d2.status_code == 409
    assert d2.json()["error"]["code"] == "out_of_order"


def test_cup_cannot_be_delivered_to_two_participants(client):
    formulas = make_formulas(client, ["Duplo"])
    labels = ["P01", "P02"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {label: formulas for label in labels}},
        headers=CUSTODIAN,
    )
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    pids = [p["participant_id"] for p in r.json()["participants"]]
    make_cups(client, formulas, each=1)  # exactly one cup, one formula
    for pid in pids:
        resp = client.post(
            f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST
        )
        assert resp.status_code == 200, resp.text
    # Both try to get a cup for their first position; only one can be served.
    delivered = 0
    statuses = []
    for pid in pids:
        resp = client.post(
            f"/host/rounds/{rid}/deliveries",
            json={"participant_id": pid, "position": 1, "confirm": True},
            headers=HOST,
        )
        statuses.append(resp.status_code)
        if resp.status_code == 200:
            delivered += 1
            serial = resp.json()["serving"]["cup_serial"]
            assert serial
    assert delivered == 1, statuses


def test_replacement_uses_same_formula_and_waits_when_none(client):
    formulas = make_formulas(client, ["Alphawood", "Betaleaf"])
    labels = ["P01", "P02"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {label: formulas for label in labels}},
        headers=CUSTODIAN,
    )
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    entries = r.json()["participants"]
    pid = entries[0]["participant_id"]
    first_formula_id = entries[0]["positions"][0]["formula_id"]
    make_cups(client, formulas, each=1)
    alloc = client.post(
        f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST
    )
    assert alloc.status_code == 200, alloc.text
    # Break the allocated cup for position 1.
    rep = client.post(
        f"/host/rounds/{rid}/replacements",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    assert rep.status_code == 200, rep.text
    body = rep.json()
    # There is no second cup of this formula, so the position must wait.
    assert body["outcome"] == "waiting"
    assert body["replacement"] is None
    d = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 1, "confirm": True},
        headers=HOST,
    )
    assert d.status_code == 409
    assert d.json()["error"]["code"] == "cup_not_ready"
    # The host cannot ask for a different formula.
    bad = client.post(
        f"/host/rounds/{rid}/replacements",
        json={"participant_id": pid, "position": 1, "formula_id": 2},
        headers=HOST,
    )
    assert bad.status_code == 422  # unknown field is ignored/rejected, never honoured


# ---------------------------------------------------------------------------
# Reveal semantics
# ---------------------------------------------------------------------------


def test_reveal_is_sticky_and_keeps_existing_scores(client):
    formulas = make_formulas(client, ["Roseabs", "Roastnut"])
    labels = ["P01"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {"P01": formulas}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
    pid = plan["participants"][0]["participant_id"]
    make_cups(client, formulas, each=2)
    for pos in (1, 2):
        client.post(
            f"/host/rounds/{rid}/allocations",
            json={"participant_id": pid},
            headers=HOST,
        )
        d = client.post(
            f"/host/rounds/{rid}/deliveries",
            json={"participant_id": pid, "position": pos, "confirm": True},
            headers=HOST,
        )
        assert d.status_code == 200, d.text
        s = client.post(
            f"/participant/rounds/{rid}/scores",
            json={"position": pos, "value": 5 + pos},
            headers=participant_headers(1),
        )
        assert s.status_code == 200 and s.json()["is_blind"] is True, s.text

    rv = client.post(
        f"/host/rounds/{rid}/reveals",
        json={"participant_id": pid, "position": 2},
        headers=HOST,
    )
    assert rv.status_code == 200
    assert rv.json()["already_unblinded"] is False

    # Existing score on position 2 stays blind (it was made before reveal).
    me = client.get(f"/participant/rounds/{rid}/me", headers=participant_headers(1)).json()
    assert me["unblinded"] is True
    assert me["positions"][1]["score_is_blind"] is True

    # Amending an existing position after reveal is now non-blind.
    s = client.post(
        f"/participant/rounds/{rid}/scores",
        json={"position": 1, "value": 9},
        headers=participant_headers(1),
    )
    assert s.status_code == 200, s.text
    assert s.json()["is_blind"] is False

    # Re-delivering a cup (after return) cannot restore blindness.
    client.post(
        f"/host/rounds/{rid}/returns",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    client.post(
        f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST
    )
    # position 1 already delivered; delivery of later positions still possible.
    s = client.post(
        f"/participant/rounds/{rid}/scores",
        json={"position": 1, "value": 7},
        headers=participant_headers(1),
    )
    assert s.status_code in (200, 409)
    if s.status_code == 200:
        assert s.json()["is_blind"] is False


def test_summary_hidden_until_authorised_and_splits_blind(client):
    formulas = make_formulas(client, ["Smokewood", "Saltmoss"])
    labels = ["P01", "P02"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {label: formulas for label in labels}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
    make_cups(client, formulas, each=2)
    pids = [p["participant_id"] for p in plan["participants"]]
    for pid in pids:
        client.post(
            f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST
        )
    # Deliver position 1 to both and score.
    for pid in pids:
        d = client.post(
            f"/host/rounds/{rid}/deliveries",
            json={"participant_id": pid, "position": 1, "confirm": True},
            headers=HOST,
        )
        assert d.status_code == 200, d.text
        s = client.post(
            f"/participant/rounds/{rid}/scores",
            json={"position": 1, "value": 6},
            headers={
                "Authorization": f"Bearer participant-demo-{pids.index(pid)+1:02d}"
            },
        )
        assert s.status_code == 200, s.text

    assert client.get(f"/custodian/rounds/{rid}/summary", headers=CUSTODIAN).status_code == 404
    assert client.post(f"/custodian/rounds/{rid}/end", headers=CUSTODIAN).status_code == 200
    assert client.get(f"/custodian/rounds/{rid}/summary", headers=CUSTODIAN).status_code == 404
    auth = client.post(f"/custodian/rounds/{rid}/summary/authorize", headers=CUSTODIAN)
    assert auth.status_code == 200, auth.text
    summary = auth.json()
    assert summary["scores_blind"]
    assert summary["missing"]  # position 2 was never scored
    for row in summary["scores_blind"]:
        assert row["formula_name"] in ("Smokewood", "Saltmoss")
    blind = client.get(f"/host/rounds/{rid}/summary", headers=HOST)
    assert blind.status_code == 200
    for name in ("Smokewood", "Saltmoss"):
        assert name not in blind.text
    assert "formula" not in blind.text.lower()


# ---------------------------------------------------------------------------
# Planning rules, replan and infeasibility
# ---------------------------------------------------------------------------


def test_plan_satisfies_balance_and_adjacency_per_participant(client):
    formulas = make_formulas(client, FORMULA_NAMES)
    labels = ["P01", "P02", "P03", "P04", "P05", "P06"]
    rid = make_round(client, labels)["round_id"]
    # Different sets per participant.
    sets = {
        "P01": formulas[0:4],
        "P02": formulas[0:4],
        "P03": formulas[1:5],
        "P04": formulas[1:5],
        "P05": formulas[2:6],
        "P06": formulas[2:6],
    }
    assert client.put(f"/custodian/rounds/{rid}/sets", json={"sets": sets}, headers=CUSTODIAN).status_code == 200
    # P01 and P02 forbid adjacency between the first two of their set.
    forbid = {
        "global_pairs": [],
        "by_participant": {
            "P01": [[formulas[0], formulas[1]]],
            "P05": [[formulas[2], formulas[3]]],
        },
    }
    assert (
        client.put(f"/custodian/rounds/{rid}/forbidden-pairs", json=forbid, headers=CUSTODIAN).status_code
        == 200
    )
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["valid"] is True
    assert body["validation_issues"] == []
    assert body["balance"]["all_balanced"] is True

    orders = {p["display_name"]: [q["formula_id"] for q in p["positions"]] for p in body["participants"]}
    for label, want in sets.items():
        assert sorted(orders[label]) == sorted(want)
    assert orders["P01"].index(formulas[0]) + 1 != orders["P01"].index(formulas[1])
    assert abs(orders["P01"].index(formulas[0]) - orders["P01"].index(formulas[1])) > 1
    assert abs(orders["P05"].index(formulas[2]) - orders["P05"].index(formulas[3])) > 1


def test_infeasible_round_reports_no_plan(client):
    formulas = make_formulas(client, FORMULA_NAMES[:2])
    labels = ["P01", "P02"]
    rid = make_round(client, labels)["round_id"]
    sets = {label: formulas for label in labels}
    client.put(f"/custodian/rounds/{rid}/sets", json={"sets": sets}, headers=CUSTODIAN)
    # With only two formulas a participant's only two orders are (a,b),(b,a).
    # For the pair balance both participants must split one-each, which is
    # possible; force infeasibility with a prefix instead below.
    r = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert r.status_code == 201

    # A 3-formula cycle constraint that cannot be met: each participant's set
    # is fully ordered, and one participant cannot avoid both forbidden pairs.
    formulas3 = make_formulas(client, ["TriA", "TriB", "TriC"])
    rid2 = make_round(client, ["P03"])["round_id"]
    client.put(
        f"/custodian/rounds/{rid2}/sets",
        json={"sets": {"P03": formulas3}},
        headers=CUSTODIAN,
    )
    forbid = {
        "global_pairs": [],
        "by_participant": {
            "P03": [[formulas3[0], formulas3[1]], [formulas3[1], formulas3[2]], [formulas3[0], formulas3[2]]]
        },
    }
    client.put(f"/custodian/rounds/{rid2}/forbidden-pairs", json=forbid, headers=CUSTODIAN)
    bad = client.post(f"/custodian/rounds/{rid2}/plan", headers=CUSTODIAN)
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "no_feasible_plan"


def test_replan_keeps_delivered_prefix_and_revalidates_whole_round(client):
    formulas = make_formulas(client, FORMULA_NAMES[:4])
    labels = ["P01", "P02", "P03", "P04"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {label: formulas for label in labels}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
    make_cups(client, formulas, each=6)
    entries = {p["display_name"]: p["participant_id"] for p in plan["participants"]}
    original = {
        p["display_name"]: [q["blind_code"] for q in p["positions"]]
        for p in plan["participants"]
    }
    # Deliver positions 1 and 2 to P01 only.
    for pos in (1, 2):
        client.post(f"/host/rounds/{rid}/allocations", json={"participant_id": entries["P01"]}, headers=HOST)
        d = client.post(
            f"/host/rounds/{rid}/deliveries",
            json={"participant_id": entries["P01"], "position": pos, "confirm": True},
            headers=HOST,
        )
        assert d.status_code == 200, d.text
    # Replanning is rejected before the round is running? It is running now.
    re = client.post(f"/custodian/rounds/{rid}/replan", headers=CUSTODIAN)
    assert re.status_code == 200, re.text
    new = re.json()
    assert new["plan_version"] == plan["plan_version"] + 1
    p01 = next(p for p in new["participants"] if p["display_name"] == "P01")
    # The first two blind codes (and thus formulas) are unchanged.
    assert [q["blind_code"] for q in p01["positions"]][:2] == original["P01"][:2]
    assert new["valid"] is True
    # The old, already-delivered scores keep their bindings; nothing moved.
    p01_old = next(p for p in plan["participants"] if p["display_name"] == "P01")
    assert [q["formula_id"] for q in p01["positions"]][:2] == [
        q["formula_id"] for q in p01_old["positions"]
    ][:2]
    # New plan still balanced across the whole round.
    assert new["balance"]["all_balanced"] is True


# ---------------------------------------------------------------------------
# Leakage in participant errors
# ---------------------------------------------------------------------------


def test_participant_error_messages_do_not_name_formulas(client):
    formulas = make_formulas(client, ["Ambergris", "Bitterorange"])
    rid = make_round(client, ["P01"])["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {"P01": formulas}},
        headers=CUSTODIAN,
    )
    client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    # Scoring before delivery should be a 403 that says nothing about content.
    r = client.post(
        f"/participant/rounds/{rid}/scores",
        json={"position": 1, "value": 5},
        headers=participant_headers(1),
    )
    assert r.status_code == 403
    assert "Ambergris" not in r.text and "Bitterorange" not in r.text
    # A bad payload must not echo values back either.
    r2 = client.post(
        f"/participant/rounds/{rid}/scores",
        json={"position": 1, "value": "Ambergris"},
        headers=participant_headers(1),
    )
    assert r2.status_code == 422
    assert "Ambergris" not in r2.text


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_state_survives_restart(tmp_path):
    db_path = str(tmp_path / "restart.sqlite3")
    app = create_app(db_path)
    with TestClient(app) as c:
        rid, formulas, labels, cups = setup_round_simple(c)
        plan = c.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
        pid = plan["participants"][0]["participant_id"]
        c.post(f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST)
        d = c.post(
            f"/host/rounds/{rid}/deliveries",
            json={"participant_id": pid, "position": 1, "confirm": True},
            headers=HOST,
        )
        assert d.status_code == 200, d.text
        s = c.post(
            f"/participant/rounds/{rid}/scores",
            json={"position": 1, "value": 4.5},
            headers=participant_headers(1),
        )
        assert s.status_code == 200, s.text

    # Fresh app object and fresh process-like connection.
    app2 = create_app(db_path)
    with TestClient(app2) as c2:
        host = c2.get(f"/host/rounds/{rid}", headers=HOST)
        assert host.status_code == 200
        body = host.json()
        assert body["plan_version"] == plan["plan_version"]
        me = c2.get(f"/participant/rounds/{rid}/me", headers=participant_headers(1)).json()
        assert me["positions"][0]["score"] == 4.5
        assert me["positions"][0]["delivered"] is True




def test_replan_releases_cups_that_no_longer_match_plan_positions(client):
    """A re-plan may change an undelivered position's formula.  Cups already
    allocated to the old content must be released, not handed out; delivered
    cups keep their content."""

    formulas = make_formulas(client, FORMULA_NAMES[:4])
    labels = ["P01", "P02", "P03", "P04"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {label: formulas for label in labels}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
    entries = {p["display_name"]: p["participant_id"] for p in plan["participants"]}
    before = {
        p["display_name"]: [q["formula_id"] for q in p["positions"]]
        for p in plan["participants"]
    }
    make_cups(client, formulas, each=8)
    # Deliver position 1 to P01 and allocate (without delivering) positions 2-4
    # for P01 as well, so the replan has to reconcile live allocations.
    client.post(f"/host/rounds/{rid}/allocations", json={"participant_id": entries["P01"]}, headers=HOST)
    d = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": entries["P01"], "position": 1, "confirm": True},
        headers=HOST,
    )
    assert d.status_code == 200, d.text
    client.post(f"/host/rounds/{rid}/allocations", json={"participant_id": entries["P01"]}, headers=HOST)
    p01_before = client.get(
        f"/host/rounds/{rid}/participants/{entries['P01']}", headers=HOST
    ).json()
    ready_before = [p for p in p01_before["positions"] if p.get("cup_serial")]

    re = client.post(f"/custodian/rounds/{rid}/replan", headers=CUSTODIAN)
    assert re.status_code == 200, re.text
    after = re.json()
    p01_after = next(p for p in after["participants"] if p["display_name"] == "P01")
    # Delivered position keeps its formula.
    assert p01_after["positions"][0]["formula_id"] == before["P01"][0]
    # Any still-allocated cup now matches its position's planned formula.
    cup_rows = client.get("/custodian/cups", headers=CUSTODIAN).json()["cups"]
    by_serial = {c["cup_serial"]: c for c in cup_rows}
    p01_host = client.get(
        f"/host/rounds/{rid}/participants/{entries['P01']}", headers=HOST
    ).json()
    for pos in p01_host["positions"]:
        serial = pos.get("cup_serial")
        if serial and pos["position"] > 1:
            cup = by_serial[serial]
            planned = next(
                q for q in p01_after["positions"] if q["position"] == pos["position"]
            )
            assert cup["formula_id"] == planned["formula_id"]



def test_duplicate_scan_and_return_never_move_an_existing_score(client):
    formulas = make_formulas(client, ["Scanone", "Scantwo"])
    labels = ["P01"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {"P01": formulas}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
    pid = plan["participants"][0]["participant_id"]
    planned = [q["formula_id"] for q in plan["participants"][0]["positions"]]
    make_cups(client, formulas, each=3)
    client.post(f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST)
    first = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 1, "confirm": True},
        headers=HOST,
    ).json()
    serial = first["serving"]["cup_serial"]
    client.post(
        f"/participant/rounds/{rid}/scores",
        json={"position": 1, "value": 9},
        headers=participant_headers(1),
    )
    # A duplicate scan of the same cup for the same position must not deliver
    # it again or create a new serving.
    dup = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 1, "cup_serial": serial, "confirm": True},
        headers=HOST,
    )
    assert dup.status_code == 409
    # Return, then try to deliver as a later position with the same scan.
    client.post(
        f"/host/rounds/{rid}/returns",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    client.post(f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST)
    wrong = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 2, "cup_serial": serial, "confirm": True},
        headers=HOST,
    )
    assert wrong.status_code == 409
    assert wrong.json()["error"]["code"] in ("cup_mismatch", "already_delivered")
    # The stored score still belongs to the planned formula for position 1.
    client.post(f"/custodian/rounds/{rid}/end", headers=CUSTODIAN)
    summary = client.post(
        f"/custodian/rounds/{rid}/summary/authorize", headers=CUSTODIAN
    ).json()
    scored = [r for r in summary["scores_blind"] + summary["scores_unblinded"] if r["position"] == 1]
    assert len(scored) == 1
    assert scored[0]["formula_id"] == planned[0]
    assert scored[0]["cup_serial"] == serial


def test_waiting_position_recovers_after_custodian_restocks_same_formula(client):
    formulas = make_formulas(client, ["RestockA", "RestockB"])
    labels = ["P01"]
    rid = make_round(client, labels)["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {"P01": formulas}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).json()
    pid = plan["participants"][0]["participant_id"]
    planned = [q["formula_id"] for q in plan["participants"][0]["positions"]]
    # Only one cup per formula; allocation takes one for each position.
    make_cups(client, formulas, each=1)
    client.post(f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST)
    # Break position 1's cup: no spare of that formula -> waiting.
    rep = client.post(
        f"/host/rounds/{rid}/replacements",
        json={"participant_id": pid, "position": 1},
        headers=HOST,
    )
    assert rep.status_code == 200 and rep.json()["outcome"] == "waiting", rep.text
    view = client.get(f"/host/rounds/{rid}/participants/{pid}", headers=HOST).json()
    assert view["positions"][0]["awaiting_replacement_cup"] is True
    # Custodian seals another cup of the same formula and re-allocates.
    client.post("/custodian/cups", json={"formula_id": planned[0]}, headers=CUSTODIAN)
    alloc = client.post(
        f"/host/rounds/{rid}/allocations", json={"participant_id": pid}, headers=HOST
    )
    assert alloc.status_code == 200, alloc.text
    view = client.get(f"/host/rounds/{rid}/participants/{pid}", headers=HOST).json()
    assert view["positions"][0]["awaiting_replacement_cup"] is False
    assert view["positions"][0].get("cup_serial")
    d = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 1, "confirm": True},
        headers=HOST,
    )
    assert d.status_code == 200, d.text


def test_editing_specification_invalidates_plan(client):
    formulas = make_formulas(client, ["EditA", "EditB", "EditC"])
    rid = make_round(client, ["P01"])["round_id"]
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {"P01": formulas}},
        headers=CUSTODIAN,
    )
    plan = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert plan.status_code == 201
    pid = plan.json()["participants"][0]["participant_id"]
    # Changing the sets before delivery must drop the active plan.
    client.put(
        f"/custodian/rounds/{rid}/sets",
        json={"sets": {"P01": formulas[:2]}},
        headers=CUSTODIAN,
    )
    assert client.get(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN).status_code == 404
    # Host cannot deliver against the removed plan.
    d = client.post(
        f"/host/rounds/{rid}/deliveries",
        json={"participant_id": pid, "position": 1, "confirm": True},
        headers=HOST,
    )
    assert d.status_code >= 400
    # Re-planning works with the new sets.
    again = client.post(f"/custodian/rounds/{rid}/plan", headers=CUSTODIAN)
    assert again.status_code == 201, again.text
