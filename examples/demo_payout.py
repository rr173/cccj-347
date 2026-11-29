#!/usr/bin/env python3
"""Self-driving honorarium settlement demo.

Starts one studio service with an isolated database, runs two tasting rounds
to completion, then walks the whole offline bank-list lifecycle with
fictitious accounts and receipts:

    register payees -> register agreed honoraria for the ended rounds
    (returned cups still count, cup-only roster members do not)
    -> register fundings with allowed-round scopes
    -> generate one payment batch (max-flow allocation; one payable split
       across two fundings; the broad funding is reserved for the round only
       it can cover)
    -> download the frozen bank file
    -> import a receipt file in which ONE instruction succeeds and ONE fails
    -> the failed payable is released, the payee's account is updated,
       the service restarts, and a new batch repays the released payable
    -> exact receipt resend is a no-op; a contradictory receipt is rejected.

Run from the repository root:

    python examples/demo_payout.py

Only the Python standard library and the project itself are needed.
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

PORT = int(os.environ.get("DEMO_PAYOUT_PORT", "8620"))
BASE = f"http://127.0.0.1:{PORT}"

CUSTODIAN = "custodian-demo-token"
HOST = "host-demo-token"
TOKENS = {f"P{i:02d}": f"participant-demo-{i:02d}" for i in range(1, 7)}


def call(method: str, path: str, token: str | None, body=None, timeout=30):
    request = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode() if body is not None else None,
        method=method,
    )
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            ctype = response.headers.get("Content-Type", "")
            if "application/json" in ctype:
                payload = json.loads(raw) if raw else {}
            else:
                payload = raw.decode()
            return response.status, payload, dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}"), dict(error.headers)


def must(status, body, *ok, what=""):
    assert status in ok, f"{what}: expected {ok}, got {status}: {body}"
    return body


def banner(text: str) -> None:
    print(f"\n=== {text}")


class Studio:
    def __init__(self, workdir: str):
        self.workdir = workdir
        self.db = os.path.join(workdir, "studio.sqlite3")
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        log = open(os.path.join(self.workdir, "studio.log"), "ab")
        env = dict(os.environ)
        env.update({
            "TASTING_DB": self.db,
            "DELIVERY_WORKER_ENABLED": "0",
        })
        self.proc = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(PORT)],
            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                status, _, _ = call("GET", "/health", None, timeout=2)
                if status == 200:
                    return
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(0.2)
        raise RuntimeError("studio did not become healthy")

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
        self.proc = None


def run_round(name: str, labels: list[str], *, cup_only: set[str],
              return_after: set[str]) -> str:
    """End a round in which everyone scores; members of ``cup_only`` only ever
    have a cup allocated (no hand-over), members of ``return_after`` hand the
    cup back immediately."""

    status, body, _ = call("POST", "/custodian/formulas", CUSTODIAN,
                           {"name": f"Formula for {name}"})
    must(status, body, 201, what="create formula")
    fid = body["formula_id"]
    for _ in range(len(labels) + 2):
        call("POST", "/custodian/cups", CUSTODIAN, {"formula_id": fid})
    status, body, _ = call("POST", "/custodian/rounds", CUSTODIAN,
                           {"name": name, "participant_labels": labels})
    must(status, body, 201, what="create round")
    rid = body["round_id"]
    status, body, _ = call("PUT", f"/custodian/rounds/{rid}/sets", CUSTODIAN,
                           {"sets": {label: [fid] for label in labels}})
    must(status, body, 200, what="sets")
    status, plan, _ = call("POST", f"/custodian/rounds/{rid}/plan", CUSTODIAN)
    must(status, plan, 201, what="plan")
    pids = {p["display_name"]: p["participant_id"] for p in plan["participants"]}
    for label in labels:
        pid = pids[label]
        call("POST", f"/host/rounds/{rid}/allocations", HOST,
             {"participant_id": pid})
        if label in cup_only:
            continue  # prepared but never handed over -> no serving
        call("POST", f"/host/rounds/{rid}/deliveries", HOST,
             {"participant_id": pid, "position": 1, "confirm": True})
        if label in return_after:
            call("POST", f"/host/rounds/{rid}/returns", HOST,
                 {"participant_id": pid, "position": 1})
        call("POST", f"/participant/rounds/{rid}/scores", TOKENS[label],
             {"position": 1, "value": 7.5})
    status, _, _ = call("POST", f"/custodian/rounds/{rid}/end", CUSTODIAN)
    must(status, {}, 200, what="end round")
    return rid


def main() -> None:
    workdir = tempfile.mkdtemp(prefix="payout-demo-")
    print(f"workdir: {workdir}")
    studio = Studio(workdir)
    try:
        studio.start()
        run_flow(studio)
    finally:
        studio.stop()
    print("\n== demo complete: all assertions passed")


def run_flow(studio: Studio) -> None:
    # ------------------------------------------------------------------
    banner("1. two rounds end; one participant only prepared a cup, one returned it")
    r1 = run_round("Spring round", ["P01", "P02", "P03"],
                   cup_only={"P03"}, return_after={"P02"})
    # A participant token binds to one round for its lifetime, so the second
    # round has its own roster.
    r2 = run_round("Summer round", ["P04", "P05"], cup_only=set(), return_after=set())
    print(f"rounds: {r1[:8]}… (P02 returned the cup; P03 never received one)")
    print(f"        {r2[:8]}…")

    # ------------------------------------------------------------------
    banner("2. payees are explicit, numbered identities with updatable accounts")
    payees = {}
    for name, account in (("Tester One", "IBAN-FICT-0001"),
                          ("Tester Two", "IBAN-FICT-0002"),
                          ("Tester Five", "IBAN-FICT-0005")):
        status, body, _ = call("POST", "/custodian/payees", CUSTODIAN,
                               {"display_name": name, "account": account})
        must(status, body, 201, what="create payee")
        payees[name] = body
    print("registered:", [(p["payee_no"], p["display_name"], p["account"])
                          for p in payees.values()])

    # ------------------------------------------------------------------
    banner("3. honoraria are registered once per round, 1000 cents per served participant")
    def served_pids(rid: str) -> dict[str, str]:
        # The round view tells the custodian who is on the roster; registration
        # itself proves who actually received a cup.
        _, view, _ = call("GET", f"/custodian/rounds/{rid}", CUSTODIAN)
        return {p["participant_id"]: p["display_name"] for p in view["participants"]}

    r1_roster = served_pids(r1)
    # First show the guard: attributing the cup-only P03 is rejected.
    status, body, _ = call("POST", f"/custodian/rounds/{r1}/payables", CUSTODIAN, {
        "amount_cents": 1000,
        "attributions": [
            {"participant_id": pid, "payee_id": payees[
                {"P01": "Tester One", "P02": "Tester Two", "P03": "Tester Five"}[name]
            ]["payee_id"]}
            for pid, name in r1_roster.items()
        ],
    })
    assert status == 422 and body["error"]["code"] == "attribution_mismatch", body
    print("attributing cup-only P03 is rejected:",
          {k: body["error"][k] for k in ("missing_participant_ids", "extra_participant_ids")})

    # Correct registrations: P01 and P02 in round 1 (P02's returned cup still
    # counts); P04 and P05 in round 2.  P04 is explicitly attributed to Tester
    # One -- the same payee as P01 in round 1 -- showing cross-round merging;
    # identity always comes from the payee id, never inferred from a nickname.
    r1_payees = {"P01": "Tester One", "P02": "Tester Two"}
    attrs = [
        {"participant_id": pid, "payee_id": payees[r1_payees[name]]["payee_id"]}
        for pid, name in r1_roster.items() if name in r1_payees
    ]
    must(*call("POST", f"/custodian/rounds/{r1}/payables", CUSTODIAN,
               {"amount_cents": 1000, "attributions": attrs})[:2], 201, what="register r1")
    r2_roster = served_pids(r2)
    attrs2 = [
        {"participant_id": pid, "payee_id": payees[
            {"P04": "Tester One", "P05": "Tester Five"}[name]]["payee_id"]}
        for pid, name in r2_roster.items()
    ]
    must(*call("POST", f"/custodian/rounds/{r2}/payables", CUSTODIAN,
               {"amount_cents": 1000, "attributions": attrs2})[:2], 201, what="register r2")
    # A second registration for the same round is refused.
    status, body, _ = call("POST", f"/custodian/rounds/{r1}/payables", CUSTODIAN,
                           {"amount_cents": 1000, "attributions": attrs})
    assert status == 409 and body["error"]["code"] == "payables_already_registered"
    print("round 1: 2 payables (returned cup included); round 2: 2 payables;")
    print("re-registering a round is refused with 409")

    # ------------------------------------------------------------------
    banner("4. fundings: fixed amounts and allowed-round scopes")
    def funding(label, amount, rounds):
        status, body, _ = call("POST", "/custodian/fundings", CUSTODIAN, {
            "label": label, "amount_cents": amount, "allowed_round_ids": rounds})
        must(status, body, 201, what=f"funding {label}")
        return body

    # Total capacity exactly matches the 4000-cents demand (1900+1500+600),
    # so a feasible flow saturates every funding and at least one round-1
    # payable is split (the small co-fund is restricted to round 1).
    broad = funding("Broad grant (both rounds)", 1900, [r1, r2])
    narrow = funding("Summer-only grant", 1500, [r2])
    small = funding("Small co-fund for round 1", 600, [r1])
    print("fundings:", [(f["label"], f["amount_cents"], f["available_cents"])
                        for f in (broad, narrow, small)])

    # ------------------------------------------------------------------
    banner("5. generate ONE batch for both rounds (4000 cents, 4 payables)")
    status, batch, _ = call("POST", "/custodian/payment-batches", CUSTODIAN,
                            {"round_ids": [r1, r2], "note": "spring+summer settlement"})
    must(status, batch, 201, what="generate batch")
    bn = batch["batch_no"]
    print(f"batch {bn}: {len(batch['instructions'])} instructions "
          f"(Tester One's two round payables are merged into one transfer)")
    for ins in batch["instructions"]:
        print(f"  {ins['instruction_no']}: {ins['account']}  {ins['amount_cents']} cents, "
              f"{len(ins['payables'])} payable(s)")
        for occ in ins["funding_occupations"]:
            print(f"      funding {occ['funding_no']}: {occ['amount_cents']} cents")

    # The broad funding cannot be wasted: round 1 has no narrow/summer
    # funding, so some broad capacity is reserved for it even though it could
    # also fund round 2.  Check the funding invariants rather than one exact
    # allocation (the integral flow may choose equivalent splits).
    used: dict[str, int] = {}
    for ins in batch["instructions"]:
        for occ in ins["funding_occupations"]:
            used[occ["funding_no"]] = used.get(occ["funding_no"], 0) + occ["amount_cents"]
    assert used[broad["funding_no"]] == broad["amount_cents"]
    assert used[narrow["funding_no"]] == narrow["amount_cents"]
    assert used[small["funding_no"]] == small["amount_cents"]
    assert sum(used.values()) == 4000
    print("allocation by funding:", used)
    print("the broad grant was not spent entirely on the round the narrow grant")
    print("could also cover; the round-1-only co-fund participates, so a payable is split")

    # A payable split across multiple fundings is visible per instruction.
    split = next(
        i for i in batch["instructions"]
        if sum(1 for p in i["payables"]
               for _ in p["funding_allocations"]) > len(i["payables"])
    )
    detail_payable = next(p for p in split["payables"] if len(p["funding_allocations"]) > 1)
    print("split payable", detail_payable["payable_id"][:8], "->",
          [(a["funding_no"], a["amount_cents"]) for a in detail_payable["funding_allocations"]])

    # ------------------------------------------------------------------
    banner("6. the offline bank file contains only instruction id, account, cents")
    status, _, headers = call("GET", f"/custodian/payment-batches/{bn}/bank-file", CUSTODIAN)
    must(status, {}, 200, what="download bank file")
    # Re-fetch as text.
    req = urllib.request.Request(BASE + f"/custodian/payment-batches/{bn}/bank-file")
    req.add_header("Authorization", f"Bearer {CUSTODIAN}")
    with urllib.request.urlopen(req) as response:
        bank_text = response.read().decode()
    print(bank_text, end="")
    for forbidden in ("P01", "P02", "Tester", "participant", "round", "formula"):
        assert forbidden not in bank_text, f"bank file leaks {forbidden}"
    # Re-download is byte-identical.
    with urllib.request.urlopen(req) as response:
        assert response.read().decode() == bank_text
    print("re-download returns the identical frozen file (sha256",
          headers.get("x-content-sha256", headers.get("X-Content-SHA256", ""))[:12], "…)")

    _, funds, _ = call("GET", "/custodian/fundings", CUSTODIAN)
    for f in funds["fundings"]:
        print(f"  {f['label']}: available={f['available_cents']} held={f['held_cents']} "
              f"spent={f['spent_cents']}")
    assert all(f["available_cents"] + f["held_cents"] + f["spent_cents"] == f["amount_cents"]
               for f in funds["fundings"])

    # A timeout must not allow re-payment: regenerating while everything is in
    # transit finds no pending payable.
    status, body, _ = call("POST", "/custodian/payment-batches", CUSTODIAN,
                           {"round_ids": [r1, r2]})
    assert status == 409 and body["error"]["code"] == "no_pending_payables"
    print("a timeout cannot re-pay: held payables stay out of new batches until a receipt")

    # ------------------------------------------------------------------
    banner("7. one receipt file: two instructions succeed, one fails")
    instructions = {i["payee_id"]: i for i in batch["instructions"]}
    one = instructions[payees["Tester One"]["payee_id"]]
    two = instructions[payees["Tester Two"]["payee_id"]]
    five = instructions[payees["Tester Five"]["payee_id"]]
    receipt_payload = {"receipts": [
        {"batch_no": bn, "instruction_no": one["instruction_no"],
         "amount_cents": one["amount_cents"], "result": "success",
         "bank_serial": "BANK-FICT-SN-1001"},
        {"batch_no": bn, "instruction_no": two["instruction_no"],
         "amount_cents": two["amount_cents"], "result": "failure"},
        {"batch_no": bn, "instruction_no": five["instruction_no"],
         "amount_cents": five["amount_cents"], "result": "success",
         "bank_serial": "BANK-FICT-SN-1002"},
    ]}
    status, body, _ = call("POST", "/custodian/receipt-imports", CUSTODIAN, receipt_payload)
    must(status, body, 201, what="receipt import")
    print("import accepted:", body["import_no"], f"({body['receipt_count']} receipts)")

    # Exact resend is a side-effect-free replay.
    status, replay, _ = call("POST", "/custodian/receipt-imports", CUSTODIAN, receipt_payload)
    must(status, replay, 201, what="resend")
    assert replay["replayed"] is True and replay["import_no"] == body["import_no"]
    print("resending the identical file replays the same import, no new side effects")

    _, progress, _ = call("GET", "/custodian/payables", CUSTODIAN)
    print("progress:", {k: progress[k] for k in ("pending", "in_transit", "settled")})
    assert progress["settled"]["count"] == 3
    assert progress["in_transit"]["count"] == 0
    assert progress["pending"]["count"] == 1  # Tester Two's round-1 payable released

    # The failed old instruction can never settle the new payment.
    status, body, _ = call("POST", "/custodian/receipt-imports", CUSTODIAN, {"receipts": [
        {"batch_no": bn, "instruction_no": two["instruction_no"],
         "amount_cents": two["amount_cents"], "result": "success",
         "bank_serial": "BANK-FICT-SN-1002"}]})
    assert status == 409 and body["error"]["code"] == "receipt_contradiction"
    print("a late 'success' for the already-failed instruction is rejected (409)")

    # A bad whole file changes nothing.
    status, body, _ = call("POST", "/custodian/receipt-imports", CUSTODIAN, {"receipts": [
        {"batch_no": bn, "instruction_no": "BATCH-999999-IN-001",
         "amount_cents": 1, "result": "failure"}]})
    assert status == 404 and body["error"]["code"] == "unknown_instruction"
    print("an unknown instruction rejects the whole file; existing state is untouched")

    # ------------------------------------------------------------------
    banner("8. Tester Two updates their account; the service restarts; repay")
    status, updated, _ = call(
        "PUT", f"/custodian/payees/{payees['Tester Two']['payee_id']}/account",
        CUSTODIAN, {"account": "IBAN-FICT-NEW-0002"})
    must(status, updated, 200, what="account update")
    print("Tester Two account:", payees["Tester Two"]["account"], "->", updated["account"])

    studio.stop()
    studio.start()
    print("studio restarted; all held/settled state was read back from SQLite")

    status, batch2, _ = call("POST", "/custodian/payment-batches", CUSTODIAN,
                             {"round_ids": [r1], "note": "repay after failure"})
    must(status, batch2, 201, what="repay batch")
    assert len(batch2["instructions"]) == 1
    repay_ins = batch2["instructions"][0]
    assert repay_ins["account"] == "IBAN-FICT-NEW-0002"
    assert repay_ins["amount_cents"] == 1000
    print(f"repay batch {batch2['batch_no']} instruction {repay_ins['instruction_no']} "
          f"uses the CURRENT account {repay_ins['account']}")
    # The old failed instruction keeps its frozen old account.
    _, old_detail, _ = call("GET", f"/custodian/payment-batches/{bn}", CUSTODIAN)
    old_two = next(i for i in old_detail["instructions"]
                   if i["instruction_no"] == two["instruction_no"])
    assert old_two["account"] == "IBAN-FICT-0002" and old_two["status"] == "failed"
    print("the failed instruction in the original batch stays frozen on the old account")

    status, body, _ = call("POST", "/custodian/receipt-imports", CUSTODIAN, {"receipts": [
        {"batch_no": batch2["batch_no"], "instruction_no": repay_ins["instruction_no"],
         "amount_cents": 1000, "result": "success",
         "bank_serial": "BANK-FICT-SN-2001"}]})
    must(status, body, 201, what="repay receipt")

    # ------------------------------------------------------------------
    banner("9. final reconciliation")
    _, progress, _ = call("GET", "/custodian/payables", CUSTODIAN)
    print("payable progress:", {k: progress[k] for k in ("pending", "in_transit", "settled")})
    assert progress["pending"]["count"] == 0
    assert progress["in_transit"]["count"] == 0
    assert progress["settled"]["count"] == 4
    _, funds, _ = call("GET", "/custodian/fundings", CUSTODIAN)
    for f in funds["fundings"]:
        print(f"  {f['label']}: available={f['available_cents']} held={f['held_cents']} "
              f"spent={f['spent_cents']} (of {f['amount_cents']})")
        assert f["held_cents"] == 0
        assert f["available_cents"] + f["spent_cents"] == f["amount_cents"]
    _, batches, _ = call("GET", "/custodian/payment-batches", CUSTODIAN)
    print("batches:", [(b["batch_no"], b["status"], b["amount_cents"])
                       for b in batches["payment_batches"]])
    assert len(batches["payment_batches"]) == 2


if __name__ == "__main__":
    main()
