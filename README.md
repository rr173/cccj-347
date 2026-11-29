# Double-blind scent tasting backend

A small FastAPI + SQLite service for running double-blind smell/taste rounds.
The custodian (配方保管员) registers formulas and physical sealed cups; the host
(主持人) and participants only ever see **blind codes**. The cup↔formula
mapping is visible to the custodian alone.

After a round has ended and its summary has been authorised, the custodian
can register the round to an **external research partner** (合作方). Each
participant then decides individually whether to share their final blind
scores for that round; delivery runs over HTTP between two independent
services (see *Collaborations* below).

## Collaborations with external research partners

The studio and each partner run **separate services with separate
databases**, communicating over HTTP. The studio pushes; the partner persists
and serves its own readers. When the studio is down, everything the partner
already received (and has not been asked to erase) stays readable.

### The flow

1. The custodian ends a round and authorises its summary (existing flow).
2. The custodian registers the round to a partner:
   `POST /custodian/partners` once per organisation, then
   `POST /custodian/collaborations {round_id, partner_id, label}`.
   Registration requires `status=ended` **and** an authorised summary, and it
   shares **nothing** by itself — the round-level summary authorisation is
   never treated as anybody's consent.
3. Each participant consents, withdraws, or re-consents after withdrawing:
   * `POST /participant/collaborations/{id}/consent  {"request_id": "..."}`
   * `POST /participant/collaborations/{id}/withdraw {"request_id": "..."}`
   * `GET  /participant/collaborations[{/id}]` — own intents and whether each
     one is already effective on the partner (`latest_status` is
     `pending_confirmation` or `effective`; `partner_state` is the newest
     *confirmed* state). Earlier unconfirmed operations show as `superseded`.
4. The custodian watches status (but can never consent for anyone):
   `GET /custodian/collaborations[{/id}]`, and can force a delivery pass with
   `POST /custodian/deliveries/flush`.

### What is shared on consent

Only the participant's **final blind scores** of that round, as
`(pseudonym, formula number, value)` triples. The pseudonym is random per
collaboration: stable inside it, not linkable across collaborations. Names,
notes, blind codes, cup serials, formula names and non-blind scores never
leave the studio. A withdrawal deletes the readable result **and** all stored
score content on the partner; score-free delivery facts may remain. It never
touches the trial record, other collaborations, or other participants.

### Delivery and failure semantics

* Every intent carries a caller-provided `request_id`. Within one
  collaboration and one participant, retrying the same id with the same
  operation replays the original acceptance; reusing the id for the other
  operation is rejected with `409 request_id_reused`. The partner's inbox
  enforces the same rule per (collaboration, pseudonym, request_id).
* Acceptances are persisted **before** any network attempt (an outbox), so an
  offline partner never loses one. The latest unconfirmed intent shows as
  `pending_confirmation` — a timeout is neither success nor "never accepted".
* Messages are delivered per collaboration in acceptance order, and the
  partner additionally keeps a per-pseudonym sequence high-water mark: a late
  old consent cannot reopen an effective withdrawal, and a late old
  withdrawal cannot erase an effective newer consent. After communication is
  restored, delivery resumes (background worker, startup pass, or the flush
  endpoint) until the partner reflects the last accepted intent.
* The partner stores one person's result as a single row holding one JSON
  document, replaced or deleted in one transaction: a reader always sees a
  complete result or no result, never half of one.

### Studio endpoints (new)

| endpoint | role | purpose |
| --- | --- | --- |
| `POST /custodian/partners` `{name, base_url, delivery_token}` | custodian | register a partner organisation |
| `GET /custodian/partners` | custodian | list partners (tokens never echoed) |
| `POST /custodian/collaborations` `{round_id, partner_id, label}` | custodian | register an ended, summary-authorised round |
| `GET /custodian/collaborations[{/id}]` | custodian | collaboration and delivery status |
| `POST /custodian/deliveries/flush` | custodian | run one delivery pass now |
| `GET /participant/collaborations[{/id}]` | participant | own consent/delivery status |
| `POST /participant/collaborations/{id}/consent` `{request_id}` | participant | consent to share final blind scores |
| `POST /participant/collaborations/{id}/withdraw` `{request_id}` | participant | withdraw consent |

### Partner service (`partner_app`)

Run one instance per partner organisation:

```bash
export PARTNER_DB=partner-a.sqlite3
# optional overrides of the pre-provisioned credentials:
export PARTNER_INGEST_TOKEN=...   # the studio authenticates with this
export PARTNER_READER_TOKEN=...   # the partner's analysts authenticate with this
uvicorn partner_app.main:app --port 8101
```

