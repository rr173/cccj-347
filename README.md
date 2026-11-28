# Double-blind scent tasting backend

A small FastAPI + SQLite service for running double-blind smell/taste rounds.
The custodian (配方保管员) registers formulas and physical sealed cups; the host
(主持人) and participants only ever see **blind codes**. The cup↔formula
mapping is visible to the custodian alone.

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
concurrency (parallel replacement, delivery and score/reveal).
