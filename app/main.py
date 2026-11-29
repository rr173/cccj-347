"""FastAPI application and HTTP surface."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse

from . import collaboration as collab_service
from . import payout as payout_service
from . import recall as recall_service
from . import service
from .auth import (
    Principal,
    current_principal,
    get_db,
    require_custodian,
    require_host,
)
from .db import connect, init_db
from .delivery import DeliveryService, DeliveryWorker
from .errors import ApiError, install_error_handlers
from .models import (
    AllocateRequest,
    CloseRecordRequest,
    CollaborationCreate,
    CupCreate,
    CupDestroy,
    DeliverRequest,
    ForbiddenPairs,
    FormulaCreate,
    FundingCreate,
    InboundLotCreate,
    IntentRequest,
    ParticipantSets,
    PartnerCreate,
    PayableAttribution,
    PayeeAccountUpdate,
    PayeeCreate,
    PaymentBatchCreate,
    PreparedBatchCreate,
    ReceiptImportRequest,
    RecallCreate,
    RecallLift,
    RecallSwapRequest,
    ReplaceRequest,
    ReturnRequest,
    RevealRequest,
    RoundCreate,
    RoundPayableRegistration,
    ScoreRequest,
)

log = logging.getLogger("tasting")

custodian_router = APIRouter(prefix="/custodian", tags=["custodian"])
host_router = APIRouter(prefix="/host", tags=["host"])
participant_router = APIRouter(prefix="/participant", tags=["participant"])


# ---------------------------------------------------------------------------
# Custodian: formulas and cups
# ---------------------------------------------------------------------------


@custodian_router.post("/formulas", status_code=201)
def create_formula(
    body: FormulaCreate,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.create_formula(conn, body.name, body.description)


@custodian_router.post("/cups", status_code=201)
def register_cup(
    body: CupCreate,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.register_cup(conn, body.formula_id, body.note, body.prepared_batch_id)


@custodian_router.get("/cups")
def list_cups(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"cups": service.list_cups(conn)}


# ---------------------------------------------------------------------------
# Custodian: rounds and specifications
# ---------------------------------------------------------------------------


@custodian_router.post("/rounds", status_code=201)
def create_round(
    body: RoundCreate,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.create_round(conn, body.name, body.participant_labels)


@custodian_router.get("/rounds/{round_id}")
def get_round(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.get_round_custodian(conn, round_id)


@custodian_router.put("/rounds/{round_id}/sets")
def set_sets(
    round_id: str,
    body: ParticipantSets,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.set_participant_formulas(conn, round_id, body.sets)


@custodian_router.put("/rounds/{round_id}/forbidden-pairs")
def set_forbidden(
    round_id: str,
    body: ForbiddenPairs,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.set_forbidden_pairs(
        conn, round_id, body.global_pairs, body.by_participant
    )


@custodian_router.post("/rounds/{round_id}/plan", status_code=201)
def create_plan(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.create_plan(conn, round_id, reorder=False)


@custodian_router.post("/rounds/{round_id}/replan")
def replan(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    """Re-plan the un-delivered suffix; the delivered prefix is fixed."""

    return service.create_plan(conn, round_id, reorder=True)


@custodian_router.get("/rounds/{round_id}/plan")
def get_plan(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.get_active_plan_custodian(conn, round_id)


# ---------------------------------------------------------------------------
# Custodian: reveal bookkeeping is host-facing, but summary authorisation is
# custodian-only.
# ---------------------------------------------------------------------------


@custodian_router.post("/rounds/{round_id}/end")
def end_round(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.end_round(conn, round_id)


@custodian_router.post("/rounds/{round_id}/summary/authorize")
def authorize_summary(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return service.authorize_summary(conn, round_id, principal.label)


@custodian_router.get("/rounds/{round_id}/summary")
def get_summary(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return service.get_summary(conn, round_id)


# ---------------------------------------------------------------------------
# Host: planning sheet, cup preparation, delivery
# ---------------------------------------------------------------------------


@host_router.get("/rounds/{round_id}")
def host_round(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    return service.get_host_view(conn, round_id)


@host_router.get("/rounds/{round_id}/participants/{participant_id}")
def host_participant(
    round_id: str,
    participant_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    return service.get_host_participant_view(conn, round_id, participant_id)


@host_router.post("/rounds/{round_id}/allocations")
def allocate(
    round_id: str,
    body: AllocateRequest,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    return service.allocate_cups(conn, round_id, body.participant_id)


@host_router.post("/rounds/{round_id}/deliveries")
def deliver(
    round_id: str,
    body: DeliverRequest,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    return service.deliver_cup(
        conn,
        round_id,
        body.participant_id,
        body.position,
        body.cup_serial,
        body.confirm,
    )


@host_router.post("/rounds/{round_id}/returns")
def return_cup(
    round_id: str,
    body: ReturnRequest,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    return service.return_cup(conn, round_id, body.participant_id, body.position)


@host_router.post("/rounds/{round_id}/replacements")
def replace_cup(
    round_id: str,
    body: ReplaceRequest,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    """Ask the system for another sealed cup of the same formula.

    The request deliberately accepts no formula or cup identifier: the host
    cannot steer the replacement to a chosen formula, and the response only
    names the new cup serial and the unchanged blind code.
    """

    return service.replace_broken_cup(
        conn, round_id, body.participant_id, body.position
    )


@host_router.post("/rounds/{round_id}/recall-swaps")
def swap_recalled_cup(
    round_id: str,
    body: RecallSwapRequest,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    """Swap a recalled ready cup for a safe cup of the same formula.

    The host supplies only the participant and position; the server resolves
    the content.  If no safe cup remains the position waits.
    """

    return service.swap_recalled_cup(conn, round_id, body.participant_id, body.position)


@host_router.get("/recall-actions")
def host_recall_actions(
    round_id: str | None = None,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    """Blind work list: cup serials, blind codes and positions to retrieve or
    swap.  Never names a lot, batch or formula."""

    return {"items": recall_service.host_recall_items(conn, round_id)}


@host_router.post("/rounds/{round_id}/reveals")
def record_reveal(
    round_id: str,
    body: RevealRequest,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    return service.record_reveal(conn, round_id, body.participant_id, body.position)


@host_router.get("/rounds/{round_id}/summary")
def blind_summary(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    """Blind-code progress summary; formulas are never included."""

    return service.get_blind_summary(conn, round_id)


@host_router.post("/rounds/{round_id}/records/close")
def close_record(
    round_id: str,
    body: CloseRecordRequest,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_host),
) -> dict:
    return service.close_record(conn, round_id, body.participant_id)


# ---------------------------------------------------------------------------
# Participant
# ---------------------------------------------------------------------------


@participant_router.get("/rounds/{round_id}/me")
def participant_me(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(current_principal),
) -> dict:
    if principal.role != "participant":
        raise ApiError(403, "forbidden", "This endpoint is for participants.")
    participant = service._participant_id_for_token(conn, principal.token_id, round_id)
    return service.get_participant_view(conn, round_id, participant["id"])


@participant_router.post("/rounds/{round_id}/scores")
def submit_score(
    round_id: str,
    body: ScoreRequest,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(current_principal),
) -> dict:
    if principal.role != "participant":
        raise ApiError(403, "forbidden", "This endpoint is for participants.")
    participant = service._participant_id_for_token(conn, principal.token_id, round_id)
    return service.submit_score(
        conn, round_id, participant["id"], body.position, body.value, body.note
    )


# ---------------------------------------------------------------------------
# Custodian: inbound lots, prepared batches, recalls
# ---------------------------------------------------------------------------


@custodian_router.post("/inbound-lots", status_code=201)
def register_inbound_lot(
    body: InboundLotCreate,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return recall_service.register_inbound_lot(
        conn,
        body.lot_code,
        body.material_name,
        body.supplier,
        body.received_at,
        body.note,
        principal.label,
    )


@custodian_router.get("/inbound-lots")
def list_inbound_lots(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"inbound_lots": recall_service.list_inbound_lots(conn)}


@custodian_router.post("/prepared-batches", status_code=201)
def register_prepared_batch(
    body: PreparedBatchCreate,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return recall_service.register_prepared_batch(
        conn, body.batch_code, body.formula_id, body.inputs, body.note, principal.label
    )


@custodian_router.get("/prepared-batches")
def list_prepared_batches(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"prepared_batches": recall_service.list_prepared_batches(conn)}


@custodian_router.get("/prepared-batches/{batch_id}")
def get_prepared_batch(
    batch_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return recall_service.get_prepared_batch(conn, batch_id)


@custodian_router.post("/recalls", status_code=201)
def create_recall(
    body: RecallCreate,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return recall_service.create_recall(
        conn, body.inbound_lot_id, body.reason, principal.label
    )


@custodian_router.get("/recalls")
def list_recalls(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"recalls": recall_service.list_recalls(conn)}


@custodian_router.get("/recalls/{recall_no}")
def get_recall(
    recall_no: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return recall_service.get_recall(conn, recall_no)


@custodian_router.post("/recalls/{recall_no}/lift")
def lift_recall(
    recall_no: str,
    body: RecallLift,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return recall_service.lift_recall(conn, recall_no, body.reason, principal.label)


@custodian_router.post("/recalls/{recall_no}/destructions", status_code=201)
def destroy_cup(
    recall_no: str,
    body: CupDestroy,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return recall_service.destroy_cup(
        conn, recall_no, body.cup_serial, body.location, body.note, principal.label
    )


# ---------------------------------------------------------------------------
# Custodian: partners and collaborations
# ---------------------------------------------------------------------------


@custodian_router.post("/partners", status_code=201)
def create_partner(
    body: PartnerCreate,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return collab_service.create_partner(conn, body.name, body.base_url, body.delivery_token)


@custodian_router.get("/partners")
def list_partners(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"partners": collab_service.list_partners(conn)}


@custodian_router.post("/collaborations", status_code=201)
def create_collaboration(
    body: CollaborationCreate,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    result = collab_service.create_collaboration(
        conn, body.round_id, body.partner_id, body.label, principal.label
    )
    # Best effort: announce the collaboration immediately.  If the partner is
    # unreachable the announcement stays queued and is retried later.
    request.app.state.delivery.flush_collaboration(result["collaboration_id"])
    return result


@custodian_router.get("/collaborations")
def list_collaborations(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"collaborations": collab_service.list_collaborations_custodian(conn)}


@custodian_router.get("/collaborations/{collaboration_id}")
def get_collaboration(
    collaboration_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return collab_service.get_collaboration_custodian(conn, collaboration_id)


@custodian_router.post("/deliveries/flush")
def flush_deliveries(
    request: Request,
    _: Principal = Depends(require_custodian),
) -> dict:
    """Run one delivery pass over all pending outbox messages."""

    return request.app.state.delivery.flush_once()


# ---------------------------------------------------------------------------
# Participant: own consent and delivery status
# ---------------------------------------------------------------------------


def _current_participant(
    conn: sqlite3.Connection, principal: Principal
) -> sqlite3.Row:
    if principal.role != "participant":
        raise ApiError(403, "forbidden", "This endpoint is for participants.")
    return collab_service.participant_for_token(conn, principal.token_id)


@participant_router.get("/collaborations")
def my_collaborations(
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(current_principal),
) -> dict:
    participant = _current_participant(conn, principal)
    return {"collaborations": collab_service.list_collaborations_participant(conn, participant)}


@participant_router.get("/collaborations/{collaboration_id}")
def my_collaboration(
    collaboration_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(current_principal),
) -> dict:
    participant = _current_participant(conn, principal)
    return collab_service.get_collaboration_participant(conn, collaboration_id, participant)


def _accept_and_deliver(
    request: Request,
    conn: sqlite3.Connection,
    principal: Principal,
    collaboration_id: str,
    op: str,
    request_id: str,
) -> dict:
    participant = _current_participant(conn, principal)
    result = collab_service.accept_intent(
        conn, collaboration_id, participant["id"], op, request_id
    )
    # Best effort: try to deliver right away.  The acceptance is already
    # persisted; a failure here only means the partner confirms later.
    request.app.state.delivery.flush_collaboration(collaboration_id)
    return collab_service.acceptance_view(
        conn, collaboration_id, participant["id"], request_id, result["replayed"]
    )


@participant_router.post("/collaborations/{collaboration_id}/consent")
def consent(
    collaboration_id: str,
    body: IntentRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(current_principal),
) -> dict:
    return _accept_and_deliver(
        request, conn, principal, collaboration_id, "consent", body.request_id
    )


@participant_router.post("/collaborations/{collaboration_id}/withdraw")
def withdraw(
    collaboration_id: str,
    body: IntentRequest,
    request: Request,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(current_principal),
) -> dict:
    return _accept_and_deliver(
        request, conn, principal, collaboration_id, "withdraw", body.request_id
    )


# ---------------------------------------------------------------------------
# Custodian: honorarium settlement (payees, fundings, payables, batches)
#
# Every endpoint is custodian-only.  The bank file is the only artifact meant
# to leave the studio and it contains just instruction id, account and cents.
# ---------------------------------------------------------------------------


@custodian_router.post("/payees", status_code=201)
def create_payee(
    body: PayeeCreate,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return payout_service.create_payee(conn, body.display_name, body.account, principal.label)


@custodian_router.get("/payees")
def list_payees(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"payees": payout_service.list_payees(conn)}


@custodian_router.put("/payees/{payee_id}/account")
def update_payee_account(
    payee_id: str,
    body: PayeeAccountUpdate,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return payout_service.update_payee_account(conn, payee_id, body.account)


@custodian_router.post("/fundings", status_code=201)
def create_funding(
    body: FundingCreate,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return payout_service.create_funding(
        conn, body.label, body.amount_cents, body.allowed_round_ids, body.note, principal.label
    )


@custodian_router.get("/fundings")
def list_fundings(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"fundings": payout_service.list_fundings(conn)}


@custodian_router.post("/rounds/{round_id}/payables", status_code=201)
def register_round_payables(
    round_id: str,
    body: RoundPayableRegistration,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    attributions = [a.model_dump() for a in body.attributions]
    return payout_service.register_round_payables(
        conn, round_id, body.amount_cents, attributions, body.note, principal.label
    )


@custodian_router.get("/rounds/{round_id}/payables")
def list_round_payables(
    round_id: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"payables": payout_service.list_payables(conn, round_id)}


@custodian_router.get("/payables")
def payable_progress(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return payout_service.payable_progress(conn)


@custodian_router.post("/payment-batches", status_code=201)
def create_payment_batch(
    body: PaymentBatchCreate,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    return payout_service.generate_payment_batch(
        conn, body.round_ids, body.note, principal.label
    )


@custodian_router.get("/payment-batches")
def list_payment_batches(
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return {"payment_batches": payout_service.list_batches(conn)}


@custodian_router.get("/payment-batches/{batch_no}")
def get_payment_batch(
    batch_no: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> dict:
    return payout_service.get_batch(conn, batch_no)


@custodian_router.get("/payment-batches/{batch_no}/bank-file", response_class=PlainTextResponse)
def download_bank_file(
    batch_no: str,
    conn: sqlite3.Connection = Depends(get_db),
    _: Principal = Depends(require_custodian),
) -> PlainTextResponse:
    content, file_sha = payout_service.get_bank_file(conn, batch_no)
    return PlainTextResponse(
        content,
        headers={
            "Content-Type": "text/plain; charset=utf-8",
            "X-Content-SHA256": file_sha,
            "Content-Disposition": f'attachment; filename="{batch_no}.bank.txt"',
        },
    )


@custodian_router.post("/receipt-imports", status_code=201)
def import_receipts(
    body: ReceiptImportRequest,
    conn: sqlite3.Connection = Depends(get_db),
    principal: Principal = Depends(require_custodian),
) -> dict:
    entries = [e.model_dump() for e in body.receipts]
    try:
        return payout_service.import_receipts(conn, entries, principal.label)
    except ApiError as exc:
        # Keep the rejected file on record (audit trail) before surfacing the
        # rejection; this never changes the all-or-nothing money semantics.
        payout_service.record_rejected_import(conn, entries, exc.code, principal.label)
        raise


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(
    db_path: str | None = None,
    *,
    delivery_worker: bool = False,
    delivery_timeout: float | None = None,
    worker_interval: float | None = None,
) -> FastAPI:
    db_path = db_path or os.environ.get("TASTING_DB", "tasting.sqlite3")
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    timeout = (
        delivery_timeout
        if delivery_timeout is not None
        else float(os.environ.get("DELIVERY_HTTP_TIMEOUT_SECONDS", "5"))
    )
    interval = (
        worker_interval
        if worker_interval is not None
        else float(os.environ.get("DELIVERY_WORKER_INTERVAL_SECONDS", "2"))
    )

    conn = connect(db_path)
    try:
        init_db(conn)
    finally:
        conn.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        worker = None
        if delivery_worker:
            worker = DeliveryWorker(app.state.delivery, interval)
            worker.start()
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()

    app = FastAPI(
        title="Double-blind scent tasting",
        version="1.2.0",
        description=(
            "Custodian registers formulas and physical cups; host and participants "
            "only ever see blind codes.  Scores, delivery and replacement are "
            "bound to physical cups with transactional guarantees.  Ended, "
            "summary-authorised rounds can be registered to external research "
            "partners; participants consent or withdraw individually and only "
            "their final blind scores are delivered, under a per-collaboration "
            "pseudonym.  Inbound lots and prepared batches give every cup a "
            "recipe lineage; an inbound-lot recall transitively stops all its "
            "products, snapshots the affected hand-overs and tracks physical "
            "return and destruction."
        ),
        lifespan=lifespan,
    )
    app.state.db_path = db_path
    app.state.delivery = DeliveryService(db_path, timeout=timeout)
    install_error_handlers(app)
    app.include_router(custodian_router)
    app.include_router(host_router)
    app.include_router(participant_router)

    @app.get("/health")
    def health(request: Request) -> dict:
        conn = connect(request.app.state.db_path)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok"}

    return app


# The worker is enabled by default for real deployments (uvicorn entry point);
# tests construct their own app with the worker off and flush explicitly.
app = create_app(
    delivery_worker=os.environ.get("DELIVERY_WORKER_ENABLED", "1").lower()
    not in ("0", "false", "no")
)