* `POST /inbox/collaborations` — (ingest) announce a collaboration; idempotent.
* `POST /inbox/deliveries` — (ingest) one participant operation:
  `{collaboration_id, pseudonym, seq, request_id, op: "share"|"erase",
  scores?}`. Responds `{outcome: "applied"|"stale", effective_state}`;
  `409 request_id_conflict` when a request id is reused with different
  content, `409 unknown_collaboration` before the announcement.
* `GET /collaborations` — (reader) this partner's collaborations.
* `GET /collaborations/{id}/results[{/pseudonym}]` — (reader) the currently
  effective results. A withdrawn pseudonym is indistinguishable from one that
  never consented (404).

Default demo credentials: ingest `partner-ingest-demo-token`, reader
`partner-reader-demo-token`.

### Running the two services locally

```bash
# terminal 1 — the studio (background delivery worker enabled by default)
export TASTING_DB=studio.sqlite3
uvicorn app.main:app --port 8000

# terminal 2 — one partner organisation
export PARTNER_DB=partner.sqlite3
uvicorn partner_app.main:app --port 8101
```

Studio delivery knobs: `DELIVERY_HTTP_TIMEOUT_SECONDS` (default 5),
`DELIVERY_WORKER_INTERVAL_SECONDS` (default 2),
`DELIVERY_WORKER_ENABLED=0` to disable the background worker (delivery then
happens on each acceptance attempt and via the flush endpoint).

A full self-driving demo — including the failure scenario *"partner applied
the consent but the confirmation never arrived, the studio accepts a
withdrawal, both ends restart, recovery converges"* — starts both services
(two partner instances, to show per-partner isolation) and asserts every
guarantee above:

```bash
python examples/demo_collaboration.py
```

`PARTNER_INBOX_DELAY_SECONDS` (default 0) is the partner-side demo/test hook
used to reproduce the lost confirmation: the inbox write is committed first
and only the HTTP response is delayed.

### Database upgrade

The collaboration schema (v2) is purely additive: `partners`,
`collaborations`, `collaboration_participants`, `consent_ops`,
`delivery_outbox`. Existing `tasting.sqlite3` files are migrated on startup
by the same idempotent `CREATE TABLE IF NOT EXISTS` initialisation; every
pre-existing trial flow keeps working unchanged (covered by
`tests/test_collaboration.py::test_upgrade_from_v1_keeps_trial_flows`).

## Honorarium settlement (offline bank payment lists)

After rounds have ended, the custodian settles the agreed honoraria without
any live banking integration: the service produces a fixed offline payment
list, and the studio imports the bank's receipts when they arrive. All
amounts are integer cents; every endpoint below is custodian-only.

### The model

* **Payee** (`payees`) — an independently numbered recipient with an
  updatable account. Registration attributes every payable to an explicit
  payee; nicknames are never used to infer identity across rounds, and a
  round can map the same nickname to a different payee than another round.
* **Payable** (`payables`) — one per participant who actually received a cup
  (a `servings` row exists, even if the cup was later returned or never
  scored). A participant whose cup was only prepared gets no payable. One
  registration per round, one identical amount per payable in that round.
  Attribution and amount are immutable (application checks plus DB
  triggers), including against a direct database writer.
* **Funding** (`fundings`) — a fixed amount plus the rounds it is allowed to
  pay for (`funding_rounds`). Money is reported as available / held /
  spent / released; held means an instruction is waiting for a receipt.
* **Payment batch** (`payment_batches`) — a generated offline list. One
  transfer instruction per payee (a payee's payables across the selected
  rounds are merged). The bank file is frozen text containing only
  `instruction_no | account | amount_cents`; re-downloads are byte-identical.
* **Receipts** (`receipts`, `receipt_imports`) — imported in files, applied
  all-or-nothing. A success receipt needs a globally unique bank serial and
  turns holds into spend; an explicit failure releases the hold so the
  payable can enter a new batch using the payee's current account.

### Allocation: integral max-flow, never a greedy shortfall

Generation loads every pending (unpaid, not-in-transit) payable of the
selected rounds and the fundings whose allowed rounds intersect them, then
solves a bipartite integral flow: source → funding (available capacity) →
payable (when scope allows) → sink (payable amount). A feasible cover is
therefore always found — spending the broad-scope funding first can never
turn a feasible set into a reported shortfall — and one payable may be split
over several fundings (the per-payable split is stored in
`payable_funding_breakdowns`). If no cover exists, generation fails with
`422 insufficient_funding` and nothing is occupied: no batch, no holds.

