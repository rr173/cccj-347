"""Request/response models.  Host and participant responses carry no formula
fields at all; that is intentional, not an oversight.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    """Reject unknown fields.

    This matters for the host-facing replacement request in particular: if a
    client sends ``formula_id`` expecting to choose a replacement, the request
    must fail loudly rather than be silently ignored and mishandled.
    """

    model_config = ConfigDict(extra="forbid")


# -- custodian inputs -------------------------------------------------------


class FormulaCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)


class CupCreate(StrictModel):
    formula_id: int
    note: str | None = Field(default=None, max_length=300)
    prepared_batch_id: str | None = Field(default=None, max_length=64)


class RoundCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    participant_labels: list[str] = Field(min_length=1)


class ParticipantSets(StrictModel):
    # display name -> formula ids, one serving each
    sets: dict[str, list[int]]


class ForbiddenPairs(StrictModel):
    global_pairs: list[list[int]] = Field(default_factory=list)
    by_participant: dict[str, list[list[int]]] = Field(default_factory=dict)

    @field_validator("global_pairs", "by_participant", mode="before")
    @classmethod
    def _defaults(cls, value: Any) -> Any:
        return value if value is not None else ({} if isinstance(value, dict) else [])


# -- host inputs ------------------------------------------------------------


class AllocateRequest(StrictModel):
    participant_id: str


class DeliverRequest(StrictModel):
    participant_id: str
    position: int = Field(ge=1)
    cup_serial: str | None = None
    confirm: bool = False


class ReturnRequest(StrictModel):
    participant_id: str
    position: int = Field(ge=1)


class ReplaceRequest(StrictModel):
    participant_id: str
    position: int = Field(ge=1)


class RecallSwapRequest(StrictModel):
    """Host asks for a safe same-formula cup at an unchanged position.

    Like replacement, no lot, batch, formula or cup field is accepted: the
    server resolves the content from the plan position.
    """

    participant_id: str
    position: int = Field(ge=1)


class RevealRequest(StrictModel):
    participant_id: str
    position: int = Field(ge=1)


class CloseRecordRequest(StrictModel):
    participant_id: str


# -- participant inputs -----------------------------------------------------


class ScoreRequest(StrictModel):
    position: int = Field(ge=1)
    value: float = Field(ge=0, le=10)
    note: str | None = Field(default=None, max_length=1000)


# -- collaboration inputs ---------------------------------------------------


class PartnerCreate(StrictModel):
    name: str = Field(min_length=1, max_length=120)
    base_url: str = Field(min_length=1, max_length=300)
    delivery_token: str = Field(min_length=1, max_length=300)


class CollaborationCreate(StrictModel):
    round_id: str
    partner_id: str
    label: str = Field(min_length=1, max_length=200)


class IntentRequest(StrictModel):
    """Participant consent/withdrawal.  ``request_id`` is caller-provided and
    scopes idempotency to (collaboration, participant): retrying the same id
    with the same operation replays the original acceptance; reusing the id
    for the other operation is rejected."""

    request_id: str = Field(min_length=1, max_length=128)


# -- provenance and recall inputs (custodian) -------------------------------


class InboundLotCreate(StrictModel):
    lot_code: str = Field(min_length=1, max_length=120)
    material_name: str = Field(min_length=1, max_length=120)
    supplier: str | None = Field(default=None, max_length=200)
    received_at: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=500)


class BatchInput(StrictModel):
    kind: str
    id: str = Field(min_length=1, max_length=64)
    quantity: float | None = None

    @field_validator("kind")
    @classmethod
    def _known_kind(cls, value: str) -> str:
        if value not in ("inbound", "prepared"):
            raise ValueError("kind must be 'inbound' or 'prepared'")
        return value


class PreparedBatchCreate(StrictModel):
    batch_code: str = Field(min_length=1, max_length=120)
    formula_id: int
    inputs: list[BatchInput] = Field(min_length=1)
    note: str | None = Field(default=None, max_length=500)


class RecallCreate(StrictModel):
    inbound_lot_id: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=500)


class RecallLift(StrictModel):
    reason: str | None = Field(default=None, max_length=500)


class CupDestroy(StrictModel):
    cup_serial: str = Field(min_length=1, max_length=64)
    location: str | None = None
    note: str | None = Field(default=None, max_length=500)

    @field_validator("location")
    @classmethod
    def _known_location(cls, value: str | None) -> str | None:
        if value is not None and value not in ("studio", "returned"):
            raise ValueError("location must be 'studio' or 'returned'")
        return value


# -- honorarium settlement inputs (custodian only) --------------------------


class PayeeCreate(StrictModel):
    display_name: str = Field(min_length=1, max_length=120)
    account: str = Field(min_length=1, max_length=120)


class PayeeAccountUpdate(StrictModel):
    account: str = Field(min_length=1, max_length=120)


class FundingCreate(StrictModel):
    label: str = Field(min_length=1, max_length=120)
    amount_cents: int = Field(ge=1)
    allowed_round_ids: list[str] = Field(min_length=1)
    note: str | None = Field(default=None, max_length=500)


class PayableAttribution(StrictModel):
    participant_id: str = Field(min_length=1, max_length=64)
    payee_id: str = Field(min_length=1, max_length=64)


class RoundPayableRegistration(StrictModel):
    amount_cents: int = Field(ge=1)
    attributions: list[PayableAttribution] = Field(min_length=1)
    note: str | None = Field(default=None, max_length=500)


class PaymentBatchCreate(StrictModel):
    round_ids: list[str] = Field(min_length=1)
    note: str | None = Field(default=None, max_length=500)


class ReceiptEntry(StrictModel):
    batch_no: str = Field(min_length=1, max_length=64)
    instruction_no: str = Field(min_length=1, max_length=64)
    amount_cents: int = Field(ge=1)
    result: str
    bank_serial: str | None = Field(default=None, max_length=120)

    @field_validator("result")
    @classmethod
    def _known_result(cls, value: str) -> str:
        if value not in ("success", "failure"):
            raise ValueError("result must be 'success' or 'failure'")
        return value


class ReceiptImportRequest(StrictModel):
    receipts: list[ReceiptEntry] = Field(min_length=1)
