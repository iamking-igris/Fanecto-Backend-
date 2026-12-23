from datetime import datetime, timezone

import pytest

from app.models.inspection import Inspection
from app.models.payment import Payment, Refund
from app.services.inspection_refunds import record_full_refund, submit_paystack_refund
from app.services.inspection_service import (
    cancellation_fields,
    inspection_can_cancel,
    inspection_full_refund_if_cancelled,
)


def test_awaiting_authorization_is_cancellable_with_full_refund():
    job = Inspection(
        property_id="p",
        seeker_id="s",
        inspector_id="i",
        status="awaiting_property_authorization",
        property_authorization_status="pending",
        paid_at=datetime.now(timezone.utc),
        fee_total=5000,
        payout_status="pending",
        report_status="not_submitted",
    )
    assert inspection_can_cancel(job) is True
    assert inspection_full_refund_if_cancelled(job) is True
    fields = cancellation_fields(job)
    assert fields["can_cancel"] is True
    assert fields["full_refund_if_cancelled"] is True
    assert fields["refund_amount"] == 5000


def test_confirmed_inspection_is_cancellable_without_automatic_refund():
    job = Inspection(
        property_id="p",
        seeker_id="s",
        inspector_id="i",
        status="confirmed",
        property_authorization_status="approved",
        paid_at=datetime.now(timezone.utc),
        fee_total=5000,
        report_status="not_submitted",
    )
    assert inspection_can_cancel(job) is True
    assert inspection_full_refund_if_cancelled(job) is False


@pytest.mark.asyncio
async def test_paystack_refund_is_submitted_when_reference_exists(monkeypatch):
    payment = Payment(
        id="pay",
        kind="inspection",
        payer_id="s",
        amount=5000,
        status="refund_pending",
        provider="paystack_test",
        provider_reference="insp-abc",
        idempotency_key="k",
    )
    refund = Refund(id="ref1", payment_id="pay", inspection_id="insp", amount=5000, status="initiated")

    class FakeResponse:
        is_success = True
        content = b"{}"

        def json(self):
            return {"status": True, "data": {"status": "pending"}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            assert url.endswith("/refund")
            assert json["transaction"] == "insp-abc"
            assert json["amount"] == 500_000
            return FakeResponse()

    monkeypatch.setattr("app.services.inspection_refunds.checkout.mode", lambda: "paystack_test")
    monkeypatch.setattr(
        "app.services.inspection_refunds.get_settings",
        lambda: type("S", (), {"payment_secret_key": "sk_test_fixture"})(),
    )
    monkeypatch.setattr("app.services.inspection_refunds.httpx.AsyncClient", FakeClient)
    await submit_paystack_refund(payment, refund)
    assert refund.status == "processing"


@pytest.mark.asyncio
async def test_record_full_refund_is_idempotent(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.database.base import Base
    import app.models  # noqa: F401

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        job = Inspection(
            id="insp",
            property_id="p",
            seeker_id="s",
            inspector_id="i",
            status="awaiting_property_authorization",
            paid_at=datetime.now(timezone.utc),
            fee_total=5000,
            payout_status="pending",
        )
        payment = Payment(
            id="pay",
            kind="inspection",
            payer_id="s",
            amount=5000,
            status="captured",
            provider="mock",
            provider_reference="insp-mock",
            idempotency_key="k",
            inspection_id="insp",
        )
        db.add_all([job, payment])
        await db.flush()
        first = await record_full_refund(db, inspection=job, payment=payment, reason="cancelled_before_property_authorization")
        second = await record_full_refund(db, inspection=job, payment=payment, reason="cancelled_before_property_authorization")
        assert first.id == second.id
        assert job.payout_status == "not_applicable"
        assert payment.status == "refunded"
        assert job.refund_status == "refunded"
    await engine.dispose()