### Receipt semantics

* Waiting instructions keep holding their funding capacity and payables; a
  timeout cannot trigger a re-payment (regeneration simply sees no pending
  payable).
* A receipt file is validated as a whole before anything is written: unknown
  instruction, wrong batch, amount mismatch, success without a bank serial,
  duplicated/conflicting serial, or a result contradicting an already
  confirmed instruction rejects the whole file (`404`/`409`/`422`). Rejected
  files are recorded in `receipt_imports` with `accepted=0`.
* Resending an already-accepted file byte-for-byte replays the original
  import with no side effects (`replayed: true`).
* A failed old instruction is terminal: it can never settle a newer batch's
  money. The released payable's new instruction snapshots the payee's
  current account; the old instruction keeps its frozen account.
* All state is in SQLite (WAL), so reconciliation continues across restarts.

### Endpoints (custodian only)

| endpoint | purpose |
| --- | --- |
| `POST /custodian/payees` `{display_name, account}` | register a payee (201) |
| `GET /custodian/payees` | list payees |
| `PUT /custodian/payees/{id}/account` `{account}` | update the receiving account |
| `POST /custodian/fundings` `{label, amount_cents, allowed_round_ids, note?}` | register a funding |
| `GET /custodian/fundings` | fundings with available/held/spent/released amounts |
| `POST /custodian/rounds/{id}/payables` `{amount_cents, attributions:[{participant_id, payee_id}]}` | register the round's one honorarium schedule (201; 409 on repeat) |
| `GET /custodian/rounds/{id}/payables` | the round's payables |
| `GET /custodian/payables` | overall payable progress (pending/in-transit/settled) |
| `POST /custodian/payment-batches` `{round_ids, note?}` | generate a batch (201) or `422 insufficient_funding` |
| `GET /custodian/payment-batches[/{batch_no}]` | batches; detail shows each instruction's payables and the actual funding amounts they occupy |
| `GET /custodian/payment-batches/{batch_no}/bank-file` | the frozen offline bank file (plain text, sha256 header) |
| `POST /custodian/receipt-imports` `{receipts:[{batch_no, instruction_no, amount_cents, result, bank_serial?}]}` | apply one receipt file atomically |

A self-driving demo with fictitious accounts — including one successful and
one failed instruction in the same batch, an account update, a restart and
the release-and-repay flow — starts its own service and asserts every
guarantee:

```bash
python examples/demo_payout.py
```

The settlement schema is additive like the previous extensions: new tables
only, created idempotently on startup, so existing databases keep working
and the recorded `user_version` stays 2.

## Run

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# optional: override the pre-provisioned tokens
export CUSTODIAN_TOKEN=...
export HOST_TOKEN=...
# JSON map label -> token; labels are how the custodian names participants
export PARTICIPANT_TOKENS='{"P01":"...","P02":"..."}'

uvicorn app.main:app --port 8000
```

The database path comes from `TASTING_DB` (default `tasting.sqlite3`). Schema
is created on startup; WAL mode keeps state across restarts.

A full worked example lives in `examples/demo.py`:

```bash
uvicorn app.main:app --port 8000 &
python examples/demo.py http://127.0.0.1:8000
```

A provenance/recall walk-through (lots, batches, sealed cups, open recall,
blocked mixing/delivery, blind host work list, waiting swap, destruction and
lift) lives in `examples/demo_recall.py`:

```bash
uvicorn app.main:app --port 8000 &
python examples/demo_recall.py http://127.0.0.1:8000
```

## Authentication

No accounts. Every caller presents `Authorization: Bearer <token>`; only
SHA-256 hashes are stored. Roles are fixed per token: `custodian`, `host`,
`participant`. A participant token binds to exactly one round for that round's
lifetime. Default demo tokens:

| role | token |
| --- | --- |
| custodian | `custodian-demo-token` |
| host | `host-demo-token` |
| participant P01..P100 | `participant-demo-01` … `participant-demo-100` |

## Provenance and recalls

Every cup can be traced back through the material that filled it, and an
inbound lot can be recalled with its whole downstream footprint stopped and
its physical items tracked to disposal.

### The model

```
inbound lot ──┐
              ├──> prepared batch (one formula) ──> sealed cup ──> hand-over
