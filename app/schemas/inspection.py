from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class InspectionRequestCreate(BaseModel):
    property_id: str
    inspector_id: str | None = None
    user_id: str | None = None
    inspector_profile_id: str | None = None

    def resolved_inspector_id(self) -> str:
        return (self.inspector_id or self.user_id or self.inspector_profile_id or "").strip()


class InspectionQuoteCreate(BaseModel):
    inspection_id: str
    scheduled_at: datetime
    inspection_fee: int = Field(ge=0)
    transport_fee: int = Field(default=0, ge=0)
    other_fee: int = Field(default=0, ge=0)
    other_label: str | None = None
    note: str | None = Field(default=None, max_length=500)


class QuoteRespondRequest(BaseModel):
    action: str = Field(description="accept|decline")


class InspectionPropertySummary(BaseModel):
    id: str
    title: str
    area: str
    city: str
    cover_url: str | None = None
    cover_thumb_url: str | None = None
    cover_medium_url: str | None = None
    listing_available: bool


class InspectionPublic(BaseModel):
    client_rating: int | None = None
    id: str
    property_id: str
    seeker_id: str
    inspector_id: str
    status: str
    fee_total: int
    scheduled_at: datetime | None
    chat_unlocked: bool
    property_authorization_status: str
    report_status: str
    payout_status: str
    paid_at: datetime | None
    created_at: datetime
    refund_status: str | None = None
    conversation_id: str | None = None
    latest_quote: "QuotePublic | None" = None
    property_summary: InspectionPropertySummary | None = None
    seeker_name: str | None = None
    inspector_name: str | None = None
    cancelled_at: datetime | None = None
    cancellation_reason: str | None = None
    cancelled: bool = False
    can_cancel: bool = False
    full_refund_if_cancelled: bool = False
    refund_eligible: bool = False
    refund_amount: int = 0
    suggested_scheduled_at: datetime | None = None
    suggested_date: str | None = None
    suggested_time: str | None = None
    suggested_by_user_id: str | None = None
    suggested_by_role: str | None = None
    suggested_note: str | None = None
    reschedule_status: str = "none"
    can_suggest_time: bool = False
    can_accept_suggested_time: bool = False
    inspector_conversation_id: str | None = None
    can_chat_inspector: bool = False

    model_config = {"from_attributes": True}


class QuotePublic(BaseModel):
    id: str
    inspection_id: str
    inspection_fee: int
    transport_fee: int
    other_fee: int
    total_payable: int
    fanecto_share: int
    inspector_share: int
    scheduled_at: datetime
    status: str
    note: str | None
    version: int
    created_at: datetime

    model_config = {"from_attributes": True}


# InspectionPublic.latest_quote references QuotePublic (defined above it in
# source order was not possible without reordering) — resolve the forward ref.
InspectionPublic.model_rebuild()


class AccessDecisionRequest(BaseModel):
    decision: str = Field(description="approve|decline|suggest_time")
    note: str | None = None
    suggested_scheduled_at: datetime | None = None


class ReportSubmitRequest(BaseModel):
    body: dict


class InspectionCancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class SuggestTimeRequest(BaseModel):
    suggested_scheduled_at: datetime | None = None
    suggested_date: str | None = Field(default=None, max_length=32)
    suggested_time: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=500)
    reason: str | None = Field(default=None, max_length=500)


class ChatInspectorRequest(BaseModel):
    message: str | None = Field(default=None, max_length=5000)
    body: str | None = Field(default=None, max_length=5000)

