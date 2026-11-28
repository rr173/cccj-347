#!/usr/bin/env python3
"""Two-service collaboration demo: studio + two partner organisations.

Starts three local services (studio on 8610, partner A on 8611, partner B on
8612, all env-overridable), drives a full tasting round, then walks the
collaboration delivery flow, including the failure scenario:

    partner applied the consent but the confirmation never reached the
    studio -> the studio accepts a withdrawal -> both ends restart ->
    recovery makes the partner reflect the last accepted intent.

Run from the repository root:

    python examples/demo_collaboration.py

Nothing but the Python standard library and the project itself is needed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable

STUDIO_PORT = int(os.environ.get("DEMO_STUDIO_PORT", "8610"))
PARTNER_A_PORT = int(os.environ.get("DEMO_PARTNER_A_PORT", "8611"))
PARTNER_B_PORT = int(os.environ.get("DEMO_PARTNER_B_PORT", "8612"))
STUDIO = f"http://127.0.0.1:{STUDIO_PORT}"
PARTNER_A = f"http://127.0.0.1:{PARTNER_A_PORT}"
PARTNER_B = f"http://127.0.0.1:{PARTNER_B_PORT}"

CUSTODIAN = "custodian-demo-token"
HOST = "host-demo-token"
P01 = "participant-demo-01"
P02 = "participant-demo-02"
INGEST = "partner-ingest-demo-token"
READER = "partner-reader-demo-token"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def call(base: str, method: str, path: str, token: str | None, body=None, timeout=30):
    request = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
    )
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def must(status: int, body: dict, *ok: int, what: str = "") -> dict:
    assert status in ok, f"{what}: expected {ok}, got {status}: {body}"
    return body


def wait_health(base: str, name: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, _ = call(base, "GET", "/health", None, timeout=2)
            if status == 200:
                return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.2)
    raise RuntimeError(f"{name} did not become healthy at {base}")


def banner(text: str) -> None:
    print(f"\n=== {text}")


class Service:
    """A managed local service process with its own database file."""

    def __init__(self, name: str, module: str, port: int, workdir: str, env_extra: dict):
        self.name = name
        self.module = module
        self.port = port
        self.workdir = workdir
        self.env_extra = env_extra
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen | None = None
        self.restarts = 0

    def start(self, **env_override) -> None:
        env = dict(os.environ)
        env.update(self.env_extra)
        env.update({k: str(v) for k, v in env_override.items()})
        self.restarts += 1
        log_path = os.path.join(self.workdir, f"{self.name}-{self.restarts}.log")
        log = open(log_path, "ab")
        self.proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", self.module, "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        wait_health(self.base_url, self.name)

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# The demo
# ---------------------------------------------------------------------------


def main() -> None:
    workdir = tempfile.mkdtemp(prefix="collab-demo-")
    print(f"workdir: {workdir} (service logs and databases live here)")
    studio = Service(
        "studio",
        "app.main:app",
        STUDIO_PORT,
        workdir,
        {
            "TASTING_DB": os.path.join(workdir, "studio.sqlite3"),
            # Deterministic demo: the custodian flush endpoint drives delivery;
            # a short HTTP timeout bounds the lost-confirmation window.
            "DELIVERY_WORKER_ENABLED": "0",
            "DELIVERY_HTTP_TIMEOUT_SECONDS": "1",
        },
    )
    partner_a = Service(
        "partner-a",
        "partner_app.main:app",
        PARTNER_A_PORT,
        workdir,
        {"PARTNER_DB": os.path.join(workdir, "partner-a.sqlite3")},
    )
    partner_b = Service(
        "partner-b",
        "partner_app.main:app",
        PARTNER_B_PORT,
        workdir,
        {"PARTNER_DB": os.path.join(workdir, "partner-b.sqlite3")},
    )
    services = [studio, partner_a, partner_b]
    try:
        for service in services:
            service.start()
        run_flow(studio, partner_a)
    finally:
        for service in services:
            service.stop()
    print("\n== demo complete: all assertions passed")


def run_flow(studio: Service, partner_a: Service) -> None:  # noqa: C901 - a linear story
    # ------------------------------------------------------------------
    banner("1. a full double-blind round runs and ends; summary authorised")
    formula_ids = []
    for name in ("Bergamot", "Oud"):
        _, body = call(STUDIO, "POST", "/custodian/formulas", CUSTODIAN, {"name": name})
        formula_ids.append(body["formula_id"])
    for fid in formula_ids:
        for _ in range(3):
            call(STUDIO, "POST", "/custodian/cups", CUSTODIAN, {"formula_id": fid})
    _, rnd = call(
        STUDIO, "POST", "/custodian/rounds", CUSTODIAN,
        {"name": "Autumn round", "participant_labels": ["P01", "P02"]},
    )
    rid = rnd["round_id"]
    call(STUDIO, "PUT", f"/custodian/rounds/{rid}/sets", CUSTODIAN,
         {"sets": {"P01": formula_ids, "P02": formula_ids}})
    status, plan = call(STUDIO, "POST", f"/custodian/rounds/{rid}/plan", CUSTODIAN)
    must(status, plan, 201, what="plan")
    pids = {p["display_name"]: p["participant_id"] for p in plan["participants"]}
    for label, token, scores in (("P01", P01, (8.0, 6.5)), ("P02", P02, (7.0, 9.0))):
        for position, value in ((1, scores[0]), (2, scores[1])):
            call(STUDIO, "POST", f"/host/rounds/{rid}/allocations", HOST,
                 {"participant_id": pids[label]})
            call(STUDIO, "POST", f"/host/rounds/{rid}/deliveries", HOST,
                 {"participant_id": pids[label], "position": position, "confirm": True})
            call(STUDIO, "POST", f"/participant/rounds/{rid}/scores", token,
                 {"position": position, "value": value, "note": f"private note {label} {position}"})
    call(STUDIO, "POST", f"/custodian/rounds/{rid}/end", CUSTODIAN)
    status, summary = call(STUDIO, "POST", f"/custodian/rounds/{rid}/summary/authorize", CUSTODIAN)
    must(status, summary, 200, what="authorize summary")
    print(f"round {rid[:8]}… ended, summary authorised; blind scores:",
          [(s["formula_name"], s["value"]) for s in summary["scores_blind"]])

    # ------------------------------------------------------------------
    banner("2. custodian registers the round to partner A (registration is not consent)")
    _, partner = call(STUDIO, "POST", "/custodian/partners", CUSTODIAN,
                      {"name": "Institute A", "base_url": PARTNER_A, "delivery_token": INGEST})
    partner_a_id = partner["partner_id"]
    _, partner_b = call(STUDIO, "POST", "/custodian/partners", CUSTODIAN,
                        {"name": "Institute B", "base_url": PARTNER_B, "delivery_token": INGEST})
    partner_b_id = partner_b["partner_id"]
    status, collab = call(STUDIO, "POST", "/custodian/collaborations", CUSTODIAN,
                          {"round_id": rid, "partner_id": partner_a_id, "label": "Aroma study 2026"})
    must(status, collab, 201, what="register collaboration")
    cid = collab["collaboration_id"]
    status, listed = call(PARTNER_A, "GET", "/collaborations", READER)
    assert [c["collaboration_id"] for c in listed["collaborations"]] == [cid]
    assert listed["collaborations"][0]["results_available"] == 0
    print("partner A sees the collaboration with zero results: authorising the")
    print("round summary did NOT share anyone's scores")
    status, listed_b = call(PARTNER_B, "GET", "/collaborations", READER)
    assert listed_b["collaborations"] == []
    print("partner B (a separate service) sees nothing of this collaboration")

    # ------------------------------------------------------------------
    banner("3. P01 consents; partner A reads exactly (pseudonym, formula no, score)")
    status, acc = call(STUDIO, "POST", f"/participant/collaborations/{cid}/consent", P01,
                       {"request_id": "p01-c1"})
    must(status, acc, 200, what="P01 consent")
    assert acc["status"] == "effective", acc
    status, detail = call(STUDIO, "GET", f"/custodian/collaborations/{cid}", CUSTODIAN)
    pseudo = {p["display_name"]: p["pseudonym"] for p in detail["participants"]}
    status, result = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P01']}", READER)
    must(status, result, 200, what="partner read P01")
    assert set(result) == {"collaboration_id", "pseudonym", "scores", "shared_seq", "updated_at"}
    assert all(set(item) == {"formula_id", "value"} for item in result["scores"])
    assert result["scores"] == [
        {"formula_id": formula_ids[0], "value": 8.0},
        {"formula_id": formula_ids[1], "value": 6.5},
    ]
    blob = json.dumps(result)
    for forbidden in ("P01", "B-", "C-", "note", "Bergamot", "Oud"):
        assert forbidden not in blob, f"leak: {forbidden}"
    print("delivered:", result["pseudonym"], "->", result["scores"])
    print("no names, notes, blind codes, cup serials or formula names left the studio")

    # Idempotency of the request id.
    status, replay = call(STUDIO, "POST", f"/participant/collaborations/{cid}/consent", P01,
                          {"request_id": "p01-c1"})
    assert replay["replayed"] is True and replay["seq"] == acc["seq"]
    status, conflict = call(STUDIO, "POST", f"/participant/collaborations/{cid}/withdraw", P01,
                            {"request_id": "p01-c1"})
    assert status == 409 and conflict["error"]["code"] == "request_id_reused"
    print("same request id replays the original acceptance; reusing it for the")
    print("other operation is rejected with 409")

    # ------------------------------------------------------------------
    banner("4. FAILURE SCENE: partner applies P02's consent, confirmation is lost")
    partner_a.stop()
    partner_a.start(PARTNER_INBOX_DELAY_SECONDS=3.0)
    status, acc = call(STUDIO, "POST", f"/participant/collaborations/{cid}/consent", P02,
                       {"request_id": "p02-c1"}, timeout=10)
    must(status, acc, 200, what="P02 consent")
    assert acc["status"] == "pending_confirmation", acc
    time.sleep(0.5)  # let the partner's (delayed) commit become visible
    status, result = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P02']}", READER)
    must(status, result, 200, what="partner read P02")
    status, mine = call(STUDIO, "GET", f"/participant/collaborations/{cid}", P02)
    assert mine["my"]["latest_status"] == "pending_confirmation"
    print("partner A already serves P02's result, while the studio shows")
    print("'pending_confirmation' — the timeout was treated as neither success")
    print("nor 'never accepted'")

    banner("5. the studio accepts P02's withdrawal while the consent is unconfirmed")
    status, acc = call(STUDIO, "POST", f"/participant/collaborations/{cid}/withdraw", P02,
                       {"request_id": "p02-w1"}, timeout=10)
    must(status, acc, 200, what="P02 withdraw")
    assert acc["status"] == "pending_confirmation"
    status, mine = call(STUDIO, "GET", f"/participant/collaborations/{cid}", P02)
    ops = {o["seq"]: o["delivery"] for o in mine["my"]["operations"]}
    assert ops == {1: "superseded", 2: "pending"}, ops
    print("withdrawal accepted and queued; the earlier unconfirmed consent now")
    print("shows as superseded by the newer intent")

    # ------------------------------------------------------------------
    banner("6. BOTH ENDS RESTART; partner keeps serving while the studio is down")
    partner_a.stop()
    studio.stop()
    partner_a.start()  # fast inbox again
    status, result = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P01']}", READER)
    must(status, result, 200, what="P01 still readable")
    status, result = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P02']}", READER)
    must(status, result, 200, what="P02 still readable (withdrawal not yet delivered)")
    print("studio is down; partner A still serves the delivered, unwithdrawn results")

    studio.start()
    status, mine = call(STUDIO, "GET", f"/participant/collaborations/{cid}", P02)
    assert mine["my"]["latest_status"] == "pending_confirmation"
    print("studio restarted; the pending withdrawal survived the restart")

    banner("7. recovery: the partner converges to the last accepted intent")
    status, flushed = call(STUDIO, "POST", "/custodian/deliveries/flush", CUSTODIAN)
    must(status, flushed, 200, what="flush")
    assert flushed["delivered"] == 2, flushed  # share replay + erase
    status, mine = call(STUDIO, "GET", f"/participant/collaborations/{cid}", P02)
    assert mine["my"]["latest_intent"] == "withdraw"
    assert mine["my"]["latest_status"] == "effective"
    assert mine["my"]["partner_state"] == "erased"
    status, _ = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P02']}", READER)
    assert status == 404
    status, result = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P01']}", READER)
    must(status, result, 200, what="P01 untouched")
    print("P02's withdrawal is now effective on partner A (result deleted);")
    print("P01's result is untouched")

    # ------------------------------------------------------------------
    banner("8. late duplicates cannot rewrite history")
    status, late = call(PARTNER_A, "POST", "/inbox/deliveries", INGEST,
                        {"collaboration_id": cid, "pseudonym": pseudo["P02"], "seq": 1,
                         "request_id": "p02-c1-late-copy", "op": "share",
                         "scores": [{"formula_id": formula_ids[0], "value": 7.0}]})
    assert late["outcome"] == "stale", late
    status, _ = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P02']}", READER)
    assert status == 404
    print("a late old consent does not reopen the effective withdrawal")
    status, acc = call(STUDIO, "POST", f"/participant/collaborations/{cid}/consent", P02,
                       {"request_id": "p02-c2"})
    must(status, acc, 200, what="P02 re-consent")
    assert acc["status"] == "effective"
    status, late = call(PARTNER_A, "POST", "/inbox/deliveries", INGEST,
                        {"collaboration_id": cid, "pseudonym": pseudo["P02"], "seq": 2,
                         "request_id": "p02-w1-late-copy", "op": "erase"})
    assert late["outcome"] == "stale", late
    status, result = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P02']}", READER)
    must(status, result, 200, what="re-consent survives late withdrawal")
    print("re-consent works; a late old withdrawal cannot erase it")

    # ------------------------------------------------------------------
    banner("9. a second collaboration is fully independent")
    status, collab_b = call(STUDIO, "POST", "/custodian/collaborations", CUSTODIAN,
                            {"round_id": rid, "partner_id": partner_b_id, "label": "Aroma study B"})
    must(status, collab_b, 201, what="register collaboration B")
    cid_b = collab_b["collaboration_id"]
    status, acc = call(STUDIO, "POST", f"/participant/collaborations/{cid_b}/consent", P01,
                       {"request_id": "p01-c1"})
    must(status, acc, 200, what="P01 consent to B")
    status, detail_b = call(STUDIO, "GET", f"/custodian/collaborations/{cid_b}", CUSTODIAN)
    pseudo_b = {p["display_name"]: p["pseudonym"] for p in detail_b["participants"]}
    assert pseudo_b["P01"] != pseudo["P01"]
    print(f"P01 is {pseudo['P01']} for institute A but {pseudo_b['P01']} for")
    print("institute B: pseudonyms cannot be correlated across collaborations")
    # Withdrawing from A leaves B untouched.
    status, acc = call(STUDIO, "POST", f"/participant/collaborations/{cid}/withdraw", P01,
                       {"request_id": "p01-w1"})
    must(status, acc, 200, what="P01 withdraw from A")
    assert acc["status"] == "effective"
    status, _ = call(PARTNER_A, "GET", f"/collaborations/{cid}/results/{pseudo['P01']}", READER)
    assert status == 404
    status, result = call(PARTNER_B, "GET", f"/collaborations/{cid_b}/results/{pseudo_b['P01']}", READER)
    must(status, result, 200, what="B keeps its copy")
    print("withdrawing from institute A removed only A's copy; B's is intact")

    # ------------------------------------------------------------------
    banner("10. authorisation boundaries")
    status, _ = call(STUDIO, "POST", f"/participant/collaborations/{cid}/consent", CUSTODIAN,
                     {"request_id": "x"})
    assert status == 403
    print("the custodian cannot consent on a participant's behalf (403)")
    status, _ = call(STUDIO, "GET", f"/custodian/collaborations/{cid}", P01)
    assert status == 403
    status, _ = call(STUDIO, "GET", f"/custodian/rounds/{rid}/summary", P01)
    assert status == 403
    status, _ = call(STUDIO, "GET", "/custodian/partners", READER)
    assert status == 401
    print("participants cannot reach custodian views; partner credentials mean")
    print("nothing to the studio — the raw summary stays studio-internal")
    status, _ = call(PARTNER_A, "POST", "/inbox/deliveries", READER, {"x": 1})
    assert status in (403, 422)
    status, _ = call(PARTNER_A, "GET", "/collaborations", INGEST)
    assert status == 403
    print("on the partner, the reader credential cannot ingest and the ingest")
    print("credential cannot read")

    # ------------------------------------------------------------------
    banner("11. the trial record is untouched by everything above")
    status, after = call(STUDIO, "GET", f"/custodian/rounds/{rid}/summary", CUSTODIAN)
    must(status, after, 200, what="summary after")
    assert after["scores_blind"] == summary["scores_blind"]
    assert after["scores_unblinded"] == summary["scores_unblinded"]
    print("the custodian summary is byte-identical to step 1")


if __name__ == "__main__":
    main()
