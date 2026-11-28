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

## Endpoints

### Custodian — formulas and cups

* `POST /custodian/formulas` `{name, description?}`
* `POST /custodian/cups` `{formula_id, note?}` — seals one physical cup; its
  content is immutable (a DB trigger rejects any update to serial/formula).
* `GET /custodian/cups` — cup serial, formula, status, active allocation.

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
