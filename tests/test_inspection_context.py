"""Regression: job details do not depend on a public listing being visible."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.endpoints.inspections import get_inspection, my_inspections, get_report
from app.core.exceptions import ForbiddenError
from app.database.base import Base
from app.models.inspection import Inspection, InspectionQuote, InspectionReport
from app.models.property import Property, PropertyImage
from app.models.user import User


@pytest.mark.asyncio
async def test_inspection_context_on_unpublished_property():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            student = User(id="student", role="student", display_name="Student Name", email="student@example.test")
            inspector = User(id="inspector", role="inspector", display_name="Inspector Name", email="inspector@example.test")
            other = User(id="other", role="student", display_name="Other", email="other@example.test")
            prop = Property(
                id="property", owner_user_id="landlord", title="Cozy self-con", property_type="self_contained",
                status="unpublished", state="Lagos", area="Yaba", rent_amount=450000,
                address_line="Private address", latitude=6.5000000, longitude=3.3000000,
            )
            job = Inspection(id="job", property_id=prop.id, seeker_id=student.id, inspector_id=inspector.id, status="payment_pending")
            db.add_all([student, inspector, other, prop, job])
            await db.flush()
            db.add_all([
                PropertyImage(property_id=prop.id, object_key="property_image/other.jpg", sort_order=0),
                PropertyImage(property_id=prop.id, object_key="property_image/cover.jpg", is_cover=True, sort_order=2),
                InspectionQuote(id="old", inspection_id=job.id, version=1, inspection_fee=1000, total_payable=1200,
                                inspector_share=1000, fanecto_share=200, scheduled_at=datetime.now(timezone.utc), status="superseded"),
                InspectionQuote(id="latest", inspection_id=job.id, version=2, inspection_fee=5000, total_payable=6000,
                                inspector_share=5000, fanecto_share=1000, scheduled_at=datetime.now(timezone.utc) + timedelta(days=3), status="awaiting_student"),
            ])
            await db.commit()

            for viewer in (student, inspector):
                detail = await get_inspection(job.id, db, viewer)
                listed = await my_inspections(db, viewer)
                assert len(listed) == 1
                assert listed[0].model_dump() == detail.model_dump()
                assert detail.property_summary.title == "Cozy self-con"
                assert detail.property_summary.area == "Yaba"
                assert detail.property_summary.city == "Lagos"
                assert detail.property_summary.cover_url.endswith("/cover.jpg")
                assert detail.property_summary.listing_available is False
                assert detail.seeker_name == "Student Name"
                assert detail.inspector_name == "Inspector Name"
                assert detail.latest_quote.id == "latest"
                assert detail.latest_quote.total_payable == 6000
                assert detail.fee_total == 0  # display the quote, not a fabricated payment
                assert detail.scheduled_at is None
                assert "Private address" not in detail.model_dump_json()
                assert "latitude" not in detail.property_summary.model_dump()
                assert "email" not in detail.model_dump_json()

            assert await my_inspections(db, other) == []
            with pytest.raises(ForbiddenError):
                await get_inspection(job.id, db, other)

            job.status = "report_ready"
            job.report_status = "ready"
            db.add(InspectionReport(inspection_id=job.id, inspector_id=inspector.id, body_json='{"notes":"Visited"}'))
            await db.commit()
            assert (await get_report(job.id, db, student))["body"] == {"notes": "Visited"}
            with pytest.raises(ForbiddenError):
                await get_report(job.id, db, other)
    finally:
        await engine.dispose()