prepared  ────┘                                        │
batch                                                  └── (optional bag)
```

* **Inbound lot** (保管员登记) — a raw-material delivery: `lot_code`,
  `material_name`, supplier, received time.
* **Prepared batch** (调制批次) — one formula, mixed from any number of inbound
  lots and/or previously registered prepared batches.  The input list is
  frozen at registration; the DB triggers reject any later update or delete
  of a used source.  A batch may use another batch as input, so recall scope
  is transitive.
* **Cup provenance** (封杯来源) — sealing may name the prepared batch actually
  used: `POST /custodian/cups {formula_id, prepared_batch_id}`.  The batch's
  formula must equal the cup's formula.  Cups sealed without a batch (all
  pre-upgrade cups, and any deliberately unprovenanced cup) have **no source
  evidence**.

### Recall lifecycle

1. **Open** — `POST /custodian/recalls {inbound_lot_id, reason?}`.  Effective
   immediately, in one write transaction, which:
   * computes the transitive closure of derived prepared batches (with depth),
   * snapshots every physical cup whose batch descends from the lot
     (*affected*), plus every cup with no source evidence
     (*unverified_no_source*, manual review only),
   * snapshots every **actual hand-over** of those cups — including returned
     cups and hand-overs from ended rounds — one row per (cup, serving), so
     two different cups received by the same person remain distinct.
2. **Stop** — while active, the recall's material cannot be used to mix a new
   batch, to seal a cup, to prepare (allocate) a cup, or to confirm delivery.
   One recall per lot may be active at a time.
3. **Swap / retrieve** — the host gets a blind work list
   (`GET /host/recall-actions[?round_id=]`) of cup serials, blind codes and
   positions to retrieve from a participant or swap out of a ready position.
   `POST /host/rounds/{id}/recall-swaps {participant_id, position}` resolves a
   safe same-formula cup server-side (same blind code, new serial).  If no
   confirmed-safe same-formula sealed cup exists, the position **waits**
   (`outcome: "waiting"`) — the host cannot substitute different content.
   The request accepts no lot/batch/formula/cup field.
4. **Return** — the existing `POST /host/rounds/{id}/returns` flow brings a
   cup back from a participant.  Returns are recorded on the serving, so a
   recalled cup that has come back no longer counts as in-hand.
5. **Destroy** — `POST /custodian/recalls/{recall_no}/destructions
   {cup_serial, location?}` for a *confirmed affected* cup that is not in a
   participant's hands.  `location` is `studio` or `returned` (defaults from
   the cup's state).  Destruction is a property of the physical cup: a cup hit
   by several recalls is destroyed **once**; repeating the request reports the
   original record (`already_destroyed: true`).  Unverified (source-less) cups
   can never be registered as confirmed affected.
6. **Lift** — `POST /custodian/recalls/{recall_no}/lift {reason?}` for a false
   alarm.  It releases only that recall; a cup still in another active
   recall's scope stays stopped, and destroyed cups are never reissued.
   Snapshot rows (scope, contacts) and the original hand-over, score and
   disposal records are never deleted.

### Concurrency: hand-over vs. recall

Both operations take the same `BEGIN IMMEDIATE` write lock and stamp their
commit order.  If the hand-over commits first, the recall's contact snapshot
includes it; if the recall commits first, the delivery is refused
(`409 cup_recalled`).  There is no window in which a recalled cup is handed
over and missing from the contact list.

### What each role sees

| role | sees |
| --- | --- |
| custodian | lots, batches, formulas, full recall scope, contacts and disposal progress |
| host | cup serials, blind codes, positions, `retrieve`/`swap` action — **no** lot, batch or formula |
| participant | nothing new; a cup they hold is simply returned or replaced |

The host work list is served through the same leak guard as the other blind
views; it has no `formula*`, `batch*` or `lot*` key and never contains a
formula name.

### Recall endpoints

| endpoint | role | purpose |
| --- | --- | --- |
| `POST /custodian/inbound-lots` `{lot_code, material_name, supplier?, received_at?, note?}` | custodian | register an inbound lot |
| `GET /custodian/inbound-lots` | custodian | list lots and their active recall |
| `POST /custodian/prepared-batches` `{batch_code, formula_id, inputs:[{kind, id, quantity?}], note?}` | custodian | register a batch; `kind` is `inbound` or `prepared` |
| `GET /custodian/prepared-batches[ /{id}]` | custodian | list/inspect batches, inputs and any blocking recall |
| `POST /custodian/recalls` `{inbound_lot_id, reason?}` | custodian | open a recall (201) |
| `GET /custodian/recalls` | custodian | summaries and progress |
| `GET /custodian/recalls/{recall_no}` | custodian | full scope, contacts and physical disposal |
| `POST /custodian/recalls/{recall_no}/lift` `{reason?}` | custodian | lift this recall only |
| `POST /custodian/recalls/{recall_no}/destructions` `{cup_serial, location?, note?}` | custodian | register a confirmed-affected cup destroyed (201) |
| `GET /host/recall-actions[?round_id=]` | host | blind retrieve/swap work list |
| `POST /host/rounds/{id}/recall-swaps` `{participant_id, position}` | host | swap a ready recalled cup for a safe same-formula one, or wait |

`GET /custodian/recalls/{recall_no}` returns `derived_batches`,
`affected_cups`, `unverified_cups`, `contacts`, `affected_contacts`,
`unverified_contacts` and a `progress` block
(`affected_total/destroyed/outstanding/with_participant/in_studio`,
`unverified_*`).  It is readable after a restart and after the recall is
lifted, so an unfinished retrieval or disposal can be resumed later.

### Upgrade

Schema v3 is additive and idempotent: new tables plus four nullable columns on
`cups`, added by `ALTER TABLE` when an older file is opened.  Pre-existing
cups simply have no source evidence, every original trial and collaboration
flow keeps working, and a recall lists the legacy cups under
`unverified_cups` / `unverified_contacts` for manual review instead of
guessing.  The recorded `user_version` stays 2 so older readers still work.

## Endpoints

### Custodian — formulas and cups

* `POST /custodian/formulas` `{name, description?}`
* `POST /custodian/cups` `{formula_id, note?, prepared_batch_id?}` — seals one
  physical cup; its content is immutable (a DB trigger rejects any update to
  serial/formula).  `prepared_batch_id` optionally binds the cup to the batch
  actually used (see *Provenance and recalls*).
* `GET /custodian/cups` — cup serial, formula, status, active allocation,
  prepared batch, `source_unverified` and the active recall (if any) blocking it.

### Custodian — round, sets, adjacency, plan

* `POST /custodian/rounds` `{name, participant_labels:[...]}` (≤12 people)
* `GET /custodian/rounds/{round_id}` — full plan with formulas.
* `PUT /custodian/rounds/{round_id}/sets`
  `{sets: {label: [formula_id, ...]}}` (≤6 distinct formulas per round;
  different people may have different sets).
* `PUT /custodian/rounds/{round_id}/forbidden-pairs`
  `{global_pairs: [[a,b]], by_participant: {label: [[a,b]]}}`
* `POST /custodian/rounds/{round_id}/plan` — solve a plan. `201` on success;
  `422 no_feasible_plan` when no plan exists (the search is exhaustive, so this
  is a proof, not a timeout); `503 plan_search_inconclusive` only if the time
  budget is hit.
* `POST /custodian/rounds/{round_id}/replan` — re-plan the un-delivered suffix;
  the delivered prefix is fixed and the whole round is re-validated.
* `GET /custodian/rounds/{round_id}/plan` — active plan, validation issues and
  per-pair order-balance report.

### Host — plan sheet, cups, delivery (blind only)

* `GET /host/rounds/{round_id}` — positions as blind codes, never formulas.
* `GET /host/rounds/{round_id}/participants/{participant_id}`
* `POST /host/rounds/{round_id}/allocations` `{participant_id}` — custodian
  (acting through the host sheet) attaches sealed cups to un-delivered
  positions. Response carries cup serials and blind codes only.
* `POST /host/rounds/{round_id}/deliveries`
  `{participant_id, position, cup_serial?, confirm:true}` — confirm the
  physical hand-over. Must be in plan order. A cup can be in one participant's
  hands at a time.
* `POST /host/rounds/{round_id}/returns` `{participant_id, position}`
* `POST /host/rounds/{round_id}/replacements` `{participant_id, position}` —
  **same formula, chosen by the server.** No formula/cup field is accepted
  (extra fields are rejected). If no sealed cup of that formula remains, the
  position waits and returns `outcome: "waiting"`; the host cannot substitute
  different content.
* `POST /host/rounds/{round_id}/reveals` `{participant_id, position}` — record
  that the participant actively learned this position's formula.
* `POST /host/rounds/{round_id}/records/close` `{participant_id}`

### Participant

* `GET /participant/rounds/{round_id}/me` — own positions only, blind codes,
  delivered flag, current score and whether it is blind.
* `POST /participant/rounds/{round_id}/scores`
  `{position, value (0–10), note?}` — only for a position already received;
  may be amended until the host closes the record.

### Round end and summary

* `POST /custodian/rounds/{round_id}/end`
* `POST /custodian/rounds/{round_id}/summary/authorize` — custodian releases
  the summary **after** the round ended.
* `GET /custodian/rounds/{round_id}/summary` — 404 until authorised.

Host and participant views are filtered through a leak guard that refuses any
response containing a `formula*` key or an exact formula name, so a coding
mistake cannot silently expose content.

## Design notes

### Plan rule

Each participant smells each formula in their set exactly once. For every pair
of formulas, among the participants who smell both, the number smelling a
before b and b before a differ by at most 1. Since the difference has the same
parity as the number of common participants, the bound is exactly 0 (even) or
1 (odd). Forbidden adjacencies can be round-wide or per-participant.

The planner (`app/planner.py`) is a complete depth-first search with forward
checking over per-pair sign domains, most-constrained variable ordering and a
failure memo. It is exhaustive: `infeasible` means the search space was fully
explored. It runs **outside** the write transaction; the round status and each
participant's delivered prefix are re-checked when the result is stored, so a
concurrent delivery causes a `409 plan_inputs_changed` retry rather than a
stale plan. It was fuzz-tested against brute force (1,500 small random cases
with fixed prefixes) and stress-tested at 12 participants × 6 formulas with
adversarial adjacency rules.

### Delivery, replacement and score attribution

* A score row snapshots `(serving_id, cup_id, formula_id)` at submission. It is
  never re-pointed: if the position now holds a *different* active serving, an
  amendment is refused (`409 score_belongs_to_previous_serving`) instead of
  moving the score.
* Returning a cup marks the serving inactive but keeps the row and its formula
  snapshot. Re-allocating gets a new cup and a new serving.
* A returned position cannot be re-delivered after the participant's prefix has
  advanced; a duplicate scan of a cup for a second position fails the
  cup/position check.
* Replacement is server-resolved from the plan position. The request model
  forbids unknown fields, so `formula_id` in a replacement body is a `422`,
  not a silent hint.
* The DB has partial unique indexes (one active allocation per position, one
  active serving per cup, one active score per position) and all ownership
  changes run inside `BEGIN IMMEDIATE`. Concurrent replacement/delivery/replan
  cannot hand one cup to two people or move a score between formulas.

### Reveal

Learning a formula is sticky. The first reveal stamps
`participants.unblinded_at`; from then on every score is non-blind, including
for a later re-delivered cup. Scores written before the reveal keep their
original blind flag. The summary splits `scores_blind` and `scores_unblinded`,
attributes each row to the formula actually served, and lists `missing`
positions that were never scored.

## Tests

```bash
pytest -q
```

Covers blind visibility, participant error messages, planning feasibility and
balance, adjacency, infeasibility, replan with fixed prefix, replacement
waiting/mismatch, reveal stickiness, summary gating, restart persistence, and
concurrency (parallel replacement, delivery and score/reveal). The
collaboration suites cover registration gating, the consent state machine,
request-id idempotency on both services, payload minimality (blind scores
only), pseudonym unlinkability, erasure semantics on the partner, the
sequence guard against late duplicates, the v1→v2 upgrade, and end-to-end
delivery over real HTTP including the lost-confirmation/restart recovery
scenario.

`tests/test_recall.py` covers the provenance/recall path: lot and batch
validation, immutability of used sources (also for direct DB writers),
transitive recall scope, per-hand-over contact lists (returned history, ended
rounds, same person with two cups), blocking of mixing/sealing/preparation/
delivery, the blind host work list, swap-and-wait semantics, the
delivery-vs-recall commit ordering race, return-gated destruction, multi-recall
"destroy once" and selective lift, source-less cups as manual review only, the
pre-v3 upgrade, and restart-resumed disposal.

`tests/test_payout.py` covers the honorarium settlement path: explicit payee
identity across rounds, the served-only payable rule (returned cups included,
cup-only roster members excluded), once-per-round registration, immutability
against direct DB writers, max-flow allocation including the broad-funding
greedy trap and per-payable funding splits, all-or-nothing generation failure,
frozen byte-identical bank files, partial receipt outcomes, whole-file receipt
rejection, idempotent resends, contradiction and bank-serial conflicts,
release-and-repay using the current account, restart persistence, and
concurrent generation/import under real OS-thread SQLite locking.
